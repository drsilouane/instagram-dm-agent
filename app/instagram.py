"""Talking to Instagram: verifying webhook signatures, reading events, sending replies."""

import hashlib
import hmac
import re
from dataclasses import dataclass

import httpx

from .store import AD_MARK

MAX_TEXT_LEN = 1000  # Instagram's limit for one text message


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """Checks Meta's X-Hub-Signature-256 header so nobody can fake messages."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def signature_problem(app_secret: str, body: bytes, header: str | None) -> str:
    """Why a signature was refused, for the logs. Never includes the secret or the message."""
    if not app_secret:
        return "IG_APP_SECRET is empty"
    if not re.fullmatch(r"[0-9a-f]{32}", app_secret):
        return f"IG_APP_SECRET does not look like a Meta app secret (32 characters 0-9 a-f); it has {len(app_secret)} characters"
    if not header:
        return "the request has no X-Hub-Signature-256 header, so it may not come from Meta"
    if not header.startswith("sha256="):
        return "the X-Hub-Signature-256 header has an unexpected format"
    return f"IG_APP_SECRET has the right format but is not the secret that signed this request ({len(body)} bytes)"


@dataclass
class IncomingMessage:
    user_id: str  # the customer's Instagram-scoped id
    mid: str
    text: str
    is_echo: bool  # True when the message was sent FROM our account (by the bot or a human)


def _describe(message: dict, event: dict) -> str:
    parts: list[str] = []
    referral = message.get("referral") or event.get("referral")
    if referral:
        ad = referral.get("ad_id") or referral.get("ref") or ""
        parts.append(f"{AD_MARK}{' ' + ad if ad else ''}]")
    if message.get("reply_to", {}).get("story"):
        parts.append("[Replying to one of our stories]")
    for att in message.get("attachments") or []:
        kind = att.get("type", "file")
        labels = {
            "image": "a photo",
            "video": "a video",
            "audio": "a voice note",
            "story_mention": "a story that mentions us",
            "share": "a shared post",
            "ig_reel": "a reel",
            "reel": "a reel",
        }
        url = (att.get("payload") or {}).get("url", "")
        if kind == "image" and url:
            parts.append(f"[The user sent a photo: {url}]")  # the agent looks at the latest photos
        elif kind == "audio" and url:
            parts.append(f"[The user sent a voice note: {url}]")  # transcribed before the agent reads it
        else:
            parts.append(f"[The user sent {labels.get(kind, 'an attachment')}]")
    if message.get("text"):
        parts.append(message["text"])
    return "\n".join(parts)


def parse_events(payload: dict) -> list[IncomingMessage]:
    """Extracts messages from a webhook payload, ignoring reads, reactions, deletions, etc."""
    out: list[IncomingMessage] = []
    if payload.get("object") != "instagram":
        return out
    for entry in payload.get("entry", []):
        for event in entry.get("messaging", []):
            message = event.get("message")
            if not message or message.get("is_deleted") or message.get("is_unsupported"):
                continue
            is_echo = bool(message.get("is_echo"))
            # For echoes the customer is the recipient; otherwise the sender.
            user_id = event.get("recipient", {}).get("id") if is_echo else event.get("sender", {}).get("id")
            text = _describe(message, event)
            if user_id and message.get("mid") and text:
                out.append(IncomingMessage(user_id, message["mid"], text, is_echo))
    return out


@dataclass
class IncomingComment:
    comment_id: str
    user_id: str  # who wrote the comment
    username: str
    text: str
    media_id: str


def parse_comments(payload: dict) -> list[IncomingComment]:
    """Extracts new comments on our posts and reels, skipping the ones our own account wrote."""
    out: list[IncomingComment] = []
    if payload.get("object") != "instagram":
        return out
    for entry in payload.get("entry", []):
        own_id = str(entry.get("id", ""))
        for change in entry.get("changes", []):
            if change.get("field") != "comments":
                continue
            value = change.get("value") or {}
            author = value.get("from") or {}
            user_id = str(author.get("id", ""))
            if not value.get("id") or not user_id or user_id == own_id:
                continue
            out.append(
                IncomingComment(
                    comment_id=str(value["id"]),
                    user_id=user_id,
                    username=author.get("username", ""),
                    text=value.get("text", ""),
                    media_id=str((value.get("media") or {}).get("id", "")),
                )
            )
    return out


def split_text(text: str, limit: int = MAX_TEXT_LEN) -> list[str]:
    """Splits a long reply on paragraph/sentence boundaries to fit Instagram's limit."""
    text = text.strip()
    chunks: list[str] = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), text.rfind(". ", 0, limit) + 1, text.rfind(" ", 0, limit))
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


class InstagramClient:
    def __init__(self, access_token: str, account_id: str, host: str, version: str):
        self._base = f"{host.rstrip('/')}/{version}"
        self._url = f"{self._base}/{account_id}/messages"
        self._http = httpx.AsyncClient(
            timeout=20, headers={"Authorization": f"Bearer {access_token}"}
        )

    async def send_text(self, user_id: str, text: str) -> list[str]:
        """Sends a reply (split if needed). Returns the message ids Instagram gave back."""
        mids: list[str] = []
        for chunk in split_text(text):
            resp = await self._http.post(
                self._url, json={"recipient": {"id": user_id}, "message": {"text": chunk}}
            )
            resp.raise_for_status()
            mid = resp.json().get("message_id")
            if mid:
                mids.append(mid)
        return mids

    async def reply_to_comment(self, comment_id: str, text: str) -> str:
        """Posts a public reply under a comment. Returns the new comment's id."""
        resp = await self._http.post(f"{self._base}/{comment_id}/replies", data={"message": text})
        resp.raise_for_status()
        return str(resp.json().get("id", ""))

    async def private_reply(self, comment_id: str, text: str) -> str:
        """Sends a DM to the person who wrote a comment (Instagram allows one per comment)."""
        resp = await self._http.post(
            self._url, json={"recipient": {"comment_id": comment_id}, "message": {"text": text}}
        )
        resp.raise_for_status()
        return str(resp.json().get("message_id", ""))

    async def list_comments(self, media_id: str) -> list[dict]:
        """All top-level comments on a post, following Instagram's pages."""
        out: list[dict] = []
        url = f"{self._base}/{media_id}/comments"
        params: dict | None = {"fields": "id,text,timestamp,from{id,username}", "limit": 100}
        while url:
            resp = await self._http.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
            out += data.get("data", [])
            url = (data.get("paging") or {}).get("next")
            params = None  # the next link already has its parameters
        return out

    async def typing(self, user_id: str) -> None:
        try:
            await self._http.post(
                self._url, json={"recipient": {"id": user_id}, "sender_action": "typing_on"}
            )
        except httpx.HTTPError:
            pass  # cosmetic only

    async def aclose(self) -> None:
        await self._http.aclose()
