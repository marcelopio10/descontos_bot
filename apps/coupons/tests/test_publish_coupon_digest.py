from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

COMMAND = 'apps.coupons.management.commands.publish_coupon_digest'


class PublishCouponDigestCommandTests(SimpleTestCase):
    def _run(self, report):
        with mock.patch(f'{COMMAND}.run_digest', return_value=report), \
                mock.patch(f'{COMMAND}.enviar_alerta_operador') as alerta:
            try:
                call_command('publish_coupon_digest', stdout=mock.MagicMock())
                error = None
            except CommandError as exc:
                error = exc
        return alerta, error

    def test_canal_com_falha_alerta_e_sai_com_erro(self):
        alerta, error = self._run({
            'slot': '2026-11-06 09:55', 'message': 'post',
            'deliveries': [
                {'channel': 'telegram_main', 'status': 'sent', 'error': ''},
                {'channel': 'whatsapp_principal', 'status': 'failed', 'error': 'Evolution API HTTP 500'},
            ],
        })
        self.assertIsNotNone(error)
        self.assertIn('whatsapp_principal', str(error))
        alerta.assert_called_once()
        texto = alerta.call_args.args[0]
        self.assertIn('whatsapp_principal: Evolution API HTTP 500', texto)
        self.assertNotIn('telegram_main', texto)
        self.assertEqual(alerta.call_args.kwargs['categoria'], 'coupon_digest_falhou')

    def test_todos_enviados_nao_alerta(self):
        alerta, error = self._run({
            'slot': 's', 'deliveries': [{'channel': 'telegram_main', 'status': 'sent', 'error': ''}],
        })
        self.assertIsNone(error)
        alerta.assert_not_called()

    def test_pulado_sem_entregas_nao_alerta(self):
        alerta, error = self._run({'slot': 's', 'skipped': 'menos de 3 cupons novos neste horário'})
        self.assertIsNone(error)
        alerta.assert_not_called()
