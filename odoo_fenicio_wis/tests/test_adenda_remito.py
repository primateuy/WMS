# -*- coding: utf-8 -*-
"""El e-Remito de un pedido web lo nombra como «Pedido WEB #94274 - SOFEN00035» (ticket 3808).

El depósito no podía saber a qué pedido de la tienda correspondía cada traslado: el e-Remito
sólo traía los paquetes. No golpean la red: se llama al armado de la adenda, no a la emisión.
"""
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'fenicio_3808')
class TestAdendaRemito(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cliente = cls.env['res.partner'].create({'name': 'Cliente 3808'})
        # Tipos propios: el orden detrás de los paquetes de WIS no depende de la configuración
        # de la base.
        salida = cls.env['stock.picking.type'].search(
            [('code', '=', 'outgoing'), ('company_id', '=', cls.env.company.id)], limit=1)
        cls.tipo = salida.copy({'name': 'Salida 3808', 'integracion_wms': False})
        cls.tipo_wis = salida.copy({'name': 'Salida WIS 3808', 'integracion_wms': True})
        cls.producto = cls.env['product.product'].create({'name': 'Producto 3808', 'type': 'product'})

    def _traslado(self, tipo=None, nota='Nota previa', **venta):
        tipo = tipo or self.tipo
        # Se asigna la venta a mano: un traslado sin movimientos no tiene grupo, y `sale_id` se
        # calcula desde el grupo. Que un pedido real llegue con la venta lo prueba el recorrido
        # de punta a punta.
        orden = venta and self.env['sale.order'].create({'partner_id': self.cliente.id, **venta})
        picking = self.env['stock.picking'].create({
            'picking_type_id': tipo.id,
            'partner_id': self.cliente.id,
            'note': nota,
            'sale_id': orden and orden.id,
            'location_id': tipo.default_location_src_id.id,
            'location_dest_id': self.env.ref('stock.stock_location_customers').id,
        })
        return picking, orden

    def test_agrega_el_pedido_y_respeta_lo_anterior(self):
        picking, orden = self._traslado(id_order_fenicio='94274', numero_orden_fenicio='94274')
        self.assertEqual(picking._get_remito_adenda(), f'Nota previa\nPedido WEB #94274 - {orden.name}')

    def test_manda_el_numero_aunque_el_id_sea_distinto(self):
        picking, orden = self._traslado(id_order_fenicio='ID-1', numero_orden_fenicio='94274')
        self.assertEqual(picking._fenicio_pedido_web(), f'Pedido WEB #94274 - {orden.name}')

    def test_venta_anterior_sin_numero_usa_el_id(self):
        picking, orden = self._traslado(id_order_fenicio='94274')
        self.assertEqual(picking._fenicio_pedido_web(), f'Pedido WEB #94274 - {orden.name}')

    def test_sin_nota_queda_solo_la_linea(self):
        picking, orden = self._traslado(nota=False, id_order_fenicio='94274', numero_orden_fenicio='94274')
        self.assertEqual(picking._get_remito_adenda(), f'Pedido WEB #94274 - {orden.name}')

    def test_venta_que_no_es_de_fenicio_queda_igual(self):
        picking, _orden = self._traslado(client_order_ref='X')
        self.assertEqual(picking._fenicio_pedido_web(), '')
        self.assertEqual(picking._get_remito_adenda(), 'Nota previa')

    def test_sin_venta_queda_igual(self):
        picking, _orden = self._traslado()
        self.assertEqual(picking._get_remito_adenda(), 'Nota previa')

    def test_nunca_manda_false(self):
        picking, _orden = self._traslado(id_order_fenicio='94274')
        self.assertNotIn('False', picking._get_remito_adenda())

    def test_va_despues_de_los_paquetes_de_wis(self):
        picking, orden = self._traslado(tipo=self.tipo_wis, id_order_fenicio='94274',
                                        numero_orden_fenicio='94274')
        paquete = self.env['stock.quant.package'].create({'name': 'WISCO-3808'})
        self.env['stock.move.line'].create({
            'picking_id': picking.id, 'product_id': self.producto.id,
            'product_uom_id': self.producto.uom_id.id, 'quantity': 1,
            'location_id': picking.location_id.id, 'location_dest_id': picking.location_dest_id.id,
            'result_package_id': paquete.id,
        })
        self.assertEqual(picking._get_remito_adenda(),
                         f'Nota previa\nPaquetes: WISCO-3808\nPedido WEB #94274 - {orden.name}')
