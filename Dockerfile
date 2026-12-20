FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    asterisk \
    asterisk-core-sounds-en \
    python3 \
    python3-venv \
    espeak-ng \
    sox \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install 100% local Speech-to-Text (faster-whisper CTranslate2 CPU/CUDA) + edge-tts for greeting generation
RUN python3 -m venv /opt/vani-venv && \
    /opt/vani-venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/vani-venv/bin/pip install --no-cache-dir faster-whisper nvidia-cublas-cu12 nvidia-cudnn-cu12 edge-tts

# Generate natural Nepali neural voice greeting ("Namaste, Nepal Prahari. Ke sahayog garau?")
RUN mkdir -p /var/lib/asterisk/sounds/custom && \
    /opt/vani-venv/bin/edge-tts --voice ne-NP-HemkalaNeural --text "नमस्ते, नेपाल प्रहरी। के सहयोग गरौँ?" --write-media /tmp/greeting.mp3 && \
    /opt/vani-venv/bin/python -c "\
import av, wave, numpy as np; \
c = av.open('/tmp/greeting.mp3'); \
resampler = av.AudioResampler(format='s16', layout='mono', rate=16000); \
frames = [resampler.resample(f)[0].to_ndarray().flatten() for f in c.decode(audio=0)]; \
pcm16 = np.concatenate(frames).astype(np.int16); \
w16 = wave.open('/var/lib/asterisk/sounds/custom/vani-greeting.wav16', 'wb'); \
w16.setnchannels(1); w16.setsampwidth(2); w16.setframerate(16000); w16.writeframes(pcm16.tobytes()); w16.close(); \
pcm8 = pcm16[::2]; \
w8 = wave.open('/var/lib/asterisk/sounds/custom/vani-greeting.wav', 'wb'); \
w8.setnchannels(1); w8.setsampwidth(2); w8.setframerate(8000); w8.writeframes(pcm8.tobytes()); w8.close()" && \
    rm -f /tmp/greeting.mp3

WORKDIR /app
COPY vani/ /app/vani/
COPY Vani-Clean-Phone-Windows.bat /app/Vani-Clean-Phone-Windows.bat
COPY install_desktop_app.sh /app/install_desktop_app.sh
COPY asterisk/rtp.conf /etc/asterisk/rtp.conf
COPY asterisk/modules.conf /etc/asterisk/modules.conf
COPY asterisk/logger.conf /etc/asterisk/logger.conf
COPY asterisk/manager.conf /etc/asterisk/manager.conf
COPY asterisk/http.conf /etc/asterisk/http.conf
COPY asterisk/confbridge.conf /etc/asterisk/confbridge.conf
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh && \
    mkdir -p /data/recordings /data/models /etc/asterisk/keys && \
    openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
      -keyout /etc/asterisk/keys/vani.key -out /etc/asterisk/keys/vani.crt \
      -subj "/CN=vani-pbx" && \
    chown -R asterisk:asterisk /etc/asterisk /var/lib/asterisk /var/log/asterisk /var/spool/asterisk /data

VOLUME ["/data"]
EXPOSE 5060/udp 5060/tcp 8080/tcp 8443/tcp 8088/tcp 8089/tcp

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${VANI_HTTP_PORT:-8080}/health || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
