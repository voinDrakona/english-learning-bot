#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -z "${CONDA_PREFIX:-}" ]]; then
  echo "Сначала активируйте отдельное окружение: conda activate english-bot" >&2
  exit 1
fi
python -m alembic upgrade head
exec python -m english_bot
