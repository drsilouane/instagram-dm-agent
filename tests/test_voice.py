import asyncio

import httpx

from app.instagram import parse_events
from app.voice import UNHEARD, with_transcripts


def fake_http(groq_status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=b"audio-bytes", headers={"content-type": "audio/mp4"})
        assert request.url.host == "api.groq.com" and request.headers["Authorization"] == "Bearer k"
        return httpx.Response(groq_status, json={"text": " شحال سومة الدورة؟ "})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def voice_text():
    payload = {"object": "instagram", "entry": [{"messaging": [{
        "sender": {"id": "c"}, "recipient": {"id": "us"},
        "message": {"mid": "m1", "attachments": [{"type": "audio", "payload": {"url": "https://cdn.example/v.mp4"}}]}}]}]}
    return parse_events(payload)[0].text


def test_voice_note_is_transcribed():
    text = asyncio.run(with_transcripts(fake_http(), "k", voice_text()))
    assert text == "[Voice note, transcribed automatically (may contain small errors)]: شحال سومة الدورة؟"


def test_voice_note_without_key_or_on_error_asks_to_write():
    assert asyncio.run(with_transcripts(fake_http(), "", voice_text())) == UNHEARD
    assert asyncio.run(with_transcripts(fake_http(500), "k", voice_text())) == UNHEARD
