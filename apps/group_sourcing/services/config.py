"""Configuração da estratégia de grupos, lida do banco a cada execução.

Tudo aqui é Setting (`panel_setting`) para que filtro, cadência e a própria
estratégia ativa mudem sem deploy e sem reiniciar processo.

Chave da troca de estratégia: `offer_strategy`.
- `catalog` (padrão): rotina atual — scraping próprio + curadoria determinística
  publicando no grupo do WhatsApp pelo `run_bot`.
- `groups`: o `run_bot` continua coletando (pool do Telegram e retorno rápido),
  mas não prepara nem envia lote ao grupo principal; quem publica é
  `run_group_strategy`.
Só uma das duas publica no grupo principal por vez.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from apps.curation.services.settings import get_json_setting, get_string_setting

STRATEGY_SETTING = 'offer_strategy'
STRATEGY_CATALOG = 'catalog'
STRATEGY_GROUPS = 'groups'
VALID_STRATEGIES = (STRATEGY_CATALOG, STRATEGY_GROUPS)

FILTERS_SETTING = 'groups_filters'
CADENCE_SETTING = 'groups_cadence'
TELEGRAM_CHANNELS_SETTING = 'groups_telegram_channels'
EVOLUTION_SOURCE_SETTING = 'groups_evolution_source'

# Canal que a estratégia de grupos alimenta (grupo "descontos.bot").
GROUPS_CHANNEL_CODE = 'whatsapp_principal'

DEFAULT_FILTERS = {
    # Lojas aceitas. Shopee liberada só para ofertas dos grupos (dono, 08/12);
    # a coleta própria da Shopee continua desligada.
    'marketplaces': ['mercadolivre', 'amazon', 'shopee'],
    # Vazio = todas. Códigos do classificador (ex.: "infantil", "suplemento").
    'categories_allow': [],
    'categories_block': [],
    'min_price': 10,
    'max_price': 2500,
    # Qualidade: desconto de página mínimo (o cupom do dia conta, se houver).
    'min_discount_pct': 10,
    # Quantos grupos/canais distintos divulgaram o mesmo anúncio.
    'min_sources': 1,
    'min_score': 25,
    # Preço verificado acima do anunciado em mais que isto = oferta acabou ou
    # depende de condição que não reproduzimos (Programe e Poupe, cupom pessoal).
    'max_price_divergence_pct': 15,
    # Janela de mensagens consideradas (o preço é sempre reverificado agora).
    'lookback_hours': 24,
    # Frescor máximo da verificação de preço antes de publicar.
    'verified_max_age_minutes': 180,
    # Recorrência: mesma família de produto no máximo N vezes por dia.
    'family_daily_cap': 2,
    # Republicação do mesmo anúncio: só com queda relevante ou retorno após
    # expiração (sumiu dos grupos por N dias e voltou).
    'republish_min_drop_pct': 10,
    'republish_min_hours': 12,
    'republish_return_after_days': 3,
}

JACOTEI_SETTING = 'groups_jacotei'
DEFAULT_JACOTEI = {
    'enabled': True,
    # Créditos da chave Firecrawl por dia (plano gratuito: 1.000/mês, dividido
    # com a validação de cupons). Acabou a cota: segue no Firecrawl sem chave.
    'daily_key_credits': 60,
    'use_keyless_fallback': True,
    # Preço acima do maior preço dos últimos 90 dias no JáCotei = não compensa.
    'block_above_max90d': True,
    'cache_hours': 24,
    'min_match_score': 0.6,
}

DEFAULT_CADENCE = {
    # Lote por envio: de min_per_run a max_per_run ofertas (dono, 08/12: 2 a 5).
    # Com menos de min_per_run prontas, nada sai e elas esperam o próximo envio.
    'max_per_run': 5,
    'min_per_run': 2,
    'max_per_hour': 6,
    'max_per_day': 90,
    'min_gap_minutes': 6,
    'max_resolutions_per_run': 8,
    # Proporção entre lojas nos envios (dono, 08/12: a mesma da rotina catalog,
    # 3 Amazon para 5 ML). Loja fora do mapa (ou com peso 0) só completa o lote
    # quando as do mapa não têm candidato pronto. A conta usa as últimas
    # `mix_window` publicações do dia mais o lote em montagem.
    'marketplace_mix': {'amazon': 3, 'mercadolivre': 5},
    'mix_window': 8,
    # Guarda de fonte seca: sem nenhuma publicação por N minutos dentro da
    # janela aberta, alerta o operador e (se auto_fallback) volta ao catalog
    # para o grupo não ficar mudo. A volta para groups é manual.
    'dry_fallback_minutes': 120,
    'auto_fallback': True,
}


@dataclass(frozen=True)
class GroupFilters:
    marketplaces: tuple[str, ...]
    categories_allow: tuple[str, ...]
    categories_block: tuple[str, ...]
    min_price: Decimal
    max_price: Decimal
    min_discount_pct: Decimal
    min_sources: int
    min_score: Decimal
    max_price_divergence_pct: Decimal
    lookback_hours: int
    verified_max_age_minutes: int
    family_daily_cap: int
    republish_min_drop_pct: Decimal
    republish_min_hours: int
    republish_return_after_days: int
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GroupCadence:
    max_per_run: int
    max_per_hour: int
    max_per_day: int
    min_gap_minutes: int
    max_resolutions_per_run: int
    dry_fallback_minutes: int
    auto_fallback: bool
    min_per_run: int = 1
    marketplace_mix: dict = field(default_factory=dict)
    mix_window: int = 8
    raw: dict = field(default_factory=dict)


def get_active_strategy() -> str:
    value = get_string_setting(STRATEGY_SETTING, STRATEGY_CATALOG).strip().lower()
    return value if value in VALID_STRATEGIES else STRATEGY_CATALOG


def groups_strategy_active() -> bool:
    return get_active_strategy() == STRATEGY_GROUPS


def _merged(setting_key: str, defaults: dict) -> dict:
    configured = get_json_setting(setting_key, {})
    merged = dict(defaults)
    if isinstance(configured, dict):
        merged.update({key: value for key, value in configured.items() if key in defaults})
    return merged


def get_filters() -> GroupFilters:
    raw = _merged(FILTERS_SETTING, DEFAULT_FILTERS)
    return GroupFilters(
        marketplaces=tuple(str(code) for code in raw['marketplaces']),
        categories_allow=tuple(str(code) for code in raw['categories_allow']),
        categories_block=tuple(str(code) for code in raw['categories_block']),
        min_price=Decimal(str(raw['min_price'])),
        max_price=Decimal(str(raw['max_price'])),
        min_discount_pct=Decimal(str(raw['min_discount_pct'])),
        min_sources=max(1, int(raw['min_sources'])),
        min_score=Decimal(str(raw['min_score'])),
        max_price_divergence_pct=Decimal(str(raw['max_price_divergence_pct'])),
        lookback_hours=max(1, int(raw['lookback_hours'])),
        verified_max_age_minutes=max(5, int(raw['verified_max_age_minutes'])),
        family_daily_cap=max(1, int(raw['family_daily_cap'])),
        republish_min_drop_pct=Decimal(str(raw['republish_min_drop_pct'])),
        republish_min_hours=max(1, int(raw['republish_min_hours'])),
        republish_return_after_days=max(1, int(raw['republish_return_after_days'])),
        raw=raw,
    )


def get_cadence() -> GroupCadence:
    raw = _merged(CADENCE_SETTING, DEFAULT_CADENCE)
    max_per_run = max(0, int(raw['max_per_run']))
    return GroupCadence(
        max_per_run=max_per_run,
        max_per_hour=max(0, int(raw['max_per_hour'])),
        max_per_day=max(0, int(raw['max_per_day'])),
        min_gap_minutes=max(0, int(raw['min_gap_minutes'])),
        max_resolutions_per_run=max(0, int(raw['max_resolutions_per_run'])),
        dry_fallback_minutes=max(30, int(raw['dry_fallback_minutes'])),
        auto_fallback=bool(raw['auto_fallback']),
        min_per_run=min(max(1, int(raw['min_per_run'])), max(1, max_per_run)),
        marketplace_mix=_mix_weights(raw['marketplace_mix']),
        mix_window=max(0, int(raw['mix_window'])),
        raw=raw,
    )


def _mix_weights(value) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    weights = {}
    for code, weight in value.items():
        try:
            weights[str(code)] = max(0, int(weight))
        except (TypeError, ValueError):
            continue
    return {code: weight for code, weight in weights.items() if weight > 0}


def get_telegram_channels() -> list[str]:
    configured = get_json_setting(TELEGRAM_CHANNELS_SETTING, [])
    if not isinstance(configured, list):
        return []
    channels = []
    for name in configured:
        cleaned = str(name).strip().lstrip('@').split('/')[-1]
        if cleaned and cleaned not in channels:
            channels.append(cleaned)
    return channels


def get_evolution_source() -> dict:
    """Fonte opcional em tempo real: instância Evolution sempre conectada que
    participa dos grupos (número dedicado). Vazio = desligada.

    Formato: {"instance": "<nome>", "group_jids": ["...@g.us", ...]}.
    Sem `group_jids`, usa os grupos de `WA_OBSERVER_GROUP_JIDS`.
    """
    configured = get_json_setting(EVOLUTION_SOURCE_SETTING, {})
    return configured if isinstance(configured, dict) and configured.get('instance') else {}


def get_jacotei_config() -> dict:
    return _merged(JACOTEI_SETTING, DEFAULT_JACOTEI)
