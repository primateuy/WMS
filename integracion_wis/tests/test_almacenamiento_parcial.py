# -*- coding: utf-8 -*-
"""Almacenamiento de WIS: cada aviso guarda sólo lo que trae.

Producción, 15-10 al 02-12-2026: de 160 almacenamientos se aplicó 1 y quedaron ~148.000 u. de
importaciones en POLO/Entrada.

- 101 llegaron sin `serializado` (sólo agenda + etiqueta): ahora la recepción sale de la agenda.
- 58 traían el código, pero Odoo tomaba el saldo pendiente de la recepción en vez de la parte
  recibida y los rechazaba («se espera done»).
- WIS manda un aviso POR ETIQUETA: si el primero validara la operación entera, el resto se
  perdería. Cada aviso marca sólo lo suyo y lo demás queda en un saldo con el mismo código.
- El sobrante de crossdock se guarda con una operación de tipo «Entrega» (outgoing).
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.integracion_wis.controllers import controllers as wis_controllers


@tagged('post_install', '-at_install', 'wis_almacenamiento')
class TestAlmacenamientoParcial(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        config = cls.env['integracion_wis.integracion_wis'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        if config:
            config.comunicacion_activa = False
        almacen = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        vista = almacen.view_location_id
        Loc = cls.env['stock.location']
        cls.entrada = Loc.create({'name': 'Entrada alm test', 'usage': 'internal', 'location_id': vista.id})
        cls.existencias = Loc.create({'name': 'Existencias alm test', 'usage': 'internal', 'location_id': vista.id})
        cls.proveedor = cls.env.ref('stock.stock_location_suppliers')
        Tipo = cls.env['stock.picking.type']
        cls.tipo_rec = Tipo.create({'name': 'Recepción alm (test)', 'code': 'incoming', 'sequence_code': 'TRALM',
                                    'warehouse_id': almacen.id, 'create_backorder': 'always',
                                    'default_location_src_id': cls.proveedor.id,
                                    'default_location_dest_id': cls.entrada.id})
        cls.tipo_int = Tipo.create({'name': 'Guardado alm (test)', 'code': 'internal', 'sequence_code': 'TIALM',
                                    'warehouse_id': almacen.id, 'create_backorder': 'always',
                                    'default_location_src_id': cls.entrada.id,
                                    'default_location_dest_id': cls.existencias.id})
        cls.tipo_xd = Tipo.create({'name': 'Sobrante crossdock (test)', 'code': 'outgoing', 'sequence_code': 'TOALM',
                                   'warehouse_id': almacen.id, 'create_backorder': 'always',
                                   'default_location_src_id': cls.entrada.id,
                                   'default_location_dest_id': cls.existencias.id})
        cls.prod_a = cls._producto('Campera alm', 'PRD-TALM-A')
        cls.prod_b = cls._producto('Buzo alm', 'PRD-TALM-B')

    @classmethod
    def _producto(cls, nombre, codigo):
        p = cls.env['product.product'].create({'name': nombre, 'type': 'product'})
        p.with_context(_avoid_wms=True).codigo_unico = codigo
        return p

    def setUp(self):
        super().setUp()
        self.controller = wis_controllers.WebhookWIS()
        parche = patch.object(wis_controllers, 'request', SimpleNamespace(env=self.env))
        parche.start()
        self.addCleanup(parche.stop)

    # ------------------------------------------------------------------
    def _picking(self, tipo, origen, destino, cantidades, codigo, wms_estado):
        sin_wis = self.env['stock.picking'].with_context(skip_wms_integration=True)
        p = sin_wis.create({
            'picking_type_id': tipo.id, 'location_id': origen.id, 'location_dest_id': destino.id,
            'move_ids': [(0, 0, {'name': pr.name, 'product_id': pr.id, 'product_uom_qty': c,
                                 'product_uom': pr.uom_id.id, 'location_id': origen.id,
                                 'location_dest_id': destino.id}) for pr, c in cantidades]})
        p.action_confirm()
        p.with_context(skip_wms_integration=True).write({'codigo_unico': codigo, 'wms_estado': wms_estado})
        return p

    def _recepcion_recibida(self, codigo, cantidades, tipo_guardado=None):
        """Recepción validada en Entrada + su operación de guardado Entrada→Existencias."""
        rec = self._picking(self.tipo_rec, self.proveedor, self.entrada, cantidades, codigo, 'enviado')
        for m in rec.move_ids:
            m.write({'quantity': m.product_uom_qty, 'picked': True})
        rec.with_context(skip_wms_integration=True).button_validate()
        guardado = self._picking(tipo_guardado or self.tipo_int, self.entrada, self.existencias,
                                 cantidades, codigo, 'no_integrado')
        guardado.with_context(skip_wms_integration=True).action_assign()
        return rec, guardado

    def _confirmacion_recepcion(self, agenda, codigos):
        self.env['wis.webhook.log'].create({
            'tipo': 'confirmacionRecepcion', 'estado': 'exito', 'hora': '10:00:00',
            'request': json.dumps({'Id': 'ConfirmacionRecepcion', 'ConfirmacionRecepcion': {
                'Agenda': agenda, 'Referencias': [{'NumeroReferencia': c} for c in codigos]}}, indent=4)})

    def _almacenar(self, cantidades, serializado=None, agenda=None, etiqueta='1'):
        self.controller._handle_almacenamiento({
            'agenda': agenda, 'serializado': serializado, 'etiqueta': etiqueta, 'tipoEtiqueta': 'WE',
            'detalles': [{'producto': p.codigo_unico, 'cantidadAlmacenada': c, 'identificador': '*'}
                         for p, c in cantidades]})

    def _en(self, ubicacion, producto):
        return sum(self.env['stock.quant'].search(
            [('location_id', '=', ubicacion.id), ('product_id', '=', producto.id)]).mapped('quantity'))

    def _abiertas(self, codigo):
        return self.env['stock.picking'].search([
            ('codigo_unico', '=', codigo), ('location_id', '=', self.entrada.id),
            ('state', 'not in', ('done', 'cancel'))])

    # ------------------------------------------------------------------
    def test_sin_serializado_usa_la_agenda_y_guarda_solo_lo_del_aviso(self):
        _rec, guardado = self._recepcion_recibida('W-R-T1', [(self.prod_a, 10), (self.prod_b, 6)])
        self._confirmacion_recepcion(8552, ['W-R-T1'])
        self._almacenar([(self.prod_a, 4)], agenda=8552, etiqueta='44001')

        self.assertEqual(guardado.state, 'done')
        self.assertEqual(self._en(self.existencias, self.prod_a), 4)
        self.assertEqual(self._en(self.existencias, self.prod_b), 0)
        saldo = self._abiertas('W-R-T1')
        self.assertEqual(len(saldo), 1, "lo no guardado queda en un saldo con el mismo código")
        self.assertEqual(sum(saldo.move_ids.filtered(lambda m: m.product_id == self.prod_a)
                             .mapped('product_uom_qty')), 6)
        self.assertEqual(sum(saldo.move_ids.filtered(lambda m: m.product_id == self.prod_b)
                             .mapped('product_uom_qty')), 6)

    def test_avisos_por_etiqueta_van_consumiendo_el_saldo(self):
        self._recepcion_recibida('W-R-T2', [(self.prod_a, 10), (self.prod_b, 6)])
        self._confirmacion_recepcion(8396, ['W-R-T2'])
        self._almacenar([(self.prod_a, 4)], agenda=8396, etiqueta='1')
        self._almacenar([(self.prod_a, 6), (self.prod_b, 2)], agenda=8396, etiqueta='2')
        self._almacenar([(self.prod_b, 4)], agenda=8396, etiqueta='3')

        self.assertEqual(self._en(self.existencias, self.prod_a), 10)
        self.assertEqual(self._en(self.existencias, self.prod_b), 6)
        self.assertEqual(self._en(self.entrada, self.prod_a), 0)
        self.assertFalse(self._abiertas('W-R-T2'), "todo guardado: no queda saldo")

    def test_serializado_con_saldo_de_recepcion_abierto(self):
        # La recepción se recibió en parte: el saldo de la recepción comparte el código.
        rec = self._picking(self.tipo_rec, self.proveedor, self.entrada,
                            [(self.prod_a, 10)], 'W-R-T3', 'enviado')
        rec.move_ids.write({'quantity': 7, 'picked': True})
        rec.with_context(skip_wms_integration=True).button_validate()
        saldo_rec = self.env['stock.picking'].search([('backorder_id', '=', rec.id)])
        self.assertTrue(saldo_rec, "precondición: saldo de recepción abierto")
        guardado = self._picking(self.tipo_int, self.entrada, self.existencias,
                                 [(self.prod_a, 7)], 'W-R-T3', 'no_integrado')
        guardado.with_context(skip_wms_integration=True).action_assign()

        self._almacenar([(self.prod_a, 7)], serializado='W-R-T3')
        self.assertEqual(guardado.state, 'done')
        self.assertEqual(self._en(self.existencias, self.prod_a), 7)

    def test_sobrante_de_crossdock_con_tipo_entrega(self):
        _rec, sobrante = self._recepcion_recibida('W-R-T4', [(self.prod_a, 5)], tipo_guardado=self.tipo_xd)
        self._almacenar([(self.prod_a, 5)], serializado='W-R-T4')
        self.assertEqual(sobrante.state, 'done')
        self.assertEqual(self._en(self.existencias, self.prod_a), 5)

    def test_agenda_desconocida_da_error_claro(self):
        with self.assertRaisesRegex(ValueError, 'sin recepción confirmada para la agenda'):
            self._almacenar([(self.prod_a, 1)], agenda=99999)
