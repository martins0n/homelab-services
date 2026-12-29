# yt-dlp needs Python >= 3.11; on 3.10 pip silently installs an outdated release.
FROM python:3.12-slim

WORKDIR /app

RUN apt update && apt install -y gcc g++ ffmpeg

RUN pip install --upgrade pip && \
    pip install poetry==1.6.1

RUN poetry config virtualenvs.create false

COPY pyproject.toml poetry.lock* /app/
RUN poetry install --no-dev

# yt-dlp (CLI) fetches audio for the diarized-transcript path. Pinned so that bumping
# it invalidates CI's cached layer; bump when YouTube downloads start failing with 403.
# deno = JS runtime yt-dlp needs for YouTube. Keep in sync with ml-service/Dockerfile.
RUN pip install --no-cache-dir "yt-dlp[default,deno]==2026.12.12"

COPY . /app

EXPOSE 8000

CMD ["poetry", "run", "fastapi", "run", "app.py"]
