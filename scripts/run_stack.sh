#!/usr/bin/env bash
# Start the web app and one worker on this machine (without Docker).
#
#   scripts/run_stack.sh
#
# Settings come from the environment or the .env file (DATABASE_URL,
# REVIEW_SECRET_KEY, ...). Pending migrations are applied first. Ctrl-C stops
# both processes; if either one exits, the other is stopped too.
#
# Optional: WEB_BIND (default 127.0.0.1), WEB_PORT (8000), WEB_WORKERS (2),
#           PYTHON (python3), SKIP_MIGRATIONS=1.
set -euo pipefail

cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python3}"
BIND="${WEB_BIND:-127.0.0.1}:${WEB_PORT:-8000}"

if [ -f .env ]; then
    # Variables already set in the shell win over .env (as in the application).
    while IFS='=' read -r key value; do
        case "$key" in ''|\#*) continue ;; esac
        value="${value%$'\r'}"
        case "$value" in \"*\") value="${value:1:${#value}-2}" ;; \'*\') value="${value:1:${#value}-2}" ;; esac
        if [ -z "${!key+x}" ]; then export "$key=$value"; fi
    done < <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' .env)
fi
: "${DATABASE_URL:?Set DATABASE_URL (in .env or the environment)}"
: "${REVIEW_SECRET_KEY:?Set REVIEW_SECRET_KEY (in .env or the environment)}"

if [ "${SKIP_MIGRATIONS:-0}" != "1" ]; then
    echo "Applying database migrations..."
    "$PYTHON" -m alembic upgrade head
fi

pids=()
stop() {
    trap - INT TERM EXIT
    if [ "${#pids[@]}" -gt 0 ]; then
        echo "Stopping web app and worker..."
        kill -TERM "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
    fi
}
trap 'stop; exit 130' INT TERM
trap stop EXIT

"$PYTHON" -m gunicorn --bind "$BIND" --workers "${WEB_WORKERS:-2}" \
    --access-logfile - "review_app:create_app()" &
pids+=($!)
"$PYTHON" main.py worker &
pids+=($!)

echo "Web app on http://$BIND (worker running). Press Ctrl-C to stop."
# Exit as soon as either process ends; the EXIT trap stops the other one.
# (A polling loop rather than `wait -n`, which macOS's bash 3.2 lacks.)
while kill -0 "${pids[0]}" 2>/dev/null && kill -0 "${pids[1]}" 2>/dev/null; do
    sleep 2
done
echo "The web app or the worker exited; stopping the other one."
exit 1
