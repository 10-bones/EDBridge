# Stage 1: Build the React + Vite Web Studio frontend
FROM node:20-alpine AS web-build
WORKDIR /app/web
COPY web/package.json web/package-lock.json* ./
RUN npm install
COPY web/ ./
RUN npm run build

# Stage 2: Lightweight Python runtime (zero venv needed)
FROM python:3.12-slim
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY --from=web-build /app/src/edbridge/interfaces/http/static ./src/edbridge/interfaces/http/static

RUN pip install --no-cache-dir .

VOLUME ["/data"]
WORKDIR /data
EXPOSE 8765

ENTRYPOINT ["edbridge"]
CMD ["run", "--config", "/data/config.yaml"]
