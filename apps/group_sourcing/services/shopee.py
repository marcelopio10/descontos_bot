"""Shopee na estratégia de grupos (2026-12-08, liberada pelo dono só para
ofertas que vêm dos grupos/canais; a coleta própria da Shopee segue desligada).

O link divulgado (`s.shopee.com.br/...`) é seguido salto a salto até a página
do produto (`/opaanlp/<loja>/<item>`, `/product/<loja>/<item>` ou
`...-i.<loja>.<item>`). As mensagens costumam trazer dois links — a página de
cupons do dia e o produto —, então todos são tentados. Preço e link de
afiliado vêm da Shopee Affiliate API (`productOfferV2` com loja e item), a
mesma conta e credenciais do resto do bot.
"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urljoin, urlparse

from apps.marketplaces.services.shopee_affiliate_client import ShopeeAffiliateClient
from apps.marketplaces.services.shopee_link_generator import build_sub_ids, generate_short_link

PRODUCT_PATTERNS = (
    re.compile(r'/(?:opaanlp|product)/(\d+)/(\d+)'),
    re.compile(r'-i\.(\d+)\.(\d+)'),
)
NODE_FIELDS = (
    'itemId shopId productName price priceMin priceMax priceDiscountRate productLink offerLink '
    'commissionRate sales ratingStar shopName imageUrl'
)

_client: ShopeeAffiliateClient | None = None


def client() -> ShopeeAffiliateClient:
    global _client
    if _client is None:
        _client = ShopeeAffiliateClient(timeout=10, max_retries=2)
    return _client


def product_ids(url: str) -> tuple[int, int] | None:
    for pattern in PRODUCT_PATTERNS:
        match = pattern.search(url or '')
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def follow_to_product(url: str, session) -> tuple[int, int] | None:
    ids = product_ids(url)
    current = url
    for _ in range(6):
        if ids:
            return ids
        response = session.get(current, timeout=15, allow_redirects=False)
        location = response.headers.get('location') or response.headers.get('Location')
        if response.status_code not in (301, 302, 303, 307, 308) or not location:
            return None
        current = urljoin(current, location)
        if '/m/' in urlparse(current).path:
            # Página de campanha/cupons, não produto.
            return None
        ids = product_ids(current)
    return ids


def fetch_product(shop_id: int, item_id: int) -> dict | None:
    query = 'query { productOfferV2(shopId: %d, itemId: %d, limit: 1) { nodes { %s } } }' % (shop_id, item_id, NODE_FIELDS)
    nodes = (client().execute(query).get('productOfferV2') or {}).get('nodes') or []
    return nodes[0] if nodes else None


def node_to_payload(node: dict) -> dict:
    price = Decimal(str(node.get('priceMin') or node.get('price') or 0))
    rate = Decimal(str(node.get('priceDiscountRate') or 0))
    original = price
    if 0 < rate < 100:
        original = (price / (1 - rate / 100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    shop_id, item_id = node.get('shopId'), node.get('itemId')
    payload = {
        'id': f'{item_id}:{shop_id}',
        'nome': str(node.get('productName') or ''),
        'preco': float(price),
        'preco_original': float(original),
        'desconto_pct': int(rate),
        'link_direto': f'https://shopee.com.br/product/{shop_id}/{item_id}',
        'link_afiliado': str(node.get('offerLink') or ''),
        'imagem': str(node.get('imageUrl') or ''),
        'vendedor': str(node.get('shopName') or ''),
        'avaliacao': node.get('ratingStar'),
        'vendas': node.get('sales'),
        'comissao_pct': node.get('commissionRate'),
    }
    price_max = Decimal(str(node.get('priceMax') or price))
    if price_max > price:
        # Anúncio com variações de preço: o verificado é o da variação mais barata.
        payload['variacoes'] = {'preco_min': str(price), 'preco_max': str(price_max)}
    return payload


def resolve(urls: list[str], session) -> tuple[dict | None, str, str]:
    """(payload, falha, url usada). Tenta cada link `s.shopee`/`shopee.com.br` da mensagem."""
    failure = 'nenhum link da mensagem levou a um produto da Shopee'
    for url in urls:
        if 'shopee' not in (urlparse(url).netloc or '').lower():
            continue
        ids = follow_to_product(url, session)
        if not ids:
            continue
        node = fetch_product(*ids)
        if not node:
            return None, f'produto {ids[1]} fora do programa de afiliados ou indisponível', url
        return node_to_payload(node), '', url
    return None, failure, urls[0] if urls else ''


def channel_short_link(item_key: str, channel_code: str, offer_id: int) -> str:
    """Link de afiliado com subIds de rastreio (canal e oferta)."""
    item_id, shop_id = item_key.split(':', 1)
    sub_ids = build_sub_ids(channel_code=channel_code, campaign='grupos', category='na', batch=str(offer_id))
    return generate_short_link(f'https://shopee.com.br/product/{shop_id}/{item_id}', sub_ids, client=client())
