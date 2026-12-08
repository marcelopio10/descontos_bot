"""Troca e compara as estratégias de publicação do grupo principal.

    manage.py offer_strategy status
    manage.py offer_strategy set groups|catalog
    manage.py offer_strategy compare [--days 7]
    manage.py offer_strategy rollback-check

Trocar é só mudar a Setting `offer_strategy`; o `run_bot` e o timer da
estratégia de grupos leem a Setting a cada ciclo. Nada é apagado na troca:
entregas (`Delivery`), lotes (`CuratedBatch`) e candidatos de grupos ficam.
"""

from __future__ import annotations

import json
from datetime import timedelta
from statistics import median

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count
from django.utils import timezone

from apps.analytics.models import ClickEvent, MLAffiliateSale
from apps.distribution.models import Delivery, SocialChannel
from apps.group_sourcing.models import GroupOfferCandidate
from apps.group_sourcing.services.config import (
    GROUPS_CHANNEL_CODE,
    STRATEGY_SETTING,
    VALID_STRATEGIES,
    get_active_strategy,
    get_cadence,
    get_filters,
    get_telegram_channels,
    get_evolution_source,
)
from apps.panel.models import Setting


class Command(BaseCommand):
    help = 'Mostra, troca e compara a estratégia que publica no grupo principal (catalog ou groups).'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['status', 'set', 'compare', 'rollback-check'])
        parser.add_argument('value', nargs='?', default='')
        parser.add_argument('--days', type=int, default=7)
        parser.add_argument('--json', action='store_true')

    def handle(self, *args, **options):
        action = options['action']
        if action == 'status':
            return self._status()
        if action == 'set':
            return self._set(options['value'])
        if action == 'compare':
            return self._compare(options['days'], options['json'])
        return self._rollback_check()

    def _status(self):
        self.stdout.write(f'Estratégia ativa no grupo principal: {get_active_strategy()}')
        self.stdout.write(f'Filtros: {json.dumps(get_filters().raw, ensure_ascii=False)}')
        self.stdout.write(f'Cadência: {json.dumps(get_cadence().raw, ensure_ascii=False)}')
        self.stdout.write(f'Canais do Telegram: {get_telegram_channels() or "nenhum"}')
        self.stdout.write(f'Fonte Evolution em tempo real: {get_evolution_source() or "desligada"}')

    def _set(self, value: str):
        value = value.strip().lower()
        if value not in VALID_STRATEGIES:
            raise CommandError(f'Use um de: {", ".join(VALID_STRATEGIES)}')
        previous = get_active_strategy()
        Setting.objects.update_or_create(
            key=STRATEGY_SETTING,
            defaults={
                'value': value,
                'description': (
                    'Estratégia que publica no grupo principal do WhatsApp: catalog (scraping próprio + '
                    'curadoria determinística, via run_bot) ou groups (ofertas dos grupos/canais, via '
                    'run_group_strategy). Só uma publica por vez.'
                ),
            },
        )
        self.stdout.write(self.style.SUCCESS(f'offer_strategy: {previous} → {value}'))
        if value == 'catalog':
            self.stdout.write(
                'O run_bot volta a preparar e enviar no próximo ciclo (até 180 min). Para começar já, '
                'reinicie run-bot.service dentro da janela 08:00-23:00 (o restart dispara um ciclo real).'
            )
        else:
            self.stdout.write('O run_bot para de enviar ao grupo principal no próximo ciclo; o timer group-strategy assume.')

    def _compare(self, days: int, as_json: bool):
        channel = SocialChannel.objects.get(code=GROUPS_CHANNEL_CODE)
        since = timezone.now() - timedelta(days=days)
        sent = Delivery.objects.filter(
            social_channel=channel, delivery_status=Delivery.DeliveryStatus.SENT, sent_at__gte=since,
        ).select_related('offer')
        group_delivery_ids = set(
            GroupOfferCandidate.objects.filter(delivery__isnull=False, published_at__gte=since).values_list('delivery_id', flat=True)
        )
        buckets = {'groups': [], 'catalog': []}
        for delivery in sent:
            buckets['groups' if delivery.id in group_delivery_ids else 'catalog'].append(delivery)

        candidates = GroupOfferCandidate.objects.filter(created_at__gte=since)
        valid_groups = candidates.exclude(status=GroupOfferCandidate.Status.FILTERED).count()
        latencies_groups = [
            value / 3600 for value in candidates.filter(latency_seconds__isnull=False).values_list('latency_seconds', flat=True)
        ]

        result = {'days': days, 'strategy_now': get_active_strategy(), 'strategies': {}}
        for name, deliveries in buckets.items():
            offer_ids = [delivery.offer_id for delivery in deliveries]
            per_day: dict[str, int] = {}
            for delivery in deliveries:
                key = timezone.localtime(delivery.sent_at).date().isoformat()
                per_day[key] = per_day.get(key, 0) + 1
            clicks = 0
            for delivery in deliveries:
                clicks += ClickEvent.objects.filter(
                    offer_id=delivery.offer_id,
                    clicked_at__gte=delivery.sent_at,
                    clicked_at__lt=delivery.sent_at + timedelta(hours=24),
                ).count()
            sales = MLAffiliateSale.objects.filter(offer_id__in=offer_ids, sale_date__gte=since.date()).count() if offer_ids else 0
            entry = {
                'publicadas': len(deliveries),
                'por_dia': per_day,
                'cliques_24h': clicks,
                'cliques_por_envio': round(clicks / len(deliveries), 3) if deliveries else None,
                'vendas_ml_associadas': sales,
            }
            if name == 'groups':
                entry['ofertas_validas'] = valid_groups
                entry['horas_da_1a_divulgacao_ate_publicar_mediana'] = round(median(latencies_groups), 2) if latencies_groups else None
            else:
                ages = [
                    (delivery.sent_at - delivery.offer.first_seen_at).total_seconds() / 3600
                    for delivery in deliveries if delivery.offer.first_seen_at
                ]
                entry['horas_da_1a_coleta_ate_publicar_mediana'] = round(median(ages), 2) if ages else None
            result['strategies'][name] = entry
        result['status_dos_candidatos'] = dict(
            candidates.values_list('status').annotate(total=Count('id')).values_list('status', 'total')
        )
        if as_json:
            self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
            return
        self.stdout.write(f'Comparação dos últimos {days} dias (estratégia ativa agora: {result["strategy_now"]})')
        for name, entry in result['strategies'].items():
            self.stdout.write(f'\n[{name}]')
            for key, value in entry.items():
                self.stdout.write(f'  {key}: {value}')
        self.stdout.write(f'\nCandidatos por status: {result["status_dos_candidatos"]}')
        self.stdout.write(
            'Nota: cliques contam a ponte /r (Amazon); ML vai direto ao meli.la e aparece só no painel de '
            'afiliados (SubID dbot_wa_<oferta>) e nas vendas importadas.'
        )

    def _rollback_check(self):
        """Verifica que voltar ao catalog não republica o que a estratégia de grupos já enviou."""
        from apps.curation.services.deterministic_curator import build_pool
        from apps.curation.services.observer_context import assert_sanitized_context, build_observer_context
        from apps.marketplaces.services.radar_mercado import collect_radar_mercado

        channel = SocialChannel.objects.get(code=GROUPS_CHANNEL_CODE)
        published = set(
            GroupOfferCandidate.objects.filter(status=GroupOfferCandidate.Status.PUBLISHED).values_list('offer_id', flat=True)
        )
        observer_context = assert_sanitized_context({**build_observer_context(), 'source': 'rollback_check'})
        pool = build_pool(channel, observer_context=observer_context, market_radar=collect_radar_mercado().as_dict())
        ranked = {item.offer.id for item in pool.ranked}
        overlap = sorted(ranked & published)
        self.stdout.write(
            f'Publicadas pela estratégia de grupos: {len(published)}; pool do catalog agora: {len(ranked)}; '
            f'interseção (seriam republicadas): {len(overlap)}'
        )
        if overlap:
            self.stdout.write(self.style.ERROR(f'Ofertas que voltariam: {overlap[:20]}'))
        else:
            self.stdout.write(self.style.SUCCESS('Retorno ao catalog não republica nada do que os grupos já enviaram.'))
