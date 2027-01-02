"""Speaker-diarized YouTube transcripts.

Pipeline:
  1. text and speakers:
       - the video has captions: YouTube's own text in the original language (free,
         accurate), turns from ml-service, each cue goes to the max-overlap speaker
       - no captions: speakers.py cuts the audio by turn and transcribes each one
  2. translate to English, keeping the speaker labels
  3. publish to Telegraph
"""
import asyncio
import os
import re
import tempfile

from loguru import logger
from openai import AsyncOpenAI
from youtube_transcript_api import YouTubeTranscriptApi

from settings import Settings
from speakers import diarize_url, diarize_wav, to_wav16k, transcribe_by_speaker
from tts_client import voice_for_speaker
from video_translator import translate_transcript
from youtube import get_youtube_id
from youtube_transcript import _create_telegraph_pages, _summarize


async def _download_audio(url: str, proxy: str | None) -> tuple[bytes, str]:
    """Download bestaudio via yt-dlp into a temp dir; return (bytes, ext)."""
    with tempfile.TemporaryDirectory() as d:
        out_tmpl = os.path.join(d, "audio.%(ext)s")
        args = ["yt-dlp", "-q", "--no-warnings", "-f", "bestaudio", "-o", out_tmpl]
        if proxy:
            args += ["--proxy", proxy]
        args.append(url)
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"yt-dlp failed: {err.decode('utf-8', 'replace')[-400:]}")
        files = os.listdir(d)
        if not files:
            raise RuntimeError("yt-dlp produced no output")
        path = os.path.join(d, files[0])
        with open(path, "rb") as f:
            return f.read(), files[0].rsplit(".", 1)[-1].lower()


def _youtube_cues(video_id: str, proxies: dict | None) -> tuple[list[dict], str] | None:
    """Original-language YouTube captions as [{text,start,end}] + language code.
    Prefers a human transcript, else the original auto-generated one."""
    try:
        tl = YouTubeTranscriptApi.list_transcripts(video_id, proxies=proxies)
    except Exception as e:
        logger.info(f"no transcript list for {video_id}: {e}")
        return None

    chosen = next((t for t in tl if not t.is_generated), None) or next(iter(tl), None)
    if chosen is None:
        return None
    data = chosen.fetch()

    def attr(item, name):
        return item[name] if isinstance(item, dict) else getattr(item, name)

    cues = []
    for item in data:
        text = (attr(item, "text") or "").strip()
        if not text:
            continue
        start = float(attr(item, "start"))
        cues.append({"text": text, "start": start, "end": start + float(attr(item, "duration"))})
    return (cues, chosen.language_code) if cues else None


def align_cues_to_speakers(cues: list[dict], turns: list[tuple[float, float, str]]) -> str:
    """Assign each timed cue to the max-overlap speaker turn (nearest turn if no
    overlap, never a new speaker), merge consecutive, normalize to 'Speaker N:'."""
    def speaker_at(s: float, e: float) -> str:
        best, best_ov = None, 0.0
        for ts, te, lbl in turns:
            ov = max(0.0, min(te, e) - max(ts, s))
            if ov > best_ov:
                best_ov, best = ov, lbl
        if best is not None:
            return best
        mid = (s + e) / 2
        return min(turns, key=lambda t: min(abs(t[0] - mid), abs(t[1] - mid)))[2] if turns else "SPEAKER_00"

    merged: list[list] = []
    for c in cues:
        text = (c["text"] or "").strip()
        if not text:
            continue
        spk = speaker_at(c["start"], c["end"])
        if merged and merged[-1][0] == spk:
            merged[-1][1] += " " + text
        else:
            merged.append([spk, text])

    label_map: dict[str, str] = {}
    lines = []
    for spk, text in merged:
        if spk not in label_map:
            label_map[spk] = f"Speaker {len(label_map) + 1}"
        lines.append(f"{label_map[spk]}: {text}")
    return "\n".join(lines)


_SPEAKER_LINE_RE = re.compile(r"^\s*Speaker\s+(\d+)\s*:\s*(.*)$")


def _diar_tts_segments(diarized_text: str) -> list[dict]:
    """Turn 'Speaker N: ...' lines into [{voice, text}] for per-speaker TTS.
    Each speaker number maps to a distinct pool voice (round-robin); a line with
    no speaker label is appended to the previous segment so wrapped text stays
    with its speaker."""
    segments: list[dict] = []
    for line in diarized_text.split("\n"):
        m = _SPEAKER_LINE_RE.match(line)
        if m:
            text = m.group(2).strip()
            if text:
                segments.append({"voice": voice_for_speaker(int(m.group(1))), "text": text})
        else:
            extra = line.strip()
            if extra and segments:
                segments[-1]["text"] += " " + extra
    return segments


async def process_youtube_diarize(url: str, num_speakers: int = -1) -> dict:
    """Full diarized-transcript pipeline. Returns a dict with transcript_urls,
    original_language, num_speakers, and source ('captions' | 'asr').

    num_speakers > 0 forces an exact speaker count (passed to ml-service); -1
    lets the engine auto-detect. Auto-detection over-splits on long multilingual
    audio, so the exact-count hint is the reliable path for known counts."""
    settings = Settings()
    video_id = get_youtube_id(url)
    if not video_id:
        raise ValueError("could not parse YouTube id")
    logger.info(f"diarize: processing {video_id} (num_speakers={num_speakers})")

    proxy = settings.youtube_proxy_url
    proxies = {"https": proxy} if proxy else None

    # Captions first (free, no audio). If present, ml-service downloads the audio
    # itself for diarization so the bot never handles it. Only the no-caption
    # fallback downloads audio here, for both diarization and transcription.
    cues_lang = await asyncio.to_thread(_youtube_cues, video_id, proxies)
    if cues_lang:
        cues, lang = cues_lang
        source = "captions"
        duration = max((c["end"] for c in cues), default=0.0)  # last cue end ≈ video length
        logger.info(
            f"diarize: using {len(cues)} caption cues ({lang}, ~{duration/60:.0f} min); ml-service will fetch audio"
        )
        turns = await diarize_url(url, proxy, settings, duration, num_speakers)
        diarized = align_cues_to_speakers(cues, turns)
    else:
        logger.info("diarize: no captions, transcribing the audio")
        source = "asr"
        wav = await to_wav16k(*await _download_audio(url, proxy))
        turns = await diarize_wav(wav, settings, num_speakers)
        diarized, lang = await transcribe_by_speaker(
            wav, turns, AsyncOpenAI(api_key=settings.openai_api_key), settings
        )

    num_speakers = len({t[2] for t in turns})
    logger.info(f"diarize: {len(turns)} turns, {num_speakers} speakers")

    if not diarized:
        raise RuntimeError("diarize: empty aligned transcript")

    is_english = lang.lower().startswith("en")
    translated = diarized if is_english else await translate_transcript(
        diarized, AsyncOpenAI(api_key=settings.openai_api_key), settings
    )

    # Read-aloud audio (per-speaker voices) only when we actually translated to
    # English. For English or Russian sources the user listens to the original, so
    # skip synthesis. The handler turns these segments into a Telegram audio message.
    tts_segments = None
    if not (lang.lower().startswith("en") or lang.lower().startswith("ru")):
        tts_segments = _diar_tts_segments(translated)

    header = f"SPEAKER-DIARIZED TRANSCRIPT ({num_speakers} speakers, source: {source})\n\n"
    transcript_urls = await _create_telegraph_pages(
        f"Diarized Transcript: {video_id}", header + translated
    )

    # Summarize the speaker-labeled transcript (same summarizer as the plain
    # transcript path); the Speaker N: labels stay in the input so the summary
    # can attribute points to speakers. Mirrors process_youtube_transcript's
    # summary_text / summary_url so the diarized reply isn't missing a summary.
    summary_text = await _summarize(translated, settings)
    summary_urls = await _create_telegraph_pages(f"Diarized Summary: {video_id}", summary_text)

    return {
        "video_id": video_id,
        "original_language": lang,
        "num_speakers": num_speakers,
        "source": source,
        "transcript_urls": transcript_urls,
        "summary_url": summary_urls[0] if summary_urls else None,
        "summary_text": summary_text,
        "tts_segments": tts_segments,
    }


if __name__ == "__main__":
    import sys

    async def _main():
        url = sys.argv[1] if len(sys.argv) > 1 else "https://www.youtube.com/watch?v=0GqGWC3tjPI"
        n = int(sys.argv[2]) if len(sys.argv) > 2 else -1
        result = await process_youtube_diarize(url, num_speakers=n)
        print(result)

    asyncio.run(_main())
