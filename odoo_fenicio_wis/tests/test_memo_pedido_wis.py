# -*- coding: utf-8 -*-
"""El pedido a WIS de un pedido web lleva «Pedido WEB #94274 - SOFEN00035» en `memo` (ticket 3808).

El operario de WIS no tenía cómo saber a qué pedido de la tienda correspondía cada preparación.
No golpean la red: `consultarAPI` se mockea.
"""
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.odoo_fenicio_wis.models.stock_picking import (
    CAMPO_WIS_PEDIDO_WEB, LARGO_CAMPO_WIS_PEDIDO_WEB)

MODELO_API = 'odoo.addons.integracion_wis.models.models.IntegracionWIS'
MODELO_PICKING = 'odoo.addons.odoo_fenicio_wis.models.stock_picking.StockPicking'


@tagged('post_install', '-at_install', 'fenicio_3808')
class TestMemoPedidoWis(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, skip_wms_integration=True, _avoid_wms=True))
        cls.config = cls.env['integracion_wis.integracion_wis'].search(
            [('company_id', '=', cls.env.company.id)], limit=1
        ) or cls.env['integracion_wis.integracion_wis'].create({
            'client_id': 'test', 'client_secret': 'test', 'empresa_id': 1,
            'url_access_token': 'https://example.invalid/token',
            'apiLink': 'https://example.invalid/api', 'company_id': cls.env.company.id,
        })
        cls.producto = cls.env['product.product'].create({
            'name': 'Producto 3808 WIS', 'type': 'product', 'barcode': 'TEST-3808-WIS',
            'codigo_unico': 'PRD-TEST-3808-WIS',
        })
        cls.cliente = cls.env['res.partner'].create({'name': 'Cliente 3808 WIS',
                                                     'codigo_unico_cliente': 'CLI-3808'})
        salida = cls.env['stock.picking.type'].search(
            [('code', '=', 'outgoing'), ('company_id', '=', cls.env.company.id)], limit=1)
        cls.tipo = salida.copy({'name': 'Salida 3808 WIS', 'tipo_agente_wis': 'CLI'})

    def _traslado(self, **venta):
        orden = self.env['sale.order']
        if venta:
            orden = orden.create({'partner_id': self.cliente.id, **venta})
        origen = self.tipo.default_location_src_id
        destino = self.env.ref('stock.stock_location_customers')
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.tipo.id, 'partner_id': self.cliente.id,
            'location_id': origen.id, 'location_dest_id': destino.id,
            'move_ids': [(0, 0, {
                'name': self.producto.name, 'product_id': self.producto.id,
                'product_uom_qty': 1, 'product_uom': self.producto.uom_id.id,
                'location_id': origen.id, 'location_dest_id': destino.id,
            })],
        })
        # `sale_id` se calcula desde el grupo; acá se asigna como queda en un pedido real.
        picking.sale_id = orden
        return picking, orden

    def _payload(self, picking):
        with patch(f'{MODELO_API}.consultarAPI', return_value={}) as api:
            self.config.insertarPedidos(picking, 'WEB')
        return api.call_args.kwargs['body']

    def test_el_campo_es_memo(self):
        self.assertEqual(CAMPO_WIS_PEDIDO_WEB, 'memo')

    def test_pedido_web_va_en_memo_sin_tocar_lo_demas(self):
        picking, orden = self._traslado(id_order_fenicio='94274', numero_orden_fenicio='94274')
        body = self._payload(picking)
        pedido = body['pedidos'][0]
        self.assertEqual(pedido['memo'], f'Pedido WEB #94274 - {orden.name}')
        self.assertEqual(pedido['nroPedido'], f'W-P-{picking.id}')
        self.assertEqual(body['dsReferencia'], f'Creación de Pedido desde Odoo: {picking.name}')
        self.assertEqual(pedido['detalles'][0]['memo'], 'TEST-3808-WIS')

    def test_es_el_mismo_texto_que_el_eremito(self):
        picking, _orden = self._traslado(id_order_fenicio='94274', numero_orden_fenicio='94274')
        memo = self._payload(picking)['pedidos'][0]['memo']
        self.assertEqual(picking._get_remito_adenda().splitlines()[-1], memo)

    def test_venta_anterior_sin_numero_usa_el_id(self):
        picking, orden = self._traslado(id_order_fenicio='94274')
        self.assertEqual(self._payload(picking)['pedidos'][0]['memo'], f'Pedido WEB #94274 - {orden.name}')

    def test_respeta_el_largo_de_wis(self):
        picking, _orden = self._traslado(id_order_fenicio='94274')
        with patch(f'{MODELO_PICKING}._fenicio_pedido_web', return_value='X' * 1500):
            memo = self._payload(picking)['pedidos'][0]['memo']
        self.assertEqual(len(memo), LARGO_CAMPO_WIS_PEDIDO_WEB)

    def test_el_largo_se_mide_en_bytes(self):
        picking, _orden = self._traslado(id_order_fenicio='94274')
        with patch(f'{MODELO_PICKING}._fenicio_pedido_web', return_value='ñ' * 600):
            memo = self._payload(picking)['pedidos'][0]['memo']
        self.assertEqual(memo, 'ñ' * (LARGO_CAMPO_WIS_PEDIDO_WEB // 2))

    def test_pedido_que_no_es_de_fenicio_no_lleva_memo(self):
        for picking, _orden in (self._traslado(client_order_ref='X'), self._traslado()):
            pedido = self._payload(picking)['pedidos'][0]
            self.assertNotIn('memo', pedido)
            self.assertNotIn('False', str(pedido))

    def test_saldo_de_entrega_parcial_lleva_el_mismo_texto(self):
        """El saldo (backorder) hereda la venta por el grupo: mismo texto, otro nroPedido."""
        orden = self.env['sale.order'].create({'partner_id': self.cliente.id,
                                               'id_order_fenicio': '94274',
                                               'numero_orden_fenicio': '94274'})
        grupo = self.env['procurement.group'].create({'name': orden.name, 'sale_id': orden.id})
        otro = self.env['product.product'].create({
            'name': 'Producto 3808 WIS 2', 'type': 'product', 'barcode': 'TEST-3808-WIS-2',
            'codigo_unico': 'PRD-TEST-3808-WIS-2',
        })
        origen = self.tipo.default_location_src_id
        destino = self.env.ref('stock.stock_location_customers')
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.tipo.id, 'partner_id': self.cliente.id,
            'location_id': origen.id, 'location_dest_id': destino.id,
            'move_ids': [(0, 0, {
                'name': p.name, 'product_id': p.id, 'product_uom_qty': 1,
                'product_uom': p.uom_id.id, 'group_id': grupo.id,
                'location_id': origen.id, 'location_dest_id': destino.id,
            }) for p in (self.producto, otro)],
        })
        self.assertEqual(picking.sale_id, orden, 'la venta sale del grupo, como en el flujo real')
        # Lo que hace _create_backorder del core: copia el traslado y le pasa lo pendiente.
        saldo = picking._create_backorder_picking()
        picking.move_ids.filtered(lambda m: m.product_id == otro).write({'picking_id': saldo.id})
        self.assertEqual(saldo.sale_id, orden)
        pedido, pedido_saldo = (self._payload(p)['pedidos'][0] for p in (picking, saldo))
        self.assertEqual(pedido_saldo['memo'], f'Pedido WEB #94274 - {orden.name}')
        self.assertEqual(pedido_saldo['memo'], pedido['memo'])
        self.assertEqual(pedido_saldo['nroPedido'], f'W-P-{saldo.id}')
        self.assertNotEqual(pedido_saldo['nroPedido'], pedido['nroPedido'])
