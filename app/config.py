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
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL", "claude-haiku-5-5"))
    claude_effort: str = field(default_factory=lambda: _env("CLAUDE_EFFORT", "medium"))

    # --- Behaviour ---
    # Folder with the academy's editable files: courses, prices, FAQ, policies, quick replies.
    knowledge_dir: Path = field(default_factory=lambda: Path(_env("KNOWLEDGE_DIR", "knowledge")))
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
            "Merci pour votre message ! Notre équipe vous répond très bientôt. "
            "شكراً على رسالتك! فريقنا يرد عليك في أقرب وقت.",
        )
    )

    # Hours after the customer's last message when a silent customer is contacted again. Empty = never.
    # After 24 hours Instagram only allows it for people who came from an ad (see app/followup.py).
    follow_up_hours: tuple[float, ...] = field(
        default_factory=lambda: tuple(
            float(h) for h in _env("FOLLOW_UP_HOURS", "2,23,48,72,120,158").split(",") if h.strip()
        )
    )

    # --- Storage, alerts, admin ---
    database_path: str = field(default_factory=lambda: _env("DATABASE_PATH", "agent.db"))
    # Optional: Slack incoming webhook, Make/Zapier hook, etc. Receives handoffs and new leads.
    notify_webhook_url: str = field(default_factory=lambda: _env("NOTIFY_WEBHOOK_URL"))
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN"))

    # --- Voice notes: a free Groq key (console.groq.com) lets the agent read them. Empty = off.
    groq_api_key: str = field(default_factory=lambda: _env("GROQ_API_KEY"))

    # --- Nightly report by email (Gmail: the address and an "app password" of that account) ---
    report_email: str = field(default_factory=lambda: _env("REPORT_EMAIL"))
    report_to: str = field(default_factory=lambda: _env("REPORT_TO"))  # empty = send to REPORT_EMAIL itself
    report_email_password: str = field(default_factory=lambda: _env("REPORT_EMAIL_PASSWORD").replace(" ", ""))
    report_time: str = field(default_factory=lambda: _env("REPORT_TIME", "21:30"))  # Algiers time
