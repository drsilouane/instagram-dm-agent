"""Voice notes: turns a customer's voice note into text with Groq's free Whisper service."""

import logging
import re

import httpx

log = logging.getLogger(__name__)

VOICE = re.compile(r"\[The user sent a voice note: (https?://\S+?)\]")
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
MODEL = "whisper-large-v3"  # Groq's most accurate multilingual model
UNHEARD = "[The user sent a voice note that could not be listened to]"


async def transcribe(http: httpx.AsyncClient, api_key: str, audio_url: str) -> str:
    """The text of the voice note, or "" if it could not be transcribed."""
    try:
        audio = await http.get(audio_url, timeout=30, follow_redirects=True)
        audio.raise_for_status()
        if len(audio.content) > 24 * 1024 * 1024:
            return ""
        resp = await http.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": ("voice.mp4", audio.content, audio.headers.get("content-type", "audio/mp4"))},
            data={"model": MODEL, "response_format": "json", "temperature": "0"},
            timeout=60,
        )
        resp.raise_for_status()
        return (resp.json().get("text") or "").strip()
    except httpx.HTTPStatusError as e:
        where = "Groq" if "groq" in str(e.request.url) else "Instagram audio download"
        log.warning("Could not transcribe a voice note: %s answered %s", where, e.response.status_code)
        return ""
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Could not transcribe a voice note: %s", type(e).__name__)
        return ""


async def with_transcripts(http: httpx.AsyncClient, api_key: str, text: str) -> str:
    """Replaces each voice-note mark with its transcript (or a note that it could not be heard)."""
    out = text
    for url in VOICE.findall(text):
        if not api_key:
            log.warning("Voice note received but GROQ_API_KEY is not set")
        words = await transcribe(http, api_key, url) if api_key else ""
        log.info("Voice note transcribed: %s", f"{len(words)} characters" if words else "FAILED")
        mark = f"[Voice note, transcribed automatically (may contain small errors)]: {words}" if words else UNHEARD
        out = out.replace(f"[The user sent a voice note: {url}]", mark)
    return out
