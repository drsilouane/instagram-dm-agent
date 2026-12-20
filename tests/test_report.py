import asyncio
import time
from datetime import datetime

from app import report
from app.brain import ALGIERS
from app.report import LAST_SENT_KEY, Reporter, build_facts, next_report_at
from app.store import Store


class ReportBrain:
    def __init__(self, text="All good today."):
        self.text, self.facts = text, None

    async def write_report(self, facts):
        self.facts = facts
        return self.text


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ALGIERS).timestamp()


def test_next_report_is_tonight_or_tomorrow_at_half_past_nine():
    assert next_report_at(at(20, 15), "21:30") == at(20, 21, 30)
    assert next_report_at(at(20, 21, 30), "21:30") == at(21, 21, 30)
    assert next_report_at(at(20, 23), "21:30") == at(21, 21, 30)


def test_facts_count_people_steps_and_customers_left_waiting():
    store = Store(":memory:")
    store.add_message("a", "user", "user", "كيفاش نسجل؟", "m1")
    store.add_message("a", "assistant", "bot", "هاك الفيديو", "m2")
    store.log_event("a", "reply", language="dz", intent="registration")
    store.log_event("a", "stage", category="wants_to_register")
    store.add_message("b", "user", "user", "I paid", "m3")
    store.log_event("b", "stage", category="paid")
    store.log_event("b", "stage", category="paid")  # same person twice counts once
    facts, numbers = build_facts(store, time.time() - 86400, time.time() + 3600)
    assert numbers["People who wrote"] == 2
    assert numbers["Asked how to register / want to register"] == 1
    assert numbers["Said they paid"] == 1
    assert numbers["Customers still waiting for an answer"] == 1  # b got no answer
    assert "Customer: كيفاش نسجل؟" in facts and "Agent: هاك الفيديو" in facts


def test_first_run_sends_a_report_by_email_once(monkeypatch):
    sent = []
    monkeypatch.setattr(report, "send_email", lambda *args: sent.append(args))
    store, brain = Store(":memory:"), ReportBrain()
    store.add_message("a", "user", "user", "Salam", "m1")
    reporter = Reporter(store, brain, "owner@example.com", "app-password")

    assert asyncio.run(reporter.send_once(first=True))
    address, password, subject, body, to = sent[0]
    assert address == "owner@example.com" and "1 people" in subject
    assert "first report" in body and "All good today." in body
    assert store.get_value(LAST_SENT_KEY) == datetime.now(ALGIERS).date().isoformat()


def test_numbers_are_still_sent_when_the_ai_fails(monkeypatch):
    sent = []
    monkeypatch.setattr(report, "send_email", lambda *args: sent.append(args))
    reporter = Reporter(Store(":memory:"), ReportBrain(text=""), "owner@example.com", "pw")
    asyncio.run(reporter.send_once())
    assert "could not write the analysis" in sent[0][3] and "People who wrote: 0" in sent[0][3]


def test_report_can_go_to_another_address(monkeypatch):
    sent = []
    monkeypatch.setattr(report, "send_email", lambda *args: sent.append(args))
    reporter = Reporter(Store(":memory:"), ReportBrain(), "sender@gmail.com", "pw", send_to="boss@example.com")
    asyncio.run(reporter.send_once())
    assert sent[0][0] == "sender@gmail.com" and sent[0][4] == "boss@example.com"


def test_report_is_off_without_email_settings(monkeypatch):
    monkeypatch.setattr(report, "send_email", lambda *args: (_ for _ in ()).throw(AssertionError("sent")))
    asyncio.run(Reporter(Store(":memory:"), ReportBrain(), "", "").loop())  # returns at once
