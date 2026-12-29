# ── Greeting ────────────────────────────────────────────────────────────────
# "Namaste, Nepal Prahari. Ke sahayog garau?" The natural voice needs an online service.
# If that is unavailable, the offline espeak-ng voice is used, so the build still works.
FROM ubuntu:24.04 AS greeting
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3-venv espeak-ng sox libsox-fmt-mp3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    text='नमस्ते, नेपाल प्रहरी। के सहयोग गरौँ?'; \
    mkdir -p /out; \
    if python3 -m venv /opt/tts \
       && timeout 180 /opt/tts/bin/pip install --no-cache-dir edge-tts \
       && timeout 60 /opt/tts/bin/edge-tts --voice ne-NP-HemkalaNeural --text "$text" --write-media /tmp/greeting.mp3 \
       && [ -s /tmp/greeting.mp3 ] \
       && sox /tmp/greeting.mp3 -r 16000 -c 1 -b 16 /tmp/greeting.wav; then \
      echo "Greeting: natural voice"; \
    else \
      echo "WARNING: the online voice is unavailable; the greeting uses the offline voice"; \
      espeak-ng -v ne -s 140 -w /tmp/raw.wav "$text"; \
      sox /tmp/raw.wav -r 16000 -c 1 -b 16 /tmp/greeting.wav; \
    fi; \
    sox /tmp/greeting.wav -t wav /out/vani-greeting.wav16; \
    sox /tmp/greeting.wav -r 8000 -t wav /out/vani-greeting.wav; \
    [ "$(stat -c %s /out/vani-greeting.wav)" -gt 8000 ]

# ── Vani ────────────────────────────────────────────────────────────────────
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Kathmandu

RUN apt-get update && apt-get install -y --no-install-recommends \
      asterisk \
      asterisk-core-sounds-en \
      python3 \
      python3-venv \
      espeak-ng \
      sox \
      ca-certificates \
      curl \
      openssl \
      procps \
      tzdata \
    && ln -sfn "/usr/share/zoneinfo/$TZ" /etc/localtime \
    && echo "$TZ" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Local speech recognition. GPU_LIBS=0 leaves out the large NVIDIA libraries.
# Pin a version for repeatable builds: --build-arg WHISPER_SPEC=faster-whisper==<version>
ARG GPU_LIBS=1
ARG WHISPER_SPEC=faster-whisper
RUN python3 -m venv /opt/vani-venv \
    && /opt/vani-venv/bin/pip install --no-cache-dir "$WHISPER_SPEC" \
    && if [ "$GPU_LIBS" = 1 ]; then \
         /opt/vani-venv/bin/pip install --no-cache-dir nvidia-cublas-cu12 nvidia-cudnn-cu12; \
       fi

COPY --from=greeting /out/ /var/lib/asterisk/sounds/custom/

WORKDIR /app
COPY asterisk/ /etc/asterisk/
COPY Vani-Clean-Phone-Windows.bat install_desktop_app.sh /app/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY vani/ /app/vani/

# No certificate, password or key is created here: everyone with the image would have it.
# docker-entrypoint.sh creates them in /data at the first start of each installation.
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /data /etc/asterisk/keys \
    && chown -R asterisk:asterisk /etc/asterisk /var/lib/asterisk /var/log/asterisk /var/spool/asterisk /data

VOLUME ["/data"]
# SIP, dashboard (HTTP, HTTPS), browser phones (WS, WSS). RTP media: see asterisk/rtp.conf
EXPOSE 5060/udp 5060/tcp 8080/tcp 8443/tcp 8088/tcp 8089/tcp

HEALTHCHECK --interval=15s --timeout=10s --start-period=60s --retries=3 \
  CMD ["/usr/local/bin/docker-entrypoint.sh", "healthcheck"]

STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
