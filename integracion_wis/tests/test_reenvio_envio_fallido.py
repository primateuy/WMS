# -*- coding: utf-8 -*-
"""Una operación cuyo envío a WIS falló se puede volver a integrar a mano.

Producción, 16-12-2026 (ticket #3773): 75 preparaciones WEB quedaron «sin enviar» porque WIS
rechazó el agente. Odoo les dejó igual su código W-P-<id>, y desde ahí «Integrar con WMS» las
salteaba en silencio por tener código. Ahora el reenvío manual las toma, pero sólo cuando es
seguro que WIS no tiene el pedido.

No golpean la red: se verifica que la operación se ENCOLA, no que salga.
"""
from datetime import timedelta

from odoo import fields
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install', 'wis_envios')
class TestReenvioEnvioFallido(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Config = cls.env['integracion_wis.integracion_wis']
        config = Config.search([('company_id', '=', cls.env.company.id)], limit=1) or Config.create({
            'client_id': 'test', 'client_secret': 'test', 'empresa_id': 1,
            'url_access_token': 'https://example.invalid/token',
            'apiLink': 'https://example.invalid/api', 'company_id': cls.env.company.id,
        })
        config.write({'comunicacion_activa': True, 'token': 'tok',
                      'expiracionToken': fields.Datetime.now() + timedelta(hours=1),
                      'pausa_hasta': False, 'pausa_fallos': 0})
        almacen = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.tipo = almacen.out_type_id
        cls.tipo.write({'integracion_wms': True, 'adquiere_codigo_unico_wms': False,
                        'tipo_agente_wis': 'CLI', 'estado_disparo_wis': 'waiting',
                        'integracion_manual_wis': False})
        cls.origen = almacen.lot_stock_id
        cls.destino = cls.env.ref('stock.stock_location_customers')
        cls.cliente = cls.env['res.partner'].create({'name': 'Cliente reenvío'})
        cls.producto = cls.env['product.product'].create({'name': 'Prenda reenvío', 'type': 'product'})

    def _picking_fallido(self, logs=('error',)):
        """Una operación como las de producción: sin enviar, con su código propio y fallida."""
        picking = self.env['stock.picking'].with_context(skip_wms_integration=True).create({
            'picking_type_id': self.tipo.id, 'partner_id': self.cliente.id,
            'location_id': self.origen.id, 'location_dest_id': self.destino.id,
            'move_ids': [(0, 0, {
                'name': self.producto.name, 'product_id': self.producto.id,
                'product_uom_qty': 1, 'product_uom': self.producto.uom_id.id,
                'location_id': self.origen.id, 'location_dest_id': self.destino.id,
            })],
        })
        picking.with_context(skip_wms_integration=True).write({
            'codigo_unico': f"W-P-{picking.id}", 'wms_estado': 'sin_enviar'})
        # Sin el `skip_wms_integration` de la creación: ese contexto apaga todo envío.
        picking = self.env['stock.picking'].browse(picking.id)
        for resultado in logs:
            picking._wis_registrar_envio(
                picking.codigo_unico, 'NORM', ok=(resultado == 'exito'),
                error=None if resultado == 'exito' else 'El partner no tiene Identificación WIS Cliente')
        return picking

    def _cola(self, picking):
        return self.env['wis.picking.cola'].search([('picking_id', '=', picking.id)])

    def test_fallido_se_reintegra_a_mano(self):
        picking = self._picking_fallido()
        self.assertTrue(picking._wis_reenvio_manual_permitido())
        integradas = picking.action_integrar_wms_manual()
        self.assertEqual(integradas, picking)
        self.assertEqual(picking.wms_estado, 'en_cola')
        self.assertEqual(picking.codigo_unico, f"W-P-{picking.id}", 'conserva su código')
        self.assertTrue(self._cola(picking))

    def test_dos_intentos_fallidos_tambien(self):
        picking = self._picking_fallido(logs=('error', 'error'))
        self.assertTrue(picking._wis_reenvio_manual_permitido())

    def test_con_un_envio_exitoso_no_se_reenvia(self):
        picking = self._picking_fallido(logs=('error', 'exito'))
        self.assertFalse(picking._wis_reenvio_manual_permitido())
        picking.action_integrar_wms_manual()
        self.assertEqual(picking.wms_estado, 'sin_enviar')
        self.assertFalse(self._cola(picking))

    def test_sin_registro_de_envio_no_se_reenvia(self):
        picking = self._picking_fallido(logs=())
        self.assertFalse(picking._wis_reenvio_manual_permitido())

    def test_codigo_heredado_no_se_reenvia(self):
        """Un backorder lleva el código del original: ese pedido WIS sí lo tiene."""
        original = self._picking_fallido()
        heredero = self._picking_fallido()
        heredero.with_context(skip_wms_integration=True).codigo_unico = original.codigo_unico
        self.assertFalse(heredero._wis_reenvio_manual_permitido())

    def test_wis_sin_respuesta_no_se_reenvia(self):
        """Un timeout no prueba que WIS no lo haya recibido."""
        picking = self._picking_fallido()
        self.env['wis.envio.log'].sudo().create({
            'metodo': 'POST', 'endpoint': '/Pedido/Create', 'resultado': 'error',
            'codigo_unico': picking.codigo_unico, 'error': 'Read timed out',
        })
        self.assertFalse(picking._wis_reenvio_manual_permitido())

    def test_wis_rechazo_si_se_reenvia(self):
        picking = self._picking_fallido()
        self.env['wis.envio.log'].sudo().create({
            'metodo': 'POST', 'endpoint': '/Pedido/Create', 'resultado': 'rechazado',
            'status_http': 400, 'codigo_unico': picking.codigo_unico,
        })
        self.assertTrue(picking._wis_reenvio_manual_permitido())

    def test_el_disparo_automatico_no_reintenta(self):
        picking = self._picking_fallido()
        picking.with_context(wis_encolar_envios=True)._enviar_wis_si_corresponde('assign')
        self.assertEqual(picking.wms_estado, 'sin_enviar')
        self.assertFalse(self._cola(picking))
