"""Responde com link de afiliado "puro" quando alguém cola um link de ML/Amazon
no grupo de WhatsApp "James" (pedido do dono, 2026-11-09: a esposa manda o link,
o bot devolve o mesmo link com a tag de afiliado do descontos.bot).

Desenho (ver conversa/decisões de 2026-11-09):
- Gatilho: QUALQUER pessoa do grupo (hoje só o dono, a esposa e o próprio bot).
- Fonte de leitura: `GET /chat/findMessages/{EVOLUTION_INSTANCIA_ENVIO}` — poll,
  não webhook. O webhook de `descontos_envio` já está tomado pelo roteador
  compartilhado `whatsapp-shared-router` (projeto irmão `evolution_api`, usado
  por outros bots); não é alterado aqui.
- Envio: `WhatsAppClient` (o mesmo client de produção, via evolution_adapter),
  destino "James" — o grupo já tinha o bot como membro; só o `sender_instance`
  do group_map.json estava desatualizado como "observer" (corrigido para o
  padrão "envio" nesta mudança).
- Respeita a janela de silêncio (`is_distribution_silenced`): se a mensagem
  chegou dentro da janela, o estado NÃO marca a mensagem como respondida, para
  a próxima execução do timer reenviar depois das 08:00.
- Idempotência: `runtime/family_links/state.json` guarda os IDs de mensagem já
  tratados (sucesso ou erro definitivo) para não responder duas vezes.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from apps.analytics.services.alertas import enviar_alerta_operador
from apps.distribution.services.execution_window import is_distribution_silenced
from apps.distribution.services.whatsapp_client import WhatsAppClient, WhatsAppClientError
from apps.marketplaces.models import Marketplace
from apps.marketplaces.services.quick_affiliate_links import (
    build_quick_affiliate_link,
    extract_marketplace_links,
)

log = logging.getLogger('apps.marketplaces.watch_family_affiliate_links')

DEFAULT_GROUP_JID = '120363427246098580@g.us'
DEFAULT_STATE_PATH = Path('runtime/family_links/state.json')
MAX_MESSAGES_PER_POLL = 20
MAX_PROCESSED_IDS_KEPT = 500


class Command(BaseCommand):
    help = (
        'Faz o poll do grupo "James" por link de Mercado Livre/Amazon colado por '
        'alguém e responde com o link de afiliado equivalente (texto puro).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Detecta e gera os links, mas não envia nem marca nada como processado.',
        )
        parser.add_argument(
            '--group-jid',
            default=os.environ.get('FAMILY_LINKS_GROUP_JID', DEFAULT_GROUP_JID),
            help='JID do grupo a monitorar (default: grupo "James").',
        )
        parser.add_argument(
            '--state-path',
            default=os.environ.get('FAMILY_LINKS_STATE_PATH', str(DEFAULT_STATE_PATH)),
            help='Arquivo de estado (IDs já processados).',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        group_jid = options['group_jid']
        state_path = Path(options['state_path'])

        base_url = os.environ.get('EVOLUTION_BASE_URL', '').rstrip('/')
        api_key = os.environ.get('EVOLUTION_API_KEY', '')
        instance = os.environ.get('EVOLUTION_INSTANCIA_ENVIO', 'descontos_envio')
        if not base_url or not api_key:
            self.stderr.write(self.style.ERROR('EVOLUTION_BASE_URL/EVOLUTION_API_KEY ausentes no ambiente.'))
            return

        state = _load_state(state_path)
        processed_ids = set(state.get('processed_ids', []))

        try:
            messages = _fetch_recent_messages(base_url, api_key, instance, group_jid)
        except requests.RequestException as exc:
            self.stderr.write(self.style.ERROR(f'Falha ao consultar Evolution: {exc}'))
            return

        amazon_tag = _resolve_amazon_tag()
        ml_tag = os.environ.get('ML_AFFILIATE_TAG', '')
        ml_cookie = os.environ.get('ML_COOKIE', '')
        ml_csrf = os.environ.get('ML_CSRF_TOKEN', '')

        new_processed_ids: list[str] = []
        sent = 0
        for message in messages:
            message_id = str(message.get('key', {}).get('id') or '')
            if not message_id or message_id in processed_ids:
                continue
            if message.get('key', {}).get('fromMe'):
                # nunca reagir à própria resposta do bot (evita loop)
                new_processed_ids.append(message_id)
                continue

            text = _extract_text(message)
            links = extract_marketplace_links(text)
            if not links:
                new_processed_ids.append(message_id)
                continue

            results = [
                build_quick_affiliate_link(
                    url,
                    marketplace,
                    ml_affiliate_tag=ml_tag,
                    ml_cookie=ml_cookie,
                    ml_csrf=ml_csrf,
                    amazon_affiliate_tag=amazon_tag,
                )
                for url, marketplace in links
            ]
            ok_links = [result.affiliate_url for result in results if result.ok]
            failed = [result for result in results if not result.ok]

            if not ok_links:
                for result in failed:
                    log.warning(
                        'family_links.build_failed url=%s marketplace=%s erro=%s',
                        result.original_url, result.marketplace, result.error_code,
                    )
                if not dry_run:
                    enviar_alerta_operador(
                        'Link de afiliado não pôde ser gerado para o grupo "James" '
                        f'(mensagem {message_id}): {", ".join(r.error_code for r in failed)}.',
                        categoria='family_links_falha',
                    )
                new_processed_ids.append(message_id)
                continue

            reply_text = '\n'.join(ok_links)
            if dry_run:
                self.stdout.write(f'[dry-run] responderia à mensagem {message_id}:\n{reply_text}')
                continue

            if is_distribution_silenced():
                self.stdout.write(f'Janela de silêncio ativa — mensagem {message_id} fica pendente para o próximo ciclo.')
                continue  # não marca como processada: tenta de novo no próximo poll

            try:
                result = WhatsAppClient().send_message('James', reply_text)
            except WhatsAppClientError as exc:
                self.stderr.write(self.style.ERROR(f'Falha ao enviar resposta: {exc}'))
                enviar_alerta_operador(
                    f'Falha ao responder link de afiliado no grupo "James": {exc}',
                    categoria='family_links_envio_falhou',
                )
                continue  # não marca como processada: tenta de novo no próximo poll

            if not result.success:
                self.stderr.write(self.style.ERROR(f'Evolution não confirmou o envio: {result.error_message}'))
                continue  # idem: tenta de novo

            sent += 1
            new_processed_ids.append(message_id)
            self.stdout.write(self.style.SUCCESS(f'Respondido ({len(ok_links)} link(s)) para a mensagem {message_id}.'))

        if dry_run:
            return

        if new_processed_ids:
            processed_ids.update(new_processed_ids)
            _save_state(state_path, {'processed_ids': _trim(processed_ids)})

        if sent == 0:
            self.stdout.write('Nenhum link novo para responder.')


def _resolve_amazon_tag() -> str:
    try:
        marketplace = Marketplace.objects.filter(code='amazon').first()
    except Exception:  # noqa: BLE001 - DB pode não estar pronta em alguns contextos de teste
        marketplace = None
    if marketplace and marketplace.affiliate_tag:
        return marketplace.affiliate_tag
    return getattr(settings, 'AMAZON_AFFILIATE_TAG', '')


def _fetch_recent_messages(base_url: str, api_key: str, instance: str, group_jid: str) -> list[dict]:
    response = requests.post(
        f'{base_url}/chat/findMessages/{instance}',
        headers={'apikey': api_key, 'Content-Type': 'application/json'},
        json={'where': {'key': {'remoteJid': group_jid}}, 'limit': MAX_MESSAGES_PER_POLL},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    records = (payload or {}).get('messages', {}).get('records', [])
    return records if isinstance(records, list) else []


def _extract_text(message: dict) -> str:
    body = message.get('message') or {}
    if isinstance(body.get('conversation'), str):
        return body['conversation']
    extended = body.get('extendedTextMessage')
    if isinstance(extended, dict) and isinstance(extended.get('text'), str):
        return extended['text']
    for key in ('imageMessage', 'videoMessage', 'documentMessage'):
        media = body.get(key)
        if isinstance(media, dict) and isinstance(media.get('caption'), str):
            return media['caption']
    return ''


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def _trim(ids: set[str]) -> list[str]:
    ordered = list(ids)
    if len(ordered) > MAX_PROCESSED_IDS_KEPT:
        ordered = ordered[-MAX_PROCESSED_IDS_KEPT:]
    return ordered
