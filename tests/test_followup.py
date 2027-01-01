import asyncio
import time
from datetime import datetime, timedelta

import httpx

from app.brain import ALGIERS, build_messages
from app.followup import closing_time, due_time
from tests.test_agent import FakeBrain, decision, make_agent

HOUR = 3600


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ALGIERS).timestamp()


def test_due_times_avoid_the_night_and_the_24_hour_limit():
    assert due_time(at(21, 10), 2) == at(21, 12)
    assert due_time(at(21, 21), 2) == at(22, 9)
    assert due_time(at(21, 0), 2) == at(21, 9)
    assert due_time(at(21, 15), 23) == at(22, 14)
    assert due_time(at(21, 23, 30), 23) == at(22, 21, 30)
    assert due_time(at(21, 8), 23) == at(21, 21, 30)
    for hour in range(24):
        for delay in (2, 23):
            start = at(21, hour)
            assert start + HOUR < due_time(start, delay) < closing_time(start, None)


class SalesBrain(FakeBrain):
    def __init__(self, reply="Any question about the course?"):
        super().__init__()
        self.reply, self.follow_ups = reply, []

    async def follow_up(self, history, number, hours, last, last_call_days=None):
        self.follow_ups.append((number, last))
        if last_call_days is not None:
            self.last_calls = getattr(self, "last_calls", []) + [last_call_days]
        return decision(reply=self.reply)


def silent_chat(brain=None, ad=False, start=None):
    """A customer wrote at 10:00, the bot answered, then silence."""
    agent = make_agent(brain or SalesBrain())
    agent.follow_up_hours = (2, 23, 48, 72)
    start = start or at(21, 10)
    mark = "[Conversation started from an Instagram ad 1]\n" if ad else ""
    agent.store.add_message("u1", "user", "user", mark + "price?", "m1")
    agent.store.add_message("u1", "assistant", "bot", "12,000 DA", "b1")
    agent.store._db.execute("UPDATE messages SET created_at=?", (start,))
    agent.store._db.commit()
    return agent, start


def walk(agent, start, hours):
    """Checks every half hour, with sent messages dated at that moment."""
    async def run():
        for i in range(int(hours * 2)):
            now = start + i * HOUR / 2
            before = agent.store.history("u1", 99)
            await agent.follow_up_once(now)
            if len(agent.store.history("u1", 99)) > len(before):
                agent.store._db.execute("UPDATE messages SET created_at=? WHERE id=(SELECT MAX(id) FROM messages)", (now,))
                agent.store._db.commit()

    asyncio.run(run())


def test_ad_customer_gets_four_follow_ups_then_silence():
    agent, start = silent_chat(ad=True)
    walk(agent, start, 24 * 8)
    assert agent.brain.follow_ups == [(1, False), (2, False), (3, False), (4, True)]
    assert len(agent.instagram.sent) == 4


def test_other_customers_get_two_because_of_the_24_hour_rule():
    agent, start = silent_chat()
    walk(agent, start, 24 * 8)
    assert [n for n, _ in agent.brain.follow_ups] == [1, 2]


def test_a_customer_who_said_no_is_left_alone():
    agent, start = silent_chat(SalesBrain(reply=""), ad=True)
    walk(agent, start, 24 * 8)
    assert len(agent.brain.follow_ups) == 1 and agent.instagram.sent == []


def test_no_follow_up_while_the_team_owes_an_answer_or_the_chat_is_paused():
    agent, start = silent_chat()
    agent.store.log_event("u1", "handoff", category="refund")
    agent.store._db.execute("UPDATE events SET created_at=?", (start + 5,))
    agent.store._db.commit()
    walk(agent, start, 24)
    agent2, start = silent_chat()
    agent2.store.pause("u1", 24 * 365 * 10)
    walk(agent2, start, 24)
    assert agent.brain.follow_ups == agent2.brain.follow_ups == []


def test_team_chats_are_followed_up_only_after_the_pause():
    agent, start = silent_chat()
    agent.store.add_message("u1", "assistant", "human", "Any question?", "h1")
    agent.store._db.execute("UPDATE messages SET created_at=? WHERE mid='h1'", (start + HOUR,))
    agent.store._db.commit()
    agent.store.pause("u1", 12)  # as when the owner replies from the Instagram app
    walk(agent, start, 3)
    assert agent.brain.follow_ups == []  # paused: the owner is talking
    agent.store._db.execute("UPDATE users SET paused_until=0")
    agent.store._db.commit()
    walk(agent, start + 14 * HOUR, 10)
    assert agent.brain.follow_ups  # after the pause the agent may take over again


def test_an_answer_starts_the_count_again():
    agent, start = silent_chat(ad=True)
    walk(agent, start, 4)
    agent.store.add_message("u1", "user", "user", "ok thanks, and the level?", "m2")
    agent.store.add_message("u1", "assistant", "bot", "Step by step", "b2")
    agent.store._db.execute("UPDATE messages SET created_at=? WHERE mid IN ('m2','b2')", (start + 5 * HOUR,))
    agent.store._db.commit()
    walk(agent, start + 5 * HOUR, 4)
    assert [n for n, _ in agent.brain.follow_ups] == [1, 1]


def test_after_downtime_only_one_message_is_sent():
    agent, start = silent_chat(ad=True)

    async def run():
        for i in range(4):
            await agent.follow_up_once(start + 49 * HOUR + i * 300)

    asyncio.run(run())
    assert agent.brain.follow_ups == [(3, False)] and len(agent.instagram.sent) == 1


def test_instagram_refusal_stops_the_follow_ups():
    agent, start = silent_chat(ad=True)

    async def refuse(user_id, text):
        request = httpx.Request("POST", "https://x")
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(400, request=request))

    agent.instagram.send_text = refuse
    walk(agent, start, 24 * 8)
    assert len(agent.brain.follow_ups) == 1
    assert agent.store.stats(3650)["follow_ups"] == 0


def test_follow_up_request_ends_with_our_note():
    from app.brain import Brain
    from app.knowledge import load_knowledge
    agent, _ = silent_chat()
    agent.store.add_message("u1", "assistant", "auto", "ad text", "a1")
    brain, seen = Brain(None, "m", "low", load_knowledge("knowledge")), []

    async def ask(messages):
        seen.extend(messages)

    brain._ask = ask
    asyncio.run(brain.follow_up(agent.store.history("u1", 9), 2, 23, False))
    assert [m["role"] for m in seen] == ["user", "assistant", "user"]
    assert "number 2" in seen[-1]["content"] and "automatic ad message above" not in seen[-1]["content"]


def test_one_last_chance_message_before_the_offer_ends():
    agent, start = silent_chat(ad=True, start=at(29, 10))  # offer now ends Jan 2
    agent.follow_up_hours = (2,)
    walk(agent, start, 60)
    assert getattr(agent.brain, "last_calls", []) == [2]  # once only, on Dec 31 (2 days left)


def test_no_last_chance_when_the_offer_is_far():
    agent, start = silent_chat(ad=True, start=at(21, 10))
    agent.follow_up_hours = (2,)
    walk(agent, start, 40)
    assert not getattr(agent.brain, "last_calls", [])
