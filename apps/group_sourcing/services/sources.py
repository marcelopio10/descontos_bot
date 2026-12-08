"""Fontes de mensagens da estratégia de grupos, além da janela do observer.

As duas gravam no mesmo lugar que o observer (`ObservedWhatsAppMessage`, via
`import_observed_messages`), então o parser, o radar e os relatórios enxergam
tudo do mesmo jeito. O que distingue a origem é o JID do grupo:
`telegram.<canal>@g.us` para Telegram (o importador só aceita JID `@g.us`, e
JID real de grupo do WhatsApp é só dígito, então não há colisão) e o JID real
`...@g.us` para WhatsApp.

- Telegram: canais públicos lidos pela prévia web `https://t.me/s/<canal>`
  (HTML público, sem login, sem conta). Lista em Setting
  `groups_telegram_channels`; vazia = desligado.
- Evolution: instância sempre conectada de um número dedicado que participa
  dos grupos (Setting `groups_evolution_source`). Lê o que a Evolution já
  persiste via `/chat/findMessages` (polling; o webhook da instância de envio
  pertence ao roteador compartilhado e não é tocado). Desligada por padrão.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from apps.group_sourcing.services.config import get_evolution_source, get_telegram_channels
from apps.market_intel.services.ingestion import import_observed_messages

log = logging.getLogger(__name__)

TELEGRAM_URL = 'https://t.me/s/{channel}'
TELEGRAM_DELAY_SECONDS = (2.0, 4.0)
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
URL_IN_TEXT_RE = re.compile(r'https?://[^\s<>"\']+')

_telegram_session = None


def telegram_group_jid(channel: str) -> str:
    return f'telegram.{channel.lower()}@g.us'


def _session():
    global _telegram_session
    if _telegram_session is None:
        import requests

        session = requests.Session()
        session.headers.update({
            'User-Agent': USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'pt-BR,pt;q=0.9,en;q=0.8',
        })
        _telegram_session = session
    return _telegram_session


def collect_telegram_channels(channels: list[str] | None = None, dry_run: bool = False) -> dict:
    """Lê a prévia pública de cada canal e importa as mensagens novas."""
    from bs4 import BeautifulSoup

    channels = channels if channels is not None else get_telegram_channels()
    summary = {'channels': len(channels), 'messages': 0, 'created': 0, 'errors': []}
    if not channels:
        return summary

    collected_at = timezone.now().isoformat()
    items: list[dict] = []
    for index, channel in enumerate(channels):
        try:
            response = _session().get(TELEGRAM_URL.format(channel=channel), timeout=20, allow_redirects=False)
        except Exception as exc:  # um canal fora do ar não derruba os outros
            summary['errors'].append(f'{channel}: {type(exc).__name__}')
            continue
        if response.status_code != 200:
            # 302 = canal sem prévia pública (privado ou nome errado).
            summary['errors'].append(f'{channel}: HTTP {response.status_code}')
            continue
        if 'captcha' in response.text[:5000].lower():
            summary['errors'].append(f'{channel}: captcha')
            break
        soup = BeautifulSoup(response.text, 'html.parser')
        for node in soup.select('.tgme_widget_message[data-post]'):
            text_el = node.select_one('.tgme_widget_message_text')
            time_el = node.select_one('.tgme_widget_message_date time')
            if not text_el or not time_el or not time_el.get('datetime'):
                continue
            text = text_el.get_text('\n', strip=True)
            urls = [a.get('href') for a in text_el.select('a[href]') if str(a.get('href', '')).startswith('http')]
            for url in URL_IN_TEXT_RE.findall(text):
                if url not in urls:
                    urls.append(url)
            views_el = node.select_one('.tgme_widget_message_views')
            items.append({
                'group_jid': telegram_group_jid(channel),
                'group_subject': f'Telegram @{channel}',
                'message_id': str(node['data-post']),
                'sender_hash': hashlib.sha256(f'telegram:{channel}'.encode()).hexdigest(),
                'sent_at': time_el['datetime'],
                'collected_at': collected_at,
                'text': text,
                'urls': urls,
                'has_image': bool(node.select_one('.tgme_widget_message_photo_wrap')),
                'raw_type': 'telegram_channel_post',
                'visualizacoes': _views(views_el.get_text() if views_el else ''),
            })
        if index < len(channels) - 1:
            time.sleep(random.uniform(*TELEGRAM_DELAY_SECONDS))

    summary['messages'] = len(items)
    if items and not dry_run:
        result = import_observed_messages({'enabled': True, 'messages': items})
        summary['created'] = result['created']
    log.info('group_sources.telegram canais=%d mensagens=%d novas=%d erros=%s',
             len(channels), len(items), summary['created'], summary['errors'])
    return summary


def _views(raw: str) -> int | None:
    raw = (raw or '').strip().upper().replace(',', '.')
    if not raw:
        return None
    multiplier = 1
    if raw.endswith('K'):
        multiplier, raw = 1000, raw[:-1]
    elif raw.endswith('M'):
        multiplier, raw = 1_000_000, raw[:-1]
    try:
        return int(float(raw) * multiplier)
    except ValueError:
        return None


def collect_evolution_groups(dry_run: bool = False, lookback_hours: int = 6) -> dict:
    """Polling da instância Evolution dedicada (desligado sem Setting)."""
    config = get_evolution_source()
    summary = {'enabled': bool(config), 'groups': 0, 'messages': 0, 'created': 0, 'errors': []}
    if not config:
        return summary

    base = os.environ.get('EVOLUTION_BASE_URL', '').rstrip('/')
    key = os.environ.get('EVOLUTION_API_KEY', '')
    instance = str(config['instance'])
    jids = config.get('group_jids') or [
        jid.strip() for jid in os.environ.get('WA_OBSERVER_GROUP_JIDS', '').split(',') if jid.strip()
    ]
    if not base or not key:
        summary['errors'].append('EVOLUTION_BASE_URL/EVOLUTION_API_KEY ausentes')
        return summary

    from apps.market_intel.models import ObservedWhatsAppGroup

    subjects = dict(ObservedWhatsAppGroup.objects.filter(jid__in=jids).values_list('jid', 'name'))
    cutoff = int((timezone.now() - timedelta(hours=lookback_hours)).timestamp())
    collected_at = timezone.now().isoformat()
    items: list[dict] = []
    for jid in jids:
        body = json.dumps({'where': {'key': {'remoteJid': jid}}, 'limit': 200, 'page': 1}).encode()
        request = urllib.request.Request(
            f'{base}/chat/findMessages/{instance}',
            data=body,
            headers={'apikey': key, 'Content-Type': 'application/json'},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                records = json.load(response).get('messages', {}).get('records', [])
        except Exception as exc:
            summary['errors'].append(f'{jid}: {type(exc).__name__}')
            continue
        summary['groups'] += 1
        for record in records:
            key_data = record.get('key') or {}
            timestamp = int(record.get('messageTimestamp') or 0)
            if key_data.get('fromMe') or timestamp < cutoff:
                continue
            text = _evolution_text(record.get('message') or {})
            if not text:
                continue
            participant = str(key_data.get('participant') or record.get('pushName') or '')
            items.append({
                'group_jid': jid,
                # O importador sobrescreve o nome do grupo: mantém o que já existe.
                'group_subject': subjects.get(jid, ''),
                'message_id': str(key_data.get('id') or record.get('id')),
                'sender_hash': hashlib.sha256(participant.encode()).hexdigest(),
                'sent_at': datetime.fromtimestamp(timestamp, tz=dt_timezone.utc).isoformat(),
                'collected_at': collected_at,
                'text': text,
                'urls': URL_IN_TEXT_RE.findall(text),
                'has_image': 'imageMessage' in (record.get('message') or {}),
                'raw_type': str(record.get('messageType') or ''),
            })
    summary['messages'] = len(items)
    if items and not dry_run:
        summary['created'] = import_observed_messages({'enabled': True, 'messages': items})['created']
    log.info('group_sources.evolution instancia=%s grupos=%d mensagens=%d novas=%d erros=%s',
             instance, summary['groups'], len(items), summary['created'], summary['errors'])
    return summary


def _evolution_text(message: dict) -> str:
    for path in (('conversation',), ('extendedTextMessage', 'text'), ('imageMessage', 'caption'), ('videoMessage', 'caption')):
        node = message
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, str) and node.strip():
            return node
    return ''
