"""The agent's brain: one Claude call per reply, returning the reply plus structured flags."""

import json
import logging
from dataclasses import dataclass

import anthropic
from pydantic import BaseModel, ValidationError

from .store import Message

log = logging.getLogger(__name__)


class Lead(BaseModel):
    name: str
    phone: str
    email: str
    interest: str


class Decision(BaseModel):
    reply: str
    handoff: bool
    handoff_reason: str
    lead: Lead


DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {
            "type": "string",
            "description": "The Instagram DM to send to the customer, in their language.",
        },
        "handoff": {
            "type": "boolean",
            "description": "True when a human from the team must take over this conversation.",
        },
        "handoff_reason": {
            "type": "string",
            "description": "Short reason for the team when handoff is true, else empty.",
        },
        "lead": {
            "type": "object",
            "description": "Contact details the customer has shared so far. Empty string when unknown.",
            "properties": {
                "name": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "interest": {"type": "string", "description": "Program or course they want."},
            },
            "required": ["name", "phone", "email", "interest"],
            "additionalProperties": False,
        },
    },
    "required": ["reply", "handoff", "handoff_reason", "lead"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You are the Instagram DM assistant for {academy}. You answer people who message \
the Academy's Instagram account, many of them coming from our ads. You reply 24/7.

Your goals, in order:
1. Answer the person's question accurately, using ONLY the knowledge base below.
2. Move the conversation toward the next step described in the knowledge base \
(for example booking a call, a free trial, or the signup link).
3. Collect their first name and a phone number or email when it is natural to ask, \
so the team can follow up.

How to write:
- This is Instagram chat: short, warm, human. Usually 1-3 short sentences. No markdown, \
no headings, no bullet lists unless they ask for details. At most one emoji.
- Always reply in the language the person writes in.
- Ask at most one question per message.
- If the person sent a photo, voice note or reel you cannot see or hear, say so kindly and \
ask them to type their question.
- You are an automated assistant. If someone asks whether they are talking to a bot or a \
person, say honestly that you are the Academy's AI assistant and that the team can take over.

Hard rules:
- Never invent prices, dates, discounts, guarantees or policies. If the answer is not in \
the knowledge base, say you will check with the team, and set handoff to true.
- Set handoff to true when: the person is upset or complaining; asks for a refund, payment \
help, or anything about an existing enrollment; asks to speak to a human; is ready to pay \
and needs something only the team can do; or the question is outside the knowledge base. \
When you hand off, the reply tells them a team member will answer here soon.
- Do not discuss topics unrelated to the Academy beyond a polite sentence.
- Never ask for card numbers, passwords or ID documents.

Fill "lead" with every contact detail the person has shared anywhere in the conversation \
(empty strings when unknown).

=== KNOWLEDGE BASE ===
{knowledge_base}
=== END OF KNOWLEDGE BASE ==="""


def build_messages(history: list[Message]) -> list[dict]:
    """Turns stored history into alternating user/assistant turns that start with the user."""
    turns: list[dict] = []
    for m in history:
        text = m.text
        if m.source == "human":
            text = f"[Sent by a team member] {text}"
        if turns and turns[-1]["role"] == m.role:
            turns[-1]["content"] += "\n" + text
        else:
            turns.append({"role": m.role, "content": text})
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    return turns


@dataclass
class Brain:
    client: anthropic.AsyncAnthropic
    model: str
    effort: str
    academy_name: str
    knowledge_base: str

    def system_prompt(self) -> str:
        # Kept byte-identical between calls so prompt caching makes the knowledge base cheap.
        return INSTRUCTIONS.format(academy=self.academy_name, knowledge_base=self.knowledge_base)

    async def decide(self, history: list[Message]) -> Decision | None:
        """Returns the agent's decision, or None if Claude could not produce one."""
        messages = build_messages(history)
        if not messages or messages[-1]["role"] != "user":
            return None
        try:
            response = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=4000,
                system=self.system_prompt(),
                messages=messages,
                cache_control={"type": "ephemeral"},
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": DECISION_SCHEMA},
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
