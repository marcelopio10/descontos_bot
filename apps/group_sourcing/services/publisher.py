"""Publica no grupo os melhores candidatos do dia, dentro da cadência.

Ordem por execução: janela de silêncio → estratégia ativa → cadência (por
execução, hora, dia e intervalo mínimo) → candidatos pendentes por score →
recorrência → preço reverificado se a verificação envelheceu → link de
afiliado validado → envio pelo mesmo caminho de entrega do resto do bot
(`deliver_offer_to_channel`: mesma reserva idempotente, rate limiter, `Delivery`).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urljoin, urlparse

from django.conf import settings
from django.utils import timezone

from apps.analytics.services.alertas import enviar_alerta_operador
from apps.curation.services.message_builder import build_offer_message, get_final_url
from apps.distribution.models import Delivery, SocialChannel
from apps.distribution.services.delivery import (
    SessaoIndisponivelError,
    _last_message_price,
    deliver_offer_to_channel,
    get_whatsapp_session_status,
)
from apps.distribution.services.execution_window import is_distribution_silenced
from apps.group_sourcing.models import GroupOfferCandidate
from apps.group_sourcing.services.config import GroupCadence, GroupFilters
from apps.group_sourcing.services.resolver import (
    _Scrapers,
    payload_to_link_fields,
    verify_amazon_asin,
    verify_mercadolivre,
    verify_shopee,
)
from apps.group_sourcing.services import jacotei
from apps.group_sourcing.services.config import get_jacotei_config
from apps.group_sourcing.services.selection import _filter_reason, today_brt
from apps.market_intel.models import ObservedOfferLink

log = logging.getLogger(__name__)


@dataclass
class PublishReport:
    sent: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    deferred: list[dict] = field(default_factory=list)
    preview: list[dict] = field(default_factory=list)
    stop_reason: str = ''


def cadence_room(channel: SocialChannel, cadence: GroupCadence) -> tuple[int, str]:
    """Quantos envios cabem agora e, se zero, por quê."""
    now = timezone.now()
    published = GroupOfferCandidate.objects.filter(status=GroupOfferCandidate.Status.PUBLISHED)
    today = published.filter(day=today_brt()).count()
    last_hour = published.filter(published_at__gte=now - timedelta(hours=1)).count()
    last = published.order_by('-published_at').values_list('published_at', flat=True).first()
    if cadence.max_per_day and today >= cadence.max_per_day:
        return 0, f'teto diário atingido ({today}/{cadence.max_per_day})'
    if cadence.max_per_hour and last_hour >= cadence.max_per_hour:
        return 0, f'teto por hora atingido ({last_hour}/{cadence.max_per_hour})'
    if last and cadence.min_gap_minutes and now - last < timedelta(minutes=cadence.min_gap_minutes):
        return 0, f'intervalo mínimo de {cadence.min_gap_minutes} min desde o último envio'
    room = cadence.max_per_run
    if cadence.max_per_hour:
        room = min(room, cadence.max_per_hour - last_hour)
    if cadence.max_per_day:
        room = min(room, cadence.max_per_day - today)
    return max(0, room), ''


def recurrence_decision(candidate: GroupOfferCandidate, channel: SocialChannel, filters: GroupFilters) -> tuple[bool, str]:
    """Pode publicar este anúncio de novo? (vale para entregas das duas estratégias)."""
    offer = candidate.offer
    family_today = GroupOfferCandidate.objects.filter(
        day=candidate.day, status=GroupOfferCandidate.Status.PUBLISHED, family_key=candidate.family_key,
    ).exclude(family_key='').count()
    if candidate.family_key and family_today >= filters.family_daily_cap:
        return False, f'família "{candidate.family_key}" já saiu {family_today}x hoje'

    delivery = Delivery.objects.filter(offer=offer, social_channel=channel).first() if offer else None
    if delivery is None or delivery.delivery_status != Delivery.DeliveryStatus.SENT or not delivery.sent_at:
        return True, ''
    age = timezone.now() - delivery.sent_at
    if age < timedelta(hours=filters.republish_min_hours):
        return False, f'já publicado há {int(age.total_seconds() // 3600)}h'
    previous_price = _last_message_price(delivery.message)
    current = candidate.verified_price
    if previous_price and current and previous_price > 0:
        drop = (previous_price - current) / previous_price * 100
        if drop >= filters.republish_min_drop_pct:
            return True, f'republicação: queda de {drop:.0f}% desde o último envio'
    window = timedelta(days=filters.republish_return_after_days)
    seen_recently = GroupOfferCandidate.objects.filter(
        marketplace_code=candidate.marketplace_code,
        item_key=candidate.item_key,
        day__lt=candidate.day,
        day__gte=candidate.day - window,
    ).exists()
    if age >= window and not seen_recently:
        return True, f'republicação: voltou aos grupos depois de {filters.republish_return_after_days}+ dias'
    return False, 'já publicado (sem queda relevante nem retorno após expiração)'


def reverify(candidate: GroupOfferCandidate, scrapers: _Scrapers) -> str:
    """Abre de novo a fonte e atualiza o preço. Retorna motivo de falha ou ''."""
    link = (
        ObservedOfferLink.objects
        .filter(marketplace_code=candidate.marketplace_code, external_item_id=candidate.item_key,
                status=ObservedOfferLink.Status.RESOLVED)
        .order_by('-resolved_at')
        .first()
    )
    if link is None:
        return 'sem link resolvido para reverificar'
    if candidate.marketplace_code == 'amazon':
        payload, failure = verify_amazon_asin(candidate.item_key, scrapers.amazon)
    elif candidate.marketplace_code == 'shopee':
        payload, failure = verify_shopee(candidate.item_key)
    else:
        payload, failure = verify_mercadolivre(link.source_url, scrapers.ml)
    if not payload or str(payload.get('id')) != candidate.item_key:
        return failure or 'reverificação devolveu outro anúncio'
    for name, value in payload_to_link_fields(payload).items():
        setattr(link, name, value)
    link.save()
    candidate.verified_price = link.current_price
    candidate.original_price = link.original_price
    candidate.discount_pct = max(Decimal(link.discount_pct or 0), Decimal(str((candidate.coupon_json or {}).get('effective_discount_pct') or 0)))
    candidate.verified_at = link.resolved_at
    if candidate.offer_id:
        offer = candidate.offer
        offer.current_price = link.current_price
        offer.original_price = link.original_price
        offer.discount_pct = link.discount_pct
        offer.price_collected_at = link.resolved_at
        offer.last_seen_at = link.resolved_at
        offer.save(update_fields=['current_price', 'original_price', 'discount_pct', 'price_collected_at', 'last_seen_at', 'updated_at'])
    return ''


_live_site_slugs: set[str] | None = None


def _site_slugs() -> set[str]:
    global _live_site_slugs
    if _live_site_slugs is None:
        url = settings.PUBLIC_SITE_BASE_URL.rstrip('/') + '/offers.json'
        request = urllib.request.Request(url, headers={'User-Agent': 'descontos.bot-validator', 'Cache-Control': 'no-cache'})
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)
        offers = data.get('offers', data) if isinstance(data, dict) else data
        _live_site_slugs = {str(item.get('slug')) for item in offers if isinstance(item, dict)}
    return _live_site_slugs


def validate_affiliate(candidate: GroupOfferCandidate, channel: SocialChannel, scrapers: _Scrapers) -> tuple[bool, str, bool]:
    """(válido, descrição, adiar). Valida o destino real do link que vai na mensagem."""
    offer = candidate.offer
    link = offer.affiliate_link
    if offer.marketplace.code == 'mercadolivre':
        host = urlparse(link).netloc.lower()
        if 'meli.la' not in host:
            # Link resolvido enquanto a sessão de afiliado estava expirada: gera de novo.
            try:
                regenerated = scrapers.ml._gerar_link_afiliado_oficial(offer.product_url) or ''
            except Exception:
                regenerated = ''
            if 'meli.la' not in regenerated:
                return False, f'sem link de afiliado do ML (sessão de afiliado expirada?; link seria {host or "vazio"})', True
            offer.affiliate_url = regenerated
            offer.save(update_fields=['affiliate_url', 'updated_at'])
            link = offer.affiliate_link
            host = urlparse(link).netloc.lower()
        tag = os.environ.get('ML_AFFILIATE_TAG', '').strip()
        try:
            from scrapers.base import build_impersonated_session

            response = build_impersonated_session('chrome124').get(link, timeout=15, allow_redirects=False)
            location = response.headers.get('location') or response.headers.get('Location') or ''
        except Exception as exc:
            return False, f'meli.la não respondeu: {type(exc).__name__}', True
        if response.status_code not in (301, 302, 303, 307, 308) or 'mercadolivre.com' not in location:
            return False, f'meli.la não redirecionou ao Mercado Livre (HTTP {response.status_code})', True
        if tag and f'/social/{tag}' not in location and f'matt_word={tag}' not in location:
            return False, 'meli.la não leva à vitrine do nosso afiliado', False
        # Destino final: a vitrine do afiliado precisa abrir com o anúncio em destaque.
        target = scrapers.ml.scrape_social_card(link, min_discount=0)
        if not target or str(target.get('id')) != candidate.item_key:
            return False, 'vitrine do meli.la não destacou o anúncio esperado', True
        return True, f'meli.la → vitrine {tag or "afiliado"} com o anúncio {candidate.item_key}', False
    if offer.marketplace.code == 'amazon':
        tag = offer.marketplace.affiliate_tag or settings.AMAZON_AFFILIATE_TAG
        if f'tag={tag}' not in link or f'/dp/{offer.asin}' not in link:
            return False, 'link Amazon sem tag de afiliado ou sem ASIN', False
        try:
            published = offer.slug in _site_slugs()
        except Exception as exc:
            return False, f'offers.json do site indisponível: {type(exc).__name__}', True
        if not published:
            return False, 'oferta ainda não está no offers.json do site (ponte /r)', True
        return True, 'tag Amazon presente e ponte /r publicada', False
    if offer.marketplace.code == 'shopee':
        return validate_shopee(candidate, channel, scrapers)
    return False, f'marketplace sem validação: {offer.marketplace.code}', False


def validate_shopee(candidate: GroupOfferCandidate, channel: SocialChannel, scrapers: _Scrapers) -> tuple[bool, str, bool]:
    """Gera o link de afiliado com subIds do canal e confere que leva ao produto."""
    from apps.group_sourcing.services import shopee

    offer = candidate.offer
    item_id, shop_id = candidate.item_key.split(':', 1)
    try:
        if 'subid' not in (offer.affiliate_url_override or '').lower() and not (offer.raw_payload or {}).get('_shopee_channel_link'):
            link = shopee.channel_short_link(candidate.item_key, channel.code, offer.id)
            raw = dict(offer.raw_payload or {})
            raw['_shopee_channel_link'] = link
            offer.raw_payload = raw
            offer.affiliate_url = link
            offer.save(update_fields=['raw_payload', 'affiliate_url', 'updated_at'])
    except Exception as exc:
        return False, f'Shopee não gerou o link de afiliado: {type(exc).__name__}', True
    link = offer.affiliate_link
    current = link
    try:
        for _ in range(6):
            response = scrapers.http.get(current, timeout=15, allow_redirects=False)
            location = response.headers.get('location') or response.headers.get('Location')
            if not location:
                break
            current = urljoin(current, location)
            if item_id in current and shop_id in current:
                return True, f'link Shopee de afiliado leva ao produto {item_id}', False
    except Exception as exc:
        return False, f'link Shopee não respondeu: {type(exc).__name__}', True
    return False, 'link Shopee não levou ao produto esperado', False


def apply_jacotei(candidate: GroupOfferCandidate) -> str:
    """Consulta (ou reaproveita) o JáCotei. Retorna motivo de bloqueio ou ''."""
    config = get_jacotei_config()
    if not config.get('enabled', True):
        return ''
    history = dict(candidate.history_json or {})
    result = history.get('jacotei') or {}
    if result.get('status') in (None, 'pending', 'quota', 'error'):
        result = jacotei.cached_result(candidate.marketplace_code, candidate.item_key, int(config['cache_hours'])) \
            or jacotei.lookup(candidate.title, candidate.verified_price, config)
    if result.get('status') == 'matched':
        result['verdict'] = jacotei.verdict(candidate.verified_price, result)
    history['jacotei'] = result
    candidate.history_json = history
    internal = (candidate.history_limitation or '').split('; JáCotei')[0].split('JáCotei')[0].rstrip('; ')
    note = jacotei.limitation_text(result)
    candidate.history_limitation = '; '.join(part for part in (internal, note) if part)[:300]
    if result.get('verdict') == 'above_max90' and config.get('block_above_max90d', True):
        return f'acima do maior preço de 90 dias no JáCotei (R$ {candidate.verified_price} > R$ {result.get("max90")})'
    return ''


def publish(channel: SocialChannel, filters: GroupFilters, cadence: GroupCadence, *, send: bool, limit: int | None = None) -> PublishReport:
    global _live_site_slugs
    _live_site_slugs = None
    report = PublishReport()
    if send and is_distribution_silenced():
        report.stop_reason = 'janela de silêncio 23:00-08:00'
        return report

    room, why = cadence_room(channel, cadence)
    if limit is not None:
        room = min(room, limit) if send else limit
    if not send and room == 0:
        room = limit or cadence.max_per_run or 1
    if room <= 0:
        report.stop_reason = why or 'sem espaço na cadência'
        return report

    if send:
        try:
            status = get_whatsapp_session_status()
        except Exception as exc:
            report.stop_reason = f'sessão do WhatsApp indisponível: {exc}'
            return report
        if not status.connected:
            report.stop_reason = 'sessão do WhatsApp não conectada'
            return report

    max_age = timedelta(minutes=filters.verified_max_age_minutes)
    scrapers = _Scrapers()
    needs_site_publish = False
    pending = list(
        GroupOfferCandidate.objects
        .select_related('offer', 'offer__marketplace')
        .filter(day=today_brt(), status__in=[GroupOfferCandidate.Status.PENDING, GroupOfferCandidate.Status.DEFERRED], offer__isnull=False)
        .order_by('-score', '-last_seen_at')[:40]
    )
    for candidate in pending:
        if len(report.sent) + len(report.preview) >= room:
            break
        info = {'candidate': candidate.id, 'item': f'{candidate.marketplace_code}:{candidate.item_key}', 'title': candidate.title[:80]}

        allowed, note = recurrence_decision(candidate, channel, filters)
        if not allowed:
            _set_status(candidate, GroupOfferCandidate.Status.SKIPPED, note, send)
            report.skipped.append({**info, 'reason': note})
            continue

        if candidate.verified_at is None or timezone.now() - candidate.verified_at > max_age:
            failure = reverify(candidate, scrapers)
            if failure:
                _set_status(candidate, GroupOfferCandidate.Status.FILTERED, f'reverificação: {failure}'[:300], send)
                report.skipped.append({**info, 'reason': f'reverificação: {failure}'})
                continue
            candidate.save()

        from apps.group_sourcing.services.selection import Aggregate

        agg = Aggregate(candidate.marketplace_code, candidate.item_key, latest=None,
                        sources=set(candidate.source_names), announced_price=candidate.announced_price,
                        announced_with_coupon=candidate.announced_with_coupon)
        reason = _filter_reason(filters, agg, candidate.verified_price, Decimal(candidate.discount_pct or 0),
                                Decimal(candidate.score), candidate.category_code)
        if reason:
            _set_status(candidate, GroupOfferCandidate.Status.FILTERED, reason, send)
            report.skipped.append({**info, 'reason': reason})
            continue

        blocked = apply_jacotei(candidate)
        if blocked:
            _set_status(candidate, GroupOfferCandidate.Status.FILTERED, blocked, send, save_all=True)
            report.skipped.append({**info, 'reason': blocked})
            continue

        valid, validation, defer = validate_affiliate(candidate, channel, scrapers)
        candidate.affiliate_url = candidate.offer.affiliate_link[:1500]
        candidate.affiliate_validated = valid
        candidate.affiliate_validation = validation[:300]
        if not valid:
            if defer:
                needs_site_publish = needs_site_publish or 'offers.json' in validation
                _set_status(candidate, GroupOfferCandidate.Status.DEFERRED, validation, send, save_all=True)
                report.deferred.append({**info, 'reason': validation})
            else:
                _set_status(candidate, GroupOfferCandidate.Status.FAILED, validation, send, save_all=True)
                report.skipped.append({**info, 'reason': validation})
            continue

        message = build_offer_message(candidate.offer, channel)
        entry = {
            **info,
            'score': str(candidate.score),
            'sources': candidate.source_count,
            'verified_price': str(candidate.verified_price),
            'announced_price': str(candidate.announced_price) if candidate.announced_price else None,
            'final_url': get_final_url(candidate.offer, channel),
            'affiliate_url': candidate.affiliate_url,
            'validation': validation,
            'history_limitation': candidate.history_limitation,
            'jacotei': (candidate.history_json or {}).get('jacotei'),
            'message': message,
            'republish_note': note,
        }
        if not send:
            candidate.save()
            report.preview.append(entry)
            continue

        if note.startswith('republicação'):
            # A reserva de envio só republica com queda de 10%; aqui a regra é a
            # da estratégia (Setting), então liberamos a reserva explicitamente.
            Delivery.objects.filter(offer=candidate.offer, social_channel=channel).update(
                delivery_status=Delivery.DeliveryStatus.SKIPPED,
                error_message=f'Reentrada pela estratégia de grupos: {note}'[:500],
            )
        try:
            result = deliver_offer_to_channel(offer=candidate.offer, channel=channel)
        except SessaoIndisponivelError as exc:
            candidate.status = GroupOfferCandidate.Status.DEFERRED
            candidate.status_reason = f'sessão do WhatsApp caiu: {exc}'[:300]
            candidate.save()
            enviar_alerta_operador(
                f'Estratégia de grupos: sessão do WhatsApp caiu no envio (candidato #{candidate.id}). Motivo: {exc}',
                categoria='whatsapp_sessao_indisponivel',
            )
            report.stop_reason = f'sessão caiu: {exc}'
            break
        candidate.delivery = result.delivery
        if result.sent:
            now = timezone.now()
            candidate.status = GroupOfferCandidate.Status.PUBLISHED
            candidate.status_reason = note or 'publicada'
            candidate.published_at = result.delivery.sent_at or now
            if candidate.first_seen_at:
                candidate.latency_seconds = max(0, int((candidate.published_at - candidate.first_seen_at).total_seconds()))
            report.sent.append({**entry, 'delivery': result.delivery.id})
        else:
            candidate.status = GroupOfferCandidate.Status.SKIPPED
            candidate.status_reason = (result.delivery.error_message or 'entrega recusada pela reserva')[:300]
            report.skipped.append({**info, 'reason': candidate.status_reason})
        candidate.save()

    if needs_site_publish:
        _publish_site()
    return report


def _set_status(candidate, status, reason, persist: bool, save_all: bool = False) -> None:
    candidate.status = status
    candidate.status_reason = (reason or '')[:300]
    if persist or save_all:
        candidate.save()


def _publish_site() -> None:
    """Publica o offers.json para a ponte /r da Amazon; o envio fica para a próxima execução."""
    try:
        from apps.orchestration.services.offer_publication import publish_offers_after_capture

        result = publish_offers_after_capture()
        log.info('group_publisher.site_publish resultado=%s', {k: result.get(k) for k in ('changed', 'committed', 'pushed', 'error')})
    except Exception as exc:
        log.warning('group_publisher.site_publish_falhou %s', exc)
