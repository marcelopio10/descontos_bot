#!/usr/bin/env bash
# Observer em janela (2026-11-03): conecta a sessão Baileys dedicada
# (wa_service/auth_state_observer), recebe o que ficou pendente desde a última
# janela, grava JSON, importa no banco e desconecta sem logout. O número do
# observer é o pessoal do dono; ficar sempre conectado silenciava as
# notificações no celular. Chamado por scripts/market_intel_daily.sh.
# Saídas do coletor: 0 ok, 5 tempo esgotado (arquivo gravado mesmo assim),
# 3 não pareado, 4 sessão desvinculada (rodar scripts/observer_pair.sh de novo).
set -euo pipefail

cd "$(dirname "$0")/.."

OBSERVER_DIR=runtime/observer
OBSERVER_FILE="$OBSERVER_DIR/window-$(date +%Y%m%d-%H%M).json"
mkdir -p "$OBSERVER_DIR"
chmod 700 "$OBSERVER_DIR"
# Uma sessão por vez: pareamento e coleta usam as mesmas credenciais.
exec 9>runtime/observer/.session.lock
if ! flock -n 9; then
  echo "Outra sessão do observer está em andamento; coleta desta janela pulada."
  exit 0
fi
observer_status=0
(
  cd wa_service
  WA_OBSERVER_BUFFER_PATH=auth_state_observer/.unused_buffer.json \
  WA_OBSERVER_AUTH_DIR="${WA_OBSERVER_AUTH_DIR:-auth_state_observer}" \
  WA_OBSERVER_MAX_MESSAGES_PER_GROUP="${WA_OBSERVER_WINDOW_MAX_PER_GROUP:-2000}" \
    node dist/observer_once.js collect --out "../$OBSERVER_FILE" \
      --max-minutes "${WA_OBSERVER_WINDOW_MAX_MINUTES:-15}" --idle-seconds "${WA_OBSERVER_WINDOW_IDLE_SECONDS:-60}"
) || observer_status=$?
echo "observer_window $(date -Is) status=$observer_status arquivo=$OBSERVER_FILE"

if [ -f "$OBSERVER_FILE" ]; then
  python3 manage.py collect_whatsapp_offer_groups --from-file "$OBSERVER_FILE"
else
  # Sem janela (não pareado/desvinculado): tenta o provider configurado, sem
  # derrubar quem chamou quando ele também estiver fora.
  python3 manage.py collect_whatsapp_offer_groups --timeout "${WA_OBSERVER_TIMEOUT_SECONDS:-30}" \
    || echo "observer indisponível: segue com o histórico já coletado"
fi
# Mantém só as 14 janelas mais recentes (contêm texto de mensagens de terceiros).
ls -1t "$OBSERVER_DIR"/window-*.json 2>/dev/null | tail -n +15 | xargs -r rm -f
