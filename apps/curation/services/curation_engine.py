"""Seleção do motor de curadoria por Setting (2026-11-03).

`curation_engine=deterministic` troca a preparação do lote em todos os canais
(run_bot e publish_telegram) pela curadoria determinística com IA só nas
legendas. Qualquer outro valor (ou ausência da Setting) mantém a curadoria IA.
Rollback: voltar a Setting para `ai`; não exige reinício, é lida a cada ciclo.
"""
from __future__ import annotations

from apps.curation.services.settings import get_string_setting

ENGINE_SETTING = 'curation_engine'
ENGINE_AI = 'ai'
ENGINE_DETERMINISTIC = 'deterministic'
_DETERMINISTIC_ALIASES = {'deterministic', 'deterministico', 'determinístico'}


def get_curation_engine() -> str:
    value = (get_string_setting(ENGINE_SETTING, ENGINE_AI) or '').strip().lower()
    return ENGINE_DETERMINISTIC if value in _DETERMINISTIC_ALIASES else ENGINE_AI


def deterministic_prepare_args(channel_code: str, *, dry_run: bool) -> list[str]:
    return [
        'prepare_deterministic_batch',
        '--channel',
        channel_code,
        '--mode',
        'dry_run' if dry_run else 'homolog',
    ]
