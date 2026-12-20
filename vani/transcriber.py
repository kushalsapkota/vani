"""100% Local Nepali & English Speech-to-Text + Emergency Urgency Triage for Vani.

All AI processing runs locally on-server (no external cloud APIs):
1. Local `faster-whisper` (CTranslate2 int8 CPU) with Nepali (`ne`) support & in-memory model cache.
2. Built-in WAV inspector + Nepali/English keyword urgency scorer.
"""

from __future__ import annotations

import os
import threading
import wave
from typing import Any

# Nepali (Devanagari), Romanized Nepali, and English emergency triage rules
TRIAGE_RULES: list[tuple[str, int, list[str]]] = [
    (
        "VIOLENCE",
        95,
        [
            "हत्या", "गोली", "चक्कु", "बम", "अपहरण", "बलात्कार",
            "hatya", "goli", "marna",
            "murder", "gun", "shot", "shoot", "stab", "knife", "bomb", "kidnap", "hostage", "weapon",
        ],
    ),
    (
        "FIRE",
        92,
        [
            "आगो", "आगलागी", "जलेको", "धुवाँ", "दमकल",
            "aago", "ago", "aaglagi", "damkal",
            "fire", "burning", "smoke", "explosion", "blast",
        ],
    ),
    (
        "MEDICAL",
        90,
        [
            "रगत", "बेहोस", "हृदयघात", "सास", "मृत्यु", "एम्बुलेन्स", "हस्पताल", "अस्पताल",
            "ragat", "behos", "ambulance",
            "bleeding", "unconscious", "heart attack", "stroke", "not breathing", "dying", "ambulance", "critical",
        ],
    ),
    (
        "ACCIDENT",
        85,
        [
            "दुर्घटना", "एक्सिडेन्ट", "एक्सिडेन्ड", "एक्सिरेंट", "गाडी", "ठक्कर", "पहिरो", "बाढी",
            "durghatana", "pahiro", "badhi",
            "accident", "crash", "collision", "landslide", "flood", "trapped",
        ],
    ),
    (
        "THEFT",
        75,
        [
            "लुटपाट", "चोरी", "डकैती", "झगडा", "कुटपिट", "खतरा", "तुरुन्त", "पुलिस", "छिटो",
            "lutpat", "chori", "jhagada", "kutpit", "turunta",
            "robbery", "theft", "burglary", "fight", "assault", "injured", "urgent", "threat",
        ],
    ),
    (
        "GENERAL",
        55,
        [
            "हराएको", "हल्ला", "शंकास्पद", "जाम", "विवाद", "प्रहरी",
            "harayeko", "halla", "prahari",
            "missing", "suspicious", "noise", "traffic", "dispute", "complaint", "police", "help",
        ],
    ),
]


def analyze_emergency_text(text: str) -> dict[str, Any]:
    """Classify emergency category and compute urgency_score (0-100) from Nepali/English text."""
    lower = text.lower()
    best_cat = "GENERAL"
    best_score = 35
    matched: list[str] = []

    for cat, base_score, keywords in TRIAGE_RULES:
        hits = [kw for kw in keywords if kw in lower]
        if hits:
            matched.extend(hits)
            if base_score > best_score:
                best_score = base_score
                best_cat = cat

    # Boost slightly if multiple emergency keywords appear
    score = min(100, best_score + min(5, max(0, len(matched) - 1) * 2))

    if score >= 88:
        level = "CRITICAL"
    elif score >= 70:
        level = "HIGH"
    elif score >= 45:
        level = "MEDIUM"
    else:
        level = "LOW"

    clean = " ".join(text.split())
    summary = clean[:140] + ("..." if len(clean) > 140 else "")
    if not summary:
        summary = "Voice message recorded (no speech text detected)"

    return {
        "category": best_cat,
        "urgency_score": score,
        "urgency_level": level,
        "matched_keywords": matched[:8],
        "summary": summary,
    }


def inspect_wav(audio_path: str) -> dict[str, Any]:
    """Read basic metadata from a WAV file using stdlib wave."""
    if not audio_path or not os.path.isfile(audio_path):
        return {"exists": False, "duration_sec": 0.0}
    try:
        with wave.open(audio_path, "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate() or 8000
            return {
                "exists": True,
                "channels": wf.getnchannels(),
                "sample_rate": rate,
                "duration_sec": round(frames / float(rate), 2),
            }
    except Exception:
        return {"exists": True, "duration_sec": 0.0}


_MODEL_LOCK = threading.Lock()
_CACHED_MODEL: Any = None
_CACHED_MODEL_NAME: str = ""


def _detect_device() -> tuple[str, str]:
    """Select CUDA GPU (int8_float16) if available, otherwise CPU (int8)."""
    req_dev = os.environ.get("VANI_WHISPER_DEVICE", "auto").lower()
    if req_dev == "cpu":
        return "cpu", os.environ.get("VANI_WHISPER_COMPUTE", "int8")
    try:
        import ctranslate2  # type: ignore[import-not-found]

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", os.environ.get("VANI_WHISPER_COMPUTE", "int8_float16")
    except Exception:
        pass
    if req_dev == "cuda":
        return "cuda", os.environ.get("VANI_WHISPER_COMPUTE", "int8_float16")
    return "cpu", os.environ.get("VANI_WHISPER_COMPUTE", "int8")


def get_stt_status() -> dict[str, Any]:
    """Report local AI STT availability, device, and configured model."""
    device, compute_type = _detect_device()
    default_model = "Dragneel/whisper-medium-nepali-openslr-ct2" if device == "cuda" else "small"
    model_name = os.environ.get("VANI_WHISPER_MODEL", default_model)
    try:
        import faster_whisper  # type: ignore[import-not-found]  # noqa: F401

        available = True
    except ImportError:
        available = False
    return {
        "local_only": True,
        "faster_whisper_installed": available,
        "device": device,
        "compute_type": compute_type,
        "model": model_name,
        "loaded": _CACHED_MODEL is not None,
    }


def _get_whisper_model() -> tuple[Any, str] | None:
    """Load and cache local faster-whisper model in memory."""
    global _CACHED_MODEL, _CACHED_MODEL_NAME
    device, compute_type = _detect_device()
    default_model = "Dragneel/whisper-medium-nepali-openslr-ct2" if device == "cuda" else "small"
    model_size = os.environ.get("VANI_WHISPER_MODEL", default_model)
    model_dir = os.environ.get("VANI_MODEL_DIR", "/data/models")
    with _MODEL_LOCK:
        if _CACHED_MODEL is not None and _CACHED_MODEL_NAME == model_size:
            return _CACHED_MODEL, model_size
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]
        except ImportError:
            return None
        os.makedirs(model_dir, exist_ok=True)
        try:
            _CACHED_MODEL = WhisperModel(
                model_size,
                device=device,
                compute_type=compute_type,
                download_root=model_dir,
                local_files_only=True,
            )
        except Exception:
            _CACHED_MODEL = WhisperModel(
                model_size,
                device=device,
                compute_type=compute_type,
                download_root=model_dir,
            )
        _CACHED_MODEL_NAME = model_size
        return _CACHED_MODEL, model_size


def _load_wav_16k_float32(audio_path: str) -> Any:
    """Decode PCM WAV with stdlib wave + numpy and resample to 16kHz mono float32.

    Avoids PyAV (`av.open(..., metadata_errors=...)`) version incompatibilities in faster-whisper.
    """
    import numpy as np  # type: ignore[import-not-found]

    with wave.open(audio_path, "rb") as wf:
        channels = wf.getnchannels()
        sample_rate = wf.getframerate()
        sampwidth = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())

    if sampwidth == 2:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 4:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth}")

    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)

    if sample_rate != 16000 and len(samples) > 0:
        new_len = int(round(len(samples) * 16000.0 / float(sample_rate)))
        old_idx = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        new_idx = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
        samples = np.interp(new_idx, old_idx, samples).astype(np.float32)

    return samples


def _transcribe_via_faster_whisper(audio_path: str, language: str = "ne") -> dict[str, str] | None:
    """Transcribe locally with cached faster-whisper int8 model."""
    if not os.path.isfile(audio_path):
        return None
    loaded = _get_whisper_model()
    if loaded is None:
        return None
    model, model_size = loaded
    audio_input: Any = audio_path
    try:
        audio_input = _load_wav_16k_float32(audio_path)
    except Exception:
        audio_input = audio_path
    segments, info = model.transcribe(
        audio_input,
        language=language,
        beam_size=5,
        vad_filter=False,
        initial_prompt=(
            "नमस्ते, तपाईंको समस्या के हो? यहाँ आगो लागेको छ, दुर्घटना भयो, पुलिस पठाइदिनुहोस्।"
            if language == "ne"
            else None
        ),
    )
    text = " ".join(seg.text.strip() for seg in segments).strip()
    return {"text": text, "backend": f"local-faster-whisper-{model_size} ({info.language})"}


def transcribe_and_triage(
    *,
    audio_path: str = "",
    text_override: str = "",
    nepali_override: str = "",
    language: str = "ne",
) -> dict[str, Any]:
    """Transcribe caller audio 100% locally (Nepali/English) and compute urgency triage note."""
    transcript_ne = nepali_override.strip()
    transcript_en = text_override.strip()
    backend = "local-text"

    if audio_path and not (transcript_ne or transcript_en):
        stt = _transcribe_via_faster_whisper(audio_path, language=language)
        if stt is not None:
            backend = stt["backend"]
            if language == "ne":
                transcript_ne = stt["text"]
            else:
                transcript_en = stt["text"]
        else:
            wav_info = inspect_wav(audio_path)
            backend = "local-wav-fallback"
            dur = wav_info.get("duration_sec", 0.0)
            transcript_en = f"[Local audio recorded ({dur}s) — install faster-whisper for Nepali STT]"

    combined = " ".join(p for p in (transcript_ne, transcript_en) if p)
    triage = analyze_emergency_text(combined)

    return {
        "transcript_ne": transcript_ne,
        "transcript_en": transcript_en,
        "summary": triage["summary"],
        "category": triage["category"],
        "urgency_score": triage["urgency_score"],
        "urgency_level": triage["urgency_level"],
        "matched_keywords": triage["matched_keywords"],
        "stt_backend": backend,
    }
