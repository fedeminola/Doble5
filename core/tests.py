from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.test import override_settings
from datetime import datetime, timedelta

from .models import (
    Articulo, Caja, Cancha, Cliente, Compra, ItemCompra, ItemVenta, Sede,
    Turno, Venta,
)
from .models import MovimientoCaja


class StockTrazabilidadTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username='admin', password='password'
        )
        self.sede = Sede.objects.create(nombre='Sede test', direccion='Dirección')
        self.articulo = Articulo.objects.create(
            descripcion='Gaseosa', precio_costo=10, precio_venta=20,
            sede=self.sede,
        )
        self.otro_articulo = Articulo.objects.create(
            descripcion='Agua', precio_costo=5, precio_venta=10,
            sede=self.sede,
        )
        self.proveedor = self._create_proveedor()
        self.compra = Compra.objects.create(
            proveedor=self.proveedor, usuario=self.user, total=0
        )
        self.item_compra = ItemCompra.objects.create(
            compra=self.compra, articulo=self.articulo,
            cantidad=10, precio_costo_momento=10,
        )
        self.caja = Caja.objects.create(
            sede=self.sede, fecha='2026-08-26', tipo='BUFET',
            usuario_apertura=self.user, monto_inicial=0,
        )
        self.venta = Venta.objects.create(
            caja=self.caja, usuario=self.user, total=0
        )

    def _create_proveedor(self):
        from .models import Proveedor
        return Proveedor.objects.create(nombre='Proveedor test')

    def test_purchase_adds_and_sale_subtracts_stock(self):
        item_venta = ItemVenta.objects.create(
            venta=self.venta, articulo=self.articulo,
            cantidad=3, precio_venta_momento=20,
        )

        self.articulo.refresh_from_db()
        self.assertEqual(self.articulo.stock, 7)

        item_venta.cantidad = 5
        item_venta.save()
        self.articulo.refresh_from_db()
        self.assertEqual(self.articulo.stock, 5)

        self.item_compra.cantidad = 12
        self.item_compra.save()
        self.articulo.refresh_from_db()
        self.assertEqual(self.articulo.stock, 7)

    def test_admin_action_redirects_to_traceability_for_selected_articles(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('admin:core_articulo_changelist'),
            {
                'action': 'stock_trazabilidad',
                '_selected_action': [self.articulo.pk, self.otro_articulo.pk],
            },
        )

        self.assertRedirects(
            response,
            reverse('admin:core_articulo_stock_trazabilidad')
            + f'?ids={self.articulo.pk}&ids={self.otro_articulo.pk}',
        )

        trace_response = self.client.get(response.url)
        self.assertEqual(trace_response.status_code, 200)
        self.assertContains(trace_response, 'Gaseosa')
        self.assertContains(trace_response, 'Compra #')


class TurnoTimezoneTests(TestCase):
    @override_settings(TIME_ZONE='America/Argentina/Buenos_Aires')
    def test_edit_payment_after_21_argentina_uses_local_caja_date(self):
        user = get_user_model().objects.create_user(username='empleado')
        sede = Sede.objects.create(nombre='Sede horario', direccion='Dirección')
        cancha = Cancha.objects.create(sede=sede, nombre='Cancha 1')
        cliente = Cliente.objects.create(nombre='Cliente')
        caja = Caja.objects.create(
            sede=sede,
            fecha='2026-08-26',
            tipo='CANCHA',
            usuario_apertura=user,
            monto_inicial=0,
        )
        inicio = timezone.make_aware(datetime(2026, 8, 26, 22, 0))
        turno = Turno.objects.create(
            cancha=cancha,
            cliente=cliente,
            fecha_hora_inicio=inicio,
            fecha_hora_fin=inicio + timedelta(hours=1),
            estado='ocupado',
            precio_total=100,
            monto_efectivo=0,
        )

        turno.monto_efectivo = 60
        turno.monto_transferencia = 40
        with timezone.override('UTC'):
            turno.save(user=user)

        movimientos = MovimientoCaja.objects.filter(turno=turno)
        self.assertEqual(movimientos.count(), 2)
        self.assertSetEqual(
            set(movimientos.values_list('metodo_pago', flat=True)),
            {'efectivo', 'banco'},
        )
        self.assertTrue(all(movimiento.caja_id == caja.id for movimiento in movimientos))
