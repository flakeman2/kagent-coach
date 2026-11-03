# One image; each Deployment / CronJob picks a mode: coach serve | send-event | slack | seed | memory.
# Prompts and workspace templates are mounted from ConfigMaps (infra/), not baked in.
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.13-slim-bookworm
COPY --from=build /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PROMPTS_DIR=/prompts WORKSPACE_SEED_DIR=/seed
USER 65532
EXPOSE 8080
ENTRYPOINT ["coach"]
CMD ["serve"]
