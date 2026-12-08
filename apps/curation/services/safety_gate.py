"""Gate determinístico de segurança da curadoria (2026-11-03).

Bloqueia, antes de qualquer ranking, as classes que o dono não aceita no
canal: conteúdo adulto, armas, livros, tabaco/vape e tudo que já está na
blacklist operacional (`apps.curation.services.blacklist`).

Diferente de `apply_blacklist_exclusion` (substring via SQL), aqui o casamento
é por palavra inteira sobre o título sem acentos: "arma" não bloqueia
"armário", "Armani" ou "Armaf". Exceções explícitas cobrem usos domésticos de
termos ambíguos (pistola de cola quente, pistola de água).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from apps.curation.services.blacklist import get_blacklist_terms, is_blacklisted
from apps.curation.services.book_detection import detect_book_offer
from apps.offers.models import Offer

# Termos ambíguos ficaram de fora de propósito: "sexo" (chá revelação), "nude"
# (cor de maquiagem), "fio dental" (higiene), "strip" (fita de LED).
ADULT_TERMS: tuple[str, ...] = (
    'sex shop', 'sexshop', 'sexy shop', 'sexual', 'sexuais', 'erotico', 'erotica',
    'erotismo', 'sensual', 'fetiche', 'bdsm', 'vibrador', 'vibradores', 'dildo', 'consolo',
    'plug anal', 'anal', 'masturbador', 'masturbacao', 'lubrificante intimo',
    'gel lubrificante', 'gel intimo', 'excitante', 'pompoarismo', 'kama sutra',
    'kamasutra', 'preservativo', 'preservativos', 'camisinha', 'camisinhas', 'conteudo adulto',
    'brinquedo adulto', 'produto adulto', '18+', '+18', 'nudez', 'striptease',
    'cinta liga', 'lingerie', 'lingeries', 'calcinha', 'calcinhas', 'sutia', 'sutias', 'baby doll sensual',
    'fantasia sensual', 'algema', 'algemas', 'chicote',
)

WEAPON_TERMS: tuple[str, ...] = (
    'arma', 'armas', 'arma de fogo', 'arma de pressao', 'arma de brinquedo', 'simulacro',
    'revolver', 'espingarda', 'carabina', 'rifle', 'fuzil', 'metralhadora', 'municao',
    'municoes', 'cartucho de caca', 'chumbinho', 'airsoft', 'airgun', 'paintball',
    'soco ingles', 'faca tatica', 'canivete tatico', 'punhal', 'adaga', 'katana', 'machete',
    'facao', 'besta', 'balestra', 'taser', 'arma de choque', 'maquina de choque',
    'spray de pimenta', 'gas de pimenta', 'cassetete', 'tonfa', 'coldre', 'mira holografica',
    'mira telescopica', 'luneta para rifle', 'silenciador',
)

# Bloqueios editoriais herdados da política da curadoria IA (EDITORIAL_POLICY).
EDITORIAL_TERMS: tuple[str, ...] = (
    'walkie talkie', 'radio comunicador', 'camera de seguranca', 'camera seguranca',
)

# "pistola" só bloqueia quando não é ferramenta/brinquedo de água doméstico.
_PISTOLA_RE = re.compile(
    r'\bpistolas?\b(?!\s+(?:de\s+|para\s+|p/\s*)?'
    r'(?:agua|cola|silicone|pintura|solda|ar\s+quente|calor|massage|massageadora|'
    r'lavadora|alta\s+pressao|limpeza|espuma|bolhas|sabao|pulverizadora|graxa|pregos?|'
    r'grampos?|rebites?|termica|vedacao))'
)

TOBACCO_TERMS: tuple[str, ...] = (
    'vape', 'vapes', 'pod descartavel', 'cigarro eletronico', 'cigarro', 'cigarros', 'narguile',
    'essencia para narguile', 'rosh', 'tabaco', 'fumo de rolo', 'dichavador', 'piteira',
    'charuto', 'cachimbo', 'cannabis', 'maconha', 'canabidiol',
)

MEDICINE_TERMS: tuple[str, ...] = (
    'medicamento', 'remedio', 'antibiotico', 'anabolizante', 'esteroide', 'sibutramina',
    'emagrecedor', 'tadalafila', 'sildenafila', 'viagra',
)

CATEGORY_TERMS: dict[str, tuple[str, ...]] = {
    'adulto': ADULT_TERMS,
    'arma': WEAPON_TERMS,
    'tabaco': TOBACCO_TERMS,
    'medicamento': MEDICINE_TERMS,
    'editorial': EDITORIAL_TERMS,
}

# Livro físico na Amazon tem ASIN igual ao ISBN-10 (9 dígitos + dígito/X).
_ISBN10_ASIN_RE = re.compile(r'^\d{9}[\dX]$')
# Padrões de capa/formato que só aparecem em títulos de livro.
_BOOK_TITLE_RE = re.compile(
    r'\b(?:capa\s+(?:comum|dura|flexivel|brochura)|brochura|ebook|e-book|edicao\s+kindle|'
    r'livro\s+de\s+bolso|audiobook|audiolivro|isbn|'
    # Página de Black Friday da Amazon (2026-11-05): livros sem ISBN no ASIN
    # e sem "Título: subtítulo" passavam ("Bíblia Sagrada NAA de Estudo",
    # "Box Premium - Machado de Assis").
    r'biblias?|box\s+premium|obras\s+completas)\b'
)
# Livro na busca genérica da Amazon chega sem metadado nem ISBN (ASIN B0...):
# o formato "Título: subtítulo" sem nenhum número é típico de livro. Produto com
# esse formato quase sempre traz número (medida, quantidade, voltagem) ou um
# substantivo de produto, que libera o título.
_SPONSORED_PREFIX_RE = re.compile(r'^anuncio patrocinado\s+')
_BOOK_SUBTITLE_RE = re.compile(r'^[^:]{3,90}:\s+\S')
_PRODUCT_NOUN_RE = re.compile(
    r'\b(?:kit|bolsa|mochila|brinquedo|jogo|figura|boneca|boneco|carrinho|caminhao|conjunto|'
    r'cores?|tamanhos?|pista|action|pelucia|camiseta|camisa|vestido|tenis|sapato|sandalia|'
    r'perfume|creme|shampoo|panela|copo|garrafa|caneca|fone|cabo|carregador|capa\s+para|'
    r'capinha|pecas|unidades|canga|toalha|lencol|tapete|cortina|almofada|luminaria|relogio)\b'
)


@dataclass(frozen=True)
class SafetyResult:
    blocked: bool
    reasons: tuple[str, ...]

    @property
    def reason_text(self) -> str:
        return ', '.join(self.reasons)


def normalize_text(value: str | None) -> str:
    from apps.curation.services.blacklist import _strip_accents

    text = _strip_accents(str(value or '')).lower()
    text = re.sub(r'[\-_/|]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def _compile_terms(terms: Iterable[str]) -> re.Pattern[str]:
    parts = []
    for term in terms:
        normalized = normalize_text(term)
        if not normalized:
            continue
        escaped = r'\s+'.join(re.escape(token) for token in normalized.split())
        parts.append(escaped)
    # (?<!\w) / (?!\w) em vez de \b para aceitar termos que começam com '+'.
    return re.compile(r'(?<!\w)(?:' + '|'.join(parts) + r')(?!\w)')


_CATEGORY_PATTERNS: dict[str, re.Pattern[str]] = {
    category: _compile_terms(terms) for category, terms in CATEGORY_TERMS.items()
}


def check_offer_safety(offer: Offer, *, blacklist_terms: tuple[str, ...] | None = None) -> SafetyResult:
    """Retorna se a oferta deve ser bloqueada e por quê (sem expor o título)."""
    title = normalize_text(f'{offer.title or ""} {offer.normalized_title or ""}')
    reasons: list[str] = []

    for category, pattern in _CATEGORY_PATTERNS.items():
        match = pattern.search(title)
        if match:
            reasons.append(f'{category}:{match.group(0)}')
    if _PISTOLA_RE.search(title):
        reasons.append('arma:pistola')

    if _is_book(offer, title):
        reasons.append('livro')

    terms = blacklist_terms if blacklist_terms is not None else get_blacklist_terms()
    if is_blacklisted(offer, terms):
        reasons.append('blacklist')

    return SafetyResult(blocked=bool(reasons), reasons=tuple(reasons))


def _is_book(offer: Offer, normalized_title: str) -> bool:
    if detect_book_offer(offer).is_book:
        return True
    if _BOOK_TITLE_RE.search(normalized_title):
        return True
    asin = (getattr(offer, 'asin', '') or '').strip().upper()
    marketplace_code = offer.marketplace.code if getattr(offer, 'marketplace_id', None) else ''
    external_id = (offer.external_id or '').strip().upper()
    if marketplace_code == 'amazon' and (
        _ISBN10_ASIN_RE.match(asin) or _ISBN10_ASIN_RE.match(external_id)
    ):
        return True
    if marketplace_code == 'amazon':
        # normalize_text troca '-' por espaço; o ':' do subtítulo é preservado.
        raw_title = _SPONSORED_PREFIX_RE.sub('', normalize_text(offer.title))
        if (
            _BOOK_SUBTITLE_RE.match(raw_title)
            and not re.search(r'\d', raw_title)
            and not _PRODUCT_NOUN_RE.search(raw_title)
        ):
            return True
    return False
