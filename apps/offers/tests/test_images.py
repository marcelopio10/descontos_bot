from unittest import mock

from django.test import SimpleTestCase

from apps.distribution.services.whatsapp_client import WhatsAppClient
from apps.offers.services.images import full_size_image_url


class FullSizeImageUrlTests(SimpleTestCase):
    def test_amazon_search_thumbnail_becomes_1000px(self):
        self.assertEqual(
            full_size_image_url('https://m.media-amazon.com/images/I/51wgNlpJxjL._AC_UL320_.jpg'),
            'https://m.media-amazon.com/images/I/51wgNlpJxjL._AC_SL1000_.jpg',
        )

    def test_other_amazon_size_modifiers_are_replaced(self):
        self.assertEqual(
            full_size_image_url('https://m.media-amazon.com/images/I/71abc+XYZ._AC_SX300_SY300_QL70_ML2_.png'),
            'https://m.media-amazon.com/images/I/71abc+XYZ._AC_SL1000_.png',
        )
        self.assertEqual(
            full_size_image_url('https://images-na.ssl-images-amazon.com/images/I/41x._SS160_.jpg'),
            'https://images-na.ssl-images-amazon.com/images/I/41x._AC_SL1000_.jpg',
        )

    def test_urls_without_size_or_from_other_hosts_are_untouched(self):
        for url in (
            'https://m.media-amazon.com/images/I/51wgNlpJxjL.jpg',
            'https://http2.mlstatic.com/D_Q_NP_2X_892588-MLA113463134832_072026-O.webp',
            'https://example.com/images/I/51wgNlpJxjL._AC_UL320_.jpg',
            '/home/marce/apps/descontos_bot/runtime/img/1.jpg',
            '',
        ):
            self.assertEqual(full_size_image_url(url), url)

    def test_whatsapp_client_sends_the_large_image(self):
        client = WhatsAppClient(base_url='http://127.0.0.1:9999')
        with mock.patch.object(client, '_request', return_value={'success': True, 'message_id': 'x'}) as request:
            client.send_message('grupo', 'oferta', 'https://m.media-amazon.com/images/I/51wgNlpJxjL._AC_UL320_.jpg')
        payload = request.call_args.args[2]
        self.assertEqual(payload['image_url'], 'https://m.media-amazon.com/images/I/51wgNlpJxjL._AC_SL1000_.jpg')
