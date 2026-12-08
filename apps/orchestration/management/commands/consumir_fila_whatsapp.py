import logging

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.analytics.services.alertas import enviar_alerta_operador
from apps.curation.models import CurationRun
from apps.curation.services.curated_batch_reader import get_ready_curated_batch
from apps.curation.services.message_builder import build_curated_offer_message, get_final_url
from apps.distribution.models import SocialChannel
from apps.distribution.services.delivery import (
    SessaoIndisponivelError,
    deliver_curated_item_to_whatsapp,
    get_whatsapp_session_status,
)
from apps.distribution.services.whatsapp_client import WhatsAppClientError
from apps.group_sourcing.services.config import groups_strategy_active
from apps.orchestration.services.scheduler import apply_channel_cadence


log = logging.getLogger(__name__)

DEFAULT_CHANNEL_CODE = 'whatsapp_main'
PRODUCTION_WHATSAPP_TARGET = 'descontos.bot'
PRODUCTION_WHATSAPP_CHANNEL_CODES = {'whatsapp_principal'}
AI_PRODUCTION_CONFIRMATION = 'CONFIRM_AI_PRODUCTION'


class Command(BaseCommand):
    help = (
        'Consome o lote de curadoria IA já pronto (CuratedBatch status=ready) e envia ao '
        'WhatsApp: é SÓ a metade "consumo/envio" do fluxo desacoplado da Sprint 3 - Tarefa '
        '3.3. O `run_bot` continua responsável por coletar (scraping) e preparar o lote '
        '(prepare_ai_curation_batch); quando a Setting `usa_fila_desacoplada` está ligada, '
        'ele para depois de preparar, e este comando passa a ser quem lê o lote pronto '
        '(get_ready_curated_batch) e chama deliver_curated_item_to_whatsapp por item — a '
        'mesma lógica que hoje roda embutida em run_bot._run_ai_curation_cycle. Aplica o '
        'mesmo teto de cadência do run_bot (achado 2026-07-21: sem isso, um timer periódico '
        'drena o lote inteiro de uma vez). '
        'Instalado via scripts/consumir-fila-whatsapp-v2.{service,timer} (nome com sufixo '
        '"-v2" de propósito — ver comentário no .service; "consumir-fila-whatsapp" sem '
        'sufixo ficou com estado systemd corrompido nesta máquina, não reciclar).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--channel',
            default=DEFAULT_CHANNEL_CODE,
            help='Código do SocialChannel WhatsApp alvo. Padrão: homologação (whatsapp_main).',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=None,
            help='Máximo de itens do lote curado consumidos nesta execução.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Lista os itens do lote pronto e imprime a mensagem sem enviar nada e sem marcar consumo.',
        )
        parser.add_argument(
            '--confirm-ai-production',
            default='',
            help='Confirma envio assistido em produção. Valor exigido: CONFIRM_AI_PRODUCTION.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        limit = options['limit']
        if limit is not None and limit < 1:
            raise CommandError('--limit deve ser maior que zero.')

        channel = self._get_channel(options['channel'])
        if not dry_run:
            self._validate_channel_for_real_delivery(channel)
            self._validate_ai_production_confirmation(channel, options['confirm_ai_production'])

        allowed_modes = (
            [CurationRun.Mode.DRY_RUN] if dry_run else [CurationRun.Mode.HOMOLOG, CurationRun.Mode.PRODUCTION]
        )
        self._consume_ready_batch(channel=channel, dry_run=dry_run, limit=limit, allowed_modes=allowed_modes)

    def _consume_ready_batch(
        self,
        *,
        channel: SocialChannel,
        dry_run: bool,
        limit: int | None,
        allowed_modes: list[str] | None,
    ) -> None:
        result = get_ready_curated_batch(channel, allowed_modes=allowed_modes)
        if not dry_run and channel.code in PRODUCTION_WHATSAPP_CHANNEL_CODES and groups_strategy_active():
            # 2026-12-08: só uma estratégia publica no grupo principal por vez.
            self.stdout.write(self.style.WARNING('Estratégia de grupos ativa (offer_strategy=groups): lote do catalog não é consumido.'))
            log.info('consumir_fila_whatsapp.groups_strategy_active channel=%s', channel.code)
            return
        if not result.has_batch:
            self.stdout.write(self.style.WARNING(result.reason or 'Nenhum lote curado pronto.'))
            log.info('consumir_fila_whatsapp.paused channel=%s reason=%s', channel.code, result.reason)
            return

        batch = result.batch
        items = result.items
        items = self._apply_channel_cadence(
            channel=channel,
            items=items,
            requested_limit=limit,
        )
        mode = 'dry_run' if dry_run else 'homologação/envio real'
        self.stdout.write(f'Consumo da fila desacoplada em {mode}')
        self.stdout.write(f'Canal: {channel.name} ({channel.code})')
        self.stdout.write(f'Lote curado #{batch.id}: run={batch.run_id}; itens={len(items)}')

        if not items:
            self.stdout.write(self.style.WARNING('Lote curado sem itens pendentes após aplicação do limite.'))
            return

        if not dry_run and not self._check_whatsapp_session():
            return

        for index, item in enumerate(items, start=1):
            offer = item.offer
            self.stdout.write('')
            self.stdout.write(self.style.SUCCESS(f'Oferta curada {index}/{len(items)}'))
            self.stdout.write(f'Marketplace: {offer.marketplace.name}')
            self.stdout.write(f'Link final: {get_final_url(offer, channel)}')
            self.stdout.write(f'Título: {item.final_title}')
            self.stdout.write('Mensagem:')
            self.stdout.write(build_curated_offer_message(item, channel))

            if dry_run:
                continue

            try:
                delivery_result = deliver_curated_item_to_whatsapp(item=item, channel=channel)
            except SessaoIndisponivelError as exc:
                self.stdout.write(
                    self.style.ERROR(f'Sessão do WhatsApp caiu durante o envio: {exc}'),
                )
                log.error(
                    'whatsapp_session.dropped_mid_batch offer_id=%s item_id=%s motivo=%s',
                    offer.id, item.id, exc,
                )
                enviar_alerta_operador(
                    f'Sessão do WhatsApp caiu durante o consumo do lote curado #{batch.id} '
                    f'(canal "{channel.code}", oferta #{offer.id}, item #{item.id}). Consumo '
                    f'interrompido; os itens restantes seguem pendentes no lote. Motivo: {exc}',
                    categoria='whatsapp_sessao_indisponivel',
                )
                break
            delivery = delivery_result.delivery
            self.stdout.write(
                f'Entrega: {delivery.delivery_status} '
                f'(id={delivery.id}, externo={delivery.external_message_id or "-"})',
            )
            if delivery.error_message:
                self.stdout.write(self.style.WARNING(delivery.error_message))

        self.stdout.write('')
        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    'dry_run ativo: nenhuma mensagem real foi enviada e nenhuma entrega foi gravada.',
                ),
            )
        else:
            sent_count = sum(1 for item in items if item.send_status == item.SendStatus.SENT)
            self.stdout.write(self.style.SUCCESS(f'Enviadas {sent_count}/{len(items)} com curadoria IA.'))
        log.info(
            'consumir_fila_whatsapp.cycle_finished batch_id=%s items=%s dry_run=%s',
            batch.id, len(items), dry_run,
        )

    def _apply_channel_cadence(
        self,
        *,
        channel: SocialChannel,
        items: list,
        requested_limit: int | None = None,
    ) -> list:
        """Mesmo teto/piso de cadência do `run_bot` (achado 2026-07-21): sem isso,
        este comando rodando num timer periódico drena o lote inteiro a cada
        disparo em vez de respeitar o ritmo configurado por ciclo — foi o que
        causou envio em rajada real na primeira ativação do timer (então chamado
        `consumir-fila-whatsapp.timer`; ver scripts/consumir-fila-whatsapp-v2.service
        sobre a renomeação).
        """
        result = apply_channel_cadence(items, requested_limit=requested_limit)
        if result.capped:
            self.stdout.write(
                self.style.WARNING(
                    f'Cadência: lote reduzido de {result.total} para {len(result.items)} '
                    f'(teto configurado: {result.limit}/ciclo, canal={channel.code}).',
                ),
            )
            log.info(
                'channel_cadence.capped canal=%s total=%s teto=%s',
                channel.code, result.total, result.limit,
            )
        elif result.below_floor:
            log.info(
                'channel_cadence.below_floor canal=%s total=%s piso=%s',
                channel.code, result.total, result.floor,
            )
        return result.items

    def _check_whatsapp_session(self) -> bool:
        """Checa a sessão do WhatsApp uma única vez antes de iniciar o consumo do lote.

        Mesma lógica de guarda usada em run_bot._check_whatsapp_session (achado C3):
        se a sessão já está indisponível, não iteramos os itens nem marcamos nada
        como falho — os itens seguem `pendente` no lote para o próximo ciclo deste
        comando.

        Achado A2 (2026-08-18): abortar em silêncio significava que o consumo
        parava e ninguém ficava sabendo até alguém abrir o log.
        """
        try:
            status = get_whatsapp_session_status()
        except WhatsAppClientError as exc:
            self.stdout.write(self.style.ERROR(f'Sessão do WhatsApp indisponível: {exc}'))
            log.error('whatsapp_session.precheck_failed motivo=%s', exc)
            enviar_alerta_operador(
                f'Consumo da fila desacoplada abortado antes do envio: sessão do '
                f'WhatsApp indisponível. Motivo: {exc}',
                categoria='whatsapp_sessao_indisponivel',
            )
            return False
        if not status.connected:
            self.stdout.write(
                self.style.ERROR(
                    'Sessão do WhatsApp não conectada. Consumo abortado antes do envio; '
                    'os itens continuam pendentes no lote para a próxima execução.',
                ),
            )
            log.error('whatsapp_session.precheck_failed motivo=nao_conectado')
            enviar_alerta_operador(
                'Consumo da fila desacoplada abortado antes do envio: sessão do WhatsApp '
                'não conectada. Os itens continuam pendentes no lote.',
                categoria='whatsapp_sessao_indisponivel',
            )
            return False
        return True

    def _get_channel(self, code: str) -> SocialChannel:
        try:
            return SocialChannel.objects.get(code=code, is_enabled=True)
        except SocialChannel.DoesNotExist as exc:
            raise CommandError(f'Canal ativo "{code}" não encontrado.') from exc

    def _validate_channel_for_real_delivery(self, channel: SocialChannel) -> None:
        if settings.ALLOW_PRODUCTION_WHATSAPP_SEND:
            return

        if channel.target.strip().lower() != PRODUCTION_WHATSAPP_TARGET:
            return

        raise CommandError(
            (
                'Envio real para o grupo de produção "descontos.bot" está bloqueado. '
                f'Use o canal "{DEFAULT_CHANNEL_CODE}" para homologação ou defina '
                'ALLOW_PRODUCTION_WHATSAPP_SEND=true quando produção for liberada.'
            ),
        )

    def _validate_ai_production_confirmation(self, channel: SocialChannel, confirmation: str) -> None:
        is_production_channel = (
            channel.code in PRODUCTION_WHATSAPP_CHANNEL_CODES
            or channel.target.strip().lower() == PRODUCTION_WHATSAPP_TARGET
        )
        if not is_production_channel:
            return
        if confirmation == AI_PRODUCTION_CONFIRMATION:
            return
        raise CommandError(
            '--confirm-ai-production CONFIRM_AI_PRODUCTION é obrigatório para envio IA em produção.',
        )
