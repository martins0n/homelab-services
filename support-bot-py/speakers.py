"""Who said what: speaker turns from ml-service, the words of each turn from OpenAI.

On 5 minutes of an Armenian interview gpt-transcribe agreed with YouTube's captions on
85% of the words, Groq's Whisper large-v3 on 21% (it dropped whole passages). It returns
no timestamps, so the audio is cut by speaker turn before transcription, not after.
"""
import asyncio
import io
import os
import tempfile
import wave

import httpx
from loguru import logger
from openai import AsyncOpenAI

from settings import Settings

SAMPLE_RATE = 16000
MIN_PIECE_SEC = 0.3
MIN_INTERRUPTION_SEC = 1.0
MAX_PIECE_SEC = 300.0
PAD_SEC = 0.15
CONCURRENCY = 8

Turn = tuple[float, float, str]  # start, end, speaker


async def to_wav16k(in_bytes: bytes, in_ext: str) -> bytes:
    """16 kHz mono s16le wav of any audio or video."""
    with tempfile.NamedTemporaryFile(suffix=f".{in_ext}", delete=False) as inf:
        inf.write(in_bytes)
        in_path = inf.name
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", in_path, "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "pcm_s16le", "-f", "wav", "pipe:1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0 or not out:
            raise RuntimeError(f"ffmpeg failed: {err.decode('utf-8', 'replace')[-400:]}")
        return out
    finally:
        try:
            os.unlink(in_path)
        except OSError:
            pass


def _scaled_timeout(duration_sec: float, settings: Settings) -> httpx.Timeout:
    """Read timeout scaled to audio length (pyannote on CPU runs ~real-time or
    slower); connect stays short so an unreachable ml-service fails fast."""
    read = max(
        float(settings.diarize_timeout),
        settings.diarize_timeout_base + duration_sec * settings.diarize_realtime_factor,
    )
    logger.info(f"diarize: ml-service read timeout = {read:.0f}s for ~{duration_sec/60:.0f} min audio")
    return httpx.Timeout(read, connect=15.0)


async def _diarize(settings: Settings, duration_sec: float, num_speakers: int, data: dict, files=None) -> list[Turn]:
    if num_speakers and num_speakers > 0:
        data["num_speakers"] = str(num_speakers)
    async with httpx.AsyncClient(timeout=_scaled_timeout(duration_sec, settings)) as client:
        r = await client.post(settings.ml_service_url.rstrip("/") + "/diarize", data=data, files=files)
        r.raise_for_status()
        return [(float(t["start"]), float(t["end"]), t["speaker"]) for t in r.json().get("turns", [])]


async def diarize_url(
    url: str, proxy: str | None, settings: Settings, duration_sec: float, num_speakers: int = -1
) -> list[Turn]:
    """ml-service downloads the audio itself."""
    data = {"url": url, "proxy": proxy} if proxy else {"url": url}
    return await _diarize(settings, duration_sec, num_speakers, data)


async def diarize_wav(wav: bytes, settings: Settings, num_speakers: int = -1) -> list[Turn]:
    duration_sec = len(wav) / (2 * SAMPLE_RATE)
    return await _diarize(settings, duration_sec, num_speakers, {}, {"file": ("audio.wav", wav, "audio/wav")})


def split_by_speaker(turns: list[Turn]) -> list[Turn]:
    """Consecutive pieces to transcribe, each second of audio in at most one of them.

    Turns overlap when people talk at once. A short "uh-huh" stays inside the turn it
    falls into; a longer interruption by somebody else cuts that turn in two."""
    flat: list[Turn] = []
    for start, end, speaker in sorted(turns):
        if flat and start < flat[-1][1]:
            prev_start, prev_end, prev_speaker = flat[-1]
            start = max(start, prev_start)  # what is before it already belongs to somebody
            if end <= prev_end:
                if speaker != prev_speaker and end - start >= MIN_INTERRUPTION_SEC:
                    flat[-1:] = [(prev_start, start, prev_speaker), (start, end, speaker), (end, prev_end, prev_speaker)]
                continue
            start = prev_end
        flat.append((start, end, speaker))

    pieces: list[Turn] = []
    for start, end, speaker in flat:
        if end - start < MIN_PIECE_SEC:
            continue
        if pieces and pieces[-1][2] == speaker and end - pieces[-1][0] <= MAX_PIECE_SEC:
            pieces[-1] = (pieces[-1][0], end, speaker)
            continue
        while end - start > MAX_PIECE_SEC:
            pieces.append((start, start + MAX_PIECE_SEC, speaker))
            start += MAX_PIECE_SEC
        pieces.append((start, end, speaker))
    return pieces


async def transcribe_by_speaker(
    wav: bytes, turns: list[Turn], client: AsyncOpenAI, settings: Settings
) -> tuple[str, str]:
    """('Speaker 1: ...' lines, language code). Speakers are numbered as they appear."""
    pieces = split_by_speaker(turns)
    if not pieces:
        raise RuntimeError("no speech found")
    with wave.open(io.BytesIO(wav)) as w:
        # ffmpeg cannot seek back in a pipe to write the real length, so read to the end
        pcm = w.readframes(len(wav) // 2)

    def cut(start: float, end: float) -> bytes:
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(pcm[2 * int(max(0.0, start - PAD_SEC) * SAMPLE_RATE):2 * int((end + PAD_SEC) * SAMPLE_RATE)])
        return out.getvalue()

    limit = asyncio.Semaphore(CONCURRENCY)

    async def transcribe(piece: Turn, languages: list[str]) -> tuple[str, list[str]]:
        async with limit:
            r = await client.audio.transcriptions.create(
                model=settings.model_transcription,
                file=("audio.wav", cut(piece[0], piece[1])),
                response_format="json",
                extra_body={"languages": languages} if languages else None,
            )
        return (r.text or "").strip(), [x["code"] for x in r.model_dump().get("languages") or []]

    # The language of a one-second reply is a guess, so each speaker's longest piece goes
    # first and the languages found there are given as hints for all the others.
    longest: dict[str, int] = {}
    for i, (start, end, speaker) in enumerate(pieces):
        best = longest.get(speaker)
        if best is None or end - start > pieces[best][1] - pieces[best][0]:
            longest[speaker] = i
    first = sorted(longest.values(), key=lambda i: pieces[i][0] - pieces[i][1])
    results = dict(zip(first, await asyncio.gather(*(transcribe(pieces[i], []) for i in first))))
    languages = list(dict.fromkeys(code for i in first for code in results[i][1]))
    rest = [i for i in range(len(pieces)) if i not in results]
    results.update(zip(rest, await asyncio.gather(*(transcribe(pieces[i], languages) for i in rest))))
    logger.info(f"transcribed {len(pieces)} pieces, {len(longest)} speakers, languages {languages}")

    numbers: dict[str, int] = {}
    lines: list[tuple[int, str]] = []
    for i, (_, _, speaker) in enumerate(pieces):
        text = " ".join(results[i][0].split())
        if not text:
            continue
        number = numbers.setdefault(speaker, len(numbers) + 1)
        if lines and lines[-1][0] == number:
            lines[-1] = (number, f"{lines[-1][1]} {text}")
        else:
            lines.append((number, text))
    if not lines:
        raise RuntimeError("transcription returned no text")
    # Callers skip translation for "en", so a partly English recording must not be called that.
    language = next((code for code in languages if code != "en"), languages[0] if languages else "unknown")
    return "\n".join(f"Speaker {n}: {text}" for n, text in lines), language
