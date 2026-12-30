# check=skip=SecretsUsedInArgOrEnv
# Stage 1: Build the React + Vite Web Studio frontend (arch-independent static assets)
FROM --platform=$BUILDPLATFORM node:22-alpine AS web-build
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# Stage 2: Lightweight Pure Core Python runtime (zero venv, zero pre-baked domain packs)
FROM python:3.12-slim
WORKDIR /app

LABEL org.opencontainers.image.title="ED-Bridge" \
      org.opencontainers.image.description="Plugin-driven event bridge, scheduler, and visual report studio (Pure Core)" \
      org.opencontainers.image.source="https://github.com/10-bones/EDBridge" \
      org.opencontainers.image.documentation="https://github.com/10-bones/EDBridge/blob/main/docs/user_guide.md" \
      org.opencontainers.image.licenses="MIT"

# EDBRIDGE_AUTH_MODE is a non-secret mode flag ("local" | "remote"), not a credential.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EDBRIDGE_HTTP_HOST=0.0.0.0 \
    EDBRIDGE_AUTH_MODE=remote

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY --from=web-build /app/src/edbridge/interfaces/http/static ./src/edbridge/interfaces/http/static

RUN pip install --no-cache-dir . \
    && groupadd -g 1000 edbridge \
    && useradd -m -u 1000 -g 1000 edbridge \
    && mkdir -p /data/packs /data/plugins \
    && chown -R edbridge:edbridge /data

VOLUME ["/data"]
WORKDIR /data
USER edbridge
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8765/api/v1/auth/status', timeout=4); sys.exit(0 if r.status == 200 else 1)"

ENTRYPOINT ["edbridge"]
CMD ["run", "--config", "/data/config.yaml", "--host", "0.0.0.0"]
