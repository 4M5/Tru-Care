"""Dictation and language settings.

Transcription is handled by Wispr Flow (via the focused transcript box) or
manual typing; no audio is sent to a third-party server and no API key is
involved.
"""

from __future__ import annotations

from typing import Any

LANGUAGES = {
    "en": "English",
    "hi": "Hindi",
    "ml": "Malayalam",
    "ta": "Tamil",
    "te": "Telugu",
    "bn": "Bengali",
}


def provider_status() -> dict[str, Any]:
    return {
        "stt_provider": "wisprflow",
        "stt_label": "Wispr Flow / manual dictation",
        "stt_server_side": False,
    }
