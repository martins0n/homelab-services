"""GPT-6 models answer 400 to max_tokens and to a non-default temperature. Most callers
swallow API errors and fall back to raw text, so a wrong parameter would go unnoticed."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai import AsyncOpenAI
from openai.resources.chat.completions import AsyncCompletions, Completions

import ban_bot.gpt as spam
import youtube_transcript
from gmail_service import settings as gmail_settings
from settings import Settings
from summarizer import make_summary_single_call
from utils import filter_context_size
from video_translator import _translate_fallback, translate_labelled_lines, translate_transcript


def _response(text):
    return MagicMock(choices=[MagicMock(message=MagicMock(content=text))])


@pytest.fixture
def chat():
    """Records chat calls and rejects what GPT-6 rejects."""
    calls = []
    answer = {"text": "ok"}

    def create(self, **kw):
        assert kw["model"].startswith("gpt-6")
        assert not {"max_tokens", "temperature", "top_p"} & kw.keys()
        assert kw["reasoning_effort"] == "none"
        calls.append(kw)
        return _response(answer["text"])

    async def acreate(self, **kw):
        return create(self, **kw)

    with patch.object(AsyncCompletions, "create", acreate), patch.object(Completions, "create", create):
        yield calls, answer


@pytest.mark.parametrize("text, expected", [
    ("Reason: an ad for a VPN.\nVerdict: Yes", True),
    ("Reason: a question about ETNA.\nVerdict: No", False),
    ("", False),
])
async def test_check_spam(chat, monkeypatch, text, expected):
    calls, answer = chat
    answer["text"] = text
    monkeypatch.setattr(spam, "spam_examples", ["buy now"])
    is_spam, reason = await spam.check_spam("hello {name}")
    assert (is_spam, reason) == (expected, text)
    assert calls[0]["messages"][0]["role"] == "system"
    assert "Text: ['hello {name}']" in calls[0]["messages"][1]["content"]


async def test_summaries_and_translation(chat):
    calls, _ = chat
    assert make_summary_single_call("text") == "ok"
    assert await youtube_transcript._summarize("x" * 30001, Settings()) == "ok"  # 2 chunks + combine
    assert await translate_transcript("Speaker 1: բարև", AsyncOpenAI(api_key="x"), Settings()) == "Speaker 1: ok"
    assert len(calls) == 5


@pytest.mark.parametrize("languages, expected", [([{"code": "hy"}], "hy"), ([], "unknown")])
async def test_fallback_reads_detected_language(chat, languages, expected):
    transcription = MagicMock(text="բարև", model_dump=lambda: {"text": "բարև", "languages": languages})
    client = MagicMock()
    client.audio.transcriptions.create = AsyncMock(return_value=transcription)
    client.chat.completions.create = AsyncMock(return_value=_response("hello"))
    assert await _translate_fallback(b"mp3", client, Settings()) == ("բարև", "hello", expected)


def test_context_filter_accepts_models_unknown_to_tiktoken():
    messages = [{"role": "user", "content": "hi"}]
    assert filter_context_size(messages, 100, gmail_settings.model) == messages


@pytest.mark.parametrize("answer, expected", [
    ("[1] one\n[2] two\n[3] three", "Speaker 1: one\nSpeaker 2: two\nSpeaker 1: three"),
    # an extra turn inside line 1 must not shift the speakers after it
    ("[1] one\nThank you.\n[2] two\n[3] three", "Speaker 1: one Thank you.\nSpeaker 2: two\nSpeaker 1: three"),
    ("[1] one\n[1] more\n[2] two\n[3] three", "Speaker 1: one more\nSpeaker 2: two\nSpeaker 1: three"),
    ("[1] one\n[3] three", "Speaker 1: one\nSpeaker 2: բ\nSpeaker 1: three"),  # lost line stays as it was
    ("I'm unable to translate this", None),
    ("", None),
])
async def test_speaker_labels_survive_translation(answer, expected):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=_response(answer))
    assert await translate_labelled_lines("Speaker 1: ա\nSpeaker 2: բ\nSpeaker 1: գ", client, Settings()) == expected
    sent = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert sent == "[1] ա\n[2] բ\n[3] գ"
