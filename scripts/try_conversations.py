"""Runs the sample messages through the real agent brain (no Instagram) and prints the replies.

Usage (needs ANTHROPIC_API_KEY):
    python -m scripts.try_conversations                 # all cases
    python -m scripts.try_conversations "Salam, chhal?"  # one message of your own
Each case costs a small amount of API usage.
"""

import asyncio
import os
import sys
import time
from pathlib import Path

import anthropic
import yaml

from app.brain import Brain
from app.knowledge import load_knowledge
from app.store import Message


async def main() -> int:
    brain = Brain(
        client=anthropic.AsyncAnthropic(),
        model=os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5"),
        effort=os.environ.get("CLAUDE_EFFORT", "medium"),
        knowledge=load_knowledge(os.environ.get("KNOWLEDGE_DIR", "knowledge")),
    )
    if len(sys.argv) > 1:
        cases = [{"message": " ".join(sys.argv[1:]), "expect": {}}]
    else:
        cases = yaml.safe_load(Path(__file__).with_name("sample_conversations.yaml").read_text("utf-8"))

    failures = 0
    for case in cases:
        start = time.time()
        d = await brain.decide([Message("user", case["message"], time.time(), "user")])
        took = time.time() - start
        print(f"\n> {case['message']}")
        if d is None:
            print("  !! no answer (API error or refusal)")
            failures += 1
            continue
        print(f"  {d.reply}")
        print(f"  [{d.language} | {d.intent} | handoff={d.handoff} {d.escalation_category} | "
              f"courses={d.recommended_courses} | {took:.1f}s]")
        for key, want in (case.get("expect") or {}).items():
            if getattr(d, key) != want:
                print(f"  !! expected {key}={want}, got {getattr(d, key)}")
                failures += 1
    print(f"\n{len(cases)} cases, {failures} mismatches")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
