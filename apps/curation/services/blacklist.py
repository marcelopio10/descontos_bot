import re
import unicodedata

from django.db.models import Q, QuerySet

from apps.curation.services.settings import get_json_setting
from apps.offers.models import Offer


BLACKLIST_SETTING_KEY = 'blacklist_terms'

DEFAULT_BLACKLIST_TERMS: tuple[str, ...] = (
    # Sprint 0 — produtos não-novos / inválidos
    'usado',
    'reembalado',
    'avariado',
    'seminovo',
    'sem garantia',
    'produto indisponivel',
    'recondicionado',
    'danificado',
    'com defeito',
    'open box',
    'mostruario',
    # Sprint 4 — B2B, industrial, construção pesada
    'luminaria publica',
    'tela soldada',
    'arame farpado',
    'motor estacionario',
    'motor industrial',
    'gerador a diesel',
    'compressor industrial',
    'inversor de frequencia',
    'etiqueta couche',
    'etiqueta industrial',
    'insumo industrial',
    'shampoo automotivo profissional',
    'shampoo veicular profissional',
    'shampoo para veiculo pesado',
    'veiculo pesado',
    'veiculos pesados',
    'alvenaria estrutural',
    'chapa galvanizada',
    'tubo galvanizado',
    'fachada comercial',
    'peca de reposicao industrial',
    'equipamento profissional industrial',
    'sapateira',
    'armario de sapatos',
    'armario para sapatos',
    'organizador de sapatos',
    'porta sapatos',
    'termogenico',
    'queimador de gordura',
    'testosterona',
    'precursor da testosterona',
)

SAFE_SUPPLEMENT_BRANDS: tuple[str, ...] = (
    'growth', 'growth supplements', 'max titanium', 'integralmedica',
    'dux nutrition', 'dux', 'optimum nutrition', 'black skull',
    'dark lab', 'soldiers nutrition',
)

# Termos de segurança não podem ser removidos pelo painel. Eles protegem todos
# os canais contra produtos adultos/obscenos e suplementos sexuais.
SAFETY_BLACKLIST_TERMS: tuple[str, ...] = (
    'erotico',
    'erotica',
    'sex shop',
    'sexy shop',
    'sexy',
    'sensual',
    'lingerie',
    'cinta liga',
    'fetiche',
    'super cavalo',
    'torofila',
    'tadal',
    'tadala',
    'tadalafil',
    'tadalafila',
    'suplemento masculino',
    'aumenta tamanho',
    'aumenta penis',
    'tamanho natural',
    'estimulante masculino',
    'potencia masculina',
    'aumenta super',
    'estimulante sexual',
    'desempenho sexual',
    'potencia sexual',
    'impotencia sexual',
    'libido',
    'erecao',
    'penis',
    'peniano',
    'aumentador peniano',
    'vibrador intimo',
    'vibrador sexual',
    'masturbador',
    'massageador intimo',
    'lubrificante intimo',
    'sutia',
    'calcinha',
    # Produtos de pegadinha/zoeira escatológica deterioram a curadoria editorial.
    'peido alemao',
    'peido pronto',
    'pum pegadinha',
    'zoeira pegadinha',
    # Itens sem apelo editorial para grupo de ofertas ao consumidor.
    'cabeca p/ treino',
    'cabeca para treino',
    'cabeca de treino',
    'cabeca treino',
    'manequim treino cabelo',
)


def get_blacklist_terms() -> tuple[str, ...]:
    raw = get_json_setting(BLACKLIST_SETTING_KEY, list(DEFAULT_BLACKLIST_TERMS))
    if not isinstance(raw, (list, tuple)):
        raw = DEFAULT_BLACKLIST_TERMS

    return _normalize_terms((*raw, *SAFETY_BLACKLIST_TERMS))


# A curadoria IA devolvia códigos de ação no lugar do termo ("add_term:baofeng",
# "block_theme_camera_seguranca", "adicionar termo para auditoria: ..."). Esses
# valores nunca casam com título e escondem o termo real que se queria bloquear.
_TERM_ALLOWED_RE = re.compile(r"^[a-z0-9+][a-z0-9 +\-.&']*$")
_TERM_INSTRUCTION_RE = re.compile(
    r'^(?:adicionar|avaliar|bloquear|block|nao selecionar|incluir|remover|revisar)\b'
)
MAX_TERM_WORDS = 6


def is_valid_blacklist_term(term: str) -> bool:
    """Termo é palavra/expressão de título, não instrução nem código de ação."""
    value = _strip_accents(str(term or '')).strip().lower()
    if len(value) < 3 or len(value) > 80:
        return False
    if not _TERM_ALLOWED_RE.match(value):
        return False
    if _TERM_INSTRUCTION_RE.match(value):
        return False
    return len(value.split()) <= MAX_TERM_WORDS


def is_blacklisted(offer: Offer, terms: tuple[str, ...] | None = None) -> bool:
    terms = terms if terms is not None else get_blacklist_terms()
    if not terms:
        return False

    haystack = _strip_accents(
        f'{offer.title or ""} {offer.normalized_title or ""}',
    ).lower()
    if any(_term_matches(term, haystack) for term in terms):
        return True
    return _is_restricted_supplement(offer, haystack)


def _is_restricted_supplement(offer: Offer, haystack: str) -> bool:
    category_code = offer.category.code if getattr(offer, 'category_id', None) else ''
    supplement_signal = category_code == 'saude_suplementacao' or any(
        term in haystack for term in ('whey', 'creatina', 'suplemento', 'proteina', 'vitamina', 'pre treino', 'bcaa', 'glutamina')
    )
    if not supplement_signal:
        return False
    if not re.search(r'\bwhey\b|\bcreatina\b', haystack):
        return True
    return not any(brand in haystack for brand in SAFE_SUPPLEMENT_BRANDS)


def apply_blacklist_exclusion(
    queryset: QuerySet[Offer],
    terms: tuple[str, ...] | None = None,
) -> QuerySet[Offer]:
    terms = terms if terms is not None else get_blacklist_terms()
    if not terms:
        return queryset

    exclusion = Q()
    for term in terms:
        # Palavra inteira (2026-11-03): icontains bloqueava "armário" por "arma".
        # No SQLite o Django registra REGEXP com o `re` do Python.
        pattern = r'\b' + re.escape(term) + r'\b'
        exclusion |= Q(title__iregex=pattern) | Q(normalized_title__iregex=pattern)
    return queryset.exclude(exclusion)


def filter_blacklisted_offers(
    offers: list[Offer],
    terms: tuple[str, ...] | None = None,
) -> list[Offer]:
    terms = terms if terms is not None else get_blacklist_terms()
    return [offer for offer in offers if not is_blacklisted(offer, terms)]


def _normalize_terms(terms: tuple[object, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for term in terms:
        value = _strip_accents(str(term)).strip().lower()
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)
    return tuple(normalized)


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', text)
    return ''.join(ch for ch in decomposed if not unicodedata.combining(ch))


def _term_matches(term: str, haystack: str) -> bool:
    pattern = r'\b' + re.escape(term) + r'\b'
    return re.search(pattern, haystack) is not None
