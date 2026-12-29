from django.db import migrations, models
from django.utils import timezone


def verificar_duplicados(apps, schema_editor):
    """Frena la migración con el detalle: decidir qué reserva vale no es automático."""
    Turno = apps.get_model('core', 'Turno')
    turnos = Turno.objects.filter(estado='ocupado')
    repetidos = (
        turnos.values('cancha_id', 'fecha_hora_inicio')
        .annotate(cantidad=models.Count('pk'))
        .filter(cantidad__gt=1)
        .order_by('fecha_hora_inicio')
    )
    detalle = []
    for repetido in repetidos:
        grupo = turnos.filter(
            cancha_id=repetido['cancha_id'], fecha_hora_inicio=repetido['fecha_hora_inicio']
        ).select_related('cancha', 'cliente').order_by('pk')
        inicio = timezone.localtime(repetido['fecha_hora_inicio'], timezone.get_default_timezone())
        reservas = ', '.join(
            f"#{t.pk} {t.cliente.nombre if t.cliente else 'Sin cliente'} "
            f"(${t.monto_efectivo + t.monto_transferencia} pagado)"
            for t in grupo
        )
        detalle.append(f"  {inicio:%d/%m/%Y %H:%M} - {grupo[0].cancha.nombre}: {reservas}")
    if detalle:
        raise RuntimeError(
            "Hay turnos duplicados en la misma cancha y horario. Resolvelos desde el admin "
            "(Turnos) y volvé a correr la migración:\n" + '\n'.join(detalle)
        )


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0008_movimientocaja_venta_cascade'),
    ]

    operations = [
        migrations.RunPython(verificar_duplicados, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='turno',
            constraint=models.UniqueConstraint(
                condition=models.Q(('estado', 'ocupado')),
                fields=('cancha', 'fecha_hora_inicio'),
                name='turno_ocupado_unico_por_horario',
                violation_error_message='Ya hay un turno reservado en esa cancha y horario.',
            ),
        ),
    ]
