from unittest.mock import Mock

from django.test import SimpleTestCase

from apps.marketplaces.services.quick_affiliate_links import (
    build_quick_affiliate_link,
    extract_marketplace_links,
)


class Response:
    def __init__(self, status_code=200, payload=None, url=''):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.url = url
        self._payload = payload or {}

    def json(self):
        return self._payload

    def close(self):
        pass


class ExtractMarketplaceLinksTests(SimpleTestCase):
    def test_finds_ml_and_amazon_links_ignores_others(self):
        text = (
            'oi amor olha isso https://www.mercadolivre.com.br/produto-x/p/MLB123456 '
            'e esse tambem https://www.amazon.com.br/dp/B012345678 '
            'e esse grupo aqui https://shopee.com.br/produto-y'
        )
        found = extract_marketplace_links(text)
        self.assertEqual(
            found,
            [
                ('https://www.mercadolivre.com.br/produto-x/p/MLB123456', 'mercadolivre'),
                ('https://www.amazon.com.br/dp/B012345678', 'amazon'),
            ],
        )

    def test_no_links_returns_empty(self):
        self.assertEqual(extract_marketplace_links('bom dia, sem link nenhum'), [])


class BuildQuickAffiliateLinkMercadoLivreTests(SimpleTestCase):
    def _kwargs(self, **overrides):
        base = dict(
            ml_affiliate_tag='tag-ml',
            ml_cookie='cookie',
            ml_csrf='csrf',
            amazon_affiliate_tag='tag-amazon-20',
        )
        base.update(overrides)
        return base

    def test_direct_product_url_builds_affiliate_link(self):
        session = Mock()
        session.post.return_value = Response(200, {'short_url': 'https://meli.la/Abc123'})
        result = build_quick_affiliate_link(
            'https://www.mercadolivre.com.br/produto-x/p/MLB123456',
            'mercadolivre',
            session_factory=lambda: session,
            **self._kwargs(),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.affiliate_url, 'https://meli.la/Abc123')
        self.assertEqual(session.post.call_args.kwargs['json']['url'], 'https://www.mercadolivre.com.br/p/MLB123456')

    def test_shortlink_resolves_redirect_before_building(self):
        session = Mock()
        session.get.return_value = Response(
            200, url='https://www.mercadolivre.com.br/produto-x/p/MLB999',
        )
        session.post.return_value = Response(200, {'short_url': 'https://meli.la/Zzz999'})
        result = build_quick_affiliate_link(
            'https://mercadolivre.com/sec/AbCdEf',
            'mercadolivre',
            session_factory=lambda: session,
            **self._kwargs(),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.affiliate_url, 'https://meli.la/Zzz999')
        self.assertEqual(session.post.call_args.kwargs['json']['url'], 'https://www.mercadolivre.com.br/p/MLB999')

    def test_missing_credentials_fails_without_leaking(self):
        result = build_quick_affiliate_link(
            'https://www.mercadolivre.com.br/produto-x/p/MLB123456',
            'mercadolivre',
            session_factory=lambda: Mock(),
            **self._kwargs(ml_cookie='', ml_csrf=''),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 'credentials_missing')

    def test_unresolvable_product_id_fails_closed(self):
        session = Mock()
        session.get.side_effect = Exception('network down')
        result = build_quick_affiliate_link(
            'https://mercadolivre.com/sec/AbCdEf',
            'mercadolivre',
            session_factory=lambda: session,
            **self._kwargs(),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 'ml_product_id_not_found')


class BuildQuickAffiliateLinkAmazonTests(SimpleTestCase):
    def _kwargs(self, **overrides):
        base = dict(
            ml_affiliate_tag='tag-ml',
            ml_cookie='cookie',
            ml_csrf='csrf',
            amazon_affiliate_tag='tag-amazon-20',
        )
        base.update(overrides)
        return base

    def test_direct_dp_url_builds_sitestripe_link_with_our_tag(self):
        result = build_quick_affiliate_link(
            'https://www.amazon.com.br/dp/B012345678?ref=outro-afiliado',
            'amazon',
            session_factory=lambda: Mock(),
            **self._kwargs(),
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.affiliate_url.startswith('https://www.amazon.com.br/dp/B012345678?'))
        self.assertIn('tag=tag-amazon-20', result.affiliate_url)
        self.assertIn('linkCode=sl2', result.affiliate_url)
        self.assertNotIn('ref=outro-afiliado', result.affiliate_url)

    def test_shortlink_resolves_redirect_then_extracts_asin(self):
        session = Mock()
        session.get.return_value = Response(200, url='https://www.amazon.com.br/dp/B098765432')
        result = build_quick_affiliate_link(
            'https://amzn.to/abc123',
            'amazon',
            session_factory=lambda: session,
            **self._kwargs(),
        )
        self.assertTrue(result.ok)
        self.assertIn('B098765432', result.affiliate_url)
        self.assertIn('tag=tag-amazon-20', result.affiliate_url)

    def test_missing_tag_fails_closed(self):
        result = build_quick_affiliate_link(
            'https://www.amazon.com.br/dp/B0123456789',
            'amazon',
            session_factory=lambda: Mock(),
            **self._kwargs(amazon_affiliate_tag=''),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 'credentials_missing')

    def test_no_asin_found_fails_closed(self):
        session = Mock()
        session.get.return_value = Response(200, url='https://www.amazon.com.br/sem-asin-aqui')
        result = build_quick_affiliate_link(
            'https://amzn.to/sem-asin',
            'amazon',
            session_factory=lambda: session,
            **self._kwargs(),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 'amazon_asin_not_found')
