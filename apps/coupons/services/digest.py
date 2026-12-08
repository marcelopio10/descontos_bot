"""Post "Cupons do dia" (2026-11-04).

Junta duas fontes, sem IA:
- central de cupons do Mercado Livre (sessão de afiliado): cupons de campanha
  que o cliente ativa na própria conta;
- códigos do dia vistos em 3 ou mais grupos concorrentes (consensus.py).

Cada cupom vira um `CouponCandidate` com hash por dia; um cupom já enviado hoje
não se repete nos posts seguintes. Sem pelo menos `MIN_NEW_ITEMS` novidades, o
post do horário é pulado.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import textwrap
from dataclasses import dataclass
from decimal import Decimal
from html import escape

from django.db import transaction
from django.utils import timezone

from apps.coupons.models import CouponCandidate, CouponDelivery, CouponRun
from apps.coupons.services.consensus import ConsensusCode, collect_consensus_codes
from apps.coupons.services.ml_coupon_center import COUPON_CENTER_URL, GROUPING_LABELS, CenterCoupon, fetch_center_coupons
from apps.distribution.models import SocialChannel
from apps.distribution.services.execution_window import get_silence_error_message, is_distribution_silenced
from apps.marketplaces.models import Marketplace

log = logging.getLogger(__name__)

MIN_NEW_ITEMS = 2
_GENERIC_SCOPE_RE = re.compile(r'(?i)moda|fashion|casa|beleza|perfume|esporte|eletr|inform|m[oó]veis|decor|cozinha|tech|mercado|supermercado')
MAX_AMAZON_ITEMS = 3
CHANNEL_CODES = ('whatsapp_principal', 'telegram_main')
SEPARATOR = '············'
MARKETPLACE_NAMES = {'mercadolivre': 'Mercado Livre', 'amazon': 'Amazon', 'shopee': 'Shopee'}


@dataclass
class DigestItem:
    marketplace: str
    key: str              # campaignId ou código
    code: str             # vazio para cupom de ativação na conta
    headline: str         # "15% OFF em Fashion" / benefício do código
    details: str          # "compra mínima R$ 79 · limite R$ 60 · vence hoje"
    min_purchase: Decimal | None
    cap: Decimal | None
    source: str           # ml_coupon_center | consensus
    evidence: str

    def candidate_hash(self, day: str) -> str:
        return hashlib.sha256(f'{self.marketplace}|{self.key}|{day}'.encode()).hexdigest()


def _brl(value: Decimal) -> str:
    return f'R$ {value:,.0f}'.replace(',', '.')


def center_items(coupons: list[CenterCoupon]) -> list[DigestItem]:
    items = []
    for coupon in coupons:
        details = []
        if coupon.min_purchase:
            details.append(f'compra mínima {_brl(coupon.min_purchase)}')
        if coupon.cap and coupon.percent:
            details.append(f'limite {_brl(coupon.cap)}')
        if coupon.expires_today:
            details.append('vence hoje')
        headline = coupon.title.strip()
        label = GROUPING_LABELS.get(coupon.grouping)
        if label and label.lower() not in headline.lower() and headline.upper().endswith('OFF'):
            headline = f'{headline} em {label}'
        if coupon.sample_items and not _GENERIC_SCOPE_RE.search(headline):
            # Cupom de marca ("30% OFF em Kenvue") precisa de um exemplo para o
            # leitor saber do que se trata.
            details.append(f'ex.: {textwrap.shorten(coupon.sample_items[0], width=40, placeholder="...")}')
        items.append(DigestItem(
            marketplace='mercadolivre', key=f'campanha:{coupon.campaign_id}', code='',
            headline=headline, details=' · '.join(details), min_purchase=coupon.min_purchase,
            cap=coupon.cap, source='ml_coupon_center',
            evidence=f'{coupon.subtitle}; exemplos: {", ".join(coupon.sample_items)}'[:500],
        ))
    return items


def consensus_items(codes: list[ConsensusCode]) -> list[DigestItem]:
    return [
        DigestItem(
            marketplace=row.marketplace, key=f'codigo:{row.code}', code=row.code,
            headline=row.benefit or 'produtos selecionados', details='', min_purchase=None, cap=None,
            source='consensus', evidence=f'visto em {row.groups} grupos, {row.messages} mensagens hoje',
        )
        for row in codes
    ]


def _already_sent_today(candidate_hash: str) -> bool:
    return CouponDelivery.objects.filter(candidate__candidate_hash=candidate_hash, status='sent').exists()


# Vagas por (marketplace, fonte): códigos do dia e cupons da central dividem o post.
SLOT_LIMITS = {
    ('mercadolivre', 'consensus'): 4,
    ('mercadolivre', 'ml_coupon_center'): 3,
    ('amazon', 'consensus'): MAX_AMAZON_ITEMS,
    ('shopee', 'consensus'): 2,
}


def select_new_items(items: list[DigestItem], day: str) -> list[DigestItem]:
    # Marketplace desativado no painel (ex.: Shopee, 2026-11-09) não entra no post.
    active_marketplaces = set(Marketplace.objects.filter(is_active=True).values_list('code', flat=True))
    selected: list[DigestItem] = []
    used: dict[tuple[str, str], int] = {}
    for item in items:
        if item.marketplace not in active_marketplaces:
            continue
        slot = (item.marketplace, item.source)
        if used.get(slot, 0) >= SLOT_LIMITS.get(slot, 0):
            continue
        if _already_sent_today(item.candidate_hash(day)):
            continue
        selected.append(item)
        used[slot] = used.get(slot, 0) + 1
    return selected


def marketplace_link(marketplace: str) -> str:
    if marketplace == 'amazon':
        tag = os.environ.get('AMAZON_AFFILIATE_TAG') or os.environ.get('AMAZON_ASSOCIATE_TAG', '')
        return f'https://www.amazon.com.br/?tag={tag}' if tag else 'https://www.amazon.com.br/'
    if marketplace == 'shopee':
        return 'https://shopee.com.br/'
    # O gerador de links de afiliado do ML recusa a página de cupons (HTTP 400,
    # "URL Invalid"): o link vai sem rastreio.
    return COUPON_CENTER_URL


def _item_line(item: DigestItem, *, html: bool) -> str:
    def bold(text: str) -> str:
        return f'<b>{escape(text)}</b>' if html else f'*{text}*'

    safe = escape if html else (lambda text: text)
    if item.code:
        benefit = f' · {safe(item.headline)}' if item.headline else ''
        return f'• Código {bold(item.code)}{benefit}'
    details = f' · {safe(item.details)}' if item.details else ''
    return f'• {bold(item.headline)}{details}'


def build_digest_message(items: list[DigestItem], *, html: bool = False) -> str:
    def bold(text: str) -> str:
        return f'<b>{escape(text)}</b>' if html else f'*{text}*'

    blocks = [f'🎟️ {bold("CUPONS DO DIA")}']
    for marketplace in ('mercadolivre', 'amazon', 'shopee'):
        rows = [item for item in items if item.marketplace == marketplace]
        if not rows:
            continue
        has_center = any(not item.code for item in rows)
        hint = 'ative na sua conta' if has_center else 'use o código no carrinho'
        if has_center and any(item.code for item in rows):
            hint = 'ative na sua conta; códigos vão no carrinho'
        lines = [f'{bold(MARKETPLACE_NAMES[marketplace])} ({hint})']
        lines += [_item_line(item, html=html) for item in rows]
        lines.append(f'👉 {marketplace_link(marketplace)}')
        blocks.append('\n'.join(lines))
    blocks.append('⚠️ Cupons podem esgotar antes do prazo e cada produto aceita só um.')
    footer = '🤖 @descontosbotlgm' if html else '🤖 @descontos.bot'
    return '\n\n'.join(blocks) + f'\n{SEPARATOR}\n{footer}'


def _send(channel: SocialChannel, items: list[DigestItem]) -> tuple[str, str, str]:
    """Devolve (status, id externo, erro)."""
    from apps.distribution.services.telegram_client import TelegramClient
    from apps.distribution.services.whatsapp_client import WhatsAppClient

    try:
        if channel.channel_type == 'telegram_channel':
            result = TelegramClient().send_message(
                chat_id=channel.target, text_html=build_digest_message(items, html=True),
                disable_web_page_preview=True,
            )
        else:
            client = WhatsAppClient()
            if not client.get_status().connected:
                return 'failed', '', 'WhatsApp não conectado'
            result = client.send_message(channel.target, build_digest_message(items), '')
    except Exception as exc:  # noqa: BLE001 - registra e segue para o próximo canal
        return 'failed', '', f'{type(exc).__name__}: {exc}'[:2000]
    if result.success:
        return 'sent', result.message_id or '', ''
    return 'failed', result.message_id or '', (result.error_message or 'falha no envio')[:2000]


def run_digest(*, dry_run: bool = False, scraper=None) -> dict:
    now = timezone.localtime()
    day = now.date().isoformat()
    report: dict = {'slot': now.strftime('%Y-%m-%d %H:%M'), 'dry_run': dry_run}
    if not dry_run and is_distribution_silenced():
        report['skipped'] = get_silence_error_message()
        return report

    center, center_error = fetch_center_coupons(scraper)
    codes = collect_consensus_codes()
    items = consensus_items(codes) + center_items(center)
    # Códigos do dia primeiro (são o que os grupos estão empurrando agora),
    # depois a central por pontuação; o limite por marketplace corta o resto.
    selected = select_new_items(items, day)
    report.update({
        'center_coupons': len(center), 'center_error': center_error,
        'consensus_codes': len(codes), 'selected': len(selected),
        'message': build_digest_message(selected) if selected else '',
    })
    if len(selected) < MIN_NEW_ITEMS:
        report['skipped'] = f'menos de {MIN_NEW_ITEMS} cupons novos neste horário'
        return report
    if dry_run:
        return report

    run, _ = CouponRun.objects.get_or_create(
        run_key=f'digest-{now.strftime("%Y-%m-%d-%H%M")}',
        defaults={'started_at': timezone.now(), 'status': 'running'},
    )
    with transaction.atomic():
        candidates = []
        for item in selected:
            link = marketplace_link(item.marketplace)
            candidate, _ = CouponCandidate.objects.get_or_create(
                run=run, candidate_hash=item.candidate_hash(day),
                defaults={
                    'marketplace': item.marketplace,
                    'activation_code': item.code,
                    'activation_method': 'código no carrinho' if item.code else 'ativar na conta',
                    'benefit': f'{item.headline} {item.details}'.strip()[:500],
                    'minimum_purchase': item.min_purchase,
                    'maximum_discount': item.cap,
                    'source_url': link, 'destination_url': link, 'campaign_url': link,
                    'evidence': item.evidence, 'source_confidence': item.source,
                    'validation_status': 'valid',
                },
            )
            candidates.append(candidate)
    deliveries = []
    for channel in SocialChannel.objects.filter(is_enabled=True, code__in=CHANNEL_CODES):
        status, external_id, error = _send(channel, selected)
        message = build_digest_message(selected, html=channel.channel_type == 'telegram_channel')
        for candidate in candidates:
            CouponDelivery.objects.update_or_create(
                candidate=candidate, channel=channel,
                defaults={
                    'message': message, 'status': status, 'external_message_id': external_id,
                    'error_message': error, 'published_url': marketplace_link(candidate.marketplace),
                    'affiliate_used': candidate.marketplace == 'amazon',
                    'sent_at': timezone.now() if status == 'sent' else None,
                },
            )
        deliveries.append({'channel': channel.code, 'status': status, 'error': error})
        log.info('coupon_digest canal=%s status=%s itens=%d', channel.code, status, len(selected))
    run.status = 'completed' if any(row['status'] == 'sent' for row in deliveries) else 'failed'
    run.finished_at = timezone.now()
    run.candidates_found = len(items)
    run.save(update_fields=['status', 'finished_at', 'candidates_found', 'updated_at'])
    report['deliveries'] = deliveries
    return report
