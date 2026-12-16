# -*- coding: utf-8 -*-
"""Los contactos de una orden de Fenicio quedan dados de alta en WIS.

Producción, 16-12-2026 (ticket #3773): sólo llegaban a WIS los pedidos con retiro en tienda.
En un envío a domicilio la preparación WEB sale a nombre de la dirección de entrega (contacto
hijo del comprador), y esa dirección nunca se daba de alta: 75 preparaciones rechazadas con
«El partner no tiene Identificación WIS Cliente».

No golpean la red: se reemplaza el alta del agente en WIS.
"""
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestSyncFenicioWis(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Config = cls.env['integracion_wis.integracion_wis']
        config = Config.search([('company_id', '=', cls.env.company.id)], limit=1) or Config.create({
            'client_id': 'test', 'client_secret': 'test', 'empresa_id': 1,
            'url_access_token': 'https://example.invalid/token',
            'apiLink': 'https://example.invalid/api', 'company_id': cls.env.company.id,
        })
        config.write({'comunicacion_activa': True})
        cls.Config = type(Config)
        cls.Partner = cls.env['res.partner'].with_context(skip_vat_check=True)

    def _orden(self, sufijo, envio=True):
        orden = {
            'comprador': {
                'id': f'TEST-{sufijo}', 'email': f'test.{sufijo}@example.com',
                'nombre': 'Cliente', 'apellido': f'Fenicio {sufijo}', 'telefono': '099000000',
            },
            'entrega': {'tipo': 'RETIRO', 'local': '001', 'direccionEnvio': None},
        }
        if envio:
            orden['entrega'] = {
                'tipo': 'ENVIO', 'destinatario': f'Destinatario {sufijo}',
                'direccionEnvio': {'calle': 'Av. Prueba', 'numeroPuerta': '1234',
                                   'localidad': 'Montevideo', 'codigoPostal': '11200'},
            }
        return orden

    def _alta_wis(self, **kwargs):
        """Reemplaza el alta en WIS: devuelve un código distinto por contacto."""
        def alta(config, partner, tipo):
            return {'codigoUnico': f'CLI-{partner.id}'}
        return patch.object(self.Config, 'insertarClienteOrSupplier', autospec=True,
                            side_effect=alta, **kwargs)

    def _contactos(self, orden):
        comprador = self.Partner.get_partner_orden_venta(orden)
        direccion = comprador.get_partner_shipping_address_orden_venta(orden)
        return comprador, direccion

    def test_envio_a_domicilio_da_de_alta_la_direccion(self):
        with self._alta_wis():
            comprador, direccion = self._contactos(self._orden('envio'))
        self.assertTrue(direccion)
        self.assertEqual(direccion.parent_id, comprador)
        self.assertEqual(direccion.type, 'delivery')
        for contacto in (comprador, direccion):
            self.assertTrue(contacto.integracion_wms)
            self.assertEqual(contacto.codigo_unico_cliente, f'CLI-{contacto.id}')
            self.assertGreater(contacto.customer_rank, 0)

    def test_retiro_en_tienda_no_crea_direccion(self):
        with self._alta_wis() as alta:
            comprador, direccion = self._contactos(self._orden('retiro', envio=False))
        self.assertFalse(direccion)
        self.assertEqual(alta.call_count, 1, 'sólo el comprador')
        self.assertEqual(comprador.codigo_unico_cliente, f'CLI-{comprador.id}')

    def test_wis_caido_no_frena_la_orden(self):
        with self._alta_wis() as alta:
            alta.side_effect = ValidationError('WIS no responde')
            comprador, direccion = self._contactos(self._orden('caido'))
        self.assertTrue(direccion)
        self.assertFalse(direccion.codigo_unico_cliente)
        self.assertTrue(direccion.integracion_wms, 'queda marcada para reenviarla desde la ficha')
        errores = direccion.logs.filtered(lambda l: l.resultado == 'error')
        self.assertTrue(errores)
        self.assertIn('WIS no responde', errores[0].texto)

    def test_segunda_orden_actualiza_sin_duplicar(self):
        orden = self._orden('repite')
        with self._alta_wis():
            comprador, direccion = self._contactos(orden)
        codigo = direccion.codigo_unico_cliente
        orden['entrega']['direccionEnvio']['calle'] = 'Av. Nueva'
        with self._alta_wis() as alta:
            comprador2, direccion2 = self._contactos(orden)
        self.assertEqual(comprador2, comprador)
        self.assertEqual(direccion2, direccion, 'misma dirección, no una nueva')
        self.assertEqual(direccion2.street, 'Av. Nueva')
        self.assertEqual(direccion2.codigo_unico_cliente, codigo)
        enviados = [c.args[1] for c in alta.call_args_list]
        self.assertIn(direccion, enviados, 'el cambio de dirección se informa a WIS')
