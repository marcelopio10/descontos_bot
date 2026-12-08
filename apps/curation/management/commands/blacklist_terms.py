"""Gerencia a blacklist operacional (Setting `blacklist_terms`) com saída JSON.

Usado pela página de controle da Central Hermes. Termos de segurança fixos
(adulto, arma, livro, tabaco, medicamento) são listados como bloqueados e não
podem ser removidos por aqui.
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.curation.services.blacklist import (
    BLACKLIST_SETTING_KEY,
    DEFAULT_BLACKLIST_TERMS,
    SAFETY_BLACKLIST_TERMS,
    _normalize_terms,
    _strip_accents,
    _term_matches,
    is_valid_blacklist_term,
)
from apps.curation.services.safety_gate import CATEGORY_TERMS, normalize_text
from apps.curation.services.settings import get_json_setting
from apps.offers.models import Offer
from apps.panel.models import Setting

AUDIT_LOG = Path('runtime/blacklist/audit.jsonl')
MAX_TERM_LENGTH = 80
PREVIEW_DAYS = 7


class Command(BaseCommand):
    help = 'Lista, adiciona, remove ou simula termos da blacklist operacional (saída JSON).'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['list', 'add', 'remove', 'preview', 'clean'])
        parser.add_argument('--term', default='')
        parser.add_argument('--actor', default='central-hermes')
        parser.add_argument('--apply', action='store_true', help='clean: grava a limpeza (padrão é só simular).')

    def handle(self, *args, **options):
        action = options['action']
        term = normalize_text(options['term'])
        if action in ('add', 'preview'):
            if not is_valid_blacklist_term(term):
                raise CommandError('Termo inválido: use de 3 a 80 caracteres, até 6 palavras, sem códigos ou instruções.')
        elif action == 'remove':
            if not term or len(term) > MAX_TERM_LENGTH:
                raise CommandError('Termo inválido: use de 3 a 80 caracteres.')

        if action == 'list':
            payload = self._list()
        elif action == 'clean':
            payload = self._clean(apply=options['apply'], actor=options['actor'])
        elif action == 'preview':
            payload = {'term': term, 'impact': self._impact(term)}
        elif action == 'add':
            payload = self._add(term, options['actor'])
        else:
            payload = self._remove(options['term'].strip().lower() or term, options['actor'])
        self.stdout.write(json.dumps(payload, ensure_ascii=False))

    def _current_terms(self) -> list[str]:
        raw = get_json_setting(BLACKLIST_SETTING_KEY, list(DEFAULT_BLACKLIST_TERMS))
        if not isinstance(raw, (list, tuple)):
            raw = list(DEFAULT_BLACKLIST_TERMS)
        return list(_normalize_terms(tuple(raw)))

    def _locked_terms(self) -> dict[str, list[str]]:
        locked = {'seguranca': sorted(_normalize_terms(SAFETY_BLACKLIST_TERMS))}
        for category, terms in CATEGORY_TERMS.items():
            locked[category] = sorted({normalize_text(term) for term in terms})
        locked['livro'] = ['detecção automática (ISBN, categoria, formato, título, subtítulo Amazon sem número)']
        return locked

    def _list(self) -> dict:
        terms = self._current_terms()
        return {
            'editable_terms': sorted(terms),
            'locked_terms': self._locked_terms(),
            'recent_changes': _read_audit(limit=30),
            'generated_at': timezone.now().isoformat(),
        }

    def _add(self, term: str, actor: str) -> dict:
        with transaction.atomic():
            terms = self._current_terms()
            if term in terms:
                return {'status': 'unchanged', 'term': term, 'message': 'Termo já está na blacklist.'}
            terms.append(term)
            self._save(terms)
        impact = self._impact(term)
        _append_audit({'action': 'add', 'term': term, 'actor': actor, 'impact_7d': impact['count']})
        return {'status': 'added', 'term': term, 'impact': impact}

    def _remove(self, term: str, actor: str) -> dict:
        locked = {value for values in self._locked_terms().values() for value in values}
        if term in locked or normalize_text(term) in locked:
            raise CommandError('Termo de segurança fixo: não pode ser removido pelo painel.')
        with transaction.atomic():
            terms = self._current_terms()
            # Aceita o valor como está gravado (termos antigos têm '_' e ':')
            # e também a forma normalizada que o painel envia.
            target = term if term in terms else normalize_text(term)
            if target not in terms:
                return {'status': 'unchanged', 'term': term, 'message': 'Termo não está na blacklist editável.'}
            terms.remove(target)
            self._save(terms)
        _append_audit({'action': 'remove', 'term': target, 'actor': actor})
        return {'status': 'removed', 'term': target}

    def _clean(self, *, apply: bool, actor: str) -> dict:
        """Remove códigos de ação gravados como termo, só se não casam com nenhum título."""
        terms = self._current_terms()
        invalid = [term for term in terms if not is_valid_blacklist_term(term)]
        cutoff = timezone.now() - timedelta(days=30)
        haystacks = [
            _haystack_raw(offer)
            for offer in Offer.objects.filter(last_seen_at__gte=cutoff).only('title', 'normalized_title').iterator()
        ]
        removable, kept = [], []
        for term in invalid:
            # Casamento mais amplo dos dois filtros em uso: palavra inteira
            # (is_blacklisted) e substring (apply_blacklist_exclusion legado).
            if any(term in haystack or _term_matches(term, haystack) for haystack in haystacks):
                kept.append(term)
            else:
                removable.append(term)
        if apply and removable:
            with transaction.atomic():
                current = [term for term in self._current_terms() if term not in set(removable)]
                self._save(current)
            _append_audit({'action': 'clean', 'term': f'{len(removable)} códigos inválidos', 'actor': actor})
        return {
            'status': 'applied' if apply else 'dry_run',
            'total_terms': len(terms),
            'invalid': len(invalid),
            'removed' if apply else 'removable': removable,
            'kept_because_matches_titles': kept,
            'offers_checked_30d': len(haystacks),
        }

    def _save(self, terms: list[str]) -> None:
        Setting.objects.update_or_create(
            key=BLACKLIST_SETTING_KEY,
            defaults={
                'value': json.dumps(sorted(set(terms)), ensure_ascii=False),
                'description': 'Termos bloqueados na seleção de ofertas (editável pela Central Hermes).',
            },
        )

    def _impact(self, term: str) -> dict:
        cutoff = timezone.now() - timedelta(days=PREVIEW_DAYS)
        matches = []
        count = 0
        queryset = Offer.objects.filter(last_seen_at__gte=cutoff).only('id', 'title', 'normalized_title')
        for offer in queryset.iterator():
            haystack = normalize_text(f'{offer.title or ""} {offer.normalized_title or ""}')
            if _term_matches(term, haystack):
                count += 1
                if len(matches) < 8:
                    matches.append(offer.title[:100])
        return {'window_days': PREVIEW_DAYS, 'count': count, 'examples': matches}


def _haystack_raw(offer) -> str:
    raw = f'{offer.title or ""} {offer.normalized_title or ""}'
    # Com e sem acento: o icontains do SQLite compara o texto original.
    return f'{raw.lower()} {_strip_accents(raw).lower()}'


def _append_audit(entry: dict) -> None:
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {'at': timezone.now().isoformat(), **entry}
    with AUDIT_LOG.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + '\n')


def _read_audit(limit: int) -> list[dict]:
    if not AUDIT_LOG.exists():
        return []
    lines = AUDIT_LOG.read_text(encoding='utf-8').splitlines()[-limit:]
    entries = []
    for line in reversed(lines):
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries
