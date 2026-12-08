#!/usr/bin/env bash
# Family quick-links (2026-11-09) — poll do grupo "James" por link de ML/Amazon
# colado por alguém e resposta automática com o link de afiliado (texto puro).
# Ver apps/marketplaces/management/commands/watch_family_affiliate_links.py.
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHON="$(pwd)/.venv/bin/python3"

"$PYTHON" manage.py watch_family_affiliate_links
