#!/bin/bash
ls -lahd /srv/{src,run}
if [ -e /srv/src/pyproject.toml ]; then
    #
    # The user passed in a source dir, install as editable package
    #
    echo "Detected local install."
    /srv/venv/bin/pip install --upgrade -e /srv/src/
fi
source /srv/venv/bin/activate
mkdir -p /srv/run
cd /srv/run
MLTF_PORT=${MLTF_PORT:-${PORT:-8080}}
MLTF_IP=${MLTF_IP:-0.0.0.0}

# Serve the app factory under a production WSGI server (same recipe as
# docks/gateway/cmd.sh). Workers default to 1 because the executor holds
# per-process token state; raise MLTF_WORKERS only once multi-worker
# token refresh is verified.
# Trailing "$@" forwards any extra container args (e.g. a k8s tile's args:)
# straight to the server: they are gunicorn-dialect flags where the last
# occurrence of a flag wins, and each argv element passes verbatim — token
# splitting is the caller's compose/k8s list, never a shell re-split.
exec gunicorn \
    --bind "${MLTF_IP}:${MLTF_PORT}" \
    --workers "${MLTF_WORKERS:-1}" \
    --timeout "${MLTF_TIMEOUT:-300}" \
    --no-control-socket \
    --access-logfile - \
    --error-logfile - \
    "mltf_gateway.server.app:create_app()" \
    "$@"
