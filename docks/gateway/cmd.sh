#!/bin/bash

#
# Entrypoint for mltf gateway server
#
# Serves the app factory (mltf_gateway.server.app:create_app) under gunicorn.
#
# Tunables (all optional, set via environment):
#   MLTF_HOST      bind host           (default: 0.0.0.0)
#   MLTF_PORT      bind port           (default: 5000, matches EXPOSE)
#   MLTF_WORKERS   worker processes    (default: 1)
#   MLTF_TIMEOUT   worker timeout, s   (default: 300)
#

source /mltf/venv/bin/activate

HOST="${MLTF_HOST:-0.0.0.0}"
PORT="${MLTF_PORT:-5000}"

# exec so tini reaps the WSGI workers and forwards signals. Workers
# default to 1 (per-process executor token state); timeout 300s covers
# blocking job submissions.
exec gunicorn \
    --bind "${HOST}:${PORT}" \
    --workers "${MLTF_WORKERS:-1}" \
    --timeout "${MLTF_TIMEOUT:-300}" \
    --access-logfile - \
    --error-logfile - \
    "mltf_gateway.server.app:create_app()"
