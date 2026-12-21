# -*- coding: utf-8 -*-
"""3840: una ejecución del cron encadena tandas hasta el tope de la corrida, pide la próxima
una sola vez y nunca gira en vacío; el cron va con prioridad 0."""
from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

RUTA = 'odoo.addons.automatizacion_reglas_abastecimiento.models.cluster_proceso'


@tagged('post_install', '-at_install', 'cluster_proceso')
class TestCronCorrida(TransactionCase):

    def setUp(self):
        super().setUp()
        Proceso = self.env['cluster.proceso']
        # Lo que la base ya tenga en cola no entra en la prueba (se revierte con el test).
        Proceso.search([('estado', '=', 'en_proceso')]).write({'estado': 'terminado'})
        self.procesos = Proceso
        for _i in range(2):
            self.procesos |= Proceso.create({'estado': 'en_proceso', 'fase': 'reglas',
                                             'origen': 'prueba 3840'})
        self.tandas = []
        Cr = type(self.env.cr)
        self.cron = self.env.ref('automatizacion_reglas_abastecimiento.ir_cron_cluster_proceso')
        parches = [
            patch.object(Cr, 'commit', lambda s: None),
            patch.object(Cr, 'rollback', lambda s: None),
            patch.object(type(self.cron), '_trigger', autospec=True),
        ]
        self.trigger = None
        for p in parches:
            m = p.start()
            self.addCleanup(p.stop)
            if p.attribute == '_trigger':
                self.trigger = m

    def _avanzar_falso(self, tandas_por_proceso, marcar_terminado=True):
        test = self

        def _avanzar(proceso):
            test.tandas.append(proceso.id)
            hechas = test.tandas.count(proceso.id)
            if hechas >= tandas_por_proceso:
                if marcar_terminado:
                    proceso.sudo().write({'estado': 'terminado', 'fase': 'terminado'})
                return False
            return True
        return patch.object(type(self.env['cluster.proceso']), '_avanzar', _avanzar)

    def test_encadena_tandas_en_una_corrida(self):
        """Antes: una tanda por ejecución. Ahora: los dos procesos enteros, en orden."""
        with self._avanzar_falso(5):
            self.env['cluster.proceso']._cron_procesar()
        a, b = self.procesos.sorted('id').ids
        self.assertEqual(self.tandas, [a] * 5 + [b] * 5)
        self.assertEqual(set(self.procesos.mapped('estado')), {'terminado'})
        self.trigger.assert_not_called()  # no queda nada: no se vuelve a pedir

    def test_corta_en_el_tope_y_se_pide_una_vez(self):
        with self._avanzar_falso(5), patch(RUTA + '.TIEMPO_MAX_CORRIDA', 0):
            self.env['cluster.proceso']._cron_procesar()
        self.assertEqual(len(self.tandas), 1, "con tope 0 hace una sola tanda")
        self.assertEqual(self.trigger.call_count, 1, "queda trabajo: se pide UNA vez, al final")

    def test_no_gira_en_vacio(self):
        """Una tanda que dice «terminé» pero deja el proceso en curso corta la corrida."""
        with self._avanzar_falso(1, marcar_terminado=False):
            self.env['cluster.proceso']._cron_procesar()
        self.assertEqual(len(self.tandas), 1)
        self.assertEqual(self.trigger.call_count, 1)

    def test_un_error_detiene_y_sigue_con_el_proximo(self):
        a, b = self.procesos.sorted('id')
        test = self

        def _avanzar(proceso):
            test.tandas.append(proceso.id)
            if proceso == a:
                raise ValueError('falla de prueba')
            proceso.sudo().write({'estado': 'terminado', 'fase': 'terminado'})
            return False
        with patch.object(type(self.env['cluster.proceso']), '_avanzar', _avanzar):
            self.env['cluster.proceso']._cron_procesar()
        self.assertEqual(self.tandas, [a.id, b.id])
        self.assertEqual(a.estado, 'detenido')
        self.assertEqual(b.estado, 'terminado')

    def test_cron_con_prioridad_cero(self):
        self.assertEqual(self.cron.priority, 0)
