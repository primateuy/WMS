# -*- coding: utf-8 -*-
"""Reenvío de un camión perdido: preparaciones de mercadería que Odoo ya había dado por hecha.

Producción, camión 23760 (01-12-2026), 597 pedidos que WIS reenvió un mes después:

- W-P-50207: el saldo abierto figuraba «despachado» sin estar validado; la preparación no lo
  encontraba y caía en una operación hecha («está en estado 'done'»).
- 15 pedidos: lo que traía la caja ya estaba hecho en el pedido. La preparación lo tomaba como
  reenvío sin registrar la caja, y el despacho fallaba con «No hay ninguna operación preparada …».
- 149 unidades en 47 cajas: la entrega a la tienda ya estaba validada desde octubre; la salida
  quedó en negativo sin paquete y la preparación la repuso dentro de la caja, sin compensar.
"""
from odoo.tests.common import tagged

from .test_webhook_multipedido import WisMultipedidoCase


@tagged('post_install', '-at_install', 'wis_reenvio_camion')
class TestReenvioCamion(WisMultipedidoCase):

    def _saldo(self, picking):
        return self.env['stock.picking'].search([
            ('codigo_unico', '=', picking.codigo_unico), ('state', 'not in', ('done', 'cancel'))])

    def _sin_registro_de_cajas(self, picking):
        """Como una tanda preparada antes de 0.10.0: sin registro de las cajas."""
        self.env['wis.preparacion.aplicada'].search([('pedido', '=', picking.codigo_unico)]).unlink()

    def _despacho(self, pedido, cajas):
        self.controller._handle_confirmacion_pedido({
            'fechaCierre': '03/11/2026', 'pedidos': [{'pedido': pedido}], 'contenedores': cajas})

    def test_saldo_marcado_despachado_recibe_la_preparacion(self):
        picking = self._preparo(self.tiendas[0], [(self.producto_a, 2), (self.producto_b, 1)])
        self._preparada([picking], [self._contenedor(
            'WISCO-SM1', 301, picking.codigo_unico, [(self.producto_a, 2)])])
        saldo = self._saldo(picking)
        self.assertEqual(len(saldo), 1)
        saldo.with_context(skip_wms_integration=True).wms_estado = 'despachado'

        # Antes: ValueError «Picking … está en estado 'done', no puede recibir actualizaciones».
        self._preparada([picking], [self._contenedor(
            'WISCO-SM2', 302, picking.codigo_unico, [(self.producto_b, 1)])])
        self.assertEqual(saldo.state, 'done')
        self.assertEqual(saldo.wms_estado, 'preparado')
        self.assertEqual(saldo.move_ids.quantity, 1)

    def test_saldo_con_cajas_de_wis_no_se_reabre(self):
        """Si WIS ya cargó cajas en el saldo, no se le carga otra encima."""
        picking = self._preparo(self.tiendas[1], [(self.producto_a, 2), (self.producto_b, 1)])
        self._preparada([picking], [self._contenedor(
            'WISCO-SC1', 303, picking.codigo_unico, [(self.producto_a, 2)])])
        saldo = self._saldo(picking)
        self.env['wis.preparacion.aplicada'].create({
            'pedido': picking.codigo_unico, 'contenedor': 'OTRA', 'picking_id': saldo.id})
        saldo.with_context(skip_wms_integration=True).wms_estado = 'despachado'
        self.assertIsNone(self.controller._wis_saldo_mal_marcado(
            picking.codigo_unico, [self._contenedor('X', 1, picking.codigo_unico, [(self.producto_b, 1)])]))
        self.assertEqual(saldo.wms_estado, 'despachado')

    def test_reenvio_registra_las_cajas_y_el_despacho_no_falla(self):
        tienda = self.tiendas[2]
        picking = self._preparo(tienda, [(self.producto_a, 2), (self.producto_b, 2)])
        self._preparada([picking], [self._contenedor(
            'WISCO-RV1', 304, picking.codigo_unico, [(self.producto_a, 2)])])
        # La tanda se registró antes del registro de cajas y ya salió en un camión.
        self._sin_registro_de_cajas(picking)
        picking.with_context(skip_wms_integration=True).wms_estado = 'despachado'

        caja = self._contenedor('WISCO-RV2', 305, picking.codigo_unico, [(self.producto_a, 2)])
        self._preparada([picking], [caja])
        aplicada = self.env['wis.preparacion.aplicada'].search([
            ('pedido', '=', picking.codigo_unico), ('contenedor', '=', '305')])
        self.assertEqual(aplicada.picking_id, picking)
        self.assertTrue(aplicada.despachado)

        # Antes: UserError «No hay ninguna operación preparada … con los contenedores».
        self._despacho(picking.codigo_unico, [caja])
        saldo = self._saldo(picking)
        self.assertEqual(saldo.move_ids.product_id, self.producto_b, "el saldo queda como estaba")

    def test_preparado_sin_entrega_pendiente_compensa_el_negativo(self):
        tienda = self.tiendas[3]
        picking = self._preparo(tienda, [(self.producto_a, 2)])
        entrega = self._entrega(tienda, picking)
        # La entrega a la tienda se validó antes de que WIS preparara: la salida queda en -2.
        for move in entrega.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        entrega.with_context(skip_wms_integration=True)._action_done()
        self.assertEqual(entrega.state, 'done')
        Quant = self.env['stock.quant']
        salida = tienda['salida']
        self.assertEqual(Quant._get_available_quantity(
            self.producto_a, salida, allow_negative=True), -2)

        self._preparada([picking], [self._contenedor(
            'WISCO-CN1', 306, picking.codigo_unico, [(self.producto_a, 2)])])
        self.assertEqual(picking.state, 'done')
        quants = Quant.search([('product_id', '=', self.producto_a.id), ('location_id', '=', salida.id)])
        self.assertEqual(sum(quants.mapped('quantity')), 0, "el total de la salida no cambia")
        self.assertFalse(quants.filtered(lambda q: q.quantity != 0),
                         "sin positivo en la caja ni negativo suelto")

    def test_con_entrega_pendiente_la_caja_queda_entera(self):
        tienda = self.tiendas[4]
        picking = self._preparo(tienda, [(self.producto_a, 2)])
        self._entrega(tienda, picking)
        self._preparada([picking], [self._contenedor(
            'WISCO-CP1', 307, picking.codigo_unico, [(self.producto_a, 2)])])
        paquete = picking.move_line_ids.result_package_id
        self.assertEqual(sum(paquete.quant_ids.mapped('quantity')), 2)
