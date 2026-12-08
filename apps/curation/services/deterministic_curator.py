"""Curadoria determinística com IA restrita às legendas (2026-11-03).

Substitui a IA como curadora: quem escolhe o lote é código auditável. A IA só
escreve a frase de destaque de cada item e, como segunda rede de segurança,
pode excluir item adulto, arma, livro, tabaco ou medicamento que escapou do
gate determinístico. A IA nunca recusa por qualidade, e a falha dela não trava
o envio (o template usa a frase de fallback do `message_builder`).

Pipeline:
1. elegibilidade existente (`selector._eligible_offers`), cooldown por anúncio
   (`filter_blocked_recurrence`) e espaçamento por família
   (`filter_saturated_families`);
2. `safety_gate.check_offer_safety` (adulto, arma, livro, tabaco, blacklist);
3. ranking: `quality_score` + sinal de mais vendido + menor preço no histórico;
4. lote diversificado: 1 item por família, teto por categoria, mix de
   marketplace com Mercado Livre liderando;
5. legendas por IA (opcional) e persistência no mesmo CuratedBatch consumido
   pelo `run_bot`/`consumir_fila_whatsapp`.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from apps.curation.models import CuratedBatch, CuratedBatchItem, CurationDecision, CurationRun
from apps.curation.services.blacklist import get_blacklist_terms
from apps.curation.services.hermes_runner import extract_json_payload, sanitize_ai_text
from apps.curation.services.offer_coupon import coupon_line, effective_discount, get_offer_coupon
from apps.curation.services.product_family import offer_family_key
from apps.curation.services.quality_score import quality_score_breakdown
from apps.curation.services.recurrence import filter_blocked_recurrence, filter_saturated_families
from apps.curation.services.safety_gate import check_offer_safety
from apps.curation.services.selector import _eligible_offers, get_selection_config
from apps.curation.services.settings import get_integer_setting, get_json_setting, get_string_setting
from apps.distribution.models import SocialChannel
from apps.offers.models import Offer
from scrapers.category_targets import AMAZON_BLACK_FRIDAY_LABEL
from scrapers.coupon_parsing import today_brt

log = logging.getLogger(__name__)

BATCH_SIZE_SETTING = 'deterministic_batch_size'
MIN_SCORE_SETTING = 'deterministic_min_score'
CATEGORY_CAPS_SETTING = 'deterministic_category_caps'
DEFAULT_CATEGORY_CAPS: dict[str, int] = {'infantil': 1}
DEFAULT_BATCH_SIZE = 6
DEFAULT_MIN_SCORE = 45
POOL_LIMIT = 1500
COUPON_ONLY_LIMIT = 300
COUPON_BONUS_MIN = 3.0
COUPON_BONUS_MAX = 15.0
BLACK_FRIDAY_UNTIL_SETTING = 'amazon_black_friday_until'
DEFAULT_BLACK_FRIDAY_UNTIL = '2026-11-30'
BLACK_FRIDAY_BONUS = 8.0
MAX_PER_FAMILY = 1
# Teto por categoria no lote: com 1/2 o determinístico chegava a 39% de
# infantil, contra ~2% nos grupos concorrentes (moda/beleza dominam lá).
MAX_CATEGORY_SHARE = 1 / 3
# ML lidera por comissão real (ver batch_optimizer.DEFAULT_TARGET_DISTRIBUTION).
TARGET_MIX: dict[str, float] = {
    'mercadolivre': 0.55,
    'amazon': 0.30,
    'shopee': 0.15,
}
BESTSELLER_HIGHLIGHTS = ('mais vendido',)
BESTSELLER_LABELS = ('mais vendidos', 'maiores altas')
HISTORY_LOW_MIN_ENTRIES = 3
HISTORY_LOW_BONUS = 8.0
CAPTION_TIMEOUT_SECONDS = 240
CAPTION_BLOCK_REASONS = {'livro', 'adulto', 'arma', 'tabaco', 'medicamento'}
AUDIT_DIR = Path('runtime/curation/deterministic_runs')
DECISION_SOURCE = CurationDecision.DecisionSource.DETERMINISTIC_COMPLETION


@dataclass
class RankedOffer:
    offer: Offer
    score: float
    quality: float
    popularity: float
    history_bonus: float
    family: str
    category: str
    marketplace: str
    signals: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        offer = self.offer
        return {
            'offer_id': offer.id,
            'title': offer.title,
            'marketplace': self.marketplace,
            'category': self.category,
            'family': self.family,
            'current_price': float(offer.current_price) if offer.current_price is not None else None,
            'original_price': float(offer.original_price) if offer.original_price is not None else None,
            'discount_pct': float(offer.discount_pct) if offer.discount_pct is not None else None,
            'score': round(self.score, 2),
            'quality': round(self.quality, 2),
            'popularity': round(self.popularity, 2),
            'history_bonus': round(self.history_bonus, 2),
            'signals': list(self.signals),
            'coupon': coupon_line(offer),
        }


@dataclass
class PoolResult:
    ranked: list[RankedOffer]
    eligible_count: int
    after_recurrence_count: int
    blocked: list[dict[str, Any]]
    below_score_count: int


@dataclass
class CaptionResult:
    captions: dict[int, str]
    excluded: dict[int, str]
    model_label: str
    error: str = ''


CaptionGenerator = Callable[[list[RankedOffer]], CaptionResult]


def get_batch_size(channel_code: str = '') -> int:
    # Override por canal (ex.: `deterministic_batch_size:telegram_main`): o
    # Telegram roda a cada 30 min e o WhatsApp a cada 90-180 min, então o mesmo
    # tamanho de lote daria volumes diários muito diferentes.
    if channel_code:
        override = get_integer_setting(f'{BATCH_SIZE_SETTING}:{channel_code}', 0)
        if override > 0:
            return override
    return max(1, get_integer_setting(BATCH_SIZE_SETTING, DEFAULT_BATCH_SIZE))


def get_min_score() -> int:
    return get_integer_setting(MIN_SCORE_SETTING, DEFAULT_MIN_SCORE)


def get_category_caps() -> dict[str, int]:
    """Teto absoluto por categoria e lote (Setting JSON, ex.: {"infantil": 1}).

    Infantil ganha o ranking por desconto alto e dominava o lote, enquanto nos
    grupos concorrentes fica perto de 2% das mensagens.
    """
    raw = get_json_setting(CATEGORY_CAPS_SETTING, DEFAULT_CATEGORY_CAPS)
    if not isinstance(raw, dict):
        raw = DEFAULT_CATEGORY_CAPS
    caps: dict[str, int] = {}
    for key, value in raw.items():
        try:
            caps[str(key)] = max(0, int(value))
        except (TypeError, ValueError):
            continue
    return caps


def build_pool(
    channel: SocialChannel,
    *,
    observer_context: dict[str, Any] | None = None,
    market_radar: dict[str, Any] | None = None,
    min_score: float | None = None,
    pool_limit: int = POOL_LIMIT,
) -> PoolResult:
    """Ranqueia as ofertas elegíveis do canal após o gate de segurança."""
    min_score = float(get_min_score() if min_score is None else min_score)
    config = get_selection_config()
    queryset = _eligible_offers(channel, config).select_related('marketplace', 'category')
    eligible = list(queryset[:pool_limit])
    eligible += _coupon_only_offers(channel, config, exclude_ids={offer.id for offer in eligible})
    recent_ok = filter_blocked_recurrence(eligible, channel)
    spaced = filter_saturated_families(recent_ok, channel)

    blacklist_terms = get_blacklist_terms()
    ranked: list[RankedOffer] = []
    blocked: list[dict[str, Any]] = []
    below_score = 0
    for offer in spaced:
        safety = check_offer_safety(offer, blacklist_terms=blacklist_terms)
        if safety.blocked:
            blocked.append({
                'offer_id': offer.id,
                'title': offer.title,
                'marketplace': offer.marketplace.code,
                'reasons': list(safety.reasons),
            })
            continue
        item = rank_offer(offer, observer_context=observer_context, market_radar=market_radar)
        if item.score < min_score:
            below_score += 1
            continue
        ranked.append(item)
    ranked.sort(key=lambda row: (-row.score, -float(row.offer.discount_pct or 0), row.offer.id))
    return PoolResult(
        ranked=ranked,
        eligible_count=len(eligible),
        after_recurrence_count=len(spaced),
        blocked=blocked,
        below_score_count=below_score,
    )


def rank_offer(
    offer: Offer,
    *,
    observer_context: dict[str, Any] | None = None,
    market_radar: dict[str, Any] | None = None,
) -> RankedOffer:
    breakdown = quality_score_breakdown(offer, observer_context=observer_context, market_radar=market_radar)
    quality = float(breakdown.score)
    popularity, signals = _popularity_points(offer)
    history_bonus = 0.0
    if _is_history_low(offer):
        history_bonus = HISTORY_LOW_BONUS
        signals.append('menor_preco_historico')
    coupon_bonus = _coupon_bonus(offer)
    if coupon_bonus:
        signals.append(f'cupom:+{coupon_bonus:.0f}')
    seasonal_bonus = _seasonal_bonus(offer)
    if seasonal_bonus:
        signals.append('black_friday_amazon')
    score = 0.8 * quality + popularity + history_bonus + coupon_bonus + seasonal_bonus
    return RankedOffer(
        offer=offer,
        score=score,
        quality=quality,
        popularity=popularity,
        history_bonus=history_bonus,
        family=offer_family_key(offer) or '',
        category=offer.category.code if offer.category_id else '',
        marketplace=offer.marketplace.code,
        signals=signals,
    )


def _coupon_only_offers(channel: SocialChannel, config, *, exclude_ids: set[int]) -> list[Offer]:
    """Ofertas abaixo do piso de desconto que passam dele com o cupom do dia.

    Os grupos concorrentes vivem disso: anúncio com 10% de página e cupom de
    20% por cima. Sem este caminho elas nunca chegavam à seleção.
    """
    floor = Decimal(config.min_discount_percentage)
    relaxed = dataclasses.replace(config, min_discount_percentage=Decimal('0'))
    candidates = (
        _eligible_offers(channel, relaxed)
        .select_related('marketplace', 'category')
        .filter(discount_pct__lt=floor, raw_payload__cupom__seen_at=today_brt())
        .exclude(id__in=exclude_ids)[:COUPON_ONLY_LIMIT]
    )
    return [offer for offer in candidates if effective_discount(offer) >= floor]


def _seasonal_bonus(offer: Offer) -> float:
    """Preferência para a página de Black Friday da Amazon até a data configurada."""
    payload = offer.raw_payload if isinstance(offer.raw_payload, dict) else {}
    if payload.get('source_label') != AMAZON_BLACK_FRIDAY_LABEL:
        return 0.0
    until = get_string_setting(BLACK_FRIDAY_UNTIL_SETTING, DEFAULT_BLACK_FRIDAY_UNTIL)
    return BLACK_FRIDAY_BONUS if today_brt() <= until else 0.0


def _coupon_bonus(offer: Offer) -> float:
    coupon = get_offer_coupon(offer)
    if coupon is None:
        return 0.0
    extra = float(effective_discount(offer) - Decimal(offer.discount_pct or 0))
    # Cupom sem preço final conhecido ainda vale como sinal (é o que os grupos
    # divulgam); o ganho real de desconto pesa mais.
    return round(min(COUPON_BONUS_MAX, max(COUPON_BONUS_MIN, extra * 0.6)), 1)


def _popularity_points(offer: Offer) -> tuple[float, list[str]]:
    """Sinal de mais vendido por marketplace, em pontos (0-20)."""
    payload = offer.raw_payload if isinstance(offer.raw_payload, dict) else {}
    signals: list[str] = []
    points = 0.0
    marketplace = offer.marketplace.code

    if marketplace == 'shopee':
        sales = _safe_float(payload.get('sales'))
        if sales > 0:
            points += min(20.0, 4.0 * math.log10(sales + 1))
            signals.append(f'vendas_shopee:{int(sales)}')

    review_count = offer.review_count or _safe_float(payload.get('review_count'))
    if review_count and marketplace != 'shopee':
        points += min(15.0, 4.0 * math.log10(float(review_count) + 1))
        signals.append(f'avaliacoes:{int(review_count)}')

    label = str(payload.get('source_label') or '').lower()
    if any(marker in label for marker in BESTSELLER_LABELS):
        points += 6.0
        signals.append('lista_mais_vendidos')

    hub = payload.get('affiliate_hub') if isinstance(payload.get('affiliate_hub'), dict) else {}
    highlight = str(hub.get('highlight') or '').lower()
    if any(marker in highlight for marker in BESTSELLER_HIGHLIGHTS):
        points += 15.0
        signals.append('selo_mais_vendido_ml')

    return min(points, 20.0), signals


def _is_history_low(offer: Offer) -> bool:
    if offer.pk is None or offer.current_price is None:
        return False
    prices = [price for price in offer.price_history.values_list('price', flat=True) if price]
    if len(prices) < HISTORY_LOW_MIN_ENTRIES:
        return False
    return Decimal(offer.current_price) <= min(prices)


def _safe_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def select_batch(
    ranked: list[RankedOffer],
    *,
    batch_size: int,
    exclude_offer_ids: Iterable[int] = (),
    exclude_families: Iterable[str] = (),
) -> list[RankedOffer]:
    """Monta o lote respeitando diversidade e mix de marketplace."""
    excluded_ids = set(exclude_offer_ids)
    excluded_families = {family for family in exclude_families if family}
    category_cap = max(2, math.ceil(batch_size * MAX_CATEGORY_SHARE))
    category_caps = get_category_caps()
    quotas = _quotas(batch_size)

    selected: list[RankedOffer] = []
    families: dict[str, int] = {}
    categories: dict[str, int] = {}
    canonicals: set[str] = set()

    def fits(item: RankedOffer) -> bool:
        if item.offer.id in excluded_ids or any(row.offer.id == item.offer.id for row in selected):
            return False
        if item.family and (item.family in excluded_families or families.get(item.family, 0) >= MAX_PER_FAMILY):
            return False
        if item.category and categories.get(item.category, 0) >= category_caps.get(item.category, category_cap):
            return False
        canonical = (item.offer.produto_canonico_id or '').strip()
        if canonical and canonical in canonicals:
            return False
        return True

    def take(item: RankedOffer) -> None:
        selected.append(item)
        if item.family:
            families[item.family] = families.get(item.family, 0) + 1
        if item.category:
            categories[item.category] = categories.get(item.category, 0) + 1
        canonical = (item.offer.produto_canonico_id or '').strip()
        if canonical:
            canonicals.add(canonical)

    for marketplace, quota in quotas.items():
        taken = 0
        for item in ranked:
            if taken >= quota or len(selected) >= batch_size:
                break
            if item.marketplace == marketplace and fits(item):
                take(item)
                taken += 1
    for item in ranked:
        if len(selected) >= batch_size:
            break
        if fits(item):
            take(item)

    selected.sort(key=lambda row: -row.score)
    return selected


def _quotas(batch_size: int) -> dict[str, int]:
    raw = {marketplace: batch_size * weight for marketplace, weight in TARGET_MIX.items()}
    quotas = {marketplace: int(value) for marketplace, value in raw.items()}
    missing = batch_size - sum(quotas.values())
    for marketplace, _value in sorted(raw.items(), key=lambda item: -(item[1] - int(item[1])))[:missing]:
        quotas[marketplace] += 1
    return quotas


def build_hermes_caption_generator(
    *,
    profile_name: str = 'descontos-bot',
    model: str | None = None,
    provider: str | None = None,
    timeout_seconds: int = CAPTION_TIMEOUT_SECONDS,
    hermes_binary: str = 'hermes',
) -> CaptionGenerator:
    """Gera legendas curtas via Hermes; prompt enxuto (só título/preço/categoria)."""

    def generate(items: list[RankedOffer]) -> CaptionResult:
        label = f'{model or "padrao-do-profile"}@{provider or "profile"}'
        if not items:
            return CaptionResult(captions={}, excluded={}, model_label=label)
        command = [hermes_binary, 'chat', '-Q', '--profile', profile_name]
        if model:
            command += ['-m', model]
        if provider:
            command += ['--provider', provider]
        command += ['-q', build_caption_prompt(items)]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env={**os.environ},
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return CaptionResult(captions={}, excluded={}, model_label=label, error=f'legendas indisponíveis: {exc}')
        if completed.returncode != 0:
            detail = ' '.join(((completed.stderr or '') + ' ' + (completed.stdout or '')).split())[:300]
            return CaptionResult(captions={}, excluded={}, model_label=label, error=f'Hermes falhou ({completed.returncode}): {detail}')
        try:
            payload = extract_json_payload(completed.stdout or '')
        except Exception as exc:  # noqa: BLE001 - qualquer saída inválida vira fallback
            return CaptionResult(captions={}, excluded={}, model_label=label, error=str(exc))
        return parse_caption_payload(payload, items, model_label=label)

    return generate


def build_caption_prompt(items: list[RankedOffer]) -> str:
    rows = [
        {
            'offer_id': item.offer.id,
            'titulo': (item.offer.title or '')[:160],
            'marketplace': item.marketplace,
            'categoria': item.category,
            'preco': float(item.offer.current_price) if item.offer.current_price is not None else None,
        }
        for item in items
    ]
    return (
        'Você escreve legendas para um grupo de ofertas no WhatsApp. Responda SOMENTE JSON puro, '
        'sem markdown, no formato {"items": [{"offer_id": 1, "caption": "...", "block": false, '
        '"block_reason": ""}]}, com exatamente um item por offer_id recebido.\n'
        'caption: 1 frase curta (até 120 caracteres), natural, como uma pessoa real de grupo de ofertas; '
        'diga para quem serve ou em que situação ajuda. Não repita título, preço, percentual, marketplace '
        'nem CTA (já estão no template). Sem emojis, hashtags, markdown ou cara de assistente. '
        'Varie o início das frases entre os itens.\n'
        'block=true SOMENTE se o produto for livro/ebook, conteúdo adulto/sexual, arma (inclusive '
        'réplica ou brinquedo realista), tabaco/vape ou medicamento; nesse caso block_reason deve ser '
        'livro, adulto, arma, tabaco ou medicamento. Não bloqueie por qualidade, preço, marca ou falta '
        'de avaliações.\n'
        f'Itens: {json.dumps(rows, ensure_ascii=False)}'
    )


def parse_caption_payload(payload: dict[str, Any], items: list[RankedOffer], *, model_label: str) -> CaptionResult:
    expected = {item.offer.id for item in items}
    captions: dict[int, str] = {}
    excluded: dict[int, str] = {}
    for row in payload.get('items') or []:
        if not isinstance(row, dict):
            continue
        try:
            offer_id = int(row.get('offer_id'))
        except (TypeError, ValueError):
            continue
        if offer_id not in expected:
            continue
        reason = str(row.get('block_reason') or '').strip().lower()
        if row.get('block') is True and reason in CAPTION_BLOCK_REASONS:
            excluded[offer_id] = reason
            continue
        caption = sanitize_ai_text(str(row.get('caption') or ''))[:160]
        if caption:
            captions[offer_id] = caption
    return CaptionResult(captions=captions, excluded=excluded, model_label=model_label)


def prepare_deterministic_batch(
    *,
    channel: SocialChannel,
    mode: str = CurationRun.Mode.HOMOLOG,
    batch_size: int | None = None,
    caption_generator: CaptionGenerator | None = None,
    observer_context: dict[str, Any] | None = None,
    market_radar: dict[str, Any] | None = None,
    audit_dir: Path | str | None = None,
) -> tuple[CurationRun, CuratedBatch | None]:
    """Seleciona e persiste um lote READY para o canal."""
    batch_size = batch_size or get_batch_size(channel.code)
    pool = build_pool(channel, observer_context=observer_context, market_radar=market_radar)
    selected = select_batch(pool.ranked, batch_size=batch_size)

    captions = CaptionResult(captions={}, excluded={}, model_label='template')
    if caption_generator is not None and selected:
        captions = caption_generator(selected)
        if captions.error:
            log.warning('deterministic_curation.captions_failed canal=%s erro=%s', channel.code, captions.error)
        if captions.excluded:
            # Reabre as vagas dos itens excluídos pela rede de segurança da IA.
            kept = [item for item in selected if item.offer.id not in captions.excluded]
            refill = select_batch(
                pool.ranked,
                batch_size=batch_size,
                exclude_offer_ids=[*captions.excluded, *(item.offer.id for item in kept)],
                exclude_families=[item.family for item in kept],
            )[: batch_size - len(kept)]
            selected = sorted([*kept, *refill], key=lambda row: -row.score)

    summary = {
        'engine': 'deterministic',
        'eligible_count': pool.eligible_count,
        'after_recurrence_count': pool.after_recurrence_count,
        'blocked_count': len(pool.blocked),
        'blocked_by_reason': _count_reasons(pool.blocked),
        'below_score_count': pool.below_score_count,
        'ranked_count': len(pool.ranked),
        'caption_model': captions.model_label,
        'caption_error': captions.error,
        'ai_excluded': {str(key): value for key, value in captions.excluded.items()},
    }
    with transaction.atomic():
        run = CurationRun.objects.create(
            channel=channel,
            status=CurationRun.Status.RUNNING,
            mode=mode,
            profile_name='deterministico',
            model_provider='deterministico',
            model_name=f'legendas:{captions.model_label}'[:160],
            candidate_count=len(pool.ranked),
            target_distribution_json=TARGET_MIX,
            baseline_summary_json=summary,
            schema_version='det-1.0',
        )
        for offer_id, reason in captions.excluded.items():
            offer = next(item.offer for item in pool.ranked if item.offer.id == offer_id)
            CurationDecision.objects.create(
                run=run,
                offer=offer,
                decision_source=DECISION_SOURCE,
                marketplace_code=offer.marketplace.code,
                ai_classification=CurationDecision.Classification.IMPROPER,
                decision_reason=f'Excluída pela rede de segurança da IA: {reason}.',
                risk_flags_json=[f'ia_bloqueio:{reason}'],
                title_original=offer.title[:500],
                is_selected_for_batch=False,
            )
        if not selected:
            run.status = CurationRun.Status.FAILED
            run.error_message = (
                f'Nenhuma oferta passou nos filtros determinísticos (ranqueadas={len(pool.ranked)}, '
                f'bloqueadas={len(pool.blocked)}, abaixo_do_score={pool.below_score_count}).'
            )
            run.save(update_fields=['status', 'error_message', 'updated_at'])
            _write_audit(audit_dir, run, pool, selected, captions)
            return run, None

        batch = CuratedBatch.objects.create(
            run=run,
            channel=channel,
            status=CuratedBatch.Status.READY,
            batch_size=len(selected),
            target_distribution_json=TARGET_MIX,
            actual_distribution_json=_distribution(selected),
            expires_at=timezone.now() + timezone.timedelta(hours=36),
        )
        for position, item in enumerate(selected, start=1):
            caption = captions.captions.get(item.offer.id, '')
            decision = CurationDecision.objects.create(
                run=run,
                offer=item.offer,
                decision_source=DECISION_SOURCE,
                marketplace_code=item.marketplace,
                baseline_score=Decimal(str(round(item.quality, 2))),
                ai_score=Decimal(str(round(item.score, 2))),
                ai_classification=CurationDecision.Classification.APPROVED,
                decision_reason=_reason_text(item),
                risk_flags_json=[],
                title_original=item.offer.title[:500],
                caption_rewritten=caption,
                raw_ai_json=item.as_dict(),
                is_selected_for_batch=True,
            )
            CuratedBatchItem.objects.create(
                batch=batch,
                decision=decision,
                offer=item.offer,
                position=position,
                final_title=item.offer.title[:500],
                final_caption_whatsapp=caption,
                final_caption_telegram=caption,
                final_image_url=item.offer.image_url or '',
            )
        run.status = CurationRun.Status.COMPLETED
        run.selected_count = len(selected)
        run.deterministic_selected_count = len(selected)
        run.actual_distribution_json = _distribution(selected)
        run.save(update_fields=[
            'status', 'selected_count', 'deterministic_selected_count', 'actual_distribution_json', 'updated_at',
        ])
    run.output_json_path = str(_write_audit(audit_dir, run, pool, selected, captions))
    run.save(update_fields=['output_json_path', 'updated_at'])
    return run, batch


def _reason_text(item: RankedOffer) -> str:
    parts = [f'score {item.score:.1f} (qualidade {item.quality:.1f}, popularidade {item.popularity:.1f})']
    if item.signals:
        parts.append('sinais: ' + ', '.join(item.signals))
    return '; '.join(parts)


def _distribution(items: list[RankedOffer]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item.marketplace] = counts.get(item.marketplace, 0) + 1
    return counts


def _count_reasons(blocked: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in blocked:
        for reason in row['reasons']:
            key = reason.split(':', 1)[0]
            counts[key] = counts.get(key, 0) + 1
    return counts


def _write_audit(audit_dir, run, pool: PoolResult, selected: list[RankedOffer], captions: CaptionResult) -> Path:
    directory = Path(audit_dir) if audit_dir is not None else AUDIT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        'run_id': run.id,
        'generated_at': timezone.now().isoformat(),
        'summary': run.baseline_summary_json,
        'selected': [
            {**item.as_dict(), 'caption': captions.captions.get(item.offer.id, '')}
            for item in selected
        ],
        'top_ranked': [item.as_dict() for item in pool.ranked[:60]],
        'blocked': pool.blocked,
    }
    path = directory / f'deterministic-run-{run.id}.json'
    path.write_text(json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2), encoding='utf-8')
    return path
