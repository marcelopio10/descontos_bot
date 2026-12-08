from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.distribution.models import Delivery, SocialChannel
from apps.group_sourcing.models import GroupOfferCandidate
from apps.group_sourcing.services import publisher
from apps.group_sourcing.services.config import get_cadence, get_filters
from apps.group_sourcing.services.publisher import mix_order
from apps.group_sourcing.services.selection import today_brt
from apps.marketplaces.models import Marketplace
from apps.offers.models import Offer

MIX = {'amazon': 3, 'mercadolivre': 5}


class MixOrderTests(TestCase):
    def test_oito_vagas_seguidas_dao_3_amazon_e_5_ml(self):
        counts: dict[str, int] = {}
        picks = []
        for _ in range(8):
            code = mix_order(MIX, counts, ['mercadolivre', 'amazon'])[0]
            picks.append(code)
            counts[code] = counts.get(code, 0) + 1
        self.assertEqual(picks.count('amazon'), 3)
        self.assertEqual(picks.count('mercadolivre'), 5)

    def test_loja_atrasada_vem_primeiro(self):
        self.assertEqual(mix_order(MIX, {'mercadolivre': 8}, ['mercadolivre', 'amazon'])[0], 'amazon')

    def test_loja_fora_do_mapa_so_completa(self):
        self.assertEqual(mix_order(MIX, {}, ['shopee', 'mercadolivre', 'amazon'])[-1], 'shopee')
        self.assertEqual(mix_order(MIX, {}, ['shopee']), ['shopee'])


class PublishBatchTests(TestCase):
    def setUp(self):
        self.channel, _ = SocialChannel.objects.get_or_create(
            code='whatsapp_principal',
            defaults={'name': 'WhatsApp principal', 'channel_type': 'whatsapp_group', 'target': 'descontos.bot'},
        )
        self.markets = {
            code: Marketplace.objects.get_or_create(
                code=code, defaults={'name': code, 'base_url': f'https://{code}.example.com', 'is_active': True},
            )[0]
            for code in ('mercadolivre', 'amazon')
        }
        self.filters = get_filters()
        self.cadence = replace(get_cadence(), max_per_run=5, min_per_run=2, max_per_hour=0, max_per_day=0,
                               min_gap_minutes=0, marketplace_mix=MIX, mix_window=8)
        self.sequence = 0

    def _candidate(self, code: str, score: int) -> GroupOfferCandidate:
        self.sequence += 1
        offer = Offer.objects.create(
            marketplace=self.markets[code], external_id=f'{code}-{self.sequence}', title=f'Produto {self.sequence}',
            normalized_title=f'produto {self.sequence}', offer_hash=f'hash-batch-{self.sequence}',
            slug=f'produto-batch-{self.sequence}', current_price=Decimal('50'), original_price=Decimal('100'),
            discount_pct=Decimal('50'), product_url='https://example.com/p', affiliate_url='https://example.com/a',
            image_url='https://example.com/i.jpg', is_active=True, first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        return GroupOfferCandidate.objects.create(
            day=today_brt(), marketplace_code=code, item_key=f'{code}-{self.sequence}', title=offer.title,
            family_key=f'familia-{self.sequence}', score=Decimal(score), offer=offer,
        )

    def _publish(self, ready_ids=None):
        def prepare(candidate, *_args):
            if ready_ids is not None and candidate.id not in ready_ids:
                return None, False
            return {'item': candidate.item_key, 'republish_note': ''}, False

        def deliver(offer, channel):
            delivery = Delivery.objects.create(
                offer=offer, social_channel=channel, message='oferta', delivery_status=Delivery.DeliveryStatus.SENT,
                sent_at=timezone.now(),
            )
            return SimpleNamespace(sent=True, delivery=delivery)

        with mock.patch.object(publisher, 'is_distribution_silenced', return_value=False), \
                mock.patch.object(publisher, 'get_whatsapp_session_status', return_value=SimpleNamespace(connected=True)), \
                mock.patch.object(publisher, '_prepare_candidate', side_effect=prepare), \
                mock.patch.object(publisher, 'deliver_offer_to_channel', side_effect=deliver), \
                mock.patch.object(publisher, 'prepare_amazon_bridge', return_value=False), \
                mock.patch.object(publisher, '_publish_site'):
            return publisher.publish(self.channel, self.filters, self.cadence, send=True)

    def test_lote_de_5_respeita_proporcao_mesmo_com_amazon_de_score_menor(self):
        for score in (110, 105, 100, 95, 90, 85):
            self._candidate('mercadolivre', score)
        for score in (60, 55, 50):
            self._candidate('amazon', score)
        report = self._publish()
        sent = [item['item'].split('-')[0] for item in report.sent]
        self.assertEqual(len(sent), 5)
        self.assertEqual(sent.count('amazon'), 2)
        self.assertEqual(sent.count('mercadolivre'), 3)

    def test_historico_so_de_ml_nao_vira_lote_so_de_amazon(self):
        for score in range(8):
            published = self._candidate('mercadolivre', 200 + score)
            published.status = GroupOfferCandidate.Status.PUBLISHED
            published.published_at = timezone.now()
            published.save()
        for score in (110, 105, 100, 95, 90):
            self._candidate('mercadolivre', score)
        for score in (60, 55, 50, 45, 40):
            self._candidate('amazon', score)
        report = self._publish()
        sent = [item['item'].split('-')[0] for item in report.sent]
        self.assertEqual(sent[:2], ['amazon', 'amazon'])
        self.assertEqual(sent.count('amazon'), 2)
        self.assertEqual(sent.count('mercadolivre'), 3)

    def test_sem_amazon_pronta_o_ml_completa_o_lote(self):
        for score in (110, 105, 100, 95, 90, 85):
            self._candidate('mercadolivre', score)
        self._candidate('amazon', 60)
        ready = set(GroupOfferCandidate.objects.filter(marketplace_code='mercadolivre').values_list('id', flat=True))
        report = self._publish(ready_ids=ready)
        self.assertEqual([item['item'].split('-')[0] for item in report.sent], ['mercadolivre'] * 5)

    def test_abaixo_do_lote_minimo_nada_sai(self):
        only = self._candidate('mercadolivre', 100)
        self._candidate('mercadolivre', 90)
        report = self._publish(ready_ids={only.id})
        self.assertEqual(report.sent, [])
        self.assertIn('lote mínimo', report.stop_reason)
        only.refresh_from_db()
        self.assertEqual(only.status, GroupOfferCandidate.Status.PENDING)
