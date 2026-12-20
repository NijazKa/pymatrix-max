FROM python:3.11-slim

# PyMax устанавливается из проверенной локальной копии vendor/pymax.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git build-essential libpq-dev libmagic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/mautrix-max

COPY vendor/pymax ./vendor/pymax
RUN pip install --no-cache-dir ./vendor/pymax
# MAX может отдавать видео как MPEG-DASH manifest; ffmpeg собирает сегменты в MP4.
# Слой расположен после установки PyMax, чтобы не сбрасывать её Docker-кэш.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY mautrix_max ./mautrix_max

RUN pip install \
    --timeout 600 \
    --retries 10 \
    --no-build-isolation \
    --no-cache-dir \
    -e .

COPY tools/check_pymax250.py ./tools/check_pymax250.py
COPY tools/check_reactions.py ./tools/check_reactions.py
COPY tools/check_receipts.py ./tools/check_receipts.py
COPY tools/enable_read_receipts.py ./tools/enable_read_receipts.py
COPY tools/check_group_ghosts.py ./tools/check_group_ghosts.py
COPY tools/enable_group_ghosts.py ./tools/enable_group_ghosts.py
COPY tools/check_group_avatars.py ./tools/check_group_avatars.py
COPY tools/check_voice.py ./tools/check_voice.py
COPY tools/check_dm_admins.py ./tools/check_dm_admins.py
COPY tools/check_mentions.py ./tools/check_mentions.py
COPY tools/check_edits.py ./tools/check_edits.py
COPY tools/voice_fixtures ./tools/voice_fixtures
COPY tools/check_media_tls.py ./tools/check_media_tls.py
COPY tools/check_media_tls_live.py ./tools/check_media_tls_live.py
COPY tools/tls_fixtures ./tools/tls_fixtures
COPY tools/check_heic.py ./tools/check_heic.py
COPY tools/heic_fixtures ./tools/heic_fixtures
# Offline checks run before this image can replace the existing bridge.
RUN python tools/check_pymax250.py \
    && python tools/check_heic.py \
    && python tools/check_reactions.py \
    && python tools/check_receipts.py \
    && python tools/check_group_ghosts.py \
    && python tools/check_group_avatars.py \
    && python tools/check_voice.py \
    && python tools/check_dm_admins.py \
    && python tools/check_mentions.py \
    && python tools/check_edits.py \
    && python tools/check_media_tls.py \
    && python -c "from mautrix_max import commands, matrix, portal, puppet, user"

# Небуферизованный вывод, чтобы `docker logs -f` показывал строки сразу,
# а не пачками после заполнения буфера — критично для отладки
ENV PYTHONUNBUFFERED=1

VOLUME ["/opt/mautrix-max/data"]

CMD ["python", "-m", "mautrix_max", "-c", "/opt/mautrix-max/data/config.yaml", "-r", "/opt/mautrix-max/data/registration.yaml"]
