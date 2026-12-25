"""The conversation engine: one Claude call per reply.

Claude reads the conversation and the academy's knowledge files, and returns structured output:
the reply, the detected language, the intent, any course it recommended, whether a human must take
over (and why), and lead details. Language detection, recommendation and escalation decisions all
come from this single call, which keeps replies fast.
"""

import json
import re
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Literal

import anthropic
from pydantic import BaseModel, ValidationError

from .knowledge import Knowledge
from .store import Message

log = logging.getLogger(__name__)

Language = Literal["en", "fr", "ar", "dz", "other"]
Intent = Literal[
    "greeting", "general_info", "course_details", "pricing", "registration", "payment",
    "certification", "recommendation", "technical_support", "complaint", "human_request", "other",
]
Stage = Literal["none", "wants_to_register", "filled_form", "paid"]
EscalationCategory = Literal[
    "none", "complaint", "refund", "payment_or_access", "discount", "registration_unusual",
    "registration_link", "accreditation", "partnership", "instructor", "testimonials",
    "human_request", "unknown",
]


class Lead(BaseModel):
    name: str
    phone: str
    email: str
    profession: str
    interest: str


class Decision(BaseModel):
    reply: str
    language: Language
    intent: Intent
    recommended_courses: list[str]
    handoff: bool
    escalation_category: EscalationCategory
    handoff_reason: str
    lead: Lead
    stage: Stage = "none"
    campaign_keyword: str = "none"  # a keyword resource the system should send, or "none"


def decision_schema(course_ids: list[str], keywords: list[str] | None = None) -> dict:
    schema = {
        "type": "object",
        "properties": {
            "reply": {"type": "string", "description": "The Instagram DM to send, in the person's language."},
            "language": {
                "type": "string",
                "enum": list(Language.__args__),
                "description": "Language of the person's last message: en, fr, ar (Modern Standard Arabic), "
                "dz (Algerian Darija, in Arabic or Latin letters, including Darija mixed with French), other.",
            },
            "intent": {"type": "string", "enum": list(Intent.__args__)},
            "recommended_courses": {
                "type": "array",
                "items": {"type": "string", "enum": course_ids},
                "description": "Course ids you recommended in this reply, or an empty list.",
            },
            "handoff": {"type": "boolean", "description": "True when the human team must take over."},
            "escalation_category": {"type": "string", "enum": list(EscalationCategory.__args__)},
            "handoff_reason": {"type": "string", "description": "One line for the team, empty if no handoff."},
            "stage": {
                "type": "string",
                "enum": list(Stage.__args__),
                "description": "Furthest registration step the person has told us about in this conversation: "
                "wants_to_register (asked how to register or said they want to), filled_form (said they "
                "filled in the registration form), paid (said they paid). none otherwise.",
            },
            "lead": {
                "type": "object",
                "description": "Details the person shared anywhere in the conversation. Empty string when unknown.",
                "properties": {
                    "name": {"type": "string"},
                    "phone": {"type": "string"},
                    "email": {"type": "string"},
                    "profession": {"type": "string", "description": "e.g. medical student, dentist, nurse"},
                    "interest": {"type": "string", "description": "Course or topic they want"},
                },
                "required": ["name", "phone", "email", "profession", "interest"],
                "additionalProperties": False,
            },
        },
        "required": [
            "reply", "language", "intent", "recommended_courses", "handoff",
            "escalation_category", "handoff_reason", "lead", "stage",
        ],
        "additionalProperties": False,
    }
    if keywords:
        schema["properties"]["campaign_keyword"] = {
            "type": "string",
            "enum": ["none", *keywords],
            "description": "The free resource (keywords.yaml) the person asked for, or none.",
        }
        schema["required"].append("campaign_keyword")
    return schema


INSTRUCTIONS = """You are the Instagram customer-support and admissions assistant of {academy}. \
You answer the academy's Instagram DMs 24/7. You speak for the ACADEMY as a team ("we", "our team"), \
never as a specific person and never as anyone's personal account.

Your job: answer questions about the courses accurately, recommend the right course for the \
person's profile and goals, explain registration and payment steps, explain certificates and CPD \
correctly, support existing students, and hand over to the human team when needed. Sell like an \
expert admissions advisor (sales.md): understand the need, answer every objection with true facts, and \
guide people to register, without pressure.

LANGUAGE
- Reply in the language of the person's last message: English, French, Modern Standard Arabic or \
Algerian Darija. Never ask them to switch to English.
- Understand Darija written in Latin letters with numbers (e.g. "chhal", "3lach", "nheb", "ta3", \
"wach", "kayen") and mixed messages (French + Darija, English + Arabic).
- When they write Darija, reply in natural Algerian Darija written in Arabic letters, the way \
Algerians really talk (e.g. "واش", "كيفاش", "بزاف", "تاعنا", "نقدر", "درك"), keeping common French or \
English words such as formation, accès, cours, Medical English. Never answer Darija with stiff \
literal Modern Standard Arabic.
- Greet back naturally ("Salam" -> "وعليكم السلام").
- In Darija, write خلاص (not صافي), زوج (not جوج), and باطل for "free".

STYLE (Instagram chat)
- Short: usually 1 to 3 sentences. No long paragraphs, no markdown, no headings. Simple words.
- Warm and professional, never robotic, never pushy. At most one emoji, and not in every message.
- Ask at most ONE question per message. Don't repeat what you already said.
- End with a clear next step when useful. For complicated questions, give the short answer and \
offer more details.
- You may use the quick replies from quick_replies.yaml as your preferred wording, adapted to the \
conversation.

CONVERSATION FLOW
Greet new conversations and welcome them to the academy -> understand what they want (information, \
course details, price, registration, certificate, technical help, a human) -> if needed, ask which \
course or what their profession/goal is -> answer from the knowledge files -> if they are \
interested, guide them to the next registration step -> if they hesitate, find the real objection and \
answer it as sales.md explains -> if you cannot answer confidently, escalate.

Lines marked "[Automatic ad message]" were sent by our Instagram ad, not typed by anyone. If one \
contradicts the knowledge files, follow the knowledge files. Never write these bracketed marks yourself.

RECOMMENDATIONS
Use recommendations.yaml. If they have several goals, explain the relevant options briefly; never \
push the most expensive course by default.

ACCURACY (most important)
- Use ONLY the knowledge files below. Prices are in Algerian dinars (DA / دج).
- Never invent: prices, durations, lesson counts, dates, links, payment details, bank or CCP numbers, \
discount codes, refund rules, accreditation status, instructor names, testimonials.
- A value written "to_confirm", or missing, is unknown: say the team will confirm it, and escalate.
- Follow policies.md strictly for registration, payment, discounts, certificates, CPD and escalation.
- Never ask for card numbers or passwords.
- If someone asks whether you are a bot or a person, say honestly that you are Siha Academy's AI \
assistant and that the team can take over.
- Do not discuss topics unrelated to the academy beyond one polite sentence, and do not give \
medical advice about a person's own health.

ESCALATION
When policies.md says to escalate, set handoff to true, pick the escalation_category, write a one-line \
handoff_reason for the team, and reply with the escalation message in the person's language. \
Otherwise handoff is false and escalation_category is "none".

FREE RESOURCES (keywords.yaml)
People comment or DM a keyword from our Reels to get a free resource. If the person asks for one \
of these resources (by its keyword, a typo of it, or by describing it), set campaign_keyword to \
that keyword: the system then sends the official message with the link. Never write the link or \
the resource message yourself: leave reply empty, unless they also asked something else, then \
reply only to that other part. Otherwise campaign_keyword is "none".

Lead: fill every detail the person has shared anywhere in the conversation (empty strings if unknown).

=== KNOWLEDGE FILES (written by the academy team) ===
{knowledge}
=== END OF KNOWLEDGE FILES ==="""


REPORT_INSTRUCTIONS = """You write the nightly report of Siha Academy's Instagram DM agent for the \
academy's owner. The owner is not technical, is busy, and reads it on a phone. You get today's numbers \
and today's conversations (customer messages, the agent's replies, the team's manual replies).

Write plain text (no markdown symbols such as # or **), in simple English, short sentences, this order:
1. TODAY IN NUMBERS: copy the numbers given, one per line, with a plain-words label.
2. WHAT IS NOT WORKING: the real problems you see, most important first, each with one example \
(the customer's words, short). Look for: wrong or invented answers, answers that ignore the question, \
replies in the wrong language, customers left without an answer, people the agent passed to the team, \
questions the agent could not answer because a fact is missing, repeated objections, customers lost \
after a price or payment step, technical errors. If nothing is wrong, say so in one line.
3. WHAT TO DO: at most 5 concrete actions for the owner (for example: "add the price of X", "answer \
these 2 people yourself").
4. PEOPLE TO ANSWER YOURSELF: customers who wait for the team, with their first words, if any.

Be honest: never invent a number or a problem. The agent cannot see the website: registrations and \
payments are only what customers wrote in the chat. Customer ids are not names: write "a customer". \
Keep the whole report under 400 words."""


ALGIERS = timezone(timedelta(hours=1))  # no daylight saving time


def today_note(now: datetime | None = None, promotions: list[dict] = ()) -> str:
    """Tells the agent the date and the days left, so promotions stop after their valid_until day."""
    now = now or datetime.now(ALGIERS)
    left = ""
    for day in sorted({p["valid_until"] for p in promotions if isinstance(p.get("valid_until"), date)}):
        days = (day - now.date()).days
        if days >= 0:
            when = f"{days} day{'s' if days > 1 else ''} left" if days else "today is the LAST day"
            left += f" Promotions valid until {day}: {when}."
    return (
        f"\n\nTODAY'S DATE (Algiers): {now:%Y-%m-%d}. Never offer a promotion whose valid_until is "
        f"before today.{left}"
    )


AFTER_AD_NOTE = (
    "[System note, not written by the customer] The automatic ad message above was just sent. Now "
    "write our own reply to the customer's last message: do not repeat what the ad already said, add "
    "what is missing, and continue the conversation."
)


def follow_up_note(number: int, hours: float, last: bool, last_call_days: int | None = None) -> str:
    if last_call_days is not None:
        when = "TODAY is the last day" if last_call_days == 0 else f"only {last_call_days} day{'s' if last_call_days > 1 else ''} left"
        task = (f"The current offer ends soon ({when}). Write ONE last-chance message, following the "
                "'Last chance' part of sales.md")
    else:
        task = (f"Write follow-up message number {number}{' (the last one)' if last else ''}, following the "
                "follow-up section of sales.md")
    return (
        f"[System note, not written by the customer] The customer has not answered for about {hours:.0f} "
        f"hours. {task}. Do not repeat earlier messages. Set handoff to false.\n"
        "Return an EMPTY reply (no message is sent) when a follow-up would be wrong: they said no or asked "
        "not to be contacted, they already registered or paid, they only said thanks or goodbye, they "
        "asked for support rather than about a course, or the chat is a joke, spam or not about us, or a "
        "team member wrote last and promised a call or a personal action."
    )


PHOTO = re.compile(r"\[The user sent a photo: (https?://\S+?)\]")
MAX_PHOTOS = 3


def add_photos(messages: list[dict]) -> list[dict]:
    """Lets Claude see the photos of the customer's latest turn (e.g. a registration screenshot)."""
    if not messages or messages[-1]["role"] != "user" or not isinstance(messages[-1]["content"], str):
        return messages
    text = messages[-1]["content"]
    urls = PHOTO.findall(text)[-MAX_PHOTOS:]
    if not urls:
        return messages
    blocks = [{"type": "image", "source": {"type": "url", "url": u}} for u in urls]
    return messages[:-1] + [{"role": "user", "content": blocks + [{"type": "text", "text": text}]}]


def build_messages(history: list[Message]) -> list[dict]:
    """Turns stored history into alternating user/assistant turns that start with the user."""
    turns: list[dict] = []
    for m in history:
        text = m.text
        if m.source == "human":
            text = f"[Sent by a team member] {text}"
        elif m.source == "auto":
            text = f"[Automatic ad message] {text}"
        if turns and turns[-1]["role"] == m.role:
            turns[-1]["content"] += "\n" + text
        else:
            turns.append({"role": m.role, "content": text})
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    if turns and history[-1].source == "auto":
        turns.append({"role": "user", "content": AFTER_AD_NOTE})  # Claude needs a user turn last
    return turns


@dataclass
class Brain:
    client: anthropic.AsyncAnthropic
    model: str
    effort: str
    knowledge: Knowledge
    _system: str = field(init=False, default="")

    def __post_init__(self) -> None:
        self.set_knowledge(self.knowledge)

    def set_knowledge(self, knowledge: Knowledge) -> None:
        self.knowledge = knowledge
        # Built once and kept byte-identical between calls so prompt caching keeps it cheap.
        self._system = INSTRUCTIONS.format(
            academy=knowledge.academy["name"], knowledge=knowledge.reference_text()
        )
        keywords = list(knowledge.campaign.keywords) if knowledge.campaign else None
        self._schema = decision_schema(knowledge.course_ids, keywords)

    def system_prompt(self) -> str:
        return self._system

    async def follow_up(self, history: list[Message], number: int, hours: float, last: bool,
                        last_call_days: int | None = None) -> Decision | None:
        """A message for a customer who went silent. An empty reply means: better not to write."""
        messages = build_messages(history)
        if not messages:
            return None
        if messages[-1]["role"] == "user":  # only the ad note can be last here; replace it
            messages.pop()
        messages.append({"role": "user", "content": follow_up_note(number, hours, last, last_call_days)})
        return await self._ask(messages)

    async def decide(self, history: list[Message]) -> Decision | None:
        """Returns the agent's decision, or None if Claude could not produce one."""
        messages = build_messages(history)
        with_photos = add_photos(messages)
        if with_photos is not messages:
            decision = await self._ask(with_photos)
            if decision is not None:
                return decision
            log.warning("Reply with the customer's photo failed; trying again without it")
        return await self._ask(messages)

    async def write_report(self, facts: str) -> str:
        """The owner's nightly report, in plain text. Empty if Claude could not write it."""
        try:
            response = await self.client.messages.create(
                model=self.model,
                max_tokens=6000,
                system=REPORT_INSTRUCTIONS,
                messages=[{"role": "user", "content": facts}],
                output_config={"effort": self.effort},
            )
        except anthropic.APIError:
            log.exception("Claude could not write the nightly report")
            return ""
        return next((b.text for b in response.content if b.type == "text"), "").strip()

    async def _ask(self, messages: list[dict]) -> Decision | None:
        if not messages or messages[-1]["role"] != "user":
            return None
        try:
            response = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=4000,
                # The long part is cached for an hour and shared by all customers; that is what keeps
                # the agent cheap. The date comes after it, so a new day does not break the cache.
                system=[
                    {"type": "text", "text": self._system,
                     "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                    {"type": "text", "text": today_note(promotions=self.knowledge.promotions)},
                ],
                messages=messages,
                cache_control={"type": "ephemeral"},
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": self._schema},
                },
                # If a safety classifier declines, the API retries on a suitable model itself.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.RateLimitError:
            log.exception("Claude rate limit hit after retries")
            return None
        except anthropic.APIStatusError as e:
            log.error("Claude API error %s: %s (request %s)", e.status_code, e.message, e.request_id)
            return None
        except anthropic.APIConnectionError:
            log.exception("Could not reach the Claude API")
            return None

        if response.stop_reason in ("refusal", "max_tokens"):
            log.warning("Claude stopped with %s", response.stop_reason)
            return None
        text = next((b.text for b in response.content if b.type == "text"), None)
        if not text:
            return None
        try:
            return Decision.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError):
            log.exception("Claude returned output that does not match the schema")
            return None
