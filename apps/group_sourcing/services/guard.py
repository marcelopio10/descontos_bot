"""Guarda de fonte seca da estratégia de grupos.

A fonte principal (janela do observer no número pessoal do dono) entrega as
mensagens em rajadas: dias inteiros sem nada e depois milhares de uma vez
(medido em 2026-12-01..08). Com a estratégia de grupos ativa, fonte seca =
grupo principal mudo. Esta guarda mede o tempo desde a última publicação dentro
da janela aberta e, passado o limite, alerta o operador e devolve a publicação
ao catalog (rotina anterior), registrando o motivo na Setting.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime, timedelta

from django.utils import timezone

from apps.analytics.services.alertas import enviar_alerta_operador
from apps.distribution.services.execution_window import SILENCE_END, is_distribution_silenced
from apps.group_sourcing.models import GroupOfferCandidate
from apps.group_sourcing.services.config import (
    STRATEGY_CATALOG,
    STRATEGY_SETTING,
    GroupCadence,
)
from apps.panel.models import Setting

log = logging.getLogger(__name__)


def check_dry_source(cadence: GroupCadence, result) -> str:
    if result.sent or is_distribution_silenced():
        return ''
    now = timezone.localtime()
    opened = now.replace(hour=SILENCE_END.hour, minute=SILENCE_END.minute, second=0, microsecond=0)
    last = (
        GroupOfferCandidate.objects.filter(status=GroupOfferCandidate.Status.PUBLISHED)
        .order_by('-published_at').values_list('published_at', flat=True).first()
    )
    reference = max(opened, timezone.localtime(last)) if last else opened
    idle = now - reference
    if idle < timedelta(minutes=cadence.dry_fallback_minutes):
        return ''

    pending = GroupOfferCandidate.objects.filter(
        day=now.date(), status__in=[GroupOfferCandidate.Status.PENDING, GroupOfferCandidate.Status.DEFERRED],
    ).count()
    motive = (
        f'{int(idle.total_seconds() // 60)} min sem publicar no grupo (desde {reference:%H:%M}); '
        f'candidatos pendentes={pending}; último motivo de parada: {result.stop_reason or "nenhum candidato publicável"}'
    )
    if not cadence.auto_fallback:
        enviar_alerta_operador(f'Estratégia de grupos parada: {motive}. Fallback automático desligado.', categoria='estrategia_grupos_seca')
        return f'alerta enviado (sem fallback): {motive}'

    Setting.objects.update_or_create(
        key=STRATEGY_SETTING,
        defaults={
            'value': STRATEGY_CATALOG,
            'description': f'Fallback automático da estratégia de grupos em {now:%d/%m %H:%M}: {motive}',
        },
    )
    restarted = _restart_run_bot()
    enviar_alerta_operador(
        f'Estratégia de grupos voltou ao catalog automaticamente: {motive}. '
        f'run-bot reiniciado para retomar já: {restarted}. Para voltar: manage.py offer_strategy set groups',
        categoria='estrategia_grupos_fallback',
    )
    log.warning('group_strategy.fallback_to_catalog %s', motive)
    return f'fallback para catalog: {motive}'


def _restart_run_bot() -> str:
    try:
        completed = subprocess.run(
            ['systemctl', '--user', 'restart', 'run-bot.service'],
            capture_output=True, text=True, timeout=60, check=False,
        )
        return 'ok' if completed.returncode == 0 else f'falhou ({completed.stderr.strip()[:120]})'
    except Exception as exc:  # o alerta sai mesmo sem o restart
        return f'falhou ({type(exc).__name__})'
