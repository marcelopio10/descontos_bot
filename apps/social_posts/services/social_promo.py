"""Daily promotion of the WhatsApp group with the real offers sent today (Fase 3).

Read-only selection straight from SQLite (mode=ro), deterministic Pillow artwork
in the brand template, captions without any affiliate link, and an optional
hand-off to the external social-publisher queue. Nothing here sends WhatsApp
messages or touches the distribution tables.
"""
import hashlib
import json
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

from apps.social_posts.services.image_renderer import (
    C_CYAN, C_DARK, C_DARK3, C_MUTED, C_RED_BADGE, C_WHITE, C_YELLOW, MARGIN,
    _clean_title, _download_image, _draw_grid, _draw_text_wrapped, _font, _format_money,
)

TZ = ZoneInfo('America/Sao_Paulo')
WIDTH, HEIGHT = 1080, 1350
GROUP_CHANNEL = 'whatsapp_principal'
BRAND = 'descontos-bot'
MIN_OFFERS, MAX_OFFERS = 3, 5
SEEN_WINDOW = timedelta(hours=6)
REPEAT_WINDOW_DAYS = 7
CAPTION_LIMIT = 1000
PUBLISH_HOUR = 19
HASHTAGS = '#ofertas #promoção #descontos'
URL_RE = re.compile(r'https?://\S+')

SELECT_SQL = '''
SELECT o.id, o.title, o.current_price, o.original_price, o.discount_pct, o.image_url,
       o.is_active, o.last_seen_at, o.produto_canonico_id, m.name AS marketplace,
       MAX(d.sent_at) AS sent_at
FROM distribution_delivery d
JOIN distribution_socialchannel sc ON sc.id = d.social_channel_id
JOIN offers_offer o ON o.id = d.offer_id
JOIN marketplaces_marketplace m ON m.id = o.marketplace_id
WHERE sc.code = ? AND sc.channel_type = 'whatsapp_group' AND d.delivery_status = 'sent'
  AND d.sent_at >= ? AND d.sent_at < ?
GROUP BY o.id
'''


class PromoError(RuntimeError):
    """Fail-closed reason: no post is generated or queued."""


@dataclass(frozen=True)
class PromoOffer:
    id: int
    title: str
    current_price: Decimal
    original_price: Decimal
    discount_pct: int
    image_url: str
    marketplace: str
    last_seen_at: datetime
    product_key: str


def _utc(value):
    parsed = datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _db_bounds(day):
    start = datetime.combine(day, time(0), TZ).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    fmt = '%Y-%m-%d %H:%M:%S'
    return start.strftime(fmt), end.strftime(fmt)


def reference_time(day, now=None):
    now = now or datetime.now(timezone.utc)
    if now.astimezone(TZ).date() == day:
        return now
    return datetime.combine(day, time(18, 30), TZ).astimezone(timezone.utc)


def load_history(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise PromoError('Histórico de divulgação inválido.')
    return data


def recent_product_keys(history, day):
    keys = set()
    for stamp, entries in history.items():
        try:
            when = date.fromisoformat(stamp)
        except ValueError:
            continue
        if day - timedelta(days=REPEAT_WINDOW_DAYS) <= when < day:
            keys.update(entries)
    return keys


def select_offers(db_path, day, history, now=None):
    """Return (chosen offers, refusals) using only a read-only connection."""
    reference = reference_time(day, now)
    connection = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(SELECT_SQL, (GROUP_CHANNEL, *_db_bounds(day))).fetchall()
    finally:
        connection.close()
    recent = recent_product_keys(history, day)
    candidates, refusals = [], []
    for row in rows:
        reason = None
        current = Decimal(str(row['current_price'] or 0))
        original = Decimal(str(row['original_price'] or 0))
        seen = _utc(row['last_seen_at']) if row['last_seen_at'] else None
        key = row['produto_canonico_id'] or f'offer:{row["id"]}'
        if not row['is_active']:
            reason = 'oferta inativa'
        elif seen is None or seen < reference - SEEN_WINDOW or seen > reference + timedelta(minutes=5):
            reason = 'não vista nas últimas 6 horas'
        elif not (original > current > 0):
            reason = 'sem preço antes/depois'
        elif not (row['image_url'] or '').strip():
            reason = 'sem imagem'
        elif key in recent:
            reason = 'divulgada nos últimos 7 dias'
        if reason:
            refusals.append({'offer_id': row['id'], 'reason': reason})
            continue
        discount = int(row['discount_pct'] or ((original - current) / original * 100))
        candidates.append(PromoOffer(
            id=row['id'], title=_clean_title(row['title'] or ''), current_price=current,
            original_price=original, discount_pct=discount, image_url=row['image_url'].strip(),
            marketplace=row['marketplace'] or '', last_seen_at=seen, product_key=key))
    candidates.sort(key=lambda o: (-o.discount_pct, o.id))
    chosen, keys = [], set()
    for offer in candidates:
        if offer.product_key in keys:
            continue
        keys.add(offer.product_key)
        chosen.append(offer)
    return chosen, refusals


# ── Artwork ───────────────────────────────────────────────────────────────────


def _canvas():
    return _draw_grid(Image.new('RGB', (WIDTH, HEIGHT), C_DARK))


def _centered(draw, text, font, y, fill):
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((WIDTH - (box[2] - box[0])) // 2, y), text, font=font, fill=fill)
    return y + (box[3] - box[1])


def _pill(draw, text, font, x, y, fill, ink, pad=(28, 14), radius=20):
    box = draw.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0] + pad[0] * 2, box[3] - box[1] + pad[1] * 2
    draw.rounded_rectangle([x, y, x + w, y + h], radius=radius, fill=fill)
    draw.text((x + pad[0], y + pad[1] - box[1]), text, font=font, fill=ink)
    return w, h


def _paste_fitted(canvas, product, x, y, w, h, pad=40, max_scale=2.5):
    """Product photo on a rounded light card, scaled up or down to fit (no crop)."""
    card = Image.new('RGB', (w, h), (246, 247, 250))
    mask = Image.new('L', (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=36, fill=255)
    rgba = product.convert('RGBA')
    scale = min((w - 2 * pad) / rgba.width, (h - 2 * pad) / rgba.height, max_scale)
    rgba = rgba.resize((max(1, round(rgba.width * scale)), max(1, round(rgba.height * scale))), Image.LANCZOS)
    card.paste(rgba, ((w - rgba.width) // 2, (h - rgba.height) // 2), rgba)
    canvas.paste(card, (x, y), mask)


def _signature(draw, page, total):
    draw.text((MARGIN, HEIGHT - 110), 'descontos.bot', font=_font('bold', 30), fill=C_CYAN)
    draw.text((MARGIN, HEIGHT - 68), '@descontos.bot', font=_font('regular', 22), fill=C_MUTED)
    label = f'{page}/{total}'
    font = _font('regular', 24)
    box = draw.textbbox((0, 0), label, font=font)
    draw.text((WIDTH - MARGIN - (box[2] - box[0]), HEIGHT - 90), label, font=font, fill=C_MUTED)


def render_cover(day, count, total, products=()):
    image = _canvas()
    draw = ImageDraw.Draw(image)
    _pill(draw, 'grupo do WhatsApp', _font('bold', 28), MARGIN, 150, C_CYAN, C_DARK)
    y = _draw_text_wrapped(draw, 'Ofertas de hoje no grupo', _font('bold', 104), C_WHITE,
                           MARGIN, 290, WIDTH - 2 * MARGIN, line_spacing=18, max_lines=3)
    y = _draw_text_wrapped(draw, f'As {count} maiores quedas de preço que mandamos hoje no WhatsApp.',
                           _font('regular', 40), C_MUTED, MARGIN, y + 40, WIDTH - 2 * MARGIN,
                           line_spacing=12, max_lines=3)
    _, pill_h = _pill(draw, day.strftime('%d/%m'), _font('bold', 44), MARGIN, y + 50, C_YELLOW, C_DARK)
    thumbs = list(products)[:3]
    if thumbs:
        gap = 24
        top = y + 50 + pill_h + 60
        size = min((WIDTH - 2 * MARGIN - gap * (len(thumbs) - 1)) // len(thumbs), HEIGHT - 260 - top)
        start = (WIDTH - (size * len(thumbs) + gap * (len(thumbs) - 1))) // 2
        for index, product in enumerate(thumbs):
            _paste_fitted(image, product, start + index * (size + gap), top, size, size, pad=20)
    _centered(draw, 'arraste para ver  >', _font('bold', 32), HEIGHT - 230, C_CYAN)
    _signature(draw, 1, total)
    return image


def render_offer(offer, product, page, total, seen_label):
    image = _canvas()
    draw = ImageDraw.Draw(image)
    badge = C_RED_BADGE if offer.discount_pct >= 50 else C_YELLOW
    _pill(draw, f'{offer.discount_pct}% OFF', _font('bold', 52), MARGIN, 80, badge, C_DARK, radius=18)
    if offer.marketplace:
        font = _font('bold', 26)
        box = draw.textbbox((0, 0), offer.marketplace, font=font)
        w = box[2] - box[0] + 40
        draw.rounded_rectangle([WIDTH - MARGIN - w, 96, WIDTH - MARGIN, 96 + box[3] - box[1] + 24],
                               radius=14, fill=C_DARK3, outline=C_CYAN, width=2)
        draw.text((WIDTH - MARGIN - w + 20, 108 - box[1]), offer.marketplace, font=font, fill=C_CYAN)
    _paste_fitted(image, product, MARGIN, 200, WIDTH - 2 * MARGIN, 600)
    y = _draw_text_wrapped(draw, offer.title or 'Produto', _font('bold', 46), C_WHITE, MARGIN, 840,
                           WIDTH - 2 * MARGIN, line_spacing=10, max_lines=2)
    before = f'De R$ {_format_money(offer.original_price)}'
    font = _font('regular', 38)
    draw.text((MARGIN, y + 18), before, font=font, fill=C_MUTED)
    box = draw.textbbox((MARGIN, y + 18), before, font=font)
    middle = (box[1] + box[3]) // 2
    draw.line([(box[0], middle), (box[2], middle)], fill=C_MUTED, width=3)
    draw.text((MARGIN, box[3] + 10), f'R$ {_format_money(offer.current_price)}', font=_font('bold', 110),
              fill=C_YELLOW)
    draw.text((MARGIN, HEIGHT - 160), f'Preço visto em {seen_label}. Pode mudar.', font=_font('regular', 24),
              fill=C_MUTED)
    _signature(draw, page, total)
    return image


def render_invite(total):
    image = _canvas()
    draw = ImageDraw.Draw(image)
    y = _draw_text_wrapped(draw, 'Quer receber as ofertas na hora?', _font('bold', 84), C_WHITE,
                           MARGIN, 170, WIDTH - 2 * MARGIN, line_spacing=16, max_lines=3)
    y = _draw_text_wrapped(draw, 'Entre no grupo do descontos.bot no WhatsApp.', _font('regular', 42),
                           C_MUTED, MARGIN, y + 36, WIDTH - 2 * MARGIN, line_spacing=12, max_lines=2)
    y += 50
    for line in ('Mercado Livre, Amazon e Shopee selecionadas',
                 'Grupo só de avisos: ninguém conversa', 'Saia quando quiser'):
        draw.ellipse([MARGIN, y + 14, MARGIN + 18, y + 32], fill=C_CYAN)
        y = _draw_text_wrapped(draw, line, _font('regular', 38), C_WHITE, MARGIN + 40, y,
                               WIDTH - 2 * MARGIN - 40, line_spacing=10, max_lines=2) + 26
    font = _font('bold', 56)
    box = draw.textbbox((0, 0), 'Link na bio', font=font)
    w = box[2] - box[0] + 96
    _pill(draw, 'Link na bio', font, (WIDTH - w) // 2, y + 50, C_CYAN, C_DARK, pad=(48, 26), radius=40)
    _signature(draw, total, total)
    return image


# ── Captions ───────────────────────────────────────────────────────────────────


def _short(title, width=70):
    if len(title) <= width:
        return title
    return title[:width].rsplit(' ', 1)[0].rstrip(' ,.-') + '...'


def build_captions(offers, seen_label, invite_url):
    lines = ['Ofertas de hoje no grupo do descontos.bot', '']
    for number, offer in enumerate(offers, 1):
        lines.append(f'{number}. {_short(offer.title)}: de R$ {_format_money(offer.original_price)} '
                     f'por R$ {_format_money(offer.current_price)} ({offer.discount_pct}% off, {offer.marketplace})')
    lines += ['', f'Preços vistos em {seen_label}; podem mudar a qualquer momento.']
    instagram = '\n'.join(lines + ['Quer receber as próximas na hora? Entre no grupo do WhatsApp: link na bio.',
                                   '', HASHTAGS])
    facebook = '\n'.join(lines + [f'Quer receber as próximas na hora? Entre no grupo do WhatsApp: {invite_url}'])
    for name, text in (('Instagram', instagram), ('Facebook', facebook)):
        if len(text) > CAPTION_LIMIT:
            raise PromoError(f'Legenda do {name} passou de {CAPTION_LIMIT} caracteres.')
    if URL_RE.search(instagram):
        raise PromoError('Legenda do Instagram não pode ter link.')
    if URL_RE.findall(facebook) != [invite_url]:
        raise PromoError('Legenda do Facebook só pode ter o link do grupo.')
    return instagram, facebook


# ── Package ────────────────────────────────────────────────────────────────────


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def generate(db_path, day, output_root, invite_url, now=None):
    """Write slides, captions and manifest under output_root/<day>/. Fail closed."""
    if not invite_url or not invite_url.startswith('https://chat.whatsapp.com/'):
        raise PromoError('Link de convite do grupo ausente no brands.json do social-publisher.')
    history = load_history(Path(output_root) / 'history.json')
    offers, refusals = select_offers(db_path, day, history, now)
    if len(offers) < MIN_OFFERS:
        raise PromoError(f'Só {len(offers)} oferta(s) elegível(is); mínimo {MIN_OFFERS}. Nenhum post gerado.')
    chosen, products = [], []
    for offer in offers:
        if len(chosen) == MAX_OFFERS:
            break
        product = _download_image(offer.image_url)
        if product is None:
            refusals.append({'offer_id': offer.id, 'reason': 'imagem indisponível'})
            continue
        chosen.append(offer)
        products.append(product)
    if len(chosen) < MIN_OFFERS:
        raise PromoError(f'Só {len(chosen)} oferta(s) com imagem; mínimo {MIN_OFFERS}. Nenhum post gerado.')
    total = len(chosen) + 2
    oldest = min(o.last_seen_at for o in chosen).astimezone(TZ).strftime('%d/%m às %Hh')
    slides = [render_cover(day, len(chosen), total, products)]
    for page, (offer, product) in enumerate(zip(chosen, products), 2):
        slides.append(render_offer(offer, product, page, total,
                                   offer.last_seen_at.astimezone(TZ).strftime('%d/%m às %Hh')))
    slides.append(render_invite(total))
    instagram, facebook = build_captions(chosen, oldest, invite_url)
    folder = Path(output_root) / day.isoformat()
    if (folder / 'manifest.json').exists():
        raise PromoError(f'Pacote de {day.isoformat()} já existe; não sobrescrevo material possivelmente aprovado.')
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for number, slide in enumerate(slides, 1):
        path = folder / f'slide-{number:02d}.png'
        slide.save(path, format='PNG', optimize=True)
        paths.append(path)
    (folder / 'caption-instagram.txt').write_text(instagram, encoding='utf-8')
    (folder / 'caption-facebook.txt').write_text(facebook, encoding='utf-8')
    manifest = {
        'brand': BRAND, 'date': day.isoformat(), 'generated_at': datetime.now(TZ).isoformat(),
        'offers': [{'id': o.id, 'product_key': o.product_key, 'title': o.title, 'marketplace': o.marketplace,
                    'original_price': str(o.original_price), 'current_price': str(o.current_price),
                    'discount_pct': o.discount_pct, 'last_seen_at': o.last_seen_at.isoformat()} for o in chosen],
        'refusals': refusals,
        'slides': [{'path': p.name, 'sha256': _sha256(p)} for p in paths],
        'captions': {name: _sha256(folder / f'caption-{name}.txt') for name in ('instagram', 'facebook')},
        'queued': None,
    }
    (folder / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return folder, manifest


def verify_package(folder):
    folder = Path(folder)
    manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    for slide in manifest['slides']:
        if _sha256(folder / slide['path']) != slide['sha256']:
            raise PromoError(f'{slide["path"]} mudou depois da geração.')
    for name, digest in manifest['captions'].items():
        if _sha256(folder / f'caption-{name}.txt') != digest:
            raise PromoError(f'Legenda {name} mudou depois da geração.')
    return manifest


def publisher_brand(publisher_bin):
    result = subprocess.run([publisher_bin, 'brands'], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise PromoError('social-publisher indisponível (brands).')
    for brand in json.loads(result.stdout)['brands']:
        if brand['slug'] == BRAND:
            return brand
    raise PromoError('Marca descontos-bot não configurada no social-publisher.')


def enqueue(folder, publisher_bin, output_root, hour=PUBLISH_HOUR):
    folder = Path(folder)
    manifest = verify_package(folder)
    day = date.fromisoformat(manifest['date'])
    at = datetime.combine(day, time(hour), TZ).isoformat()
    command = [publisher_bin, 'schedule', '--brand', BRAND, '--id', f'descontos-promo-{day.isoformat()}',
               '--confirm-not-on-meta', '--kind', 'carousel', '--at', at,
               '--caption-file', str(folder / 'caption-instagram.txt'),
               '--facebook-caption-file', str(folder / 'caption-facebook.txt'),
               '--format', 'divulgacao-ofertas', '--hook', 'Ofertas de hoje no grupo',
               '--cta', 'Entre no grupo do WhatsApp', '--script-id', f'promo-{day.isoformat()}',
               '--files', *[str(folder / s['path']) for s in manifest['slides']]]
    result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    try:
        output = json.loads(result.stdout)
    except ValueError:
        output = {}
    if result.returncode != 0 or not output.get('jobs'):
        raise PromoError(f'social-publisher recusou o pedido ({output.get("error_code", "sem detalhe")}).')
    manifest['queued'] = {'at': at, 'jobs': output['jobs']}
    (folder / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    history_path = Path(output_root) / 'history.json'
    history = load_history(history_path)
    history[day.isoformat()] = sorted({o['product_key'] for o in manifest['offers']})
    history_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest['queued']
