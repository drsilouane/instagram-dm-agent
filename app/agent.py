"""Coordinates everything: stores messages, waits for bursts, asks Claude, replies, alerts the team."""

import asyncio
import logging
import time

import httpx

from .brain import Brain, Decision
from .campaign import Campaign, Keyword
from .instagram import IncomingComment, IncomingMessage, InstagramClient, split_text
from .store import Store

log = logging.getLogger(__name__)

REPLY_WINDOW_SECONDS = 24 * 3600  # Instagram only allows automated replies within 24h


class Agent:
    def __init__(
        self,
        store: Store,
        brain: Brain,
        instagram: InstagramClient,
        *,
        debounce_seconds: float,
        human_pause_hours: float,
        history_limit: int,
        fallback_reply: str,
        notify_webhook_url: str = "",
    ):
        self.store = store
        self.brain = brain
        self.instagram = instagram
        self.debounce_seconds = debounce_seconds
        self.human_pause_hours = human_pause_hours
        self.history_limit = history_limit
        self.fallback_reply = fallback_reply
        self.notify_webhook_url = notify_webhook_url
        self._workers: dict[str, asyncio.Task] = {}
        self._comment_tasks: set[asyncio.Task] = set()
        # Texts the bot is sending right now, so their echoes are never mistaken for a human.
        self._outgoing: set[tuple[str, str]] = set()
        self._http = httpx.AsyncClient(timeout=10)

    # ------------------------------------------------------------------ intake
    def handle(self, msg: IncomingMessage) -> None:
        """Called for every message in a webhook. Must return quickly."""
        if msg.is_echo:
            self._handle_echo(msg)
            return
        if not self.store.add_message(msg.user_id, "user", "user", msg.text, msg.mid):
            return  # duplicate delivery
        if self.store.is_paused(msg.user_id) and not self._keywords(msg.text):
            log.info("User %s is with a human; not replying", msg.user_id)
            return
        worker = self._workers.get(msg.user_id)
        if worker is None or worker.done():
            self._workers[msg.user_id] = asyncio.create_task(self._run(msg.user_id))

    @property
    def campaign(self) -> Campaign | None:
        return getattr(self.brain.knowledge, "campaign", None)

    def _keywords(self, text: str) -> list[Keyword]:
        return self.campaign.match(text) if self.campaign else []

    def _handle_echo(self, msg: IncomingMessage) -> None:
        if self.store.is_bot_sent(msg.mid) or (msg.user_id, msg.text.strip()) in self._outgoing:
            return
        if self.campaign and msg.text.strip() in self.campaign.bot_texts():
            return  # a keyword message the agent sent (e.g. the DM after a comment)
        # Not sent by the bot, so a team member replied from the Instagram app: step back.
        if self.store.add_message(msg.user_id, "assistant", "human", msg.text, msg.mid):
            self.store.pause(msg.user_id, self.human_pause_hours)
            log.info("Team member replied to %s; agent paused", msg.user_id)

    # ------------------------------------------------------------------ worker
    async def _run(self, user_id: str) -> None:
        try:
            await asyncio.sleep(self.debounce_seconds)
            # Loop so messages that arrive while Claude is thinking are answered too.
            for _ in range(5):
                history = self.store.history(user_id, self.history_limit)
                if not history or history[-1].role != "user":
                    return
                if time.time() - history[-1].created_at > REPLY_WINDOW_SECONDS:
                    return
                # The messages not answered yet: keywords get their exact resource message.
                pending = []
                for m in reversed(history):
                    if m.role != "user":
                        break
                    pending.insert(0, m)
                keywords: list[Keyword] = []
                needs_brain = False
                for m in pending:
                    found = self._keywords(m.text)
                    keywords += [k for k in found if k not in keywords]
                    needs_brain = needs_brain or not found
                if self.store.is_paused(user_id):
                    needs_brain = False  # a team member has this conversation
                    if not keywords:
                        return
                if not needs_brain:
                    await self._send_keywords(user_id, keywords)
                    continue
                await self.instagram.typing(user_id)
                decision = await self.brain.decide(history)
                if decision and self.campaign and decision.campaign_keyword in self.campaign.keywords:
                    kw = self.campaign.keywords[decision.campaign_keyword]
                    if self.campaign.active() and kw not in keywords:
                        keywords.append(kw)
                await self._send_keywords(user_id, keywords)
                if decision and keywords and not decision.reply.strip() and not decision.handoff:
                    self.store.log_event(user_id, "reply", language=decision.language, intent=decision.intent)
                    continue  # the resource message was the whole answer
                await self._act(user_id, decision, history[-1].text)
        except Exception:
            log.exception("Failed to answer %s", user_id)
        finally:
            self._workers.pop(user_id, None)

    async def _act(self, user_id: str, decision: Decision | None, last_text: str) -> None:
        category = ""
        if decision is None:
            reply, handoff, reason = self.fallback_reply, True, "The AI could not answer this message."
            category = "ai_failure"
            self.store.log_event(user_id, "ai_failure")
        else:
            reply, handoff, reason = decision.reply.strip(), decision.handoff, decision.handoff_reason
            category = decision.escalation_category if decision.escalation_category != "none" else "unknown"
            if not reply:
                reply = self.fallback_reply
            self.store.log_event(user_id, "reply", language=decision.language, intent=decision.intent)
            for course in decision.recommended_courses:
                self.store.log_event(user_id, "recommendation", course=course)
            lead = decision.lead
            if self.store.upsert_lead(user_id, **lead.model_dump()):
                await self.notify(
                    "new_lead",
                    user_id,
                    f"New/updated lead: {lead.name or '?'} | {lead.profession or '-'} | "
                    f"{lead.phone or '-'} | {lead.email or '-'} | interested in: {lead.interest or '-'}",
                )

        chunks = {(user_id, c) for c in split_text(reply)}
        self._outgoing |= chunks
        try:
            mids = await self.instagram.send_text(user_id, reply)
            for mid in mids:
                self.store.mark_bot_sent(mid)
        finally:
            # Echoes can arrive a moment after the send returns; forget the texts a bit later.
            asyncio.get_running_loop().call_later(60, self._outgoing.difference_update, chunks)
        self.store.add_message(user_id, "assistant", "bot", reply, mids[0] if mids else None)

        if handoff:
            self.store.pause(user_id, self.human_pause_hours)
            self.store.log_event(user_id, "handoff", category=category)
            await self.notify(
                "handoff",
                user_id,
                f"Needs a human ({category}): {reason or 'no reason given'}\nLast message: {last_text[:300]}",
            )

    # ------------------------------------------------------------------ keywords
    def _keyword_text(self, user_id: str, kw: Keyword) -> str:
        """The exact resource message the first time; just the link again after that."""
        if self.store.first_keyword_send(user_id, kw.name):
            return kw.dm_reply
        return self.campaign.again(kw)

    async def _send(self, user_id: str, text: str) -> None:
        chunks = {(user_id, c) for c in split_text(text)}
        self._outgoing |= chunks
        try:
            mids = await self.instagram.send_text(user_id, text)
            for mid in mids:
                self.store.mark_bot_sent(mid)
        finally:
            asyncio.get_running_loop().call_later(60, self._outgoing.difference_update, chunks)
        self.store.add_message(user_id, "assistant", "bot", text, mids[0] if mids else None)

    async def _send_keywords(self, user_id: str, keywords: list[Keyword]) -> None:
        for kw in keywords:
            await self._send(user_id, self._keyword_text(user_id, kw))
            self.store.log_event(user_id, "keyword", course=kw.name)

    def handle_comment(self, comment: IncomingComment) -> None:
        """Called for every new comment in a webhook. Must return quickly."""
        if not self.store.new_comment(comment.comment_id):
            return  # duplicate delivery
        keywords = self._keywords(comment.text)
        if not keywords:
            return  # not a keyword: left for the team
        task = asyncio.create_task(self._answer_comment(comment, keywords))
        self._comment_tasks.add(task)
        task.add_done_callback(self._comment_tasks.discard)

    async def _answer_comment(self, comment: IncomingComment, keywords: list[Keyword]) -> None:
        user_id = comment.user_id
        try:
            # 1) Public reply under the comment, 2) then the DM (Instagram allows one per comment).
            await self.instagram.reply_to_comment(comment.comment_id, keywords[0].comment_reply)
            texts = [self._keyword_text(user_id, kw) for kw in keywords]
            dm = "\n\n".join(texts)
            if len(dm) > 1000:  # one private reply only, so it must fit in one message
                dm = texts[0]
            mid = await self.instagram.private_reply(comment.comment_id, dm)
            if mid:
                self.store.mark_bot_sent(mid)
            self.store.add_message(user_id, "assistant", "bot", dm, mid or None)
            for kw in keywords:
                self.store.log_event(user_id, "keyword", course=kw.name)
        except Exception:
            log.exception("Failed to answer comment %s", comment.comment_id)

    # ------------------------------------------------------------------ alerts
    async def notify(self, event: str, user_id: str, text: str) -> None:
        log.info("[%s] %s: %s", event, user_id, text)
        if not self.notify_webhook_url:
            return
        try:
            # "text" makes it work with Slack incoming webhooks; the rest is for Make/Zapier.
            await self._http.post(
                self.notify_webhook_url,
                json={"text": f"[Instagram agent] {text}", "event": event, "user_id": user_id},
            )
        except httpx.HTTPError:
            log.exception("Could not send notification")

    async def drain(self) -> None:
        """Waits for in-flight replies (used on shutdown and in tests)."""
        while self._workers or self._comment_tasks:
            tasks = [*self._workers.values(), *self._comment_tasks]
            await asyncio.gather(*tasks, return_exceptions=True)

    async def aclose(self) -> None:
        await self.drain()
        await self._http.aclose()
