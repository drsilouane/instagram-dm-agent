"""Loads the academy's editable knowledge files and turns them into the agent's reference text.

The team edits files in knowledge/ (prices, courses, FAQ, policies, quick replies); no code changes.
Everything is checked when it loads, so a typo shows a clear error instead of a confused agent.
"""

from dataclasses import dataclass
from pathlib import Path

import yaml

from .campaign import Campaign, parse_campaign

LANGUAGES = ("en", "fr", "ar", "dz")
FILES = ("academy.yaml", "courses.yaml", "recommendations.yaml", "quick_replies.yaml", "policies.md", "faq.md",
         "sales.md")
CAMPAIGN_FILE = "keywords.yaml"  # optional: keyword campaign (comment/DM a keyword -> resource)


class KnowledgeError(ValueError):
    pass


@dataclass(frozen=True)
class Knowledge:
    academy: dict
    courses: list[dict]
    promotions: list[dict]
    recommendations: dict
    quick_replies: dict
    raw: dict[str, str]  # file name -> text, as written by the team
    campaign: Campaign | None = None

    @property
    def course_ids(self) -> list[str]:
        return [c["id"] for c in self.courses]

    def reference_text(self) -> str:
        """The knowledge exactly as the team wrote it, one section per file."""
        parts = []
        for name in FILES:
            parts.append(f"<file name=\"{name}\">\n{self.raw[name].strip()}\n</file>")
        if self.campaign:
            parts.append(f"<file name=\"{CAMPAIGN_FILE}\">\n{self.campaign.reference_text()}\n</file>")
        return "\n\n".join(parts)


def _yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise KnowledgeError(f"{path.name} is not valid YAML: {e}") from e
    if not isinstance(data, dict):
        raise KnowledgeError(f"{path.name} must contain key: value entries")
    return data


def load_knowledge(directory: str | Path) -> Knowledge:
    directory = Path(directory)
    missing = [f for f in FILES if not (directory / f).exists()]
    if missing:
        raise KnowledgeError(f"Missing knowledge files in {directory}: {', '.join(missing)}")

    raw = {f: (directory / f).read_text(encoding="utf-8") for f in FILES}
    academy = _yaml(directory / "academy.yaml")
    courses_file = _yaml(directory / "courses.yaml")
    recommendations = _yaml(directory / "recommendations.yaml")
    quick_replies = _yaml(directory / "quick_replies.yaml")

    if not academy.get("name"):
        raise KnowledgeError("academy.yaml needs a name")

    courses = courses_file.get("courses") or []
    if not courses:
        raise KnowledgeError("courses.yaml has no courses")
    seen: set[str] = set()
    for i, course in enumerate(courses, 1):
        if not isinstance(course, dict) or not course.get("id") or not course.get("name"):
            raise KnowledgeError(f"courses.yaml: course #{i} needs an id and a name")
        if course["id"] in seen:
            raise KnowledgeError(f"courses.yaml: duplicate course id {course['id']}")
        seen.add(course["id"])
        price = course.get("price_da", "to_confirm")
        if not (isinstance(price, (int, float)) or price == "to_confirm"):
            raise KnowledgeError(
                f"courses.yaml: {course['id']} price_da must be a number or to_confirm (got {price!r})"
            )
        if course.get("cpd_status", "to_confirm") not in ("confirmed", "to_confirm", "not_accredited"):
            raise KnowledgeError(
                f"courses.yaml: {course['id']} cpd_status must be confirmed, to_confirm or not_accredited"
            )

    promotions = courses_file.get("promotions") or []
    for promo in promotions:
        if promo.get("course") not in seen:
            raise KnowledgeError(f"courses.yaml: promotion for unknown course {promo.get('course')!r}")

    for section in ("by_profile", "by_goal"):
        for label, ids in (recommendations.get(section) or {}).items():
            for cid in ids or []:
                if cid not in seen:
                    raise KnowledgeError(f"recommendations.yaml: {label!r} points to unknown course {cid!r}")

    for key, texts in quick_replies.items():
        if not isinstance(texts, dict) or any(not texts.get(lang) for lang in LANGUAGES):
            raise KnowledgeError(f"quick_replies.yaml: {key!r} needs a text for each of {', '.join(LANGUAGES)}")

    campaign = None
    if (directory / CAMPAIGN_FILE).exists():
        try:
            campaign = parse_campaign(_yaml(directory / CAMPAIGN_FILE))
        except ValueError as e:
            raise KnowledgeError(str(e)) from e

    return Knowledge(academy, courses, promotions, recommendations, quick_replies, raw, campaign)
