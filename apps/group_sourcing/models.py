"""Estratégia de grupos (2026-12-08): oferta descoberta nos grupos/canais de
promoção, verificada no marketplace e publicada com o nosso link de afiliado.

Um `GroupOfferCandidate` por produto equivalente por dia (BRT). A chave é o
identificador do anúncio no marketplace (`MLB...` no Mercado Livre, ASIN na
Amazon): mesma chave = mesmo produto e mesma variante. É essa unicidade que
garante "a mesma oferta vista em vários grupos sai no máximo 1x por dia".
"""

from django.db import models

from apps._base.models import TimestampedModel


class GroupOfferCandidate(TimestampedModel):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendente'
        FILTERED = 'filtered', 'Filtrada'
        DEFERRED = 'deferred', 'Adiada'
        PUBLISHED = 'published', 'Publicada'
        SKIPPED = 'skipped', 'Ignorada no envio'
        FAILED = 'failed', 'Falhou'

    day = models.DateField('dia (BRT)')
    marketplace_code = models.CharField('marketplace', max_length=40)
    item_key = models.CharField(
        'chave do produto',
        max_length=64,
        help_text='ID do anúncio no marketplace (MLB... ou ASIN). Mesma chave = mesmo produto e variante.',
    )
    offer = models.ForeignKey(
        'offers.Offer',
        verbose_name='oferta',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='group_candidates',
    )
    title = models.CharField('título', max_length=500, blank=True)
    category_code = models.CharField('categoria', max_length=60, blank=True)
    family_key = models.CharField('família de produto', max_length=120, blank=True)

    source_count = models.PositiveIntegerField('fontes distintas', default=0)
    source_names = models.JSONField('fontes', default=list, blank=True)
    message_count = models.PositiveIntegerField('mensagens', default=0)
    first_seen_at = models.DateTimeField('primeira divulgação', null=True, blank=True)
    last_seen_at = models.DateTimeField('última divulgação', null=True, blank=True)
    announced_price = models.DecimalField('preço anunciado no grupo', max_digits=12, decimal_places=2, null=True, blank=True)
    announced_with_coupon = models.BooleanField('anúncio com cupom', default=False)

    verified_price = models.DecimalField('preço verificado', max_digits=12, decimal_places=2, null=True, blank=True)
    original_price = models.DecimalField('preço original', max_digits=12, decimal_places=2, null=True, blank=True)
    discount_pct = models.DecimalField('desconto (%)', max_digits=6, decimal_places=2, null=True, blank=True)
    verified_at = models.DateTimeField('verificado em', null=True, blank=True)
    coupon_json = models.JSONField('cupom', default=dict, blank=True)

    history_json = models.JSONField('histórico de preço', default=dict, blank=True)
    history_limitation = models.CharField('limitação do histórico', max_length=300, blank=True)
    score = models.DecimalField('score', max_digits=7, decimal_places=2, default=0)

    affiliate_url = models.URLField('link de afiliado', max_length=1500, blank=True)
    affiliate_validated = models.BooleanField('link validado', default=False)
    affiliate_validation = models.CharField('validação do link', max_length=300, blank=True)

    status = models.CharField('status', max_length=20, choices=Status.choices, default=Status.PENDING)
    status_reason = models.CharField('motivo', max_length=300, blank=True)
    delivery = models.ForeignKey(
        'distribution.Delivery',
        verbose_name='entrega',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='group_candidates',
    )
    published_at = models.DateTimeField('publicado em', null=True, blank=True)
    latency_seconds = models.PositiveIntegerField(
        'latência (s)',
        null=True,
        blank=True,
        help_text='Da primeira divulgação nos grupos até a nossa publicação.',
    )

    class Meta:
        ordering = ['-day', '-score']
        constraints = [
            models.UniqueConstraint(
                fields=['day', 'marketplace_code', 'item_key'],
                name='unique_group_offer_candidate_day_item',
            ),
        ]
        indexes = [
            models.Index(fields=['status', 'day']),
            models.Index(fields=['marketplace_code', 'item_key']),
        ]
        verbose_name = 'oferta da estratégia de grupos'
        verbose_name_plural = 'ofertas da estratégia de grupos'

    def __str__(self):
        return f'{self.day} {self.marketplace_code}:{self.item_key} ({self.status})'
