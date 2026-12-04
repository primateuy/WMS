# -*- coding: utf-8 -*-
"""Anulaciones de WIS: una línea en 0 no anula nada.

Producción, 02-12-2026 20:33-20:46: WIS repitió anulaciones ya hechas con CantidadAnulada 0 en
todas las líneas. Odoo lo tomaba como «anulación total» y canceló 801 operaciones enteras,
~69.000 u. que WIS no había anulado y seguía preparando.

- Detalles todos en 0: no se anula nada.
- Sin detalles: anulación total (como siempre).
- Anulada mayor al saldo: se anula el saldo (antes se rechazaba la línea y quedaba viva).
- Un código con varias operaciones: se anula la que está abierta.
"""
from odoo.tests.common import tagged

from .test_webhook_multipedido import WisMultipedidoCase


@tagged('post_install', '-at_install', 'wis_anulacion_cero')
class TestAnulacionLineasCero(WisMultipedidoCase):

    def setUp(self):
        super().setUp()
        self.tipo.metodo_cancelacion_wis = True
        self.pedido = self._preparo(self.tiendas[0], [(self.producto_a, 10), (self.producto_b, 6)])

    def _anular(self, codigo, detalles):
        self.controller._handle_pedidos_anulados({'pedidosAnulados': [{
            'pedido': codigo, 'codigoAgente': 'CLI-TEST', 'detalles': detalles}]})

    @staticmethod
    def _det(producto, cantidad):
        return {'producto': producto.codigo_unico, 'cantidadAnulada': cantidad,
                'motivo': 'test', 'fechaAlta': '02/12/2026 20:33'}

    def _demanda(self, picking, producto):
        return sum(picking.move_ids.filtered(lambda m: m.product_id == producto)
                   .mapped('product_uom_qty'))

    def test_todas_las_lineas_en_cero_no_anulan_nada(self):
        self._anular(self.pedido.codigo_unico, [self._det(self.producto_a, 0),
                                                self._det(self.producto_b, 0)])
        self.assertNotEqual(self.pedido.state, 'cancel')
        self.assertEqual(self._demanda(self.pedido, self.producto_a), 10)
        self.assertEqual(self._demanda(self.pedido, self.producto_b), 6)
        aviso = self.env['wms.integracion.log'].search(
            [('picking_id', '=', self.pedido.id), ('resultado', '=', 'omitido')], limit=1)
        self.assertIn('todas las líneas en 0', aviso.texto)

    def test_una_linea_en_cero_y_otra_con_cantidad(self):
        self._anular(self.pedido.codigo_unico, [self._det(self.producto_a, 0),
                                                self._det(self.producto_b, 2)])
        self.assertNotEqual(self.pedido.state, 'cancel')
        self.assertEqual(self._demanda(self.pedido, self.producto_a), 10)
        self.assertEqual(self._demanda(self.pedido, self.producto_b), 4)

    def test_sin_detalles_sigue_siendo_anulacion_total(self):
        self._anular(self.pedido.codigo_unico, [])
        self.assertEqual(self.pedido.state, 'cancel')

    def test_anulada_mayor_al_saldo_anula_el_saldo(self):
        self._anular(self.pedido.codigo_unico, [self._det(self.producto_b, 12)])
        self.assertEqual(self._demanda(self.pedido, self.producto_b), 0)
        self.assertEqual(self._demanda(self.pedido, self.producto_a), 10)
        error = self.env['wms.integracion.log'].search(
            [('picking_id', '=', self.pedido.id), ('texto', 'ilike', 'VAL-03')], limit=1)
        self.assertIn('excedente 6', error.texto)

    def test_codigo_con_operacion_cerrada_anula_la_abierta(self):
        # Una operación ya validada con el mismo código, creada ANTES (id menor que el saldo).
        cerrada = self.pedido
        saldo = self._preparo(self.tiendas[0], [(self.producto_a, 4)])
        saldo.with_context(skip_wms_integration=True).codigo_unico = cerrada.codigo_unico
        cerrada.with_context(skip_wms_integration=True).action_cancel()
        self._anular(cerrada.codigo_unico, [self._det(self.producto_a, 3)])
        self.assertEqual(self._demanda(saldo, self.producto_a), 1)
