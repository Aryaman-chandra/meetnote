"""Tests for conversational Devanagari -> Romanized Hinglish transliteration and STT language resolution."""

from __future__ import annotations

from meetnote.models import TranscriptSegment, WordTimestamp
from meetnote.providers.stt import resolve_stt_language
from meetnote.transliterate import devanagari_to_hinglish, has_devanagari, romanize_segments


def test_devanagari_to_hinglish_conversational_examples() -> None:
    assert devanagari_to_hinglish("ठीक है ये मैं देख लूंगा") == "thik hai ye mai dekh lunga"
    assert (
        devanagari_to_hinglish("मैं कल सुबह 10 बजे मीटिंग जॉइन कर लूँगा")
        == "mai kal subah 10 baje meeting join kar lunga"
    )
    assert (
        devanagari_to_hinglish("root के साथ वाला जो पालक है वो 12 रूपय का मिल रहा है")
        == "root ke sath wala jo palak hai wo 12 rupaye ka mil raha hai"
    )
    out = devanagari_to_hinglish(
        "देखो जो हम प्रोफेशनली काम कर रहे हैं अपनी फिल्ड में उसको हम एक्जिक्यूट नहीं कर सकते हैं"
    )
    assert not has_devanagari(out)
    assert "dekho jo hum professionally kaam kar rahe hain apni field mein" in out
    assert "execute nahi kar sakte hain" in out


def test_devanagari_to_hinglish_leaves_pure_english_untouched() -> None:
    src = "Let's ship v0.2.0-beta.3 on Friday at 4:30 PM!"
    assert devanagari_to_hinglish(src) == src


def test_romanize_segments_updates_text_and_words() -> None:
    segs = [
        TranscriptSegment(
            start=1.0,
            end=3.5,
            speaker="Me",
            track="mic",
            text="ठीक है ये मैं देख लूंगा",
            words=[
                WordTimestamp(start=1.0, end=1.4, word="ठीक"),
                WordTimestamp(start=1.5, end=1.8, word="है"),
                WordTimestamp(start=1.9, end=2.2, word="ये"),
                WordTimestamp(start=2.3, end=2.6, word="मैं"),
                WordTimestamp(start=2.7, end=3.0, word="देख"),
                WordTimestamp(start=3.1, end=3.5, word="लूंगा"),
            ],
        )
    ]
    romanize_segments(segs)
    assert segs[0].text == "thik hai ye mai dekh lunga"
    assert [w.word for w in segs[0].words] == ["thik", "hai", "ye", "mai", "dekh", "lunga"]


def test_resolve_stt_language_modes() -> None:
    lang, rom, prompt = resolve_stt_language("hinglish")
    assert lang == "hi"
    assert rom is True
    assert prompt and "thik hai" in prompt

    lang_auto, rom_auto, prompt_auto = resolve_stt_language("")
    assert lang_auto is None
    assert rom_auto is False
    assert prompt_auto is None

    lang_hi, rom_hi, _ = resolve_stt_language("hi")
    assert lang_hi == "hi"
    assert rom_hi is False

    lang_en, rom_en, _ = resolve_stt_language("en")
    assert lang_en == "en"
    assert rom_en is False
