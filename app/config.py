"""All settings come from environment variables (see .env.example)."""

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Settings:
    # --- Meta / Instagram ---
    verify_token: str = field(default_factory=lambda: _env("IG_VERIFY_TOKEN"))
    app_secret: str = field(default_factory=lambda: _env("IG_APP_SECRET"))
    access_token: str = field(default_factory=lambda: _env("IG_ACCESS_TOKEN"))
    ig_account_id: str = field(default_factory=lambda: _env("IG_ACCOUNT_ID", "me"))
    graph_host: str = field(default_factory=lambda: _env("IG_GRAPH_HOST", "https://graph.instagram.com"))
    graph_version: str = field(default_factory=lambda: _env("IG_GRAPH_VERSION", "v23.0"))

    # --- Claude ---
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL", "claude-opus-5-5"))
    claude_effort: str = field(default_factory=lambda: _env("CLAUDE_EFFORT", "low"))

    # --- Behaviour ---
    academy_name: str = field(default_factory=lambda: _env("ACADEMY_NAME", "the Academy"))
    knowledge_base_path: Path = field(
        default_factory=lambda: Path(_env("KNOWLEDGE_BASE_PATH", "knowledge_base.md"))
    )
    # Wait this many seconds after a message so that bursts ("hi" / "price?" / "for kids")
    # are answered together in one reply.
    debounce_seconds: float = field(default_factory=lambda: float(_env("DEBOUNCE_SECONDS", "4")))
    # When a team member replies by hand (or the agent hands off), the agent stays quiet
    # in that conversation for this many hours.
    human_pause_hours: float = field(default_factory=lambda: float(_env("HUMAN_PAUSE_HOURS", "12")))
    history_limit: int = field(default_factory=lambda: int(_env("HISTORY_LIMIT", "30")))
    fallback_reply: str = field(
        default_factory=lambda: _env(
            "FALLBACK_REPLY",
            "Thanks for your message! A member of our team will get back to you very soon.",
        )
    )

    # --- Storage, alerts, admin ---
    database_path: str = field(default_factory=lambda: _env("DATABASE_PATH", "agent.db"))
    # Optional: Slack incoming webhook, Make/Zapier hook, etc. Receives handoffs and new leads.
    notify_webhook_url: str = field(default_factory=lambda: _env("NOTIFY_WEBHOOK_URL"))
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN"))

    def knowledge_base(self) -> str:
        if self.knowledge_base_path.exists():
            return self.knowledge_base_path.read_text(encoding="utf-8")
        return "(No knowledge base file found. Hand off any factual question to the team.)"
