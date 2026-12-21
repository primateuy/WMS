# -*- coding: utf-8 -*-
"""3840: prioridad 0 para el cron del Cluster.

El cron está en un bloque noupdate, así que el cambio del XML no llega a las bases ya
instaladas. Con prioridad 0 encabeza la lista de crons listos que toma cada worker de cron;
con la prioridad por defecto (5) quedaba detrás de crons que mueren por el límite de CPU y
le tocaba turno cada ~10 minutos.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    cron = env.ref('automatizacion_reglas_abastecimiento.ir_cron_cluster_proceso',
                   raise_if_not_found=False)
    if not cron:
        _logger.warning("[Cluster] 3840: no está el cron del Cluster; no se cambia la prioridad.")
        return
    anterior = cron.priority
    # SQL a propósito: `ir.cron.write` toma el lock de la fila con NOWAIT (`_try_lock`) y, si
    # el cron está corriendo (servicio arriba, como en support o validación), aborta el -u
    # entero. El UPDATE espera a que la corrida termine.
    cr.execute("UPDATE ir_cron SET priority = 0 WHERE id = %s", [cron.id])
    _logger.info("[Cluster] 3840: prioridad del cron del Cluster %s -> 0.", anterior)
