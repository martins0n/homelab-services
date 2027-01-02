from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )
    telegram_token: str
    telegram_local_api_url: str | None = None
    database_url: str
    database_key: str
    timeout: int = 20000
    summary_queue_url: str
    ya_api: str
    spam_list: str | None = None
    telegram_spam_bot_token: str | None = None
    x_telegram_spam_bot_header: str | None = None
    # Who gets the spam reports with the ban / not spam buttons: a user id (they must
    # press Start in the spam bot first) or a group id. None = no reports.
    spam_admin_chat_id: int | None = None
    ban_after_spam_verdicts: int = 2
    spam_window_hours: int = 24
    # GPT-6 models reject max_tokens (use max_completion_tokens) and any non-default
    # temperature. Without reasoning_effort they default to "medium": slower, and the
    # reasoning tokens count against max_completion_tokens.
    model: str = "gpt-6-luna"
    model_summarizer: str = "gpt-6-luna"
    model_spam: str = "gpt-6-luna"
    model_transcript: str = "gpt-6-luna"
    reasoning_effort: str = "none"
    model_transcription: str = "gpt-transcribe"
    # OpenAI shuts this down on 2027-02-26 and has no other model with speaker labels.
    model_diarize: str = "gpt-4o-transcribe-diarize"
    x_telegram_bot_header: str
    openai_api_key: str
    context_size: int = 4096
    env: str = "dev"
    youtube_proxy_url: str | None = None
    news_job_enabled: bool = True
    news_job_hour: int = 15  # Hour of day to send news (24h format)
    news_default_days: int = 1  # Default days to look back for news
    news_channel_id: str | None = None  # Telegram channel ID to send newsletter to
    gmail_token_base64: str | None = None  # Base64 encoded token.pickle file
    # Speaker diarization: ml-service (pyannote) + Groq Whisper ASR fallback
    ml_service_url: str = "http://ml-service:8000"
    # Diarization wait scales with audio length: max(floor, base + duration*factor).
    # pyannote on the Pi CPU runs ~real-time or slower, so a fixed timeout starves
    # long videos. Floor covers short clips; factor gives headroom (incl. throttling).
    diarize_timeout: int = 600  # floor, seconds
    diarize_timeout_base: int = 120  # constant overhead, seconds
    diarize_realtime_factor: float = 3.0  # seconds of wait per second of audio
    groq_api_key: str | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    model_groq_whisper: str = "whisper-large-v3"
