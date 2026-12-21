import asyncio
import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.agent import Agent
from app.brain import Decision, Lead, build_messages
from app.config import Settings
from app.instagram import IncomingMessage, parse_events, signature_problem, split_text, verify_signature
from app.main import create_app
from app.knowledge import load_knowledge
from app.store import Message, Store

KNOWLEDGE = load_knowledge("knowledge")


def decision(reply="Hi! Our next course starts in March.", handoff=False, category="none", reason="",
             lead=None, courses=None, language="en", intent="general_info"):
    return Decision(
        reply=reply, language=language, intent=intent, recommended_courses=courses or [],
        handoff=handoff, escalation_category=category, handoff_reason=reason,
        lead=lead or Lead(name="", phone="", email="", profession="", interest=""),
    )


class FakeBrain:
    def __init__(self, decision=None, fail=False):
        self.calls: list[list[Message]] = []
        self.decision = decision
        self.fail = fail
        self.knowledge = KNOWLEDGE

    async def decide(self, history):
        self.calls.append(history)
        if self.fail:
            return None
        return self.decision or decision()


class FakeInstagram:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send_text(self, user_id, text):
        self.sent.append((user_id, text))
        return [f"bot-mid-{len(self.sent)}"]

    async def typing(self, user_id):
        pass

    async def aclose(self):
        pass


def make_agent(brain=None, **kw):
    store = Store(":memory:")
    agent = Agent(
        store,
        brain or FakeBrain(),
        FakeInstagram(),
        debounce_seconds=kw.get("debounce", 0.05),
        human_pause_hours=12,
        history_limit=30,
        fallback_reply="A team member will reply soon.",
    )
    agent.notifications = []

    async def notify(event, user_id, text):
        agent.notifications.append((event, user_id, text))

    agent.notify = notify
    return agent


def msg(text, mid, user="u1", echo=False):
    return IncomingMessage(user_id=user, mid=mid, text=text, is_echo=echo)


def test_burst_of_messages_gets_one_reply():
    async def run():
        agent = make_agent()
        agent.handle(msg("hi", "m1"))
        agent.handle(msg("how much is the course?", "m2"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert len(agent.instagram.sent) == 1
    assert len(agent.brain.calls) == 1
    assert [m.text for m in agent.brain.calls[0]] == ["hi", "how much is the course?"]


def test_duplicate_webhook_is_ignored():
    async def run():
        agent = make_agent()
        agent.handle(msg("hi", "m1"))
        agent.handle(msg("hi", "m1"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert len(agent.store.history("u1", 10)) == 2  # user + bot


def test_human_reply_pauses_agent_but_bot_echo_does_not():
    async def run():
        agent = make_agent()
        agent.handle(msg("hi", "m1"))
        await agent.drain()
        agent.handle(msg("Hi! Our next course starts in March.", "bot-mid-1", echo=True))
        assert not agent.store.is_paused("u1")
        agent.handle(msg("Hello, it's Sara from the team", "human-1", echo=True))
        assert agent.store.is_paused("u1")
        agent.handle(msg("thanks Sara", "m2"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert len(agent.instagram.sent) == 1  # nothing sent after the human took over


def age_messages(agent, seconds):
    """Pretends everything stored so far happened earlier."""
    with agent.store._db:
        agent.store._db.execute("UPDATE messages SET created_at = created_at - ?", (seconds,))


def test_ad_auto_reply_does_not_pause_the_agent():
    async def run():
        agent = make_agent()
        agent.handle(msg("What are the prices?", "m1"))
        agent.handle(msg("Automatic answer 1", "ad-1", echo=True))
        agent.handle(msg("Automatic answer 2", "ad-2", echo=True))
        await agent.drain()
        assert len(agent.instagram.sent) == 1  # our reply comes on top of the ad's
        sent = build_messages(agent.brain.calls[0])
        assert sent[-1]["role"] == "user" and "System note" in sent[-1]["content"]
        assert not agent.store.is_paused("u1")
        age_messages(agent, 60)
        agent.handle(msg("And is there a certificate?", "m2"))
        await agent.drain()
        assert len(agent.instagram.sent) == 2
        age_messages(agent, 60)
        agent.handle(msg("Hello, it's Sara", "human-1", echo=True))
        assert agent.store.is_paused("u1")  # a real person still takes over

    asyncio.run(run())


def test_ad_greeting_in_several_parts_does_not_pause_a_new_chat():
    async def run():
        agent = make_agent()
        for i in range(6):
            agent.handle(msg(f"Greeting part {i}", f"ad-{i}", echo=True))
        assert not agent.store.is_paused("u1")
        agent.handle(msg("Salam, chhal?", "m1"))
        await agent.drain()
        assert len(agent.instagram.sent) == 1

    asyncio.run(run())


def test_slow_reply_is_a_team_member():
    async def run():
        agent = make_agent()
        agent.store.add_message("u1", "user", "user", "hi", "m1")
        age_messages(agent, 10)
        agent.handle(msg("Hello, it's Sara", "human-1", echo=True))
        assert agent.store.is_paused("u1")

    asyncio.run(run())


def test_handoff_pauses_and_notifies():
    d = decision(
        reply="I'll ask the team to help you with your refund.", handoff=True, category="refund",
        reason="Refund request",
        lead=Lead(name="Amal", phone="0550000000", email="", profession="dentist", interest="Dental English"),
    )

    async def run():
        agent = make_agent(FakeBrain(d))
        agent.handle(msg("I want a refund", "m1"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert agent.store.is_paused("u1")
    events = [e for e, _, _ in agent.notifications]
    assert events == ["new_lead", "handoff"]
    lead = agent.store.leads()[0]
    assert lead["phone"] == "0550000000" and lead["profession"] == "dentist"
    assert agent.store.stats()["handoff_reasons"] == {"refund": 1}


def test_claude_failure_sends_fallback_and_hands_off():
    async def run():
        agent = make_agent(FakeBrain(fail=True))
        agent.handle(msg("hello", "m1"))
        await agent.drain()
        return agent

    agent = asyncio.run(run())
    assert agent.instagram.sent == [("u1", "A team member will reply soon.")]
    assert agent.store.is_paused("u1")


def test_parse_events_handles_text_echo_attachments_and_ads():
    payload = {
        "object": "instagram",
        "entry": [
            {
                "messaging": [
                    {"sender": {"id": "cust"}, "recipient": {"id": "acad"},
                     "message": {"mid": "a", "text": "price?", "referral": {"ad_id": "123"}}},
                    {"sender": {"id": "acad"}, "recipient": {"id": "cust"},
                     "message": {"mid": "b", "text": "Hi", "is_echo": True}},
                    {"sender": {"id": "cust"}, "recipient": {"id": "acad"},
                     "message": {"mid": "c", "attachments": [{"type": "audio"}]}},
                    {"sender": {"id": "cust"}, "recipient": {"id": "acad"}, "read": {"mid": "a"}},
                ]
            }
        ],
    }
    events = parse_events(payload)
    assert [(e.user_id, e.is_echo) for e in events] == [("cust", False), ("cust", True), ("cust", False)]
    assert "ad 123" in events[0].text and "price?" in events[0].text
    assert "voice note" in events[2].text


def test_build_messages_merges_and_starts_with_user():
    hist = [
        Message("assistant", "old bot msg", 0, "bot"),
        Message("user", "a", 0, "user"),
        Message("user", "b", 0, "user"),
        Message("assistant", "hello", 0, "human"),
    ]
    out = build_messages(hist)
    assert out[0] == {"role": "user", "content": "a\nb"}
    assert out[1]["content"].startswith("[Sent by a team member]")


def test_split_text_respects_limit():
    chunks = split_text("word " * 600)
    assert all(len(c) <= 1000 for c in chunks) and len(chunks) == 3


def test_signature():
    body = b'{"x":1}'
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_signature("secret", body, sig)
    assert not verify_signature("secret", body, "sha256=bad")
    assert not verify_signature("secret", body, None)


def test_signature_problem_never_shows_the_secret():
    good = "0123456789abcdef" * 2
    assert "empty" in signature_problem("", b"x", "sha256=bad")
    assert "no X-Hub-Signature-256" in signature_problem(good, b"x", None)
    assert "unexpected format" in signature_problem(good, b"x", "md5=bad")
    assert "right format" in signature_problem(good, b"x", "sha256=bad")
    wrong = signature_problem("EAAtoken", b"x", "sha256=bad")
    assert "8 characters" in wrong and "EAAtoken" not in wrong
    assert good not in signature_problem(good, b"x", "sha256=bad")


def test_webhook_endpoints():
    settings = Settings(verify_token="vt", app_secret="secret", admin_token="adm", database_path=":memory:")
    agent = make_agent()
    with TestClient(create_app(settings, agent)) as client:
        r = client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"})
        assert r.status_code == 200 and r.text == "42"
        assert client.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no"}).status_code == 403

        body = json.dumps({"object": "instagram", "entry": [{"messaging": [
            {"sender": {"id": "cust"}, "recipient": {"id": "acad"}, "message": {"mid": "z", "text": "hi"}}
        ]}]}).encode()
        assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401
        sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        assert client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200

        assert client.get("/admin/leads").status_code == 401
        auth = {"Authorization": "Bearer adm"}
        assert client.get("/admin/leads", headers=auth).status_code == 200
        assert client.get("/admin/stats", headers=auth).json()["conversations"] >= 0
        assert set(client.get("/admin/quick-replies", headers=auth).json()["welcome"]) == {"en", "fr", "ar", "dz"}
        assert client.get("/admin/report").status_code == 401
        report = client.get("/admin/report", params={"hours": 12}, headers=auth)
        assert report.status_code == 200 and "last 12 hours" in report.text and "People who wrote" in report.text
    assert agent.instagram.sent and agent.instagram.sent[0][0] == "cust"


def test_customer_photo_is_shown_to_claude_with_a_fallback():
    import asyncio as _a
    from types import SimpleNamespace
    from app.brain import Brain, add_photos
    payload = {"object": "instagram", "entry": [{"messaging": [{
        "sender": {"id": "c"}, "recipient": {"id": "us"},
        "message": {"mid": "m1", "attachments": [{"type": "image", "payload": {"url": "https://cdn.example/form.jpg"}}]}}]}]}
    text = parse_events(payload)[0].text
    assert text == "[The user sent a photo: https://cdn.example/form.jpg]"
    msgs = add_photos(build_messages([Message("user", text, 0, "user")]))
    assert msgs[0]["content"][0] == {"type": "image", "source": {"type": "url", "url": "https://cdn.example/form.jpg"}}

    calls = []
    brain = Brain(client=SimpleNamespace(), model="m", effort="medium", knowledge=load_knowledge("knowledge"))
    async def fake_ask(messages):
        calls.append(messages)
        return None if len(calls) == 1 else "ok"
    brain._ask = fake_ask
    assert _a.run(brain.decide([Message("user", text, 0, "user")])) == "ok"
    assert isinstance(calls[0][-1]["content"], list) and isinstance(calls[1][-1]["content"], str)
