"""Importa as mensagens novas do observer contínuo (a cada 5 min).

Incremental por posição na fila: o cursor guarda o arquivo e o byte até onde
já foi lido, e cada execução importa só as linhas gravadas depois disso, ou
seja, as mensagens que o observer recebeu depois da última coleta. Usar a
hora de chegada (e não a hora de envio da mensagem) evita perder mensagens
que o WhatsApp entrega atrasadas, com horário de envio anterior ao corte.

Também vigia o processo: sem conexão aberta por mais de 15 min, ou sessão
desvinculada, alerta o operador (no máximo uma vez por hora).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.analytics.services.alertas import enviar_alerta_operador
from apps.market_intel.services.ingestion import import_observed_messages

STREAM_DIR = Path(settings.BASE_DIR) / 'runtime' / 'observer' / 'stream'
CURSOR_FILE = STREAM_DIR / 'cursor.json'
ALERT_FILE = STREAM_DIR / 'last-alert.json'
SPOOL_RETENTION_DAYS = 3
OFFLINE_ALERT_MINUTES = 15
ALERT_EVERY_MINUTES = 60


class Command(BaseCommand):
    help = 'Importa, de forma incremental, as mensagens gravadas pelo observer contínuo (runtime/observer/stream).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Conta o que seria importado sem gravar nem mover o cursor.')

    def handle(self, *args, **options):
        STREAM_DIR.mkdir(parents=True, exist_ok=True)
        dry_run = options['dry_run']
        cursor = self._read_json(CURSOR_FILE) or {'file': '', 'offset': 0}
        started = timezone.now()
        items: list[dict] = []
        new_cursor = dict(cursor)

        for spool in sorted(STREAM_DIR.glob('spool-*.jsonl')):
            if cursor['file'] and spool.name < cursor['file']:
                continue
            offset = cursor['offset'] if spool.name == cursor['file'] else 0
            with spool.open('rb') as handle:
                handle.seek(offset)
                chunk = handle.read()
            complete = chunk[: chunk.rfind(b'\n') + 1] if b'\n' in chunk else b''
            for line in complete.decode('utf-8', errors='replace').splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            new_cursor = {'file': spool.name, 'offset': offset + len(complete)}

        per_group: dict[str, int] = {}
        for item in items:
            name = str(item.get('group_subject') or item.get('group_jid'))
            per_group[name] = per_group.get(name, 0) + 1

        result = {'created': 0, 'updated': 0, 'skipped': 0}
        if items and not dry_run:
            result = import_observed_messages({'enabled': True, 'messages': items})
        if not dry_run:
            new_cursor['last_run_at'] = started.isoformat()
            new_cursor['last_imported'] = len(items)
            if items:
                new_cursor['last_collected_at'] = max(str(item.get('collected_at') or '') for item in items)
            else:
                new_cursor['last_collected_at'] = cursor.get('last_collected_at', '')
            self._write_json(CURSOR_FILE, new_cursor)
            self._prune()

        since = cursor.get('last_run_at') or 'início'
        self.stdout.write(
            f'observer_stream {started.astimezone().isoformat(timespec="seconds")} desde={since} '
            f'lidas={len(items)} novas={result["created"]} atualizadas={result["updated"]} ignoradas={result["skipped"]}'
            + (' (dry-run)' if dry_run else '')
        )
        for name, total in sorted(per_group.items(), key=lambda pair: -pair[1]):
            self.stdout.write(f'  {total}\t{name}')
        self._check_health(dry_run)

    def _check_health(self, dry_run: bool) -> None:
        status = self._read_json(STREAM_DIR / 'status.json')
        now = timezone.now()
        problem = ''
        if not status:
            problem = 'observer contínuo sem arquivo de status (processo nunca iniciou?)'
        else:
            updated = _parse(status.get('updated_at'))
            state = status.get('state')
            if state == 'logged_out':
                problem = 'sessão do observer desvinculada pelo WhatsApp: rodar scripts/observer_pair.sh'
            elif updated and now - updated > timedelta(minutes=OFFLINE_ALERT_MINUTES):
                problem = f'observer contínuo sem sinal desde {timezone.localtime(updated):%d/%m %H:%M} (processo parado)'
            elif state != 'open':
                since = _parse(status.get('connected_since')) or _parse(status.get('started_at'))
                if since and now - since > timedelta(minutes=OFFLINE_ALERT_MINUTES):
                    problem = f'observer contínuo desconectado (estado={state}, último código={status.get("last_close_code")})'
        if not problem:
            return
        self.stdout.write(self.style.WARNING(f'Saúde do observer: {problem}'))
        if dry_run:
            return
        last = self._read_json(ALERT_FILE) or {}
        last_at = _parse(last.get('at'))
        if last.get('problem') == problem and last_at and now - last_at < timedelta(minutes=ALERT_EVERY_MINUTES):
            return
        enviar_alerta_operador(f'descontos.bot: {problem}.', categoria='observer_stream')
        self._write_json(ALERT_FILE, {'at': now.isoformat(), 'problem': problem})

    def _prune(self) -> None:
        cutoff = (timezone.now() - timedelta(days=SPOOL_RETENTION_DAYS)).strftime('%Y%m%d')
        for spool in STREAM_DIR.glob('spool-*.jsonl'):
            # Contêm texto de mensagens de terceiros: guarda só o necessário.
            if spool.stem.split('-', 1)[1] < cutoff:
                spool.unlink(missing_ok=True)

    @staticmethod
    def _read_json(path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_json(path: Path, payload: dict) -> None:
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.chmod(0o600)
        tmp.replace(path)


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
