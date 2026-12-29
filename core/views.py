import calendar
import csv
import pytz
from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Sum, Q
from .models import (
    Caja, MovimientoCaja, Notificacion, Sede, Cancha, Turno, Cliente,
    Configuracion, Articulo, Venta, ItemVenta, Compra, ItemCompra, Proveedor, UserProfile
)
from .forms import (
    VentaForm, ItemVentaFormSet, CompraForm, ItemCompraFormSet, EgresoForm,
    CorreccionStockForm
)
from django.contrib.admin.models import LogEntry, ADDITION, CHANGE, DELETION
from django.contrib.contenttypes.models import ContentType
from django.contrib.auth.models import User
from decimal import Decimal
from datetime import date, datetime, time, timedelta
from collections import defaultdict
from .decorators import group_required
from .jornada import fecha_jornada, horas_turnos, limites_jornadas, momento_en_jornada
from django.urls import reverse
from django.utils.text import slugify


# --- Vistas de Reportes y Exportación ---

MOVIMIENTOS_HEADERS = ('ID', 'Usuario', 'Tipo', 'Método Pago', 'Monto', 'Descripción', 'Turno/Venta ID', 'Sede')


def _sede_seleccionada(request):
    """Devuelve la sede del parámetro ?sede=, o None si no se indicó ninguna."""
    sede_id = request.GET.get('sede', '')
    if not sede_id:
        return None
    if not sede_id.isdigit():
        raise Http404("Sede inválida")
    return get_object_or_404(Sede, id=sede_id)


def _sede_por_defecto(user):
    """Sede del usuario o, si no tiene, la primera por nombre."""
    perfil = UserProfile.objects.filter(user=user).select_related('sede').first()
    return (perfil.sede if perfil else None) or Sede.objects.order_by('nombre').first()


def _sufijo_sede(sede):
    """Parte del nombre de archivo que identifica la sede exportada."""
    return slugify(sede.nombre) or sede.id if sede else 'todas'


def _totales_caja(caja):
    """
    Totales de los movimientos de una caja.

    El balance es el efectivo que debería haber en la caja, por lo que no incluye
    ingresos ni egresos por transferencia. Es el mismo valor que se usa al cerrarla.
    """
    montos = {
        (fila['tipo'], fila['metodo_pago']): fila['total']
        for fila in MovimientoCaja.objects.filter(caja=caja)
        .values('tipo', 'metodo_pago').annotate(total=Sum('monto')).order_by()
    }
    cero = Decimal('0.00')
    ingresos_efectivo = montos.get(('ingreso', 'efectivo'), cero)
    ingresos_banco = montos.get(('ingreso', 'banco'), cero)
    egresos_efectivo = montos.get(('egreso', 'efectivo'), cero)
    egresos_banco = montos.get(('egreso', 'banco'), cero)
    return {
        'ingresos_efectivo': ingresos_efectivo,
        'ingresos_banco': ingresos_banco,
        'total_ingresos': ingresos_efectivo + ingresos_banco,
        'egresos_efectivo': egresos_efectivo,
        'egresos_banco': egresos_banco,
        'total_egresos': egresos_efectivo + egresos_banco,
        'balance_efectivo': caja.monto_inicial + ingresos_efectivo - egresos_efectivo,
    }


def _movimientos_dataset(movimientos, tablib):
    """Construye la hoja de movimientos para los reportes Excel."""
    movimientos_sheet = tablib.Dataset(headers=MOVIMIENTOS_HEADERS, title='Movimientos')
    for mov in movimientos:
        ref_id = ''
        if mov.turno:
            ref_id = f"Turno {mov.turno.id}"
        elif mov.venta:
            ref_id = f"Venta {mov.venta.id}"
        elif mov.compra:
            ref_id = f"Compra {mov.compra.id}"
        movimientos_sheet.append(
            (
                mov.id,
                mov.usuario.username,
                mov.get_tipo_display(),
                mov.get_metodo_pago_display(),
                mov.monto,
                mov.descripcion,
                ref_id,
                mov.caja.sede.nombre,
            )
        )
    return movimientos_sheet

@login_required
@group_required('Administrador')
def export_reporte_diario_csv(request):
    import tablib
    selected_date_str = request.GET.get('date', timezone.localtime(timezone.now()).strftime('%Y-%m-%d'))
    tipo_caja = request.GET.get('tipo_caja', 'CANCHA')
    export_format = request.GET.get('format', 'csv')

    try:
        selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
    except ValueError:
        selected_date = timezone.localtime(timezone.now()).date()
        selected_date_str = selected_date.strftime('%Y-%m-%d')

    selected_sede = _sede_seleccionada(request) or _sede_por_defecto(request.user)
    caja = Caja.objects.filter(sede=selected_sede, fecha=selected_date, tipo=tipo_caja).first()

    if not caja:
        messages.error(request, "No se encontró una caja para la fecha y tipo seleccionados.")
        return redirect('reporte_diario')

    # Resumen
    headers_resumen = ('Fecha', 'Sede', 'Tipo Caja', 'Monto Inicial', 'Ingresos Efectivo', 'Ingresos Banco', 'Total Ingresos',
                       'Total Egresos', 'Balance Final', 'Egresos Efectivo', 'Egresos Banco')
    dataset = tablib.Dataset(headers=headers_resumen, title='Resumen')

    totales = _totales_caja(caja)
    balance_final = totales['balance_efectivo'] if caja.abierta else caja.monto_final_real

    dataset.append((
        caja.fecha, caja.sede.nombre, caja.get_tipo_display(), caja.monto_inicial,
        totales['ingresos_efectivo'], totales['ingresos_banco'], totales['total_ingresos'],
        totales['total_egresos'], balance_final, totales['egresos_efectivo'], totales['egresos_banco'],
    ))

    if export_format == 'xls':
        movimientos = MovimientoCaja.objects.filter(caja=caja).select_related('usuario', 'turno', 'venta', 'compra', 'caja__sede').order_by('id')
        book = tablib.Databook([dataset, _movimientos_dataset(movimientos, tablib)])
        response = HttpResponse(book.export('xls'), content_type='application/vnd.ms-excel')
        response['Content-Disposition'] = f'attachment; filename="reporte_diario_{selected_date_str}_{tipo_caja}_{_sufijo_sede(selected_sede)}.xls"'
    else: # CSV
        response = HttpResponse(dataset.export('csv'), content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="reporte_diario_{selected_date_str}_{tipo_caja}_{_sufijo_sede(selected_sede)}.csv"'

    return response


@login_required
@group_required('Administrador')
def export_reporte_mensual_csv(request):
    import tablib
    today = timezone.localtime(timezone.now())
    selected_month = int(request.GET.get('month', today.month))
    selected_year = int(request.GET.get('year', today.year))
    tipo_caja = request.GET.get('tipo_caja', 'CANCHA')

    headers = ('Mes', 'Año', 'Tipo Caja', 'Ingresos Efectivo', 'Ingresos Banco', 'Total Ingresos', 'Total Egresos', 'Ganancia/Pérdida', 'Sede')
    data = tablib.Dataset(headers=headers)

    selected_sede = _sede_seleccionada(request)
    base_query = MovimientoCaja.objects.filter(
        caja__fecha__month=selected_month, caja__fecha__year=selected_year, caja__tipo=tipo_caja
    )
    if selected_sede:
        base_query = base_query.filter(caja__sede=selected_sede)

    ingresos_efectivo = base_query.filter(tipo='ingreso', metodo_pago='efectivo').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    ingresos_banco = base_query.filter(tipo='ingreso', metodo_pago='banco').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    total_ingresos = ingresos_efectivo + ingresos_banco
    total_egresos = base_query.filter(tipo='egreso').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    ganancia = total_ingresos - total_egresos

    data.append((selected_month, selected_year, tipo_caja, ingresos_efectivo, ingresos_banco, total_ingresos, total_egresos, ganancia,
                 selected_sede.nombre if selected_sede else 'Todas'))

    export_format = request.GET.get('format', 'csv')
    if export_format == 'xls':
        movimientos = base_query.select_related('usuario', 'turno', 'venta', 'compra', 'caja__sede').order_by('id')
        book = tablib.Databook([data, _movimientos_dataset(movimientos, tablib)])
        response = HttpResponse(book.export('xls'), content_type='application/vnd.ms-excel')
        response['Content-Disposition'] = f'attachment; filename="reporte_mensual_{selected_year}_{selected_month}_{tipo_caja}_{_sufijo_sede(selected_sede)}.xls"'
    else:
        response = HttpResponse(data.export('csv'), content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="reporte_mensual_{selected_year}_{selected_month}_{tipo_caja}_{_sufijo_sede(selected_sede)}.csv"'

    return response


@login_required
@group_required('Administrador')
def export_reporte_semanal_csv(request):
    import tablib

    selected_date_str = request.GET.get(
        'date', timezone.localtime(timezone.now()).strftime('%Y-%m-%d')
    )
    tipo_caja = request.GET.get('tipo_caja', 'CANCHA')
    export_format = request.GET.get('format', 'csv')

    try:
        selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
    except ValueError:
        selected_date = timezone.localtime(timezone.now()).date()
        selected_date_str = selected_date.strftime('%Y-%m-%d')

    start_week = selected_date - timedelta(days=selected_date.weekday())
    end_week = start_week + timedelta(days=6)
    selected_sede = _sede_seleccionada(request)
    base_query = MovimientoCaja.objects.filter(
        caja__fecha__range=[start_week, end_week], caja__tipo=tipo_caja
    )
    if selected_sede:
        base_query = base_query.filter(caja__sede=selected_sede)

    ingresos_efectivo = base_query.filter(
        tipo='ingreso', metodo_pago='efectivo'
    ).aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    ingresos_banco = base_query.filter(
        tipo='ingreso', metodo_pago='banco'
    ).aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    total_ingresos = ingresos_efectivo + ingresos_banco
    total_egresos = base_query.filter(tipo='egreso').aggregate(
        total=Sum('monto')
    )['total'] or Decimal('0.00')
    ganancia = total_ingresos - total_egresos

    headers = (
        'Desde', 'Hasta', 'Tipo Caja', 'Ingresos Efectivo', 'Ingresos Banco',
        'Total Ingresos', 'Total Egresos', 'Ganancia/Pérdida', 'Sede'
    )
    data = tablib.Dataset(headers=headers, title='Resumen')
    data.append((start_week, end_week, tipo_caja, ingresos_efectivo, ingresos_banco,
                 total_ingresos, total_egresos, ganancia,
                 selected_sede.nombre if selected_sede else 'Todas'))

    if export_format == 'xls':
        movimientos = base_query.select_related('usuario', 'turno', 'venta', 'compra', 'caja__sede').order_by('id')
        book = tablib.Databook([data, _movimientos_dataset(movimientos, tablib)])
        response = HttpResponse(book.export('xls'), content_type='application/vnd.ms-excel')
        response['Content-Disposition'] = (
            f'attachment; filename="reporte_semanal_{start_week}_{end_week}_{tipo_caja}_{_sufijo_sede(selected_sede)}.xls"'
        )
    else:
        response = HttpResponse(data.export('csv'), content_type='text/csv')
        response['Content-Disposition'] = (
            f'attachment; filename="reporte_semanal_{start_week}_{end_week}_{tipo_caja}_{_sufijo_sede(selected_sede)}.csv"'
        )
    return response


@login_required
@group_required('Administrador')
def reporte_mensual(request):
    today = timezone.localtime(timezone.now())
    selected_month = int(request.GET.get('month', today.month))
    selected_year = int(request.GET.get('year', today.year))
    tipo_caja = request.GET.get('tipo_caja', 'CANCHA')

    selected_sede = _sede_seleccionada(request)
    base_query = MovimientoCaja.objects.filter(
        caja__fecha__month=selected_month, caja__fecha__year=selected_year, caja__tipo=tipo_caja
    )
    if selected_sede:
        base_query = base_query.filter(caja__sede=selected_sede)

    ingresos_efectivo = base_query.filter(tipo='ingreso', metodo_pago='efectivo').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    ingresos_banco = base_query.filter(tipo='ingreso', metodo_pago='banco').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    total_ingresos = ingresos_efectivo + ingresos_banco
    total_egresos = base_query.filter(tipo='egreso').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    ganancia = total_ingresos - total_egresos

    specific_data = {}
    if tipo_caja == 'CANCHA':
        ultimo_dia = calendar.monthrange(selected_year, selected_month)[1]
        month_start, month_end = limites_jornadas(
            date(selected_year, selected_month, 1), date(selected_year, selected_month, ultimo_dia)
        )
        turnos = Turno.objects.filter(
            fecha_hora_inicio__gte=month_start, fecha_hora_inicio__lt=month_end, estado='ocupado'
        )
        if selected_sede:
            turnos = turnos.filter(cancha__sede=selected_sede)
        specific_data['turnos_count'] = turnos.count()
    elif tipo_caja == 'BUFET':
        ventas = Venta.objects.filter(fecha__month=selected_month, fecha__year=selected_year)
        if selected_sede:
            ventas = ventas.filter(caja__sede=selected_sede)
        specific_data['ventas_count'] = ventas.count()

    context = {
        'selected_month': selected_month,
        'selected_year': selected_year,
        'ingresos_efectivo': ingresos_efectivo,
        'ingresos_banco': ingresos_banco,
        'total_ingresos': total_ingresos,
        'total_egresos': total_egresos,
        'ganancia': ganancia,
        'specific_data': specific_data,
        'months': range(1, 13),
        'years': range(2023, today.year + 1),
        'tipo_caja': tipo_caja,
        'tipos_caja': Caja.TIPOS,
        'sedes': Sede.objects.order_by('nombre'),
        'selected_sede': selected_sede,
    }
    return render(request, 'core/reporte_mensual.html', context)


@login_required
@group_required('Administrador')
def reporte_diario(request):
    selected_date_str = request.GET.get('date', timezone.localtime(timezone.now()).strftime('%Y-%m-%d'))
    tipo_caja = request.GET.get('tipo_caja', 'CANCHA')
    try:
        selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
    except ValueError:
        selected_date = timezone.localtime(timezone.now()).date()
        selected_date_str = selected_date.strftime('%Y-%m-%d')

    selected_sede = _sede_seleccionada(request) or _sede_por_defecto(request.user)
    caja = Caja.objects.filter(sede=selected_sede, fecha=selected_date, tipo=tipo_caja).first()

    report_data = None
    if caja:
        totales = _totales_caja(caja)

        specific_data = {}
        if tipo_caja == 'CANCHA':
            day_start, day_end = limites_jornadas(selected_date, selected_date)
            specific_data['turnos_count'] = Turno.objects.filter(
                cancha__sede=caja.sede,
                fecha_hora_inicio__gte=day_start,
                fecha_hora_inicio__lt=day_end,
                estado='ocupado',
            ).count()
        elif tipo_caja == 'BUFET':
            specific_data['ventas_count'] = Venta.objects.filter(caja=caja).count()


        report_data = {
            'caja': caja,
            **totales,
            'balance_final': totales['balance_efectivo'] if caja.abierta else caja.monto_final_real,
            'specific_data': specific_data,
        }

    context = {
        'selected_date_str': selected_date_str,
        'report_data': report_data,
        'tipo_caja': tipo_caja,
        'tipos_caja': Caja.TIPOS,
        'sedes': Sede.objects.order_by('nombre'),
        'selected_sede': selected_sede,
    }
    return render(request, 'core/reporte_diario.html', context)


@login_required
@group_required('Administrador')
def reporte_semanal(request):
    selected_date_str = request.GET.get('date', timezone.localtime(timezone.now()).strftime('%Y-%m-%d'))
    tipo_caja = request.GET.get('tipo_caja', 'CANCHA')
    try:
        selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
    except ValueError:
        selected_date = timezone.localtime(timezone.now()).date()

    start_week = selected_date - timedelta(days=selected_date.weekday())
    end_week = start_week + timedelta(days=6)

    selected_sede = _sede_seleccionada(request)
    base_query = MovimientoCaja.objects.filter(
        caja__fecha__range=[start_week, end_week],
        caja__tipo=tipo_caja
    )
    if selected_sede:
        base_query = base_query.filter(caja__sede=selected_sede)

    ingresos_efectivo = base_query.filter(tipo='ingreso', metodo_pago='efectivo').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    ingresos_banco = base_query.filter(tipo='ingreso', metodo_pago='banco').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    total_ingresos = ingresos_efectivo + ingresos_banco
    
    total_egresos = base_query.filter(tipo='egreso').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')

    ganancia = total_ingresos - total_egresos

    context = {
        'selected_date_str': selected_date.strftime('%Y-%m-%d'),
        'start_week': start_week,
        'end_week': end_week,
        'ingresos_efectivo': ingresos_efectivo,
        'ingresos_banco': ingresos_banco,
        'total_ingresos': total_ingresos,
        'total_egresos': total_egresos,
        'ganancia': ganancia,
        'tipo_caja': tipo_caja,
        'tipos_caja': Caja.TIPOS,
        'sedes': Sede.objects.order_by('nombre'),
        'selected_sede': selected_sede,
    }
    return render(request, 'core/reporte_semanal.html', context)


# --- Vistas de Turnos ---
def _cliente_para_turno(request, turno, nombre, telefono):
    """
    Devuelve el cliente que corresponde a los datos del formulario de un turno.

    El teléfono identifica al cliente. Si al editar no cambia, se corrige el nombre del
    cliente del turno; si pertenece a otro cliente, se usa ese sin renombrarlo.
    """
    if turno and turno.cliente and (turno.cliente.telefono or '') == telefono:
        cliente = turno.cliente
        if nombre and cliente.nombre != nombre:
            cliente.nombre = nombre
            cliente.save(update_fields=['nombre'])
        return cliente

    if telefono:
        cliente = Cliente.objects.filter(telefono=telefono).order_by('pk').first()
        if cliente:
            if nombre and cliente.nombre != nombre:
                messages.warning(request, f"El teléfono {telefono} ya pertenece a {cliente.nombre}: el turno quedó a su nombre.")
            return cliente

    return Cliente.objects.create(nombre=nombre or "Sin Nombre", telefono=telefono or None)


@login_required
@group_required('Administrador', 'Empleado')
def eliminar_turno(request, turno_id):
    turno = get_object_or_404(Turno, id=turno_id)
    if request.method == 'POST':
        if turno.tiene_pagos_rendidos():
            messages.error(request, "No se puede borrar el turno: tiene pagos registrados en una caja que ya fue cerrada.")
            return redirect('turno_grid')

        user = request.user
        monto_efectivo = turno.monto_efectivo
        monto_transferencia = turno.monto_transferencia

        if monto_efectivo > 0 or monto_transferencia > 0:
            admins = User.objects.filter(groups__name='Administrador')
            for admin in admins:
                Notificacion.objects.create(
                    usuario=admin,
                    mensaje=f"El usuario {user.username} eliminó un turno que tenía pagos registrados (Efectivo: ${monto_efectivo}, Transf: ${monto_transferencia}). Turno: {turno}"
                )

        LogEntry.objects.log_action(
            user_id=user.id,
            content_type_id=ContentType.objects.get_for_model(Turno).pk,
            object_id=turno.pk,
            object_repr=str(turno),
            action_flag=DELETION,
            change_message=f"Turno eliminado por {user.username}"
        )

        turno.delete()
        messages.success(request, "Turno eliminado exitosamente.")
    return redirect('turno_grid')


@login_required
@group_required('Administrador', 'Empleado')
def turno_grid(request):
    selected_date_str = request.GET.get('date', fecha_jornada().strftime('%Y-%m-%d'))
    view_mode = request.GET.get('view', 'day')
    try:
        selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
    except ValueError:
        selected_date = fecha_jornada()
        selected_date_str = selected_date.strftime('%Y-%m-%d')

    sede_id = request.GET.get('sede')
    sedes = Sede.objects.all()
    selected_sede = get_object_or_404(Sede, id=sede_id) if sede_id else (sedes.first() if sedes.exists() else None)

    if request.method == 'POST' and ('nuevo_turno' in request.POST or 'editar_turno' in request.POST):
        turno_id = request.POST.get('turno_id')
        cancha_id = request.POST.get('cancha_id')
        hora = int(request.POST.get('hora'))
        modal_date_str = request.POST.get('date')
        
        try:
            # El formato que viene del POST es 'd/m/Y'
            creation_date = datetime.strptime(modal_date_str, '%d/%m/%Y').date() if modal_date_str else selected_date
        except ValueError:
            messages.error(request, "El formato de la fecha es incorrecto. No se pudo guardar el turno.")
            return redirect(f"{request.path}?date={selected_date_str}&sede={selected_sede.id if selected_sede else ''}&view={view_mode}")

        turno = None
        sede_caja, fecha_caja = selected_sede, creation_date
        pagos_actuales = (Decimal('0'), Decimal('0'))
        if 'editar_turno' in request.POST:
            turno = get_object_or_404(Turno, id=turno_id)
            sede_caja, fecha_caja = turno.cancha.sede, fecha_jornada(turno.fecha_hora_inicio)
            pagos_actuales = (turno.monto_efectivo, turno.monto_transferencia)

        else:
            # La fecha de la grilla es la jornada: los turnos de madrugada caen en el día siguiente.
            inicio = momento_en_jornada(creation_date, hora)
            fin = inicio + timedelta(hours=1)
            ocupante = Turno.superpuestos(cancha_id, inicio, fin).select_related('cliente').first()
            if ocupante:
                nombre_ocupante = ocupante.cliente.nombre if ocupante.cliente else 'otro cliente'
                messages.error(request, f"Ese horario ya está reservado a nombre de {nombre_ocupante}. El turno no se guardó.")
                return redirect(f"{request.path}?date={selected_date_str}&sede={selected_sede.id if selected_sede else ''}&view={view_mode}")

        # Con la caja cerrada el formulario deshabilita los pagos y el navegador no los envía:
        # un monto ausente significa "sin cambios", no cero.
        monto_efectivo = Decimal(request.POST.get('monto_efectivo', pagos_actuales[0]))
        monto_transferencia = Decimal(request.POST.get('monto_transferencia', pagos_actuales[1]))
        cambian_pagos = (monto_efectivo, monto_transferencia) != pagos_actuales

        # Los pagos solo se pueden modificar con la caja de CANCHA de ese día abierta
        if cambian_pagos:
            if not Caja.objects.filter(sede=sede_caja, fecha=fecha_caja, abierta=True, tipo='CANCHA').exists():
                messages.error(request, f"No hay una caja de Cancha abierta para el día {fecha_caja.strftime('%d/%m/%Y')}. No se pueden registrar ni modificar pagos.")
                return redirect(f"{request.path}?date={selected_date_str}&sede={selected_sede.id if selected_sede else ''}&view={view_mode}")

        config = Configuracion.objects.first()
        precio_total = config.precio_turno if config else Decimal('0')
        nombre_cliente = request.POST.get('nombre_cliente', '').strip()
        telefono = request.POST.get('telefono', '').strip()

        if cambian_pagos and (monto_efectivo > 0 or monto_transferencia > 0) and (monto_efectivo + monto_transferencia) != precio_total:
            admins = User.objects.filter(groups__name='Administrador')
            for admin in admins:
                Notificacion.objects.create(
                    usuario=admin,
                    mensaje=f"Discrepancia de monto en turno de {nombre_cliente}. Precio esperado: ${precio_total}, Recibido: ${monto_efectivo + monto_transferencia}. Acción por {request.user.username}."
                )

        cancha = get_object_or_404(Cancha, id=cancha_id)
        cliente = _cliente_para_turno(request, turno, nombre_cliente, telefono)

        if turno:
            turno.cliente = cliente
            if cambian_pagos:
                turno.precio_total = precio_total
            turno.monto_efectivo = monto_efectivo
            turno.monto_transferencia = monto_transferencia
            turno.save(user=request.user)
            LogEntry.objects.log_action(user_id=request.user.id, content_type_id=ContentType.objects.get_for_model(Turno).pk, object_id=turno.pk, object_repr=str(turno), action_flag=CHANGE, change_message=f"Turno editado desde grilla por {request.user.username}")
            messages.success(request, f"Turno de {cliente.nombre} actualizado.")
        else:
            try:
                with transaction.atomic():
                    turno = Turno.objects.create(
                        cancha=cancha, cliente=cliente, fecha_hora_inicio=inicio, fecha_hora_fin=fin,
                        estado='ocupado', precio_total=precio_total, monto_efectivo=monto_efectivo,
                        monto_transferencia=monto_transferencia
                    )
            except IntegrityError:
                # Otra persona reservó el mismo horario entre el control y el guardado.
                messages.error(request, "Ese horario acaba de ser reservado por otra persona. El turno no se guardó.")
                return redirect(f"{request.path}?date={selected_date_str}&sede={selected_sede.id if selected_sede else ''}&view={view_mode}")
            turno.save(user=request.user)
            LogEntry.objects.log_action(user_id=request.user.id, content_type_id=ContentType.objects.get_for_model(Turno).pk, object_id=turno.pk, object_repr=str(turno), action_flag=ADDITION, change_message=f"Turno creado desde grilla por {request.user.username}")
            messages.success(request, f"Turno creado con éxito para {cliente.nombre}")

        return redirect(f"{request.path}?date={selected_date_str}&sede={selected_sede.id if selected_sede else ''}&view={view_mode}")

    canchas = Cancha.objects.filter(sede=selected_sede) if selected_sede else []
    time_slots = [time(h) for h in horas_turnos()]
    tz = pytz.timezone('America/Argentina/Buenos_Aires')
    
    dias_con_caja_abierta = set()
    if selected_sede:
        date_range_filter = {'fecha': selected_date}
        if view_mode == 'week':
            start_week = selected_date - timedelta(days=selected_date.weekday())
            end_week = start_week + timedelta(days=6)
            date_range_filter = {'fecha__range': [start_week, end_week]}

        dias_con_caja_abierta = set(Caja.objects.filter(
            sede=selected_sede, 
            abierta=True, 
            tipo='CANCHA', 
            **date_range_filter
        ).values_list('fecha', flat=True))

    if view_mode == 'week':
        start_week = selected_date - timedelta(days=selected_date.weekday())
        days_range = [start_week + timedelta(days=i) for i in range(7)]
        week_start, week_end = limites_jornadas(days_range[0], days_range[-1])
        turnos = Turno.objects.filter(
            cancha__sede=selected_sede,
            fecha_hora_inicio__gte=week_start,
            fecha_hora_inicio__lt=week_end,
        ).select_related('cancha', 'cliente')
        turnos_grid = {c.id: {d: {} for d in days_range} for c in canchas}
        for t in turnos:
            local_time = t.fecha_hora_inicio.astimezone(tz)
            d, h = fecha_jornada(t.fecha_hora_inicio), local_time.hour
            if t.cancha.id in turnos_grid and d in turnos_grid[t.cancha.id]:
                turnos_grid[t.cancha.id][d][h] = t
        context_specific = {'view_mode': 'week', 'days_range': days_range, 'prev_week': (selected_date - timedelta(days=7)).strftime('%Y-%m-%d'), 'next_week': (selected_date + timedelta(days=7)).strftime('%Y-%m-%d')}
    else:
        day_start, day_end = limites_jornadas(selected_date, selected_date)
        turnos = Turno.objects.filter(
            cancha__sede=selected_sede,
            fecha_hora_inicio__gte=day_start,
            fecha_hora_inicio__lt=day_end,
        ).select_related('cancha', 'cliente')
        turnos_grid = {c.id: {h: None for h in horas_turnos()} for c in canchas}
        for t in turnos:
            h = t.fecha_hora_inicio.astimezone(tz).hour
            if t.cancha.id in turnos_grid and h in turnos_grid[t.cancha.id]:
                turnos_grid[t.cancha.id][h] = t
        context_specific = {'view_mode': 'day', 'selected_date': selected_date, 'prev_day': (selected_date - timedelta(days=1)).strftime('%Y-%m-%d'), 'next_day': (selected_date + timedelta(days=1)).strftime('%Y-%m-%d')}

    context = {
        'sedes': sedes, 'selected_sede': selected_sede, 'canchas': canchas, 'time_slots': time_slots,
        'turnos_grid': turnos_grid, 'selected_date_str': selected_date_str,
        'precio_sugerido': Configuracion.objects.first().precio_turno if Configuracion.objects.exists() else 0,
        'dias_con_caja_abierta': dias_con_caja_abierta,
        'today': fecha_jornada(),
        'hora_corte': settings.HORA_CORTE_JORNADA,
    }
    context.update(context_specific)
    return render(request, 'core/turno_grid.html', context)


# --- Vistas de Ventas y Compras ---

@login_required
@group_required('Administrador', 'Empleado')
def registrar_venta(request):
    try:
        sede = request.user.userprofile.sede
        if not sede:
            messages.error(request, "Tu usuario no está asociado a ninguna sede.")
            return redirect('admin:index')
    except UserProfile.DoesNotExist:
        messages.error(request, "Tu usuario no está asociado a ninguna sede.")
        return redirect('admin:index')

    if request.method == 'POST':
        form = VentaForm(request.POST)
        formset = ItemVentaFormSet(request.POST, form_kwargs={'sede': sede})

        if form.is_valid() and formset.is_valid():
            total_venta = formset.total()
            total_pagado = form.cleaned_data['monto_efectivo'] + form.cleaned_data['monto_transferencia']
            if total_pagado != total_venta:
                form.add_error(None, f"El pago (${total_pagado:.2f}) no coincide con el total de la venta (${total_venta:.2f}). La venta no fue registrada.")

        if form.is_valid() and formset.is_valid():
            fecha_venta = form.cleaned_data['fecha_venta']
            with transaction.atomic():
                # Se bloquea la caja para que no pueda cerrarse mientras se guarda la venta.
                caja = Caja.objects.select_for_update().filter(
                    sede=sede, tipo='BUFET', abierta=True, fecha=fecha_venta
                ).first()
                if caja:
                    venta = form.save(commit=False)
                    venta.usuario = request.user
                    venta.caja = caja
                    # Una venta de otro día queda al final de esa jornada: usar la hora actual
                    # ubicaría una venta cargada a la 01:00 antes que todas las del día.
                    ahora = timezone.localtime()
                    hora = ahora.time() if fecha_venta == ahora.date() else time(23, 59, 59)
                    venta.fecha = timezone.make_aware(datetime.combine(fecha_venta, hora))
                    venta.save()

                    formset.instance = venta
                    formset.save()

                    venta.sincronizar_total_y_caja(request.user)

                    messages.success(request, f"Venta #{venta.id} registrada con fecha {fecha_venta.strftime('%d/%m/%Y')}.")
                    sin_stock = venta.articulos.filter(stock__lt=0).order_by('descripcion').distinct()
                    if sin_stock:
                        detalle = ', '.join(f"{articulo.descripcion} ({articulo.stock})" for articulo in sin_stock)
                        messages.warning(request, f"Artículos con stock negativo: {detalle}. Revisá si falta cargar una compra o corregir el stock.")
                    return redirect('registrar_venta')

            # Se vuelve a mostrar el formulario con lo cargado para poder corregir la fecha.
            form.add_error(
                'fecha_venta',
                f"No hay una caja de Bufet abierta para el día {fecha_venta.strftime('%d/%m/%Y')} "
                f"en la sede {sede.nombre}. La venta no fue registrada.",
            )
    else:
        form = VentaForm(initial={'usuario': request.user})
        formset = ItemVentaFormSet(queryset=ItemVenta.objects.none(), form_kwargs={'sede': sede})

    fechas_con_caja = Caja.objects.filter(
        sede=sede, tipo='BUFET', abierta=True
    ).order_by('-fecha').values_list('fecha', flat=True)
    context = {'form': form, 'formset': formset, 'fechas_con_caja': fechas_con_caja, 'sede': sede}
    return render(request, 'core/registrar_venta.html', context)

@login_required
@group_required('Administrador', 'Empleado')
def registrar_compra(request):
    try:
        sede = request.user.userprofile.sede
        if not sede:
            raise UserProfile.DoesNotExist
    except UserProfile.DoesNotExist:
        messages.error(request, "Tu usuario no está asociado a ninguna sede.")
        return redirect('admin:index')

    jornada = fecha_jornada()
    caja_abierta = Caja.objects.filter(sede=sede, tipo='BUFET', abierta=True, fecha=jornada).first()
    if not caja_abierta:
        messages.error(request, f"Para registrar una compra, la caja de BUFET del día {jornada.strftime('%d/%m/%Y')} debe estar abierta.")
        return redirect(f"{reverse('abrir_caja')}?tipo=BUFET&sede={sede.id}")

    if request.method == 'POST':
        form = CompraForm(request.POST)
        formset = ItemCompraFormSet(request.POST, form_kwargs={'sede': sede})
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                compra = form.save(commit=False)
                compra.usuario = request.user
                compra.save()

                formset.instance = compra
                formset.save()

                total_compra = sum(item.cantidad * item.precio_costo_momento for item in compra.itemcompra_set.all())
                compra.total = total_compra
                compra.save()

                messages.success(request, f"Compra #{compra.id} registrada.")
                return redirect('registrar_compra')
    else:
        form = CompraForm(initial={'usuario': request.user})
        formset = ItemCompraFormSet(queryset=ItemCompra.objects.none(), form_kwargs={'sede': sede})

    context = {'form': form, 'formset': formset, 'sede': sede, 'caja_abierta': caja_abierta}
    return render(request, 'core/registrar_compra.html', context)

@login_required
@group_required('Administrador', 'Empleado')
def registrar_egreso(request):
    try:
        sede = request.user.userprofile.sede
        if not sede:
            raise UserProfile.DoesNotExist
    except UserProfile.DoesNotExist:
        messages.error(request, "Tu usuario no está asociado a ninguna sede.")
        return redirect('admin:index')

    tipo_caja = request.GET.get('tipo', 'BUFET')
    jornada = fecha_jornada()
    caja_abierta = Caja.objects.filter(sede=sede, tipo=tipo_caja, abierta=True, fecha=jornada).first()
    if not caja_abierta:
        messages.error(request, f"No se pueden registrar egresos sin una caja de '{tipo_caja}' abierta para el día {jornada.strftime('%d/%m/%Y')}.")
        return redirect(f"{reverse('abrir_caja')}?tipo={tipo_caja}&sede={sede.id}")

    if request.method == 'POST':
        form = EgresoForm(request.POST)
        if form.is_valid():
            egreso = form.save(commit=False)
            egreso.caja = caja_abierta
            egreso.usuario = request.user
            egreso.tipo = 'egreso'
            
            if form.cleaned_data.get('proveedor'):
                egreso.descripcion += f" (Proveedor: {form.cleaned_data['proveedor'].nombre})"

            egreso.save()
            messages.success(request, "Egreso registrado correctamente.")
            return redirect('registrar_egreso')
    else:
        form = EgresoForm()

    context = {'form': form, 'caja_abierta': caja_abierta, 'sede': sede, 'tipo_caja': tipo_caja}
    return render(request, 'core/registrar_egreso.html', context)


@login_required
@group_required('Administrador')
def corregir_stock(request):
    sedes = Sede.objects.order_by('nombre')
    selected_sede = _sede_seleccionada(request) or _sede_por_defecto(request.user)

    articulos = Articulo.objects.filter(sede=selected_sede).order_by('descripcion')

    if request.method == 'POST':
        form = CorreccionStockForm(request.POST, articulos=articulos)
        if form.is_valid():
            with transaction.atomic():
                # Orden fijo por pk para que dos correcciones simultáneas no se bloqueen entre sí.
                cambios = sorted(form.cambios(), key=lambda cambio: cambio[0].pk)
                correcciones = [
                    articulo.corregir_stock(stock_nuevo, request.user)
                    for articulo, stock_nuevo in cambios
                ]
            cantidad = sum(correccion is not None for correccion in correcciones)
            if cantidad:
                messages.success(request, f"Stock corregido en {cantidad} artículo(s).")
            else:
                messages.info(request, "No hubo cambios de stock para registrar.")
            return redirect(f"{reverse('corregir_stock')}?sede={selected_sede.id if selected_sede else ''}")
    else:
        form = CorreccionStockForm(articulos=articulos)

    context = {'form': form, 'sedes': sedes, 'selected_sede': selected_sede}
    return render(request, 'core/corregir_stock.html', context)


@login_required
@group_required('Administrador', 'Empleado')
def buscar_articulos(request):
    query = request.GET.get('q', '')
    context = request.GET.get('context', 'venta')
    try:
        sede = request.user.userprofile.sede
    except UserProfile.DoesNotExist:
        return JsonResponse({'results': []}, status=400)

    articulos = Articulo.objects.filter(Q(descripcion__icontains=query) & Q(sede=sede))[:10]
    results = [{'id': a.id, 'text': a.descripcion, 'precio': a.precio_costo if context == 'compra' else a.precio_venta} for a in articulos]
    return JsonResponse({'results': results})



# --- Vistas de Caja ---

@login_required
@group_required('Administrador', 'Empleado')
def abrir_caja(request):
    tipo = request.GET.get('tipo', 'CANCHA')
    sede_id = request.GET.get('sede')
    next_url = request.GET.get('next') or reverse('turno_grid')

    if request.method == 'POST':
        monto_inicial = request.POST.get('monto_inicial')
        sede_id_post = request.POST.get('sede')
        tipo_post = request.POST.get('tipo')
        next_url_post = request.POST.get('next', 'turno_grid')

        if monto_inicial and sede_id_post and tipo_post:
            sede = get_object_or_404(Sede, id=sede_id_post)
            jornada = fecha_jornada()
            cajas_sede = Caja.objects.filter(sede=sede, tipo=tipo_post)
            caja_abierta = cajas_sede.filter(abierta=True).order_by('fecha').first()
            if caja_abierta:
                messages.warning(request, f"Ya existe una caja de tipo '{tipo_post}' abierta en la sede {sede.nombre} (día {caja_abierta.fecha.strftime('%d/%m/%Y')}). Debe cerrarla antes de abrir una nueva.")
            elif cajas_sede.filter(fecha=jornada).exists():
                messages.warning(request, f"La caja de tipo '{tipo_post}' del día {jornada.strftime('%d/%m/%Y')} en la sede {sede.nombre} ya fue cerrada. No se puede abrir otra para el mismo día.")
            else:
                Caja.objects.create(
                    sede=sede,
                    fecha=jornada,
                    usuario_apertura=request.user,
                    monto_inicial=Decimal(monto_inicial),
                    abierta=True,
                    tipo=tipo_post
                )
                messages.success(request, f"Caja de tipo '{tipo_post}' abierta correctamente en la sede {sede.nombre}.")
            return redirect(next_url_post)

    sedes = Sede.objects.all()
    selected_sede = get_object_or_404(Sede, id=sede_id) if sede_id else (sedes.first() if sedes.exists() else None)

    # Una caja sin cerrar (por ejemplo, la de la jornada anterior) impide abrir otra.
    caja_sin_cerrar = Caja.objects.filter(
        sede=selected_sede, tipo=tipo, abierta=True
    ).order_by('fecha').first()

    context = {
        'sedes': sedes, 'selected_sede': selected_sede, 'tipo_caja': tipo, 'next_url': next_url,
        'caja_sin_cerrar': caja_sin_cerrar,
        'jornada': fecha_jornada(),
    }
    return render(request, 'core/abrir_caja.html', context)

@login_required
@group_required('Administrador', 'Empleado')
def cerrar_caja(request):
    sede_id = request.GET.get('sede')
    tipo = request.GET.get('tipo')
    next_url = request.GET.get('next') or reverse('turno_grid')

    if not sede_id or not tipo:
        messages.error(request, "Se requiere Sede y Tipo para identificar la caja a cerrar.")
        return redirect(next_url)

    cajas_abiertas = list(
        Caja.objects.filter(abierta=True, sede_id=sede_id, tipo=tipo).select_related('sede').order_by('fecha')
    )
    if not cajas_abiertas:
        messages.warning(request, f"No hay una caja de tipo '{tipo}' abierta en la sede seleccionada.")
        return redirect(next_url)

    # El POST envía la fecha de la caja que se mostró, para no cerrar otra por error.
    fecha = request.POST.get('fecha') or request.GET.get('fecha')
    if fecha:
        caja = next((c for c in cajas_abiertas if c.fecha.isoformat() == fecha), None)
        if caja is None:
            messages.warning(request, f"No hay una caja de tipo '{tipo}' abierta para la fecha seleccionada.")
            return redirect(next_url)
    elif len(cajas_abiertas) == 1:
        caja = cajas_abiertas[0]
    else:
        # Hay varias abiertas: primero se debe elegir cuál cerrar.
        return render(request, 'core/cerrar_caja.html', {
            'cajas_abiertas': cajas_abiertas, 'sede_id': sede_id, 'tipo_caja': tipo, 'next_url': next_url,
        })

    totales = _totales_caja(caja)
    monto_final_teorico_efectivo = totales['balance_efectivo']
    total_transferencias = totales['ingresos_banco']

    if request.method == 'POST':
        monto_final_real = request.POST.get('monto_final_real')
        if monto_final_real:
            caja.monto_final_real = Decimal(monto_final_real)
            
            # Guardar el valor teórico calculado en el momento del cierre
            caja.monto_final_teorico = monto_final_teorico_efectivo
            
            diferencia = caja.monto_final_real - monto_final_teorico_efectivo
            caja.diferencia = diferencia
            caja.usuario_cierre = request.user
            caja.abierta = False
            caja.save()

            if diferencia != 0:
                admins = User.objects.filter(groups__name='Administrador')
                for admin in admins:
                    Notificacion.objects.create(
                        usuario=admin,
                        mensaje=f"Se registró una diferencia de ${diferencia} en la caja del día {caja.fecha} en la sede {caja.sede.nombre}."
                    )
            messages.success(request, f"Caja de tipo '{tipo}' del día {caja.fecha.strftime('%d/%m/%Y')} cerrada correctamente.")
            return redirect(request.POST.get('next', 'turno_grid'))

    context = {
        'caja': caja, 
        'cajas_abiertas': cajas_abiertas,
        'sede_id': sede_id,
        'tipo_caja': tipo,
        'monto_final_teorico_efectivo': monto_final_teorico_efectivo, 
        'total_transferencias': total_transferencias,
        'next_url': next_url
    }
    return render(request, 'core/cerrar_caja.html', context)
