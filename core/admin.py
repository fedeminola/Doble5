import logging

from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.forms import BaseInlineFormSet
from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User
from django.utils import timezone
from unfold.admin import ModelAdmin
from .models import (
    Sede, Cancha, Cliente, Turno, Caja, MovimientoCaja,
    ClientePublicidad, ContratoPublicidad, Notificacion, Configuracion,
    Articulo, Proveedor, Venta, ItemVenta, Compra, ItemCompra, UserProfile,
    CorreccionStock
)

logger = logging.getLogger(__name__)


def _excel_datetime(value):
    """Convierte datetimes de Django a datetimes compatibles con xlwt."""
    if timezone.is_aware(value):
        return timezone.make_naive(
            timezone.localtime(value),
            timezone.get_default_timezone(),
        )
    return value

# Inline admin for UserProfile
class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    verbose_name_plural = 'Sede'

# Define a new User admin
class UserAdmin(BaseUserAdmin, ModelAdmin):
    inlines = (UserProfileInline,)

# Re-register UserAdmin
admin.site.unregister(User)
admin.site.register(User, UserAdmin)

@admin.register(Configuracion)
class ConfiguracionAdmin(ModelAdmin):
    def has_add_permission(self, request):
        return not self.model.objects.exists()
    def has_delete_permission(self, request, obj=None):
        return False

class TurnoAdmin(ModelAdmin):
    list_display = ('id', 'cancha', 'fecha_hora_inicio', 'estado', 'cliente', 'precio_total')
    list_filter = ('estado', 'cancha__sede', 'cancha', 'fecha_hora_inicio')
    search_fields = ('id', 'cliente__nombre', 'cliente__telefono')

    def save_model(self, request, obj, form, change):
        obj.save(user=request.user)

    def has_delete_permission(self, request, obj=None):
        # También cubre el borrado masivo y el borrado en cascada desde una cancha.
        if obj is not None and obj.tiene_pagos_rendidos():
            return False
        return super().has_delete_permission(request, obj)

class MovimientoCajaAdmin(ModelAdmin):
    list_display = ('caja', 'tipo', 'metodo_pago', 'monto', 'usuario', 'descripcion')
    list_filter = ('caja__sede', 'caja__tipo', 'tipo', 'metodo_pago', 'usuario')

# Inline para mostrar los movimientos dentro de la vista de Caja
class MovimientoCajaInline(admin.TabularInline):
    model = MovimientoCaja
    extra = 0  # No mostrar formularios extra para añadir
    fields = ( 'usuario', 'tipo', 'metodo_pago', 'monto', 'descripcion')
    readonly_fields = fields  # Hacer todos los campos de solo lectura
    can_delete = False  # No permitir borrar desde aquí

    def has_add_permission(self, request, obj=None):
        # No permitir añadir nuevos movimientos desde el inline
        return False

class CajaAdmin(ModelAdmin):
    list_display = ('sede', 'fecha', 'tipo', 'usuario_apertura', 'abierta', 'monto_inicial', 'monto_final_real', 'diferencia')
    list_filter = ('sede', 'tipo', 'abierta', 'fecha')
    readonly_fields = ('monto_final_teorico', 'diferencia')
    # Aquí agregamos la "pestaña" de movimientos
    inlines = [MovimientoCajaInline]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('sede', 'usuario_apertura', 'usuario_cierre')


class ItemVentaAdminFormSet(BaseInlineFormSet):
    """Aplica al editar una venta las mismas reglas que al registrarla."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        venta = self.instance
        items = [
            form.cleaned_data for form in self.forms
            if form.cleaned_data.get('articulo') and not form.cleaned_data.get('DELETE')
        ]
        if not items:
            raise ValidationError("La venta debe tener al menos un artículo. Para anularla, usá Eliminar.")
        for item in items:
            if item['articulo'].sede_id != venta.caja.sede_id:
                raise ValidationError(f"El artículo {item['articulo']} es de otra sede.")
            if item['cantidad'] < 1 or item['precio_venta_momento'] < 0:
                raise ValidationError(f"Revisá la cantidad y el precio de {item['articulo']}.")
        if venta.monto_efectivo < 0 or venta.monto_transferencia < 0:
            raise ValidationError("Los montos de pago no pueden ser negativos.")
        total = sum(item['cantidad'] * item['precio_venta_momento'] for item in items)
        pagado = venta.monto_efectivo + venta.monto_transferencia
        if pagado != total:
            raise ValidationError(
                f"El pago (${pagado:.2f}) no coincide con el total de la venta (${total:.2f}). "
                "Corregí los montos o los artículos."
            )


class ItemVentaInline(admin.TabularInline):
    model = ItemVenta
    formset = ItemVentaAdminFormSet
    extra = 1

@admin.register(Venta)
class VentaAdmin(ModelAdmin):
    inlines = [ItemVentaInline]
    list_display = ('id', 'fecha', 'caja', 'usuario', 'total')
    list_filter = ('fecha', 'caja__sede', 'usuario')
    search_fields = ('id', 'usuario__username')
    readonly_fields = ('caja', 'fecha', 'usuario', 'total')

    def has_add_permission(self, request):
        # Las ventas se cargan desde "Registrar Venta", que determina la caja.
        return False

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.esta_rendida():
            return False
        return super().has_change_permission(request, obj)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        venta = form.instance
        # Se vuelve a controlar con la caja bloqueada, por si se cerró mientras se editaba.
        if not Caja.objects.select_for_update().get(pk=venta.caja_id).abierta:
            raise PermissionDenied("La caja de esta venta ya fue cerrada.")
        venta.sincronizar_total_y_caja(request.user)

    def has_delete_permission(self, request, obj=None):
        # Borrar una venta devuelve el stock y quita sus ingresos de la caja.
        if obj is not None and obj.esta_rendida():
            return False
        return super().has_delete_permission(request, obj)

class ItemCompraInline(admin.TabularInline):
    model = ItemCompra
    extra = 1

@admin.register(Compra)
class CompraAdmin(ModelAdmin):
    inlines = [ItemCompraInline]
    list_display = ('id', 'fecha', 'proveedor', 'usuario', 'total')
    list_filter = ('fecha', 'usuario')
    search_fields = ('id', 'proveedor__nombre')
    readonly_fields = ('total',)

@admin.register(Articulo)
class ArticuloAdmin(ModelAdmin):
    list_display = ('descripcion', 'sede', 'precio_costo', 'precio_venta', 'stock', 'stock_minimo')
    list_filter = ('sede',)
    search_fields = ('descripcion',)
    readonly_fields = ('stock',)
    actions = ('stock_trazabilidad',)

    @admin.action(description='Ver trazabilidad de stock de los artículos seleccionados')
    def stock_trazabilidad(self, request, queryset):
        selected_ids = list(queryset.values_list('pk', flat=True))
        try:
            articulos = list(
                queryset.select_related('sede')
                .order_by('descripcion')
            )

            selected_article_ids = [articulo.pk for articulo in articulos]
            movimientos = []
            for item in ItemCompra.objects.filter(
                articulo_id__in=selected_article_ids
            ).select_related('articulo', 'compra__proveedor').order_by('compra__fecha', 'pk'):
                movimientos.append({
                    'fecha': _excel_datetime(item.compra.fecha),
                    'articulo': item.articulo,
                    'tipo': 'Compra',
                    'cantidad': item.cantidad,
                    'variacion': item.cantidad,
                    'referencia': f'Compra #{item.compra_id} - {item.compra.proveedor}',
                })

            for item in ItemVenta.objects.filter(
                articulo_id__in=selected_article_ids
            ).select_related('articulo', 'venta__usuario').order_by('venta__fecha', 'pk'):
                movimientos.append({
                    'fecha': _excel_datetime(item.venta.fecha),
                    'articulo': item.articulo,
                    'tipo': 'Venta',
                    'cantidad': item.cantidad,
                    'variacion': -item.cantidad,
                    'referencia': f'Venta #{item.venta_id}',
                })

            for correccion in CorreccionStock.objects.filter(
                articulo_id__in=selected_article_ids
            ).select_related('articulo', 'usuario').order_by('fecha', 'pk'):
                movimientos.append({
                    'fecha': _excel_datetime(correccion.fecha),
                    'articulo': correccion.articulo,
                    'tipo': correccion.descripcion,
                    'cantidad': abs(correccion.variacion),
                    'variacion': correccion.variacion,
                    'referencia': (
                        f'Corrección #{correccion.pk} - '
                        f'{correccion.stock_anterior} → {correccion.stock_nuevo} '
                        f'({correccion.usuario})'
                    ),
                })

            movimientos.sort(key=lambda movimiento: (movimiento['fecha'], movimiento['tipo']))
            # Puede haber stock sin movimiento que lo respalde (ediciones antiguas de
            # ventas y compras no lo ajustaban). Esa diferencia se toma como saldo
            # inicial para que el saldo final coincida siempre con el stock actual.
            saldos = {articulo.pk: articulo.stock for articulo in articulos}
            for movimiento in movimientos:
                saldos[movimiento['articulo'].pk] -= movimiento['variacion']
            saldos_iniciales = dict(saldos)
            for movimiento in movimientos:
                saldos[movimiento['articulo'].pk] += movimiento['variacion']
                movimiento['saldo'] = saldos[movimiento['articulo'].pk]

            import tablib

            resumen = tablib.Dataset(
                headers=(
                    'ID', 'Artículo', 'Sede', 'Stock actual', 'Stock mínimo',
                    'Saldo inicial',
                ),
                title='Resumen',
            )
            for articulo in articulos:
                resumen.append((
                    articulo.pk,
                    articulo.descripcion,
                    articulo.sede.nombre,
                    articulo.stock,
                    articulo.stock_minimo,
                    saldos_iniciales[articulo.pk],
                ))

            detalle = tablib.Dataset(
                headers=(
                    'Fecha', 'Artículo', 'Sede', 'Movimiento', 'Cantidad',
                    'Variación', 'Referencia', 'Saldo acumulado',
                ),
                title='Movimientos',
            )
            for movimiento in movimientos:
                detalle.append((
                    movimiento['fecha'],
                    movimiento['articulo'].descripcion,
                    movimiento['articulo'].sede.nombre,
                    movimiento['tipo'],
                    movimiento['cantidad'],
                    movimiento['variacion'],
                    movimiento['referencia'],
                    movimiento['saldo'],
                ))

            book = tablib.Databook([resumen, detalle])
            response = HttpResponse(
                book.export('xls'),
                content_type='application/vnd.ms-excel',
            )
            response['Content-Disposition'] = 'attachment; filename="trazabilidad_stock.xls"'
            return response
        except Exception as exc:
            logger.exception(
                'Error al exportar la trazabilidad de stock. ids=%s user=%s',
                selected_ids,
                request.user,
            )
            messages.error(
                request,
                f'No se pudo exportar la trazabilidad: {type(exc).__name__}: {exc}',
            )
            return HttpResponseRedirect(reverse('admin:core_articulo_changelist'))

admin.site.register(Sede, ModelAdmin)
admin.site.register(Cancha, ModelAdmin)
admin.site.register(Cliente, ModelAdmin)
admin.site.register(Turno, TurnoAdmin)
admin.site.register(MovimientoCaja, MovimientoCajaAdmin)
admin.site.register(Caja, CajaAdmin)
admin.site.register(ClientePublicidad, ModelAdmin)
admin.site.register(ContratoPublicidad, ModelAdmin)
admin.site.register(Notificacion, ModelAdmin)
admin.site.register(Proveedor, ModelAdmin)
