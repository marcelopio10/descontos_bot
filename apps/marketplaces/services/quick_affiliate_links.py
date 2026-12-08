"""Gera link de afiliado "sob demanda" a partir de um link cru colado por alguém.

Uso concreto (2026-11-09, pedido do dono): no grupo de WhatsApp "James" (ele, a
esposa e o bot), quando alguém cola um link de produto do Mercado Livre ou da
Amazon, o bot responde só com o link de afiliado equivalente — sem card, sem
scraping, sem passar pela curadoria. Ver `apps.marketplaces.management.
commands.watch_family_affiliate_links`.

Reaproveita os MESMOS motores de afiliado já usados em produção:
- ML: `ExistingAffiliateLinkEngineAdapter` (mesma API `.../stripe/user/links`,
  mesmas credenciais `ML_COOKIE`/`ML_CSRF_TOKEN`/`ML_AFFILIATE_TAG`).
- Amazon: a mesma "anatomia SiteStripe" (`linkCode=sl2&tag=...&linkId=...`)
  implementada em `apps.offers.models.Offer._with_amazon_sitestripe_anatomy`.
  A fórmula do `linkId` (`md5(f'{tag}:{asin}')`) é DUPLICADA aqui de propósito
  (função pura, sem dependência de uma instância de `Offer`); qualquer mudança
  na fórmula em `models.py` precisa ser replicada aqui também.

Link colado por um humano (app share) raramente já é a URL canônica: pode ser
um encurtador (`mercadolivre.com/sec/...`, `amzn.to/...`) ou uma URL cheia de
parâmetros de tracking. A estratégia é sempre "tenta direto, só resolve
redirect se precisar" para evitar uma requisição de rede desnecessária no
caminho comum (link já é a página do produto).
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit, urlunsplit

from apps.market_intel.services.parser import MARKETPLACE_DOMAINS, URL_RE
from apps.marketplaces.services.mercadolivre_affiliate_adapter import (
    ExistingAffiliateLinkEngineAdapter,
)
from apps.offers.services.normalizer import extract_asin, get_mercadolivre_path_item_id
from scrapers.base import build_impersonated_session

log = logging.getLogger('apps.marketplaces.quick_affiliate_links')

SUPPORTED_MARKETPLACES = frozenset({'amazon', 'mercadolivre'})
_REDIRECT_TIMEOUT_SECONDS = 8


@dataclass(frozen=True)
class QuickLinkResult:
    original_url: str
    marketplace: str
    ok: bool
    affiliate_url: str = ''
    error_code: str = ''


def extract_marketplace_links(text: str) -> list[tuple[str, str]]:
    """Retorna [(url, marketplace)] só para URLs de ML/Amazon encontradas no texto."""
    found: list[tuple[str, str]] = []
    for url in URL_RE.findall(text or ''):
        host = urlsplit(url).netloc.lower()
        for marketplace in SUPPORTED_MARKETPLACES:
            domains = MARKETPLACE_DOMAINS.get(marketplace, ())
            if any(domain in host for domain in domains):
                found.append((url, marketplace))
                break
    return found


def build_quick_affiliate_link(
    url: str,
    marketplace: str,
    *,
    ml_affiliate_tag: str,
    ml_cookie: str,
    ml_csrf: str,
    amazon_affiliate_tag: str,
    session_factory=None,
    alert_callback=None,
) -> QuickLinkResult:
    if marketplace == 'mercadolivre':
        return _build_ml(
            url,
            affiliate_tag=ml_affiliate_tag,
            ml_cookie=ml_cookie,
            ml_csrf=ml_csrf,
            session_factory=session_factory,
            alert_callback=alert_callback,
        )
    if marketplace == 'amazon':
        return _build_amazon(url, tag=amazon_affiliate_tag, session_factory=session_factory)
    return QuickLinkResult(url, marketplace, False, error_code='marketplace_unsupported')


def _build_ml(
    url: str,
    *,
    affiliate_tag: str,
    ml_cookie: str,
    ml_csrf: str,
    session_factory=None,
    alert_callback=None,
) -> QuickLinkResult:
    item_id = get_mercadolivre_path_item_id(urlsplit(url).path)
    canonical = ''
    if item_id:
        canonical = f'https://www.mercadolivre.com.br/p/{item_id}'
    else:
        resolved = _resolve_redirect(url, session_factory=session_factory)
        if resolved:
            item_id = get_mercadolivre_path_item_id(urlsplit(resolved).path)
            if item_id:
                canonical = f'https://www.mercadolivre.com.br/p/{item_id}'
    if not canonical:
        return QuickLinkResult(url, 'mercadolivre', False, error_code='ml_product_id_not_found')

    adapter = ExistingAffiliateLinkEngineAdapter(
        affiliate_tag=affiliate_tag,
        ml_cookie=ml_cookie,
        ml_csrf=ml_csrf,
        session_factory=session_factory or (lambda: build_impersonated_session('chrome124')),
        alert_callback=alert_callback,
    )
    result = adapter.generate_result(canonical)
    if not result.generated:
        return QuickLinkResult(url, 'mercadolivre', False, error_code=result.error_code or 'affiliate_generation_failed')
    return QuickLinkResult(url, 'mercadolivre', True, affiliate_url=result.url)


def _build_amazon(url: str, *, tag: str, session_factory=None) -> QuickLinkResult:
    tag = (tag or '').strip()
    if not tag:
        return QuickLinkResult(url, 'amazon', False, error_code='credentials_missing')

    asin = extract_asin(url)
    if not asin:
        resolved = _resolve_redirect(url, session_factory=session_factory)
        if resolved:
            asin = extract_asin(resolved)
    if not asin:
        return QuickLinkResult(url, 'amazon', False, error_code='amazon_asin_not_found')

    affiliate_url = _amazon_sitestripe_url(asin, tag)
    return QuickLinkResult(url, 'amazon', True, affiliate_url=affiliate_url)


def _amazon_sitestripe_url(asin: str, tag: str) -> str:
    # Mesma fórmula de `Offer._with_amazon_sitestripe_anatomy`/`_amazon_link_id`
    # (apps/offers/models.py) — manter os dois em sincronia se mudar.
    link_id = hashlib.md5(f'{tag}:{asin}'.encode('utf-8')).hexdigest()
    query = urlencode([('linkCode', 'sl2'), ('tag', tag), ('linkId', link_id)])
    return urlunsplit(('https', 'www.amazon.com.br', f'/dp/{asin}', query, ''))


def _resolve_redirect(url: str, *, session_factory=None) -> str | None:
    session_factory = session_factory or (lambda: build_impersonated_session('chrome124'))
    try:
        session = session_factory()
        response = session.get(
            url,
            allow_redirects=True,
            timeout=_REDIRECT_TIMEOUT_SECONDS,
            stream=True,
        )
        resolved = getattr(response, 'url', None)
        close = getattr(response, 'close', None)
        if callable(close):
            close()
        return str(resolved) if resolved else None
    except Exception as exc:  # noqa: BLE001 - resolução de redirect é best-effort
        log.warning('quick_affiliate_links.resolve_redirect_failed url=%s erro=%s', url, type(exc).__name__)
        return None
