"""Consolida os links resolvidos em candidatos do dia e aplica os filtros.

Um candidato por (dia BRT, marketplace, anúncio). Várias mensagens e vários
grupos anunciando o mesmo anúncio viram um candidato só, com a contagem de
fontes distintas — o sinal de que a oferta está "rodando" nos grupos grandes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.curation.services.product_family import product_family_key
from apps.curation.services.safety_gate import check_offer_safety
from apps.group_sourcing.models import GroupOfferCandidate
from apps.group_sourcing.services.config import GroupFilters
from apps.group_sourcing.services.history import build_history, history_points
from apps.group_sourcing.services.jacotei import JACOTEI_POINTS, limitation_text as jacotei_limitation
from apps.market_intel.models import ObservedOfferLink
from apps.market_intel.services.competitor_radar import (
    _todays_coupon_code_counts,
    competitor_coupon,
    excluded_group_names,
)
from apps.marketplaces.models import Marketplace
from apps.offers.models import Offer
from apps.offers.services.normalizer import OfferNormalizationError, normalize_offer
from apps.offers.services.repository import save_normalized_offer

log = logging.getLogger(__name__)


def jacotei_points(result: dict | None) -> Decimal:
    return JACOTEI_POINTS.get((result or {}).get('verdict', ''), Decimal('0'))


@dataclass
class Aggregate:
    marketplace_code: str
    item_key: str
    latest: ObservedOfferLink
    sources: set[str] = field(default_factory=set)
    messages: int = 0
    first_seen_at: object = None
    last_seen_at: object = None
    # Preço da mensagem mais recente (não o menor: o parser às vezes pega
    # parcela ou valor de cupom, e o mínimo amplificava esse ruído).
    announced_price: Decimal | None = None
    announced_with_coupon: bool = False


def today_brt():
    return timezone.localtime().date()


def aggregate_links(filters: GroupFilters) -> list[Aggregate]:
    cutoff = timezone.now() - timedelta(hours=filters.lookback_hours)
    excluded = excluded_group_names()
    links = (
        ObservedOfferLink.objects
        .select_related('message', 'message__group')
        .filter(
            status=ObservedOfferLink.Status.RESOLVED,
            marketplace_code__in=filters.marketplaces,
            message__sent_at__gte=cutoff,
            message__group__is_enabled=True,
        )
        .exclude(external_item_id='')
        .exclude(message__group__name__in=excluded)
        .order_by('-resolved_at')
    )
    aggregates: dict[tuple[str, str], Aggregate] = {}
    for link in links:
        key = (link.marketplace_code, link.external_item_id)
        message = link.message
        agg = aggregates.get(key)
        if agg is None:
            agg = aggregates[key] = Aggregate(link.marketplace_code, link.external_item_id, latest=link)
        agg.sources.add(message.group.name)
        agg.messages += 1
        if agg.first_seen_at is None or message.sent_at < agg.first_seen_at:
            agg.first_seen_at = message.sent_at
        if agg.last_seen_at is None or message.sent_at > agg.last_seen_at:
            agg.last_seen_at = message.sent_at
            if message.parsed_price:
                agg.announced_price = message.parsed_price
                agg.announced_with_coupon = bool(message.parsed_coupon)
    return list(aggregates.values())


def link_to_payload(link: ObservedOfferLink, coupon: dict | None) -> dict:
    payload = {
        'id': link.external_item_id,
        'nome': link.title,
        'preco': float(link.current_price or 0),
        'preco_original': float(link.original_price or link.current_price or 0),
        'desconto_pct': int(link.discount_pct or 0),
        'link_direto': link.resolved_url,
        'link_afiliado': link.affiliate_url,
        'imagem': link.image_url,
        'vendedor': link.seller,
        'condicao': 'Novo',
        'frete_gratis': False,
        'data': timezone.localtime(link.resolved_at).strftime('%Y-%m-%d'),
        'marketplace_code': link.marketplace_code,
        'search_provenance': {'source_kind': 'competitor_radar', 'marketplace': link.marketplace_code},
    }
    if link.marketplace_code == 'amazon':
        payload['asin'] = link.external_item_id
    if coupon:
        payload['cupom'] = coupon
    return payload


def build_candidates(filters: GroupFilters, dry_run: bool = False) -> dict:
    """Atualiza os candidatos do dia. Não publica nada."""
    day = today_brt()
    # Sem filtrar `is_active`: a Shopee fica inativa para a coleta própria e o
    # catalog, mas liberada aqui para ofertas vindas dos grupos (dono, 08/12).
    marketplaces = {m.code: m for m in Marketplace.objects.filter(code__in=filters.marketplaces)}
    code_counts = _todays_coupon_code_counts()
    stats = {'items': 0, 'pending': 0, 'filtered': 0, 'reasons': {}}
    preview: list[dict] = []

    for agg in aggregate_links(filters):
        stats['items'] += 1
        marketplace = marketplaces.get(agg.marketplace_code)
        existing = GroupOfferCandidate.objects.filter(
            day=day, marketplace_code=agg.marketplace_code, item_key=agg.item_key,
        ).first()
        if existing and existing.status in (GroupOfferCandidate.Status.PUBLISHED, GroupOfferCandidate.Status.FAILED):
            continue

        link = agg.latest
        coupon = competitor_coupon(link, code_counts)
        price = link.current_price
        discount = Decimal(link.discount_pct or 0)
        if coupon and coupon.get('effective_discount_pct'):
            discount = max(discount, Decimal(str(coupon['effective_discount_pct'])))
        effective_price = Decimal(str(coupon['final_price'])) if coupon and coupon.get('final_price') else price

        offer = None
        reason = ''
        if marketplace is None:
            reason = 'loja fora do filtro'
        elif not dry_run:
            try:
                payload = link_to_payload(link, coupon)
                if agg.marketplace_code == 'mercadolivre' and 'meli.la' not in payload['link_afiliado']:
                    # Link resolvido com a sessão de afiliado expirada: não apaga o
                    # meli.la que a oferta já tenha (o publicador regenera se faltar).
                    known = Offer.objects.filter(
                        marketplace=marketplace, external_id=agg.item_key, affiliate_url__contains='meli.la',
                    ).values_list('affiliate_url', flat=True).first()
                    if known:
                        payload['link_afiliado'] = known
                with transaction.atomic():
                    offer, _ = save_normalized_offer(
                        normalize_offer(marketplace, payload),
                        observed_at=link.resolved_at,
                    )
            except OfferNormalizationError as exc:
                reason = f'oferta inválida: {exc}'[:300]

        category_code = offer.category.code if offer and offer.category_id else ''
        family = product_family_key(link.title)
        history, limitation = build_history(agg.marketplace_code, agg.item_key, effective_price)
        variants = (link.coupon_json or {}).get('_variacoes') if isinstance(link.coupon_json, dict) else None
        if variants:
            history['variants'] = variants
            limitation = (f'anúncio com variações de R$ {variants["preco_min"]} a R$ {variants["preco_max"]}; '
                          f'preço verificado é o da mais barata; {limitation}')[:300]
        score = _score(discount, len(agg.sources), history, coupon, agg.last_seen_at)
        previous_jacotei = ((existing.history_json or {}).get('jacotei') or {}) if existing else {}
        if previous_jacotei.get('status') not in (None, 'pending'):
            # Consulta já feita pelo publicador: não descarta a cada 5 min.
            history['jacotei'] = previous_jacotei
        jacotei_note = jacotei_limitation(history.get('jacotei'))
        if jacotei_note:
            limitation = (f'{limitation}; {jacotei_note}' if limitation else jacotei_note)[:300]
        score += jacotei_points(history.get('jacotei'))

        if not reason:
            # Verificação velha não serve para julgar divergência: o publicador
            # reverifica antes de enviar e aplica o filtro de novo.
            stale = link.resolved_at < timezone.now() - timedelta(minutes=filters.verified_max_age_minutes)
            reason = _filter_reason(filters, agg, effective_price, discount, score, category_code, check_divergence=not stale)
        if not reason and offer is not None:
            safety = check_offer_safety(offer)
            if safety.blocked:
                reason = f'segurança/blacklist: {safety.reason_text}'[:300]

        status = GroupOfferCandidate.Status.FILTERED if reason else GroupOfferCandidate.Status.PENDING
        stats['filtered' if reason else 'pending'] += 1
        if reason:
            bucket = reason.split(':')[0]
            stats['reasons'][bucket] = stats['reasons'].get(bucket, 0) + 1

        values = {
            'offer': offer,
            'title': link.title[:500],
            'category_code': category_code,
            'family_key': family[:120],
            'source_count': len(agg.sources),
            'source_names': sorted(agg.sources),
            'message_count': agg.messages,
            'first_seen_at': agg.first_seen_at,
            'last_seen_at': agg.last_seen_at,
            'announced_price': agg.announced_price,
            'announced_with_coupon': agg.announced_with_coupon,
            'verified_price': price,
            'original_price': link.original_price,
            'discount_pct': discount,
            'verified_at': link.resolved_at,
            'coupon_json': coupon or {},
            'history_json': history,
            'history_limitation': limitation,
            'score': score,
            'affiliate_url': (offer.affiliate_link if offer else link.affiliate_url)[:1500],
        }
        if existing is None or existing.status != GroupOfferCandidate.Status.SKIPPED:
            values.update({'status': status, 'status_reason': reason})
        if dry_run:
            preview.append({**values, 'offer': offer.id if offer else None, 'status': status, 'status_reason': reason,
                            'marketplace_code': agg.marketplace_code, 'item_key': agg.item_key})
            continue
        GroupOfferCandidate.objects.update_or_create(
            day=day, marketplace_code=agg.marketplace_code, item_key=agg.item_key, defaults=values,
        )

    log.info('group_candidates dia=%s %s', day, stats)
    stats['preview'] = preview
    return stats


def _score(discount: Decimal, sources: int, history: dict, coupon: dict | None, last_seen_at) -> Decimal:
    score = min(discount, Decimal('70'))
    score += Decimal('6') * min(sources, 5)
    score += history_points(history)
    if coupon:
        score += Decimal('5')
    if last_seen_at and timezone.now() - last_seen_at <= timedelta(hours=2):
        score += Decimal('5')
    return score.quantize(Decimal('0.01'))


def _filter_reason(
    filters: GroupFilters,
    agg: Aggregate,
    price,
    discount: Decimal,
    score: Decimal,
    category: str,
    check_divergence: bool = True,
) -> str:
    if price is None or price <= 0:
        return 'sem preço verificado'
    if price < filters.min_price or price > filters.max_price:
        return f'faixa de preço: R$ {price}'
    if discount < filters.min_discount_pct:
        return f'desconto baixo: {discount}%'
    if len(agg.sources) < filters.min_sources:
        return f'poucas fontes: {len(agg.sources)}'
    if filters.categories_allow and category not in filters.categories_allow:
        return f'categoria fora do filtro: {category or "sem categoria"}'
    if category and category in filters.categories_block:
        return f'categoria bloqueada: {category}'
    # Mensagem com cupom anuncia o preço já com o cupom: a divergência para o
    # preço de página é esperada e quem decide é o desconto verificado.
    if check_divergence and agg.announced_price and not agg.announced_with_coupon and filters.max_price_divergence_pct:
        limit = agg.announced_price * (1 + filters.max_price_divergence_pct / 100)
        if price > limit:
            return f'preço divergente: anunciado R$ {agg.announced_price}, verificado R$ {price}'
    if score < filters.min_score:
        return f'score baixo: {score}'
    return ''
