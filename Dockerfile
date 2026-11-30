FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends \
    nginx \
    gettext-base \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/nginx/sites-enabled/default

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .

RUN mkdir -p /etc/nginx/templates \
    && cp nginx.conf /etc/nginx/templates/default.conf.template \
    && sed -i 's/\r$//' start.sh \
    && chmod +x start.sh

EXPOSE 10000

CMD ["./start.sh"]
