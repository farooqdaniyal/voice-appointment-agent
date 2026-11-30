#!/usr/bin/env bash
set -euo pipefail

export PORT="${PORT:-10000}"

uvicorn app.main:app --host 127.0.0.1 --port 8000 &

streamlit run dashboard.py \
  --server.port 8501 \
  --server.address 127.0.0.1 \
  --server.baseUrlPath /admin \
  --server.headless true \
  --browser.gatherUsageStats false &

envsubst '${PORT}' < /etc/nginx/templates/default.conf.template > /etc/nginx/conf.d/default.conf

exec nginx -g 'daemon off;'
