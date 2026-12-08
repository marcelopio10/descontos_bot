"""Central de cupons do Mercado Livre lida com a sessão de afiliado (2026-11-04).

`https://www.mercadolivre.com.br/cupons` só abre logado (sem sessão redireciona
para o login). A página traz no HTML o JSON `landingData` com os cupons ativos da
conta agrupados por categoria: título ("15% OFF em Fashion"), compra mínima,
limite, validade e o tipo de ativação. São cupons de campanha que qualquer
cliente ativa na própria conta com um clique ("EU_QUERO"); os códigos internos
(`code`) são tokens cifrados da conta e nunca são publicados.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

log = logging.getLogger(__name__)

COUPON_CENTER_URL = 'https://www.mercadolivre.com.br/cupons'

# Agrupamentos da central e peso editorial (mix alinhado aos grupos
# concorrentes: moda, beleza e esporte na frente; infantil e veículos fora).
GROUPING_WEIGHTS: dict[str, float] = {
    'fa_vertical': 3.0,   # Moda e acessórios
    'bh_vertical': 3.0,   # Beleza e cuidado pessoal
    'as_vertical': 2.5,   # Esportes e fitness
    'hi_vertical': 2.0,   # Casa, móveis e decoração
    'ce_vertical': 2.0,   # Eletrônicos, áudio e vídeo
    'cpg_vertical': 1.5,  # Alimentos e bebidas
    'percentage': 1.0,
    'price': 1.0,
}
GROUPING_LABELS: dict[str, str] = {
    'fa_vertical': 'Moda',
    'bh_vertical': 'Beleza',
    'as_vertical': 'Esportes',
    'hi_vertical': 'Casa',
    'ce_vertical': 'Eletrônicos',
    'cpg_vertical': 'Mercado',
}
# Cupom pessoal (seguidor de loja) ou fora do público do canal.
_SKIP_TITLE_RE = re.compile(
    r'(?i)seguidor|maquininha|livro|kindle|ve[ií]culo|autopart|moto|pneu|internacional|\bcn\b'
)
_PERCENT_RE = re.compile(r'(\d{1,2})\s*%')
MAX_MIN_PURCHASE = Decimal('600')
_AMOUNT_RE = re.compile(r'R\$\s*([\d.]+)')


@dataclass
class CenterCoupon:
    campaign_id: str
    title: str
    subtitle: str
    min_purchase: Decimal | None
    cap: Decimal | None
    expiration_text: str
    grouping: str
    percent: int | None = None
    amount: Decimal | None = None
    sample_items: list[str] = field(default_factory=list)

    @property
    def expires_today(self) -> bool:
        return 'hoje' in self.expiration_text.lower()

    @property
    def equivalent_percent(self) -> float:
        """Desconto efetivo na compra mínima (R$ 30 em R$ 119 ≈ 25%)."""
        if self.percent:
            return float(self.percent)
        if self.amount and self.min_purchase:
            return min(60.0, float(self.amount) / float(self.min_purchase) * 100)
        return float(self.amount or 0) / 5

    @property
    def score(self) -> float:
        weight = GROUPING_WEIGHTS.get(self.grouping, 0.5)
        bonus = 3.0 if self.expires_today else 0.0
        return self.equivalent_percent * weight + bonus


def _money(text: str | None) -> Decimal | None:
    if not text:
        return None
    match = _AMOUNT_RE.search(text)
    if not match:
        return None
    try:
        return Decimal(match.group(1).replace('.', ''))
    except Exception:  # noqa: BLE001 - texto livre da página
        return None


def extract_landing_data(html: str) -> dict:
    position = html.find('"landingData"')
    if position < 0:
        return {}
    start = html.find('{', position)
    try:
        data, _ = json.JSONDecoder().raw_decode(html[start:])
    except (ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_center_coupons(landing: dict, *, now: datetime | None = None) -> list[CenterCoupon]:
    now = now or datetime.now(dt_timezone.utc)
    coupons: dict[str, CenterCoupon] = {}
    for grouping in landing.get('groupings') or []:
        key = str(grouping.get('key') or '')
        if key not in GROUPING_WEIGHTS:
            continue
        for raw in grouping.get('coupons') or []:
            if not isinstance(raw, dict) or raw.get('isNewFollowerCoupon'):
                continue
            title = str((raw.get('title') or {}).get('text') or '').strip()
            campaign = str(raw.get('campaignId') or '').strip()
            if not title or not campaign or _SKIP_TITLE_RE.search(title):
                continue
            future = raw.get('futureCouponInfo') or {}
            start = future.get('start_date') if isinstance(future, dict) else None
            if start:
                try:
                    if datetime.fromisoformat(str(start).replace('Z', '+00:00')) > now:
                        continue
                except ValueError:
                    continue
            amount_block = raw.get('amount') or {}
            percent_match = _PERCENT_RE.search(title)
            coupon = CenterCoupon(
                campaign_id=campaign,
                title=title,
                subtitle=str((raw.get('initialSubtitle') or {}).get('text') or '').strip(),
                min_purchase=_money(amount_block.get('minAmount')),
                cap=_money(amount_block.get('capAmount')),
                expiration_text=str((raw.get('expirationDate') or {}).get('text') or '').strip(),
                grouping=key,
                percent=int(percent_match.group(1)) if percent_match else None,
                amount=None if percent_match else _money(title),
                sample_items=[str(item.get('altText') or '')[:80] for item in (raw.get('items') or [])[:3]],
            )
            if not coupon.percent and not coupon.amount:
                continue
            # Compra mínima alta não serve ao público do grupo (a mediana dos
            # cupons divulgados pelos concorrentes é R$ 119).
            if coupon.min_purchase and coupon.min_purchase > MAX_MIN_PURCHASE:
                continue
            # O mesmo cupom aparece em vários agrupamentos: fica o de maior peso.
            current = coupons.get(campaign)
            if current is None or GROUPING_WEIGHTS[key] > GROUPING_WEIGHTS.get(current.grouping, 0):
                coupons[campaign] = coupon
    return sorted(coupons.values(), key=lambda row: -row.score)


def fetch_center_coupons(scraper=None) -> tuple[list[CenterCoupon], str]:
    """Lê a central com a sessão do scraper do ML. Devolve (cupons, erro)."""
    if scraper is None:
        from scrapers import mercado_livre

        scraper = mercado_livre.build_from_env()
    try:
        html = scraper.get_html(COUPON_CENTER_URL)
    except Exception as exc:  # noqa: BLE001 - a central é fonte opcional
        log.warning('ml_coupon_center_falha erro=%s', type(exc).__name__)
        return [], f'falha ao abrir a central: {type(exc).__name__}'
    if not html or 'landingData' not in html:
        return [], 'central de cupons sem dados (sessão do ML expirada?)'
    coupons = parse_center_coupons(extract_landing_data(html))
    log.info('ml_coupon_center cupons=%d', len(coupons))
    return coupons, ''
