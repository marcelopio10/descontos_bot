"""Resolve os links divulgados nos grupos/canais no anúncio real e verifica o preço.

Reaproveita `ObservedOfferLink` do radar de concorrente (mesmo registro, mesma
deduplicação por `(mensagem, url)`). Diferenças em relação ao radar:

- Cobre Mercado Livre **e** Amazon. Amazon: o link curto (`amzlink.to`,
  `link.amazon`, `amzn.to`) é seguido salto a salto até o ASIN, e o preço vem
  do card da busca `/s?k=<ASIN>` — a mesma leitura de card da coleta própria.
- Resolve sem piso de desconto: o filtro de qualidade é da estratégia
  (`groups_filters.min_discount_pct`), não do scraper. Sem o piso, a oferta que
  só existe com cupom também ganha preço verificado.
- Link curto já resolvido por outra mensagem nas últimas horas é copiado em
  vez de pedido de novo (o mesmo `meli.la` circula repetido no mesmo grupo).
"""

from __future__ import annotations

import logging
import random
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlparse

from django.db.models import Q
from django.utils import timezone

from apps.market_intel.models import ObservedOfferLink, ObservedWhatsAppMessage
from apps.market_intel.services.competitor_radar import (
    consensus_key,
    excluded_group_names,
    extract_marketplace_url,
)

log = logging.getLogger(__name__)

SUPPORTED_MARKETPLACES = ('mercadolivre', 'amazon', 'shopee')
DELAY_SECONDS = (2.0, 4.5)
REUSE_RESOLUTION_HOURS = 3
SCAN_LIMIT = 3000
AMAZON_SHORT_HOSTS = ('amzlink.to', 'link.amazon', 'amzn.to', 'amzn.com')


class _Scrapers:
    """Instâncias criadas sob demanda: cada uma abre sessão própria."""

    def __init__(self):
        self._ml = None
        self._amazon = None
        self._http = None

    @property
    def http(self):
        """Sessão simples para seguir links curtos (Shopee) sem abrir página."""
        if self._http is None:
            import requests

            session = requests.Session()
            session.headers.update({
                'User-Agent': (
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
                ),
                'Accept-Language': 'pt-BR,pt;q=0.9',
            })
            self._http = session
        return self._http

    @property
    def ml(self):
        if self._ml is None:
            from scrapers import mercado_livre

            self._ml = mercado_livre.build_from_env()
        return self._ml

    @property
    def amazon(self):
        if self._amazon is None:
            from scrapers import amazon

            self._amazon = amazon.build_from_env()
        return self._amazon


def select_messages(marketplaces, lookback_hours: int, limit: int):
    """Mensagens com link ainda não resolvido, maior consenso entre grupos primeiro."""
    cutoff = timezone.now() - timedelta(hours=lookback_hours)
    excluded = excluded_group_names()
    codes = [code for code in marketplaces if code in SUPPORTED_MARKETPLACES]
    messages = list(
        ObservedWhatsAppMessage.objects
        .select_related('group')
        .filter(sent_at__gte=cutoff, parsed_marketplace__in=codes, group__is_enabled=True)
        .exclude(Q(urls=[]) | Q(urls__isnull=True))
        .exclude(group__name__in=excluded)
        .order_by('-sent_at')[:SCAN_LIMIT]
    )
    done = set(
        ObservedOfferLink.objects.filter(message__in=messages).values_list('message_id', 'source_url')
    )
    # Shopee: a mensagem tem vários links (cupons + produto) e o registro fica
    # com o link que resolveu; qualquer registro da mensagem conta como feito.
    done_messages = {message_id for message_id, _url in done}
    consensus: dict = {}
    for message in messages:
        key = consensus_key(message)
        if key:
            consensus.setdefault(key, set()).add(message.group_id)

    candidates = []
    seen_urls: set[str] = set()
    for message in messages:
        url = extract_marketplace_url(message.urls, message.parsed_marketplace)
        if not url or (message.id, url) in done:
            continue
        if message.parsed_marketplace == 'shopee' and message.id in done_messages:
            continue
        candidates.append((message, url, url in seen_urls))
        seen_urls.add(url)

    def order(item):
        message, _url, repeated = item
        key = consensus_key(message)
        return (repeated, -len(consensus.get(key, ())) if key else -1, -message.sent_at.timestamp())

    candidates.sort(key=order)
    # Intercala os marketplaces: sem isso o consenso alto do ML ocupa toda a
    # cota de requisições e a Amazon nunca é resolvida.
    by_marketplace: dict[str, list] = {}
    for item in candidates:
        by_marketplace.setdefault(item[0].parsed_marketplace, []).append(item)
    interleaved = []
    queues = list(by_marketplace.values())
    while any(queues):
        for queue in queues:
            if queue:
                interleaved.append(queue.pop(0))
    return interleaved[:limit] if limit else interleaved


def resolve_pending(marketplaces, lookback_hours: int, limit: int, dry_run: bool = False) -> dict:
    stats = {'candidates': 0, 'reused': 0, 'resolved': 0, 'failed': 0, 'requests': 0, 'blocked': []}
    # O teto de requisições vale só para o que vai à rede; cópia é grátis.
    candidates = select_messages(marketplaces, lookback_hours, limit=0)
    stats['candidates'] = len(candidates)
    scrapers = _Scrapers()
    reuse_cutoff = timezone.now() - timedelta(hours=REUSE_RESOLUTION_HOURS)

    for message, url, _repeated in candidates:
        previous = (
            ObservedOfferLink.objects
            .filter(source_url=url[:1500], resolved_at__gte=reuse_cutoff)
            .exclude(message=message)
            .order_by('-resolved_at')
            .first()
        )
        if previous is not None:
            if not dry_run:
                _copy_resolution(message, url, previous)
            stats['reused'] += 1
            continue
        if stats['requests'] >= limit:
            continue
        marketplace = message.parsed_marketplace
        if (marketplace == 'mercadolivre' and getattr(scrapers._ml, 'blocked', False)) or (
            marketplace == 'amazon' and getattr(scrapers._amazon, 'blocked', False)
        ):
            continue
        stats['requests'] += 1
        if marketplace == 'shopee':
            payload, failure, url = resolve_shopee(message, scrapers)
        else:
            payload, failure = resolve_url(marketplace, url, scrapers)
        if not dry_run:
            _store(message, url, marketplace, payload, failure)
        stats['resolved' if payload else 'failed'] += 1
        time.sleep(random.uniform(*DELAY_SECONDS))

    for code, scraper in (('mercadolivre', scrapers._ml), ('amazon', scrapers._amazon)):
        if scraper is not None and getattr(scraper, 'blocked', False):
            stats['blocked'].append(f'{code}: {getattr(scraper, "error_message", "")}'[:200])
    log.info('group_resolver %s', stats)
    return stats


def resolve_url(marketplace: str, url: str, scrapers: _Scrapers) -> tuple[dict | None, str]:
    try:
        if marketplace == 'mercadolivre':
            payload = scrapers.ml.scrape_social_card(url, min_discount=0)
            return (payload, '') if payload else (None, 'vitrine sem card do produto anunciado')
        if marketplace == 'amazon':
            return resolve_amazon(url, scrapers.amazon)
    except Exception as exc:  # um link ruim não derruba o lote
        log.warning('group_resolver_erro url=%s', url, exc_info=True)
        return None, f'{type(exc).__name__}: {exc}'[:300]
    return None, f'marketplace sem resolvedor: {marketplace}'


def resolve_shopee(message, scrapers: _Scrapers) -> tuple[dict | None, str, str]:
    from apps.group_sourcing.services import shopee

    urls = [str(url) for url in (message.urls or [])]
    try:
        return shopee.resolve(urls, scrapers.http)
    except Exception as exc:  # API fora do ar não derruba o lote
        log.warning('group_resolver_shopee_erro mensagem=%s', message.id, exc_info=True)
        return None, f'{type(exc).__name__}: {exc}'[:300], extract_marketplace_url(urls, 'shopee')


def verify_shopee(item_key: str) -> tuple[dict | None, str]:
    from apps.group_sourcing.services import shopee

    item_id, shop_id = item_key.split(':', 1)
    node = shopee.fetch_product(int(shop_id), int(item_id))
    return (shopee.node_to_payload(node), '') if node else (None, 'produto fora do programa de afiliados ou indisponível')


def resolve_amazon(url: str, scraper) -> tuple[dict | None, str]:
    from apps.offers.services.normalizer import extract_asin

    asin = extract_asin(url) if 'amazon.' in urlparse(url).netloc else ''
    current = url
    for _ in range(6):
        if asin:
            break
        response = scraper.session.get(current, headers=scraper.headers, timeout=20, allow_redirects=False)
        location = response.headers.get('location') or response.headers.get('Location')
        if response.status_code in (301, 302, 303, 307, 308) and location:
            current = urljoin(current, location)
            if 'amazon.' in urlparse(current).netloc:
                asin = extract_asin(current)
            continue
        if response.status_code == 200 and 'amazon.' in urlparse(str(response.url)).netloc:
            asin = extract_asin(str(response.url))
        break
    if not asin:
        return None, 'link não levou a um produto da Amazon'
    return verify_amazon_asin(asin, scraper)


def verify_amazon_asin(asin: str, scraper) -> tuple[dict | None, str]:
    time.sleep(random.uniform(1.5, 3.0))
    html = scraper.get_html(f'https://www.amazon.com.br/s?k={asin}')
    if not html:
        return None, scraper.error_message or 'busca da Amazon sem HTML'
    if scraper.is_blocked(html):
        scraper.blocked = True
        scraper.error_message = 'CAPTCHA na busca da Amazon'
        return None, 'CAPTCHA na busca da Amazon'
    match = next((card for card in scraper._extract_cards(html, min_discount=0) if card.id == asin), None)
    if match is None:
        return None, f'ASIN {asin} sem card na busca (indisponível ou sem preço)'
    payload = match.to_dict()
    payload['link_direto'] = f'https://www.amazon.com.br/dp/{asin}'
    return payload, ''


def verify_mercadolivre(url: str, scraper) -> tuple[dict | None, str]:
    payload = scraper.scrape_social_card(url, min_discount=0)
    return (payload, '') if payload else (None, 'vitrine sem card do produto anunciado')


def _copy_resolution(message, url: str, previous: ObservedOfferLink) -> None:
    fields = (
        'marketplace_code', 'status', 'failure_reason', 'resolved_url', 'external_item_id', 'title',
        'image_url', 'seller', 'current_price', 'original_price', 'discount_pct', 'affiliate_url',
        'coupon_json', 'resolved_at',
    )
    ObservedOfferLink.objects.update_or_create(
        message=message,
        source_url=url[:1500],
        defaults={field: getattr(previous, field) for field in fields},
    )


def _store(message, url: str, marketplace: str, payload: dict | None, failure: str) -> ObservedOfferLink:
    defaults = {
        'marketplace_code': marketplace,
        'status': ObservedOfferLink.Status.FAILED,
        'failure_reason': failure[:300],
        'resolved_at': timezone.now(),
    }
    if payload:
        defaults.update(payload_to_link_fields(payload))
    link, _ = ObservedOfferLink.objects.update_or_create(message=message, source_url=url[:1500], defaults=defaults)
    return link


def payload_to_link_fields(payload: dict) -> dict:
    return {
        'status': ObservedOfferLink.Status.RESOLVED,
        'failure_reason': '',
        'resolved_url': str(payload.get('link_direto') or '')[:1500],
        'external_item_id': str(payload.get('id') or '')[:64],
        'title': str(payload.get('nome') or '')[:500],
        'image_url': str(payload.get('imagem') or '')[:1500],
        'seller': str(payload.get('vendedor') or '')[:200],
        'current_price': _decimal(payload.get('preco')),
        'original_price': _decimal(payload.get('preco_original')),
        'discount_pct': _decimal(payload.get('desconto_pct')),
        'affiliate_url': str(payload.get('link_afiliado') or '')[:1500],
        'coupon_json': _coupon_or_extras(payload),
        'resolved_at': timezone.now(),
    }


def _coupon_or_extras(payload: dict) -> dict:
    coupon = payload.get('cupom') if isinstance(payload.get('cupom'), dict) else {}
    if payload.get('variacoes'):
        # Sem campo próprio no link resolvido: viaja junto do cupom e é lido
        # pela seleção como limitação de variante.
        coupon = {**coupon, '_variacoes': payload['variacoes']}
    return coupon


def _decimal(value) -> Decimal | None:
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
