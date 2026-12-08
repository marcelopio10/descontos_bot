import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.market_intel.services.ingestion import import_observed_messages
from apps.market_intel.services.whatsapp_observer_client import (
    WhatsAppObserverClient,
    WhatsAppObserverClientError,
)


class Command(BaseCommand):
    help = 'Coleta mensagens observadas dos grupos WhatsApp allowlisted via wa_service.'

    def add_arguments(self, parser):
        parser.add_argument('--base-url', default=None)
        parser.add_argument('--timeout', type=int, default=30)
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument(
            '--from-file',
            default='',
            help='Importa o JSON gravado por `wa_service/dist/observer_once.js collect` em vez de chamar o serviço.',
        )

    def handle(self, *args, **options):
        if options['from_file']:
            payload = self._read_file(Path(options['from_file']))
        else:
            client = WhatsAppObserverClient(base_url=options['base_url'], timeout=options['timeout'])
            try:
                payload = client.collect()
            except WhatsAppObserverClientError as exc:
                raise CommandError(str(exc)) from exc

        messages_count = len(payload.get('messages') or [])
        if options['dry_run']:
            self.stdout.write(self.style.SUCCESS(f'dry-run: {messages_count} mensagens recebidas do observer.'))
            return

        result = import_observed_messages(payload)
        self.stdout.write(
            self.style.SUCCESS(
                'observer importado: '
                f"created={result['created']} updated={result['updated']} skipped={result['skipped']}"
            )
        )

    def _read_file(self, path: Path) -> dict:
        if not path.is_file():
            raise CommandError(f'Arquivo do observer não encontrado: {path}')
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f'Arquivo do observer inválido: {path}') from exc
        if not isinstance(payload, dict):
            raise CommandError(f'Arquivo do observer inválido: {path}')
        return payload
