"""The owner's nightly report: what the agent did today and what is not working, sent by email.

Every day at REPORT_TIME (Algiers), the day's numbers and conversations go to Claude, which writes a
short report; it is emailed through Gmail (REPORT_EMAIL + an app password of that account). The very
first time it runs, a report is sent at once, so the owner sees that it works.
"""

import asyncio
import logging
import smtplib
import time
from datetime import datetime, timedelta
from email.message import EmailMessage

from .brain import ALGIERS, Brain
from .store import Message, Store

log = logging.getLogger(__name__)

LAST_SENT_KEY = "report_last_day"
MAX_CHARS_PER_MESSAGE = 400
MAX_FACT_CHARS = 120_000  # keeps one report under ~40k tokens, even on a busy day
WAITING_MINUTES = 15  # a customer with no answer for this long is "left without an answer"


def next_report_at(now: float, report_time: str) -> float:
    """The next moment (timestamp) when the report is due."""
    hour, minute = (int(x) for x in report_time.split(":"))
    local = datetime.fromtimestamp(now, ALGIERS)
    due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if due.timestamp() <= now:
        due += timedelta(days=1)
    return due.timestamp()


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, ALGIERS).strftime("%H:%M")


def _who(m: Message) -> str:
    return {"user": "Customer", "bot": "Agent", "human": "Team", "auto": "Ad (automatic)"}.get(m.source, m.source)


def build_facts(store: Store, since: float, now: float) -> tuple[str, dict]:
    """The numbers and conversations of the period, as text for Claude. Also returns the numbers."""
    days = (now - since) / 86400
    stats = store.stats(days)
    stages = store.stage_counts(since)
    chats = store.chats_since(since)
    waiting = 0
    for messages in chats.values():
        last = next((m for m in reversed(messages) if m.source != "auto"), None)
        if last and last.role == "user" and now - last.created_at > WAITING_MINUTES * 60:
            waiting += 1
    numbers = {
        "People who wrote": stats["conversations"],
        "Messages received": stats["messages_received"],
        "Replies sent by the agent": stats["ai_replies"],
        "Follow-ups sent to silent customers": stats["follow_ups"],
        "Asked how to register / want to register": stages.get("wants_to_register", 0),
        "Said they filled in the registration form": stages.get("filled_form", 0),
        "Said they paid": stages.get("paid", 0),
        "New contacts (name, phone, email or interest)": stats["new_leads"],
        "Passed to the team": stats["handoffs"],
        "Customers still waiting for an answer": waiting,
        "Times the AI could not answer": stats["ai_failures"],
        "Technical errors when sending": stats["send_errors"],
    }
    lines = [f"Period: the last {round((now - since) / 3600)} hours, {_clock(since)} to {_clock(now)} (Algiers time).", "", "NUMBERS"]
    lines += [f"- {k}: {v}" for k, v in numbers.items()]
    if stats["handoff_reasons"]:
        lines.append(f"- Reasons for passing to the team: {stats['handoff_reasons']}")
    if stats["intents"]:
        lines.append(f"- What people asked about (per reply): {stats['intents']}")
    if stats["languages"]:
        lines.append(f"- Languages: {stats['languages']}")
    lines += ["", "CONVERSATIONS"]
    for n, messages in enumerate(chats.values(), 1):
        lines.append(f"--- Customer {n}")
        for m in messages:
            text = m.text.replace("\n", " ")[:MAX_CHARS_PER_MESSAGE]
            lines.append(f"[{_clock(m.created_at)}] {_who(m)}: {text}")
    facts = "\n".join(lines)
    if len(facts) > MAX_FACT_CHARS:
        facts = facts[:MAX_FACT_CHARS] + "\n[... more conversations, cut to keep the report short]"
    return facts, numbers


def send_email(address: str, password: str, subject: str, body: str, to: str = "") -> None:
    msg = EmailMessage()
    msg["From"] = f"Siha Academy agent <{address}>"
    msg["To"] = to or address
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(address, password)
        smtp.send_message(msg)


class Reporter:
    def __init__(self, store: Store, brain: Brain, address: str, password: str, report_time: str = "21:30",
                 send_to: str = ""):
        self.store, self.brain = store, brain
        self.address, self.password, self.report_time = address, password, report_time
        self.send_to = send_to

    async def loop(self) -> None:
        """Runs for the life of the server."""
        if not (self.address and self.password):
            log.info("Nightly report is off (REPORT_EMAIL / REPORT_EMAIL_PASSWORD not set)")
            return
        if not self.store.get_value(LAST_SENT_KEY):
            await self.send_once(first=True)  # right after setup: shows it works
        while True:
            now = time.time()
            due = next_report_at(now, self.report_time)
            # Missed tonight's report because the server restarted right then? Send it now.
            today = datetime.fromtimestamp(now, ALGIERS).date().isoformat()
            if due - now > 23.5 * 3600 and self.store.get_value(LAST_SENT_KEY) != today:
                await self.send_once()
                continue
            await asyncio.sleep(min(due - now, 3600))
            if time.time() >= due:
                await self.send_once()

    async def send_once(self, first: bool = False) -> bool:
        now = time.time()
        day = datetime.fromtimestamp(now, ALGIERS)
        try:
            facts, numbers = build_facts(self.store, now - 86400, now)
            report = await self.brain.write_report(facts)
            if not report:  # Claude failed: still send the numbers
                report = "The AI could not write the analysis tonight. Today's numbers:\n\n" + "\n".join(
                    f"{k}: {v}" for k, v in numbers.items()
                )
            if first:
                report = ("This is your first report (the last 24 hours). From now on you get one every "
                          f"day at {self.report_time}.\n\n") + report
            subject = (f"Instagram agent report {day:%d/%m}: {numbers['People who wrote']} people, "
                       f"{numbers['Replies sent by the agent']} replies")
            await asyncio.to_thread(send_email, self.address, self.password, subject, report, self.send_to)
        except smtplib.SMTPAuthenticationError:
            log.error("Gmail refused the report login: check REPORT_EMAIL and REPORT_EMAIL_PASSWORD")
            self.store.set_value(LAST_SENT_KEY, day.date().isoformat())  # do not retry all night
            return False
        except Exception:
            log.exception("Could not send the nightly report")
            self.store.set_value(LAST_SENT_KEY, day.date().isoformat())
            return False
        self.store.set_value(LAST_SENT_KEY, day.date().isoformat())
        log.info("Nightly report sent")
        return True
