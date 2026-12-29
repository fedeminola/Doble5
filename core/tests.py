import tablib
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.test import override_settings
from datetime import date, datetime, timedelta

from .jornada import fecha_jornada
from .models import (
    Articulo, Caja, Cancha, Cliente, Compra, Configuracion, CorreccionStock,
    ItemCompra, ItemVenta, Notificacion, Sede, Turno, UserProfile, Venta,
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

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/vnd.ms-excel')
        self.assertIn('trazabilidad_stock.xls', response['Content-Disposition'])
        self.assertGreater(len(response.content), 0)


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


class RegistrarVentaFechaTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='vendedor')
        self.sede = Sede.objects.create(nombre='Sede ventas', direccion='Dirección')
        UserProfile.objects.create(user=self.user, sede=self.sede)
        self.articulo = Articulo.objects.create(
            descripcion='Gaseosa', precio_costo=10, precio_venta=20,
            stock=10, sede=self.sede,
        )
        self.hoy = fecha_jornada()
        self.ayer = self.hoy - timedelta(days=1)
        self.client.force_login(self.user)
        self.url = reverse('registrar_venta')

    def _caja(self, fecha, **kwargs):
        datos = {
            'sede': self.sede, 'tipo': 'BUFET', 'usuario_apertura': self.user,
            'monto_inicial': 0, **kwargs,
        }
        return Caja.objects.create(fecha=fecha, **datos)

    def _post(self, fecha):
        return self.client.post(self.url, {
            'fecha_venta': fecha.isoformat() if fecha else '',
            'usuario': self.user.pk,
            'monto_efectivo': '30',
            'monto_transferencia': '10',
            'itemventa_set-TOTAL_FORMS': '1',
            'itemventa_set-INITIAL_FORMS': '0',
            'itemventa_set-0-articulo': self.articulo.pk,
            'itemventa_set-0-cantidad': '2',
            'itemventa_set-0-precio_venta_momento': '20',
        })

    def _assert_no_registrada(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Venta.objects.exists())
        self.assertFalse(MovimientoCaja.objects.exists())
        self.articulo.refresh_from_db()
        self.assertEqual(self.articulo.stock, 10)

    def test_form_defaults_to_today_even_without_open_caja(self):
        response = self.client.get(self.url)
        self.assertContains(response, f'value="{self.hoy.isoformat()}"')

    def test_sale_uses_caja_of_selected_date(self):
        self._caja(self.hoy)
        caja_ayer = self._caja(self.ayer)

        self.assertRedirects(self._post(self.ayer), self.url)

        venta = Venta.objects.get()
        self.assertEqual(venta.caja, caja_ayer)
        self.assertEqual(timezone.localtime(venta.fecha).date(), self.ayer)
        self.assertEqual(venta.total, 40)
        self.assertEqual(MovimientoCaja.objects.filter(caja=caja_ayer).count(), 2)
        self.articulo.refresh_from_db()
        self.assertEqual(self.articulo.stock, 8)

    def test_sale_rejected_without_open_caja_for_date(self):
        otra_sede = Sede.objects.create(nombre='Otra', direccion='Dirección')
        self._caja(self.hoy)
        self._caja(self.ayer, abierta=False)
        self._caja(self.ayer, tipo='CANCHA')
        self._caja(self.ayer, sede=otra_sede)

        response = self._post(self.ayer)

        self._assert_no_registrada(response)
        self.assertContains(
            response,
            f"No hay una caja de Bufet abierta para el día {self.ayer.strftime('%d/%m/%Y')}",
        )
        # Lo cargado se conserva para poder corregir la fecha.
        self.assertContains(response, f'value="{self.ayer.isoformat()}"')
        self.assertContains(response, f'<option value="{self.articulo.pk}" selected>')

    def test_date_is_required(self):
        self._caja(self.hoy)
        self._assert_no_registrada(self._post(None))


class CorregirStockTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='admin', password='password'
        )
        self.sede = Sede.objects.create(nombre='Sede stock', direccion='Dirección')
        self.gaseosa = self._articulo('Gaseosa', -3)
        self.agua = self._articulo('Agua', 5)
        self.url = f"{reverse('corregir_stock')}?sede={self.sede.pk}"
        self.client.force_login(self.admin)

    def _articulo(self, descripcion, stock):
        return Articulo.objects.create(
            descripcion=descripcion, precio_costo=10, precio_venta=20,
            stock=stock, sede=self.sede,
        )

    def _post(self, gaseosa='', agua=''):
        return self.client.post(self.url, {
            f'stock_{self.gaseosa.pk}': gaseosa, f'stock_{self.agua.pk}': agua,
        })

    def test_only_completed_articles_are_corrected(self):
        self.assertContains(self.client.get(self.url), 'Gaseosa')
        self.assertRedirects(self._post(gaseosa='12'), self.url)

        self.gaseosa.refresh_from_db()
        self.agua.refresh_from_db()
        self.assertEqual((self.gaseosa.stock, self.agua.stock), (12, 5))
        correccion = CorreccionStock.objects.get()
        self.assertEqual(correccion.articulo, self.gaseosa)
        self.assertEqual(correccion.usuario, self.admin)
        self.assertEqual(correccion.descripcion, 'Corrección de stock')
        self.assertEqual(correccion.variacion, 15)

    def test_zero_is_a_value_and_same_stock_creates_no_movement(self):
        self._post(gaseosa='0', agua='5')
        self.gaseosa.refresh_from_db()
        self.assertEqual(self.gaseosa.stock, 0)
        self.assertEqual(CorreccionStock.objects.get().articulo, self.gaseosa)

    def test_invalid_value_saves_nothing(self):
        response = self._post(gaseosa='-1', agua='8')
        self.assertEqual(response.status_code, 200)
        self.agua.refresh_from_db()
        self.assertEqual(self.agua.stock, 5)
        self.assertFalse(CorreccionStock.objects.exists())

    def test_requires_administrador(self):
        empleado = get_user_model().objects.create_user(username='empleado')
        empleado.groups.add(Group.objects.create(name='Empleado'))
        self.client.force_login(empleado)
        self.assertEqual(self._post(gaseosa='12').status_code, 403)
        self.assertFalse(CorreccionStock.objects.exists())

    def test_traceability_includes_correction_and_ends_at_current_stock(self):
        self._post(gaseosa='12')
        response = self.client.post(
            reverse('admin:core_articulo_changelist'),
            {'action': 'stock_trazabilidad', '_selected_action': [self.gaseosa.pk]},
        )
        self.assertEqual(response['Content-Type'], 'application/vnd.ms-excel')
        libro = tablib.Databook().load(response.content, format='xls')
        resumen, detalle = libro.sheets()
        self.assertEqual(resumen.dict[0]['Saldo inicial'], -3)
        fila = detalle.dict[0]
        self.assertEqual(fila['Movimiento'], 'Corrección de stock')
        self.assertEqual(fila['Variación'], 15)
        self.assertEqual(fila['Saldo acumulado'], 12)


class CerrarCajaTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='cajero')
        self.sede = Sede.objects.create(nombre='Sede caja', direccion='Dirección')
        self.hoy = fecha_jornada()
        self.ayer = self.hoy - timedelta(days=1)
        self.caja_hoy = self._caja(self.hoy, 100)
        self.next = reverse('registrar_egreso')
        self.url = f"{reverse('cerrar_caja')}?sede={self.sede.pk}&tipo=BUFET&next={self.next}"
        self.client.force_login(self.user)

    def _caja(self, fecha, monto_inicial):
        return Caja.objects.create(
            sede=self.sede, fecha=fecha, tipo='BUFET',
            usuario_apertura=self.user, monto_inicial=monto_inicial,
        )

    def _cerrar(self, **datos):
        return self.client.post(
            self.url, {'monto_final_real': '100', 'next': self.next, **datos}
        )

    def _abiertas(self):
        return set(Caja.objects.filter(abierta=True))

    def test_closes_single_caja_and_redirects_with_message(self):
        self.assertContains(self.client.get(self.url), 'Confirmar y Cerrar Caja')
        response = self._cerrar(fecha=self.hoy.isoformat())
        self.assertRedirects(response, self.next, fetch_redirect_response=False)
        self.assertEqual(self._abiertas(), set())
        mensajes = [str(m) for m in response.wsgi_request._messages]
        self.assertIn('cerrada correctamente', mensajes[0])

    def test_with_several_open_must_choose_date(self):
        caja_ayer = self._caja(self.ayer, 50)
        for response in (self.client.get(self.url), self._cerrar()):
            self.assertContains(response, 'Hay varias cajas abiertas')
            self.assertNotContains(response, 'Confirmar y Cerrar Caja')
        self.assertEqual(self._abiertas(), {self.caja_hoy, caja_ayer})

        response = self.client.get(f'{self.url}&fecha={self.ayer.isoformat()}')
        self.assertEqual(response.context['caja'], caja_ayer)
        self._cerrar(fecha=self.ayer.isoformat())
        self.assertEqual(self._abiertas(), {self.caja_hoy})

    def test_date_without_open_caja_closes_nothing(self):
        for fecha in (self.ayer.isoformat(), 'invalida'):
            self.assertRedirects(
                self._cerrar(fecha=fecha), self.next, fetch_redirect_response=False
            )
        self.assertEqual(self._abiertas(), {self.caja_hoy})


class AbrirCajaTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='cajero')
        self.centro = Sede.objects.create(nombre='Centro', direccion='Dirección')
        self.norte = Sede.objects.create(nombre='Norte', direccion='Dirección')
        self.hoy = fecha_jornada()
        self.client.force_login(self.user)

    def _abrir(self, sede, tipo='BUFET'):
        response = self.client.post(reverse('abrir_caja'), {
            'monto_inicial': '100', 'sede': sede.pk, 'tipo': tipo, 'next': 'turno_grid',
        })
        self.assertRedirects(response, reverse('turno_grid'), fetch_redirect_response=False)
        return [str(m) for m in response.wsgi_request._messages][-1]

    def test_open_caja_in_one_sede_does_not_block_another(self):
        self._abrir(self.centro)
        self.assertIn('abierta correctamente en la sede Norte', self._abrir(self.norte))
        self._abrir(self.centro, tipo='CANCHA')
        self.assertEqual(Caja.objects.filter(abierta=True, fecha=self.hoy).count(), 3)

    def test_open_caja_blocks_same_sede_and_type(self):
        Caja.objects.create(
            sede=self.centro, fecha=self.hoy - timedelta(days=1), tipo='BUFET',
            usuario_apertura=self.user, monto_inicial=0,
        )
        self.assertIn('abierta en la sede Centro', self._abrir(self.centro))
        self.assertEqual(Caja.objects.count(), 1)

    def test_caja_already_closed_today_cannot_be_opened_again(self):
        self._abrir(self.centro)
        Caja.objects.update(abierta=False)
        self.assertIn('ya fue cerrada', self._abrir(self.centro))
        self.assertEqual(Caja.objects.count(), 1)


class ReportesPorSedeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username='admin', password='password')
        self.hoy = timezone.localdate()
        self.centro = self._sede('Centro', 100)
        self.norte = self._sede('Norte', 30)
        UserProfile.objects.create(user=self.user, sede=self.norte)
        self.client.force_login(self.user)

    def _sede(self, nombre, monto):
        sede = Sede.objects.create(nombre=nombre, direccion='Dirección')
        caja = Caja.objects.create(
            sede=sede, fecha=self.hoy, tipo='BUFET',
            usuario_apertura=self.user, monto_inicial=0,
        )
        venta = Venta.objects.create(caja=caja, usuario=self.user, total=monto)
        MovimientoCaja.objects.create(
            caja=caja, usuario=self.user, tipo='ingreso', metodo_pago='efectivo',
            monto=monto, descripcion='Venta', venta=venta,
        )
        return sede

    def _get(self, nombre, **params):
        return self.client.get(reverse(nombre), {'tipo_caja': 'BUFET', **params})

    def _exportar(self, periodo, **params):
        response = self._get(f'export_reporte_{periodo}_csv', format='xls', **params)
        return response, tablib.Databook().load(response.content, format='xls').sheets()

    def test_daily_report_uses_selected_sede_and_defaults_to_users(self):
        for params, sede, total in (
            ({}, self.norte, 30), ({'sede': self.centro.pk}, self.centro, 100),
        ):
            datos = self._get('reporte_diario', **params).context['report_data']
            self.assertEqual(datos['caja'].sede, sede)
            self.assertEqual(datos['total_ingresos'], total)
            _, (resumen, movimientos) = self._exportar('diario', **params)
            self.assertEqual(resumen.dict[0]['Sede'], sede.nombre)
            self.assertEqual([m['Sede'] for m in movimientos.dict], [sede.nombre])

    def test_weekly_and_monthly_filter_by_sede_or_include_all(self):
        for periodo in ('semanal', 'mensual'):
            for params, total, nombre, cantidad in (
                ({}, 130, 'Todas', 2), ({'sede': self.centro.pk}, 100, 'Centro', 1),
            ):
                with self.subTest(periodo=periodo, sede=nombre):
                    response = self._get(f'reporte_{periodo}', **params)
                    self.assertEqual(response.context['total_ingresos'], total)
                    self.assertContains(response, 'Todas las sedes')
                    if periodo == 'mensual':
                        self.assertEqual(response.context['specific_data']['ventas_count'], cantidad)
                    export, (resumen, movimientos) = self._exportar(periodo, **params)
                    self.assertEqual(resumen.dict[0]['Total Ingresos'], total)
                    self.assertEqual(resumen.dict[0]['Sede'], nombre)
                    self.assertEqual(len(movimientos), cantidad)
                    self.assertIn(nombre.lower(), export['Content-Disposition'])

    def test_monthly_turnos_count_filters_by_sede(self):
        inicio = timezone.now()
        for sede in (self.centro, self.norte):
            Turno.objects.create(
                cancha=Cancha.objects.create(sede=sede, nombre='Cancha 1'),
                fecha_hora_inicio=inicio, fecha_hora_fin=inicio + timedelta(hours=1),
                estado='ocupado', precio_total=0,
            )
        for sede, cantidad in (('', 2), (self.centro.pk, 1)):
            response = self._get('reporte_mensual', tipo_caja='CANCHA', sede=sede)
            self.assertEqual(response.context['specific_data']['turnos_count'], cantidad)

    def test_invalid_sede_returns_404(self):
        for sede in ('abc', '999999'):
            self.assertEqual(self._get('reporte_diario', sede=sede).status_code, 404)


class CierreDespuesDeMedianocheTests(TestCase):
    """La caja del 26/08 se cierra el 27/08 a las 02:00."""

    def setUp(self):
        reloj = patch('django.utils.timezone.now')
        self.reloj = reloj.start()
        self.addCleanup(reloj.stop)
        self._son_las(2)

        self.user = get_user_model().objects.create_user(username='cajero')
        Sede.objects.create(nombre='Otra sede', direccion='Dirección')
        self.sede = Sede.objects.create(nombre='Sede noche', direccion='Dirección')
        UserProfile.objects.create(user=self.user, sede=self.sede)
        self.client.force_login(self.user)

    def _son_las(self, hora, minuto=0):
        self.reloj.return_value = timezone.make_aware(datetime(2026, 8, 27, hora, minuto))

    def _caja(self, tipo):
        return Caja.objects.create(
            sede=self.sede, fecha='2026-08-26', tipo=tipo,
            usuario_apertura=self.user, monto_inicial=100,
        )

    def test_previous_day_caja_can_be_closed(self):
        for tipo in ('BUFET', 'CANCHA'):
            with self.subTest(tipo=tipo):
                caja = self._caja(tipo)
                url = f"{reverse('cerrar_caja')}?sede={self.sede.pk}&tipo={tipo}"
                self.assertContains(self.client.get(url), 'Confirmar y Cerrar Caja')
                response = self.client.post(
                    url, {'monto_final_real': '100', 'fecha': '2026-08-26'}
                )
                self.assertRedirects(response, reverse('turno_grid'))
                caja.refresh_from_db()
                self.assertFalse(caja.abierta)
                self.assertEqual(caja.fecha.isoformat(), '2026-08-26')

    def test_pages_without_todays_caja_lead_to_closing_the_previous_one(self):
        self._caja('BUFET')
        self._son_las(6)
        for vista in ('registrar_compra', 'registrar_egreso'):
            with self.subTest(vista=vista):
                response = self.client.get(reverse(vista), follow=True)
                self.assertContains(response, 'Cerrar caja del 26/08/2026')
                self.assertContains(response, f'sede={self.sede.pk}&tipo=BUFET&fecha=2026-08-26')

    def test_late_sale_is_dated_at_the_end_of_the_previous_day(self):
        caja = self._caja('BUFET')
        articulo = Articulo.objects.create(
            descripcion='Agua', precio_costo=1, precio_venta=2, sede=self.sede,
        )
        self.client.post(reverse('registrar_venta'), {
            'fecha_venta': '2026-08-26', 'usuario': self.user.pk,
            'monto_efectivo': '2', 'monto_transferencia': '0',
            'itemventa_set-TOTAL_FORMS': '1', 'itemventa_set-INITIAL_FORMS': '0',
            'itemventa_set-0-articulo': articulo.pk, 'itemventa_set-0-cantidad': '1',
            'itemventa_set-0-precio_venta_momento': '2',
        })
        venta = Venta.objects.get(caja=caja)
        self.assertEqual(
            timezone.localtime(venta.fecha).replace(tzinfo=None),
            datetime(2026, 8, 26, 23, 59, 59),
        )

    def test_jornada_changes_at_cutoff_hour(self):
        for hora, minuto, dia in ((0, 0, 26), (5, 59, 26), (6, 0, 27), (23, 59, 27)):
            with self.subTest(hora=hora, minuto=minuto):
                self._son_las(hora, minuto)
                self.assertEqual(fecha_jornada(), date(2026, 8, dia))
        with override_settings(HORA_CORTE_JORNADA=0):
            self._son_las(0)
            self.assertEqual(fecha_jornada(), date(2026, 8, 27))

    def test_before_cutoff_operations_use_previous_day_caja(self):
        caja = self._caja('BUFET')
        self.assertContains(self.client.get(reverse('registrar_venta')), 'value="2026-08-26"')
        self.assertEqual(
            self.client.get(reverse('registrar_compra')).context['caja_abierta'], caja
        )
        self.client.post(reverse('registrar_egreso'), {
            'monto': '10', 'descripcion': 'Hielo', 'metodo_pago': 'efectivo',
        })
        self.assertEqual(MovimientoCaja.objects.get(tipo='egreso').caja, caja)

    def test_caja_opened_before_cutoff_belongs_to_previous_day(self):
        url = reverse('abrir_caja')
        self.assertContains(self.client.get(url), 'se abrirá con fecha <strong>26/08/2026')
        self.client.post(url, {'monto_inicial': '0', 'sede': self.sede.pk, 'tipo': 'BUFET'})
        self.assertEqual(Caja.objects.get().fecha, date(2026, 8, 26))


class TurnosDeMadrugadaTests(TestCase):
    """El turno de las 00:00 del 01/09 pertenece a la jornada del lunes 31/08."""

    def setUp(self):
        reloj = patch('django.utils.timezone.now')
        reloj.start().return_value = timezone.make_aware(datetime(2026, 9, 1, 0, 30))
        self.addCleanup(reloj.stop)
        self.user = get_user_model().objects.create_superuser(username='admin', password='password')
        self.sede = Sede.objects.create(nombre='Sede', direccion='Dirección')
        self.cancha = Cancha.objects.create(sede=self.sede, nombre='Cancha 1')
        self.client.force_login(self.user)
        self.url = reverse('turno_grid')
        self.caja = Caja.objects.create(
            sede=self.sede, fecha=date(2026, 8, 31), tipo='CANCHA',
            usuario_apertura=self.user, monto_inicial=0,
        )

    def _crear(self, hora=0, jornada='31/08/2026'):
        self.client.post(self.url, {
            'nuevo_turno': '1', 'cancha_id': self.cancha.pk, 'hora': hora,
            'date': jornada, 'nombre_cliente': 'Juan', 'telefono': '11',
            'monto_efectivo': '50', 'monto_transferencia': '0',
        })
        return Turno.objects.latest('pk')

    def test_created_with_real_datetime_and_charged_to_jornada_caja(self):
        turno = self._crear()
        self.assertEqual(
            timezone.localtime(turno.fecha_hora_inicio).replace(tzinfo=None),
            datetime(2026, 9, 1, 0, 0),
        )
        self.assertEqual(MovimientoCaja.objects.get(turno=turno).caja, self.caja)

    def test_grid_shows_it_in_the_same_day(self):
        turno = self._crear()
        response = self.client.get(self.url)
        self.assertEqual(response.context['selected_date'], date(2026, 8, 31))
        self.assertEqual(
            [slot.hour for slot in response.context['time_slots']], [*range(13, 24), 0, 1]
        )
        self.assertEqual(response.context['turnos_grid'][self.cancha.pk][0], turno)
        siguiente = self.client.get(self.url, {'date': '2026-09-01'})
        self.assertIsNone(siguiente.context['turnos_grid'][self.cancha.pk][0])
        semana = self.client.get(self.url, {'view': 'week'})
        self.assertEqual(
            semana.context['turnos_grid'][self.cancha.pk][date(2026, 8, 31)], {0: turno}
        )

    def test_reports_count_it_in_the_same_day_and_month(self):
        self._crear()
        datos = self.client.get(
            reverse('reporte_diario'), {'date': '2026-08-31'}
        ).context['report_data']
        self.assertEqual(datos['specific_data']['turnos_count'], 1)
        for mes, cantidad in ((8, 1), (9, 0)):
            response = self.client.get(reverse('reporte_mensual'), {'month': mes, 'year': 2026})
            self.assertEqual(response.context['specific_data']['turnos_count'], cantidad)

    @override_settings(HORA_CORTE_JORNADA=0)
    def test_without_cutoff_grid_ends_at_23(self):
        response = self.client.get(self.url)
        self.assertEqual([s.hour for s in response.context['time_slots']], list(range(13, 24)))
        self.assertEqual(response.context['selected_date'], date(2026, 9, 1))


class EditarTurnoPagadoTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username='admin', password='password')
        self.sede = Sede.objects.create(nombre='Sede', direccion='Dirección')
        self.cancha = Cancha.objects.create(sede=self.sede, nombre='Cancha 1')
        Configuracion.objects.create(precio_turno=50)
        Group.objects.create(name='Administrador').user_set.add(self.user)
        self.jornada = fecha_jornada()
        self.caja = Caja.objects.create(
            sede=self.sede, fecha=self.jornada, tipo='CANCHA',
            usuario_apertura=self.user, monto_inicial=0,
        )
        self.client.force_login(self.user)
        self._post(nuevo_turno='1', monto_efectivo='30', monto_transferencia='20')
        self.turno = Turno.objects.get()

    def _post(self, **datos):
        response = self.client.post(reverse('turno_grid'), {
            'cancha_id': self.cancha.pk, 'hora': 20,
            'date': self.jornada.strftime('%d/%m/%Y'),
            'nombre_cliente': 'Juan', 'telefono': '11', **datos,
        })
        self.assertEqual(response.status_code, 302)

    def _editar(self, **datos):
        self._post(editar_turno='1', turno_id=self.turno.pk, **datos)
        self.turno.refresh_from_db()

    def _cerrar_caja(self):
        Caja.objects.update(abierta=False)

    def _assert_pagos(self, efectivo, banco):
        self.assertEqual(
            (self.turno.monto_efectivo, self.turno.monto_transferencia), (efectivo, banco)
        )
        movimientos = dict(
            MovimientoCaja.objects.filter(turno=self.turno, caja=self.caja)
            .values_list('metodo_pago', 'monto')
        )
        esperado = {'efectivo': efectivo, 'banco': banco}
        self.assertEqual(movimientos, {k: v for k, v in esperado.items() if v})

    def test_closed_caja_keeps_payments_and_price_when_client_changes(self):
        self._cerrar_caja()
        Configuracion.objects.update(precio_turno=80)
        self._editar(telefono='22', nombre_cliente='Pedro')
        self.assertEqual(self.turno.cliente.nombre, 'Pedro')
        self.assertEqual(self.turno.precio_total, 50)
        self._assert_pagos(30, 20)
        self.assertFalse(Notificacion.objects.exists())

    def test_closed_caja_rejects_payment_changes_including_zero(self):
        self._cerrar_caja()
        for efectivo in ('0', '45'):
            with self.subTest(efectivo=efectivo):
                self._editar(monto_efectivo=efectivo, monto_transferencia='0')
                self._assert_pagos(30, 20)

    def test_missing_amounts_do_not_clear_payments_if_caja_was_reopened(self):
        self._editar()
        self._assert_pagos(30, 20)

    def test_open_caja_allows_changing_and_clearing_payments(self):
        self._editar(monto_efectivo='50', monto_transferencia='0')
        self._assert_pagos(50, 0)
        self._editar(monto_efectivo='0', monto_transferencia='0')
        self._assert_pagos(0, 0)

    def test_saving_from_admin_keeps_movements_of_closed_caja(self):
        self._cerrar_caja()
        self.turno.observaciones = 'Nota'
        self.turno.save(user=self.user)
        self._assert_pagos(30, 20)

    def _borrar(self):
        return self.client.post(reverse('eliminar_turno', args=[self.turno.pk]))

    def test_paid_turno_cannot_be_deleted_with_closed_caja(self):
        self._cerrar_caja()
        response = self._borrar()
        self.assertIn('No se puede borrar', [str(m) for m in response.wsgi_request._messages][-1])
        self._assert_pagos(30, 20)
        self.assertFalse(Notificacion.objects.exists())

    def test_paid_turno_can_be_deleted_with_open_caja(self):
        self._borrar()
        self.assertFalse(Turno.objects.exists())
        self.assertFalse(MovimientoCaja.objects.exists())

    def test_admin_cannot_delete_paid_turno_with_closed_caja(self):
        self._cerrar_caja()
        self.client.post(reverse('admin:core_turno_delete', args=[self.turno.pk]), {'post': 'yes'})
        self.client.post(reverse('admin:core_turno_changelist'), {
            'action': 'delete_selected', '_selected_action': [self.turno.pk], 'post': 'yes',
        })
        self.client.post(reverse('admin:core_cancha_delete', args=[self.cancha.pk]), {'post': 'yes'})
        self._assert_pagos(30, 20)
        self.assertTrue(Turno.objects.filter(pk=self.turno.pk).exists())

    def test_editing_renames_client_with_same_phone(self):
        cliente = self.turno.cliente
        self._editar(nombre_cliente='Juan Pérez')
        self.assertEqual(self.turno.cliente, cliente)
        self.assertEqual(self.turno.cliente.nombre, 'Juan Pérez')

    def test_editing_client_without_phone_does_not_duplicate_it(self):
        Cliente.objects.update(telefono=None)
        self._editar(nombre_cliente='Juan Pérez', telefono='')
        self.assertEqual(Cliente.objects.get().nombre, 'Juan Pérez')

    def test_phone_of_another_client_uses_it_without_renaming(self):
        ana = Cliente.objects.create(nombre='Ana', telefono='22')
        self._editar(telefono='22', nombre_cliente='Pedro')
        self.assertEqual(self.turno.cliente, ana)
        self.assertEqual(self.turno.cliente.nombre, 'Ana')
        self.assertContains(self.client.get(reverse('turno_grid')), 'ya pertenece a Ana')
