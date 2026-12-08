#!/usr/bin/env bash
# Pareia a sessão dedicada do observer (wa_service/auth_state_observer) e
# guarda o histórico que o celular manda no pareamento (só dos grupos
# monitorados; conversas pessoais são descartadas na hora).
# Uso: scripts/observer_pair.sh 55DDDNUMERO          -> código de 8 caracteres
#      scripts/observer_pair.sh                      -> QR code no terminal
#      scripts/observer_pair.sh 55DDDNUMERO --reset  -> desvincula a sessão atual e pareia de novo
# Variável opcional: OBSERVER_HISTORY_SINCE=AAAA-MM-DD (padrão 2026-10-15,
# quando o observer antigo parou de coletar).
# No celular: WhatsApp > Aparelhos conectados > Conectar aparelho.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

# Lê só as variáveis do observer: o .env tem linhas que não são shell válido
# (fazer `source` nele abortava este script em silêncio por causa do `set -e`).
while IFS= read -r line; do
  case "$line" in
    WA_OBSERVER_*=*|WA_AUTH_DIR=*|WA_VERSION=*)
      key="${line%%=*}"
      value="${line#*=}"
      value="${value%\"}"; value="${value#\"}"
      value="${value%\'}"; value="${value#\'}"
      export "$key=$value"
      ;;
  esac
done < .env

mkdir -p runtime/observer
chmod 700 runtime/observer
# Uma sessão por vez: pareamento e coleta usam as mesmas credenciais.
exec 9>runtime/observer/.session.lock
if ! flock -n 9; then
  echo "Outra sessão do observer está em andamento; tente de novo em alguns minutos."
  exit 0
fi
HISTORY_FILE="runtime/observer/window-pair-$(date +%Y%m%d-%H%M).json"

args=(pair --max-minutes 45 --out "../$HISTORY_FILE" --since "${OBSERVER_HISTORY_SINCE:-2026-10-15}")
for arg in "$@"; do
  case "$arg" in
    --reset) args+=(--reset) ;;
    *) args+=(--phone "$arg") ;;
  esac
done

echo "Iniciando pareamento do observer. Depois de conectar, o histórico pode levar de 15 a 30 minutos."
status=0
(
  cd wa_service
  WA_OBSERVER_BUFFER_PATH=auth_state_observer/.unused_buffer.json \
    WA_OBSERVER_AUTH_DIR="${WA_OBSERVER_AUTH_DIR:-auth_state_observer}" node dist/observer_once.js "${args[@]}"
) || status=$?

if [ -f "$HISTORY_FILE" ]; then
  echo "Importando o histórico no banco..."
  # Mesmo ambiente das units systemd (EnvironmentFile=.env e venv do projeto).
  systemd-run --user --wait --pipe --quiet \
    -p WorkingDirectory="$ROOT" -p EnvironmentFile="$ROOT/.env" \
    -p "Environment=PATH=$ROOT/.venv/bin:/usr/local/bin:/usr/bin:/bin" \
    "$ROOT/.venv/bin/python3" manage.py collect_whatsapp_offer_groups --from-file "$HISTORY_FILE"
fi
exit "$status"
