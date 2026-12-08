"""Cupom da oferta para seleção e mensagem (2026-11-04).

O cupom vive em `Offer.raw_payload['cupom']`, gravado pela coleta (card do
marketplace) ou pelo radar (código divulgado por grupo concorrente). Só vale no
dia em que foi visto: cupom do Mercado Livre e da Amazon é de campanha e esgota.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from scrapers.coupon_parsing import today_brt

SOURCES = {'ml_card', 'amazon_card', 'competitor'}
KINDS = {'percent', 'amount', 'final_price', 'code'}


@dataclass(frozen=True)
class OfferCoupon:
    source: str
    kind: str
    value: Decimal | None
    final_price: Decimal | None
    code: str
    effective_discount_pct: Decimal | None


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ''):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number > 0 else None


def get_offer_coupon(offer) -> OfferCoupon | None:
    payload = offer.raw_payload if isinstance(getattr(offer, 'raw_payload', None), dict) else {}
    raw = payload.get('cupom')
    if not isinstance(raw, dict):
        return None
    if raw.get('seen_at') != today_brt():
        return None
    source, kind = raw.get('source'), raw.get('kind')
    if source not in SOURCES or kind not in KINDS:
        return None
    final_price = _decimal(raw.get('final_price'))
    if final_price is not None and offer.current_price and final_price >= Decimal(offer.current_price):
        final_price = None
    code = str(raw.get('code') or '').strip().upper()[:30]
    if kind == 'code' and not code:
        return None
    return OfferCoupon(
        source=source,
        kind=kind,
        value=_decimal(raw.get('value')),
        final_price=final_price,
        code=code,
        effective_discount_pct=_decimal(raw.get('effective_discount_pct')),
    )


def _brl(value: Decimal) -> str:
    text = f'{value:,.2f}'
    return 'R$ ' + text.replace(',', '_').replace('.', ',').replace('_', '.')


def coupon_line(offer, *, html: bool = False) -> str:
    """Linha do cupom, sem quebra final. Vazia quando não há cupom do dia.

    Fica antes do bloco De/Por de propósito: o republicador compara o último
    preço da mensagem (`delivery._last_message_price`) e ele precisa continuar
    sendo o preço de página.
    """
    coupon = get_offer_coupon(offer)
    if coupon is None:
        return ''

    def bold(text: str) -> str:
        return f'<b>{text}</b>' if html else f'*{text}*'

    final = f' e sai por {bold(_brl(coupon.final_price))}' if coupon.final_price else ''
    if coupon.code:
        return f'🎟️ Use o cupom {bold(coupon.code)}{final} (cupom do dia, pode esgotar)'
    if coupon.kind == 'percent' and coupon.value:
        return f'🎟️ {bold(f"+{coupon.value:.0f}% OFF com cupom")} na página do produto (ative antes de pagar)'
    if coupon.kind == 'amount' and coupon.value:
        return f'🎟️ {bold(f"+{_brl(coupon.value)} OFF com cupom")} na página{final}'
    if coupon.final_price:
        return f'🎟️ Ative o cupom na página do produto{final}'
    return ''


def effective_discount(offer) -> Decimal:
    """Desconto que o cliente consegue com o cupom do dia (ou o de página)."""
    page = Decimal(offer.discount_pct or 0)
    coupon = get_offer_coupon(offer)
    if coupon and coupon.effective_discount_pct and coupon.effective_discount_pct > page:
        return coupon.effective_discount_pct
    return page
