#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
case "${1:-}" in
    --check)
        shift
        exec .venv/bin/python -B -m bot.preflight "$@"
        ;;
    --health)
        shift
        exec .venv/bin/python -B -m bot.preflight --health "$@"
        ;;
    "") ;;
    *) echo "用法：$0 [--check|--health] [--json]" >&2; exit 2 ;;
esac
.venv/bin/python -B -m bot.preflight
exec .venv/bin/python -B -m bot.main
