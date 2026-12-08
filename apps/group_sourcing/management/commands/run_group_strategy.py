"""Executa a estratégia de grupos: coleta → resolução → candidatos → publicação.

Roda pelo timer `group-strategy.timer`. Só publica quando a Setting
`offer_strategy` vale `groups` (ou com `--force`, para o teste controlado).
Com `--preview` faz o caminho inteiro (inclusive gravar oferta, gerar e validar
o link de afiliado) e para antes do envio.
"""

from __future__ import annotations

import fcntl
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.distribution.models import SocialChannel
from apps.group_sourcing.services.config import (
    GROUPS_CHANNEL_CODE,
    get_active_strategy,
    get_cadence,
    get_filters,
    groups_strategy_active,
)
from apps.group_sourcing.services.publisher import publish
from apps.group_sourcing.services.guard import check_dry_source
from apps.group_sourcing.services.resolver import resolve_pending
from apps.group_sourcing.services.selection import build_candidates
from apps.group_sourcing.services.sources import collect_evolution_groups, collect_telegram_channels

RUNTIME_DIR = Path(settings.BASE_DIR) / 'runtime' / 'group_strategy'


class Command(BaseCommand):
    help = 'Estratégia de grupos: coleta nos grupos/canais, verifica preço, gera link de afiliado e publica.'

    def add_arguments(self, parser):
        parser.add_argument('--preview', action='store_true', help='Caminho completo sem enviar ao WhatsApp.')
        parser.add_argument('--force', action='store_true', help='Publica mesmo com offer_strategy=catalog (teste controlado).')
        parser.add_argument('--limit', type=int, default=None, help='Máximo de envios (ou itens na prévia) nesta execução.')
        parser.add_argument('--skip-collect', action='store_true')
        parser.add_argument('--skip-resolve', action='store_true')
        parser.add_argument('--channel', default=GROUPS_CHANNEL_CODE)
        parser.add_argument('--json-out', default='', help='Grava o relatório da execução neste arquivo.')

    def handle(self, *args, **options):
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        lock = open(RUNTIME_DIR / '.lock', 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.stdout.write('Outra execução da estratégia de grupos está em andamento; saindo.')
            return

        try:
            channel = SocialChannel.objects.get(code=options['channel'])
        except SocialChannel.DoesNotExist as exc:
            raise CommandError(f'Canal não encontrado: {options["channel"]}') from exc

        preview = options['preview']
        strategy = get_active_strategy()
        send = not preview and (groups_strategy_active() or options['force'])
        if not preview and not send:
            self.stdout.write(f'Estratégia ativa: {strategy}. Estratégia de grupos parada (nada coletado nem publicado).')
            return

        filters = get_filters()
        cadence = get_cadence()
        started = timezone.now()
        report: dict = {
            'started_at': started.isoformat(),
            'strategy': strategy,
            'mode': 'preview' if preview else ('force' if options['force'] and strategy != 'groups' else 'send'),
            'filters': filters.raw,
            'cadence': cadence.raw,
        }

        if not options['skip_collect']:
            report['telegram'] = collect_telegram_channels()
            report['evolution'] = collect_evolution_groups()
            self.stdout.write(
                f'Coleta: telegram={report["telegram"]["messages"]} msgs ({report["telegram"]["created"]} novas); '
                f'evolution={"ligada" if report["evolution"]["enabled"] else "desligada"}'
            )
        if not options['skip_resolve']:
            report['resolve'] = resolve_pending(
                filters.marketplaces, filters.lookback_hours, cadence.max_resolutions_per_run,
            )
            self.stdout.write(f'Resolução: {report["resolve"]}')

        candidates = build_candidates(filters)
        candidates.pop('preview', None)
        report['candidates'] = candidates
        self.stdout.write(
            f'Candidatos do dia: {candidates["items"]} produtos; pendentes={candidates["pending"]} '
            f'filtrados={candidates["filtered"]} motivos={candidates["reasons"]}'
        )

        result = publish(channel, filters, cadence, send=send, limit=options['limit'])
        report['publish'] = {
            'sent': result.sent,
            'preview': result.preview,
            'skipped': result.skipped,
            'deferred': result.deferred,
            'stop_reason': result.stop_reason,
        }
        report['finished_at'] = timezone.now().isoformat()

        if result.stop_reason:
            self.stdout.write(self.style.WARNING(f'Publicação parada: {result.stop_reason}'))
        if send and not options['force']:
            report['dry_source_guard'] = check_dry_source(cadence, result)
            if report['dry_source_guard']:
                self.stdout.write(self.style.WARNING(f'Guarda de fonte seca: {report["dry_source_guard"]}'))
        for item in result.skipped:
            self.stdout.write(f'  pulado  {item["item"]} — {item["reason"]}')
        for item in result.deferred:
            self.stdout.write(f'  adiado  {item["item"]} — {item["reason"]}')
        for label, items in (('ENVIADO', result.sent), ('PRÉVIA', result.preview)):
            for item in items:
                self.stdout.write(self.style.SUCCESS(
                    f'{label} {item["item"]} score={item["score"]} fontes={item["sources"]} '
                    f'R$ {item["verified_price"]} (grupo: {item["announced_price"]}) — {item["title"]}'
                ))
                self.stdout.write(f'  link: {item["final_url"]}')
                self.stdout.write(f'  validação: {item["validation"]}')
                self.stdout.write(f'  histórico: {item["history_limitation"] or "ok"}')
                if preview:
                    self.stdout.write('  mensagem:\n' + '\n'.join(f'    {line}' for line in item['message'].splitlines()))

        path = Path(options['json_out']) if options['json_out'] else RUNTIME_DIR / 'last-run.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        self.stdout.write(f'Relatório: {path}')
