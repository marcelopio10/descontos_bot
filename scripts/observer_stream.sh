#!/usr/bin/env bash
# Observer contínuo (2026-12-08): sessão Baileys do observer sempre conectada,
# gravando as mensagens dos grupos da allowlist em runtime/observer/stream/.
# O importador (`manage.py import_observer_stream`, timer de 5 min) lê só o
# que chegou depois da última leitura. Substitui as janelas (observer_window.sh),
# que passam a sair sem fazer nada enquanto este processo segura a trava.
#
# Notificações do celular do dono preservadas: markOnlineOnConnect=false e
# presença "unavailable" (ver wa_service/src/observer_stream.ts).
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p runtime/observer/stream
chmod 700 runtime/observer runtime/observer/stream

# Mesma trava das janelas e do pareamento: uma conexão por vez com as mesmas
# credenciais. Espera uma janela em andamento terminar (até 20 min).
exec 9>runtime/observer/.session.lock
if ! flock -w 1200 9; then
  echo "[observer-stream] trava ocupada há 20 min (pareamento?); saindo para o systemd tentar de novo."
  exit 75
fi

cd wa_service
export WA_OBSERVER_BUFFER_PATH=auth_state_observer/.unused_buffer.json
export WA_OBSERVER_AUTH_DIR="${WA_OBSERVER_AUTH_DIR:-auth_state_observer}"
exec node dist/observer_stream.js --spool-dir ../runtime/observer/stream
