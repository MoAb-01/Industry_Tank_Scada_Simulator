# ==============================================================================
# 4-Tier STM32F407VG FreeRTOS & SIL Industrial Tank SCADA Simulator
# Single-container Docker image for Hugging Face Spaces (port 7860, UID 1000)
# Runs: Renode STM32F407VG + 50 Hz ODE Plant + FastAPI Backend + Built React HMI
# ==============================================================================

# --- Stage 1: Build React + TypeScript Bench HMI ---
FROM node:22-slim AS hmi-builder
WORKDIR /hmi
COPY hmi/package.json hmi/package-lock.json ./
RUN npm ci
COPY hmi/ ./
RUN npm run build

# --- Stage 2: Runtime (Renode 1.17.1 + Python 3.12 Bookworm + FastAPI + Plant + HMI) ---
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PORT=7860 \
    HMI_DIST_DIR=/app/hmi/dist \
    SPOOL_DB_PATH=/tmp/historian_spool.db \
    RENODE_BIN=/opt/renode/renode \
    DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1

# Minimal runtime libs for Renode portable Linux (.NET embedded)
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      libicu72 \
      libkrb5-3 \
      libssl3 \
      libstdc++6 \
      zlib1g \
      procps \
    && rm -rf /var/lib/apt/lists/*

# Install official Antmicro Renode 1.17.1 Linux portable (x86_64)
RUN mkdir -p /opt/renode \
    && curl -fsSL "https://github.com/renode/renode/releases/download/v1.17.1/renode-1.17.1.linux-portable.tar.gz" \
       -o /tmp/renode.tar.gz \
    && tar -xzf /tmp/renode.tar.gz -C /opt/renode --strip-components=1 \
    && rm -f /tmp/renode.tar.gz \
    && chmod +x /opt/renode/renode

WORKDIR /app

# Install Python dependencies
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy backend, physics plant, Renode platform, prebuilt STM32 binaries, and built HMI
COPY backend/ ./backend/
COPY plant/ ./plant/
COPY renode/ ./renode/
COPY firmware/build/ ./firmware/build/
COPY docker/entrypoint.sh ./docker/entrypoint.sh
COPY --from=hmi-builder /hmi/dist ./hmi/dist

# Ensure LF line endings & non-root UID 1000 user (required by Hugging Face Spaces)
RUN sed -i 's/\r$//' /app/docker/entrypoint.sh \
    && chmod +x /app/docker/entrypoint.sh \
    && useradd -m -u 1000 user \
    && chown -R user:user /app

USER user

EXPOSE 7860

CMD ["/app/docker/entrypoint.sh"]
