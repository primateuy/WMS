# -*- coding: utf-8 -*-
"""El alta de un agente respeta los largos que acepta WIS.

Producción, 17-12-2026: 11 direcciones de entrega de Fenicio no se pudieron dar de alta y sus
preparaciones quedaron trabadas. WIS rechaza el alta entera con un 400 si la localidad pasa
de 20 caracteres («Colonia Del Sacramento» tiene 22) o la dirección de 100 (se cortaba en 120).

No golpean la red: se reemplaza la llamada a la API y se mira lo que se iba a mandar.
"""
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from ..models.models import WIS_AGENTE_DIRECCION_MAX, WIS_AGENTE_LOCALIDAD_MAX


@tagged('post_install', '-at_install')
class TestAgenteLargos(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Config = cls.env['integracion_wis.integracion_wis']
        cls.config = Config.search([('company_id', '=', cls.env.company.id)], limit=1) or Config.create({
            'client_id': 'test', 'client_secret': 'test', 'empresa_id': 1,
            'url_access_token': 'https://example.invalid/token',
            'apiLink': 'https://example.invalid/api', 'company_id': cls.env.company.id,
        })

    def _agente_enviado(self, valores):
        partner = self.env['res.partner'].with_context(skip_wis_sync=True).create(
            dict({'name': 'Cliente largos'}, **valores))
        with patch.object(type(self.config), 'consultarAPI', autospec=True,
                          return_value={}) as llamada:
            self.config.insertarClienteOrSupplier(partner, 'CLI')
        return partner, llamada.call_args.kwargs['body']['agentes'][0]

    def test_localidad_larga_se_recorta(self):
        partner, agente = self._agente_enviado({'city': 'Colonia Del Sacramento'})
        self.assertEqual(agente['localidad'], 'COLONIA DEL SACRAMEN')
        self.assertEqual(len(agente['localidad']), WIS_AGENTE_LOCALIDAD_MAX)
        self.assertEqual(partner.city, 'Colonia Del Sacramento', 'la ficha no se toca')

    def test_direccion_larga_se_recorta(self):
        partner, agente = self._agente_enviado({
            'street': 'Calle 18 y 29 edificio Positano portería ' * 2,
            'street2': 'Entre ruta 71 esquina con 73', 'city': 'Punta Del Este', 'zip': '20100'})
        self.assertEqual(len(agente['direccion']), WIS_AGENTE_DIRECCION_MAX)
        self.assertTrue(agente['direccion'].startswith('Calle: Calle 18 y 29'))

    def test_valores_cortos_no_cambian(self):
        _partner, agente = self._agente_enviado({'street': 'Av. Prueba 987', 'city': 'Montevideo'})
        self.assertEqual(agente['localidad'], 'MONTEVIDEO')
        # El departamento lo puede completar la base por defecto: se mira que no se corte.
        self.assertTrue(agente['direccion'].startswith('Calle: Av. Prueba 987 - Montevideo'))
        self.assertLess(len(agente['direccion']), WIS_AGENTE_DIRECCION_MAX)
