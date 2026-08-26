import logging

from django.contrib import admin
from django.http import HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import escape
from django.utils.http import urlencode
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User
from unfold.admin import ModelAdmin
from .models import (
    Sede, Cancha, Cliente, Turno, Caja, MovimientoCaja,
    ClientePublicidad, ContratoPublicidad, Notificacion, Configuracion,
    Articulo, Proveedor, Venta, ItemVenta, Compra, ItemCompra, UserProfile
)

logger = logging.getLogger(__name__)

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


class ItemVentaInline(admin.TabularInline):
    model = ItemVenta
    extra = 1
    readonly_fields = ('precio_venta_momento',)

@admin.register(Venta)
class VentaAdmin(ModelAdmin):
    inlines = [ItemVentaInline]
    list_display = ('id', 'fecha', 'caja', 'usuario', 'total')
    list_filter = ('fecha', 'caja__sede', 'usuario')
    search_fields = ('id', 'cliente__nombre', 'cliente__apellido')
    readonly_fields = ('total',)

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
        # Usar el queryset que entrega el admin (compatible con Unfold),
        # en lugar de depender del nombre del checkbox del formulario.
        selected_ids = list(queryset.values_list('pk', flat=True))
        url = reverse('admin:core_articulo_stock_trazabilidad')
        query_string = urlencode({'ids': selected_ids}, doseq=True)
        return HttpResponseRedirect(f'{url}?{query_string}')

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                'stock-trazabilidad/',
                self.admin_site.admin_view(self.stock_trazabilidad_view),
                name='stock_trazabilidad',
            ),
        ]
        return custom_urls + urls

    def stock_trazabilidad_view(self, request):
        selected_ids = request.GET.getlist('ids')
        articulos = []
        movimientos = []
        error_message = None

        try:
            articulos = list(
                self.get_queryset(request)
                .filter(pk__in=selected_ids)
                .select_related('sede')
                .order_by('descripcion')
            )

            selected_article_ids = [articulo.pk for articulo in articulos]
            for item in ItemCompra.objects.filter(
                articulo_id__in=selected_article_ids
            ).select_related('articulo', 'compra__proveedor').order_by('compra__fecha', 'pk'):
                movimientos.append({
                    'fecha': item.compra.fecha,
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
                    'fecha': item.venta.fecha,
                    'articulo': item.articulo,
                    'tipo': 'Venta',
                    'cantidad': item.cantidad,
                    'variacion': -item.cantidad,
                    'referencia': f'Venta #{item.venta_id}',
                })

            movimientos.sort(key=lambda movimiento: (movimiento['fecha'], movimiento['tipo']))
            saldos = {articulo.pk: 0 for articulo in articulos}
            for movimiento in movimientos:
                saldos[movimiento['articulo'].pk] += movimiento['variacion']
                movimiento['saldo'] = saldos[movimiento['articulo'].pk]
        except Exception as exc:
            logger.exception(
                'Error al mostrar la trazabilidad de stock. ids=%s user=%s',
                selected_ids,
                request.user,
            )
            error_message = f'{type(exc).__name__}: {exc}'

        context = {
            **self.admin_site.each_context(request),
            'title': 'Trazabilidad de stock',
            'articulos': articulos,
            'movimientos': movimientos,
            'selected_count': len(articulos),
            'error_message': error_message,
            'opts': self.model._meta,
            'cl': None,
        }
        try:
            response = TemplateResponse(
                request, 'admin/core/articulo/stock_trazabilidad.html', context
            )
            return response.render()
        except Exception as exc:
            logger.exception(
                'Error renderizando la trazabilidad de stock. ids=%s user=%s',
                selected_ids,
                request.user,
            )
            return HttpResponse(
                '<h1>Error en trazabilidad de stock</h1>'
                '<p><strong>Tipo:</strong> '
                f'{escape(type(exc).__name__)}</p>'
                '<p><strong>Detalle:</strong> '
                f'{escape(str(exc))}</p>',
                status=500,
            )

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
