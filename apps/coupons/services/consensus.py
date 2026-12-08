"""Códigos de cupom do dia divulgados em vários grupos concorrentes (2026-11-04).

O Mercado Livre e a Amazon distribuem códigos de campanha (MODA3010,
LOJAS2910, OUTLETPRIME...) que aparecem em 3 ou mais grupos em ~30 minutos. O
código em si é público; o que publicamos é o código e o benefício, nunca o
texto, o link ou o nome do grupo de origem.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from django.db.models import Q
from django.utils import timezone

from apps.market_intel.models import ObservedWhatsAppMessage
from apps.market_intel.services.competitor_radar import GENERIC_COUPON_WORDS, excluded_group_names

SUPPORTED_MARKETPLACES = ('mercadolivre', 'amazon', 'shopee')
MIN_GROUPS = 3
# Códigos de categorias fora do público do canal (veículos, livros).
_OFF_TOPIC_RE = re.compile(r'AUTO|MOTO|PNEU|LIVRO')
_CODE_RE = re.compile(r'^[A-Z0-9]{4,25}$')
# Listas de cupons trazem vários códigos; o parser do observer guarda só o
# primeiro. Aqui todos contam. O código precisa estar em maiúsculas no texto.
_CODE_IN_TEXT_RE = re.compile(r'(?i:cupom|c[oó]digo)\s*:?\s*[*_]?\s*([A-Z0-9]{4,25})(?![a-z0-9])')
_BENEFIT_RE = re.compile(
    r'(?i)((?:\d{1,2}\s*%|R\$\s?\d[\d.,]*)\s*(?:OFF|de desconto)'
    r'(?:[^\n]{0,70}?(?:acima de|compras? acima de|m[ií]nim[ao] de)\s*R\$\s?\d[\d.,]*)?'
    r'(?:[^\n]{0,30}?limite de\s*R\$\s?\d[\d.,]*)?)'
)


@dataclass
class ConsensusCode:
    code: str
    marketplace: str
    groups: int
    messages: int
    benefit: str
    first_seen_hour: int


def _clean(text: str) -> str:
    text = re.sub(r'[*_~`]', '', text)
    text = re.sub(r'\s+', ' ', text).strip(' ,.;:-')
    return text[:90]


def _benefit_near_code(text: str, code: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if code not in line.upper():
            continue
        # Nas listas o benefício vem na linha anterior; em posts de produto, na mesma.
        for candidate in (line, lines[index - 1] if index else '', lines[index - 2] if index > 1 else ''):
            match = _BENEFIT_RE.search(candidate)
            if match:
                return _clean(match.group(1))
    return ''


def _best_benefit(found: Counter) -> str:
    """Prefere o benefício completo das listas (com mínimo/limite) ao de post de produto."""
    if not found:
        return ''
    ranked = sorted(found.items(), key=lambda kv: (-(('acima' in kv[0].lower()) + ('limite' in kv[0].lower())), -kv[1]))
    return ranked[0][0]


def collect_consensus_codes(*, min_groups: int = MIN_GROUPS, day_start=None, day_end=None) -> list[ConsensusCode]:
    start = day_start or timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    excluded = excluded_group_names()
    rows = (
        ObservedWhatsAppMessage.objects
        .select_related('group')
        .filter(sent_at__gte=start, parsed_marketplace__in=SUPPORTED_MARKETPLACES)
        .filter(**({'sent_at__lt': day_end} if day_end else {}))
        .filter(Q(parsed_coupon__gt='') | Q(text__icontains='cupom'))
        .exclude(group__name__in=excluded)
        .order_by('sent_at')
    )
    groups: dict[tuple[str, str], set[int]] = defaultdict(set)
    counts: Counter = Counter()
    first: dict[tuple[str, str], int] = {}
    benefits: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for message in rows:
        text = message.text or ''
        found = {message.parsed_coupon.strip().upper(), *_CODE_IN_TEXT_RE.findall(text)}
        for code in found:
            if code in GENERIC_COUPON_WORDS or not _CODE_RE.match(code) or code.isdigit() or _OFF_TOPIC_RE.search(code):
                continue
            key = (code, message.parsed_marketplace)
            groups[key].add(message.group_id)
            counts[key] += 1
            first.setdefault(key, timezone.localtime(message.sent_at).hour)
            benefit = _benefit_near_code(text, code)
            if benefit:
                benefits[key][benefit] += 1
    result = [
        ConsensusCode(
            code=code,
            marketplace=marketplace,
            groups=len(group_ids),
            messages=counts[(code, marketplace)],
            benefit=_best_benefit(benefits[(code, marketplace)]),
            first_seen_hour=first[(code, marketplace)],
        )
        for (code, marketplace), group_ids in groups.items()
        if len(group_ids) >= min_groups
    ]
    return sorted(result, key=lambda row: (-row.groups, -row.messages))
