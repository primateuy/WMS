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
    MARGEN_PCT      cuánto puede apartarse lo encontrado de lo esperado, en %
    HORA_CORTE      opcional, HH:MM de Uruguay; como mucho 05:00, que es el valor por defecto

Modos:

* **informe** no escribe: la sesión queda en sólo lectura en PostgreSQL. Tampoco toma el candado
  ni bloquea filas. Para que sea de sólo lectura desde que arranca Odoo, y no desde que empieza el
  script: PGOPTIONS='-c default_transaction_read_only=on'.
* **prueba** ejecuta cada tanda de verdad y la deshace.
* **commit** guarda tanda por tanda, muestra el resultado y termina. No sigue con otra tienda.

Deja en CARPETA: `_plan.csv` con todas las líneas y lo decidido, antes de escribir; `_revisar.csv`
con las que tiene que mirar una persona, y en prueba y commit `_resultado.csv`, que dice qué se
guardó, qué se deshizo y a qué no se llegó. Con ése se vuelve atrás.

Si en la Salida de la tienda hay stock libre de ese producto, la línea que se cancelaría o se
bajaría no se toca y queda con «REVISAR» (decisión de Daryl, 28-12-2026). Cuentan sólo los
positivos: un negativo en otro registro no tapa mercadería que sí está. No es una opción, para que
commit no corra por error con otra regla.

El filtro está entero en `SQL_LINEAS`; los tres modos deciden con esa consulta antes de escribir.
`limpiar_salidas_tienda_conteo.sql` es la misma consulta, sumada, para sacar los esperados.

Nunca valida operaciones, no llama a WIS y no toca preparos.
"""
import csv
import math
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime

import psycopg2
import pytz

from odoo.tools import mute_logger

EPS = 0.0001
TANDA = 200                         # líneas de salida por transacción
CANDADO = 3874001                   # el de forum_recepcion_tienda (cron 86): CANDADO_AUTOCONFIRMAR
ZONA = 'America/Montevideo'
HORA_DESDE = '22:30'
HORA_TOPE = '05:00'
TIPOS = {2: 'OUT', 313: 'OUTCROSS'}  # id: código de secuencia que se espera
MODOS = ('informe', 'prueba', 'commit')
CHOQUES = (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable,
           psycopg2.errors.DeadlockDetected)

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
  SELECT lin.*, COALESCE(ori.abierta_b, 0) AS abierta_b, des.recepcion_id,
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
           WHEN COALESCE(stk.libre, 0) > 0.0001 THEN 'REVISAR stock libre en la Salida: ' || gru.grupo
           WHEN COALESCE(des.destinos, 0) <> 1 THEN 'REVISAR sin una sola recepción: ' || gru.grupo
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
  SELECT dec.*,
         CASE WHEN dec.motivo IN ('sin origen vivo', 'preparo en 0') THEN 0
              WHEN dec.motivo = 'recorte' THEN dec.cubierta
              ELSE dec.pedida END AS queda
    FROM dec
)
"""
SQL_LINEAS_DETALLE = SQL_LINEAS + """
SELECT fin.*, fin.pedida_b - fin.queda / fin.factor AS baja_b FROM fin ORDER BY fin.id
"""

COLUMNAS = [
    'momento', 'resultado', 'tanda', 'paso', 'accion', 'motivo', 'move_id', 'picking_id',
    'operacion', 'tipo_id', 'estado_operacion_antes', 'producto_id', 'producto_codigo', 'uom_id', 'cantidad_antes',
    'cantidad_despues', 'reservada_antes', 'unidades_que_bajan', 'estado_antes', 'estado_despues',
    'ubicacion_origen_id', 'ubicacion_destino_id', 'grupo_id', 'regla_id', 'metodo_antes',
    'propagate_cancel_antes', 'tienda', 'stock_libre_salida', 'stock_neto_salida', 'origenes', 'destinos', 'detalle',
]


class Freno(Exception):
    """Una condición de seguridad no se cumple: no se sigue."""


class Limpieza:

    def __init__(self, env, parametros):
        contexto = dict(env.context, skip_wms_integration=True, skip_sms=True,
                        tracking_disable=True, mail_notrack=True, reorden_diferir_siempre=True)
        self.env = env(user=1, su=True, context=contexto)
        self.cr = env.cr
        self.parametros = parametros
        self.resumen = defaultdict(lambda: [0, 0.0])
        self.guardadas = [0, 0.0]
        self.archivos = []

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
        if crudo and not crudo.isdigit():
            raise Freno(f'SUCURSAL tiene que ser un solo id: {crudo!r}')
        self.sucursal = int(crudo or 0)
        if self.modo != 'informe' and not self.sucursal:
            raise Freno(f'{self.modo} exige una SUCURSAL')
        self.carpeta = self.parametros.get('CARPETA') or '/tmp'
        if self.modo != 'commit':
            return
        self.limite = self._numero('LIMITE_U')
        self.esperado_lineas = self._numero('ESPERADO_LINEAS')
        self.esperado_u = self._numero('ESPERADO_U')
        self.margen = self._numero('MARGEN_PCT')
        self.hora_corte = self.parametros.get('HORA_CORTE') or HORA_TOPE
        if not 0 < self._minutos(self.hora_corte) <= self._minutos(HORA_TOPE):
            raise Freno(f'HORA_CORTE tiene que estar entre {HORA_DESDE} y {HORA_TOPE}')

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
        self._nueva_transaccion()       # con la transacción abortada no se puede ni soltar
        self.cr.execute('SELECT pg_advisory_unlock(%s)', [CANDADO])
        if not self.cr.fetchone()[0]:
            print('>> OJO: el candado ya no era de esta sesión')
        self.cr.rollback()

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

    def candado_ocupado(self):
        return bool(self._consultar("""
            SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND classid = 0 AND objid = %s
               AND objsubid = 1 AND granted
               AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
             LIMIT 1""", [CANDADO]))

    def controlar_estado(self):
        avisos, automaticas = self.avisos_pendientes(), self.reglas_automaticas()
        print(f'>> avisos de WIS sin terminar: {avisos} · reglas automáticas activas: {automaticas}')
        if self.modo == 'informe':
            if self.candado_ocupado():
                print('>> OJO: el candado del cron 86 está tomado ahora')
            return
        if avisos:
            raise Freno(f'hay {avisos} avisos de WIS pendientes o en proceso')
        if automaticas:
            if self.modo == 'commit':
                raise Freno(f'hay {automaticas} reglas de reabastecimiento automáticas activas')
            print('>> OJO: con reglas automáticas, commit no escribe')

    def controlar_conteos(self, lineas, unidades):
        for nombre, esperado, encontrado in (('líneas', self.esperado_lineas, lineas),
                                             ('unidades', self.esperado_u, unidades)):
            print(f'>> {nombre}: esperadas {esperado:g}, encontradas {encontrado:g}')
            if abs(encontrado - esperado) > esperado * self.margen / 100 + EPS:
                raise Freno(f'{nombre}: se esperaban {esperado:g} y se encontraron {encontrado:g}; '
                            f'el margen es {self.margen:g} %')
        if unidades > self.limite + EPS:
            raise Freno(f'la tienda baja {unidades:g} u. y el tope es {self.limite:g}')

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
            rec.update(salidas=[], enviada_b=0.0, recibida_b=0.0)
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
        # Lo ya recibido de esos envíos, aunque haya sido en otra recepción (un saldo).
        for f in self._consultar("""
                SELECT x.rec_id, sum(COALESCE(d.quantity, 0) / u.factor * up.factor)::float8 AS recibida_b
                  FROM (SELECT DISTINCT r.move_dest_id AS rec_id, r2.move_dest_id AS id
                          FROM stock_move_move_rel r
                          JOIN stock_move o ON o.id = r.move_orig_id AND o.state = 'done'
                          JOIN stock_move_move_rel r2 ON r2.move_orig_id = o.id
                         WHERE r.move_dest_id = ANY(%s)) x
                  JOIN stock_move d ON d.id = x.id AND d.state = 'done'
                  JOIN product_product pp ON pp.id = d.product_id
                  JOIN product_template pt ON pt.id = pp.product_tmpl_id
                  JOIN uom_uom u ON u.id = d.product_uom
                  JOIN uom_uom up ON up.id = pt.uom_id
                 GROUP BY x.rec_id""", [ids]):
            recs[f['rec_id']]['recibida_b'] = f['recibida_b']
        return recs

    @staticmethod
    def decidir_recepcion(rec, lineas):
        """Cuánto sigue pidiendo la recepción cuando se bajan `lineas`, en su unidad.

        Nunca menos que lo reservado en Tránsito, ni que lo que todavía puede llegar por todas
        sus salidas: lo que piden las vivas más lo enviado y no recibido. Ante la duda deja de más.
        """
        if rec['estado'] in ('done', 'cancel'):
            return rec['pedida']
        quedan = {l['id']: l['pedida_b'] - l['baja_b'] for l in lineas}
        puede_llegar = sum(quedan.get(s['id'], s['pedida_b']) for s in rec['salidas']
                           if s['estado'] not in ('done', 'cancel'))
        puede_llegar += max(rec['enviada_b'] - rec['recibida_b'], 0.0)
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
            rec.update(paso='recepcion', motivo='por su salida', queda=self.decidir_recepcion(rec, bajan),
                       origenes=[(s['id'], s['estado'], s['pedida_b']) for s in rec['salidas']],
                       destinos=destinos[rec_id], libre_b=None)
            rec['baja_b'] = rec['pedida_b'] - rec['queda'] / rec['factor']
            grupos.append({'salidas': bajan, 'recepcion': rec})
        return lineas, sorted(grupos, key=lambda g: g['salidas'][0]['id'])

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
        ruta = os.path.join(self.carpeta, f'3911_{self.modo}_{salida}_{momento}_{parte}.csv')
        descriptor = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        archivo = os.fdopen(descriptor, 'w', newline='', encoding='utf-8')
        self.archivos.append(ruta)
        escritor = csv.DictWriter(archivo, COLUMNAS)
        escritor.writeheader()
        return archivo, escritor

    def escribir(self, destino, filas, resultado, tanda='', estados=None, detalle=''):
        archivo, escritor = destino
        vinculos = lambda lista: ' '.join(f'{i}:{estado}:{cantidad:g}' for i, estado, cantidad in lista)
        for f in filas:
            escritor.writerow({
                'momento': self.ahora().strftime('%Y-%m-%d %H:%M:%S'), 'resultado': resultado,
                'tanda': tanda, 'paso': f['paso'], 'accion': self.accion(f), 'motivo': f['motivo'],
                'move_id': f['id'], 'picking_id': f['picking_id'], 'operacion': f['operacion'],
                'tipo_id': f['tipo_id'], 'estado_operacion_antes': f['estado_op'],
                'producto_id': f['product_id'], 'producto_codigo': f['codigo'] or '', 'uom_id': f['uom_id'],
                'cantidad_antes': f'{f["pedida"]:g}', 'cantidad_despues': f'{f["queda"]:g}',
                'reservada_antes': f'{f["reservada"]:g}', 'unidades_que_bajan': f'{f["baja_b"]:g}',
                'estado_antes': f['estado'], 'estado_despues': (estados or {}).get(f['id'], ''),
                'ubicacion_origen_id': f['location_id'], 'ubicacion_destino_id': f['location_dest_id'],
                'grupo_id': f['group_id'], 'regla_id': f['rule_id'], 'metodo_antes': f['procure_method'],
                'propagate_cancel_antes': f['propagate_cancel'],
                'tienda': self.tienda,
                'stock_libre_salida': '' if f['libre_b'] is None else f'{f["libre_b"]:g}',
                'stock_neto_salida': '' if f['libre_b'] is None else f'{f["neto_b"]:g}',
                'origenes': vinculos(f['origenes']), 'destinos': vinculos(f['destinos']),
                'detalle': detalle,
            })
        archivo.flush()
        os.fsync(archivo.fileno())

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

    def separar(self, salida, grupos):
        """Bloquea, relee y separa lo que sigue igual que en el plan de lo que no.

        Devuelve (grupos frescos a escribir, [(grupo del plan, por qué se saltea)]).
        """
        movimientos, pickings = self.bloquear(grupos)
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
        pendientes = {k: v for k, v in self.cr.precommit.data.items() if v and str(k).startswith('wis')}
        if pendientes:
            raise Freno(f'quedó un envío a WIS para el final de la transacción: {sorted(pendientes)}')
        despues = self._colas()
        if despues != colas:
            raise Freno(f'quedó algo en cola para salir: {[t for t in colas if colas[t] != despues[t]]}')
        # El registro de envíos se escribe desde otra conexión: desde ésta no se ve.
        with self.env.registry.cursor() as otro:
            otro.execute('SELECT count(*) FROM wis_envio_log WHERE id > %s AND picking_ref = ANY(%s)',
                         [envio, list({f['picking_id'] for f in filas})])
            if otro.fetchone()[0]:
                raise Freno('salió un envío a WIS por una operación de la tanda')
        return {move_id: valores[0] for move_id, valores in movimientos.items() if move_id in propias}

    def hacer_tanda(self, salida, numero, grupos, destino):
        self._nueva_transaccion()
        self.punto('antes_de_bloquear', numero)
        seguir, saltear = self.separar(salida, grupos)
        estados, filas = {}, self._filas(seguir)
        if seguir:
            antes, colas, envio = self._foto(filas), self._colas(), self._ultimo_envio()
            self.punto('antes_de_escribir', numero)
            self.aplicar(seguir)
            self.punto('antes_de_verificar', numero)
            estados = self.verificar(filas, antes, colas, envio, numero)
        lineas = [f for f in filas if f['paso'] == 'salida']
        unidades = sum(f['baja_b'] for f in lineas)
        if self.modo == 'commit':
            if self.guardadas[1] + unidades > self.limite + EPS:
                raise Freno(f'con esta tanda se pasa el tope de {self.limite:g} u.')
            try:
                self.cr.commit()
            except Exception:
                self.escribir(destino, filas, 'SIN CONFIRMAR: mirar en la base', numero, estados)
                for g in grupos:
                    g['escrito'] = True
                raise
            resultado = 'guardado'
        else:
            self._nueva_transaccion()
            resultado = 'ensayado y deshecho'
        self.guardadas[0] += len(lineas)
        self.guardadas[1] += unidades
        self.escribir(destino, filas, resultado, numero, estados)
        for grupo, porque in saltear:
            self.escribir(destino, self._filas([grupo]), f'salteado: {porque}', numero)
            self.resumen[f'salteado: {porque}'][0] += len(grupo['salidas'])
            self.resumen[f'salteado: {porque}'][1] += sum(l['baja_b'] for l in grupo['salidas'])
        for g in grupos:
            g['escrito'] = True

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
        corte, inicio, tanda = '', time.time(), []
        try:
            for numero, tanda in enumerate(tandas, 1):
                if self.modo == 'commit' and not self.en_horario():
                    corte = f'fuera de hora (corte a las {self.hora_corte})'
                    break
                for intento in (1, 2):
                    try:
                        self.hacer_tanda(salida, numero, tanda, destino)
                        break
                    except CHOQUES as error:
                        self._nueva_transaccion()
                        if any(g.get('escrito') for g in tanda):
                            raise
                        if intento == 2:
                            porque = f'choque con otra sesión ({type(error).__name__})'
                            self.escribir(destino, self._filas(tanda), 'deshecho', numero, detalle=porque)
                            self.resumen[f'deshecho: {porque}'][0] += sum(len(g['salidas']) for g in tanda)
                            for g in tanda:
                                g['escrito'] = True
                print(f'>> tanda {numero}/{len(tandas)} · {self.guardadas[0]} líneas, '
                      f'{self.guardadas[1]:g} u. · {time.time() - inicio:.0f} s', flush=True)
        except BaseException as error:  # noqa: BLE001 - también Ctrl-C: se deja escrito dónde quedó
            self._nueva_transaccion()
            corte = str(error) if isinstance(error, Freno) else f'{type(error).__name__}: {error}'
            sin_anotar = [g for g in tanda if not g.get('escrito')]
            self.escribir(destino, self._filas(sin_anotar), 'deshecho', numero, detalle=corte[:300])
            for g in tanda:
                g['escrito'] = True
        faltan = [g for g in grupos if not g.get('escrito')]
        if faltan:
            self.escribir(destino, self._filas(faltan), 'no se llegó', detalle=corte[:300])
            self.resumen['no se llegó'][0] += sum(len(g['salidas']) for g in faltan)
        self.segundos = time.time() - inicio
        return corte

    # ------------------------------------------------ corrida

    def procesar(self, salida):
        inicio = time.time()
        lineas, grupos = self.planificar(salida)
        lectura = time.time() - inicio
        a_tocar = [l for g in grupos for l in g['salidas']]
        tocadas, unidades = len(a_tocar), round(sum(l['baja_b'] for l in a_tocar), 4)
        recs = [g['recepcion'] for g in grupos if self.accion(g['recepcion']) != 'nada']
        self.tienda = self.salidas[salida].replace('POLO/Salida', '').strip() or 'POLO/Salida'
        print(f'\n== {self.salidas[salida]} (ubicación {salida}) · {self.modo} · '
              f'{self.ahora():%d/%m %H:%M} de Uruguay')
        motivos = defaultdict(lambda: [0, 0.0, 0.0])
        for l in lineas:
            m = motivos[(l['baja_b'] <= EPS, l['motivo'])]
            m[0], m[1], m[2] = m[0] + 1, m[1] + l['pedida_b'], m[2] + l['baja_b']
        for (queda, motivo), (n, pedidas, bajan) in sorted(motivos.items()):
            print(f'   {"no se toca" if queda else "SE LIMPIA ":<10} {motivo:<58} {n:>7} líneas '
                  f'{pedidas:>10g} u. pedidas {bajan:>10g} u. bajan')
        revisar = [l for l in lineas if l['motivo'].startswith('REVISAR')]
        libres = [l for l in revisar if l['libre_b'] > EPS]
        print(f'   para revisar a mano: {len(revisar)} líneas, {sum(l["pedida_b"] for l in revisar):g} u. pedidas; '
              f'{len(libres)} con stock libre en la Salida (se miran sólo los positivos), y en '
              f'{sum(1 for l in libres if l["neto_b"] <= EPS)} un negativo lo tapaba')
        nuevas = [l for l in a_tocar if str(l['create_date']) >= '2026-12-24 20:07:00']
        if nuevas:
            print(f'   de las que se limpian, {len(nuevas)} salidas se crearon después del 24/12 17:07')
        print(f'   recepciones a cambiar: {len(recs)}, {sum(r["baja_b"] for r in recs):g} u.')
        print(f'   lectura: {lectura:.1f} s')
        print(f'   ESPERADO_LINEAS={tocadas} ESPERADO_U={unidades:g} LIMITE_U={unidades:g}')
        self.plan = {'lineas': lineas, 'grupos': grupos, 'n': tocadas, 'u': unidades}

        if self.modo == 'commit':
            self.controlar_conteos(tocadas, unidades)
        planes = self.abrir_csv(salida, 'plan')
        with planes[0]:
            self.escribir(planes, self._filas(grupos),
                          'sin escribir' if self.modo == 'informe' else 'plan, antes de escribir')
            self.escribir(planes, [l for l in lineas if l['baja_b'] <= EPS], 'no se toca')
        if revisar:
            aparte = self.abrir_csv(salida, 'revisar')
            with aparte[0]:
                self.escribir(aparte, revisar, 'no se toca')
        if self.modo == 'informe':
            return ''

        self.resumen.clear()
        self.guardadas = [0, 0.0]
        resultados = self.abrir_csv(salida, 'resultado')
        with resultados[0]:
            corte = self.recorrer(salida, grupos, resultados)
        self._nueva_transaccion()
        verbo = 'guardadas' if self.modo == 'commit' else 'ensayadas y deshechas'
        print(f'\n== Resultado: {self.guardadas[0]} líneas {verbo}, {self.guardadas[1]:g} u.')
        for motivo, (n, u) in sorted(self.resumen.items()):
            print(f'   {motivo}: {n} líneas' + (f', {u:g} u.' if u else ''))
        if self.guardadas[0]:
            print(f'   {self.segundos:.1f} s · {1000 * self.segundos / self.guardadas[0]:.0f} ms por línea de '
                  f'salida · {60 * self.guardadas[0] / max(self.segundos, 0.001):.0f} líneas por minuto')
        if self.modo == 'commit':
            _lineas, quedan = self.planificar(salida)
            n = sum(len(g['salidas']) for g in quedan)
            print(f'   quedan por limpiar ahora: {n} líneas' + (' (repetir con conteos nuevos)' if n else ''))
            automaticas = self.reglas_automaticas()
            if automaticas:
                print(f'   OJO: aparecieron {automaticas} reglas automáticas durante la corrida')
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
                corte = self.procesar(self.sucursal)
            finally:
                self.soltar_candado()
        print('\n   CSV: ' + '\n        '.join(self.archivos))
        if corte:
            raise Freno(f'se cortó: {corte}. Lo ya guardado y lo que faltó está en el CSV de resultado')


if not globals().get('LIMPIEZA_SIN_CORRER'):
    try:
        Limpieza(env, os.environ).correr()  # noqa: F821 - `env` lo da odoo-bin shell
    except Freno as freno:
        print(f'>> FRENO: {freno}', flush=True)
        sys.exit(2)
