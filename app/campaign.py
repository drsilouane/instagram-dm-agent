"""Keyword campaign: someone comments or DMs a keyword (e.g. SYMPTOMS) and gets a free resource.

The texts live in knowledge/keywords.yaml and are sent exactly as written. Matching is done in
code, not by Claude, so the reply is instant and the link can never be changed or invented.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

ALGIERS = timezone(timedelta(hours=1))  # Algeria has no daylight saving time
SHORT_MESSAGE_WORDS = 3  # a keyword inside a longer message only counts if written in CAPITALS
WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


# A message that is only one of these (ignoring case, punctuation and emoji) means "leave me alone".
STOP_PHRASES = frozenset({
    "stop", "arret", "arrêt", "arrête", "arrete", "ستوب", "وقف",
    "non merci", "non merci beaucoup", "pas intéressé", "pas interesse", "no thanks", "no thank you",
    "la chokran", "ma bghitch", "لا شكرا", "لا شكراً", "ما بغيتش", "ما نبغيش",
})


def is_stop_request(text: str) -> bool:
    """True when the whole message is just a request to stop (e.g. "STOP", "non, merci 🙏")."""
    phrase = " ".join(w.lower() for w in WORD.findall(text or ""))
    return phrase in STOP_PHRASES


@dataclass(frozen=True)
class Keyword:
    name: str
    resource: str
    link: str
    comment_reply: str
    dm_reply: str
    aliases: tuple[str, ...] = ()
    until: datetime | None = None  # the keyword stops at this moment (Algiers time), if set
    comments: str = "any"  # "any" posts, "listed" = only the posts in media_ids, "none" = no comments
    media_ids: tuple[str, ...] = ()
    any_case: bool = False  # match in any capitals, even in longer messages

    def open_at(self, now: datetime, media_id: str | None) -> bool:
        if self.until and now > self.until:
            return False
        if media_id is None:  # a direct message
            return True
        if self.comments == "listed":
            return media_id in self.media_ids
        return self.comments == "any"


def _distance(a: str, b: str) -> int:
    """Edit distance (insert, delete, replace, swap two neighbours)."""
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            d = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                d = min(d, prev2[j - 2] + 1)
            cur.append(d)
        prev2, prev = prev, cur
    return prev[-1]


def _typo_allowance(word: str) -> int:
    # Short keywords (MED, CASE, SOAP, DENTAL...) must be exact: "mental" is not DENTAL.
    if len(word) >= 9:
        return 2
    if len(word) >= 7:
        return 1
    return 0


@dataclass(frozen=True)
class Campaign:
    name: str
    start: date
    end: date
    again_dm: str
    escalation_dz: str
    keywords: dict[str, Keyword] = field(default_factory=dict)
    ignore_phrases: tuple[str, ...] = ()  # e.g. the series name "Speak Medicine" is not the SPEAK keyword

    def active(self, now: datetime | None = None) -> bool:
        today = (now or datetime.now(ALGIERS)).astimezone(ALGIERS).date()
        return self.start <= today <= self.end

    def _lookup(self, token: str) -> Keyword | None:
        best: tuple[int, Keyword] | None = None
        for kw in self.keywords.values():
            for form in (kw.name, *kw.aliases):
                if token == form:
                    return kw
                d = _distance(token, form)
                if d <= _typo_allowance(form) and (best is None or d < best[0]):
                    best = (d, kw)
        return best[1] if best else None

    def _exact_arabic(self, word: str) -> Keyword | None:
        """Arabic spellings are matched exactly (no typo guessing)."""
        for kw in self.keywords.values():
            if word == kw.name or word in kw.aliases:
                return kw
        return None

    def match(self, text: str, now: datetime | None = None, media_id: str | None = None) -> list[Keyword]:
        """Keywords found in a comment or DM, in the order they appear (no duplicates).

        media_id is given for comments: a keyword with media_ids counts only on those posts.
        """
        if not self.active(now):
            return []
        current = (now or datetime.now(ALGIERS)).astimezone(ALGIERS)
        text = text or ""
        for phrase in self.ignore_phrases:
            text = re.sub(re.escape(phrase), " ", text, flags=re.IGNORECASE)
        words = WORD.findall(text)
        short = len(words) <= SHORT_MESSAGE_WORDS
        found: list[Keyword] = []
        for word in words:
            if not word.isascii():
                kw = self._exact_arabic(word)
            else:
                kw = self._lookup(word.upper())
                if kw and not kw.any_case and not short and not (word.isupper() and len(word) >= 3):
                    kw = None
            if kw and kw.open_at(current, media_id) and kw not in found:
                found.append(kw)
        return found

    def again(self, kw: Keyword) -> str:
        return self.again_dm.format(link=kw.link, resource=kw.resource)

    def bot_texts(self) -> set[str]:
        """Every text the campaign sends, so their echoes are never mistaken for a team member."""
        texts = {kw.dm_reply.strip() for kw in self.keywords.values()}
        texts |= {self.again(kw).strip() for kw in self.keywords.values()}
        return texts

    def reference_text(self) -> str:
        lines = [
            f"Campaign: {self.name}, from {self.start} to {self.end} (active only between these dates).",
            "Keywords and the free resource each one sends:",
        ]
        for kw in self.keywords.values():
            lines.append(f"- {kw.name}: {kw.resource}")
        return "\n".join(lines)


def _comments_rule(value, name: str) -> str:
    if value not in ("any", "listed", "none"):
        raise ValueError(f"keywords.yaml: {name} comments must be any, listed or none (got {value!r})")
    return value


def _moment(value, name: str) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f"keywords.yaml: {name} until must look like 2027-01-02T18:00:00 (got {value!r})")
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, datetime.max.time())
    if value.tzinfo is None:
        value = value.replace(tzinfo=ALGIERS)
    return value


def parse_campaign(data: dict) -> Campaign:
    """Builds the campaign from keywords.yaml; raises ValueError with a clear message on mistakes."""
    def _date(key: str) -> date:
        value = data.get(key)
        if isinstance(value, date):
            return value
        try:
            return date.fromisoformat(str(value))
        except ValueError:
            raise ValueError(f"keywords.yaml: {key} must be a date like 2026-12-25 (got {value!r})")

    start, end = _date("start"), _date("end")
    if end < start:
        raise ValueError("keywords.yaml: end is before start")
    again_dm = str(data.get("again_dm") or "")
    if "{link}" not in again_dm:
        raise ValueError("keywords.yaml: again_dm must contain {link}")
    keywords: dict[str, Keyword] = {}
    for name, k in (data.get("keywords") or {}).items():
        if not isinstance(k, dict):
            raise ValueError(f"keywords.yaml: {name} must have resource, link, comment_reply, dm_reply")
        missing = [f for f in ("resource", "link", "comment_reply", "dm_reply") if not k.get(f)]
        if missing:
            raise ValueError(f"keywords.yaml: {name} is missing {', '.join(missing)}")
        if k["link"] not in k["dm_reply"]:
            raise ValueError(f"keywords.yaml: {name} dm_reply must contain its link")
        keywords[str(name).upper()] = Keyword(
            name=str(name).upper(),
            resource=str(k["resource"]),
            link=str(k["link"]),
            comment_reply=str(k["comment_reply"]),
            dm_reply=str(k["dm_reply"]).strip(),
            aliases=tuple(str(a).upper() for a in k.get("aliases") or []),
            until=_moment(k.get("until"), name),
            comments=_comments_rule(k.get("comments", "any"), name),
            media_ids=tuple(str(m) for m in k.get("media_ids") or []),
            any_case=bool(k.get("any_case", False)),
        )
    if not keywords:
        raise ValueError("keywords.yaml has no keywords")
    return Campaign(
        name=str(data.get("campaign") or "Keyword campaign"),
        start=start,
        end=end,
        again_dm=again_dm,
        escalation_dz=str(data.get("escalation_dz") or ""),
        keywords=keywords,
        ignore_phrases=tuple(str(p) for p in data.get("ignore_phrases") or []),
    )
