# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Multilingual & India-first voice locale catalog, default voice bindings, and STT keyterm boosting."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class VoiceLocaleSpec:
    code: str
    label: str
    group: str  # "dynamic" | "indic" | "global"
    sarvam_code: str | None
    deepgram_code: str
    azure_voice: str
    sarvam_speaker: str = "anushka"


SUPPORTED_VOICE_LOCALES: Final[tuple[VoiceLocaleSpec, ...]] = (
    VoiceLocaleSpec(
        "auto_detect",
        "Auto-detect (Multilingual / Code-Switching)",
        "dynamic",
        "unknown",
        "multi",
        "en-IN-NeerjaNeural",
    ),
    # India & Regional Languages (Indic + Hinglish)
    VoiceLocaleSpec("en-IN", "English (India)", "indic", "en-IN", "en-IN", "en-IN-NeerjaNeural"),
    VoiceLocaleSpec("hi-IN", "Hindi (India)", "indic", "hi-IN", "hi", "hi-IN-SwaraNeural"),
    VoiceLocaleSpec("hi-Latn", "Hinglish (Hindi-English Code-Switched)", "indic", "hi-IN", "hi", "hi-IN-SwaraNeural"),
    VoiceLocaleSpec("ta-IN", "Tamil (India)", "indic", "ta-IN", "ta", "ta-IN-PallaviNeural"),
    VoiceLocaleSpec("te-IN", "Telugu (India)", "indic", "te-IN", "te", "te-IN-ShrutiNeural"),
    VoiceLocaleSpec("kn-IN", "Kannada (India)", "indic", "kn-IN", "kn", "kn-IN-SapnaNeural"),
    VoiceLocaleSpec("ml-IN", "Malayalam (India)", "indic", "ml-IN", "ml", "ml-IN-SobhanaNeural"),
    VoiceLocaleSpec("mr-IN", "Marathi (India)", "indic", "mr-IN", "mr", "mr-IN-AarohiNeural"),
    VoiceLocaleSpec("bn-IN", "Bengali (India)", "indic", "bn-IN", "bn", "bn-IN-TanishaaNeural"),
    VoiceLocaleSpec("gu-IN", "Gujarati (India)", "indic", "gu-IN", "gu", "gu-IN-DhwaniNeural"),
    VoiceLocaleSpec("pa-IN", "Punjabi (India)", "indic", "pa-IN", "pa", "pa-IN-OjasNeural"),
    VoiceLocaleSpec("or-IN", "Odia (India)", "indic", "od-IN", "or", "or-IN-SubhasiniNeural"),
    VoiceLocaleSpec("as-IN", "Assamese (India)", "indic", None, "as", "as-IN-YashicaNeural"),
    VoiceLocaleSpec("ur-IN", "Urdu (India)", "indic", None, "ur", "ur-IN-GulNeural"),
    # Global Languages
    VoiceLocaleSpec("en-US", "English (United States)", "global", "en-IN", "en-US", "en-US-AvaMultilingualNeural"),
    VoiceLocaleSpec("en-GB", "English (United Kingdom)", "global", "en-IN", "en-GB", "en-GB-SoniaNeural"),
    VoiceLocaleSpec("es-ES", "Spanish", "global", None, "es", "es-ES-ElviraNeural"),
    VoiceLocaleSpec("fr-FR", "French", "global", None, "fr", "fr-FR-DeniseNeural"),
    VoiceLocaleSpec("de-DE", "German", "global", None, "de", "de-DE-KatjaNeural"),
    VoiceLocaleSpec("ar-SA", "Arabic", "global", None, "ar", "ar-SA-ZariyahNeural"),
    VoiceLocaleSpec("ja-JP", "Japanese", "global", None, "ja", "ja-JP-NanamiNeural"),
    VoiceLocaleSpec("pt-BR", "Portuguese (Brazil)", "global", None, "pt-BR", "pt-BR-FranciscaNeural"),
    VoiceLocaleSpec("zh-CN", "Mandarin Chinese", "global", None, "zh-CN", "zh-CN-XiaoxiaoNeural"),
)

LOCALE_BY_CODE: Final[dict[str, VoiceLocaleSpec]] = {entry.code: entry for entry in SUPPORTED_VOICE_LOCALES}

# Common short aliases ("es", "fr", "de", "ar", "ja", "pt", "zh", "hi", "en")
SHORT_LOCALE_ALIASES: Final[dict[str, str]] = {
    "en": "en-IN",
    "hi": "hi-IN",
    "ta": "ta-IN",
    "te": "te-IN",
    "kn": "kn-IN",
    "ml": "ml-IN",
    "mr": "mr-IN",
    "bn": "bn-IN",
    "gu": "gu-IN",
    "pa": "pa-IN",
    "or": "or-IN",
    "as": "as-IN",
    "ur": "ur-IN",
    "es": "es-ES",
    "fr": "fr-FR",
    "de": "de-DE",
    "ar": "ar-SA",
    "ja": "ja-JP",
    "pt": "pt-BR",
    "zh": "zh-CN",
}

DEFAULT_ENTERPRISE_KEYTERMS: Final[tuple[str, ...]] = (
    "AgenticOrg",
    "Grantex",
    "GSTIN",
    "GSTR-1",
    "GSTR-2B",
    "GSTR-3B",
    "TDS",
    "MSME",
    "NACH",
    "UPI AutoPay",
    "e-Invoice",
    "IRN",
    "HSN",
    "IFSC",
    "PAN",
)


def normalize_voice_locale(code: str | None) -> VoiceLocaleSpec:
    """Resolve a caller-supplied language tag to a canonical ``VoiceLocaleSpec``."""
    raw = (code or "en-IN").strip()
    if raw in LOCALE_BY_CODE:
        return LOCALE_BY_CODE[raw]
    lower = raw.lower()
    if lower in SHORT_LOCALE_ALIASES:
        return LOCALE_BY_CODE[SHORT_LOCALE_ALIASES[lower]]
    for known_code, spec in LOCALE_BY_CODE.items():
        if known_code.lower() == lower:
            return spec
    return LOCALE_BY_CODE["en-IN"]


def is_indic_locale(code: str | None) -> bool:
    spec = normalize_voice_locale(code)
    return spec.group == "indic"


def build_stt_keyterms(custom_terms: list[str] | tuple[str, ...] | None = None, *, limit: int = 40) -> list[str]:
    """Merge custom tenant/agent vocabulary with default enterprise & Indian financial keyterms."""
    seen: set[str] = set()
    merged: list[str] = []
    for raw in (*(custom_terms or ()), *DEFAULT_ENTERPRISE_KEYTERMS):
        term = str(raw or "").strip()
        if not term or len(term) > 64:
            continue
        key = term.lower()
        if key not in seen:
            seen.add(key)
            merged.append(term)
        if len(merged) >= limit:
            break
    return merged


def resolve_tts_voice_for_locale(
    engine: str,
    locale: str | None,
    preferred_voice: str | None = None,
) -> str:
    """Choose a natural default voice identifier for ``(engine, locale)`` when none is specified."""
    if preferred_voice and preferred_voice.strip():
        return preferred_voice.strip()
    spec = normalize_voice_locale(locale)
    eng = (engine or "").strip().lower()
    if eng in {"sarvam", "tts_sarvam"}:
        return spec.sarvam_speaker
    if eng in {"azure", "tts_azure"}:
        return spec.azure_voice
    if eng in {"openai", "tts_openai"}:
        return "alloy"
    if eng in {"elevenlabs", "tts_elevenlabs"}:
        # Multilingual Flash v2.5 default pre-made voice ID ("Aria")
        return "9BWtsMINqrJLrRacOk9x"
    if eng in {"cartesia", "tts_cartesia"}:
        # Cartesia Sonic multilingual warm conversational voice UUID
        return "694f9389-aac1-45b6-b726-9d9369183238"
    return "en_US-lessac-medium"
