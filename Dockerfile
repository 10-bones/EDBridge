# Stage 1: Build the React + Vite Web Studio frontend
FROM node:20-alpine AS web-build
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# Stage 2: Lightweight Python runtime (zero venv needed)
FROM python:3.12-slim
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EDBRIDGE_HTTP_HOST=0.0.0.0 \
    EDBRIDGE_AUTH_MODE=remote

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY packages/edbridge-elite/ ./packages/edbridge-elite/
COPY --from=web-build /app/src/edbridge/interfaces/http/static ./src/edbridge/interfaces/http/static

RUN pip install --no-cache-dir . ./packages/edbridge-elite \
    && useradd -m -u 1000 edbridge \
    && mkdir -p /data \
    && chown -R edbridge:edbridge /data

VOLUME ["/data"]
WORKDIR /data
USER edbridge
EXPOSE 8765

ENTRYPOINT ["edbridge"]
CMD ["run", "--config", "/data/config.yaml", "--host", "0.0.0.0"]
