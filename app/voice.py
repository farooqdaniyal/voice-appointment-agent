"""
Voice Pipeline: Audio Validation, STT (Groq Whisper), TTS (Edge-TTS)
Enterprise Voice & Text-Controlled AI Appointment & Support Agent

Features:
- validate_audio_upload: size, extension and magic-byte checks (never writes to disk).
- transcribe_audio: Groq Whisper STT with injectable client for unit tests.
- clean_text_for_tts: strips markdown so Edge-TTS reads natural speech.
- synthesize_speech: async Edge-TTS MP3 synthesis with safe error fallback.
"""

import io
import os
import re
from typing import Any, Optional

from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Audio validation constants
# ---------------------------------------------------------------------------

ALLOWED_EXTENSIONS = {"webm", "wav", "mp3", "m4a", "ogg", "mp4"}
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB

# Known container magic-byte signatures (checked on first bytes of file)
# (prefix_bytes, offset)
MAGIC_SIGNATURES = [
    (b"\x1a\x45\xdf\xa3", 0),          # EBML/WebM
    (b"RIFF", 0),                        # WAV (RIFF container)
    (b"ID3", 0),                         # MP3 with ID3 tag
    (b"\xff\xfb", 0),                    # MP3 raw frame (MPEG1 Layer3)
    (b"\xff\xf3", 0),                    # MP3 raw frame variant
    (b"\xff\xf2", 0),                    # MP3 raw frame variant
    (b"OggS", 0),                        # Ogg container
    (b"ftyp", 4),                        # MP4/M4A ftyp box at offset 4
]

ALLOWED_CONTENT_TYPE_PREFIXES = ("audio/", "video/webm", "video/mp4")

# Whisper common silence hallucination phrases (normalized lowercase without punctuation)
WHISPER_SILENCE_HALLUCINATIONS = {
    "thank you",
    "thanks for watching",
    "thank you for watching",
    "you",
    "bye",
    "bye bye",
    "subtitles by",
    "subtitles",
    "watching",
    "amara org",
}


def _has_valid_magic(data: bytes) -> bool:
    """Return True if the first bytes match any known audio container signature."""
    for magic, offset in MAGIC_SIGNATURES:
        end = offset + len(magic)
        if len(data) >= end and data[offset:end] == magic:
            return True
    return False


def _is_silence_hallucination(text: str) -> bool:
    """
    Check if transcript matches known Whisper silence hallucinations.
    Normalizes by stripping non-alphanumeric characters and collapsing whitespace.
    """
    cleaned = re.sub(r"[^\w\s]", "", text).strip().lower()
    if cleaned in WHISPER_SILENCE_HALLUCINATIONS:
        return True
    if cleaned.startswith("subtitles by"):
        return True
    return False


def validate_audio_upload(
    audio_bytes: bytes,
    filename: str,
    content_type: Optional[str] = None,
) -> None:
    """
    Validate audio upload bytes for size, extension, content-type, and magic bytes.

    Raises:
        ValueError: with a descriptive message on any validation failure.
    """
    # 1. Reject empty files
    if not audio_bytes:
        raise ValueError("Audio file is empty. Please record and try again.")

    # 2. Reject files exceeding 10 MB
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError(
            f"Audio file is too large ({len(audio_bytes) // (1024*1024)} MB). "
            f"Maximum allowed size is 10 MB."
        )

    # 3. Check file extension
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"Unsupported audio format '.{ext}'. "
            f"Allowed formats: {', '.join(sorted(ALLOWED_EXTENSIONS))}."
        )

    # 4. Check content-type (if provided by the browser)
    if content_type:
        ct_lower = content_type.lower().split(";")[0].strip()
        if not any(ct_lower.startswith(p) for p in ALLOWED_CONTENT_TYPE_PREFIXES):
            raise ValueError(
                f"Unsupported content type '{content_type}'. "
                f"Expected audio or video/webm content."
            )

    # 5. Verify magic bytes signature
    if not _has_valid_magic(audio_bytes):
        raise ValueError(
            "Invalid audio file signature. The uploaded file does not match a recognized audio format."
        )


# ---------------------------------------------------------------------------
# STT — Groq Whisper
# ---------------------------------------------------------------------------

def transcribe_audio(
    audio_bytes: bytes,
    filename: str = "audio.webm",
    client: Any = None,
) -> str:
    """
    Transcribe audio bytes using Groq Whisper (whisper-large-v3-turbo).

    Args:
        audio_bytes: Raw audio bytes.
        filename: Filename hint (determines MIME type for the API).
        client: Optional injected Groq client (for unit testing).

    Returns:
        Stripped transcription text.

    Raises:
        ValueError: If the transcription result is empty or a silence hallucination.
    """
    if client is None:
        import groq
        api_key = os.getenv("GROQ_API_KEY", "")
        client = groq.Groq(api_key=api_key if api_key else "dummy_key")

    # Groq expects a file-like tuple: (filename, bytes_or_filelike, [mime_type])
    audio_file = (filename, io.BytesIO(audio_bytes))

    response = client.audio.transcriptions.create(
        model="whisper-large-v3-turbo",
        file=audio_file,
    )

    text = (response.text or "").strip()
    if not text or not re.search(r"[A-Za-z0-9\u0600-\u06FF]", text) or _is_silence_hallucination(text):
        raise ValueError("Empty transcription: audio was silent or unintelligible.")
    return text


# ---------------------------------------------------------------------------
# TTS — Edge-TTS
# ---------------------------------------------------------------------------

# Markdown symbols that should not be spoken aloud
_MARKDOWN_PATTERN = re.compile(r"[*#`_~>|]")


def clean_text_for_tts(text: str) -> str:
    """
    Strip markdown formatting symbols so Edge-TTS reads natural speech.
    Collapses excessive whitespace.
    """
    cleaned = _MARKDOWN_PATTERN.sub("", text or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


async def synthesize_speech(
    text: str,
    voice: str = "en-US-AriaNeural",
) -> bytes:
    """
    Async Edge-TTS MP3 synthesis.

    Returns MP3 bytes on success, or b"" if Edge-TTS raises any error,
    so a TTS outage never crashes the endpoint.
    """
    import edge_tts

    clean_text = clean_text_for_tts(text)
    if not clean_text:
        return b""

    try:
        communicate = edge_tts.Communicate(clean_text, voice)
        mp3_buffer = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                mp3_buffer.write(chunk["data"])
        audio_bytes = mp3_buffer.getvalue()
        return audio_bytes
    except Exception:
        # TTS failure is non-fatal: caller gets empty bytes and falls back to browser TTS
        return b""
