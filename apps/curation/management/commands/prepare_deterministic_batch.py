from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.curation.models import CurationRun
from apps.curation.services.deterministic_curator import (
    build_hermes_caption_generator,
    build_pool,
    get_batch_size,
    prepare_deterministic_batch,
    select_batch,
)
from apps.curation.services.observer_context import assert_sanitized_context, build_observer_context
from apps.distribution.models import SocialChannel
from apps.marketplaces.services.radar_mercado import collect_radar_mercado

DEFAULT_CHANNEL_CODE = 'whatsapp_principal'


class Command(BaseCommand):
    help = 'Prepara lote com curadoria determinística (IA só para legendas) ou simula um dia sem gravar nada.'

    def add_arguments(self, parser):
        parser.add_argument('--channel', default=DEFAULT_CHANNEL_CODE)
        parser.add_argument(
            '--mode',
            choices=[CurationRun.Mode.HOMOLOG, CurationRun.Mode.PRODUCTION, CurationRun.Mode.DRY_RUN],
            default=CurationRun.Mode.HOMOLOG,
        )
        parser.add_argument('--batch-size', type=int, default=None, help='Itens por lote. Padrão: Setting deterministic_batch_size.')
        parser.add_argument('--no-captions', action='store_true', help='Não chama a IA; usa a frase de fallback do template.')
        parser.add_argument('--caption-profile', default='descontos-bot')
        parser.add_argument('--caption-model', default='', help='Modelo das legendas. Vazio = padrão do profile.')
        parser.add_argument('--caption-provider', default='')
        parser.add_argument(
            '--simulate-cycles',
            type=int,
            default=0,
            help='Simula N ciclos seguidos sem gravar lote, decisão ou envio.',
        )
        parser.add_argument('--json-out', default='', help='Arquivo JSON da simulação.')

    def handle(self, *args, **options):
        try:
            channel = SocialChannel.objects.get(code=options['channel'])
        except SocialChannel.DoesNotExist as exc:
            raise CommandError(f'Canal não encontrado: {options["channel"]}') from exc

        batch_size = options['batch_size'] or get_batch_size(channel.code)
        if batch_size < 1:
            raise CommandError('--batch-size deve ser maior que zero.')

        observer_context = assert_sanitized_context({
            **build_observer_context(),
            'source': 'prepare_deterministic_batch_command',
        })
        market_radar = collect_radar_mercado().as_dict()
        caption_generator = None
        if not options['no_captions']:
            caption_generator = build_hermes_caption_generator(
                profile_name=options['caption_profile'],
                model=options['caption_model'].strip() or None,
                provider=options['caption_provider'].strip() or None,
            )

        if options['simulate_cycles']:
            self._simulate(
                channel=channel,
                cycles=options['simulate_cycles'],
                batch_size=batch_size,
                observer_context=observer_context,
                market_radar=market_radar,
                caption_generator=caption_generator,
                json_out=options['json_out'],
            )
            return

        run, batch = prepare_deterministic_batch(
            channel=channel,
            mode=options['mode'],
            batch_size=batch_size,
            caption_generator=caption_generator,
            observer_context=observer_context,
            market_radar=market_radar,
        )
        summary = run.baseline_summary_json or {}
        self.stdout.write(
            f'Run #{run.id}: status={run.status} canal={channel.code} selecionadas={run.selected_count} '
            f'ranqueadas={summary.get("ranked_count")} bloqueadas={summary.get("blocked_count")}'
        )
        if summary.get('caption_error'):
            self.stdout.write(self.style.WARNING(f'Legendas: {summary["caption_error"]} (usando fallback do template)'))
        if batch is None:
            raise CommandError(run.error_message or 'Lote determinístico vazio.')
        self.stdout.write(self.style.SUCCESS(f'Lote #{batch.id} pronto com {batch.batch_size} itens.'))

    def _simulate(self, *, channel, cycles, batch_size, observer_context, market_radar, caption_generator, json_out):
        pool = build_pool(channel, observer_context=observer_context, market_radar=market_radar)
        chosen_ids: list[int] = []
        family_counts: dict[str, int] = {}
        recent_families: list[set[str]] = []
        result_cycles = []
        for index in range(1, cycles + 1):
            # Mesmo espaçamento da produção: família no máximo 2x/dia e nunca em ciclos seguidos.
            blocked_families = {family for family, count in family_counts.items() if count >= 2}
            if recent_families:
                blocked_families |= recent_families[-1]
            batch = select_batch(
                pool.ranked,
                batch_size=batch_size,
                exclude_offer_ids=chosen_ids,
                exclude_families=blocked_families,
            )
            captions = None
            if caption_generator is not None and batch:
                captions = caption_generator(batch)
            for item in batch:
                chosen_ids.append(item.offer.id)
                if item.family:
                    family_counts[item.family] = family_counts.get(item.family, 0) + 1
            recent_families.append({item.family for item in batch if item.family})
            result_cycles.append({
                'cycle': index,
                'items': [
                    {
                        **item.as_dict(),
                        'caption': (captions.captions.get(item.offer.id, '') if captions else ''),
                        'ai_block': (captions.excluded.get(item.offer.id, '') if captions else ''),
                    }
                    for item in batch
                ],
                'caption_error': captions.error if captions else '',
            })

        total = sum(len(cycle['items']) for cycle in result_cycles)
        payload = {
            'generated_at': timezone.now().isoformat(),
            'channel': channel.code,
            'batch_size': batch_size,
            'cycles': cycles,
            'total_items': total,
            'pool': {
                'eligible': pool.eligible_count,
                'after_recurrence': pool.after_recurrence_count,
                'blocked': len(pool.blocked),
                'below_score': pool.below_score_count,
                'ranked': len(pool.ranked),
            },
            'blocked': pool.blocked,
            'simulated_cycles': result_cycles,
        }
        if json_out:
            path = Path(json_out)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
            self.stdout.write(f'JSON da simulação: {path}')

        self.stdout.write(
            f'Pool: elegíveis={pool.eligible_count} após_recorrência={pool.after_recurrence_count} '
            f'bloqueadas={len(pool.blocked)} abaixo_do_score={pool.below_score_count} ranqueadas={len(pool.ranked)}'
        )
        self.stdout.write(f'Simulação: {cycles} ciclos x {batch_size} = {total} itens (nada foi gravado ou enviado).')
        for cycle in result_cycles:
            self.stdout.write(f'\nCiclo {cycle["cycle"]}' + (f' (legendas: {cycle["caption_error"]})' if cycle['caption_error'] else ''))
            for item in cycle['items']:
                flag = f' [IA bloquearia: {item["ai_block"]}]' if item['ai_block'] else ''
                self.stdout.write(
                    f'  {item["score"]:5.1f} {item["marketplace"]:<12} {item["category"]:<20} '
                    f'R$ {item["current_price"] or 0:>8.2f} {item["discount_pct"] or 0:>3.0f}%  '
                    f'{item["title"][:70]}{flag}'
                )
                if item['caption']:
                    self.stdout.write(f'        legenda: {item["caption"]}')
