# -*- coding: utf-8 -*-
"""Datos extra en la cabecera de /Pedido/Create (`_wis_extras_pedido`, ticket 3808).

Otros módulos agregan campos a la cabecera (Fenicio manda el pedido web en `memo`). Sin
extras, el pedido tiene que salir exactamente igual que antes, y un extra nunca pisa lo que
ya arma `insertarPedidos`. No golpea la red: `consultarAPI` se mockea.
"""
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase, tagged

MODELO_API = 'odoo.addons.integracion_wis.models.models.IntegracionWIS'
MODELO_PICKING = 'odoo.addons.integracion_wis.models.stock_picking.StockPicking'


@tagged('post_install', '-at_install', 'wis_pedido_extras')
class TestPedidoExtrasWIS(TransactionCase):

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
            'name': 'Extras WIS', 'type': 'product', 'barcode': 'TEST-EXTRAS-1',
            'codigo_unico': 'PRD-TEST-EXTRAS-1',
        })
        salida = cls.env['stock.picking.type'].search(
            [('code', '=', 'outgoing'), ('company_id', '=', cls.env.company.id)], limit=1)
        cls.tipo = salida.copy({'name': 'Salida extras WIS', 'tipo_agente_wis': 'CLI',
                                'tipo_expedicion_wis': 'WIS'})
        cls.cliente = cls.env['res.partner'].create({'name': 'Cliente extras',
                                                     'codigo_unico_cliente': 'CLI-EXTRAS'})

    def _picking(self):
        origen = self.tipo.default_location_src_id
        destino = self.env.ref('stock.stock_location_customers')
        return self.env['stock.picking'].create({
            'picking_type_id': self.tipo.id, 'partner_id': self.cliente.id,
            'location_id': origen.id, 'location_dest_id': destino.id,
            'move_ids': [(0, 0, {
                'name': self.producto.name, 'product_id': self.producto.id,
                'product_uom_qty': 2, 'product_uom': self.producto.uom_id.id,
                'location_id': origen.id, 'location_dest_id': destino.id,
            })],
        })

    def _payload(self, picking):
        with patch(f'{MODELO_API}.consultarAPI', return_value={}) as api:
            self.config.insertarPedidos(picking, 'VEN')
        return api.call_args.kwargs['body']

    def test_sin_extras_el_pedido_sale_igual_que_antes(self):
        picking = self._picking()
        ahora = fields.Datetime.now()
        with patch('odoo.fields.Datetime.now', return_value=ahora):
            body = self._payload(picking)
        self.assertEqual(body, {
            'empresa': self.config.empresa_id,
            'dsReferencia': f'Creación de Pedido desde Odoo: {picking.name}',
            'archivo': 'Archivo',
            'pedidos': [{
                'tipoExpedicion': 'WIS',
                'nroPedido': f'W-P-{picking.id}',
                'comparteContenedorEntrega': picking.name,
                'codigoAgente': 'CLI-EXTRAS',
                'tipoAgente': 'CLI',
                'fechaEntrega': max(picking.scheduled_date, ahora).isoformat(),
                'tipoPedido': 'VEN',
                'direccion': picking.location_dest_id.name,
                'detalles': [{
                    'codigoProducto': 'PRD-TEST-EXTRAS-1', 'identificador': '*',
                    'cantidad': 2.0, 'memo': 'TEST-EXTRAS-1',
                }],
            }],
        })

    def test_los_extras_se_agregan_a_la_cabecera(self):
        picking = self._picking()
        with patch(f'{MODELO_PICKING}._wis_extras_pedido', return_value={'memo': 'Pedido X'}):
            pedido = self._payload(picking)['pedidos'][0]
        self.assertEqual(pedido['memo'], 'Pedido X')
        self.assertEqual(pedido['detalles'][0]['memo'], 'TEST-EXTRAS-1', 'el memo del producto no cambia')

    def test_un_extra_no_pisa_lo_que_ya_va_ni_manda_vacios(self):
        picking = self._picking()
        extras = {'nroPedido': 'PISADO', 'tipoPedido': 'PISADO', 'memo1': '', 'anexo1': False}
        with patch(f'{MODELO_PICKING}._wis_extras_pedido', return_value=extras):
            pedido = self._payload(picking)['pedidos'][0]
        self.assertEqual(pedido['nroPedido'], f'W-P-{picking.id}')
        self.assertEqual(pedido['tipoPedido'], 'VEN')
        self.assertNotIn('memo1', pedido)
        self.assertNotIn('anexo1', pedido)
