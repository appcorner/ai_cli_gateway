FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates curl bash ffmpeg && rm -rf /var/lib/apt/lists/*
ENV NPM_CONFIG_PREFIX="/home/node/.npm-global"
ENV PATH="/home/node/.npm-global/bin:/home/node/.local/bin:${PATH}"
RUN mkdir -p /home/node/.npm-global /home/node/.local/bin && chown -R node:node /home/node
RUN su -s /bin/sh node -c 'npm install -g @openai/codex opencode-ai'
RUN HOME=/home/node sh -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /home/node/.local/bin'
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
COPY main.py .
COPY providers ./providers
RUN mkdir -p /uploads /work/.agents/skills /work/artifacts /home/node/.codex /home/node/.gemini /home/node/.local/share/opencode /home/node/.config/opencode /home/node/.config/gcloud /home/node/.cache/opencode && chmod 1777 /uploads && chown -R node:node /work /home/node /app
USER node
ENV PATH="/opt/venv/bin:${PATH}"
WORKDIR /work
CMD ["python", "/app/main.py"]
