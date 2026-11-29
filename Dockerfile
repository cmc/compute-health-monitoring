# syntax=docker/dockerfile:1

# Build the React/Vite dashboard from the merged frontend/ tree.
FROM node:22-slim AS frontend

WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Runtime: FastAPI app, SSH/IPMI clients, and the built SPA in /app/static.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STATIC_DIR=/app/static

# ipmitool serves the BMC fallback and local fan reads; ssh is for debugging
# (asyncssh does not need it).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ipmitool openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/ /app/backend/
RUN pip install --no-cache-dir ./backend \
    && mkdir -p /app/config /data

COPY config/hosts.yaml /app/config/hosts.yaml
COPY --from=frontend /build/dist /app/static

EXPOSE 8080
CMD ["python", "-m", "thermal.main"]
