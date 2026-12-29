"""
La jornada de trabajo empieza a la hora HORA_CORTE_JORNADA y termina a esa misma hora
del día siguiente: lo que ocurre pasada la medianoche pertenece al día anterior.
"""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.utils import timezone


def fecha_jornada(momento=None):
    """Fecha de la jornada a la que pertenece un momento (por defecto, ahora)."""
    if momento is None:
        momento = timezone.now()
    if timezone.is_aware(momento):
        momento = timezone.localtime(momento, timezone.get_default_timezone())
    if momento.hour < settings.HORA_CORTE_JORNADA:
        return momento.date() - timedelta(days=1)
    return momento.date()


def momento_en_jornada(jornada, hora):
    """Fecha y hora real de una hora en punto dentro de una jornada."""
    dia = jornada + timedelta(days=1) if hora < settings.HORA_CORTE_JORNADA else jornada
    return timezone.make_aware(datetime.combine(dia, time(hora)), timezone.get_default_timezone())


def limites_jornadas(desde, hasta):
    """Inicio (incluido) y fin (excluido) del período entre dos jornadas inclusive."""
    corte = settings.HORA_CORTE_JORNADA
    return (
        momento_en_jornada(desde, corte),
        momento_en_jornada(hasta + timedelta(days=1), corte),
    )


def horas_turnos():
    """Horas de inicio de los turnos de una jornada, en orden."""
    madrugada = min(settings.HORA_CIERRE_TURNOS, settings.HORA_CORTE_JORNADA)
    return [*range(13, 24), *range(madrugada)]
