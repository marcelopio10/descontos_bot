"""Imagens de ofertas em tamanho adequado ao WhatsApp.

A busca da Amazon devolve miniaturas de 320 px (`._AC_UL320_`). No celular o
WhatsApp mostra imagem pequena num balão estreito e espreme a legenda numa
coluna fina (Marcelo, 10/12/2026). O trecho de tamanho no nome do arquivo é um
parâmetro do CDN da Amazon: trocá-lo por `_AC_SL1000_` devolve a mesma imagem
com até 1000 px no lado maior, sem ampliar artificialmente as pequenas.
"""
import re
from urllib.parse import urlsplit, urlunsplit

AMAZON_IMAGE_HOSTS = frozenset({
    'm.media-amazon.com',
    'images-na.ssl-images-amazon.com',
    'images-eu.ssl-images-amazon.com',
})
AMAZON_FULL_SIZE_MODIFIER = '_AC_SL1000_'
# /images/I/<id>.<modificadores>.<ext>  (os modificadores começam e terminam com "_")
_AMAZON_SIZED_PATH = re.compile(r'^(?P<prefix>/images/I/[^/.]+)\.(?P<mods>_[^/]*_)\.(?P<ext>jpe?g|png|webp)$', re.I)


def full_size_image_url(url: str) -> str:
    """Devolve a versão grande da imagem quando o CDN permite; senão, a própria URL."""
    if not url or not isinstance(url, str):
        return url
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    if parts.scheme not in ('http', 'https') or (parts.hostname or '').lower() not in AMAZON_IMAGE_HOSTS:
        return url
    match = _AMAZON_SIZED_PATH.match(parts.path)
    if not match:
        return url
    path = f"{match['prefix']}.{AMAZON_FULL_SIZE_MODIFIER}.{match['ext']}"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))
