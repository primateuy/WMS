# -*- coding: utf-8 -*-
"""Limpieza de salidas a tienda sin respaldo, etapa 1 (tarea 3911, Forum).

El aviso de anulación de WIS baja o cancela sólo el preparo. La salida a la tienda y la
recepción de la tienda siguen pidiendo lo anulado, y el reabastecimiento lo cuenta como
mercadería en camino. Este script cancela o baja esas salidas y su recepción.

Se corre con `odoo-bin shell`, de a una tienda. Los parámetros van por variables de entorno:

    MODO            informe (por defecto) | prueba | commit
    SUCURSAL        id de la ubicación «POLO/Salida <tienda>». Obligatoria en prueba y commit;
                    sin ella, informe recorre todas.
    CARPETA         dónde dejar los CSV (/tmp por defecto)

  Sólo commit, y todos obligatorios:
    LIMITE_U        tope de unidades: si la tienda lo pasa, no se guarda nada
    ESPERADO_LINEAS líneas a tocar según la consulta de conteo de esa noche
    ESPERADO_U      unidades a bajar según la misma consulta
    MARGEN_PCT      cuánto puede apartarse lo encontrado de lo esperado, en %; como mucho 10
    HORA_CORTE      opcional, HH:MM de Uruguay; como mucho 05:00, que es el valor por defecto

Modos:

* **informe** no escribe: la sesión queda en sólo lectura en PostgreSQL. Tampoco toma el candado
  ni bloquea filas. Para que sea de sólo lectura desde que arranca Odoo, y no desde que empieza el
  script: PGOPTIONS='-c default_transaction_read_only=on'.
* **prueba** ejecuta cada tanda de verdad y la deshace.
* **commit** guarda tanda por tanda, muestra el resultado y termina. No sigue con otra tienda.

Antes de escribir comprueba que después se pueda volver atrás. Prueba y commit frenan, y nombran qué,
si `stock_move` o `stock_picking` tienen una columna que no está en `COPIAR`, `NO_COPIAR` ni `PROPIAS`;
si hay una relación con datos que no está en `RELACIONES`, o si una operación que se va a tocar está en
un estado de WIS que no es el normal o es de una venta, una caja, fabricación, Setu o una devolución.

**La vuelta atrás de la etapa 1 se hace antes de empezar la etapa 2.** Después, los preparos cambiaron y
esas cadenas ya no se reponen.

Deja en CARPETA: `_plan.csv` con todas las líneas y lo decidido, antes de escribir; `_revisar.csv`
con las que tiene que mirar una persona, y en prueba y commit `_resultado.csv`, que dice qué se
guardó, qué se deshizo y a qué no se llegó. Con ése vuelve atrás `volver_salidas_tienda.py`.

En commit, cada tanda se anota como «por guardar» y se fuerza a disco ANTES de guardarla; si no se
puede anotar, no se guarda. Después se confirma como «guardado». Ante un corte no se supone nada:
se le pregunta a PostgreSQL si esa transacción quedó confirmada. Código de salida: 0 terminó, 2 frenó
o se cortó, 3 quedó una tanda sin confirmar en el CSV (cuál es sale por pantalla).

Si en la Salida de la tienda hay stock libre de ese producto, la línea que se cancelaría o se
bajaría no se toca y queda con «REVISAR» (decisión de Daryl, 28-12-2026). Cuentan sólo los
positivos: un negativo en otro registro no tapa mercadería que sí está. No es una opción, para que
commit no corra por error con otra regla.

Una salida creada desde el 24/12 17:07 de Uruguay (la línea o su operación) tampoco se toca, aunque
no tenga preparo o lo tenga cancelado: también queda con «REVISAR».

Cuando se cancela una recepción desde Odoo se borra su vínculo con la salida. El script ve esa
salida sin recepción, no la toca y la manda a revisar.

Lo que puede cambiar mientras corre:

* Cada tanda bloquea y relee sus líneas. Lo que cambió, o lo tiene bloqueado otra sesión, se saltea.
* Antes de cada tanda mira si WIS mandó un aviso desde que se armó el plan. Si es de esta tienda, o
  no se sabe de cuál, para: lo guardado queda y se retoma con conteos nuevos.
* No empieza, ni en prueba ni en commit, si hay una reposición en segundo plano («Ordenar») en cola o
  procesando, o si una de sus tandas está trabajando (una recién cancelada termina la suya). Lo mira
  de nuevo antes de cada tanda. Si está estancada también frena: decide una persona. El candado de la
  reposición sólo se mira: si el script lo tomara, lo que alguien ordene quedaría en cola sin arrancar.
* **Hay formas de ordenar que no dejan proceso y no se ven:** «Ordenar» hasta 200 reglas, «Repartir y
  ordenar», «Reabastecer» en la ficha del producto, el planificador, el crossdock de compras (cron 75)
  y Setu a mano. Por eso no se frena. Lo nuevo no se limpia: lo cubren la regla de las salidas nuevas y
  la relectura de cada tanda. Al final se cuentan los movimientos que aparecieron en la Salida.
* Justo antes de guardar vuelve a leer, desde otra conexión, el stock libre de la Salida. Si apareció,
  deshace la tanda y la decide de nuevo. **Queda una ventana:** los milisegundos entre esa lectura y
  el guardado, y el stock que otra sesión está validando y todavía no confirmó, que no se ve.

El filtro está entero en `SQL_LINEAS`; los tres modos deciden con esa consulta antes de escribir.
`limpiar_salidas_tienda_conteo.sql` tiene las mismas reglas, sumadas, para sacar los esperados.

Nunca valida operaciones, no llama a WIS y no toca preparos.
"""
import contextlib
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime

import psycopg2
import pytz

from odoo.tools import mute_logger

EPS = 0.0001
TANDA = 200                         # líneas de salida por transacción
CANDADO = 3874001                   # el de forum_recepcion_tienda (cron 86): CANDADO_AUTOCONFIRMAR
CANDADO_REPOSICION = 74201013       # LOCK_KEY de forum_reorder_origin: se mira, nunca se toma
ZONA = 'America/Montevideo'
HORA_DESDE = '22:30'
HORA_TOPE = '05:00'
MARGEN_MAXIMO = 10                  # %
TRABADA = 5                         # minutos sin avance: ESTANCADO_MIN de forum_reorder_origin
ESPACIO_MINIMO = 100 * 1024 * 1024  # bytes libres en CARPETA; una tienda grande ocupa unos 10 MB
TIPOS = {2: 'OUT', 313: 'OUTCROSS'}  # id: código de secuencia que se espera
MODOS = ('informe', 'prueba', 'commit')
CHOQUES = (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable,
           psycopg2.errors.DeadlockDetected)
SIN_CONEXION = (psycopg2.OperationalError, psycopg2.InterfaceError)

# Cada línea abierta de la Salida de una tienda, con su motivo y lo que debe quedar pidiendo.
# Es SQL a propósito: son unas 95.000 líneas con sus vínculos (stock_move_move_rel), y la misma
# consulta tiene que poder correrse sola, de lectura, para sacar los conteos esperados.
#   *_b = en la unidad de medida del producto; sin sufijo = en la unidad de la línea.
#   2026-12-24 20:07 UTC (17:07 de Uruguay) = fin de la anulación de WIS; después es pedido nuevo.
SQL_LINEAS = """
WITH salida AS MATERIALIZED (
  SELECT l.id, l.parent_path
    FROM stock_location l
   WHERE l.id = %(salida)s AND l.usage = 'internal' AND l.complete_name LIKE 'POLO/Salida%%'
), lin AS MATERIALIZED (
  SELECT m.id, m.picking_id, p.name AS operacion, p.picking_type_id AS tipo_id,
         p.state AS estado_op, m.product_id, pp.default_code AS codigo, m.product_uom AS uom_id, m.state AS estado,
         m.product_uom_qty::float8 AS pedida, m.product_qty::float8 AS pedida_b,
         COALESCE(m.quantity, 0)::float8 AS reservada,
         m.procure_method, COALESCE(m.propagate_cancel, false) AS propagate_cancel,
         m.location_id, m.location_dest_id, m.group_id, m.rule_id, m.create_date,
         (p.sale_id IS NOT NULL OR m.sale_line_id IS NOT NULL) AS con_venta,
         (GREATEST(m.create_date, p.create_date) >= '2026-12-24 20:07:00') AS nueva,
         COALESCE(p.wis_envio_retenido, false) AS retenida,
         (um.factor / up.factor)::float8 AS factor, um.rounding::float8 AS redondeo
    FROM salida s
    JOIN stock_move m ON m.location_id = s.id AND m.state NOT IN ('done', 'cancel')
    JOIN stock_picking p ON p.id = m.picking_id AND p.picking_type_id IN (2, 313)
    JOIN stock_location d ON d.id = m.location_dest_id AND d.usage = 'transit'
    JOIN product_product pp ON pp.id = m.product_id
    JOIN product_template pt ON pt.id = pp.product_tmpl_id
    JOIN uom_uom um ON um.id = m.product_uom
    JOIN uom_uom up ON up.id = pt.uom_id
   WHERE true /*SOLO*/
), ori AS MATERIALIZED (
  SELECT lin.id,
         count(*) FILTER (WHERE mo.state = 'done') AS hechos,
         count(*) FILTER (WHERE mo.state NOT IN ('done', 'cancel')) AS vivos,
         COALESCE(sum(mo.product_qty) FILTER (WHERE mo.state NOT IN ('done', 'cancel')),
                  0)::float8 AS abierta_b,
         count(*) FILTER (WHERE mo.state NOT IN ('done', 'cancel')
                            AND COALESCE(po.create_date, mo.create_date)
                                >= '2026-12-24 20:07:00') AS nuevos,
         count(*) FILTER (WHERE mo.state NOT IN ('done', 'cancel')
                            AND (SELECT count(*) FROM stock_move_move_rel r2
                                  WHERE r2.move_orig_id = mo.id) <> 1) AS compartidos
    FROM lin
    JOIN stock_move_move_rel r ON r.move_dest_id = lin.id
    JOIN stock_move mo ON mo.id = r.move_orig_id
    LEFT JOIN stock_picking po ON po.id = mo.picking_id
   GROUP BY lin.id
), des AS MATERIALIZED (
  SELECT lin.id, count(*) AS destinos, min(r.move_dest_id) AS recepcion_id,
         count(*) FILTER (WHERE re.state = 'done') AS recibidas,
         count(*) FILTER (WHERE re.state = 'cancel') AS anuladas,
         bool_or(rl.usage <> 'transit' OR re.product_id <> lin.product_id
                 OR re.picking_id IS NULL OR rp.sale_id IS NOT NULL OR re.sale_line_id IS NOT NULL
                 OR EXISTS (SELECT 1 FROM stock_move_move_rel r3
                              JOIN stock_move sig ON sig.id = r3.move_dest_id
                             WHERE r3.move_orig_id = re.id
                               AND sig.state NOT IN ('done', 'cancel'))) AS rara
    FROM lin
    JOIN stock_move_move_rel r ON r.move_orig_id = lin.id
    JOIN stock_move re ON re.id = r.move_dest_id
    JOIN stock_location rl ON rl.id = re.location_id
    LEFT JOIN stock_picking rp ON rp.id = re.picking_id
   GROUP BY lin.id
), stk AS MATERIALIZED (
  SELECT q.product_id,
         sum(GREATEST(q.quantity - q.reserved_quantity, 0))::float8 AS libre,
         sum(q.quantity - q.reserved_quantity)::float8 AS neto
    FROM salida s
    JOIN stock_location l ON l.parent_path LIKE s.parent_path || '%%'
    JOIN stock_quant q ON q.location_id = l.id
   WHERE q.product_id IN (SELECT lin.product_id FROM lin)
   GROUP BY q.product_id
), dec AS MATERIALIZED (
  SELECT lin.id, lin.picking_id, lin.operacion, lin.tipo_id, lin.estado_op, lin.product_id, lin.codigo,
         lin.uom_id, lin.estado, lin.pedida, lin.pedida_b, lin.reservada, lin.procure_method,
         lin.propagate_cancel, lin.location_id, lin.location_dest_id, lin.group_id, lin.rule_id,
         lin.factor, des.recepcion_id,
         COALESCE(stk.libre, 0) AS libre_b, COALESCE(stk.neto, 0) AS neto_b,
         LEAST(lin.pedida, CEIL((COALESCE(ori.abierta_b, 0) * lin.factor / lin.redondeo
                                 - 0.0001)::numeric)::float8 * lin.redondeo) AS cubierta,
         CASE
           WHEN lin.estado_op NOT IN ('assigned', 'confirmed', 'waiting')
                THEN 'fuera del filtro: operación en otro estado'
           WHEN lin.con_venta THEN 'fuera del filtro: con venta'
           WHEN lin.reservada <> 0 THEN 'fuera del filtro: con cantidad reservada'
           WHEN lin.retenida THEN 'fuera del filtro: operación retenida'
           WHEN COALESCE(ori.hechos, 0) > 0 THEN 'origen con algo hecho'
           WHEN COALESCE(ori.compartidos, 0) > 0 THEN 'origen compartido'
           WHEN COALESCE(ori.nuevos, 0) > 0 THEN 'pedido nuevo'
           WHEN lin.pedida_b - COALESCE(ori.abierta_b, 0) < 0.0001 THEN 'coincide con su origen'
           WHEN lin.nueva THEN 'REVISAR salida nueva: ' || gru.grupo
           WHEN COALESCE(stk.libre, 0) > 0.0001 THEN 'REVISAR stock libre en la Salida: ' || gru.grupo
           WHEN des.recibidas > 0 THEN 'REVISAR recepción ya hecha: ' || gru.grupo
           WHEN des.anuladas = des.destinos AND COALESCE(ori.vivos, 0) > 0
                THEN 'REVISAR recepciones canceladas: ' || gru.grupo
           WHEN COALESCE(des.destinos, 0) <> 1 AND COALESCE(des.anuladas, 0) <> COALESCE(des.destinos, -1)
                THEN 'REVISAR sin una sola recepción: ' || gru.grupo
           WHEN des.rara THEN 'REVISAR recepción fuera de lo esperado: ' || gru.grupo
           ELSE gru.grupo
         END AS motivo
    FROM lin
    LEFT JOIN ori ON ori.id = lin.id
    LEFT JOIN des ON des.id = lin.id
    LEFT JOIN stk ON stk.product_id = lin.product_id
   CROSS JOIN LATERAL (
         SELECT CASE WHEN COALESCE(ori.vivos, 0) = 0 THEN 'sin origen vivo'
                     WHEN ori.abierta_b < 0.0001 THEN 'preparo en 0'
                     ELSE 'recorte' END AS grupo) gru
), fin AS MATERIALIZED (
  SELECT dec.id, dec.picking_id, dec.operacion, dec.tipo_id, dec.estado_op, dec.product_id, dec.codigo,
         dec.uom_id, dec.estado, dec.pedida, dec.pedida_b, dec.reservada, dec.procure_method,
         dec.propagate_cancel, dec.location_id, dec.location_dest_id, dec.group_id, dec.rule_id,
         dec.factor, dec.recepcion_id, dec.libre_b, dec.neto_b, dec.motivo,
         CASE WHEN dec.motivo IN ('sin origen vivo', 'preparo en 0') THEN 0
              WHEN dec.motivo = 'recorte' THEN dec.cubierta
              ELSE dec.pedida END AS queda
    FROM dec
)
"""
# Las mismas claves con las que el webhook encuentra los códigos de un aviso.
CODIGO_EN_AVISO = re.compile(
    r'"(?:pedido|nroPedido|codigoUnico|referencia|numeroReferencia|serializado)"\s*:\s*"([^"]+)"', re.IGNORECASE)
SQL_LINEAS_DETALLE = SQL_LINEAS + """
SELECT fin.id, fin.picking_id, fin.operacion, fin.tipo_id, fin.estado_op, fin.product_id, fin.codigo,
       fin.uom_id, fin.estado, fin.pedida, fin.pedida_b, fin.reservada, fin.procure_method,
       fin.propagate_cancel, fin.location_id, fin.location_dest_id, fin.group_id, fin.rule_id,
       fin.factor, fin.recepcion_id, fin.libre_b, fin.neto_b, fin.motivo, fin.queda,
       fin.pedida_b - fin.queda / fin.factor AS baja_b FROM fin ORDER BY fin.id
"""

COLUMNAS = [
    'corrida', 'momento', 'resultado', 'tanda', 'transaccion', 'cadena', 'paso', 'accion', 'motivo',
    'move_id', 'move_id_nuevo', 'picking_id', 'picking_id_nuevo', 'operacion', 'tipo_id',
    'estado_operacion_antes', 'estado_operacion_despues', 'producto_id', 'producto_codigo', 'uom_id', 'cantidad_antes',
    'cantidad_despues', 'reservada_antes', 'picked_antes', 'unidades_que_bajan', 'estado_antes', 'estado_despues',
    'ubicacion_origen_id', 'ubicacion_destino_id', 'grupo_id', 'regla_id', 'metodo_antes',
    'metodo_despues', 'propagate_cancel_antes', 'propagate_cancel_despues', 'tienda', 'stock_libre_salida', 'stock_neto_salida', 'origenes', 'origenes_despues', 'destinos',
    'destinos_despues', 'detalle',
]


def _columnas(*grupos):
    """{columna: por qué}, a partir de (por qué, 'columna columna ...')."""
    return {columna: porque for porque, columnas in grupos for columna in columnas.split()}


# Qué se copia cuando la vuelta atrás crea de nuevo una operación o una línea. Las usan los dos scripts:
# si la base tiene una columna que no está acá, la limpieza no escribe, porque después no se sabría
# reponerla. Son las 65 y las 110 columnas de producción al 28/12/2026.
COPIAR = {
    'stock_picking': _columnas(
        ('qué es y para quién', 'picking_type_id location_id location_dest_id partner_id company_id owner_id user_id '
                                'carrier_id move_type priority origin note picking_properties'),
        ('une la cadena', 'group_id'),
        ('de qué operación es saldo; si la original está hecha, lo es de ella', 'backorder_id'),
        ('con la fecha de hoy contaría como salida nueva', 'create_date date create_uid'),
        ('los tres juntos, como estaban: así WIS la trata igual que a la original', 'codigo_unico idPedidoWMS wms_estado')),
    'stock_move': _columnas(
        ('qué pide', 'name product_id product_uom product_packaging_id description_picking sequence additional '
                     'restrict_partner_id partner_id company_id picking_type_id location_id location_dest_id'),
        ('del CSV: la limpieza lo cambió', 'product_uom_qty procure_method propagate_cancel'),
        ('de dónde viene el pedido', 'origin group_id rule_id warehouse_id orderpoint_id purchase_line_id price_unit '
                                     'to_refund priority'),
        ('con la fecha de hoy contaría como salida nueva', 'create_date create_uid'),
        ('para cuándo', 'date date_deadline reservation_date'))}
# Lo que no se copia queda vacío o con el valor que Odoo le pone a una operación nueva, y se comprueba.
_CFE = 'comprobante fiscal: diría que ya se emitió'
_WIS = 'lo que WIS ya hizo con la original'
_REMITO = 'impresión del remito de la original'
_IMPORTACION = 'importaciones: no aplica a estas operaciones'
NO_COPIAR = {
    'stock_picking': _columnas(
        (_CFE, 'cfe cfe_cae_auth cfe_cae_auth_date cfe_cae_exp_date cfe_cae_from cfe_cae_to cfe_cert cfe_contingencia '
               'cfe_doct_num_contingencia cfe_emitido cfe_estado cfe_fecha_hora_firma cfe_hash cfe_serie_contingencia '
               'cfe_serie_num cfe_state cfe_state_receptor cfe_type_received cfe_url_qr cfe_url_text data_sent uuid '
               'active_document ucfe_codigo_seguridad ucfe_datos_cae ucfe_datos_qr ucfe_error ucfe_guid ucfe_mensaje '
               'ucfe_pendiente_envio ucfe_serie_numero_cfe ucfe_state ucfe_ultima_consulta'),
        (_WIS, 'wis_location_id wis_panel_id wms_cantidad_bultos wms_descripcion_camion wms_fecha_anulacion '
               'wms_fecha_confirmacion wms_fecha_despacho wms_fecha_preparacion wms_lpns_enviados wms_motivo_anulacion '
               'wms_nro_preparacion wms_nro_remito wms_nro_seguimiento wms_observaciones_preparacion wms_origen '
               'wms_peso_total wms_referencia wms_transportadora'),
        ('la caja de un envío ya hecho', 'wms_nro_caja'),
        ('las retenidas no se limpian', 'wis_envio_retenido'),
        (_REMITO, 'printed remito_last_source remito_print_count remito_printed remito_printed_by remito_printed_date'),
        ('diría que ya se hizo', 'date_done'),
        ('de un envío ya hecho', 'carrier_price carrier_tracking_ref'),
        ('entrega de la web: no aplica a estas operaciones', 'estado local tipo'),
        (_IMPORTACION, 'import_folder_id import_op_status import_session_id is_imported'),
        ('transferencia de Setu, caja, venta o devolución: si tuviera valor, no se limpia',
         'ict_internal_transfer_id pos_order_id pos_session_id sale_id website_id return_id')),
    'stock_move': _columnas(
        ('lo reservado: se repone sin reserva, como estaba', 'quantity package_level_id'),
        ('lo que WIS dijo del preparo; en salidas y recepciones va en 0', 'wis_cantidad_original wis_cantidad_anulada'),
        ('inventario, series y descartes: no aplica a estas líneas', 'is_inventory next_serial next_serial_count '
                                                                    'scrap_id scrapped'),
        ('fabricación: no aplica a estas líneas', 'cost_share manual_consumption'),
        ('fabricación, venta o devolución: si tuviera valor, no se limpia',
         'bom_line_id byproduct_id consume_unbuild_id created_production_id operation_id order_finished_lot_id '
         'production_id raw_material_production_id unbuild_id workorder_id sale_line_id origin_returned_move_id'))}
# Lo pone Odoo en cada registro nuevo: ni se copia ni tiene que quedar vacío.
PROPIAS = {
    'stock_picking': _columnas(
        ('propio de cada una', 'id name write_uid write_date'),
        ('la calcula Odoo con sus líneas y su tipo', 'state is_locked scheduled_date date_deadline has_deadline_issue '
         'weight remito_warehouse_id l10n_latam_document_type_id punto_emision_id wis_skip_eremito')),
    'stock_move': _columnas(
        ('propio de cada una', 'id picking_id reference write_uid write_date'),
        ('se pone según el CSV', 'state picked'),
        ('la calcula Odoo', 'is_done product_qty unit_factor weight delay_alert_date'))}
# Con valor en una de éstas, la vuelta atrás no la podría reponer: la limpieza no escribe.
SIN_VALOR = {
    'stock_picking': 'ict_internal_transfer_id pos_order_id pos_session_id sale_id website_id return_id '
                     'import_session_id'.split(),
    'stock_move': 'bom_line_id byproduct_id consume_unbuild_id created_production_id operation_id order_finished_lot_id '
                  'production_id raw_material_production_id unbuild_id workorder_id sale_line_id '
                  'origin_returned_move_id'.split()}
ESTADO_WIS = {'salida': ('no_integrado',), 'recepcion': ('sin_enviar', 'no_integrado')}
# Relaciones muchos a muchos: qué pasa con cada una al reponer. Otra que tenga datos también frena.
RELACIONES = {
    'stock_move_move_rel': 'los vínculos: se reponen con el CSV',
    'stock_route_move': 'las rutas de la línea: se copian',
    'purchase_order_stock_picking_rel': 'las compras de la operación: las recalcula Odoo con purchase_line_id',
    'forum_reposicion_proceso_stock_picking_rel': 'NO se repone: la operación nueva no figura en su proceso de '
                                                  'reposición, que es sólo para consultar',
}


class Freno(Exception):
    """Una condición de seguridad no se cumple: no se sigue."""
    codigo = 2


class SinConfirmar(Freno):
    """Quedó algo guardado en la base que no se pudo confirmar en el CSV."""
    codigo = 3


class StockNuevo(Exception):
    """Apareció stock libre en la Salida mientras se escribía la tanda: hay que decidirla de nuevo."""


class Cortado(BaseException):
    """Llegó una señal para terminar (se cerró la sesión, kill)."""


def numero(valor):
    """Con diez cifras: `:g` corta en seis, y lo escrito tiene que alcanzar para volver atrás."""
    return f'{valor:.10g}'


def decir(*partes):
    """Muestra por pantalla. Si la terminal ya no está, sigue: lo que vale es el CSV."""
    with contextlib.suppress(OSError, ValueError):
        print(*partes, flush=True)


class Registro:
    """CSV al que sólo se le agrega. Cada bloque entra entero o no entra, y queda en disco.

    La última columna encadena cada fila con la anterior: si después se cambia, se saca o se
    reordena una fila, `leer` lo nota.
    """

    def __init__(self, ruta):
        self.ruta, self.huella, self.largo = ruta, '', 0
        self.descriptor = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        self._bloque([COLUMNAS + ['huella']], '')

    @staticmethod
    def encadenar(huella, valores):
        return hashlib.sha256((huella + json.dumps(valores, ensure_ascii=False)).encode()).hexdigest()[:16]

    def agregar(self, filas):
        huella, valores = self.huella, []
        for fila in filas:
            texto = ['' if fila.get(c) is None else str(fila.get(c, '')) for c in COLUMNAS]
            huella = self.encadenar(huella, texto)
            valores.append(texto + [huella])
        self._bloque(valores, huella)

    def _bloque(self, valores, huella):
        memoria = io.StringIO()
        csv.writer(memoria).writerows(valores)
        datos = memoria.getvalue().encode('utf-8')
        try:
            pendiente = datos
            while pendiente:
                pendiente = pendiente[self.escribir_en_disco(pendiente):]
            os.fsync(self.descriptor)
            self.huella, self.largo = huella, self.largo + len(datos)
        except BaseException:
            with contextlib.suppress(OSError):
                os.ftruncate(self.descriptor, self.largo)
            raise

    def escribir_en_disco(self, datos):
        return os.write(self.descriptor, datos)

    def cerrar(self):
        os.close(self.descriptor)

    @classmethod
    def leer(cls, ruta):
        """Las filas, después de comprobar que nadie las cambió. Frena si no cierran.

        Sólo perdona la última, si está a medio escribir: es lo que deja un proceso muerto de golpe.
        """
        with open(ruta, encoding='utf-8', errors='replace', newline='') as archivo:
            texto = archivo.read()
        entero = texto.endswith('\r\n')            # si no, la última fila quedó a medio escribir
        filas = list(csv.reader(io.StringIO(texto, newline='')))
        if not filas or filas[0] != COLUMNAS + ['huella']:
            raise Freno(f'{ruta} no es un CSV de este script')
        huella, buenas = '', []
        for numero, fila in enumerate(filas[1:], 2):
            huella = cls.encadenar(huella, fila[:-1])
            if len(fila) != len(COLUMNAS) + 1 or fila[-1] != huella:
                if numero == len(filas) and not entero:
                    break
                raise Freno(f'el CSV fue cambiado: no cierra la fila {numero}')
            buenas.append(dict(zip(COLUMNAS, fila)))
        return buenas


class Limpieza:
    PREFIJO = ''                        # la vuelta atrás usa otro, para no confundir los archivos

    def __init__(self, env, parametros):
        contexto = dict(env.context, skip_wms_integration=True, skip_sms=True,
                        tracking_disable=True, mail_notrack=True, reorden_diferir_siempre=True)
        self.env = env(user=1, su=True, context=contexto)
        self.cr = env.cr
        self.parametros = parametros
        self.resumen = defaultdict(lambda: [0, 0.0])
        self.guardadas = [0, 0.0]
        self.archivos = []
        self.corrida = uuid.uuid4().hex[:12]
        self.en_curso = None            # la tanda anotada «por guardar», hasta que se confirma
        self.sin_confirmar = False
        self.avisos_ajenos = set()
        self.propios = set()            # lo que crea la vuelta atrás
        self.canceladas = set()         # recepciones que cancela el plan completo

    # ------------------------------------------------ puntos que las pruebas reemplazan

    def ahora(self):
        return datetime.now(pytz.timezone(ZONA))

    def punto(self, nombre, tanda):
        """Sin efecto. Las pruebas lo usan para meter cambios de otra sesión en medio."""

    # ------------------------------------------------ parámetros

    def _numero(self, nombre, minimo=0.0):
        crudo = (self.parametros.get(nombre) or '').strip()
        if not crudo:
            raise Freno(f'commit exige {nombre}')
        try:
            valor = float(crudo)
        except ValueError:
            raise Freno(f'{nombre} no es un número: {crudo!r}')
        if not math.isfinite(valor) or valor < minimo:
            raise Freno(f'{nombre} no es válido: {crudo!r}')
        return valor

    @staticmethod
    def _minutos(texto):
        """Minutos transcurridos desde las 22:30, para comparar horas a los dos lados de las 00."""
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', texto):
            raise Freno(f'hora no válida: {texto!r} (se espera HH:MM)')
        horas, minutos = map(int, texto.split(':'))
        desde_h, desde_m = map(int, HORA_DESDE.split(':'))
        return (horas * 60 + minutos - desde_h * 60 - desde_m) % 1440

    def leer_parametros(self):
        self.modo = self.parametros.get('MODO', 'informe')
        if self.modo not in MODOS:
            raise Freno(f'modo desconocido: {self.modo!r}. Los modos son: {", ".join(MODOS)}')
        crudo = (self.parametros.get('SUCURSAL') or '').strip()
        if crudo and not re.fullmatch('[0-9]{1,9}', crudo):
            raise Freno(f'SUCURSAL tiene que ser un solo id: {crudo!r}')
        self.sucursal = int(crudo or 0)
        if self.modo != 'informe' and not self.sucursal:
            raise Freno(f'{self.modo} exige una SUCURSAL')
        self.carpeta = self.parametros.get('CARPETA') or '/tmp'
        self.controlar_carpeta()
        if self.modo != 'commit':
            return
        self.limite = self._numero('LIMITE_U')
        self.esperado_lineas = self._numero('ESPERADO_LINEAS')
        self.esperado_u = self._numero('ESPERADO_U')
        self.margen = self._numero('MARGEN_PCT')
        if self.margen > MARGEN_MAXIMO:
            raise Freno(f'MARGEN_PCT puede ser como mucho {MARGEN_MAXIMO}: {self.margen:g}')
        self.hora_corte = self.parametros.get('HORA_CORTE') or HORA_TOPE
        if not 0 < self._minutos(self.hora_corte) <= self._minutos(HORA_TOPE):
            raise Freno(f'HORA_CORTE tiene que estar entre {HORA_DESDE} y {HORA_TOPE}')

    def controlar_carpeta(self):
        try:
            with tempfile.TemporaryFile(dir=self.carpeta) as prueba:
                prueba.write(b'3911')
            libre = shutil.disk_usage(self.carpeta).free
        except OSError as error:
            raise Freno(f'no se puede escribir en CARPETA {self.carpeta!r}: {error.strerror or error}')
        if libre < ESPACIO_MINIMO:
            raise Freno(f'queda poco lugar en CARPETA {self.carpeta!r}: {libre // 1024 ** 2} MB libres')

    def en_horario(self):
        return self._minutos(self.ahora().strftime('%H:%M')) < self._minutos(self.hora_corte)

    # ------------------------------------------------ sesión

    def _consultar(self, sql, args=None):
        self.cr.execute(sql, args)
        return self.cr.dictfetchall()

    def _nueva_transaccion(self):
        """Descarta todo y empieza con datos frescos (la sesión de Odoo es REPEATABLE READ)."""
        self.cr.rollback()
        self.env.invalidate_all(flush=False)

    def poner_solo_lectura(self):
        self._nueva_transaccion()
        self.cr.execute("SET default_transaction_read_only = on")
        self.cr.execute("SET lock_timeout = '3s'")
        self.cr.execute("SET statement_timeout = '180s'")
        self.cr.commit()
        # Se comprueba intentándolo: no cambia ninguna fila ni aunque la protección fallara.
        try:
            with mute_logger('odoo.sql_db'), self.cr.savepoint(flush=False):
                self.cr.execute("UPDATE stock_move SET id = id WHERE false")
        except psycopg2.errors.ReadOnlySqlTransaction:
            return
        raise Freno('la sesión no quedó en sólo lectura')

    def sacar_solo_lectura(self):
        self._nueva_transaccion()
        for nombre in ('default_transaction_read_only', 'lock_timeout', 'statement_timeout'):
            self.cr.execute(f'RESET {nombre}')
        self.cr.commit()

    def tomar_candado(self):
        self.cr.execute('SELECT pg_try_advisory_lock(%s)', [CANDADO])
        if not self.cr.fetchone()[0]:
            raise Freno(f'el candado {CANDADO} está tomado: corre el cron 86 u otra limpieza')

    def soltar_candado(self):
        try:
            self._nueva_transaccion()   # con la transacción abortada no se puede ni soltar
            self.cr.execute('SELECT pg_advisory_unlock(%s)', [CANDADO])
            if not self.cr.fetchone()[0]:
                decir('>> OJO: el candado ya no era de esta sesión')
            self.cr.rollback()
        except SIN_CONEXION:
            decir('>> se perdió la conexión: PostgreSQL ya soltó el candado')

    # ------------------------------------------------ controles

    def controlar_ids(self):
        filas = {f['id']: f for f in self._consultar("""
            SELECT t.id, t.code, t.sequence_code, w.code AS almacen,
                   COALESCE(t.integracion_wms, false) AS integra
              FROM stock_picking_type t LEFT JOIN stock_warehouse w ON w.id = t.warehouse_id
             WHERE t.id = ANY(%s)""", [list(TIPOS)])}
        for tipo_id, codigo in TIPOS.items():
            f = filas.get(tipo_id)
            if not f or (f['code'], f['sequence_code'], f['almacen']) != ('outgoing', codigo, 'POLO'):
                raise Freno(f'el tipo de operación {tipo_id} no es {codigo} de POLO: {f}')
            if f['integra']:
                raise Freno(f'el tipo de operación {tipo_id} está integrado con WIS')
        self.salidas = {f['id']: f['complete_name'].split(' (')[0] for f in self._consultar("""
            SELECT id, complete_name FROM stock_location
             WHERE usage = 'internal' AND complete_name LIKE 'POLO/Salida%%' ORDER BY id""")}
        if self.sucursal and self.sucursal not in self.salidas:
            raise Freno(f'la ubicación {self.sucursal} no es una Salida de POLO')

    def avisos_pendientes(self):
        return self._consultar("""SELECT count(*) AS n FROM wis_notificacion
                                   WHERE estado IN ('pendiente', 'procesando')""")[0]['n']

    def reglas_automaticas(self):
        return self._consultar("""SELECT count(*) AS n FROM stock_warehouse_orderpoint
                                   WHERE trigger = 'auto' AND active""")[0]['n']

    def reposicion_en_marcha(self):
        """Procesos de reposición sin terminar, uno por uno, y si hay una tanda trabajando; o ''."""
        if not self._consultar("SELECT to_regclass('public.forum_reposicion_proceso') AS tabla")[0]['tabla']:
            return ''
        procesos = self._consultar("""
            SELECT name, state, procesadas, total, create_date,
                   extract(epoch FROM (now() AT TIME ZONE 'UTC') - COALESCE(heartbeat, create_date)) / 60 AS minutos
              FROM forum_reposicion_proceso WHERE state IN ('cola', 'procesando') ORDER BY id""")
        hora = lambda f: pytz.utc.localize(f).astimezone(pytz.timezone(ZONA)).strftime('%d/%m %H:%M')
        return '; '.join(
            f'{p["name"]} «{p["state"]}», creada el {hora(p["create_date"])}, {p["procesadas"] or 0} de {p["total"] or 0} '
            f'reglas, último avance hace {p["minutos"]:.0f} min' + (
                ' (estancada: cancelarla o reanudarla antes de seguir)' if p['minutos'] > TRABADA else '')
            for p in procesos) or (
                f'una tanda de reposición está trabajando ahora (candado {CANDADO_REPOSICION}), aunque ningún proceso '
                f'figura en curso' if self.candado_ocupado(CANDADO_REPOSICION) else '')

    def candado_ocupado(self, candado=CANDADO):
        return bool(self._consultar("""
            SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND classid = 0 AND objid = %s
               AND objsubid = 1 AND granted
               AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
             LIMIT 1""", [candado]))

    def controlar_estado(self):
        avisos, automaticas = self.avisos_pendientes(), self.reglas_automaticas()
        decir(f'>> avisos de WIS sin terminar: {avisos} · reglas automáticas activas: {automaticas}')
        cola = self._consultar("""
            SELECT (SELECT count(*) FROM wis_picking_cola WHERE estado IN ('pendiente', 'procesando')) AS operaciones,
                   (SELECT count(*) FROM wis_sync_queue WHERE estado IN ('pendiente', 'procesando')) AS productos,
                   (SELECT count(*) FROM mail_mail WHERE state = 'outgoing') AS correos,
                   (SELECT count(*) FROM sms_sms WHERE state = 'outgoing') AS sms""")[0]
        decir(f'>> ya había en cola, y no lo toca: a WIS {cola["operaciones"]} operaciones y '
              f'{cola["productos"]} productos; {cola["correos"]} correos y {cola["sms"]} SMS')
        self.reposicion = self.reposicion_en_marcha()
        if self.reposicion:
            decir(f'>> reposición en marcha: {self.reposicion}')
        if self.modo == 'informe':
            if self.candado_ocupado():
                decir('>> OJO: el candado del cron 86 está tomado ahora')
            return
        if self.reposicion:
            raise Freno(f'hay una reposición en marcha: {self.reposicion}')
        if avisos:
            raise Freno(f'hay {avisos} avisos de WIS pendientes o en proceso')
        if automaticas:
            if self.modo == 'commit':
                raise Freno(f'hay {automaticas} reglas de reabastecimiento automáticas activas')
            decir('>> OJO: con reglas automáticas, commit no escribe')

    def sin_clasificar(self):
        """Columnas de las dos tablas que nadie decidió si se copian al reponer."""
        return [f'{f["tabla"]}.{f["columna"]}' for f in self._consultar("""
            SELECT table_name AS tabla, column_name AS columna FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name IN ('stock_move', 'stock_picking')
             ORDER BY table_name, ordinal_position""")
                if not any(f['columna'] in lista[f['tabla']] for lista in (COPIAR, NO_COPIAR, PROPIAS))]

    def relaciones(self, moves, pickings):
        """{tabla muchos a muchos: cuántas filas tiene de estas líneas y operaciones}, de los dos lados."""
        filas = defaultdict(int)
        for f in self._consultar("""
                SELECT c.conrelid::regclass::text AS tabla, quote_ident(a.attname) AS columna,
                       c.confrelid = 'stock_move'::regclass AS de_linea
                  FROM pg_constraint c
                  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
                 WHERE c.contype = 'f' AND c.confrelid IN ('stock_move'::regclass, 'stock_picking'::regclass)
                   AND (SELECT count(*) FROM pg_attribute x
                         WHERE x.attrelid = c.conrelid AND x.attnum > 0 AND NOT x.attisdropped) = 2
                 ORDER BY 1, 2"""):
            filas[f['tabla']] += self._consultar(
                f'SELECT count(*) AS n FROM {f["tabla"]} WHERE {f["columna"]} = ANY(%s)',
                [moves if f['de_linea'] else pickings])[0]['n']
        return {tabla: n for tabla, n in filas.items() if n}

    def fuera_de_lo_normal(self, filas):
        """{('operación' o 'línea', id): por qué no se podría crear de nuevo}. Los nombres, para una persona."""
        raras = {}
        lineas = {f['id'] for f in filas}
        for tabla, que, ids in (('stock_move', 'línea', lineas),
                                ('stock_picking', 'operación', {f['picking_id'] for f in filas})):
            hay = {f['column_name'] for f in self._consultar("""
                SELECT column_name FROM information_schema.columns
                 WHERE table_schema = 'public' AND table_name = %s""", [tabla])}
            columnas = [c for c in SIN_VALOR[tabla] if c in hay]
            for f in self._consultar(f"""
                    SELECT id, {', '.join(columnas)} FROM {tabla}
                     WHERE id = ANY(%s) AND num_nonnulls({', '.join(columnas)}) > 0""", [sorted(ids)]):
                raras[que, f['id']] = 'tiene ' + ', '.join(f'{c}={f[c]}' for c in columnas if f[c] is not None)
        paso = {f['picking_id']: f['paso'] for f in filas}
        for f in self._consultar('SELECT id, wms_estado FROM stock_picking WHERE id = ANY(%s)', [sorted(paso)]):
            if f['wms_estado'] not in ESTADO_WIS[paso[f['id']]]:
                raras['operación', f['id']] = f'está en «{f["wms_estado"]}» de WIS'
        return raras

    def controlar_vuelta(self, filas):
        """Nada que la vuelta atrás no pueda reponer. Informe lo muestra; prueba y commit no escriben."""
        problemas = [f'columnas que no están en ninguna lista: {", ".join(nuevas)}'
                     for nuevas in [self.sin_clasificar()] if nuevas]
        tocadas = self.relaciones([f['id'] for f in filas], sorted({f['picking_id'] for f in filas}))
        otras = [f'{tabla} ({n})' for tabla, n in tocadas.items() if tabla not in RELACIONES]
        if otras:
            problemas.append(f'relaciones con datos que no están en la lista: {", ".join(otras)}')
        nombres = {f['picking_id']: f['operacion'] for f in filas}
        raras = self.fuera_de_lo_normal(filas)
        if raras:
            problemas.append(f'{len(raras)} que no se podrían crear de nuevo: ' + '; '.join(
                f'{que} {nombres.get(i, i) if que == "operación" else i} {porque}'
                for (que, i), porque in list(raras.items())[:20]))
        for tabla, n in tocadas.items():
            decir(f'   relación {tabla}: {n} filas; {RELACIONES.get(tabla, "SIN DECIDIR")}')
        decir('   control para poder volver atrás: ' + ('; '.join(problemas) or 'bien'))
        if problemas and self.modo != 'informe':
            raise Freno(f'la vuelta atrás no podría reponer todo: {"; ".join(problemas)}')

    def controlar_conteos(self, lineas, unidades, a_escribir):
        for nombre, esperado, encontrado in (('líneas', self.esperado_lineas, lineas),
                                             ('unidades', self.esperado_u, unidades)):
            decir(f'>> {nombre}: esperadas {esperado:g}, encontradas {encontrado:g}')
            if abs(encontrado - esperado) > esperado * self.margen / 100 + EPS:
                raise Freno(f'{nombre}: se esperaban {esperado:g} y se encontraron {encontrado:g}; '
                            f'el margen es {self.margen:g} %')
        if a_escribir > self.limite + EPS:
            raise Freno(f'la tienda baja {a_escribir:g} u. y el tope es {self.limite:g}')

    # ------------------------------------------------ qué hacer

    def leer_lineas(self, salida, ids=None):
        sql = SQL_LINEAS_DETALLE
        if ids is not None:
            sql = sql.replace('/*SOLO*/', 'AND m.id = ANY(%(ids)s)')
        return self._consultar(sql, {'salida': salida, 'ids': ids})

    def leer_recepciones(self, ids):
        """Las recepciones con lo que todavía puede llegarles por TODAS sus salidas."""
        recs = {f['id']: f for f in self._consultar("""
            SELECT m.id, m.picking_id, p.name AS operacion, p.picking_type_id AS tipo_id,
                   p.state AS estado_op, m.product_id, pp.default_code AS codigo,
                   m.product_uom AS uom_id, m.state AS estado,
                   m.product_uom_qty::float8 AS pedida, m.product_qty::float8 AS pedida_b,
                   COALESCE(m.quantity, 0)::float8 AS reservada, m.procure_method,
                   COALESCE(m.propagate_cancel, false) AS propagate_cancel, m.location_id,
                   m.location_dest_id, m.group_id, m.rule_id,
                   (um.factor / up.factor)::float8 AS factor, um.rounding::float8 AS redondeo
              FROM stock_move m
              JOIN stock_picking p ON p.id = m.picking_id
              JOIN product_product pp ON pp.id = m.product_id
              JOIN product_template pt ON pt.id = pp.product_tmpl_id
              JOIN uom_uom um ON um.id = m.product_uom
              JOIN uom_uom up ON up.id = pt.uom_id
             WHERE m.id = ANY(%s)""", [ids])}
        for rec in recs.values():
            rec.update(salidas=[], enviada_b=0.0, recibida_b=0.0, recibida_segura_b=0.0)
        for f in self._consultar("""
                SELECT r.move_dest_id AS rec_id, o.id, o.state AS estado,
                       o.product_qty::float8 AS pedida_b,
                       (COALESCE(o.quantity, 0) / u.factor * up.factor)::float8 AS hecha_b
                  FROM stock_move_move_rel r
                  JOIN stock_move o ON o.id = r.move_orig_id
                  JOIN product_product pp ON pp.id = o.product_id
                  JOIN product_template pt ON pt.id = pp.product_tmpl_id
                  JOIN uom_uom u ON u.id = o.product_uom
                  JOIN uom_uom up ON up.id = pt.uom_id
                 WHERE r.move_dest_id = ANY(%s) ORDER BY o.id""", [ids]):
            rec = recs[f['rec_id']]
            rec['salidas'].append(f)
            if f['estado'] == 'done':
                rec['enviada_b'] += f['hecha_b']
        # Lo ya recibido de esos envíos, aunque haya sido en otra recepción (un saldo). Si esa otra
        # también se alimentó de envíos ajenos, de los propios salió con certeza sólo lo que no
        # pudo venir de los ajenos.
        for f in self._consultar("""
                SELECT x.rec_id, (COALESCE(d.quantity, 0) / u.factor * up.factor)::float8 AS recibida_b,
                       COALESCE(sum(COALESCE(o.quantity, 0) / u.factor * up.factor)
                                FILTER (WHERE propio.move_dest_id IS NOT NULL), 0)::float8 AS propia_b,
                       COALESCE(sum(COALESCE(o.quantity, 0) / u.factor * up.factor)
                                FILTER (WHERE propio.move_dest_id IS NULL), 0)::float8 AS ajena_b
                  FROM (SELECT DISTINCT r.move_dest_id AS rec_id, r2.move_dest_id AS id
                          FROM stock_move_move_rel r
                          JOIN stock_move o ON o.id = r.move_orig_id AND o.state = 'done'
                          JOIN stock_move_move_rel r2 ON r2.move_orig_id = o.id
                         WHERE r.move_dest_id = ANY(%s)) x
                  JOIN stock_move d ON d.id = x.id AND d.state = 'done'
                  JOIN stock_move_move_rel de ON de.move_dest_id = d.id
                  JOIN stock_move o ON o.id = de.move_orig_id AND o.state = 'done'
                  LEFT JOIN stock_move_move_rel propio ON propio.move_orig_id = o.id
                                                      AND propio.move_dest_id = x.rec_id
                  JOIN product_product pp ON pp.id = d.product_id
                  JOIN product_template pt ON pt.id = pp.product_tmpl_id
                  JOIN uom_uom u ON u.id = d.product_uom
                  JOIN uom_uom up ON up.id = pt.uom_id
                 GROUP BY x.rec_id, d.id, d.quantity, u.factor, up.factor""", [ids]):
            rec = recs[f['rec_id']]
            rec['recibida_b'] += f['recibida_b']
            rec['recibida_segura_b'] += min(max(f['recibida_b'] - f['ajena_b'], 0.0), f['propia_b'])
        return recs

    @staticmethod
    def decidir_recepcion(rec, lineas, recibida='recibida_segura_b'):
        """Cuánto sigue pidiendo la recepción cuando se bajan `lineas`, en su unidad.

        Nunca menos que lo reservado en Tránsito, ni que lo que todavía puede llegar por todas
        sus salidas: lo que piden las vivas más lo enviado y no recibido. Ante la duda deja de más.
        """
        if rec['estado'] in ('done', 'cancel'):
            return rec['pedida']
        quedan = {l['id']: l['pedida_b'] - l['baja_b'] for l in lineas}
        puede_llegar = sum(quedan.get(s['id'], s['pedida_b']) for s in rec['salidas']
                           if s['estado'] not in ('done', 'cancel'))
        puede_llegar += max(rec['enviada_b'] - rec[recibida], 0.0)
        queda_b = max(rec['pedida_b'] - sum(l['baja_b'] for l in lineas), puede_llegar, 0.0)
        # Se redondea para arriba: en docenas, 5 unidades por llegar son 1 docena, no 0.
        queda = math.ceil(queda_b * rec['factor'] / rec['redondeo'] - EPS) * rec['redondeo']
        return min(rec['pedida'], max(queda, rec['reservada']))

    def planificar(self, salida, ids=None):
        """Lee y decide. Devuelve (todas las líneas, grupos a tocar).

        Un grupo es una recepción con todas las salidas que se le bajan. Es indivisible: va entero
        en una tanda, así la recepción se calcula una sola vez con todas sus bajas a la vista.
        """
        lineas = self.leer_lineas(salida, ids)
        por_recepcion = defaultdict(list)
        for linea in lineas:
            if linea['baja_b'] > EPS:
                por_recepcion[linea['recepcion_id']].append(linea)
        recs = self.leer_recepciones(list(por_recepcion)) if por_recepcion else {}
        origenes = self._vinculos('move_dest_id', 'move_orig_id', [l['id'] for l in lineas])
        destinos = self._vinculos('move_orig_id', 'move_dest_id',
                                  [l['id'] for l in lineas] + list(recs))
        for linea in lineas:
            if linea['motivo'] == 'recorte' and linea['baja_b'] <= EPS:
                linea['motivo'] = 'recorte menor que una unidad de la línea'     # 5 u. en docenas
            linea.update(paso='salida', origenes=origenes[linea['id']], destinos=destinos[linea['id']])
        grupos = []
        for rec_id, bajan in por_recepcion.items():
            rec = recs[rec_id]
            if abs(self.decidir_recepcion(rec, bajan) - self.decidir_recepcion(rec, bajan, 'recibida_b')) > EPS:
                # Según de qué envío haya salido lo que ya recibió otra, tendría que quedar en una
                # cantidad o en otra: no se sabe, no se toca. La consulta de conteo no lo ve, así que
                # se cuenta aparte para que los esperados sigan cerrando.
                for linea in bajan:
                    linea.update(motivo='REVISAR no se sabe cuánto le falta recibir: ' + linea['motivo'],
                                 apartada_b=linea['baja_b'], baja_b=0.0, queda=linea['pedida'])
                continue
            rec.update(paso='recepcion', motivo='por su salida', queda=self.decidir_recepcion(rec, bajan),
                       origenes=[(s['id'], s['estado'], s['pedida_b']) for s in rec['salidas']],
                       destinos=destinos[rec_id], libre_b=None)
            rec['baja_b'] = rec['pedida_b'] - rec['queda'] / rec['factor']
            quedan = {l['id']: l['queda'] for l in bajan}
            rec['sin_salida'] = rec['estado'] not in ('done', 'cancel') and rec['queda'] > EPS and not any(
                quedan.get(o['id'], 1) > EPS for o in rec['salidas'] if o['estado'] not in ('done', 'cancel'))
            grupos.append({'salidas': bajan, 'recepcion': rec})
        tildadas = {f['id']: f['picked'] for f in self._consultar(
            'SELECT id, COALESCE(picked, false) AS picked FROM stock_move WHERE id = ANY(%s)',
            [[f['id'] for f in self._filas(grupos)]])}
        for f in self._filas(grupos):
            f['picked'] = tildadas[f['id']]
        self.avisar_colgadas(grupos, completo=ids is None)
        return lineas, sorted(grupos, key=lambda g: g['salidas'][0]['id'])

    def avisar_colgadas(self, grupos, completo):
        """Quién va a cerrar cada recepción que queda viva sin ninguna salida abierta.

        El cron 86 trabaja por operación: toma las que están en «Listo» y tienen un envío hecho, y ahí
        cierra todas sus líneas. Para eso hacen falta una línea con envío hecho y una con algo reservado,
        que pueden ser distintas. Las que cancela esta misma limpieza no cuentan.
        """
        cancela = {g['recepcion']['id'] for g in grupos if self.accion(g['recepcion']) == 'cancelar'}
        self.canceladas = cancela if completo else self.canceladas | cancela
        colgadas = [g['recepcion'] for g in grupos if g['recepcion']['sin_salida']]
        con_envio, con_reserva = set(), set()
        for f in self._consultar("""
                SELECT m.picking_id, m.quantity > 0 AS reserva,
                       EXISTS (SELECT 1 FROM stock_move_move_rel r JOIN stock_move o ON o.id = r.move_orig_id
                                WHERE r.move_dest_id = m.id AND o.state = 'done') AS envio
                  FROM stock_move m
                 WHERE m.picking_id = ANY(%s) AND m.state NOT IN ('done', 'cancel') AND m.id <> ALL(%s)""",
                                 [[r['picking_id'] for r in colgadas], sorted(self.canceladas)]) if colgadas else []:
            if f['envio']:
                con_envio.add(f['picking_id'])
            if f['reserva']:
                con_reserva.add(f['picking_id'])
        for rec in colgadas:
            rec['motivo'] = 'REVISAR recepción que queda sin salida abierta: ' + (
                'la cierra el cron 86' if rec['picking_id'] in con_envio & con_reserva else 'no la cierra nadie')

    def compartidos_de_mas(self, lineas):
        """Salidas con preparo compartido que juntas piden más de lo que él puede dar, para la lista.

        Se suman por grupo: todas las salidas unidas por preparos vivos en común.
        """
        lineas = {l['id']: l for l in lineas if l['motivo'] == 'origen compartido'}
        abierto = lambda vinculos: {i: c for i, estado, c in vinculos if estado not in ('done', 'cancel')}
        preparos = {i for l in lineas.values() for i in abierto(l['origenes'])}
        salidas = self._vinculos('move_orig_id', 'move_dest_id', list(preparos)) if preparos else {}
        de_mas, vistos = [], set()
        for linea in lineas.values():
            grupo, pendientes, dan, piden = set(), {linea['id']}, {}, {}
            while pendientes - grupo:
                i = (pendientes - grupo).pop()
                grupo.add(i)
                if i not in lineas:
                    continue                    # otra salida del mismo preparo: suma, pero no se lista
                for preparo, cantidad in abierto(lineas[i]['origenes']).items():
                    dan[preparo] = cantidad
                    piden.update(abierto(salidas[preparo]))
                    pendientes |= set(abierto(salidas[preparo]))
            if linea['id'] not in vistos and sum(piden.values()) - sum(dan.values()) > EPS:
                motivo = (f'REVISAR preparo compartido: sus salidas piden {sum(piden.values()):g} u. '
                          f'y puede dar {sum(dan.values()):g}')
                de_mas += [dict(lineas[i], motivo=motivo) for i in sorted(grupo) if i in lineas]
            vistos |= grupo
        return de_mas

    def nuevos_de_menos(self, lineas):
        """Pedidos nuevos cuyo preparo pide menos que la salida: [(salida nueva o no, u. de más)]."""
        faltan = {}
        for l in lineas:
            if l['motivo'] == 'pedido nuevo':
                falta = l['pedida_b'] - sum(c for _i, estado, c in l['origenes'] if estado not in ('done', 'cancel'))
                if falta > EPS:
                    faltan[l['id']] = falta
        return [(f['nueva'], faltan[f['id']]) for f in self._consultar("""
            SELECT m.id, GREATEST(m.create_date, p.create_date) >= '2026-12-24 20:07:00' AS nueva
              FROM stock_move m JOIN stock_picking p ON p.id = m.picking_id WHERE m.id = ANY(%s)""", [list(faltan)])]

    def _vinculos(self, desde, hacia, ids):
        vinculos = defaultdict(list)
        for f in self._consultar(f"""
                SELECT r.{desde} AS clave, m.id, m.state, m.product_qty::float8 AS cantidad
                  FROM stock_move_move_rel r JOIN stock_move m ON m.id = r.{hacia}
                 WHERE r.{desde} = ANY(%s) ORDER BY m.id""", [ids]):
            vinculos[f['clave']].append((f['id'], f['state'], f['cantidad']))
        return vinculos

    @staticmethod
    def accion(fila):
        if fila['estado'] in ('done', 'cancel') or fila['pedida'] - fila['queda'] <= EPS:
            return 'nada'
        return 'cancelar' if fila['queda'] <= EPS else 'bajar'

    # ------------------------------------------------ CSV

    def abrir_csv(self, salida, parte):
        momento = self.ahora().strftime('%Y%m%d_%H%M%S')
        ruta = os.path.join(self.carpeta, f'3911_{self.PREFIJO}{self.modo}_{salida}_{momento}_{parte}.csv')
        registro = Registro(ruta)
        self.archivos.append(ruta)
        # De qué base, tienda y corrida es: va primero, para que esté aunque el proceso muera.
        registro.agregar([{
            'corrida': self.corrida, 'momento': self.ahora().strftime('%Y-%m-%d %H:%M:%S'), 'paso': 'inicio',
            'detalle': json.dumps(dict(self.identidad(), salida=salida, modo=self.modo,
                                       clase=self.PREFIJO or 'limpieza'), ensure_ascii=False)}])
        return registro

    @staticmethod
    def texto_vinculos(lista):
        return ' '.join(f'{i}:{estado}:{numero(cantidad)}' for i, estado, cantidad in lista)

    def filas_csv(self, filas, resultado, tanda='', despues=None, detalle='', transaccion=''):
        salida = []
        for f in filas:
            d = (despues or {}).get(f['id'], {})
            salida.append({
                'corrida': self.corrida, 'momento': self.ahora().strftime('%Y-%m-%d %H:%M:%S'),
                'resultado': resultado, 'tanda': tanda, 'transaccion': transaccion,
                'cadena': f['id'] if f['paso'] == 'recepcion' else f.get('recepcion_id'),
                'paso': f['paso'], 'accion': self.accion(f), 'motivo': f['motivo'],
                'move_id': f['id'], 'move_id_nuevo': d.get('id_nuevo'), 'picking_id': f['picking_id'],
                'picking_id_nuevo': d.get('picking_nuevo'), 'operacion': f['operacion'],
                'tipo_id': f['tipo_id'], 'estado_operacion_antes': f['estado_op'],
                'producto_id': f['product_id'], 'producto_codigo': f['codigo'], 'uom_id': f['uom_id'],
                'cantidad_antes': numero(f['pedida']), 'cantidad_despues': numero(f['queda']),
                'reservada_antes': numero(f['reservada']), 'picked_antes': f.get('picked'),
                'unidades_que_bajan': numero(f['baja_b']),
                'estado_antes': f['estado'], 'estado_despues': d.get('estado'),
                'ubicacion_origen_id': f['location_id'], 'ubicacion_destino_id': f['location_dest_id'],
                'grupo_id': f['group_id'], 'regla_id': f['rule_id'], 'metodo_antes': f['procure_method'],
                'metodo_despues': d.get('metodo'), 'propagate_cancel_antes': f['propagate_cancel'],
                'propagate_cancel_despues': d.get('propagate'), 'tienda': self.tienda,
                'stock_libre_salida': None if f['libre_b'] is None else f'{f["libre_b"]:g}',
                'stock_neto_salida': None if f['libre_b'] is None else f'{f["neto_b"]:g}',
                'origenes': self.texto_vinculos(f['origenes']),
                'origenes_despues': self.texto_vinculos(d.get('origenes', [])),
                'destinos': self.texto_vinculos(f['destinos']),
                'destinos_despues': self.texto_vinculos(d.get('destinos', [])),
                'detalle': detalle,
            })
        return salida

    def escribir(self, registro, filas, resultado, **datos):
        registro.agregar(self.filas_csv(filas, resultado, **datos))

    def cerrar_registro(self, registro, salida, corte):
        """Cómo quedó cada operación tocada, y una fila final: sin ella el CSV está incompleto."""
        base = {'corrida': self.corrida, 'momento': self.ahora().strftime('%Y-%m-%d %H:%M:%S')}
        operaciones = self._consultar(
            'SELECT id, name, state FROM stock_picking WHERE id = ANY(%s) ORDER BY id',
            [sorted(self.operaciones)])
        cierre = {'lineas': self.guardadas[0], 'unidades': round(self.guardadas[1], 4), 'corte': corte[:300]}
        registro.agregar(
            [dict(base, paso='operacion', picking_id=o['id'], operacion=o['name'],
                  estado_operacion_despues=o['state']) for o in operaciones]
            + [dict(base, paso='cierre', detalle=json.dumps(cierre, ensure_ascii=False))])

    def identidad(self):
        """Qué base es, para que el CSV de una no se use en otra."""
        return self._consultar("""
            SELECT current_database() AS base,
                   (SELECT value FROM ir_config_parameter WHERE key = 'database.uuid') AS uuid""")[0]

    # ------------------------------------------------ una tanda

    @staticmethod
    def _filas(grupos):
        return [f for g in grupos for f in g['salidas'] + [g['recepcion']]]

    def bloquear(self, grupos):
        """Bloquea lo que decide cada grupo, sin esperar. Devuelve los ids que consiguió."""
        propios = {f['id'] for f in self._filas(grupos)}
        vecinos = {i for f in self._filas(grupos) for i, estado, _c in f['origenes']
                   if estado not in ('done', 'cancel')} - propios
        operaciones = {f['picking_id'] for f in self._filas(grupos)}
        self.cr.execute("SET LOCAL lock_timeout = '5s'")
        movimientos = set()
        # Las que se escriben, con FOR UPDATE: así tampoco se les puede colgar un vínculo nuevo.
        for ids, modo in ((propios, 'UPDATE'), (vecinos, 'NO KEY UPDATE')):
            movimientos |= {f['id'] for f in self._consultar(
                f'SELECT id FROM stock_move WHERE id = ANY(%s) ORDER BY id FOR {modo} SKIP LOCKED',
                [list(ids)])}
        pickings = {f['id'] for f in self._consultar(
            'SELECT id FROM stock_picking WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE SKIP LOCKED',
            [list(operaciones)])}
        return movimientos, pickings

    def con_envio_en_cola(self, grupos):
        """Operaciones de la tanda, preparos incluidos, que todavía están por salir a WIS."""
        filas = self._filas(grupos)
        moves = {i for f in filas for i, _e, _c in f['origenes']} | {f['id'] for f in filas}
        return {f['id'] for f in self._consultar("""
            SELECT m.id FROM stock_move m JOIN wis_picking_cola c ON c.picking_id = m.picking_id
             WHERE m.id = ANY(%s) AND c.estado IN ('pendiente', 'procesando')""", [list(moves)])}

    def separar(self, salida, grupos):
        """Bloquea, relee y separa lo que sigue igual que en el plan de lo que no.

        Devuelve (grupos frescos a escribir, [(grupo del plan, por qué se saltea)]).
        """
        movimientos, pickings = self.bloquear(grupos)
        en_cola = self.con_envio_en_cola(grupos)
        _lineas, frescos = self.planificar(salida, [l['id'] for g in grupos for l in g['salidas']])
        frescos = {g['recepcion']['id']: g for g in frescos}
        # Lo hecho y lo cancelado no aparece entre las líneas abiertas: se busca el estado aparte.
        ids = [f['id'] for f in self._filas(grupos)]
        estados = {f['id']: f['state'] for f in self._consultar(
            'SELECT id, state FROM stock_move WHERE id = ANY(%s)', [ids])}
        firma = lambda g: sorted((f['id'], round(f['pedida'], 4), round(f['queda'], 4),
                                  round(f['reservada'], 4), f['estado'] in ('done', 'cancel'))
                                 for f in self._filas([g]))
        seguir, saltear = [], []
        for grupo in grupos:
            filas = self._filas([grupo])
            fresco = frescos.get(grupo['recepcion']['id'])
            necesarios = {f['id'] for f in filas} | {
                i for f in (self._filas([fresco]) if fresco else filas)
                for i, estado, _c in f['origenes'] if estado not in ('done', 'cancel')}
            if any(estados.get(l['id']) in ('done', 'cancel', None) for l in grupo['salidas']):
                saltear.append((grupo, 'ya estaba cancelada o hecha'))
            elif not necesarios <= movimientos or not {f['picking_id'] for f in filas} <= pickings:
                saltear.append((grupo, 'bloqueada por otra sesión'))
            elif en_cola & ({f['id'] for f in filas} | {i for f in filas for i, _e, _c in f['origenes']}):
                saltear.append((grupo, 'tiene un envío a WIS en cola'))
            elif not fresco or firma(fresco) != firma(grupo):
                saltear.append((grupo, 'cambió mientras corría'))
            else:
                seguir.append(fresco)
        return seguir, saltear

    def _foto(self, filas):
        """Estado de las operaciones que se tocan y de sus orígenes, para ver qué cambió."""
        pickings = list({f['picking_id'] for f in filas})
        vecinos = list({i for f in filas for i, _e, _c in f['origenes'] + f['destinos']})
        movimientos = {f['id']: (f['state'], f['pedida'], f['reservada']) for f in self._consultar("""
            SELECT id, state, product_uom_qty::float8 AS pedida, COALESCE(quantity, 0)::float8 AS reservada
              FROM stock_move WHERE picking_id = ANY(%s) OR id = ANY(%s)""", [pickings, vecinos])}
        wis = {f['id']: f['wms_estado'] for f in self._consultar(
            'SELECT id, wms_estado FROM stock_picking WHERE id = ANY(%s)', [pickings])}
        return movimientos, wis

    def _colas(self):
        """Lo que hay para mandar afuera. Dentro de la transacción, un cambio es de esta tanda."""
        return {tabla: self._consultar(f'SELECT count(*) AS n, max(id) AS ultimo FROM {tabla}')[0]
                for tabla in ('wis_picking_cola', 'wis_sync_queue', 'mail_mail', 'sms_sms')}

    def _ultimo_envio(self):
        return self._consultar('SELECT COALESCE(max(id), 0) AS n FROM wis_envio_log')[0]['n']

    def aplicar(self, grupos):
        Move = self.env['stock.move']
        filas = self._filas(grupos)
        ids = {(paso, accion): [] for paso in ('salida', 'recepcion')
               for accion in ('cancelar', 'bajar', 'nada')}
        for f in filas:
            ids[f['paso'], self.accion(f)].append(f['id'])
        queda = {f['id']: f['queda'] for f in filas}
        cancelar = Move.browse(ids['salida', 'cancelar'])
        cancelar_rec = Move.browse(ids['recepcion', 'cancelar'])
        productos = self.env['product.product'].browse({f['product_id'] for f in filas})
        with self.env['reorden.recalculo.pendiente'].diferir(productos=productos, origen='3911'):
            # Con propagate_cancel el core cancela la recepción entera por su cuenta, aunque
            # tenga que quedar una parte. Se apaga en lo que se cancela: decide el plan.
            (cancelar | cancelar_rec).filtered('propagate_cancel').write({'propagate_cancel': False})
            for move in Move.browse(ids['salida', 'bajar']):
                move.write({'product_uom_qty': queda[move.id]})
            cancelar._action_cancel()
            for move in Move.browse(ids['recepcion', 'bajar']):
                move.write({'product_uom_qty': queda[move.id]})
            cancelar_rec._action_cancel()
            # Al cancelar su última salida abierta, el core le quita el vínculo a la recepción que
            # queda viva y la pasa a make_to_stock: el planificador le reservaría en Tránsito
            # mercadería de otro pedido. Se le devuelven los dos.
            for f in filas:
                if f['paso'] == 'recepcion' and self.accion(f) != 'cancelar' and f['estado'] not in ('done', 'cancel'):
                    rec, vinculos = Move.browse(f['id']), [i for i, _e, _c in f['origenes']]
                    if set(rec.move_orig_ids.ids) != set(vinculos) or rec.procure_method != f['procure_method']:
                        rec.write({'move_orig_ids': [(6, 0, vinculos)], 'procure_method': f['procure_method']})
            self.env.flush_all()

    def verificar(self, filas, antes, colas, envio, tanda):
        """Lo escrito tiene que ser exactamente lo decidido, y nada puede quedar para salir."""
        movimientos, wis = self._foto(filas)
        propias = {f['id']: f for f in filas}
        for move_id, valores in movimientos.items():
            f = propias.get(move_id)
            if not f:
                if antes[0].get(move_id) != valores:
                    raise Freno(f'cambió el movimiento {move_id}, que no es de la tanda')
                continue
            estado, pedida, reservada = valores
            if self.accion(f) == 'cancelar':
                bien = estado == 'cancel'
            else:
                bien = (abs(pedida - f['queda']) <= EPS and abs(reservada - f['reservada']) <= EPS
                        and (estado == 'cancel') == (f['estado'] == 'cancel'))
            if not bien:
                raise Freno(f'el movimiento {move_id} quedó en {valores}, distinto de lo decidido')
        if wis != antes[1]:
            raise Freno('cambió el estado de WIS de una operación')
        self.nada_para_salir(filas, colas, envio)
        despues = self.como_quedo(filas)
        for f in filas:
            d = despues[f['id']]
            viva = d['estado'] != 'cancel'
            # Lo que sigue vivo conserva vínculos y método; lo cancelado suelta sus orígenes.
            bien = [i for i, _e, _c in d['origenes']] == [i for i, _e, _c in f['origenes'] if viva]
            if viva and f['estado'] not in ('done', 'cancel'):
                bien = (bien and [i for i, _e, _c in d['destinos']] == [i for i, _e, _c in f['destinos']]
                        and (d['metodo'], d['propagate']) == (f['procure_method'], f['propagate_cancel']))
            if not bien and f['estado'] not in ('done', 'cancel'):
                raise Freno(f'el movimiento {f["id"]} quedó con otros vínculos o método: {d}')
        return despues

    def nada_para_salir(self, filas, colas, envio):
        """Ni a WIS ni por correo o SMS, por ninguno de los caminos del módulo."""
        pendientes = {k: v for k, v in self.cr.precommit.data.items() if v and str(k).startswith('wis')}
        if pendientes:
            raise Freno(f'quedó un envío a WIS para el final de la transacción: {sorted(pendientes)}')
        ahora = self._colas()
        if ahora != colas:
            raise Freno(f'quedó algo en cola para salir: {[t for t in colas if colas[t] != ahora[t]]}')
        # El registro de envíos se escribe desde otra conexión: desde ésta no se ve.
        with self.env.registry.cursor() as otro:
            otro.execute('SELECT count(*) FROM wis_envio_log WHERE id > %s AND picking_ref = ANY(%s)',
                         [envio, list({f['picking_id'] for f in filas})])
            if otro.fetchone()[0]:
                raise Freno('salió un envío a WIS por una operación de la tanda')

    def como_quedo(self, filas):
        ids = [f['id'] for f in filas]
        origenes = self._vinculos('move_dest_id', 'move_orig_id', ids)
        destinos = self._vinculos('move_orig_id', 'move_dest_id', ids)
        return {f['id']: dict(f, origenes=origenes[f['id']], destinos=destinos[f['id']])
                for f in self._consultar("""
                    SELECT id, state AS estado, procure_method AS metodo,
                           COALESCE(propagate_cancel, false) AS propagate
                      FROM stock_move WHERE id = ANY(%s)""", [ids])}

    def hacer_tanda(self, salida, numero, grupos, destino):
        self._nueva_transaccion()
        self.punto('antes_de_bloquear', numero)
        seguir, saltear = self.separar(salida, grupos)
        despues, filas = {}, self._filas(seguir)
        if seguir:
            antes, colas, envio = self._foto(filas), self._colas(), self._ultimo_envio()
            self.punto('antes_de_escribir', numero)
            self.aplicar(seguir)
            self.punto('antes_de_verificar', numero)
            despues = self.verificar(filas, antes, colas, envio, numero)
        lineas = [f for f in filas if f['paso'] == 'salida']
        unidades = sum(f['baja_b'] for f in lineas)
        tanda = {'numero': numero, 'grupos': grupos, 'filas': filas, 'despues': despues, 'saltear': saltear,
                 'lineas': len(lineas), 'unidades': unidades, 'transaccion': ''}
        if self.modo == 'commit' and filas:
            if self.guardadas[1] + unidades > self.limite + EPS:
                raise Freno(f'con esta tanda se pasa el tope de {self.limite:g} u.')
            tanda['transaccion'] = self._consultar('SELECT txid_current() AS n')[0]['n']
            self.escribir(destino, filas, 'por guardar', tanda=numero, despues=despues,
                          transaccion=tanda['transaccion'])
            self.en_curso = tanda
            self.punto('antes_de_guardar', numero)
            aparecido = self.stock_aparecido(salida, filas)
            if aparecido:
                raise StockNuevo(f'apareció stock libre en la Salida de {len(aparecido)} productos')
            self.cr.commit()
            self.punto('despues_de_guardar', numero)
            self.anotar_tanda(destino, tanda, 'guardado')
        else:
            self._nueva_transaccion()
            self.anotar_tanda(destino, tanda, 'ensayado y deshecho')

    def anotar_tanda(self, destino, tanda, resultado, detalle=''):
        """El resultado de una tanda y lo que se salteó en ella, en un solo bloque."""
        if resultado in ('guardado', 'ensayado y deshecho') and not tanda.get('contada'):
            tanda['contada'] = True
            self.guardadas[0] += tanda['lineas']
            self.guardadas[1] += tanda['unidades']
            self.operaciones |= {f['picking_id'] for f in tanda['filas']}
        numero = tanda['numero']
        filas = self.filas_csv(tanda['filas'], resultado, tanda=numero, despues=tanda['despues'],
                               detalle=detalle, transaccion=tanda['transaccion'])
        for grupo, porque in tanda['saltear']:
            filas += self.filas_csv(self._filas([grupo]), f'salteado: {porque}', tanda=numero)
        destino.agregar(filas)
        self.en_curso = None
        for grupo, porque in tanda['saltear']:
            self.resumen[f'salteado: {porque}'][0] += len(grupo['salidas'])
            self.resumen[f'salteado: {porque}'][1] += sum(l['baja_b'] for l in grupo['salidas'])
        for g in tanda['grupos']:
            g['escrito'] = True

    def resolver_en_curso(self, destino, porque):
        """La corrida se cortó con una tanda anotada «por guardar»: la base dice si quedó."""
        tanda = self.en_curso
        estado = self.estado_transaccion(tanda['transaccion'])
        resultado = {'committed': 'guardado', 'aborted': 'deshecho'}.get(estado, 'SIN CONFIRMAR: mirar en la base')
        if resultado.startswith('SIN'):
            self.sin_confirmar = True
            decir(f'>> ATENCIÓN: no se pudo saber si la tanda {tanda["numero"]} quedó guardada. Transacción '
                  f'{tanda["transaccion"]}. La vuelta atrás lo resuelve mirando la base')
        try:
            self.anotar_tanda(destino, tanda, resultado, porque[:300])
        except OSError as error:
            self.en_curso = None
            for g in tanda['grupos']:
                g['escrito'] = True
            if resultado != 'deshecho':
                self.sin_confirmar = True
                decir(f'>> ATENCIÓN: la tanda {tanda["numero"]} quedó «{resultado}» en la base y no se pudo '
                      f'confirmar en el CSV ({error}). Figura como «por guardar». Transacción '
                      f'{tanda["transaccion"]}. Movimientos: {" ".join(str(f["id"]) for f in tanda["filas"])}')

    def estado_transaccion(self, transaccion):
        """'committed', 'aborted' o None si no se puede saber. No depende de lo que cambió otro."""
        for _intento in range(3):
            try:
                if self.cr.closed:
                    raise psycopg2.InterfaceError('conexión cerrada')
                self._nueva_transaccion()
                estado = self._consultar('SELECT txid_status(%s) AS estado', [transaccion])[0]['estado']
            except psycopg2.Error:
                try:
                    with self.env.registry.cursor() as otro:
                        otro.execute('SELECT txid_status(%s)', [transaccion])
                        estado = otro.fetchone()[0]
                except psycopg2.Error:
                    estado = None
            if estado in ('committed', 'aborted'):
                return estado
            time.sleep(1)
        return None

    @contextlib.contextmanager
    def cortes(self, accion):
        """Durante el bloque, Ctrl-C, un kill o el cierre de la sesión hacen `accion`."""
        anteriores = {s: signal.signal(s, accion) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            yield
        finally:
            for senal, anterior in anteriores.items():
                signal.signal(senal, anterior)

    def recorrer(self, salida, grupos, destino):
        """Todas las tandas. Devuelve por qué se cortó, o '' si terminó."""
        tandas, actual, cuenta = [], [], 0
        for grupo in grupos:
            if actual and cuenta + len(grupo['salidas']) > TANDA:
                tandas.append(actual)
                actual, cuenta = [], 0
            actual.append(grupo)
            cuenta += len(grupo['salidas'])
        if actual:
            tandas.append(actual)
        corte, inicio, tanda, numero = '', time.time(), [], 0
        self.avisos_ajenos = set()

        def cortar(senal, _marco):
            raise Cortado(signal.Signals(senal).name)
        try:
            with self.cortes(cortar):
                for numero, tanda in enumerate(tandas, 1):
                    if self.modo == 'commit' and not self.en_horario():
                        corte = f'fuera de hora (corte a las {self.hora_corte})'
                        tanda = []
                        break
                    self._nueva_transaccion()
                    reposicion = self.reposicion_en_marcha()
                    aviso = f'empezó una reposición: {reposicion}' if reposicion else self.aviso_nuevo(salida)
                    if aviso:
                        corte, tanda = f'{aviso}; retomar con conteos nuevos', []
                        break
                    self.intentar_tanda(salida, numero, tanda, destino)
                    decir(f'>> tanda {numero}/{len(tandas)} · {self.guardadas[0]} líneas, '
                          f'{self.guardadas[1]:g} u. · {time.time() - inicio:.0f} s')
        except BaseException as error:  # noqa: BLE001 - también las señales: se deja escrito dónde quedó
            corte = str(error) if isinstance(error, Freno) else f'{type(error).__name__}: {error}'
        with self.cortes(signal.SIG_IGN):
            if self.en_curso:
                self.resolver_en_curso(destino, corte)
            with contextlib.suppress(psycopg2.Error):
                self._nueva_transaccion()
            try:
                sin_anotar = [g for g in tanda if not g.get('escrito')] if corte else []
                if sin_anotar:
                    self.escribir(destino, self._filas(sin_anotar), 'deshecho', tanda=numero, detalle=corte[:300])
                    for g in sin_anotar:
                        g['escrito'] = True
                faltan = [g for g in grupos if not g.get('escrito')]
                if faltan:
                    self.resumen['no se llegó'][0] += sum(len(g['salidas']) for g in faltan)
                    self.escribir(destino, self._filas(faltan), 'no se llegó', detalle=corte[:300])
                self.cerrar_registro(destino, salida, corte)
            except (OSError, psycopg2.Error) as error:
                corte = corte or f'{type(error).__name__}: {error}'
                decir(f'>> ATENCIÓN: no se pudo terminar el CSV de resultado ({error}). '
                      f'Lo guardado figura ahí como «por guardar» o «guardado»')
        self.segundos = time.time() - inicio
        return corte

    def marcar_avisos(self):
        """Desde dónde un aviso de WIS es nuevo. Se llama antes de armar el plan."""
        self.desde_avisos = self._consultar("""
            SELECT COALESCE(max(id), 0) AS ultimo, now() AT TIME ZONE 'UTC' AS hora,
                   (SELECT COALESCE(max(id), 0) FROM stock_move) AS movimiento FROM wis_notificacion""")[0]

    def contar_nuevos(self):
        """Movimientos que otros crearon en esta Salida desde que se armó el plan. Sólo informa."""
        n = self._consultar("""
            SELECT count(*) AS n, COALESCE(sum(product_qty), 0)::float8 AS u FROM stock_move
             WHERE id > %s AND location_id = %s AND id <> ALL(%s)""",
                            [self.desde_avisos['movimiento'], self.sucursal, sorted(self.propios)])[0]
        decir(f'   movimientos nuevos de otros en esta Salida durante la corrida: {n["n"]}, {n["u"]:g} u. (no se tocaron)')
        return n['n']

    def aviso_nuevo(self, salida):
        """Por qué hay que parar, o '' si no llegó nada de esta tienda desde que se armó el plan.

        Mira los avisos nuevos en cualquier estado y los viejos que se tocaron (un reproceso).
        """
        for aviso in self._consultar("""
                SELECT id, tipo, COALESCE(payload, '') AS payload FROM wis_notificacion
                 WHERE id > %s OR write_date > %s ORDER BY id""",
                                     [self.desde_avisos['ultimo'], self.desde_avisos['hora']]):
            codigos = set(CODIGO_EN_AVISO.findall(aviso['payload']))
            de_aca = self._consultar("""
                SELECT p.codigo_unico AS codigo,
                       bool_or(m.location_id = %s OR m.location_dest_id = %s
                               OR p.location_id = %s OR p.location_dest_id = %s) AS esta
                  FROM stock_picking p LEFT JOIN stock_move m ON m.picking_id = p.id
                 WHERE p.codigo_unico = ANY(%s) GROUP BY p.codigo_unico""", [salida] * 4 + [list(codigos)])
            if any(f['esta'] for f in de_aca):
                return f'llegó un aviso de WIS de esta tienda ({aviso["tipo"]}, id {aviso["id"]})'
            if not codigos or {f['codigo'] for f in de_aca} != codigos:
                return f'llegó un aviso de WIS y no se sabe de qué tienda es ({aviso["tipo"]}, id {aviso["id"]})'
            self.avisos_ajenos.add(aviso['id'])
        return ''

    def stock_aparecido(self, salida, filas):
        """Productos de la tanda con stock libre en la Salida ahora, leído desde otra conexión."""
        with self.env.registry.cursor() as otro:
            otro.execute("""
                SELECT DISTINCT q.product_id
                  FROM stock_location s
                  JOIN stock_location l ON l.parent_path LIKE s.parent_path || '%%'
                  JOIN stock_quant q ON q.location_id = l.id
                 WHERE s.id = %s AND q.product_id = ANY(%s) AND q.quantity - q.reserved_quantity > 0.0001""",
                         [salida, list({f['product_id'] for f in filas})])
            return [f[0] for f in otro.fetchall()]

    def intentar_tanda(self, salida, numero, tanda, destino):
        """Una tanda; si choca con otra sesión se deshace y se repite una vez."""
        for _vez in range(5):
            try:
                return self._intentar_tanda(salida, numero, tanda, destino)
            except StockNuevo as error:
                self.en_curso['saltear'] = []       # se anotan cuando se decida de nuevo
                self.resolver_en_curso(destino, str(error))
                self._nueva_transaccion()
                for g in tanda:
                    g.pop('escrito', None)
                decir(f'>> tanda {numero}: {error}; se deshizo y se decide de nuevo')
        raise Freno(f'en la tanda {numero} sigue apareciendo stock en la Salida')

    def _intentar_tanda(self, salida, numero, tanda, destino):
        for intento in (1, 2):
            try:
                return self.hacer_tanda(salida, numero, tanda, destino)
            except CHOQUES as error:
                porque = f'choque con otra sesión ({type(error).__name__})'
                if self.en_curso:
                    self.resolver_en_curso(destino, porque)
                    if all(g.get('escrito') for g in tanda):
                        return None
                self._nueva_transaccion()
                if intento == 2:
                    self.escribir(destino, self._filas(tanda), 'deshecho', tanda=numero, detalle=porque)
                    self.resumen[f'deshecho: {porque}'][0] += sum(len(g['salidas']) for g in tanda)
                    for g in tanda:
                        g['escrito'] = True

    # ------------------------------------------------ corrida

    def procesar(self, salida):
        inicio = time.time()
        lineas, grupos = self.planificar(salida)
        lectura = time.time() - inicio
        a_tocar = [l for g in grupos for l in g['salidas']]
        tocadas, unidades = len(a_tocar), round(sum(l['baja_b'] for l in a_tocar), 4)
        recs = [g['recepcion'] for g in grupos if self.accion(g['recepcion']) != 'nada']
        self.tienda = self.salidas[salida].replace('POLO/Salida', '').strip() or 'POLO/Salida'
        decir(f'\n== {self.salidas[salida]} (ubicación {salida}) · {self.modo} · '
              f'{self.ahora():%d/%m %H:%M} de Uruguay')
        motivos = defaultdict(lambda: [0, 0.0, 0.0])
        for l in lineas:
            m = motivos[(l['baja_b'] <= EPS, l['motivo'])]
            m[0], m[1], m[2] = m[0] + 1, m[1] + l['pedida_b'], m[2] + l['baja_b']
        for (queda, motivo), (n, pedidas, bajan) in sorted(motivos.items()):
            decir(f'   {"no se toca" if queda else "SE LIMPIA ":<10} {motivo:<58} {n:>7} líneas '
                  f'{pedidas:>10g} u. pedidas {bajan:>10g} u. bajan')
        compartidas = self.compartidos_de_mas(lineas)
        revisar = [l for l in lineas if l['motivo'].startswith('REVISAR')] + compartidas
        de_menos = self.nuevos_de_menos(lineas)
        apartadas = [l for l in lineas if l.get('apartada_b')]
        contadas = tocadas + len(apartadas)
        contadas_u = round(unidades + sum(l['apartada_b'] for l in apartadas), 4)
        libres = [l for l in revisar if l['libre_b'] > EPS]
        decir(f'   para revisar a mano: {len(revisar)} líneas, {sum(l["pedida_b"] for l in revisar):g} u. pedidas; '
              f'{sum(1 for l in revisar if "salida nueva" in l["motivo"])} creadas desde el 24/12 17:07, '
              f'{len(libres)} con stock libre en la Salida (se miran sólo los positivos), y en '
              f'{sum(1 for l in libres if l["neto_b"] <= EPS)} un negativo lo tapaba')
        nuevas = [u for nueva, u in de_menos if nueva]
        decir(f'   salidas nuevas con preparo nuevo que pide de menos, sólo contadas: {len(nuevas)} líneas, '
              f'{sum(nuevas):g} u.' + (f' (y {len(de_menos) - len(nuevas)} con la salida vieja)'
                                       if len(nuevas) < len(de_menos) else ''))
        decir(f'   recepciones a cambiar: {len(recs)}, {sum(r["baja_b"] for r in recs):g} u.')
        colgadas = [g['recepcion'] for g in grupos if g['recepcion']['sin_salida']]
        decir(f'   recepciones que quedan vivas sin salida abierta, para revisar: {len(colgadas)}, '
              f'{sum(r["queda"] for r in colgadas):g} u.; {sum("no la cierra nadie" in r["motivo"] for r in colgadas)} '
              f'no las cierra nadie')
        decir(f'   lectura: {lectura:.1f} s')
        if apartadas:
            decir(f'   OJO: {len(apartadas)} líneas, {contadas_u - unidades:g} u., se apartaron porque no se sabe '
                  f'cuánto les falta recibir. La consulta de conteo las cuenta, y los esperados también')
        decir(f'   ESPERADO_LINEAS={contadas} ESPERADO_U={contadas_u:g} LIMITE_U={unidades:g}')
        self.plan = {'lineas': lineas, 'grupos': grupos, 'n': tocadas, 'u': unidades,
                     'nuevas_de_menos': (len(nuevas), sum(nuevas)),
                     'contadas': (contadas, contadas_u)}

        self.controlar_vuelta(self._filas(grupos))
        if self.modo == 'commit':
            self.controlar_conteos(contadas, contadas_u, unidades)
        planes = self.abrir_csv(salida, 'plan')
        self.escribir(planes, self._filas(grupos),
                      'sin escribir' if self.modo == 'informe' else 'plan, antes de escribir')
        self.escribir(planes, [l for l in lineas if l['baja_b'] <= EPS], 'no se toca')
        planes.cerrar()
        if revisar or colgadas:
            aparte = self.abrir_csv(salida, 'revisar')
            self.escribir(aparte, revisar, 'no se toca')
            self.escribir(aparte, colgadas, 'queda viva')
            aparte.cerrar()
        if self.modo == 'informe':
            return ''

        corte = self.ejecutar(salida, grupos)
        verbo = 'guardadas' if self.modo == 'commit' else 'ensayadas y deshechas'
        decir(f'\n== Resultado: {self.guardadas[0]} líneas {verbo}, {self.guardadas[1]:g} u.')
        for motivo, (n, u) in sorted(self.resumen.items()):
            decir(f'   {motivo}: {n} líneas' + (f', {u:g} u.' if u else ''))
        if self.guardadas[0]:
            decir(f'   {self.segundos:.1f} s · {1000 * self.segundos / self.guardadas[0]:.0f} ms por línea de '
                  f'salida · {60 * self.guardadas[0] / max(self.segundos, 0.001):.0f} líneas por minuto')
        if self.modo == 'commit' and not corte:
            _lineas, quedan = self.planificar(salida)
            n = sum(len(g['salidas']) for g in quedan)
            decir(f'   quedan por limpiar ahora: {n} líneas' + (' (repetir con conteos nuevos)' if n else ''))
            automaticas = self.reglas_automaticas()
            if automaticas:
                decir(f'   OJO: aparecieron {automaticas} reglas automáticas durante la corrida')
        return corte

    def ejecutar(self, salida, grupos):
        self.resumen.clear()
        self.guardadas, self.operaciones = [0, 0.0], set()
        self.resultado = self.abrir_csv(salida, 'resultado')
        try:
            corte = self.recorrer(salida, grupos, self.resultado)
        finally:
            self.resultado.cerrar()
        with contextlib.suppress(*SIN_CONEXION):
            self._nueva_transaccion()
        return corte

    def correr(self):
        self.leer_parametros()
        if self.modo == 'commit' and not self.en_horario():
            raise Freno(f'commit corre de {HORA_DESDE} a {self.hora_corte} de Uruguay; '
                        f'son las {self.ahora():%H:%M}')
        corte = ''
        if self.modo == 'informe':
            self.poner_solo_lectura()
            try:
                self.controlar_ids()
                self.controlar_estado()
                for salida in [self.sucursal] if self.sucursal else list(self.salidas):
                    self.procesar(salida)
                    self._nueva_transaccion()       # no retener la foto de la base entre tiendas
            finally:
                self.sacar_solo_lectura()
        else:
            self._nueva_transaccion()
            self.controlar_ids()
            self.tomar_candado()
            try:
                self._nueva_transaccion()
                self.controlar_estado()
                self.marcar_avisos()
                corte = self.procesar(self.sucursal)
                with contextlib.suppress(*SIN_CONEXION):
                    self.nuevos_de_otros = self.contar_nuevos()
                if self.avisos_ajenos:
                    decir(f'   durante la corrida llegaron {len(self.avisos_ajenos)} avisos de WIS de otras tiendas')
            finally:
                self.soltar_candado()
        decir('\n   CSV: ' + '\n        '.join(self.archivos))
        if self.sin_confirmar:
            raise SinConfirmar(f'se cortó: {corte}. Hay algo guardado sin confirmar en el CSV: ver arriba')
        if corte:
            raise Freno(f'se cortó: {corte}. Lo ya guardado y lo que faltó está en el CSV de resultado')


def terminar(corrida):
    """Corre y traduce cómo terminó a un mensaje y un código de salida."""
    codigo = 0
    try:
        corrida.correr()
    except Freno as freno:
        decir(f'>> FRENO: {freno}')
        codigo = freno.codigo
    except SIN_CONEXION as error:
        decir(f'>> FRENO: se perdió la conexión con la base: {str(error).strip()}')
        codigo = 2
    if codigo:
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.flush()
        if corrida.cr._cnx.closed:      # con la conexión rota, Odoo taparía el código con otro error
            os._exit(codigo)
        sys.exit(codigo)


if not globals().get('LIMPIEZA_SIN_CORRER'):
    terminar(Limpieza(env, os.environ))  # noqa: F821 - `env` lo da odoo-bin shell
