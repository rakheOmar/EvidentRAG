FROM oven/bun:1.4.4-alpine AS bun

FROM node:22-alpine AS client-builder
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
WORKDIR /client
COPY client/package.json client/bun.lock ./
RUN bun install --frozen-lockfile
COPY client/ .
RUN bun run build

FROM python:3.13-slim AS server-base
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.11.2 /uv /uvx /usr/local/bin/
COPY server/pyproject.toml server/uv.lock ./
RUN uv sync --frozen --no-dev
COPY server/ .

FROM server-base AS production
COPY --from=client-builder /client/dist /app/client/dist
ENV APP_ENV=production
ENV CLIENT_DIST_PATH=client/dist
EXPOSE 8000
CMD ["uv", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM server-base AS dev
EXPOSE 8000
CMD ["uv", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
