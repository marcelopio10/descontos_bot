from datetime import datetime, time

from django.utils import timezone


# 2026-11-05: o dono definiu que nada é enviado depois das 23h. Antes a janela
# era 00:00-08:00 e os ciclos que caíam entre 23h e meia-noite enviavam
# normalmente (8 mensagens no WhatsApp às 23:01 de 04/11). A janela agora
# atravessa a meia-noite: bloqueia de 23:00 até 08:00 BRT.
SILENCE_START = time(23, 0)
SILENCE_END = time(8, 0)


def is_silenced_at(moment: datetime) -> bool:
    current = timezone.localtime(moment).time()
    if SILENCE_START <= SILENCE_END:
        return SILENCE_START <= current < SILENCE_END
    return current >= SILENCE_START or current < SILENCE_END


def is_distribution_silenced() -> bool:
    return is_silenced_at(timezone.now())


def get_silence_error_message() -> str:
    return (
        'Distribuição bloqueada pela janela de silêncio '
        f'{SILENCE_START:%H:%M}-{SILENCE_END:%H:%M} BRT.'
    )
