# -*- coding: utf-8 -*-
"""Reprocesar un despacho no vuelve a avanzar las entregas de lo que ya despachó.

Producción, 02-12-2026: el reproceso de la notificación 1986 (camión 23760, 597 pedidos) terminó
sin errores, pero validó los 12 saldos de entrega que la primera corrida había dejado pendientes,
con 324 unidades de cajas que ya habían salido: doble despacho al tránsito de 12 sucursales.

El reproceso sólo avanza entregas de lo que despacha en ESA corrida. Para volver a intentar las
entregas de una corrida anterior está «Avanzar entregas».
"""
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import tagged

from .test_webhook_multipedido import WisMultipedidoCase

SIN_LIMITE = 10 ** 12


@tagged('post_install', '-at_install', 'wis_reproceso_entregas')
class TestReprocesoNoRedespacha(WisMultipedidoCase):

    def setUp(self):
        super().setUp()
        self.pickings, self.contenedores = self._cinco_pedidos()
        self.entregas = [self._entrega(t, p) for t, p in zip(self.tiendas, self.pickings)]
        self._preparada(self.pickings, self.contenedores)
        payload = {'Id': 'ConfirmacionPedido', 'NumeroInterfazEjecucion': 991986,
                   'confirmacionPedido': {
                       'fechaCierre': '01/12/2026',
                       'pedidos': [{'pedido': p.codigo_unico, 'codigoOrigen': 'API'}
                                   for p in self.pickings],
                       'contenedores': self.contenedores}}
        self.notif, _nueva = self.env['wis.notificacion']._registrar(
            'confirmacionPedido', 991986, payload)
        # Primera corrida: la entrega de la tienda C queda pendiente.
        self.pendiente = self.entregas[2]
        Picking = type(self.env['stock.picking'])
        original = Picking._wis_validar_lo_despachado
        pendiente = self.pendiente

        def validar(picking_self, lineas, origen_moves):
            if picking_self == pendiente:
                raise UserError("falla de prueba en una entrega")
            return original(picking_self, lineas, origen_moves)

        with patch.object(Picking, '_wis_validar_lo_despachado', validar):
            self.assertTrue(self.notif._procesar(SIN_LIMITE))
        self.assertEqual(self.notif.estado, 'con_errores')
        self.assertNotEqual(self.pendiente.state, 'done')

    def test_reproceso_no_avanza_entregas_de_lo_ya_despachado(self):
        self.notif.action_reprocesar()
        self.assertEqual(self.notif.despachado_previo_ids, self.notif.despachado_ids)
        self.assertTrue(self.notif._procesar(SIN_LIMITE))

        self.assertEqual(self.notif.estado, 'hecho', self.notif.errores)
        self.assertEqual(self.notif.entregas_total, 0, "no hay entregas nuevas que avanzar")
        self.assertNotEqual(self.pendiente.state, 'done', "no se vuelve a despachar")
        aviso = self.env['wms.integracion.log'].search([
            ('resultado', '=', 'omitido'), ('texto', 'ilike', 'Avanzar entregas')], limit=1)
        self.assertIn(self.pendiente.name, aviso.detalle)

    def test_avanzar_entregas_sigue_avanzando_lo_pendiente(self):
        self.notif.action_reprocesar()
        self.notif._procesar(SIN_LIMITE)
        self.notif.action_avanzar_entregas()
        self.assertTrue(self.notif._procesar(SIN_LIMITE))
        self.assertEqual(self.pendiente.state, 'done')
        self.assertEqual(self.notif.estado, 'hecho', self.notif.errores)
