"""Web server: the URL Meta sends Instagram messages to, plus a few admin endpoints."""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager

import anthropic
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from .agent import Agent
from .brain import Brain
from .config import Settings
from .instagram import InstagramClient, parse_comments, parse_events, signature_problem, verify_signature
from .knowledge import KnowledgeError, load_knowledge
from .report import Reporter, build_facts
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("instagram-agent")


def build_agent(settings: Settings) -> Agent:
    return Agent(
        store=Store(settings.database_path),
        brain=Brain(
            client=anthropic.AsyncAnthropic(),  # reads ANTHROPIC_API_KEY
            model=settings.claude_model,
            effort=settings.claude_effort,
            knowledge=load_knowledge(settings.knowledge_dir),  # stops startup on a broken file
        ),
        instagram=InstagramClient(
            settings.access_token, settings.ig_account_id, settings.graph_host, settings.graph_version
        ),
        debounce_seconds=settings.debounce_seconds,
        human_pause_hours=settings.human_pause_hours,
        history_limit=settings.history_limit,
        fallback_reply=settings.fallback_reply,
        notify_webhook_url=settings.notify_webhook_url,
        follow_up_hours=settings.follow_up_hours,
        groq_api_key=settings.groq_api_key,
    )


def create_app(settings: Settings | None = None, agent: Agent | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.agent = agent or build_agent(settings)
        follow_ups = asyncio.create_task(app.state.agent.follow_up_loop())
        reporter = Reporter(app.state.agent.store, app.state.agent.brain, settings.report_email,
                            settings.report_email_password, settings.report_time,
                            send_to=settings.report_to)
        reports = asyncio.create_task(reporter.loop())
        yield
        follow_ups.cancel()
        reports.cancel()
        await app.state.agent.aclose()
        await app.state.agent.instagram.aclose()

    app = FastAPI(title="Instagram DM agent", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"ok": True}

    # Meta calls this once when you register the webhook URL.
    @app.get("/webhook", response_class=PlainTextResponse)
    async def verify(
        mode: str = Query("", alias="hub.mode"),
        token: str = Query("", alias="hub.verify_token"),
        challenge: str = Query("", alias="hub.challenge"),
    ):
        if mode == "subscribe" and settings.verify_token and token == settings.verify_token:
            return challenge
        raise HTTPException(status_code=403, detail="Verification failed")

    # Meta calls this for every new message.
    @app.post("/webhook")
    async def receive(request: Request, x_hub_signature_256: str | None = Header(None)):
        body = await request.body()
        if not verify_signature(settings.app_secret, body, x_hub_signature_256):
            log.warning("Webhook refused: %s", signature_problem(settings.app_secret, body, x_hub_signature_256))
            raise HTTPException(status_code=401, detail="Bad signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid JSON")
        for msg in parse_events(payload):
            request.app.state.agent.handle(msg)
        for comment in parse_comments(payload):
            request.app.state.agent.handle_comment(comment)
        return {"ok": True}  # answer fast; replies are sent in the background

    def _check_admin(token: str | None) -> None:
        if not settings.admin_token or token != f"Bearer {settings.admin_token}":
            raise HTTPException(status_code=401, detail="Unauthorized")

    @app.get("/admin/leads")
    async def leads(request: Request, authorization: str | None = Header(None)):
        _check_admin(authorization)
        return request.app.state.agent.store.leads()

    @app.get("/admin/stats")
    async def stats(request: Request, days: float = 30, authorization: str | None = Header(None)):
        """Conversations, replies, handoffs, languages, intents and recommended courses."""
        _check_admin(authorization)
        return request.app.state.agent.store.stats(days)

    @app.get("/admin/report", response_class=PlainTextResponse)
    async def report_facts(request: Request, hours: float = 12, authorization: str | None = Header(None)):
        """Numbers and conversations of the last hours, as text, for the twice-daily report in Claude."""
        _check_admin(authorization)
        now = time.time()
        facts, _ = build_facts(request.app.state.agent.store, now - hours * 3600, now)
        return facts

    @app.get("/admin/quick-replies")
    async def quick_replies(request: Request, authorization: str | None = Header(None)):
        _check_admin(authorization)
        return request.app.state.agent.brain.knowledge.quick_replies

    @app.post("/admin/reload-knowledge")
    async def reload_knowledge(request: Request, authorization: str | None = Header(None)):
        """Re-reads the knowledge folder (prices, FAQ...) without restarting."""
        _check_admin(authorization)
        try:
            knowledge = load_knowledge(settings.knowledge_dir)
        except KnowledgeError as e:
            raise HTTPException(status_code=400, detail=str(e))
        request.app.state.agent.brain.set_knowledge(knowledge)
        return {"ok": True, "courses": knowledge.course_ids}

    @app.post("/admin/backfill-comments/{media_id}")
    async def backfill_comments(media_id: str, request: Request, dry_run: bool = True,
                                authorization: str | None = Header(None)):
        """Answers keyword comments written before the keyword went live. dry_run=true only counts."""
        _check_admin(authorization)
        return await request.app.state.agent.backfill_comments(media_id, dry_run=dry_run)

    @app.post("/admin/resume/{user_id}")
    async def resume(user_id: str, request: Request, authorization: str | None = Header(None)):
        """Give a conversation back to the agent before the pause runs out."""
        _check_admin(authorization)
        request.app.state.agent.store.resume(user_id)
        return {"ok": True}

    return app


app = create_app()
