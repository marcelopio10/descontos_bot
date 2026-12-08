"""Leitura do cupom que o marketplace mostra no card da oferta (2026-11-04).

Os grupos concorrentes divulgam quase metade das ofertas com cupom, e o
Mercado Livre e a Amazon já exibem o cupom do próprio produto nos cards que a
coleta lê. O resultado vai para `raw_payload['cupom']` e é usado pela seleção
(desconto efetivo) e pelo template da mensagem.

Formatos vistos ao vivo:
- ML `.poly-coupons__pill`: "10% OFF com Cupom", "R$ 5 OFF com Cupom",
  "R$ 536,93 com Cupom" (preço final já com o cupom).
- Amazon `s-coupon`: "Você paga R$ 32,31 com o cupom",
  "Cupom de 10% de desconto aplicado", "Economize 10% com o cupom".
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

BRT = timezone(timedelta(hours=-3))
_MONEY = r'R\$\s*([\d.]+(?:,\d{1,2})?)'
_ML_PERCENT_RE = re.compile(r'(\d{1,2})\s*%\s*OFF', re.I)
_ML_AMOUNT_RE = re.compile(_MONEY + r'\s*OFF', re.I)
_ML_FINAL_RE = re.compile(_MONEY + r'\s*com\s+cupom', re.I)
_AMZ_FINAL_RE = re.compile(r'voc[eê]\s+paga\s+' + _MONEY + r'[^.]{0,40}cupom', re.I)
_AMZ_PERCENT_RE = re.compile(r'(?:cupom\s+de\s+(\d{1,2})\s*%|economize\s+(\d{1,2})\s*%[^.]{0,30}cupom)', re.I)
_AMZ_AMOUNT_RE = re.compile(r'(?:cupom\s+de\s+' + _MONEY + r'|economize\s+' + _MONEY + r'[^.]{0,30}cupom)', re.I)
# Teto de sanidade: cupom de card acima disto é leitura errada, não oferta.
MAX_COUPON_PCT = 60


def _money(raw: str) -> float:
    text = raw.strip()
    if ',' in text:
        text = text.replace('.', '').replace(',', '.')
    try:
        return float(text)
    except ValueError:
        return 0.0


def today_brt() -> str:
    return datetime.now(BRT).strftime('%Y-%m-%d')


def build_coupon(
    *,
    source: str,
    kind: str,
    page_price: float,
    original_price: float,
    value: float | None = None,
    final_price: float | None = None,
    code: str = '',
    label: str = '',
) -> dict[str, Any] | None:
    """Normaliza o cupom e calcula o preço final quando ele é exato."""
    if page_price <= 0:
        return None
    if kind == 'amount' and value:
        final_price = page_price - value
    if kind == 'percent':
        if not value or value <= 0 or value > MAX_COUPON_PCT:
            return None
        # Percentual sem limite conhecido: estimativa só para ordenar, nunca
        # publicada como preço.
        estimated = page_price * (1 - value / 100)
    else:
        estimated = final_price
    if final_price is not None:
        if final_price <= 0 or final_price >= page_price or final_price < page_price * (1 - MAX_COUPON_PCT / 100):
            return None
        final_price = round(final_price, 2)
    base = original_price if original_price and original_price > page_price else page_price
    effective = round((1 - (estimated or page_price) / base) * 100, 1) if estimated else None
    return {
        'source': source,
        'kind': kind,
        'value': value,
        'final_price': final_price,
        'code': code,
        'label': label[:120],
        'seen_at': today_brt(),
        'effective_discount_pct': effective,
    }


def parse_ml_coupon_pill(text: str, page_price: float, original_price: float) -> dict[str, Any] | None:
    text = re.sub(r'\s+', ' ', text or '').replace(' , ', ',').replace(' ,', ',').strip()
    if not text or 'cupom' not in text.lower():
        return None
    if match := _ML_PERCENT_RE.search(text):
        return build_coupon(source='ml_card', kind='percent', value=float(match.group(1)),
                            page_price=page_price, original_price=original_price, label=text)
    if match := _ML_AMOUNT_RE.search(text):
        return build_coupon(source='ml_card', kind='amount', value=_money(match.group(1)),
                            page_price=page_price, original_price=original_price, label=text)
    if match := _ML_FINAL_RE.search(text):
        return build_coupon(source='ml_card', kind='final_price', final_price=_money(match.group(1)),
                            page_price=page_price, original_price=original_price, label=text)
    return None


def parse_amazon_coupon(text: str, page_price: float, original_price: float) -> dict[str, Any] | None:
    text = re.sub(r'\s+', ' ', text or '').strip()
    if not text or 'cupom' not in text.lower():
        return None
    if match := _AMZ_FINAL_RE.search(text):
        return build_coupon(source='amazon_card', kind='final_price', final_price=_money(match.group(1)),
                            page_price=page_price, original_price=original_price, label=text)
    if match := _AMZ_PERCENT_RE.search(text):
        value = float(match.group(1) or match.group(2))
        return build_coupon(source='amazon_card', kind='percent', value=value,
                            page_price=page_price, original_price=original_price, label=text)
    if match := _AMZ_AMOUNT_RE.search(text):
        return build_coupon(source='amazon_card', kind='amount', value=_money(match.group(1) or match.group(2)),
                            page_price=page_price, original_price=original_price, label=text)
    return None
