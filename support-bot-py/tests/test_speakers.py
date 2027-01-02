import io
import wave
from types import SimpleNamespace as NS

import httpx
import pytest

import video_translator
from settings import Settings
from speakers import split_by_speaker, transcribe_by_speaker


def wav(seconds: float) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * int(seconds * 16000))
    return out.getvalue()


class FakeOpenAI:
    """Answers with the length of each clip it is given."""

    def __init__(self, languages=("hy",), text=None):
        self.calls, self.languages, self.text = [], languages, text
        self.audio = NS(transcriptions=NS(create=self.create))

    async def create(self, **kw):
        with wave.open(io.BytesIO(kw["file"][1])) as w:
            seconds = w.getnframes() / w.getframerate()
        self.calls.append((round(seconds, 1), kw["extra_body"]))
        text = f"{seconds:.0f}s" if self.text is None else self.text
        return NS(text=text, model_dump=lambda: {"languages": [{"code": c} for c in self.languages]})


@pytest.mark.parametrize("turns, pieces", [
    # a short "uh-huh" stays inside the turn
    ([(0, 20, "a"), (5, 5.4, "b")], [(0, 20, "a")]),
    # a longer interruption cuts it
    ([(0, 20, "a"), (5, 8, "b")], [(0, 5, "a"), (5, 8, "b"), (8, 20, "a")]),
    # two interruptions that overlap each other
    ([(0, 100, "a"), (10, 20, "b"), (12, 30, "c")], [(0, 10, "a"), (10, 20, "b"), (20, 30, "c"), (30, 100, "a")]),
    # the next speaker starts before the previous one stops
    ([(0, 10, "a"), (9, 15, "b")], [(0, 10, "a"), (10, 15, "b")]),
    # same speaker after a pause: one piece
    ([(0, 4, "a"), (6, 9, "a")], [(0, 9, "a")]),
    # long monologue
    ([(0, 700, "a")], [(0, 300, "a"), (300, 600, "a"), (600, 700, "a")]),
    ([(0, 0.2, "a")], []),
])
def test_split_by_speaker(turns, pieces):
    assert split_by_speaker(turns) == pieces


@pytest.mark.asyncio
async def test_speakers_are_numbered_in_order_and_language_is_hinted():
    client = FakeOpenAI()
    turns = [(0, 2, "s7"), (2, 12, "s1"), (12, 13, "s7"), (13, 14, "s1")]
    text, language = await transcribe_by_speaker(wav(14), turns, client, Settings())
    assert text.split("\n") == ["Speaker 1: 2s", "Speaker 2: 10s", "Speaker 1: 1s", "Speaker 2: 1s"]
    assert language == "hy"
    # the longest piece of each speaker goes first, without a hint
    assert [hint for _, hint in client.calls] == [None, None, {"languages": ["hy"]}, {"languages": ["hy"]}]


@pytest.mark.asyncio
async def test_partly_english_recording_is_still_translated():
    _, language = await transcribe_by_speaker(wav(5), [(0, 5, "a")], FakeOpenAI(("en", "hy")), Settings())
    assert language == "hy"


@pytest.mark.asyncio
async def test_no_text_is_an_error():
    with pytest.raises(RuntimeError):
        await transcribe_by_speaker(wav(5), [(0, 5, "a")], FakeOpenAI(text=""), Settings())


@pytest.mark.asyncio
async def test_video_is_translated_without_speakers_when_ml_service_is_down(monkeypatch):
    async def down(*_, **__):
        raise httpx.ConnectError("no route")

    async def same(data, *_):
        return data

    async def fallback(*_):
        return "բարև", "hello", "hy"

    monkeypatch.setattr(video_translator, "diarize_wav", down)
    monkeypatch.setattr(video_translator, "to_wav16k", same)
    monkeypatch.setattr(video_translator, "_to_mp3", same)
    monkeypatch.setattr(video_translator, "_translate_fallback", fallback)
    result = await video_translator.translate_media(b"x", "a.mp4", None, Settings())
    assert result.translated_text == "hello" and result.path_used != "diarize"
