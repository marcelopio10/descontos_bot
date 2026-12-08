"""Histórico de preço do JáCotei para o produto equivalente.

Caminho (verificado em 2026-12-08):
1. Busca `https://jacotei.com.br/busca?q=...` pelo Firecrawl — a busca do site
   responde com desafio do Cloudflare para cliente HTTP comum. Firecrawl com
   chave (`FIRECRAWL_API_KEYS`/`FIRECRAWL_API_KEY`, cota diária configurável);
   esgotou a cota ou a chave, segue no Firecrawl sem chave (keyless, limitado
   por IP/dia).
2. Escolhe o produto da busca equivalente ao nosso: códigos de modelo e
   medidas (8L, 220V, 128GB, 100ml) precisam bater; similaridade de título
   mínima configurável. Sem certeza, registra "correspondência incerta".
3. Detalhe do produto em `/api/product-quick?slug=...` (JSON público que o
   próprio site usa): `priceMin90d`, `priceMax90d` e preço atual por loja.

Nada daqui vira texto da mensagem; alimenta score, filtro e o registro da oferta.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
import urllib.error
import urllib.request
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote_plus

import os

from django.conf import settings
from django.utils import timezone

log = logging.getLogger(__name__)

FIRECRAWL_SCRAPE = 'https://api.firecrawl.dev/v2/scrape'
SEARCH_URL = 'https://jacotei.com.br/busca?q={query}'
QUICK_URL = 'https://jacotei.com.br/api/product-quick?slug={slug}'
USAGE_FILE = Path(settings.BASE_DIR) / 'runtime' / 'group_strategy' / 'firecrawl-usage.json'
RESULT_RE = re.compile(r'\[\*\*(?P<name>[^*\]]+)\*\*\]\((?:https://jacotei\.com\.br)?/(?P<slug>[a-z0-9-]+)/p\)')
STOPWORDS = {
    'de', 'da', 'do', 'das', 'dos', 'com', 'sem', 'para', 'e', 'em', 'a', 'o', 'as', 'os', 'kit', 'original',
    'oferta', 'promocao', 'novo', 'nova', 'unidade', 'un', 'cor', 'cores', 'tamanho', 'masculino', 'feminino',
}
MEASURE_RE = re.compile(
    r'\b(\d+(?:[.,]\d+)?)\s?(gb|tb|mb|ml|l|lt|litros?|kg|g|w|v|mah|pol|polegadas|cm|mm|m|'
    r'pc|pcs|pecas?|un|unid|unidades?|pares?|rolos?|latas?|capsulas?)\b'
)
MODEL_RE = re.compile(r'\b(?=[a-z0-9-]*\d)(?=[a-z0-9-]*[a-z])[a-z0-9-]{3,}\b')
UNIT_ALIASES = {
    'lt': 'l', 'litro': 'l', 'litros': 'l', 'polegadas': 'pol',
    'pcs': 'pc', 'peca': 'pc', 'pecas': 'pc', 'unid': 'un', 'unidade': 'un', 'unidades': 'un',
    'pares': 'par', 'rolos': 'rolo', 'latas': 'lata', 'capsulas': 'capsula',
}


class FirecrawlQuotaError(RuntimeError):
    pass


def _strip(text: str) -> str:
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode('ascii')
    return re.sub(r'[^a-z0-9.,\- ]+', ' ', text.lower())


def _tokens(text: str) -> set[str]:
    return {token for token in _strip(text).replace(',', ' ').split() if len(token) >= 2 and token not in STOPWORDS}


def _measures(text: str) -> set[str]:
    found = set()
    for number, unit in MEASURE_RE.findall(_strip(text)):
        found.add(f'{number.replace(",", ".")}{UNIT_ALIASES.get(unit, unit)}')
    return found


def _models(text: str) -> set[str]:
    normalized = _strip(text)
    models = {token.replace('-', '') for token in MODEL_RE.findall(normalized)}
    return {model for model in models if not MEASURE_RE.fullmatch(model) and len(model) >= 3}


def build_query(title: str) -> str:
    """Consulta curta: a busca do JáCotei piora com muitas palavras (medido em
    2026-12-08: 8 palavras traziam produtos aleatórios; "mondial afn-80-bi"
    trazia só o modelo certo). Com código de modelo, usa as duas palavras
    antes dele + o código + a primeira medida; sem código, as 4 primeiras."""
    words = [
        word.strip('.,') for word in re.split(r'\s+', _strip(title))
        if word.strip('.,-') and word not in STOPWORDS
    ]
    models = _models(title)
    for index, word in enumerate(words):
        if word.replace('-', '') in models and not MEASURE_RE.fullmatch(word):
            query = words[max(0, index - 2): index + 1]
            measure = next((w for w in words[index + 1:] if MEASURE_RE.fullmatch(w)), '')
            return ' '.join(query + ([measure] if measure else []))
    return ' '.join(words[:4])


def match_score(ours: str, theirs: str) -> tuple[float, str]:
    """Similaridade 0..1 e o motivo de recusa (vazio = equivalente)."""
    our_models, their_models = _models(ours), _models(theirs)
    if our_models and their_models and not (our_models & their_models):
        return 0.0, 'modelo diferente'
    our_measures, their_measures = _measures(ours), _measures(theirs)
    units = {re.sub(r'[\d.]', '', m) for m in our_measures} & {re.sub(r'[\d.]', '', m) for m in their_measures}
    for unit in units:
        mine = {m for m in our_measures if re.sub(r'[\d.]', '', m) == unit}
        other = {m for m in their_measures if re.sub(r'[\d.]', '', m) == unit}
        # Um lado pode citar a mais (ex.: RAM além do armazenamento); conflito é
        # quando nenhum dos dois contém o outro (64GB x 128GB, 4 x 5 peças).
        if not (mine <= other or other <= mine):
            return 0.0, f'medida diferente ({unit})'
    ours_t, theirs_t = _tokens(ours), _tokens(theirs)
    if not ours_t or not theirs_t:
        return 0.0, 'título vazio'
    shared = ours_t & theirs_t
    overlap = len(shared) / min(len(ours_t), len(theirs_t))
    if our_models & their_models:
        return min(1.0, overlap + 0.2), ''
    # Sem código de modelo em comum, só aceita título quase igual: na dúvida a
    # oferta segue sem histórico do JáCotei, nunca com o histórico de outro produto.
    if len(shared) < 3 or overlap < 0.8:
        return min(overlap, 0.59), 'sem código de modelo em comum e título diferente'
    return overlap, ''


# ---------------------------------------------------------------- Firecrawl

def _usage() -> dict:
    try:
        data = json.loads(USAGE_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    today = timezone.localdate().isoformat()
    if data.get('day') != today:
        data = {'day': today, 'key_credits': 0, 'keyless_requests': 0, 'key_exhausted': False, 'keyless_exhausted': False}
    return data


def _save_usage(data: dict) -> None:
    USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    USAGE_FILE.write_text(json.dumps(data), encoding='utf-8')


def _keys() -> list[str]:
    raw = [os.environ.get('FIRECRAWL_API_KEY', ''), *os.environ.get('FIRECRAWL_API_KEYS', '').split(',')]
    return list(dict.fromkeys(key.strip() for key in raw if key.strip()))


def firecrawl_scrape(url: str, config: dict, formats: list[str]) -> tuple[dict, str]:
    """(data, via). Chave enquanto houver cota do dia; depois, sem chave."""
    usage = _usage()
    body = json.dumps({'url': url, 'formats': formats, 'onlyMainContent': True}).encode()
    attempts: list[tuple[str, dict]] = []
    if not usage['key_exhausted'] and usage['key_credits'] < int(config['daily_key_credits']):
        attempts += [('firecrawl_chave', {'Authorization': f'Bearer {key}'}) for key in _keys()]
    if config.get('use_keyless_fallback', True) and not usage['keyless_exhausted']:
        attempts.append(('firecrawl_sem_chave', {}))
    if not attempts:
        raise FirecrawlQuotaError('cota do Firecrawl esgotada hoje (com e sem chave)')
    errors = []
    for via, auth in attempts:
        request = urllib.request.Request(
            FIRECRAWL_SCRAPE, data=body, headers={'Content-Type': 'application/json', **auth}, method='POST',
        )
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            errors.append(f'{via}: HTTP {exc.code}')
            # 402 = sem crédito, 429 = limite, 401 = chave inválida: não insiste hoje.
            if via == 'firecrawl_sem_chave' and exc.code in (402, 429):
                usage['keyless_exhausted'] = True
            elif via == 'firecrawl_chave' and exc.code in (401, 402, 429) and len(_keys()) <= 1:
                usage['key_exhausted'] = True
            continue
        except Exception as exc:
            errors.append(f'{via}: {type(exc).__name__}')
            continue
        data = payload.get('data') or {}
        if via == 'firecrawl_chave':
            usage['key_credits'] += int((data.get('metadata') or {}).get('creditsUsed') or 1)
        else:
            usage['keyless_requests'] += 1
        _save_usage(usage)
        return data, via
    _save_usage(usage)
    raise FirecrawlQuotaError('; '.join(errors) or 'Firecrawl indisponível')


# ------------------------------------------------------------------ consulta

def lookup(title: str, current_price: Decimal | None, config: dict) -> dict:
    """Resultado gravável em `history_json['jacotei']`."""
    query = build_query(title)
    result: dict = {'status': 'error', 'query': query, 'consulted_at': timezone.now().isoformat()}
    if not query:
        return {**result, 'status': 'no_match', 'reason': 'título sem termos de busca'}
    try:
        data, via = firecrawl_scrape(SEARCH_URL.format(query=quote_plus(query)), config, ['markdown'])
    except FirecrawlQuotaError as exc:
        return {**result, 'status': 'quota', 'reason': str(exc)[:200]}
    result['via'] = via
    markdown = str(data.get('markdown') or '')
    found = []
    for match in RESULT_RE.finditer(markdown):
        score, refusal = match_score(title, match.group('name'))
        found.append((score, refusal, match.group('name'), match.group('slug')))
    if not found:
        return {**result, 'status': 'no_match', 'reason': 'busca do JáCotei sem produtos'}
    found.sort(key=lambda row: -row[0])
    score, refusal, name, slug = found[0]
    result.update({'candidate': name[:160], 'match_score': round(score, 2)})
    if score < float(config['min_match_score']):
        return {**result, 'status': 'uncertain', 'reason': refusal or 'título pouco parecido'}

    product = _quick(slug, config)
    if not product:
        return {**result, 'status': 'error', 'reason': 'detalhe do produto indisponível'}
    offers = {}
    for offer in product.get('offers') or []:
        cents = offer.get('priceCents')
        platform = str(offer.get('platform') or '')
        if cents and platform and (platform not in offers or cents < offers[platform]):
            offers[platform] = cents
    result.update({
        'status': 'matched',
        'product': str(product.get('name') or name)[:160],
        'url': f'https://jacotei.com.br/{slug}/p',
        'min90': product.get('priceMin90d'),
        'max90': product.get('priceMax90d'),
        'offers': {platform: str(Decimal(cents) / 100) for platform, cents in offers.items()},
    })
    result['verdict'] = verdict(current_price, result)
    return result


def _quick(slug: str, config: dict) -> dict | None:
    url = QUICK_URL.format(slug=quote_plus(slug))
    request = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Accept': 'application/json',
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return (json.loads(response.read().decode()) or {}).get('product')
    except Exception:
        pass
    # Bloqueado direto: mesmo JSON pelo Firecrawl.
    try:
        data, _via = firecrawl_scrape(url, config, ['rawHtml'])
        raw = str(data.get('rawHtml') or '')
        start = raw.find('{')
        return (json.loads(raw[start:raw.rfind('}') + 1]) or {}).get('product') if start >= 0 else None
    except (FirecrawlQuotaError, ValueError):
        return None


def verdict(current_price: Decimal | None, result: dict) -> str:
    try:
        low, high = Decimal(str(result.get('min90'))), Decimal(str(result.get('max90')))
    except Exception:
        return ''
    if not current_price or low <= 0:
        return ''
    if current_price <= low * Decimal('1.03'):
        return 'at_or_below_min90'
    if current_price > high:
        return 'above_max90'
    if current_price <= low + (high - low) / 3:
        return 'lower_third_90d'
    return 'within_90d'


JACOTEI_POINTS = {
    'at_or_below_min90': Decimal('15'),
    'lower_third_90d': Decimal('6'),
    'within_90d': Decimal('0'),
    'above_max90': Decimal('-20'),
}


def cached_result(marketplace_code: str, item_key: str, cache_hours: int) -> dict | None:
    from apps.group_sourcing.models import GroupOfferCandidate

    since = timezone.now() - timedelta(hours=cache_hours)
    for history in (
        GroupOfferCandidate.objects
        .filter(marketplace_code=marketplace_code, item_key=item_key, updated_at__gte=since)
        .order_by('-updated_at')
        .values_list('history_json', flat=True)[:5]
    ):
        result = (history or {}).get('jacotei') or {}
        if result.get('status') in ('matched', 'no_match', 'uncertain'):
            return result
    return None


def limitation_text(result: dict | None) -> str:
    """Frase curta para `history_limitation` (vazia quando o JáCotei confirmou)."""
    result = result or {}
    status = result.get('status')
    if status == 'matched':
        return ''
    if status == 'uncertain':
        return f'JáCotei: correspondência incerta ({result.get("reason", "")}, melhor candidato "{result.get("candidate", "")[:60]}")'
    if status == 'no_match':
        return f'JáCotei: sem produto equivalente ({result.get("reason", "")})'
    if status == 'quota':
        return f'JáCotei não consultado: {result.get("reason", "")}'
    if status == 'error':
        return f'JáCotei indisponível: {result.get("reason", "")}'
    return 'JáCotei ainda não consultado'
