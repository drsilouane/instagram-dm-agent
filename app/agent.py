"""Coordinates everything: stores messages, waits for bursts, asks Claude, replies, alerts the team."""

import asyncio
import logging
import time
from datetime import date, datetime, timedelta

import httpx

from .brain import ALGIERS, Brain, Decision
from .followup import DAY_ENDS, DAY_STARTS, closing_time, due_time
from .campaign import Campaign, Keyword, is_stop_request
from .instagram import IncomingComment, IncomingMessage, InstagramClient, split_text
from .store import Message, Store, WaitingChat
from .voice import VOICE, with_transcripts

log = logging.getLogger(__name__)

REPLY_WINDOW_SECONDS = 24 * 3600  # Instagram only allows automated replies within 24h
OPT_OUT_HOURS = 24 * 365 * 10  # someone who writes STOP is not messaged again
STOP_CONFIRMATION = "Bien reçu, nous ne vous écrirons plus. Merci ! 🙏 / تم، ما راح نبعثلكش رسائل أخرى، شكراً! 🙏"
AUTO_REPLY_SECONDS = 5  # a reply this soon after the customer's message was not typed by a person
AUTO_BURST_SECONDS = 2
FOLLOW_UP_CHECK_SECONDS = 300
LAST_CALL_DAYS = 2  # a last-chance message when the offer ends within this many days
LAST_CALL_QUIET_HOURS = 20  # never right after another message from us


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
        follow_up_hours: tuple[float, ...] = (),
        groq_api_key: str = "",
    ):
        self.store = store
        self.brain = brain
        self.instagram = instagram
        self.debounce_seconds = debounce_seconds
        self.human_pause_hours = human_pause_hours
        self.history_limit = history_limit
        self.fallback_reply = fallback_reply
        self.notify_webhook_url = notify_webhook_url
        self.follow_up_hours = follow_up_hours
        self.groq_api_key = groq_api_key
        self._voice_tasks: set[asyncio.Task] = set()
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
        if VOICE.search(msg.text):  # listen first (takes a few seconds), then handle as text
            task = asyncio.create_task(self._handle_voice(msg))
            self._voice_tasks.add(task)
            task.add_done_callback(self._voice_tasks.discard)
            return
        self._handle_text(msg)

    async def _handle_voice(self, msg: IncomingMessage) -> None:
        try:
            text = await with_transcripts(self._http, self.groq_api_key, msg.text)
        except Exception:
            log.exception("Voice note handling failed")
            text = VOICE.sub("[The user sent a voice note that could not be listened to]", msg.text)
        self._handle_text(IncomingMessage(msg.user_id, msg.mid, text, msg.is_echo))

    def _handle_text(self, msg: IncomingMessage) -> None:
        if not self.store.add_message(msg.user_id, "user", "user", msg.text, msg.mid):
            return  # duplicate delivery
        if is_stop_request(msg.text):
            self.store.pause(msg.user_id, OPT_OUT_HOURS)
            self.store.log_event(msg.user_id, "opt_out")
            task = asyncio.create_task(self._send(msg.user_id, STOP_CONFIRMATION))
            self._comment_tasks.add(task)  # background sends are awaited on shutdown too
            task.add_done_callback(self._comment_tasks.discard)
            return
        if self.store.is_paused(msg.user_id) and not self._keywords(msg.text):
            log.info("User %s is with a human (a reply was sent from the Instagram app); not replying", msg.user_id)
            return
        worker = self._workers.get(msg.user_id)
        if worker is None or worker.done():
            self._workers[msg.user_id] = asyncio.create_task(self._run(msg.user_id))

    @property
    def campaign(self) -> Campaign | None:
        return getattr(self.brain.knowledge, "campaign", None)

    def _keywords(self, text: str, media_id: str | None = None) -> list[Keyword]:
        return self.campaign.match(text, media_id=media_id) if self.campaign else []

    def _handle_echo(self, msg: IncomingMessage) -> None:
        if self.store.is_bot_sent(msg.mid) or (msg.user_id, msg.text.strip()) in self._outgoing:
            return
        if self.campaign and msg.text.strip() in self.campaign.bot_texts():
            return  # a keyword message the agent sent (e.g. the DM after a comment)
        previous = self.store.history(msg.user_id, 2)
        if self._is_automatic(previous):
            # Kept in the history so the agent does not repeat it, but nobody took over.
            if self.store.add_message(msg.user_id, "assistant", "auto", msg.text, msg.mid):
                log.info("Automatic ad reply to %s; agent stays on", msg.user_id)
                if len(previous) == 1 and previous[0].source == "human":
                    self.store.resume(msg.user_id)  # the greeting's first message looked human
            return
        # Not sent by the bot, so a team member replied from the Instagram app: step back.
        if self.store.add_message(msg.user_id, "assistant", "human", msg.text, msg.mid):
            self.store.pause(msg.user_id, self.human_pause_hours)
            log.info("Team member replied to %s; agent paused", msg.user_id)

    def _is_automatic(self, previous: list[Message]) -> bool:
        """Instagram ads answer by themselves, within a second or two: too fast for a person.

        `previous` holds the last two messages of the chat, before the one being checked.
        """
        if not previous:
            return False
        last, age = previous[-1], time.time() - previous[-1].created_at
        if last.source in ("user", "auto"):
            return age < AUTO_REPLY_SECONDS
        # A new chat that opens with a burst from our side is an ad greeting in several parts.
        return len(previous) == 1 and last.source == "human" and age < AUTO_BURST_SECONDS

    # ------------------------------------------------------------------ worker
    async def _run(self, user_id: str) -> None:
        try:
            await asyncio.sleep(self.debounce_seconds)
            # Loop so messages that arrive while Claude is thinking are answered too.
            for _ in range(5):
                history = self.store.history(user_id, self.history_limit)
                # An ad's automatic reply does not count as an answer: the customer still gets ours.
                last = next((m for m in reversed(history) if m.source != "auto"), None)
                if last is None or last.role != "user":
                    return
                if time.time() - last.created_at > REPLY_WINDOW_SECONDS:
                    return
                # The messages not answered yet: keywords get their exact resource message.
                pending = []
                for m in reversed(history):
                    if m.source == "auto":
                        continue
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
                await self._act(user_id, decision, last.text)
        except Exception:
            log.exception("Failed to answer %s", user_id)
            self.store.log_event(user_id, "error")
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
            if decision.stage != "none":
                self.store.log_event(user_id, "stage", category=decision.stage)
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

        await self._send(user_id, reply)

        if handoff:
            self.store.pause(user_id, self.human_pause_hours)
            self.store.log_event(user_id, "handoff", category=category)
            await self.notify(
                "handoff",
                user_id,
                f"Needs a human ({category}): {reason or 'no reason given'}\nLast message: {last_text[:300]}",
            )

    async def _send(self, user_id: str, reply: str) -> None:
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

    # -------------------------------------------------------------- follow-ups
    async def follow_up_loop(self) -> None:
        """Runs for the life of the server; checks every few minutes who went silent."""
        while self.follow_up_hours:
            await asyncio.sleep(FOLLOW_UP_CHECK_SECONDS)
            try:
                await self.follow_up_once()
            except Exception:
                log.exception("Follow-up check failed")

    async def follow_up_once(self, now: float | None = None) -> None:
        now = now or time.time()
        offer_end = self._offer_ending(now)
        for chat in self.store.waiting_chats(now - 8 * 24 * 3600):
            if chat.user_id in self._workers:
                continue
            closes = closing_time(chat.last_user_at, self.store.ad_message_at(chat.user_id))
            if now >= closes:
                continue
            if offer_end and self._last_call_due(chat, now, offer_end):
                await self._last_call(chat, now, offer_end)
                continue
            if chat.steps >= len(self.follow_up_hours):
                continue
            due = [due_time(chat.last_user_at, h) for h in self.follow_up_hours]
            # If several are overdue (the server was off), only the latest one is sent.
            ready = [i for i, t in enumerate(due) if t <= now and i >= chat.steps]
            if not ready or now - chat.last_sent_at < min(self.follow_up_hours) * 3600 * 0.9:
                continue
            await self._follow_up(chat, ready[-1], (now - chat.last_user_at) / 3600)

    def _offer_ending(self, now: float) -> date | None:
        """The last day of the current offer, when it is at most LAST_CALL_DAYS away."""
        today = datetime.fromtimestamp(now, ALGIERS).date()
        ends = [p["valid_until"] for p in self.brain.knowledge.promotions
                if isinstance(p.get("valid_until"), date) and p["valid_until"] >= today]
        end = min(ends, default=None)
        return end if end and end - today <= timedelta(days=LAST_CALL_DAYS) else None

    def _last_call_due(self, chat: WaitingChat, now: float, end: date) -> bool:
        if self.store.get_value(f"last_call:{chat.user_id}:{end}"):
            return False
        if now - chat.last_sent_at < LAST_CALL_QUIET_HOURS * 3600:
            return False
        return DAY_STARTS <= datetime.fromtimestamp(now, ALGIERS).time() < DAY_ENDS

    async def _last_call(self, chat: WaitingChat, now: float, end: date) -> None:
        """One last-chance message per customer before the offer ends (at most once)."""
        user_id = chat.user_id
        self.store.set_value(f"last_call:{user_id}:{end}", "1")  # before sending: never twice
        days = (end - datetime.fromtimestamp(now, ALGIERS).date()).days
        history = self.store.history(user_id, self.history_limit)
        decision = await self.brain.follow_up(history, 0, (now - chat.last_user_at) / 3600, True, last_call_days=days)
        if decision is None or not decision.reply.strip():
            return
        if await self._send_follow_up(user_id, history, decision.reply.strip()):
            self.store.log_event(user_id, "follow_up", language=decision.language)
            log.info("Last-chance message sent to %s", user_id)

    async def _send_follow_up(self, user_id: str, history: list[Message], reply: str) -> bool:
        current = self.store.history(user_id, 1)[-1]
        if self.store.is_paused(user_id) or current != history[-1]:
            return False  # someone wrote while Claude was thinking
        try:
            await self._send(user_id, reply)
        except httpx.HTTPStatusError as e:
            log.warning("Instagram refused a follow-up to %s (%s)", user_id, e.response.status_code)
            return False
        return True

    async def _follow_up(self, chat: WaitingChat, step: int, hours: float) -> None:
        user_id, total = chat.user_id, len(self.follow_up_hours)
        # Counted before sending: a crash may lose a follow-up but can never send it twice.
        self.store.set_follow_up_steps(user_id, chat.last_user_id, step + 1)
        history = self.store.history(user_id, self.history_limit)
        decision = await self.brain.follow_up(history, step + 1, hours, step + 1 == total)
        if decision is None:
            return
        reply = decision.reply.strip()
        if not reply:
            log.info("No follow-up needed for %s", user_id)
            self.store.set_follow_up_steps(user_id, chat.last_user_id, total)
            return
        current = self.store.history(user_id, 1)[-1]
        if self.store.is_paused(user_id) or current != history[-1]:
            return  # someone wrote while Claude was thinking
        try:
            await self._send(user_id, reply)
        except httpx.HTTPStatusError as e:
            log.warning("Instagram refused follow-up %s to %s (%s)", step + 1, user_id, e.response.status_code)
            if e.response.status_code == 400:  # outside the allowed time: later ones would fail too
                self.store.set_follow_up_steps(user_id, chat.last_user_id, total)
            return
        self.store.log_event(user_id, "follow_up", language=decision.language)
        log.info("Follow-up %s sent to %s", step + 1, user_id)

    # ------------------------------------------------------------------ keywords
    def _keyword_text(self, user_id: str, kw: Keyword) -> str:
        """The exact resource message the first time; just the link again after that."""
        if self.store.first_keyword_send(user_id, kw.name):
            return kw.dm_reply
        return self.campaign.again(kw)

    async def _send_keywords(self, user_id: str, keywords: list[Keyword]) -> None:
        for kw in keywords:
            await self._send(user_id, self._keyword_text(user_id, kw))
            self.store.log_event(user_id, "keyword", course=kw.name)

    def handle_comment(self, comment: IncomingComment) -> None:
        """Called for every new comment in a webhook. Must return quickly."""
        if not self.store.new_comment(comment.comment_id):
            return  # duplicate delivery
        keywords = self._keywords(comment.text, comment.media_id)
        log.info("Comment %s on post %s: keywords %s", comment.comment_id, comment.media_id,
                 [k.name for k in keywords] or "none")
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

    # ------------------------------------------------------------------ catch-up
    async def backfill_comments(self, media_id: str, dry_run: bool = True) -> dict:
        """Answers keyword comments on a post that were written before the keyword went live.

        Skips comments already handled, people who already got that keyword, and comments older than
        7 days (Instagram allows a private reply only within 7 days). dry_run only counts.
        """
        if not self.campaign:
            return {"error": "no campaign"}
        cutoff = time.time() - 7 * 24 * 3600
        plan: list[tuple[str, str, Keyword]] = []
        counts = {"comments": 0, "keyword_comments": 0, "already_handled": 0, "too_old": 0, "failed": 0}
        for c in await self.instagram.list_comments(media_id):
            counts["comments"] += 1
            author = (c.get("from") or {}).get("id", "")
            text = c.get("text", "")
            if not author or not text:
                continue
            keywords = self.campaign.match(text, media_id=media_id)
            if not keywords:
                continue
            counts["keyword_comments"] += 1
            kw = keywords[0]
            if self.store.comment_seen(c["id"]) or self.store.keyword_already_sent(author, kw.name):
                counts["already_handled"] += 1
                continue
            stamp = datetime.strptime(c["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
            if stamp < cutoff:
                counts["too_old"] += 1
                continue
            plan.append((c["id"], author, kw))
        if dry_run:
            return {"dry_run": True, "would_message": len(plan), **counts}
        for comment_id, user_id, kw in plan:
            try:
                await self.instagram.reply_to_comment(comment_id, kw.comment_reply)
                mid = await self.instagram.private_reply(comment_id, self._keyword_text(user_id, kw))
                if mid:
                    self.store.mark_bot_sent(mid)
                self.store.new_comment(comment_id)
                self.store.log_event(user_id, "keyword", course=kw.name)
            except Exception:
                counts["failed"] += 1
                log.exception("Catch-up failed for comment %s", comment_id)
        return {"dry_run": False, "messaged": len(plan) - counts["failed"], **counts}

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
