#!/bin/sh
# One cycle of one agent, for launchd or cron:  agents/run_job.sh <agent> [--force] [--dry-run] ...
# Uses the project's virtualenv when there is one. An API key or auth token in the
# scheduler's environment would outrank the stored login, so neither is passed on.
cd "$(dirname "$0")/.." || exit 1
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
exec "$PY" agents/runner.py "$@"
