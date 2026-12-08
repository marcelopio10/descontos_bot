"""Histórico de preço do produto equivalente, para avaliar se o preço compensa.

Equivalência é estrita: só entra preço do **mesmo anúncio** (mesmo `MLB...` ou
mesmo ASIN). Anúncio parecido, outra cor, outra voltagem ou outro vendedor com
outro ID não entram — e é por isso que o histórico interno vale mais que uma
busca por título.

Fontes, em ordem:
1. Interno — `PriceHistoryEntry` das ofertas com a mesma chave (coleta própria
   e estratégia de grupos) + preços verificados nos links resolvidos.
2. JáCotei — mínimo e máximo de 90 dias do produto equivalente, consultado
   pelo Firecrawl só para o candidato que vai ser publicado
   (`services/jacotei.py`, chamado pelo publicador).

O resultado só alimenta score e filtro. Nada daqui vira texto da mensagem
(regra RESTR-05 de `PriceHistoryEntry`): nada de "menor preço histórico".
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from statistics import median

from django.utils import timezone

from apps.market_intel.models import ObservedOfferLink
from apps.offers.models import Offer, PriceHistoryEntry

HISTORY_DAYS = 90
MIN_POINTS_FOR_VERDICT = 3
MIN_SPAN_DAYS_FOR_VERDICT = 7


def build_history(marketplace_code: str, item_key: str, current_price: Decimal | None) -> tuple[dict, str]:
    since = timezone.now() - timedelta(days=HISTORY_DAYS)
    points: list[tuple] = []

    offer_filter = {'marketplace__code': marketplace_code}
    if marketplace_code == 'amazon':
        offer_filter['asin'] = item_key
    else:
        offer_filter['external_id'] = item_key
    offer_ids = list(Offer.objects.filter(**offer_filter).values_list('id', flat=True))
    if offer_ids:
        points.extend(
            PriceHistoryEntry.objects
            .filter(offer_id__in=offer_ids, collected_at__gte=since)
            .values_list('collected_at', 'price')
        )
    points.extend(
        ObservedOfferLink.objects
        .filter(
            marketplace_code=marketplace_code,
            external_item_id=item_key,
            status=ObservedOfferLink.Status.RESOLVED,
            resolved_at__gte=since,
            current_price__isnull=False,
        )
        .values_list('resolved_at', 'current_price')
    )
    # Um ponto por dia (o menor): a coleta repete o mesmo preço várias vezes no dia.
    per_day: dict = {}
    for moment, price in points:
        if price is None or price <= 0:
            continue
        day = timezone.localtime(moment).date()
        per_day[day] = min(per_day.get(day, price), price)

    prices = [Decimal(price) for price in per_day.values()]
    history = {
        'internal': {
            'days_with_price': len(prices),
            'window_days': HISTORY_DAYS,
        },
        'jacotei': {'status': 'pending'},
    }
    limitations: list[str] = []
    if prices:
        first_day, last_day = min(per_day), max(per_day)
        history['internal'].update({
            'min': str(min(prices)),
            'max': str(max(prices)),
            'median': str(median(prices)),
            'first_day': first_day.isoformat(),
            'last_day': last_day.isoformat(),
        })
        span = (last_day - first_day).days
        if len(prices) >= MIN_POINTS_FOR_VERDICT and span >= MIN_SPAN_DAYS_FOR_VERDICT and current_price:
            low, mid = min(prices), Decimal(median(prices))
            if current_price <= low:
                verdict = 'at_or_below_min'
            elif current_price < mid:
                verdict = 'below_median'
            elif current_price <= mid * Decimal('1.05'):
                verdict = 'near_median'
            else:
                verdict = 'above_median'
            history['internal']['verdict'] = verdict
        else:
            limitations.insert(0, f'histórico interno curto ({len(prices)} dias com preço)')
    else:
        limitations.insert(0, 'sem histórico interno do mesmo anúncio')
    return history, '; '.join(limitations)[:300]


VERDICT_POINTS = {
    'at_or_below_min': Decimal('15'),
    'below_median': Decimal('8'),
    'near_median': Decimal('0'),
    'above_median': Decimal('-15'),
}


def history_points(history: dict) -> Decimal:
    return VERDICT_POINTS.get((history.get('internal') or {}).get('verdict', ''), Decimal('0'))
