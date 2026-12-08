import json
import os
from datetime import date, datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.social_posts.services import social_promo

DEFAULT_PUBLISHER = Path.home() / '.local/share/social-publisher/venv/bin/social-publisher'


class Command(BaseCommand):
    help = ('Gera o carrossel de divulgação do grupo com as ofertas reais enviadas hoje '
            '(somente leitura no banco) e, com --enqueue, enfileira no social-publisher às 19h.')

    def add_arguments(self, parser):
        parser.add_argument('--date', help='AAAA-MM-DD (padrão: hoje em Brasília)')
        parser.add_argument('--db', help='SQLite de produção (aberto em mode=ro); padrão: o do projeto')
        parser.add_argument('--output', help='Diretório raiz dos pacotes (padrão: runtime/social_promo)')
        parser.add_argument('--enqueue', action='store_true',
                            help='Enfileira o pacote do dia (gera antes se ainda não existir)')
        parser.add_argument('--hour', type=int, default=social_promo.PUBLISH_HOUR)
        parser.add_argument('--publisher', default=os.environ.get('SOCIAL_PUBLISHER_BIN', str(DEFAULT_PUBLISHER)))

    def handle(self, *args, **options):
        day = date.fromisoformat(options['date']) if options['date'] else datetime.now(social_promo.TZ).date()
        db_path = options['db'] or settings.DATABASES['default']['NAME']
        output = Path(options['output'] or Path(settings.BASE_DIR) / 'runtime' / 'social_promo')
        folder = output / day.isoformat()
        try:
            if (folder / 'manifest.json').exists():
                manifest = social_promo.verify_package(folder)
            else:
                brand = social_promo.publisher_brand(options['publisher'])
                folder, manifest = social_promo.generate(db_path, day, output, brand.get('whatsapp_invite_url'))
            result = {'date': day.isoformat(), 'folder': str(folder),
                      'offers': [o['id'] for o in manifest['offers']], 'refused': len(manifest['refusals']),
                      'queued': manifest.get('queued')}
            if options['enqueue'] and not manifest.get('queued'):
                result['queued'] = social_promo.enqueue(folder, options['publisher'], output, options['hour'])
        except social_promo.PromoError as error:
            raise CommandError(f'Divulgação do grupo não gerada: {error}') from None
        self.stdout.write(json.dumps(result, ensure_ascii=False))
