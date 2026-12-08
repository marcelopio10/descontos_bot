from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from apps.analytics.services.alertas import enviar_alerta_operador
from apps.coupons.services.digest import run_digest


class Command(BaseCommand):
    help = 'Publica o post "Cupons do dia" (central de cupons do ML + códigos vistos em vários grupos).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Monta o post sem gravar nem enviar.')

    def handle(self, *args, **options):
        report = run_digest(dry_run=options['dry_run'])
        message = report.pop('message', '')
        self.stdout.write(json.dumps(report, ensure_ascii=False, default=str))
        if message:
            self.stdout.write('\n' + message)

        # Um canal que falha não pode terminar como sucesso: em 2026-11-06 o post
        # falhou 3 vezes no WhatsApp com o serviço verde e ninguém foi avisado.
        failed = [row for row in report.get('deliveries', []) if row.get('status') != 'sent']
        if failed:
            detalhe = '; '.join(f"{row['channel']}: {row.get('error') or 'falha no envio'}" for row in failed)
            enviar_alerta_operador(
                f'Post "Cupons do dia" ({report.get("slot", "")}) não saiu em '
                f'{len(failed)} canal(is). {detalhe}',
                categoria='coupon_digest_falhou',
            )
            raise CommandError(f'Cupons do dia falhou em: {detalhe}')
