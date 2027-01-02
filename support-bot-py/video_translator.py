import asyncio
import os
import re
import shutil
import tempfile
from dataclasses import dataclass

import httpx
import openai as openai_exc
from loguru import logger
from openai import AsyncOpenAI

from settings import Settings
from speakers import diarize_wav, to_wav16k, transcribe_by_speaker

_REFUSAL_PHRASES = (
    "i can't assist",
    "i cannot assist",
    "i'm unable to",
    "i am unable to",
    "i can't help",
    "i cannot help",
    "against my guidelines",
    "i'm sorry, but i can",
)


@dataclass
class TranslateResult:
    translated_text: str
    path_used: str  # "diarize" | "fallback"
    source_lang: str | None = None
    original_text: str | None = None


_DIARIZE_TRANSLATE_PROMPT = """\
You are given a transcript of a conversation. Each line is one turn and begins with its number, like "[3] text".

Translate it to English. Write exactly one output line per input line, beginning with the same number. Translate each line in place: never split a line, merge lines or move text between them, even if a line seems to contain a reply from somebody else. If a line is already in English, keep it verbatim.

Output only the numbered lines, no preamble.
"""

_LABELLED_LINE_RE = re.compile(r"^(Speaker \d+: ?)?(.*)$")
_NUMBERED_LINE_RE = re.compile(r"^\s*\[(\d+)\]\s*(.*)$")


async def translate_labelled_lines(text: str, client: AsyncOpenAI, settings: Settings) -> str | None:
    """Translate 'Speaker N: text' lines to English; None if the model refused.

    The model sees numbers instead of labels and the labels are put back here. Asked to
    keep the labels itself, it sometimes adds a turn and swaps the speakers after it."""
    lines = [_LABELLED_LINE_RE.match(ln).groups() for ln in text.split("\n")]
    resp = await client.chat.completions.create(
        model=settings.model_transcript,
        messages=[
            {"role": "system", "content": _DIARIZE_TRANSLATE_PROMPT},
            {"role": "user", "content": "\n".join(f"[{i}] {body}" for i, (_, body) in enumerate(lines, 1))},
        ],
        max_completion_tokens=16000,
        reasoning_effort=settings.reasoning_effort,
    )
    answer = (resp.choices[0].message.content or "").strip()
    if not answer or _is_refusal(answer):
        return None

    translated: dict[int, str] = {}
    number = 1
    for ln in answer.split("\n"):
        m = _NUMBERED_LINE_RE.match(ln)
        if m:
            number, ln = int(m[1]), m[2]
        translated[number] = f"{translated.get(number, '')} {ln.strip()}".strip()

    missing = [i for i in range(1, len(lines) + 1) if not translated.get(i)]
    if missing:
        logger.warning(f"translate: {len(missing)} of {len(lines)} lines came back empty, keeping the original")
    return "\n".join(f"{label or ''}{translated.get(i) or body}" for i, (label, body) in enumerate(lines, 1))


async def translate_transcript(text: str, client: AsyncOpenAI, settings: Settings) -> str:
    """Translate a diarized transcript to English, chunked on speaker-line
    boundaries, keeping every 'Speaker N:' label intact."""
    lines = text.split("\n")
    chunks, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > 12000:
            chunks.append(cur)
            cur = ln
        else:
            cur = f"{cur}\n{ln}" if cur else ln
    if cur:
        chunks.append(cur)

    out = []
    for i, chunk in enumerate(chunks):
        logger.info(f"diarize-translate chunk {i + 1}/{len(chunks)} ({len(chunk)} chars)")
        out.append(await translate_labelled_lines(chunk, client, settings) or chunk)
    return "\n".join(out)


def _ext(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


async def _to_mp3(file_bytes: bytes, filename: str) -> bytes:
    """Transcode any audio/video to 16kHz mono mp3 via ffmpeg.

    The transcription endpoint has been observed to 500 on some Telegram mp4 files.
    """
    if _ext(filename) == "mp3":
        return file_bytes
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not available on PATH — install ffmpeg to translate media")

    ext = _ext(filename) or "bin"
    with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as inf:
        inf.write(file_bytes)
        in_path = inf.name

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i", in_path,
            "-vn",
            "-acodec", "libmp3lame",
            "-ab", "64k",
            "-ar", "16000",
            "-ac", "1",
            "-f", "mp3",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            snippet = err.decode("utf-8", errors="replace")[-500:]
            raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {snippet}")
        if not out:
            raise RuntimeError("ffmpeg produced empty output")
        return out
    finally:
        try:
            os.unlink(in_path)
        except OSError:
            pass


def _is_refusal(text: str | None) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(p in low for p in _REFUSAL_PHRASES)


async def _translate_diarize(
    file_bytes: bytes,
    filename: str,
    openai_client: AsyncOpenAI,
    settings: Settings,
) -> tuple[str, str, str]:
    """Primary path: with speaker labels. Returns (original, translated, source_lang)."""
    wav = await to_wav16k(file_bytes, _ext(filename) or "bin")
    turns = await diarize_wav(wav, settings)
    original, source_lang = await transcribe_by_speaker(wav, turns, openai_client, settings)
    translated = original if source_lang == "en" else await translate_transcript(original, openai_client, settings)
    return original, translated, source_lang


async def _translate_fallback(
    mp3_bytes: bytes,
    openai_client: AsyncOpenAI,
    settings: Settings,
) -> tuple[str, str, str]:
    transcription = await openai_client.audio.transcriptions.create(
        model=settings.model_transcription,
        file=("audio.mp3", mp3_bytes),
        response_format="json",
    )
    original_text = (transcription.text or "").strip()
    # gpt-transcribe returns languages=[{"code": "fr"}], empty when it is not sure.
    languages = transcription.model_dump().get("languages") or []
    source_lang = languages[0]["code"] if languages else "unknown"

    if not original_text:
        raise RuntimeError("fallback: empty transcription")

    if source_lang.lower() in ("en", "english"):
        return original_text, original_text, source_lang

    chunk_size = 15000
    chunks = [original_text[i:i + chunk_size] for i in range(0, len(original_text), chunk_size)]
    translated_chunks: list[str] = []
    for i, chunk in enumerate(chunks):
        logger.info(f"fallback translate chunk {i + 1}/{len(chunks)} ({len(chunk)} chars)")
        resp = await openai_client.chat.completions.create(
            model=settings.model_transcript,
            messages=[{
                "role": "user",
                "content": (
                    "Translate the following transcript to English. Preserve meaning accurately. "
                    "Output only the translation, no preamble.\n\n" + chunk
                ),
            }],
            max_completion_tokens=16000,
            reasoning_effort=settings.reasoning_effort,
        )
        chunk_text = resp.choices[0].message.content or ""
        if _is_refusal(chunk_text):
            logger.warning(f"fallback chunk {i + 1} refused, using original")
            translated_chunks.append(chunk)
        else:
            translated_chunks.append(chunk_text.strip())

    return original_text, "\n".join(translated_chunks), source_lang


_RECOVERABLE_ERRORS = (
    openai_exc.BadRequestError,
    openai_exc.NotFoundError,
    openai_exc.APIError,
    httpx.HTTPError,  # ml-service is down or too slow
    RuntimeError,
)


async def translate_media(
    file_bytes: bytes,
    filename: str,
    openai_client: AsyncOpenAI,
    settings: Settings,
) -> TranslateResult:
    try:
        original_text, translated_text, source_lang = await _translate_diarize(
            file_bytes, filename, openai_client, settings
        )
        return TranslateResult(
            translated_text=translated_text,
            path_used="diarize",
            source_lang=source_lang,
            original_text=original_text,
        )
    except _RECOVERABLE_ERRORS as e:
        logger.warning(f"diarize path failed ({type(e).__name__}: {e}); falling back to text without speakers")

    mp3_bytes = await _to_mp3(file_bytes, filename)
    logger.info(f"audio normalized: {len(file_bytes)} bytes ({filename}) -> {len(mp3_bytes)} bytes (mp3)")
    original_text, translated_text, source_lang = await _translate_fallback(
        mp3_bytes, openai_client, settings
    )
    return TranslateResult(
        translated_text=translated_text,
        path_used="fallback",
        source_lang=source_lang,
        original_text=original_text,
    )


if __name__ == "__main__":
    import asyncio
    import sys

    async def _main():
        audio_path = sys.argv[1] if len(sys.argv) > 1 else "samples/test.mp3"
        with open(audio_path, "rb") as f:
            file_bytes = f.read()
        settings = Settings()
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        result = await translate_media(
            file_bytes,
            filename=audio_path.rsplit("/", 1)[-1],
            openai_client=client,
            settings=settings,
        )
        print(f"path_used:     {result.path_used}")
        print(f"source_lang:   {result.source_lang}")
        print(f"original_text: {result.original_text!r}")
        print("---- translation ----")
        print(result.translated_text)

    asyncio.run(_main())
