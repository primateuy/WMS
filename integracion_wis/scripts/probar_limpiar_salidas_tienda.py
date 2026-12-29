# -*- coding: utf-8 -*-
"""Pruebas de limpiar_salidas_tienda.py y volver_salidas_tienda.py (tarea 3911).

Escribe y confirma: se niega a correr en una base que no empiece con «bots_», con WIS activo o
apuntando a una dirección real, con crones activos o con correo saliente activo.

    SCRIPTS=<carpeta de este archivo> PASO=casos  odoo-bin shell -c ... -d bots_... --no-http < este

PASO (uno, o varios separados por comas):
    casos      cada regla, con propagate_cancel en falso y en verdadero; informe, prueba, commit y
               otra vez commit
    frenos     candado, reglas, avisos, colas, tope, horario, parámetros, errores y otra sesión
    volumen    una tienda de unas 2.900 líneas y otra más chica, generadas con las rutas reales
    cortes     Ctrl-C, señales y disco lleno, antes y después de guardar: el CSV contra la base
    vuelta     ida y vuelta de una tienda, frenos y cambios de otra persona en el medio
    medio      la vuelta con el cron 86, una recepción a mano o varias limpiezas en el medio, y con la
               operación original abierta, cancelada o hecha, cargada de datos fiscales y de WIS
    retomar    limpiezas que mueren sin cerrar su CSV y se retoman, y la vuelta con todos los CSV. PARTES
               corre sólo algunas
    muestra    carga la muestra real de CARPETA_MUESTRA, compara id por id con lo esperado, y hace
               la ida y vuelta completa. PROPAGA=si la corre con propagate_cancel en verdadero.
               MEDIO=tres hace la limpieza en tres corridas; MEDIO=muertas, igual, con las dos primeras muertas
               de golpe; MEDIO=cron corre el cron 86 antes de volver

Deja en CARPETA/conteos.csv una fila por cada limpieza guardada y por cada vuelta: guardado, repuesto y no
repuesto, con los motivos.

Las anulaciones de WIS entran por `wis.notificacion`, el mismo camino de producción. La hora de
commit se simula en la clase, sin tocar la de la máquina.
"""
import contextlib
import csv
import errno
import glob
import io
import itertools
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta

import psycopg2
import pytz

from odoo.tools import config, mute_logger

SCRIPTS = os.environ['SCRIPTS']
CARPETA = os.environ.get('CARPETA') or '/tmp'
ns = {'env': env, 'LIMPIEZA_SIN_CORRER': True}  # noqa: F821 - `env` lo da odoo-bin shell
exec(compile(open(os.path.join(SCRIPTS, 'limpiar_salidas_tienda.py')).read(),
             'limpiar_salidas_tienda.py', 'exec'), ns)
Limpieza, Freno, EPS = ns['Limpieza'], ns['Freno'], ns['EPS']
vns = {'env': env, 'VUELTA_SIN_CORRER': True}  # noqa: F821
exec(compile(open(os.path.join(SCRIPTS, 'volver_salidas_tienda.py')).read(),
             'volver_salidas_tienda.py', 'exec'), vns)
Vuelta, FrenoVuelta = vns['Vuelta'], vns['Freno']

cr = env.cr  # noqa: F821
cr.execute("""
    SELECT current_database(),
           (SELECT count(*) FROM integracion_wis_integracion_wis
             WHERE comunicacion_activa OR "apiLink" NOT LIKE '%%.invalid%%'),
           (SELECT count(*) FROM ir_cron WHERE active),
           (SELECT count(*) FROM ir_mail_server WHERE active)""")
base, wis_vivo, crones, correos = cr.fetchone()
if not base.startswith('bots_') or wis_vivo or crones or correos:
    raise SystemExit(f'No corre en esta base: {base}, WIS {wis_vivo}, crones {crones}, correo {correos}')

su = env(user=1, su=True, context=dict(  # noqa: F821
    env.context, skip_wms_integration=True, skip_sms=True, tracking_disable=True,  # noqa: F821
    mail_notrack=True, reorden_diferir_siempre=True))
Move, Picking, Quant = su['stock.move'], su['stock.picking'], su['stock.quant']
VIEJA, NUEVA = '2026-12-10 12:00:00', '2026-12-27 12:00:00'
EXISTENCIAS, ENTRADA = 8, 9
FALLAS = []
INICIO = time.time()


def anotar(bien, texto):
    print(f'   {"ok   " if bien else "FALLA"} {texto}', flush=True)
    if not bien:
        FALLAS.append(texto)


class Tienda:
    """Una tienda de la base: su Salida, su Tránsito, su Existencias y su tipo de recepción."""

    def __init__(self, salida):
        cr.execute("""
            SELECT l.complete_name, o.location_dest_id, r.location_dest_id, r.picking_type_id, o.route_id
              FROM stock_location l
              JOIN stock_rule o ON o.location_src_id = l.id AND o.action = 'pull' AND o.picking_type_id = 2
              JOIN stock_rule r ON r.route_id = o.route_id AND r.location_src_id = o.location_dest_id
                               AND r.action = 'pull'
             WHERE l.id = %s LIMIT 1""", [salida])
        self.salida = salida
        self.nombre, self.transito, self.existencias, self.tipo_recepcion, self.ruta = cr.fetchone()


# ---------------------------------------------------------------- armado

cr.execute("""
    SELECT p.id FROM product_product p JOIN product_template t ON t.id = p.product_tmpl_id
     WHERE p.active AND t.active AND t.type = 'product' AND t.uom_id = 1 AND t.tracking = 'none'
       AND COALESCE(p.codigo_unico, '') <> ''
       AND NOT EXISTS (SELECT 1 FROM mrp_bom b WHERE b.product_tmpl_id = t.id)
       AND NOT EXISTS (SELECT 1 FROM stock_move m WHERE m.product_id = p.id
                          AND m.state NOT IN ('done', 'cancel'))
       AND NOT EXISTS (SELECT 1 FROM stock_quant q JOIN stock_location l ON l.id = q.location_id
                        WHERE q.product_id = p.id AND (l.usage = 'transit' OR l.complete_name LIKE 'POLO/%%'))
     ORDER BY p.id""")
PRODUCTOS = [f[0] for f in cr.fetchall()]
NECESARIOS = {'volumen': 1700, 'muestra': 2200}      # el resto usa unos cientos
if 'morir' not in os.environ['PASO'] and len(PRODUCTOS) < NECESARIOS.get(os.environ['PASO'], 900):
    # Se acaban si se repite muchas veces en la misma base: cada caso usa productos sin historia.
    nuevos_ = su['product.product'].with_context(_avoid_wms=True).create([
        {'name': f'ARMADO 3911 {i}', 'type': 'product'} for i in range(2500)])
    for producto_ in nuevos_:
        producto_.with_context(_avoid_wms=True).codigo_unico = f'PRD-ARM-{producto_.id}'
    su.flush_all()
    cr.commit()
    PRODUCTOS += nuevos_.ids
if 'morir' not in os.environ['PASO']:           # lo que dejó abierto otra corrida de estas pruebas
    cr.execute('''
        WITH m AS (UPDATE stock_move SET state = 'cancel', quantity = 0
                    WHERE name = 'armado 3911' AND state NOT IN ('done', 'cancel') RETURNING id, picking_id),
             l AS (DELETE FROM stock_move_line WHERE move_id IN (SELECT id FROM m))
        UPDATE stock_picking p SET state = 'cancel' FROM m WHERE p.id = m.picking_id AND p.state NOT IN ('done', 'cancel')
           AND NOT EXISTS (SELECT 1 FROM stock_move x WHERE x.picking_id = p.id AND x.name <> 'armado 3911'
                              AND x.state NOT IN ('done', 'cancel'))''')
    cr.commit()
    su.invalidate_all(flush=False)
_siguiente = iter(PRODUCTOS)


def producto():
    return su['product.product'].browse(next(_siguiente))


def operacion(tipo, origen, destino):
    return Picking.create({'picking_type_id': tipo, 'location_id': origen, 'location_dest_id': destino})


def linea(operacion_, prod, cantidad, destinos=None, propaga=False, uom=1, confirmar=True):
    move = Move.create({
        'name': 'armado 3911', 'product_id': prod.id, 'product_uom_qty': cantidad, 'product_uom': uom,
        'picking_id': operacion_.id, 'picking_type_id': operacion_.picking_type_id.id,
        'location_id': operacion_.location_id.id, 'location_dest_id': operacion_.location_dest_id.id,
        'propagate_cancel': propaga, 'procure_method': 'make_to_stock',
        'move_dest_ids': [(4, d.id) for d in (destinos or [])]})
    if confirmar:
        move._action_confirm(merge=False)
    return move


def stock(prod, ubicacion, cantidad, paquete=False):
    Quant._update_available_quantity(prod, su['stock.location'].browse(ubicacion), cantidad,
                                     package_id=paquete or None)


def hacer(move, cantidad):
    """Da por hecha esa cantidad, a nivel movimiento: sin e-Remito ni pantallas."""
    stock(move.product_id, move.location_id.id, cantidad)
    move._action_assign()
    if move.quantity != cantidad:
        move.quantity = cantidad
    move.picked = True
    move._action_done()


def fechar(moves, fecha):
    su.flush_all()
    # Como en producción: la salida, con el código de su preparo y sin integrar; la recepción, sin enviar.
    cr.execute("""UPDATE stock_picking SET wms_estado = 'no_integrado', codigo_unico = COALESCE(codigo_unico, 'W-P-' || id)
                   WHERE id = ANY(%s) AND picking_type_id IN (2, 313)""", [moves.picking_id.ids])
    cr.execute('UPDATE stock_move SET create_date = %s WHERE id = ANY(%s)', [fecha, moves.ids])
    cr.execute('UPDATE stock_picking SET create_date = %s WHERE id = ANY(%s)', [fecha, moves.picking_id.ids])
    su.invalidate_all()


def en_wis(picking):
    picking.write({'wms_estado': 'enviado', 'codigo_unico': f'W-P-{picking.id}'})


# Un armado que se cortó puede dejar un aviso a medias, y eso frena la limpieza.
cr.execute("DELETE FROM wis_notificacion WHERE payload LIKE '%%armado 3911%%' AND estado IN ('pendiente', 'procesando')")
cr.execute('SELECT COALESCE(max(numero_interfaz), 0) + 1 FROM wis_notificacion')
_numero = iter(range(cr.fetchone()[0], 2 ** 31))
cr.commit()


def anular(picking, cantidades=None):
    """Aviso de WIS: sin cantidades es total; con {producto: cantidad}, parcial."""
    detalles = [{'Producto': p.codigo_unico, 'CantidadAnulada': c, 'Motivo': 'armado 3911'}
                for p, c in (cantidades or {}).items()]
    Notificacion = su['wis.notificacion']
    aviso, _nuevo = Notificacion._registrar('pedidosAnulados', next(_numero), {'pedidosAnulados': {
        'pedidosAnulados': [{'Pedido': picking.codigo_unico, 'Detalles': detalles}]}})
    aviso._procesar(time.time() + 600)
    return aviso.estado


# ---------------------------------------------------------------- correr y comparar

class Simulada:
    hora = '23:45'
    al_llegar = None

    def ahora(self):
        horas, minutos = map(int, self.hora.split(':'))
        return pytz.timezone('America/Montevideo').localize(datetime(2026, 12, 28, horas, minutos))

    def punto(self, nombre, tanda):
        if self.al_llegar:
            self.al_llegar(self, nombre, tanda)


class Corrida(Simulada, Limpieza):
    pass


class CorridaVuelta(Simulada, Vuelta):
    pass


def tandas_de(n):
    ns['TANDA'] = vns['_limpieza']['TANDA'] = n


def correr(modo, salida, al_llegar=None, hora=None, clase=None, **extra):
    """Devuelve (corrida, freno). Los CSV llevan la hora simulada: se separan por carpeta."""
    carpeta = os.path.join(CARPETA, f'corrida_{time.time_ns()}')
    os.makedirs(carpeta)
    parametros = {'MODO': modo, 'SUCURSAL': str(salida), 'CARPETA': carpeta}
    if modo == 'commit' and clase:
        informe, freno = correr('informe', salida, clase=clase, RESULTADO=extra.get('RESULTADO'))
        plan = {'n': 0, 'u': 0, 'no': (0, 0)} if freno else informe.plan
        parametros.update(LIMITE_U=str(plan['u'] or 1), ESPERADO_LINEAS=str(plan['n']), ESPERADO_U=str(plan['u']),
                          MARGEN_PCT='0', CONFIRMAR=f'VOLVER-{salida}', ACEPTAR_SIN_REPONER=str(plan['no'][0] + plan.get('sin', (0,))[0]))
    elif modo == 'commit':
        parametros.update(LIMITE_U='1000000', ESPERADO_LINEAS='0', ESPERADO_U='0', MARGEN_PCT='0')
        if 'ESPERADO_LINEAS' not in extra:
            # Los esperados salen de la consulta suelta, como se haría en producción.
            n, u = conteo_sql(salida)
            parametros.update(ESPERADO_LINEAS=str(n), ESPERADO_U=str(u))
    parametros.update({k: str(v) for k, v in extra.items() if v is not None})
    for k, v in extra.items():
        if v is None:
            parametros.pop(k, None)
    corrida, freno = (clase or Corrida)(env, parametros), None  # noqa: F821
    consultas = cr.sql_log_count
    corrida.al_llegar, corrida.hora, corrida.falta, corrida.codigo = al_llegar, hora or corrida.hora, '', 0
    try:
        corrida.correr()
    except (Freno, FrenoVuelta) as error:
        freno, corrida.codigo = str(error), error.codigo
        if error.codigo == 4:               # terminó bien, y avisa que algo quedó sin reponer
            freno, corrida.falta = None, freno
    corrida.carpeta_csv, corrida.consultas = carpeta, cr.sql_log_count - consultas
    if modo == 'commit' and not clase and corrida.guardadas[0]:
        todo_se_repone(corrida, salida)
    if modo == 'commit' and hasattr(corrida, 'plan'):
        anotar_conteos(corrida, salida, bool(clase), freno)
    return corrida, freno


def anotar_conteos(corrida, salida, vuelta, freno):
    """Una fila por corrida, para repasar que las cuentas cierran."""
    ruta, plan = os.path.join(CARPETA, 'conteos.csv'), corrida.plan
    nueva = not os.path.exists(ruta)
    with open(ruta, 'a', encoding='utf-8', newline='') as archivo:
        escribir = csv.writer(archivo).writerow
        if nueva:
            escribir(['cuándo', 'base', 'paso', 'salida', 'qué', 'corrida', 'de la limpieza', 'guardado por la limpieza (líneas)',
                      'guardado (u.)', 'repuesto ahora', 'repuesto (u.)', 'ya estaba', 'no se puede', 'no se puede (u.)',
                      'cierra', 'motivos', 'freno', 'cortado o salteado', 'sin explicación (aparte)'])
        momento = [time.strftime('%d/%m %H:%M:%S'), base, ETIQUETA or os.environ['PASO'], salida]
        if vuelta:
            fila = plan['guardado'], (corrida.guardadas[0], round(corrida.guardadas[1], 4)), plan['ya'], plan['no']
            falta = plan['n'] - corrida.guardadas[0]        # frenó, se cortó o cambió mientras corría
            cierra = fila[0][0] == fila[1][0] + fila[2][0] + fila[3][0] + falta
            escribir(momento + ['vuelta', corrida.corrida, corrida.origen, *fila[0], *fila[1], fila[2][0], *fila[3],
                                'sí' if cierra else 'NO', json.dumps(plan['motivos'], ensure_ascii=False),
                                freno or ' '.join(corrida.resumen), falta, plan.get('sin', (0,))[0]])
        else:
            escribir(momento + ['limpieza', corrida.corrida, '', corrida.guardadas[0], round(corrida.guardadas[1], 4)]
                     + [''] * 7 + [freno or ''])


REPONIBLES = [0, 0]
ETIQUETA = os.environ.get('ETIQUETA') or ''


def todo_se_repone(limpieza, salida):
    """Después de CADA limpieza guardada: el informe de la vuelta tiene que poder reponer el 100 %."""
    carpeta = os.path.join(limpieza.carpeta_csv, 'se_repone')
    os.makedirs(carpeta)
    corrida = CorridaVuelta(env, {'SUCURSAL': str(salida), 'CARPETA': carpeta,  # noqa: F821
                                  'RESULTADO': ruta_resultado(limpieza)})
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            corrida.correr()
    except FrenoVuelta as error:
        return anotar(False, f'la limpieza guardó {limpieza.guardadas} y la vuelta frena: {error}')
    REPONIBLES[0] += 1
    REPONIBLES[1] += limpieza.guardadas[0]
    if (corrida.plan['n'], round(corrida.plan['u'], 4)) != (limpieza.guardadas[0], round(limpieza.guardadas[1], 4)):
        anotar(False, f'la limpieza guardó {limpieza.guardadas} y la vuelta sólo puede reponer {corrida.plan["n"]} líneas: '
               f'{[(g["clave"], p) for g, p in corrida.plan["quedan"]][:3]}')
    return None


def conteo_por_motivo(salida):
    texto = open(os.path.join(SCRIPTS, 'limpiar_salidas_tienda_conteo.sql')).read()
    assert texto.count('l.id = 0 ') == 1
    cr.rollback()               # con datos frescos
    cr.execute(texto.replace('l.id = 0 ', f'l.id = {int(salida)} ').replace('%', '%%'), [])
    filas = cr.dictfetchall()
    cr.rollback()
    return {(f['se_limpia'], f['motivo']): (f['lineas'], round(f['u_pedidas'], 4), round(f['u_bajan'], 4))
            for f in filas}


def conteo_sql(salida):
    filas = [v for (se_limpia, _m), v in conteo_por_motivo(salida).items() if se_limpia]
    return sum(f[0] for f in filas), sum(f[2] for f in filas)


def plan_por_motivo(corrida):
    resumen = defaultdict(lambda: [0, 0.0, 0.0])
    for l in corrida.plan['lineas']:
        motivo = l['motivo'].replace('recorte menor que una unidad de la línea', 'recorte')
        baja = l['baja_b'] + l.get('apartada_b', 0)     # la consulta no ve las apartadas
        r = resumen[baja > EPS, motivo.replace('REVISAR no se sabe cuánto le falta recibir: ', '')]
        r[0], r[1], r[2] = r[0] + 1, r[1] + l['pedida_b'], r[2] + baja
    return {k: (v[0], round(v[1], 4), round(v[2], 4)) for k, v in resumen.items()}


def leer_csv(corrida, parte):
    rutas = glob.glob(os.path.join(corrida.carpeta_csv, f'*_{parte}.csv'))
    with open(rutas[0], encoding='utf-8') as archivo:
        return [f for f in csv.DictReader(archivo)
                if f['paso'] in ('salida', 'recepcion') and f['resultado'] != 'por guardar']


def ruta_resultado(corrida):
    if getattr(corrida, 'ruta_junta', None):        # copiada a una carpeta con las de otras corridas
        return corrida.ruta_junta
    return glob.glob(os.path.join(corrida.carpeta_csv, '*_resultado.csv'))[0]


def decisiones(corrida, parte='plan'):
    return {(f['move_id'], f['accion'], f['motivo'], f['cantidad_antes'], f['cantidad_despues'])
            for f in leer_csv(corrida, parte) if f['accion'] != 'nada'}


def huella():
    """Resumen de todo lo que el script podría tocar, incluidas las fechas de modificación."""
    cr.rollback()               # con datos frescos
    salida = {}
    for nombre, sql in {
        'movimientos': """SELECT md5(string_agg(concat_ws('|', id, state, product_uom_qty, quantity,
                          procure_method, propagate_cancel, write_date), ',' ORDER BY id)) FROM stock_move
                          WHERE picking_id IS NOT NULL""",
        'vinculos': """SELECT md5(string_agg(concat_ws('|', move_orig_id, move_dest_id), ','
                       ORDER BY move_orig_id, move_dest_id)) FROM stock_move_move_rel""",
        'operaciones': """SELECT md5(string_agg(concat_ws('|', id, state, wms_estado, write_date), ','
                          ORDER BY id)) FROM stock_picking""",
        'stock': "SELECT md5(string_agg(concat_ws('|', id, quantity, reserved_quantity), ',' ORDER BY id)) "
                 "FROM stock_quant",
        'reglas': "SELECT concat(count(*), '|', sum(qty_to_order), '|', max(write_date)) FROM "
                  "stock_warehouse_orderpoint",
        'resto': """SELECT concat_ws('|', (SELECT count(*) FROM mail_message), (SELECT count(*) FROM mail_mail),
                    (SELECT count(*) FROM sms_sms), (SELECT count(*) FROM reorden_recalculo_pendiente),
                    (SELECT count(*) FROM wis_picking_cola), (SELECT count(*) FROM wis_sync_queue),
                    (SELECT count(*) FROM wis_envio_log), (SELECT count(*) FROM ir_cron_trigger))""",
    }.items():
        cr.execute(sql)
        salida[nombre] = cr.fetchone()[0]
    cr.rollback()
    return salida


def candados():
    cr.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = 3874001 "
               "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())")
    n = cr.fetchone()[0]
    cr.rollback()
    return n


def otra_sesion(sql, args=None):
    """Un cambio confirmado desde otra conexión, como el de otra persona."""
    with env.registry.cursor() as otro:  # noqa: F821
        otro.execute(sql, args)


def como_otro_usuario(funcion):
    """Lo mismo, por el ORM: `funcion` recibe un entorno en otra conexión."""
    with env.registry.cursor() as otro:  # noqa: F821
        funcion(su(cr=otro))


def estado(move):
    su.invalidate_all()
    return 'cancel' if move.state == 'cancel' else move.product_uom_qty


# ---------------------------------------------------------------- PASO=casos

def armar_casos(t, propaga):
    """Una fila por caso: (nombre, {movimiento: lo que tiene que quedar}, motivo de cada salida)."""
    casos = []
    marca = 'propagate' if propaga else 'sin propagate'

    def caso(nombre, esperado, *motivos):
        casos.append((f'{nombre} ({marca})', esperado, motivos))

    def salida(prod, cantidad, rec=None, tipo=2, uom=1):
        if rec is None:
            rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, cantidad, uom=uom)
        out = linea(operacion(tipo, t.salida, t.transito), prod, cantidad, [rec], propaga, uom=uom)
        fechar(out | rec, VIEJA)
        return out, rec

    def preparo(prod, cantidad, out, fecha=VIEJA, tipo=3):
        pick = linea(operacion(tipo, EXISTENCIAS if tipo == 3 else ENTRADA, t.salida), prod, cantidad, [out])
        en_wis(pick.picking_id)
        fechar(pick, fecha)
        return pick

    def preparo_en_cero(prod, cantidad, out, tipo=3):
        """El aviso baja la línea a 0 y la operación sigue viva por otra línea, como el 24/12."""
        pick = preparo(prod, cantidad, out, tipo=tipo)
        linea(pick.picking_id, producto(), 1)
        anular(pick.picking_id, {prod: cantidad})
        assert pick.state != 'cancel' and pick.product_uom_qty == 0
        return pick

    # 1. Sin origen vivo, y las cuatro formas de tener stock en la Salida, en los tres
    # grupos a los que se les aplica la misma regla
    def con_stock(como):
        prod = producto()
        if como == 'positivo libre':
            stock(prod, t.salida, 5)
        elif como == 'positivo todo reservado':
            stock(prod, t.salida, 5)
            otra, _rec = salida(prod, 5)
            otra._action_assign()
            assert otra.quantity == 5
        elif como == 'positivo tapado por un negativo':
            stock(prod, t.salida, 5)
            stock(prod, t.salida, -8, su['stock.quant.package'].create({'name': f'ARMADO-{prod.id}'}))
        elif como == 'sólo negativo':
            stock(prod, t.salida, -8)
        return prod

    for como, revisar in (('sin stock', False), ('positivo libre', True), ('positivo todo reservado', False),
                          ('positivo tapado por un negativo', True), ('sólo negativo', False)):
        prod = con_stock(como)
        out, rec = salida(prod, 10)
        caso(f'1 sin origen, {como}', {out: 10, rec: 10} if revisar else {out: 'cancel', rec: 'cancel'},
             'REVISAR stock libre en la Salida: sin origen vivo' if revisar else 'sin origen vivo')
        prod = con_stock(como)
        out, rec = salida(prod, 10)
        preparo_en_cero(prod, 10, out)
        caso(f'1 origen abierto en 0, {como}', {out: 10, rec: 10} if revisar else {out: 'cancel', rec: 'cancel'},
             'REVISAR stock libre en la Salida: preparo en 0' if revisar else 'preparo en 0')
        prod = con_stock(como)
        out, rec = salida(prod, 10)
        anular(preparo(prod, 10, out).picking_id, {prod: 6})
        caso(f'3 exceso: el origen pide 4, {como}', {out: 10, rec: 10} if revisar else {out: 4, rec: 4},
             'REVISAR stock libre en la Salida: recorte' if revisar else 'recorte')

    # 2. Todos los orígenes cancelados: el core sólo corta el vínculo del último
    for libre in (False, True):
        prod = producto()
        out, rec = salida(prod, 10)
        uno, dos = preparo(prod, 6, out), preparo(prod, 4, out)
        anular(uno.picking_id)
        anular(dos.picking_id)
        if libre:
            stock(prod, t.salida, 3)
        caso('2 todos los orígenes cancelados' + (', con stock libre' if libre else ''),
             {out: 10, rec: 10} if libre else {out: 'cancel', rec: 'cancel'},
             'REVISAR stock libre en la Salida: sin origen vivo' if libre else 'sin origen vivo')

    # 3. Exceso (el de reposición está arriba, con las cinco formas de stock)
    prod = producto()
    out, rec = salida(prod, 10, tipo=313)
    anular(preparo(prod, 10, out, tipo=402).picking_id, {prod: 7})
    caso('3 exceso en crossdock', {out: 3, rec: 3}, 'recorte')

    # 4. Con algo hecho en el origen
    prod = producto()
    out, rec = salida(prod, 10)
    hecho, resto = preparo(prod, 3, out), preparo(prod, 7, out)
    hacer(hecho, 3)
    out._do_unreserve()
    anular(resto.picking_id)
    caso('4 origen con algo hecho', {out: 10, rec: 10}, 'origen con algo hecho')

    # 5. Con venta
    for en_operacion in (True, False):
        out, rec = salida(producto(), 10)
        su.flush_all()
        cr.execute('SELECT (SELECT min(id) FROM sale_order), (SELECT min(id) FROM sale_order_line)')
        venta, linea_venta = cr.fetchone()
        if en_operacion:                    # la venta de la operación sale del grupo de abastecimiento
            out.group_id = su['procurement.group'].create({'name': 'ARMADO venta', 'sale_id': venta})
            assert out.picking_id.sale_id.id == venta
        else:
            out.sale_line_id = linea_venta
        caso(f'5 con venta en la {"operación" if en_operacion else "línea"}', {out: 10, rec: 10}, 'fuera del filtro: con venta')

    # 6. Pedido nuevo
    prod = producto()
    out, rec = salida(prod, 10)
    pick = preparo(prod, 10, out, NUEVA)
    anular(pick.picking_id, {prod: 6})
    caso('6 pedido nuevo', {out: 10, rec: 10, pick: 4}, 'pedido nuevo')

    # 6 bis. Salidas nuevas sin preparo, con el preparo cancelado o recortado: no se tocan
    def nueva(out, que):
        su.flush_all()
        if que != 'la línea':
            cr.execute('UPDATE stock_picking SET create_date = %s WHERE id = %s', [NUEVA, out.picking_id.id])
        if que != 'la operación':
            cr.execute('UPDATE stock_move SET create_date = %s WHERE id = %s', [NUEVA, out.id])
        su.invalidate_all()

    for que in ('la línea', 'la operación', 'las dos'):
        out, rec = salida(producto(), 10)
        nueva(out, que)
        caso(f'6 salida nueva sin preparo, es nueva {que}', {out: 10, rec: 10},
             'REVISAR salida nueva: sin origen vivo')
    prod = producto()
    out, rec = salida(prod, 10)
    pick = preparo(prod, 10, out, NUEVA)
    nueva(out, 'las dos')
    pick.picking_id.action_cancel()
    caso('6 salida nueva, le cancelaron el preparo a mano', {out: 10, rec: 10, pick: 'cancel'},
         'REVISAR salida nueva: sin origen vivo')
    prod = producto()
    out, rec = salida(prod, 10)
    preparo(prod, 10, out).picking_id.action_cancel()
    caso('6 salida vieja, le cancelaron el preparo a mano', {out: 'cancel', rec: 'cancel'}, 'sin origen vivo')
    prod = producto()
    out, rec = salida(prod, 10)
    anular(preparo(prod, 10, out).picking_id, {prod: 6})
    nueva(out, 'las dos')
    caso('6 salida nueva con recorte', {out: 10, rec: 10}, 'REVISAR salida nueva: recorte')
    for hora, revisar in (('2026-12-24 20:06:59', False), ('2026-12-24 20:07:00', True)):
        out, rec = salida(producto(), 10)
        fechar(out, hora)
        caso(f'6 salida creada {hora} UTC', {out: 10, rec: 10} if revisar else {out: 'cancel', rec: 'cancel'},
             'REVISAR salida nueva: sin origen vivo' if revisar else 'sin origen vivo')

    # Salida nueva con preparo nuevo que pide de menos: no se toca y sólo se cuenta
    for baja in (0, 3, 6):
        prod = producto()
        out, rec = salida(prod, 10)
        pick = preparo(prod, 10, out, NUEVA)
        nueva(out, 'las dos')
        if baja:
            anular(pick.picking_id, {prod: baja})
        caso(f'6 salida nueva con preparo nuevo que pide {baja} menos', {out: 10, rec: 10, pick: 10 - baja},
             'pedido nuevo')

    # Salida vieja con la recepción creada después del corte, como las de la regularización del 25/12
    for baja in (0, 6):
        prod = producto()
        out, rec = salida(prod, 10)
        if baja:
            anular(preparo(prod, 10, out).picking_id, {prod: baja})
        fechar(rec, NUEVA)
        caso(f'6 salida vieja, recepción posterior al corte{", recorte" if baja else ""}',
             {out: 4, rec: 4} if baja else {out: 'cancel', rec: 'cancel'}, 'recorte' if baja else 'sin origen vivo')

    # 7. Recepción con dos salidas
    def dos_salidas(pide, enviar_segunda=False):
        prod = producto()
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, pide)
        a, _r = salida(prod, 6, rec)
        b, _r = salida(prod, 4, rec)
        if enviar_segunda:
            hacer(b, 4)
            rec._action_assign()
            assert rec.quantity == 4
        return prod, a, b, rec

    prod, a, b, rec = dos_salidas(10)
    preparo(prod, 4, b)
    caso('7 dos salidas, se anula una', {a: 'cancel', b: 4, rec: 4}, 'sin origen vivo', 'coincide con su origen')
    prod, a, b, rec = dos_salidas(10)
    caso('7 dos salidas, se anulan las dos', {a: 'cancel', b: 'cancel', rec: 'cancel'}, 'sin origen vivo', 'sin origen vivo')
    prod, a, b, rec = dos_salidas(10, enviar_segunda=True)
    caso('7 dos salidas, una ya salió', {a: 'cancel', b: 4, rec: 4}, 'sin origen vivo')
    prod, a, b, rec = dos_salidas(8)
    preparo(prod, 4, b)
    caso('7 la recepción pide menos que sus salidas', {a: 'cancel', b: 4, rec: 4}, 'sin origen vivo',
         'coincide con su origen')
    prod = producto()
    out, rec = salida(prod, 6, linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10))
    caso('7 la recepción pide más que su única salida', {out: 'cancel', rec: 4}, 'sin origen vivo')

    # 7 ter. Lo que todavía puede llegar: (pide, salidas sin origen, viva, enviado, ya recibido, queda)
    for nombre, pide, sin_origen, viva, enviado, recibido, queda in (
            ('envío hecho sin recibir', 15, [6], 4, 5, 0, 9),
            ('envío hecho sin recibir, pide menos', 10, [6], 4, 5, 0, 9),
            ('envío recibido en parte', 9, [6], 0, 5, 2, 3),
            ('envío recibido en parte, pide menos', 7, [6], 0, 5, 2, 3),
            ('envío recibido del todo', 9, [6, 3], 0, 5, 5, 'cancel'),
            ('varias sin origen, una viva y un envío en parte', 20, [6, 3], 4, 5, 1, 11),
            ('varias sin origen y nada más', 9, [4, 3, 2], 0, 0, 0, 'cancel')):
        prod = producto()
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, pide)
        esperado = {}
        if enviado:
            envio = linea(operacion(2, t.salida, t.transito), prod, enviado, [rec], propaga)
            hacer(envio, enviado)
            if recibido:
                ya = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, recibido)
                rec._do_unreserve()
                ya.write({'move_orig_ids': [(4, envio.id)]})
                hacer(ya, recibido)
            rec._do_unreserve()
        for cantidad in sin_origen:
            esperado[salida(prod, cantidad, rec)[0]] = 'cancel'
        motivos_ = ['sin origen vivo'] * len(sin_origen)
        if viva:
            out = salida(prod, viva, rec)[0]
            preparo(prod, viva, out)
            esperado[out] = viva
            motivos_.append('coincide con su origen')
        su.flush_all()
        assert rec.quantity == 0
        esperado[rec] = queda
        caso(f'7 puede llegar: {nombre}', esperado, *motivos_)

    # 7 bis. Caso de QA: comparte un envío con otra recepción que ya recibió de dos
    for pide, motivo, queda in ((6, 'sin origen vivo', 2),
                                (5, 'REVISAR no se sabe cuánto le falta recibir: sin origen vivo', None)):
        prod = producto()
        uno, dos = (linea(operacion(2, t.salida, t.transito), prod, 5, propaga=propaga) for _i in range(2))
        (uno | dos).write({'move_dest_ids': [(5, 0, 0)]})
        hacer(uno, 5)
        hacer(dos, 5)
        ya = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 8)
        ya.write({'move_orig_ids': [(6, 0, (uno | dos).ids)]})
        hacer(ya, 8)
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, pide)
        out, _r = salida(prod, 4, rec)
        rec.write({'move_orig_ids': [(4, uno.id)]})
        rec._do_unreserve()
        su.flush_all()
        assert ya.state == 'done' and ya.quantity == 8 and rec.quantity == 0
        caso(f'QA 1: comparte un envío con otra ya recibida, pide {pide}',
             {out: 4, rec: pide} if queda is None else {out: 'cancel', rec: queda}, motivo)

    # 8. Algo reservado
    prod = producto()
    out, rec = salida(prod, 10)
    stock(prod, t.salida, 2)
    out._action_assign()
    caso('8 reservado en la salida', {out: 10, rec: 10}, 'fuera del filtro: con cantidad reservada')
    prod = producto()
    out, rec = salida(prod, 10)
    stock(prod, t.transito, 3)
    rec.write({'move_line_ids': [(0, 0, {
        'product_id': prod.id, 'product_uom_id': 1, 'quantity': 3, 'picking_id': rec.picking_id.id,
        'location_id': t.transito, 'location_dest_id': t.existencias})]})
    assert rec.quantity == 3
    caso('8 reservado en Tránsito', {out: 'cancel', rec: 3}, 'sin origen vivo')

    # Formas raras de la cadena
    prod = producto()
    out = linea(operacion(2, t.salida, t.transito), prod, 10, propaga=propaga)
    fechar(out | out.move_dest_ids, VIEJA)
    out.write({'move_dest_ids': [(5, 0, 0)]})       # una regla de empuje le crea la recepción sola
    caso('raro: salida sin recepción', {out: 10}, 'REVISAR sin una sola recepción: sin origen vivo')
    prod = producto()
    out, rec = salida(prod, 10)
    otra = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
    out.write({'move_dest_ids': [(4, otra.id)]})
    caso('raro: salida con dos recepciones', {out: 10, rec: 10, otra: 10}, 'REVISAR sin una sola recepción: sin origen vivo')
    # Recepción ya cerrada. Con otra salida viva colgando, el core conserva el vínculo.
    def cerrada(como, otra_abierta=False, libre=False):
        prod = producto()
        out, rec = salida(prod, 10)
        recs = rec
        if otra_abierta:
            recs |= linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
            out.write({'move_dest_ids': [(4, recs[1].id)]})
        su.flush_all()
        cr.execute('UPDATE stock_move SET state = %s WHERE id = %s', [como, rec.id])
        cr.execute('UPDATE stock_picking SET state = %s WHERE id = %s', [como, rec.picking_id.id])
        su.invalidate_all()
        if libre:
            stock(prod, t.salida, 5)
        return prod, out, recs

    prod, out, rec = cerrada('cancel')
    caso('recepción cancelada, sin origen', {out: 'cancel', rec: 'cancel'}, 'sin origen vivo')
    prod, out, rec = cerrada('cancel')
    preparo_en_cero(prod, 10, out)
    caso('recepción cancelada, preparo en 0: no se toca', {out: 10, rec: 'cancel'},
         'REVISAR recepciones canceladas: preparo en 0')
    prod, out, rec = cerrada('cancel')
    anular(preparo(prod, 10, out).picking_id, {prod: 6})
    caso('recepción cancelada, recorte: no se toca', {out: 10, rec: 'cancel'},
         'REVISAR recepciones canceladas: recorte')
    prod, out, recs = cerrada('cancel', otra_abierta=True)
    caso('una recepción cancelada y otra abierta', {out: 10, recs[1]: 10},
         'REVISAR sin una sola recepción: sin origen vivo')
    for abierta in (False, True):
        extra = ', y otra abierta' if abierta else ''
        prod, out, recs = cerrada('done', abierta)
        caso(f'recepción ya hecha{extra}, sin origen', {out: 10}, 'REVISAR recepción ya hecha: sin origen vivo')
        prod, out, recs = cerrada('done', abierta)
        preparo_en_cero(prod, 10, out)
        caso(f'recepción ya hecha{extra}, preparo en 0', {out: 10}, 'REVISAR recepción ya hecha: preparo en 0')
        prod, out, recs = cerrada('done', abierta)
        anular(preparo(prod, 10, out).picking_id, {prod: 6})
        caso(f'recepción ya hecha{extra}, recorte', {out: 10}, 'REVISAR recepción ya hecha: recorte')
    for como in ('cancel', 'done'):
        prod, out, recs = cerrada(como, libre=True)
        caso(f'recepción {como} y stock libre: manda el stock', {out: 10},
             'REVISAR stock libre en la Salida: sin origen vivo')
    prod = producto()
    out, rec = salida(prod, 10)
    otra = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
    out.write({'move_dest_ids': [(4, otra.id)]})
    su.flush_all()
    cr.execute("UPDATE stock_move SET state = 'cancel' WHERE id = ANY(%s)", [[rec.id, otra.id]])
    cr.execute("UPDATE stock_picking SET state = 'cancel' WHERE id = ANY(%s)", [[rec.picking_id.id, otra.picking_id.id]])
    su.invalidate_all()
    caso('dos recepciones, las dos canceladas', {out: 'cancel', rec: 'cancel', otra: 'cancel'}, 'sin origen vivo')

    for baja in (0, 4):
        prod = producto()
        a, rec_a = salida(prod, 5)
        b, rec_b = salida(prod, 5)
        comun = preparo(prod, 10, a)
        comun.write({'move_dest_ids': [(4, b.id)]})
        if baja:
            anular(comun.picking_id, {prod: baja})
        caso(f'raro: un origen para dos salidas que piden {"de más" if baja else "justo"}', {a: 5, b: 5, rec_a: 5, rec_b: 5}, 'origen compartido', 'origen compartido')

    # Unidades de medida: la salida en docenas (id 2), el origen en unidades
    prod = producto()
    rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 24)
    out, _r = salida(prod, 2, rec, uom=2)
    anular(preparo(prod, 24, out).picking_id, {prod: 19})
    caso('unidades: 2 docenas y el origen pide 5 u.', {out: 1, rec: 12}, 'recorte')
    prod = producto()
    rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 24)
    out, _r = salida(prod, 2, rec, uom=2)
    anular(preparo(prod, 24, out).picking_id, {prod: 5})
    caso('unidades: el exceso no llega a una docena', {out: 2, rec: 24}, 'recorte menor que una unidad de la línea')
    prod = producto()
    rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 2, uom=2)
    out, _r = salida(prod, 24, rec)
    anular(preparo(prod, 24, out).picking_id, {prod: 19})
    caso('unidades: la recepción en docenas', {out: 5, rec: 1}, 'recorte')

    # Varias líneas del mismo producto en la misma operación
    prod = producto()
    entrega, llegada = operacion(2, t.salida, t.transito), operacion(t.tipo_recepcion, t.transito, t.existencias)
    esperado = {}
    for _i in range(12):
        rec = linea(llegada, prod, 2)
        out = linea(entrega, prod, 2, [rec], propaga)
        esperado.update({out: 'cancel', rec: 'cancel'})
    con_origen = linea(entrega, prod, 2, [linea(llegada, prod, 2)], propaga)
    fechar(Move.union(*esperado, con_origen, con_origen.move_dest_ids), VIEJA)
    preparo(prod, 2, con_origen)
    esperado.update({con_origen: 2, con_origen.move_dest_ids: 2})
    caso('producto repetido: 12 líneas sin origen y una con origen', esperado, *['sin origen vivo'] * 12)
    return casos


def armar_ajenos(t):
    """9. Lo que no se toca: web, mayorista, el guardado del tipo 313 y otra tienda."""
    cliente = su.ref('stock.stock_location_customers').id
    ajenos = Move
    for tipo, origen, destino in ((309, EXISTENCIAS, 11), (400, 11, cliente), (351, EXISTENCIAS, 11),
                                  (401, 11, cliente), (313, ENTRADA, EXISTENCIAS)):
        ajenos |= linea(operacion(tipo, origen, destino), producto(), 7)
    otra = Tienda(426 if t.salida != 426 else 456)
    prod = producto()
    rec = linea(operacion(otra.tipo_recepcion, otra.transito, otra.existencias), prod, 9)
    ajenos |= rec | linea(operacion(2, otra.salida, otra.transito), prod, 9, [rec])
    fechar(ajenos, VIEJA)
    return ajenos


def foto(moves):
    su.invalidate_all()
    return [(m.id, m.state, m.product_uom_qty, m.quantity, m.write_date) for m in moves]


def armar_viva(t, propaga, hermana, hecho_hace=12):
    """Una recepción que pide 10 de una salida de 6 sin origen, con o sin otra de 2 ya hecha."""
    prod = producto()
    rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
    out = linea(operacion(2, t.salida, t.transito), prod, 6, [rec], propaga)
    todos = rec | out
    if hermana:
        otra = linea(operacion(2, t.salida, t.transito), prod, 2, [rec], propaga)
        hacer(otra, 2)
        su.flush_all()
        otra.write({'date': datetime.now() - timedelta(days=hecho_hace)})
        todos |= otra
    fechar(todos, VIEJA)
    rec.write({'procure_method': 'make_to_order'})
    return rec, out


def probar_recepciones_vivas(t):
    """Queda viva sin salida abierta: no le puede reservar a otro pedido, y el cron 86 la cierra."""
    armadas = [(p, h) + armar_viva(t, p, h) for p in (False, True) for h in (False, True)]
    su.flush_all()
    cr.commit()
    ver = lambda rec: (su.invalidate_all(), (rec.state, rec.product_uom_qty, rec.quantity, rec.procure_method,
                                             sorted(rec.move_orig_ids.ids)))[1]
    antes = {rec: ver(rec) for _p, _h, rec, _o in armadas}
    corrida, freno = correr('commit', t.salida)
    revisar = {int(f['move_id']): f['motivo'] for f in leer_csv(corrida, 'revisar')}
    for propaga, hermana, rec, out in armadas:
        nombre = f'queda viva {"con otra ya hecha" if hermana else "sin ninguna hecha"}' \
                 f' ({"propagate" if propaga else "sin propagate"})'
        limpia = ver(rec)
        anotar(not freno and estado(out) == 'cancel' and limpia[1] == 4 and limpia[2:] == antes[rec][2:],
               f'{nombre}: pide 4, conserva reserva, método y vínculos {limpia}')
        anotar(revisar.get(rec.id) == 'REVISAR recepción que queda sin salida abierta: ' + (
            'la cierra el cron 86' if hermana else 'no la cierra nadie'), f'{nombre}: {revisar.get(rec.id)}')
        stock(rec.product_id, t.transito, 5)            # mercadería de otro pedido en el mismo Tránsito
        por_planificar = Move.search(su['procurement.group']._get_moves_to_assign_domain(False)
                                     + [('id', '=', rec.id)])
        por_planificar._action_assign()
        planificador = ver(rec)
        with contextlib.suppress(Exception):            # el botón protesta si no hay nada que reservar
            rec.picking_id.action_assign()
        anotar(planificador == ver(rec) == limpia, f'{nombre}: ni el planificador ni el botón le reservan nada')
        vencida = rec.picking_id in Picking._forum_recepciones_vencidas()
        if hermana:
            r = rec.picking_id._forum_autoconfirmar()
            anotar(vencida and (r['recibidas'], r['canceladas']) == (2, 2),
                   f'{nombre}: el cron 86 recibe 2 y cierra el faltante de 2')
        else:
            anotar(not vencida, f'{nombre}: el cron 86 no la toma, como antes')
    cr.commit()

    # Una operación con una línea enviada y otra que se queda sin salidas: la cierra el cron, entera
    for propaga in (False, True):
        for dias, reservado in ((9, True), (11, True), (11, False)):
            op = operacion(t.tipo_recepcion, t.transito, t.existencias)
            prod_a, prod_b = producto(), producto()
            enviada, colgada = linea(op, prod_a, 3), linea(op, prod_b, 10)
            hecha = linea(operacion(2, t.salida, t.transito), prod_a, 3, [enviada], propaga)
            sin_origen = linea(operacion(2, t.salida, t.transito), prod_b, 6, [colgada], propaga)
            hacer(hecha, 3)
            su.flush_all()
            hecha.write({'date': datetime.now() - timedelta(days=dias)})
            fechar(enviada | colgada | hecha | sin_origen, VIEJA)
            (enviada | colgada).write({'procure_method': 'make_to_order'})
            if not reservado:                   # caso de QA: hay envío hecho, pero nada reservado
                enviada._do_unreserve()
            su.flush_all()
            cr.commit()
            corrida, freno = correr('commit', t.salida)
            motivo = {int(f['move_id']): f['motivo'] for f in leer_csv(corrida, 'revisar')}.get(colgada.id)
            queda = (estado(colgada), colgada.move_orig_ids.ids)
            almacen = op.picking_type_id.warehouse_id
            _estado, hechos = Picking._forum_autoconfirmar_recepciones(almacen_ids=almacen.ids, confirmar=False)
            r = next((h for h in hechos if h['recepcion'] == op.name), None)
            su.invalidate_all()
            cierra = dias > 10 and reservado
            bien = (r and (r['recibidas'], r['canceladas'], r['pendientes']) == (3, 4, 0)
                    and (op.state, enviada.state, colgada.state) == ('done', 'done', 'cancel')) if cierra else (
                        r is None and colgada.state == 'confirmed')
            anotar(not freno and queda == (4, [sin_origen.id]) and bien
                   and motivo == 'REVISAR recepción que queda sin salida abierta: ' + (
                       'la cierra el cron 86' if reservado else 'no la cierra nadie'),
                   f'cron 86 real, envío de hace {dias} días, {"con" if reservado else "sin"} algo reservado '
                   f'({"propagate" if propaga else "sin propagate"}): '
                   f'{"cierra la operación, recibe 3 y cancela las 4 colgadas" if cierra else "no la toma"}. {motivo}')
            cr.rollback()
            su.invalidate_all(flush=False)
            op.action_cancel()
            cr.commit()


def probar_cron_por_operacion(t):
    """Caso de QA: la línea con envío hecho y la que tiene algo reservado son distintas."""
    for propaga in (False, True):
        for nombre, reserva_b, a_se_cancela in (('A con envío, B con 2 reservadas', 2, False),
                                                ('A con envío, nada reservado', 0, False),
                                                ('A con envío ya recibido, que la limpieza cancela; B con 2 reservadas', 2, True)):
            op, prod_a, prod_b = operacion(t.tipo_recepcion, t.transito, t.existencias), producto(), producto()
            a, b = linea(op, prod_a, 3), linea(op, prod_b, 10)
            envio = linea(operacion(2, t.salida, t.transito), prod_a, 3, [a], propaga)
            sale_b = linea(operacion(2, t.salida, t.transito), prod_b, 6, [b], propaga)
            hacer(envio, 3)
            a._do_unreserve()
            todos = a | b | envio | sale_b
            if a_se_cancela:
                ya = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod_a, 3)
                ya.write({'move_orig_ids': [(4, envio.id)]})
                hacer(ya, 3)
                sale_a = linea(operacion(2, t.salida, t.transito), prod_a, 3, [a], propaga)
                todos |= ya | sale_a
            if reserva_b:
                stock(prod_b, t.transito, reserva_b)
                b.write({'move_line_ids': [(0, 0, {
                    'product_id': prod_b.id, 'product_uom_id': 1, 'quantity': reserva_b, 'picking_id': op.id,
                    'location_id': t.transito, 'location_dest_id': t.existencias})]})
            su.flush_all()
            envio.write({'date': datetime.now() - timedelta(days=15)})
            fechar(todos, VIEJA)
            cr.commit()
            corrida, freno = correr('commit', t.salida)
            motivo = {int(f['move_id']): f['motivo'] for f in leer_csv(corrida, 'revisar')}.get(b.id, '')
            su.invalidate_all()
            listo, limpia = op.state, (estado(a), estado(b))
            _e, hechos = Picking._forum_autoconfirmar_recepciones(almacen_ids=op.picking_type_id.warehouse_id.ids,
                                                                  confirmar=False)
            la_toma = any(h['recepcion'] == op.name and h['estado'] != 'error' for h in hechos)
            su.invalidate_all()
            cierra = reserva_b > 0 and not a_se_cancela
            anotar(not freno and motivo.endswith('la cierra el cron 86' if cierra else 'no la cierra nadie')
                   and la_toma == cierra and (op.state == 'done') == cierra,
                   f'cron 86 real por operación, {nombre} ({"propagate" if propaga else "sin propagate"}): quedó {listo}, '
                   f'{limpia}; {"la toma y la cierra" if la_toma else "no la toma"}. {motivo[-22:]}')
            cr.rollback()
            su.invalidate_all(flush=False)
            op.action_cancel()
            cr.commit()


def paso_casos():
    t = Tienda(int(os.environ.get('SUCURSAL') or 456))
    print(f'== Casos en {t.salida}')
    casos = armar_casos(t, False) + armar_casos(t, True)
    ajenos = armar_ajenos(t)
    su.flush_all()
    cr.commit()

    antes, ajenos_antes = huella(), foto(ajenos)
    informe, freno = correr('informe', t.salida)
    anotar(not freno and huella() == antes, f'informe no deja ningún cambio {freno or ""}')
    n, u = conteo_sql(t.salida)
    anotar((n, round(u, 4)) == informe.plan['contadas']
           and conteo_por_motivo(t.salida) == plan_por_motivo(informe),
           f'la consulta de conteo da lo mismo que el informe, motivo por motivo: {n} líneas, {u:g} u.')
    for tanda in (200, 1, 3):
        tandas_de(tanda)
        prueba, freno = correr('prueba', t.salida)
        anotar(not freno and huella() == antes, f'prueba con tandas de {tanda} no deja ningún cambio {freno or ""}')
        anotar(decisiones(prueba) == decisiones(informe) == decisiones(prueba, 'resultado'),
               f'prueba con tandas de {tanda} decide y ejecuta lo mismo que el informe')
    commit, freno = correr('commit', t.salida)         # con tandas de 3
    tandas_de(200)
    anotar(not freno, f'commit termina {freno or ""}')
    anotar(decisiones(commit) == decisiones(informe) == decisiones(commit, 'resultado'),
           'commit decide y guarda lo mismo que el informe')
    motivos = {int(f['move_id']): f['motivo'] for f in leer_csv(commit, 'plan') if f['paso'] == 'salida'}
    for nombre, esperado, porques in casos:
        real = {m.id: estado(m) for m in esperado}
        salidas = [m for m in esperado if m.location_id.id == t.salida and m.id in motivos]
        bien = (all(real[m.id] == v for m, v in esperado.items())
                and all(motivos[m.id] == p for m, p in zip(salidas, porques)))
        detalle = '' if bien else f' esperado {list(esperado.values())}, quedó {list(real.values())}, ' \
                                  f'motivos {[motivos[m.id] for m in salidas]}'
        anotar(bien, nombre + detalle)
    en_lista = {int(f['move_id']): f['motivo'] for f in leer_csv(commit, 'revisar')}
    for nombre, esperado, _m in casos:
        if 'un origen para dos salidas' in nombre:
            motivos_ = [en_lista.get(m.id) for m in esperado if m.location_id.id == t.salida]
            va = 'REVISAR preparo compartido: sus salidas piden 10 u. y puede dar 6' if 'de más' in nombre else None
            anotar(motivos_ == [va, va], f'QA 6: {nombre}: en la lista {motivos_}')
    contados = (4, 18.0)        # dos por cada valor de propagate_cancel: faltan 6 y 3
    anotar(informe.plan['nuevas_de_menos'] == contados and not any('pedido nuevo' in m for m in en_lista.values()),
           f'salidas nuevas con preparo nuevo que pide de menos: sólo contadas {informe.plan["nuevas_de_menos"]}')
    probar_recepciones_vivas(t)
    probar_cron_por_operacion(t)
    anotar(foto(ajenos) == ajenos_antes, '9 web, mayorista, guardado del 313 y otra tienda quedan igual')
    despues = huella()
    segunda, freno = correr('commit', t.salida)
    anotar(not freno and segunda.guardadas[0] == 0 and huella() == despues, f'10 repetir no cambia nada {freno or ""}')
    return casos


# ---------------------------------------------------------------- PASO=frenos

def paso_frenos():
    t = Tienda(int(os.environ.get('SUCURSAL_FRENOS') or 453))
    print(f'== Frenos en {t.salida}')

    outs = simples(t, 6)
    antes = huella()

    def frena(nombre, parte, modo='commit', **extra):
        corrida, freno = correr(modo, t.salida if 'SUCURSAL' not in extra else 0, **extra)
        anotar(bool(freno) and parte.lower() in freno.lower() and huella() == antes and not candados(),
               f'{nombre}: {freno}')
        return corrida

    for modo in ('comit', 'COMMIT', 'commit ', ''):
        frena(f'modo {modo!r}', 'modo desconocido', modo)
    frena('commit sin tienda', 'exige una SUCURSAL', SUCURSAL=None)
    frena('prueba sin tienda', 'exige una SUCURSAL', 'prueba', SUCURSAL=None)
    for raro in ('4²', '²', '٤٥٥', '-1', '455 ; drop', '9' * 30):
        frena(f'SUCURSAL {raro!r}', 'un solo id', SUCURSAL=raro)
    frena('dos tiendas', 'un solo id', SUCURSAL='420,456')
    frena('ubicación que no es una Salida', 'no es una Salida', SUCURSAL='8')
    for nombre in ('LIMITE_U', 'ESPERADO_LINEAS', 'ESPERADO_U', 'MARGEN_PCT'):
        frena(f'commit sin {nombre}', f'exige {nombre}', **{nombre: None})
    for valor in ('inf', 'nan', '-1', 'mucho'):
        frena(f'tope {valor}', 'LIMITE_U no', LIMITE_U=valor)
    for hora in ('16:30', '22:29', '05:00', '12:00'):
        frena(f'fuera de hora, {hora}', 'commit corre de', hora=hora)
    for corte in ('06:00', '5:00', '22:30', '12:00'):
        frena(f'corte {corte}', 'hora', HORA_CORTE=corte)
    frena('corte 23:20, a las 23:45', 'commit corre de', HORA_CORTE='23:20')
    frena('tope superado', 'el tope es 59', LIMITE_U=59)
    frena('conteo de líneas distinto', 'líneas: se esperaban 5', ESPERADO_LINEAS=5, ESPERADO_U=60)
    frena('conteo de unidades distinto', 'unidades: se esperaban 54', ESPERADO_LINEAS=6, ESPERADO_U=54,
          MARGEN_PCT=10)
    for margen in (10.5, 11, 1000):
        frena(f'QA 5: margen {margen}', 'como mucho 10', MARGEN_PCT=margen)
    frena('QA 8: carpeta que no existe', 'no se puede escribir en CARPETA', CARPETA='/private/tmp/3911_no_existe')
    frena('QA 8: carpeta que no existe, informe', 'no se puede escribir en CARPETA', 'informe',
          CARPETA='/private/tmp/3911_no_existe')
    cerrada = os.path.join(CARPETA, f'cerrada_{time.time_ns()}')
    os.makedirs(cerrada, 0o500)
    frena('QA 8: carpeta sin permiso', 'no se puede escribir en CARPETA', CARPETA=cerrada)
    minimo, ns['ESPACIO_MINIMO'] = ns['ESPACIO_MINIMO'], 2 ** 60
    frena('QA 8: sin lugar en el disco', 'queda poco lugar')
    ns['ESPACIO_MINIMO'] = minimo
    corrida, freno = correr('commit', t.salida, lambda c, p, n: (_ for _ in ()).throw(Freno('hasta acá')),
                            ESPERADO_LINEAS=6, ESPERADO_U=55, MARGEN_PCT=10)
    anotar('hasta acá' in freno and huella() == antes, 'conteo dentro del margen: pasa el control')

    # Candado, contra el código real del cron 86 y desde otra conexión
    with env.registry.cursor() as otro:  # noqa: F821
        cron = su(cr=otro)['stock.picking']
        cron._forum_tomar_candado()
        otro.commit()
        for modo in ('prueba', 'commit'):
            corrida, freno = correr(modo, t.salida)
            anotar('candado' in (freno or ''), f'candado tomado por el cron 86, {modo}: {freno}')
        corrida, freno = correr('informe', t.salida)
        anotar(not freno, 'candado tomado por el cron 86: informe corre igual')
        cron._forum_soltar_candado()
    vistos = []

    def cron_en_medio(corrida, punto, _tanda):
        if punto == 'antes_de_escribir':
            como_otro_usuario(lambda e: vistos.append(
                e['stock.picking']._forum_autoconfirmar_recepciones(limite=1, confirmar=False)[0]))
    correr('prueba', t.salida, cron_en_medio)
    anotar(vistos == ['ocupado'], f'mientras corre la limpieza, el cron 86 sale como: {vistos}')
    anotar(huella() == antes and not candados(), 'el candado queda suelto')

    # Reglas automáticas y avisos
    otra_sesion("UPDATE stock_warehouse_orderpoint SET trigger = 'auto' WHERE id = "
                "(SELECT min(id) FROM stock_warehouse_orderpoint WHERE active)")
    corrida, freno = correr('commit', t.salida)
    anotar('automáticas' in (freno or '') and not candados(), f'regla automática, commit: {freno}')
    for modo in ('informe', 'prueba'):
        anotar(not correr(modo, t.salida)[1], f'regla automática, {modo}: la muestra y sigue')
    otra_sesion("UPDATE stock_warehouse_orderpoint SET trigger = 'manual' WHERE trigger = 'auto'")
    for estado_ in ('pendiente', 'procesando'):
        otra_sesion("INSERT INTO wis_notificacion (tipo, estado, numero_interfaz) VALUES ('test', %s, 0)", [estado_])
        for modo in ('prueba', 'commit'):
            corrida, freno = correr(modo, t.salida)
            anotar('avisos de WIS' in (freno or ''), f'aviso {estado_}, {modo}: {freno}')
        otra_sesion("DELETE FROM wis_notificacion WHERE tipo = 'test'")

    # Un envío en cola por cada camino, y un error a mitad de la segunda tanda
    tandas_de(2)
    antes = huella()

    def romper(como, donde='antes_de_verificar', en_tanda=1):
        def hacer_(corrida, punto, tanda):
            if punto == donde and tanda == en_tanda:
                como(corrida)
        return hacer_

    uno = outs[0].picking_id

    def cola_operaciones(c):
        c.env['wis.picking.cola'].create({'picking_id': uno.id, 'tipo': 'NORM'})

    def cola_productos(c):
        c.env['wis.sync.queue'].create({'product_id': outs[0].product_id.id})

    def fin_de_transaccion(c):
        c.cr.precommit.data['wis_actualizar_referencia'] = {uno.id}

    def correo(c):
        c.env['mail.mail'].create({'subject': 'armado', 'state': 'cancel'})

    def cambio_ajeno(c):
        c.cr.execute('UPDATE stock_move SET product_uom_qty = 99 WHERE id = %s', [outs[5].id])

    def estado_wis(c):
        c.cr.execute("UPDATE stock_picking SET wms_estado = 'en_cola' WHERE id = %s", [uno.id])

    for nombre, como, parte in (
            ('envío en la cola de operaciones', cola_operaciones, 'wis_picking_cola'),
            ('envío en la cola de productos', cola_productos, 'wis_sync_queue'),
            ('envío para el final de la transacción', fin_de_transaccion, 'final de la transacción'),
            ('correo en cola', correo, 'mail_mail'),
            ('operación marcada en cola de WIS', estado_wis, 'estado de WIS')):
        corrida, freno = correr('commit', t.salida, romper(como))
        filas = leer_csv(corrida, 'resultado')
        anotar(parte in (freno or '') and huella() == antes and not candados()
               and {f['resultado'] for f in filas} == {'deshecho', 'no se llegó'}, f'{nombre}: {freno}')

    marca = 'ARMADO 3911'
    corrida, freno = correr('commit', t.salida, romper(lambda c: otra_sesion(
        "INSERT INTO wis_envio_log (fecha, endpoint, picking_ref) VALUES (now(), %s, %s)", [marca, uno.id])))
    otra_sesion('DELETE FROM wis_envio_log WHERE endpoint = %s', [marca])
    anotar('salió un envío' in (freno or '') and huella() == antes, f'envío registrado desde otra conexión: {freno}')

    # QA 2: lo que ya estaba en cola no frena; un envío de una operación de la tanda saltea esa cadena
    tandas_de(200)
    ajena = operacion(3, EXISTENCIAS, 426)
    encolado = linea(operacion(3, EXISTENCIAS, t.salida), outs[0].product_id, 0, [outs[0]])
    fechar(ajena.move_ids | encolado, VIEJA)
    su['wis.picking.cola'].create([{'picking_id': p.id, 'tipo': 'NORM'} for p in (ajena, encolado.picking_id, uno)])
    su['wis.sync.queue'].create({'product_id': outs[0].product_id.id})
    su['mail.mail'].create({'subject': 'armado 3911', 'state': 'outgoing', 'email_to': 'nadie@invalid'})
    cr.commit()
    corrida, freno = correr('prueba', t.salida)
    filas = {int(f['move_id']): f['resultado'] for f in leer_csv(corrida, 'resultado') if f['paso'] == 'salida'}
    anotar(not freno and filas.pop(outs[0].id) == 'salteado: tiene un envío a WIS en cola'
           and set(filas.values()) == {'ensayado y deshecho'},
           f'QA 2: con 3 operaciones, 1 producto y 1 correo en cola, sigue; saltea sólo la encolada {freno or ""}')
    su['wis.picking.cola'].search([('picking_id', 'in', (ajena | encolado.picking_id | uno).ids)]).unlink()
    su['wis.sync.queue'].search([('product_id', '=', outs[0].product_id.id)]).unlink()
    su['mail.mail'].search([('subject', '=', 'armado 3911')]).unlink()
    encolado.write({'move_dest_ids': [(5, 0, 0)]})
    encolado._action_cancel()
    su.flush_all()
    cr.commit()
    tandas_de(2)

    simples(t, 1)
    ruta_vieja = ruta_resultado(correr('commit', t.salida)[0])
    simples(t, 6)
    # QA 3: un aviso de WIS entre tandas
    de_otra = operacion(3, EXISTENCIAS, 426)
    de_aca = linea(operacion(3, EXISTENCIAS, t.salida), producto(), 1).picking_id
    for op in (de_otra, de_aca):
        en_wis(op)
    otra_sesion("INSERT INTO wis_notificacion (tipo, estado, numero_interfaz, payload, write_date) "
                "VALUES ('test', 'hecho', 0, %s, now() - interval '1 day')", [json.dumps({'Pedido': de_aca.codigo_unico})])
    su.flush_all()
    cr.commit()

    def llega(payload, estado_='hecho', viejo=False):
        def en_medio_(_c, punto, tanda):
            if (punto, tanda) == ('antes_de_verificar', 1):
                if viejo:
                    otra_sesion("UPDATE wis_notificacion SET write_date = now() AT TIME ZONE 'UTC' "
                                "WHERE tipo = 'test'")
                else:
                    otra_sesion("INSERT INTO wis_notificacion (tipo, estado, numero_interfaz, payload) "
                                "VALUES ('test', %s, 0, %s)", [estado_, json.dumps(payload)])
        return en_medio_
    pedido = lambda *ops: {'pedidosAnulados': {'pedidosAnulados': [{'Pedido': o if isinstance(o, str) else o.codigo_unico}
                                                                   for o in ops]}}
    for nombre, gancho, para in (
            ('de otra tienda', llega(pedido(de_otra)), ''),
            ('de esta tienda, ya procesado', llega(pedido(de_aca)), 'de esta tienda'),
            ('de esta tienda, pendiente', llega(pedido(de_aca), 'pendiente'), 'de esta tienda'),
            ('de las dos', llega(pedido(de_otra, de_aca)), 'de esta tienda'),
            ('de un pedido que no está en Odoo', llega(pedido('W-P-999999999')), 'no se sabe de qué tienda'),
            ('sin ningún pedido', llega({'ajustes': []}), 'no se sabe de qué tienda'),
            ('viejo que se reprocesa', llega(None, viejo=True), 'de esta tienda')):
        for modo in ('prueba', 'commit') if para else ('prueba',):
            conteo = conteo_sql(t.salida)[0]
            corrida, freno = correr(modo, t.salida, gancho)
            cuenta = defaultdict(int)
            for f in leer_csv(corrida, 'resultado'):
                cuenta[f['resultado']] += f['paso'] == 'salida'
            hecho = {'commit': 'guardado', 'prueba': 'ensayado y deshecho'}[modo]
            quedan = conteo_sql(t.salida)[0]
            anotar((para in (freno or '') and dict(cuenta) == {hecho: 2, 'no se llegó': conteo - 2} if para
                    else not freno and dict(cuenta) == {hecho: conteo} and len(corrida.avisos_ajenos) == 1)
                   and quedan == conteo - (2 if modo == 'commit' else 0) and not candados(),
                   f'QA 3: aviso {nombre}, {modo}: {freno or "sigue y avisa al final"} {dict(cuenta)}')
            otra_sesion("DELETE FROM wis_notificacion WHERE tipo = 'test' AND payload NOT LIKE %s OR estado = 'pendiente'",
                        [f'{{"Pedido": "{de_aca.codigo_unico}"}}'])
            if modo == 'commit':
                simples(t, 2)
    otra_sesion("DELETE FROM wis_notificacion WHERE tipo = 'test'")
    de_aca.action_cancel()
    cr.commit()

    # Reposición en segundo plano: en marcha al empezar, entre tandas, terminada y trabada
    Proceso = su['forum.reposicion.proceso']

    def reposicion(estado_, avance_hace=0):
        p = Proceso.create({'state': estado_, 'total': 900, 'procesadas': 300,
                            'heartbeat': datetime.now() - timedelta(minutes=avance_hace)})
        cr.commit()
        return p
    for estado_, minutos in (('cola', 0), ('procesando', 0), ('procesando', 400)):
        p = reposicion(estado_, minutos)
        antes_, trabada = huella(), 'estancada: cancelarla o reanudarla antes de seguir' if minutos else ''
        for modo, clase in (('prueba', None), ('commit', None), ('informe', None), ('prueba', CorridaVuelta)):
            extra = {'RESULTADO': ruta_vieja} if clase else {}
            corrida, freno = correr(modo, t.salida, clase=clase, **extra)
            visto = corrida.reposicion
            anotar(all(x in visto for x in (p.name, f'«{estado_}»', 'creada el', trabada)) and ('estancada' in visto) == bool(trabada)
                   and (not freno if modo == 'informe' else 'hay una reposición en marcha' in (freno or ''))
                   and huella() == antes_ and not candados(),
                   f'reposición {estado_}{" estancada" if trabada else ""}, {"vuelta, " if clase else ""}{modo}: '
                   f'{freno or "la muestra y sigue: " + visto}')
        p.unlink()
        cr.commit()
    for estado_ in ('hecho', 'cancelado'):
        p = reposicion(estado_, 400)
        corrida, freno = correr('prueba', t.salida)
        anotar(not freno and not corrida.reposicion, f'reposición {estado_}: no frena {freno or ""}')
        p.unlink()
        cr.commit()
    # Recién cancelada, con su última tanda trabajando: sólo se ve por el candado, y no hay que tomarlo
    p = reposicion('cancelado')
    with env.registry.cursor() as tanda_ajena:  # noqa: F821
        tanda_ajena.execute('SELECT pg_try_advisory_lock(74201013)')
        assert tanda_ajena.fetchone()[0]
        for modo in ('prueba', 'commit', 'informe'):
            corrida, freno = correr(modo, t.salida)
            anotar('una tanda de reposición está trabajando' in corrida.reposicion and bool(freno) == (modo != 'informe'),
                   f'reposición cancelada con su tanda trabajando, {modo}: {freno or "la muestra y sigue"}')
        tanda_ajena.execute('SELECT pg_advisory_unlock(74201013)')
    p.unlink()
    cr.commit()

    def se_puede_tomar(_c, punto, _tanda):
        if punto == 'antes_de_verificar':
            with env.registry.cursor() as otro:  # noqa: F821
                otro.execute('SELECT pg_try_advisory_lock(74201013)')
                tomado.append(otro.fetchone()[0])
                otro.execute('SELECT pg_advisory_unlock(74201013)')
    tomado = []
    correr('prueba', t.salida, se_puede_tomar)
    anotar(tomado and all(tomado), 'mientras el script escribe, la reposición puede tomar su candado: no se lo saca')

    # Alguien ordena en el momento, sin proceso, un producto que se está limpiando
    destino = su['stock.location'].browse(t.existencias)

    compania, almacen_ = destino.company_id.id or 1, destino.warehouse_id.id     # otro hilo no puede leer por `su`

    def ordenar(e, prod_id, cantidad):
        prod = e['product.product'].browse(prod_id)
        Grupo = e['procurement.group']
        Grupo.run([Grupo.Procurement(
            prod, cantidad, prod.uom_id, e['stock.location'].browse(t.existencias), 'ORDENAR 3911', 'ORDENAR 3911',
            e['res.company'].browse(compania),
            {'route_ids': e['stock.route'].browse(t.ruta), 'warehouse_id': e['stock.warehouse'].browse(almacen_),
             'date_planned': datetime(2026, 12, 28)})])

    for momento in ('antes_de_bloquear', 'antes_de_verificar'):
        correr('commit', t.salida)
        prods = [producto().id for _i in range(3)]
        cr.execute("SELECT last_value FROM stock_move_id_seq")
        desde = cr.fetchone()[0]
        for prod_id in prods:                       # pedidos viejos por la ruta real, sin grupo
            ordenar(su, prod_id, 10)
        su.flush_all()
        viejos = Move.search([('id', '>', desde), ('id', '<', desde + 1000), ('product_id', 'in', prods)])
        fechar(viejos, VIEJA)
        salidas_ = viejos.filtered(lambda m: m.location_id.id == t.salida)
        viejos.filtered(lambda m: m.picking_type_id.id == 3).picking_id.action_cancel()
        su.flush_all()
        cr.commit()
        hilos, errores_ = [], []

        def en_otra_sesion():
            for _vez in range(6):                   # Odoo repite la petición si choca
                try:
                    return como_otro_usuario(lambda e: ordenar(e, prods[0], 7))
                except psycopg2.errors.SerializationFailure as error:
                    errores_.append(type(error).__name__)
            return errores_.append('no pudo')

        def ordena_en_medio(c, punto, _tanda):
            if punto == momento and not hilos:
                hilo = threading.Thread(target=en_otra_sesion)
                hilos.append(hilo)
                hilo.start()
                hilo.join(None if momento == 'antes_de_bloquear' else 2)
        tandas_de(200)
        with mute_logger('odoo.sql_db'):
            corrida, freno = correr('commit', t.salida, ordena_en_medio)
            hilos[0].join(60)
        su.invalidate_all()
        abiertas = Move.search([('product_id', '=', prods[0]), ('state', 'not in', ('done', 'cancel'))])
        piden = {tipo: sum(abiertas.filtered(lambda m, x=tipo: m.picking_type_id.id == x).mapped('product_uom_qty'))
                 for tipo in (3, 2, t.tipo_recepcion)}
        primera = piden[3] == 7 and piden[2] in (7, 17) and piden[2] == piden[t.tipo_recepcion]
        otras = [estado(m) for m in salidas_ if m.product_id.id != prods[0]]
        anotar(not freno and not hilos[0].is_alive() and 'no pudo' not in errores_ and primera and otras == ['cancel'] * 2,
               f'ordenan en el momento, {momento}: lo nuevo queda entero, 7 u. en preparo, salida y recepción {piden}; '
               f'las otras dos se limpian; la otra sesión reintentó {len(errores_)} veces')
        if momento == 'antes_de_bloquear':
            anotar(corrida.nuevos_de_otros >= 0 and [f['resultado'] for f in leer_csv(corrida, 'resultado')
                                                     if int(f['producto_id']) == prods[0]],
                   f'y el resumen cuenta {corrida.nuevos_de_otros} movimientos nuevos en la Salida')
        repite, freno = correr('commit', t.salida)
        su.invalidate_all()
        abiertas = Move.search([('product_id', '=', prods[0]), ('state', 'not in', ('done', 'cancel')),
                                ('picking_type_id', '=', 3)])
        anotar(not freno and sum(abiertas.mapped('product_uom_qty')) == 7
               and sum(abiertas.move_dest_ids.mapped('product_uom_qty')) >= 7, 'y la corrida siguiente no toca lo nuevo')
    tandas_de(2)

    simples(t, 4)
    for modo in ('prueba', 'commit'):
        def empieza(_c, punto, tanda):
            if (punto, tanda) == ('antes_de_verificar', 1):
                otra_sesion("INSERT INTO forum_reposicion_proceso (name, state, create_date, heartbeat) VALUES "
                            "('REP/ARMADA', 'procesando', now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC')")
        conteo = conteo_sql(t.salida)[0]
        corrida, freno = correr(modo, t.salida, empieza)
        cuenta = defaultdict(int)
        for f in leer_csv(corrida, 'resultado'):
            cuenta[f['resultado']] += f['paso'] == 'salida'
        hecho = {'commit': 'guardado', 'prueba': 'ensayado y deshecho'}[modo]
        anotar('empezó una reposición: REP/ARMADA' in (freno or '') and dict(cuenta) == {hecho: 2, 'no se llegó': conteo - 2}
               and not candados(), f'reposición que empieza entre tandas, {modo}: {freno} {dict(cuenta)}')
        otra_sesion("DELETE FROM forum_reposicion_proceso WHERE name = 'REP/ARMADA'")

    # QA 4: aparece stock en la Salida mientras se escribe la tanda
    correr('commit', t.salida)
    outs = simples(t, 4)
    tandas_de(200)

    def llega_stock(c, punto, _tanda):
        if punto == 'antes_de_guardar':
            c.al_llegar = None
            como_otro_usuario(lambda e: e['stock.quant']._update_available_quantity(
                e['product.product'].browse(prod_id), e['stock.location'].browse(t.salida), 3))
    prod_id = outs[1].product_id.id
    corrida, freno = correr('commit', t.salida, llega_stock)
    distintas, ultimo = csv_contra_base(corrida)
    anotar(not freno and [estado(o) for o in outs] == ['cancel', 10, 'cancel', 'cancel'] and not distintas
           and corrida.guardadas[0] == 3 and ultimo[outs[1].id][0].startswith('salteado'),
           f'QA 4: aparece stock antes de guardar: deshace, decide de nuevo y no toca ésa {[estado(o) for o in outs]}')
    vuelta, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(corrida))
    anotar(not freno and vuelta.guardadas[0] == 3, 'QA 4: y la vuelta atrás repone sólo las 3 que quedaron guardadas')
    correr('commit', t.salida)
    outs = simples(t, 6)
    antes = huella()
    uno = outs[0].picking_id
    tandas_de(2)

    def falla(_corrida):
        raise ValueError('error armado')
    corrida, freno = correr('commit', t.salida, romper(falla, en_tanda=2))
    filas = [f for f in leer_csv(corrida, 'resultado') if f['paso'] == 'salida']
    cuenta = defaultdict(int)
    for f in filas:
        cuenta[f['resultado']] += 1
        real = estado(Move.browse(int(f['move_id'])))
        anotar((real == 'cancel') == (f['resultado'] == 'guardado'),
               f'error en la tanda 2: la línea dice «{f["resultado"]}» y en la base quedó {real}')
    anotar(dict(cuenta) == {'guardado': 2, 'deshecho': 2, 'no se llegó': 2} and not candados(),
           f'error en la tanda 2: {dict(cuenta)}, candado suelto. {freno}')
    corrida, freno = correr('commit', t.salida)
    anotar(not freno and corrida.guardadas[0] == 4, 'se repite y termina lo que faltó')

    # La hora de corte llega en medio
    simples(t, 6)

    def pasa_la_hora(corrida, punto, tanda):
        if punto == 'antes_de_verificar' and tanda == 1:
            corrida.hora = '05:00'
    corrida, freno = correr('commit', t.salida, pasa_la_hora, hora='04:59')
    anotar('fuera de hora' in (freno or '') and corrida.guardadas[0] == 2, f'llega la hora de corte: {freno}')
    correr('commit', t.salida)

    # Cambios de otra persona, antes y en medio
    tandas_de(200)
    outs = simples(t, 8)
    recs = [o.move_dest_ids for o in outs]
    pick = linea(operacion(3, EXISTENCIAS, t.salida), outs[5].product_id, 10, [outs[5]])
    fechar(pick, VIEJA)
    cr.commit()
    outs[0].picking_id.action_cancel()                      # antes de correr
    cr.commit()
    # Todo resuelto antes: leer por la sesión principal en medio le fijaría la foto de la base.
    a_mano, su_preparo, con_nuevo, prod_nuevo = (outs[1].picking_id.id, pick.picking_id.id, outs[2].id,
                                                 outs[2].product_id.id)
    con_rec, trabada = recs[3].id, outs[4].id
    with env.registry.cursor() as otro:  # noqa: F821
        def en_medio(corrida, punto, _tanda):
            if punto != 'antes_de_bloquear':
                return
            corrida.al_llegar = None
            como_otro_usuario(lambda e: e['stock.picking'].browse(a_mano).action_cancel())
            como_otro_usuario(lambda e: e['stock.picking'].browse(su_preparo).action_cancel())

            def pedido_nuevo(e):
                op = e['stock.picking'].create({'picking_type_id': 3, 'location_id': EXISTENCIAS,
                                                'location_dest_id': t.salida})
                e['stock.move'].create({
                    'name': 'armado 3911', 'product_id': prod_nuevo, 'product_uom_qty': 10,
                    'product_uom': 1, 'picking_id': op.id, 'location_id': EXISTENCIAS,
                    'location_dest_id': t.salida, 'move_dest_ids': [(4, con_nuevo)]})._action_confirm(merge=False)
            como_otro_usuario(pedido_nuevo)
            como_otro_usuario(lambda e: e['stock.move'].browse(con_rec).write({'product_uom_qty': 12}))
            otro.execute('SELECT id FROM stock_move WHERE id = %s FOR UPDATE', [trabada])  # sin soltar
        corrida, freno = correr('commit', t.salida, en_medio)
    filas = {int(f['move_id']): f['resultado'] for f in leer_csv(corrida, 'resultado')}
    anotar(not freno, f'cambios en medio de la corrida: termina sin error {freno or ""}')
    anotar(outs[0].id not in filas, 'cancelada a mano antes: ni aparece ni da error')
    for i, que, resultado, queda in (
            (1, 'cancelada a mano en medio', 'salteado: ya estaba cancelada o hecha', 'cancel'),
            (2, 'le llega un pedido nuevo en medio', 'salteado: cambió mientras corría', 10),
            (3, 'le cambian la recepción en medio', 'salteado: cambió mientras corría', 10),
            (4, 'bloqueada por otra sesión', 'salteado: bloqueada por otra sesión', 10),
            (6, 'sin cambios', 'guardado', 'cancel')):
        anotar(filas.get(outs[i].id) == resultado and estado(outs[i]) == queda,
               f'{que}: {filas.get(outs[i].id)}, queda {estado(outs[i])}')
    anotar(outs[5].id not in filas and estado(outs[5]) == 10,
           'le cancelan el preparo en medio: esta corrida no la toca')
    corrida, freno = correr('commit', t.salida)
    anotar(estado(outs[5]) == 'cancel' and estado(recs[5]) == 'cancel',
           'y la siguiente la limpia con la misma regla que las demás')
    anotar(estado(outs[2]) == 10, 'el pedido nuevo sigue sin tocarse')

    # Una recepción con dos salidas que caen en corridas distintas
    a = simples(t, 1, 6)
    rec = a.move_dest_ids
    b = linea(operacion(2, t.salida, t.transito), a.product_id, 4, [rec])
    rec.write({'product_uom_qty': 10})
    su_origen = linea(operacion(3, EXISTENCIAS, t.salida), a.product_id, 4, [b])
    fechar(a | b | rec | su_origen, VIEJA)
    cr.commit()
    correr('commit', t.salida)
    primera = [estado(m) for m in (a, b, rec)]
    su_origen.picking_id.action_cancel()
    cr.commit()
    correr('commit', t.salida)
    segunda = [estado(m) for m in (a, b, rec)]
    anotar(primera == ['cancel', 4, 4] and segunda == ['cancel'] * 3,
           f'dos salidas de una recepción en corridas distintas: {primera} y después {segunda}')

    # Otra persona escribe la línea después del control: chocan, se deshace y se reintenta
    outs = simples(t, 2)
    veces = []

    def choque(_corrida, punto, _tanda):
        if punto == 'antes_de_verificar':
            veces.append(1)
            if len(veces) == 1:
                raise psycopg2.errors.SerializationFailure('armado')
    corrida, freno = correr('commit', t.salida, choque)
    anotar(not freno and corrida.guardadas[0] == 2 and len(veces) == 2, 'un choque se deshace y se reintenta una vez')

    # Sólo lectura de verdad
    outs = simples(t, 1)
    antes = huella()
    corrida = Corrida(env, {'MODO': 'informe', 'SUCURSAL': str(t.salida), 'CARPETA': CARPETA})  # noqa: F821
    corrida.leer_parametros()
    corrida.poner_solo_lectura()
    corrida.planificar(t.salida)
    cr.execute("SELECT DISTINCT mode FROM pg_locks WHERE pid = pg_backend_pid() AND locktype <> 'virtualxid'")
    modos = {f[0] for f in cr.fetchall()}
    anotar(modos == {'AccessShareLock'}, f'bloqueos del informe mientras lee: {modos}')
    como_otro_usuario(lambda e: e['stock.move'].browse(outs.id).write({'product_uom_qty': 11}))
    como_otro_usuario(lambda e: e['stock.move'].browse(outs.id).write({'product_uom_qty': 10}))
    anotar(True, 'mientras el informe lee, otra sesión escribe la misma línea sin esperar')
    for nombre, intento in (
            ('SQL', lambda: cr.execute('UPDATE stock_move SET product_uom_qty = 1 WHERE id = %s', [outs.id])),
            ('el ORM', lambda: (outs.write({'product_uom_qty': 1}), su.flush_all())),
            ('aplicar()', lambda: corrida.aplicar(corrida.planificar(t.salida)[1])),
            ('SQL en la transacción siguiente', lambda: (cr.rollback(), cr.execute('DELETE FROM stock_move')))):
        try:
            with mute_logger('odoo.sql_db'):
                intento()
            anotar(False, f'escribir con {nombre} en sólo lectura no falló')
        except psycopg2.errors.ReadOnlySqlTransaction as error:
            anotar(True, f'escribir con {nombre} en sólo lectura falla: {str(error).strip()}')
        cr.rollback()
        su.invalidate_all(flush=False)
    corrida.sacar_solo_lectura()
    cr.execute('SHOW default_transaction_read_only')
    anotar(cr.fetchone()[0] == 'off', 'al terminar el informe la sesión vuelve a la normalidad')
    correr('commit', t.salida)


# ---------------------------------------------------------------- PASO=volumen

def armar_reposicion(t, lineas, azar, por_pedido=25):
    """Pedidos de reposición por las rutas reales: preparo, salida y recepción los crea Odoo."""
    from odoo.addons.stock.models.stock_rule import ProcurementGroup
    destino = su['stock.location'].browse(t.existencias)
    hechas, grupos = 0, []
    while hechas < lineas:
        grupo = su['procurement.group'].create({'name': f'ARMADO/{t.salida}/{hechas}'})
        grupos.append(grupo.id)
        pedidos = []
        for _i in range(min(por_pedido, lineas - hechas)):
            prod = su['product.product'].browse(azar.choice(t.surtido))
            pedidos.append(ProcurementGroup.Procurement(
                prod, azar.choice((1, 2, 3, 4, 6, 12)), prod.uom_id, destino, 'ARMADO 3911', grupo.name,
                destino.company_id or su.company,
                {'route_ids': su['stock.route'].browse(t.ruta), 'warehouse_id': destino.warehouse_id,
                 'group_id': grupo, 'date_planned': datetime(2026, 12, 10)}))
        su['procurement.group'].run(pedidos)
        hechas += len(pedidos)
        su.flush_all()
        cr.commit()
        su.invalidate_all()
    return Move.search([('group_id', 'in', grupos)])


def armar_crossdock(t, lineas, azar, por_pedido=25):
    hechas, todos = 0, Move
    while hechas < lineas:
        cross, entrega = operacion(402, ENTRADA, t.salida), operacion(313, t.salida, t.transito)
        llegada = operacion(t.tipo_recepcion, t.transito, t.existencias)
        for _i in range(min(por_pedido, lineas - hechas)):
            prod, cantidad = su['product.product'].browse(azar.choice(t.surtido)), azar.choice((1, 2, 3, 6))
            rec = linea(llegada, prod, cantidad, confirmar=False)
            out = linea(entrega, prod, cantidad, [rec], confirmar=False)
            todos |= rec | out | linea(cross, prod, cantidad, [out], confirmar=False)
            hechas += 1
        (llegada | entrega | cross).move_ids._action_confirm(merge=False)
        su.flush_all()
        cr.commit()
    return todos


def armar_tienda(t, lineas, azar):
    """Mezcla parecida a la del 24/12: anulaciones totales, parciales, preparos hechos en parte,
    pedidos nuevos, recepciones con dos salidas y productos repetidos."""
    inicio = time.time()
    t.surtido = azar.sample(PRODUCTOS, max(lineas // 2, 20))        # se repiten a propósito
    moves = armar_reposicion(t, int(lineas * 0.72), azar) | armar_crossdock(t, int(lineas * 0.28), azar)
    preparos = moves.filtered(lambda m: m.picking_type_id.id in (3, 402)).picking_id.sorted('id')
    nuevos = preparos[:max(len(preparos) // 12, 1)]
    fechar(moves, VIEJA)
    fechar(nuevos.move_ids, NUEVA)
    for p in preparos:
        en_wis(p)
    cuenta = defaultdict(int)
    for i, p in enumerate(preparos - nuevos):
        que = ('total', 'total', 'parcial', 'parcial', 'hecho en parte', 'en 0', 'en 0', 'viva')[i % 8]
        cuenta[que] += 1
        lineas_ = p.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        if que == 'hecho en parte':
            for m in lineas_[:len(lineas_) // 2]:
                hacer(m, m.product_uom_qty)
            p.move_ids.move_dest_ids._do_unreserve()
        if que == 'total':
            anular(p)
        elif que != 'viva':
            pedidas = defaultdict(float)
            for m in lineas_.filtered(lambda m: m.state not in ('done', 'cancel')):
                pedidas[m.product_id] += m.product_uom_qty
            if que == 'en 0':                       # todo menos una línea: la operación sigue viva
                pedidas.pop(next(iter(pedidas)))
            elif que == 'parcial':
                pedidas = {prod: max(c // 2, 1) for prod, c in pedidas.items()}
            anular(p, {prod: c for prod, c in pedidas.items() if c})
        cr.commit()
    # Recepciones alimentadas por dos salidas: se juntan pares de recepciones del mismo producto
    su.invalidate_all()
    por_producto = defaultdict(list)
    for m in moves.filtered(lambda m: m.location_id.id == t.salida and len(m.move_dest_ids) == 1
                            and m.state not in ('done', 'cancel')):
        por_producto[m.product_id.id].append(m)
    pares = 0
    for salidas in por_producto.values():
        if len(salidas) < 2 or pares >= lineas // 12:
            continue
        a, b = salidas[:2]
        rec, sobra = a.move_dest_ids, b.move_dest_ids
        if rec == sobra or rec.quantity or sobra.quantity:
            continue
        rec.write({'product_uom_qty': rec.product_uom_qty + sobra.product_uom_qty})
        b.write({'move_dest_ids': [(6, 0, rec.ids)]})
        sobra._action_cancel()
        pares += 1
    su.flush_all()
    cr.commit()
    print(f'   armada {t.salida}: {len(moves)} movimientos, {len(preparos)} preparos {dict(cuenta)}, '
          f'{len(nuevos)} nuevos, {pares} recepciones con dos salidas, {time.time() - inicio:.0f} s', flush=True)
    return moves


def grupos_intactos(t):
    """Lo que tiene que quedar igual, sin fechas de modificación: web, mayoristas, otras tiendas,
    preparos, lo que está en Tránsito y las salidas de pedidos nuevos."""
    def suma(filtro, args=()):
        cr.execute(f"""SELECT count(*), sum(m.product_uom_qty), sum(m.quantity), md5(string_agg(
            concat_ws('|', m.id, m.state, m.product_uom_qty, m.quantity), ',' ORDER BY m.id))
            FROM stock_move m WHERE {filtro}""", args)
        return cr.fetchone()
    datos = {
        'web y mayoristas': suma('m.picking_type_id IN (309, 400, 351, 401)'),
        'preparos': suma('m.picking_type_id IN (3, 402)'),
        'otras Salidas': suma("""m.picking_type_id IN (2, 313) AND m.location_id <> %s""", [t.salida]),
        'recepciones de otras tiendas': suma("""m.location_id <> %s AND m.location_id IN
            (SELECT id FROM stock_location WHERE usage = 'transit')""", [t.transito]),
        'salidas de pedidos nuevos': suma("""m.location_id = %s AND EXISTS (
            SELECT 1 FROM stock_move_move_rel r JOIN stock_move o ON o.id = r.move_orig_id
              JOIN stock_picking p ON p.id = o.picking_id
             WHERE r.move_dest_id = m.id AND p.create_date >= '2026-12-24 20:07:00')""", [t.salida]),
        'salidas con algo hecho en el origen': suma("""m.location_id = %s AND EXISTS (
            SELECT 1 FROM stock_move_move_rel r JOIN stock_move o ON o.id = r.move_orig_id
             WHERE r.move_dest_id = m.id AND o.state = 'done')""", [t.salida]),
    }
    cr.execute("""SELECT count(*), sum(quantity), sum(reserved_quantity) FROM stock_quant WHERE location_id IN
                  (SELECT id FROM stock_location WHERE usage = 'transit' OR complete_name LIKE 'POLO/%%')""")
    datos['stock en POLO y en Tránsito'] = cr.fetchone()
    cr.execute('SELECT count(*), max(id) FROM wis_envio_log')
    datos['envíos a WIS'] = cr.fetchone()
    cr.rollback()
    return datos


def correr_completo(t):
    """informe, prueba, commit y commit otra vez, comparando antes y después."""
    antes, intactos = huella(), grupos_intactos(t)
    informe, freno = correr('informe', t.salida)
    anotar(not freno and huella() == antes, f'informe no deja ningún cambio {freno or ""}')
    prueba, freno = correr('prueba', t.salida)
    anotar(not freno and huella() == antes, f'prueba no deja ningún cambio {freno or ""}')
    cr.execute("SELECT now() AT TIME ZONE 'UTC'")
    desde = cr.fetchone()[0]
    commit, freno = correr('commit', t.salida)
    cr.rollback()
    cr.execute("""SELECT (SELECT count(*) FROM stock_warehouse_orderpoint WHERE write_date >= %s),
                         (SELECT count(*) FROM reorden_recalculo_pendiente WHERE create_date >= %s)""", [desde, desde])
    print('   reglas recalculadas en el momento: %s · recálculos encolados: %s' % cr.fetchone())
    anotar(not freno and commit.guardadas[0] == informe.plan['n'], f'commit guarda todo lo planeado {freno or ""}')
    anotar(decisiones(informe) == decisiones(prueba, 'resultado') == decisiones(commit, 'resultado'),
           f'los tres modos deciden lo mismo: {len(decisiones(informe))} líneas entre salidas y recepciones')
    for nombre, valor in grupos_intactos(t).items():
        anotar(valor == intactos[nombre], f'queda igual: {nombre} ({valor[0]} registros)')
    despues = huella()
    otra, freno = correr('commit', t.salida)
    anotar(not freno and not otra.guardadas[0] and huella() == despues, f'repetir no cambia nada {freno or ""}')
    for corrida, nombre in ((prueba, 'prueba'), (commit, 'commit')):
        n, s = corrida.guardadas[0], corrida.segundos
        if n:
            recs = sum(1 for f in leer_csv(corrida, 'resultado') if f['paso'] == 'recepcion' and f['accion'] != 'nada')
            print(f'   {nombre}: {n} salidas y {recs} recepciones en {s:.1f} s · {60 * (n + recs) / s:.0f} líneas '
                  f'por minuto contando las dos · 118.200 líneas serían {118200 * s / (n + recs) / 60:.0f} min · '
                  f'{corrida.consultas / (n + recs):.1f} consultas por línea')
    return informe


def paso_volumen():
    azar = random.Random(3911)
    grande, chica = (Tienda(int(s)) for s in (os.environ.get('TIENDAS') or '426,456').split(','))
    lineas = int(os.environ.get('LINEAS') or 2900)
    for t, n in ((grande, lineas), (chica, max(lineas // 8, 40))):
        print(f'== Armado de {n} cadenas en la Salida {t.salida}', flush=True)
        armar_tienda(t, n, azar)
    armar_ajenos(grande)
    cr.commit()
    correr_completo(grande)


# ---------------------------------------------------------------- PASO=cortes

def simples(t, n, cantidad=10):
    """`n` cadenas viejas sin preparo: (salidas)."""
    outs = Move
    for _i in range(n):
        prod = producto()
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, cantidad)
        outs |= linea(operacion(2, t.salida, t.transito), prod, cantidad, [rec])
    fechar(outs | outs.move_dest_ids, VIEJA)
    cr.commit()
    return outs


def csv_contra_base(corrida):
    """Diferencias entre lo que dice el CSV y lo que hay en la base. «Por guardar» no afirma nada."""
    ultimo = {}
    with open(ruta_resultado(corrida), encoding='utf-8') as archivo:
        for f in csv.DictReader(archivo):
            if f['paso'] in ('salida', 'recepcion') and f['resultado'] != 'por guardar':
                ultimo[int(f['move_id'])] = (f['resultado'], f['accion'])
    su.invalidate_all()
    return [(i, dijo) for i, (dijo, accion) in ultimo.items() if accion == 'cancelar'
            and (Move.browse(i).state == 'cancel') != (dijo == 'guardado')], ultimo


def paso_cortes():
    t = Tienda(int(os.environ.get('SUCURSAL_CORTES') or 433))
    print(f'== Cortes en {t.salida}')
    tandas_de(2)

    def interrumpir(_c):
        raise KeyboardInterrupt()

    def senal(cual):
        return lambda _c: os.kill(os.getpid(), cual)

    def en(punto_, como, en_tanda=2):
        return lambda c, punto, tanda: como(c) if (punto, tanda) == (punto_, en_tanda) else None

    def disco_lleno(veces, a_medias):
        """Falla las próximas `veces` escrituras; `a_medias` deja antes un pedazo escrito."""
        def romper(c):
            original, cuenta = c.resultado.escribir_en_disco, []

            def escribir(datos):
                if len(cuenta) < veces:
                    cuenta.append(1)
                    if a_medias:
                        original(datos[:len(datos) // 2])
                    raise OSError(errno.ENOSPC, 'No space left on device (simulado)')
                return original(datos)
            c.resultado.escribir_en_disco = escribir
        return romper

    antes, despues = 'antes_de_guardar', 'despues_de_guardar'
    # nombre, dónde, qué pasa, tandas que tienen que quedar guardadas, código de salida
    for nombre, punto, como, guardadas, codigo in (
            ('Ctrl-C antes de guardar', antes, interrumpir, 1, 2),
            ('Ctrl-C después de guardar', despues, interrumpir, 2, 2),
            ('Ctrl-C de verdad después de guardar', despues, senal(signal.SIGINT), 2, 2),
            ('se cierra la sesión (SIGHUP) después de guardar', despues, senal(signal.SIGHUP), 2, 2),
            ('kill (SIGTERM) antes de guardar', antes, senal(signal.SIGTERM), 1, 2),
            ('disco lleno al anotar «por guardar»', 'antes_de_verificar', disco_lleno(1, False), 1, 2),
            ('disco lleno a mitad de anotar «por guardar»', 'antes_de_verificar', disco_lleno(1, True), 1, 2),
            ('error al confirmar, y después se puede', despues, disco_lleno(1, False), 2, 2),
            ('error a mitad de confirmar, y después se puede', despues, disco_lleno(1, True), 2, 2),
            ('disco lleno del todo después de guardar', despues, disco_lleno(99, True), 2, 3)):
        simples(t, 6)
        conteo = conteo_sql(t.salida)[0]
        corrida, freno = correr('commit', t.salida, en(punto, como))
        distintas, ultimo = csv_contra_base(corrida)
        quedan = conteo_sql(t.salida)[0]
        anotar(freno and corrida.codigo == codigo and not distintas and conteo - quedan == guardadas * 2
               and not candados(), f'{nombre}: {conteo - quedan} líneas guardadas en la base, el CSV coincide '
               f'({len(ultimo)} filas), código {getattr(corrida, "codigo", 0)}')
        # La vuelta atrás tiene que resolver también lo que quedó «por guardar» sin confirmar.
        vuelta, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(corrida))
        anotar(not freno and conteo_sql(t.salida)[0] == conteo and vuelta.guardadas[0] == guardadas * 2,
               f'{nombre}: la vuelta repone {vuelta.guardadas[0]} líneas mirando la base {freno or ""}')
        tandas_de(200)
        correr('commit', t.salida)
        tandas_de(2)

    tandas_de(200)
    probar_sigkill()


# Dónde se mata, y cuántas tandas de 2 quedan guardadas: el caso de QA, 6 salidas de 5 u.
MUERTES = {'antes_de_guardar': 1, 'despues_de_guardar': 2, 'a_mitad_de_anotar': 1, 'a_mitad_de_confirmar': 2}
# Lo mismo perdiendo la conexión: tandas guardadas, código de salida y lo que tiene que decir el CSV
# de la tanda 2. En la última tampoco se le puede preguntar a la base si guardó.
CONEXIONES = {'conexion antes_de_bloquear': (1, 2, 'deshecho'), 'conexion antes_de_guardar': (1, 2, 'deshecho'),
              'conexion en_el_commit': (2, 2, 'guardado'),
              'sin_base en_el_commit': (2, 3, 'SIN CONFIRMAR: mirar en la base')}


def paso_morir_vuelta(salida, al_llegar):
    """Una vuelta atrás que muere."""
    datos = {'SUCURSAL': str(salida), 'CARPETA': os.path.join(CARPETA, 'informe'), 'RESULTADO': os.environ['VUELTA_MORIR']}
    os.makedirs(datos['CARPETA'])
    informe = CorridaVuelta(env, datos)  # noqa: F821
    informe.correr()
    corrida = CorridaVuelta(env, dict(  # noqa: F821
        datos, MODO='commit', CARPETA=CARPETA, LIMITE_U=str(informe.plan['u']), ESPERADO_LINEAS=str(informe.plan['n']),
        ESPERADO_U=str(informe.plan['u']), MARGEN_PCT='0', CONFIRMAR=f'VOLVER-{salida}'))
    corrida.al_llegar = al_llegar
    vns['_limpieza']['terminar'](corrida)


def paso_morir():
    """Corre en un proceso aparte que se mata a sí mismo con SIGKILL en la tanda 2."""
    momento, salida = os.environ['MOMENTO'], int(os.environ['SUCURSAL_MORIR'])
    tandas_de(2)

    def matar():
        os.kill(os.getpid(), signal.SIGKILL)

    def al_llegar(c, punto, tanda):
        if tanda == 2 and punto == momento:
            matar()
        if tanda == 2 and momento.startswith('conexion') and momento.endswith(f' {punto}'):
            c.al_llegar = None
            otra_sesion('SELECT pg_terminate_backend(%s)', [cr._cnx.get_backend_pid()])
        if (tanda, momento) == (2, f'congelar {punto}'):        # deja de responder, con la conexión y el candado vivos
            os.kill(os.getpid(), signal.SIGSTOP)
        if momento.startswith('disco ') and (tanda, punto) == (2, momento.split()[1]):
            def sin_lugar(datos):           # y sigue lleno: ni el cierre entra
                original_(datos[:len(datos) // 2])
                raise OSError(errno.ENOSPC, 'No space left on device (simulado)')
            original_, c.resultado.escribir_en_disco = c.resultado.escribir_en_disco, sin_lugar
        if (tanda, punto) == (2, 'antes_de_guardar') and momento.endswith('en_el_commit'):
            def commit_sin_respuesta():         # llega a la base, y la respuesta se pierde
                original()
                otra_sesion('SELECT pg_terminate_backend(%s)', [cr._cnx.get_backend_pid()])
                raise psycopg2.OperationalError('server closed the connection unexpectedly')
            original, c.cr.commit = c.cr.commit, commit_sin_respuesta
            if momento.startswith('sin_base'):
                c.estado_transaccion = lambda _t: None
        if (tanda, punto) == (2, {'a_mitad_de_anotar': 'antes_de_verificar',
                                  'a_mitad_de_confirmar': 'despues_de_guardar'}.get(momento)):
            original = c.resultado.escribir_en_disco

            def a_medias(datos):
                original(datos[:len(datos) * 2 // 3])
                matar()
            c.resultado.escribir_en_disco = a_medias
    while True:                                     # comparten el candado: se espera el turno
        cr.execute('SELECT pg_try_advisory_lock(3874001)')
        if cr.fetchone()[0]:
            break
        cr.rollback()
        time.sleep(0.5)
    if os.environ.get('VUELTA_MORIR'):
        return paso_morir_vuelta(salida, al_llegar)
    n, u = conteo_sql(salida)
    corrida = Corrida(env, {'MODO': 'commit', 'SUCURSAL': str(salida), 'CARPETA': CARPETA, 'LIMITE_U': '1000',  # noqa: F821
                            'ESPERADO_LINEAS': str(n), 'ESPERADO_U': str(u), 'MARGEN_PCT': '0'})
    corrida.al_llegar = al_llegar
    ns['terminar'](corrida)                         # el final de verdad del script, con su código


def probar_sigkill():
    tiendas = dict(zip([*MUERTES, *CONEXIONES], (Tienda(s) for s in (438, 439, 440, 441, 442, 443, 444, 445))))
    conteos, carpetas, procesos = {}, {}, {}
    for momento, t in tiendas.items():
        simples(t, 6, 5)
        conteos[momento] = conteo_sql(t.salida)[0]
        carpetas[momento] = os.path.join(CARPETA, f'morir_{momento}_{time.time_ns()}')
        os.makedirs(carpetas[momento])
    cr.rollback()
    for momento, t in tiendas.items():
        salidas = open(os.path.join(carpetas[momento], 'pantalla.txt'), 'w')
        procesos[momento] = subprocess.Popen(
            [sys.executable, sys.argv[0], 'shell', '-c', config.rcfile, '-d', base, '--no-http', '--log-level=error'],
            stdin=open(os.path.join(SCRIPTS, 'probar_limpiar_salidas_tienda.py')), stdout=salidas,
            stderr=subprocess.DEVNULL, env=dict(os.environ, PASO='morir', MOMENTO=momento,
                                                SUCURSAL_MORIR=str(t.salida), CARPETA=carpetas[momento]))
    codigos = {momento: proceso.wait(300) for momento, proceso in procesos.items()}
    for momento, t in tiendas.items():
        codigo = codigos[momento]
        guardadas = conteos[momento] - conteo_sql(t.salida)[0]
        rutas = glob.glob(os.path.join(carpetas[momento], '*_resultado.csv'))
        with open(rutas[-1], 'rb') as archivo:
            cortada = not archivo.read().endswith(b'\r\n')
        if momento in CONEXIONES:
            tandas, esperado, dijo = CONEXIONES[momento]
            with open(rutas[-1], encoding='utf-8') as archivo:
                filas = [f for f in csv.DictReader(archivo) if f['paso'] == 'salida' and f['resultado'] != 'por guardar']
            with open(os.path.join(carpetas[momento], 'pantalla.txt')) as archivo:
                pantalla = archivo.read()
            anotar(codigo == esperado and guardadas == tandas * 2 and not candados() and 'Traceback' not in pantalla
                   and {f['resultado'] for f in filas if f['tanda'] == '2'} == {dijo}
                   and sum(f['resultado'] == 'no se llegó' for f in filas) == 2,
                   f'se pierde la conexión, {momento}: código {codigo}, {guardadas} líneas guardadas, la tanda 2 dice '
                   f'«{dijo}», 2 no se llegó. {[l for l in pantalla.splitlines() if "FRENO" in l]}')
        else:
            anotar(codigo == -signal.SIGKILL and guardadas == MUERTES[momento] * 2 and not candados()
                   and cortada == momento.startswith('a_mitad'),
                   f'SIGKILL {momento}: murió ({codigo}), {guardadas} líneas guardadas en la base, última fila '
                   f'{"cortada" if cortada else "entera"}, candado suelto')
        vuelta, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=rutas[-1])
        anotar(not freno and vuelta.guardadas[0] == guardadas and conteo_sql(t.salida)[0] == conteos[momento],
               f'{momento}: la vuelta reconoce sola {vuelta.guardadas[0]} guardadas y las repone {freno or ""}')
        correr('commit', t.salida)


# ---------------------------------------------------------------- PASO=vuelta

# Todos los campos guardados se comparan, salvo estos. Los vínculos y a qué operación pertenece la línea
# se comparan aparte, llevados a los números de antes.
NO_COMPARAR = {
    'stock_move': {
        'id': 'número nuevo', 'picking_id': 'se compara aparte', 'reference': 'es el nombre de la operación',
        'write_uid': 'última modificación', 'write_date': 'última modificación'},
    'stock_picking': {
        'id': 'número nuevo', 'name': 'número nuevo', 'write_uid': 'última modificación',
        'write_date': 'última modificación'}}


def estructura(t, movimientos=None, operaciones=None):
    """Lo abierto de la Salida y del Tránsito: {movimiento de antes: {campo: valor}}, línea y operación."""
    movimientos, operaciones = movimientos or {}, operaciones or {}
    cr.rollback()
    cr.execute("""
        SELECT m.id, m.picking_id, to_jsonb(m) AS linea, to_jsonb(p) AS operacion,
               ARRAY(SELECT r.move_orig_id FROM stock_move_move_rel r WHERE r.move_dest_id = m.id) AS origenes,
               ARRAY(SELECT r.move_dest_id FROM stock_move_move_rel r WHERE r.move_orig_id = m.id) AS destinos
          FROM stock_move m JOIN stock_picking p ON p.id = m.picking_id
         WHERE m.location_id IN (%s, %s) AND m.state NOT IN ('done', 'cancel')""", [t.salida, t.transito])
    mover = lambda ids: tuple(sorted(movimientos.get(i, i) for i in ids))
    todo = {}
    for f in cr.dictfetchall():
        campos = {f'linea.{k}': v for k, v in f['linea'].items() if k not in NO_COMPARAR['stock_move']}
        campos.update({f'operacion.{k}': v for k, v in f['operacion'].items() if k not in NO_COMPARAR['stock_picking']})
        campos.update(operacion=operaciones.get(f['picking_id'], f['picking_id']), origenes=mover(f['origenes']),
                      destinos=mover(f['destinos']))
        todo[movimientos.get(f['id'], f['id'])] = campos
    return todo


def reemplazos(vueltas):
    """Lo repuesto llevado a los números de antes: ({línea: original}, {operación: original})."""
    movimientos, operaciones = {}, {}
    for vuelta in vueltas:
        if not hasattr(vuelta, 'resultado'):        # frenó antes de escribir
            continue
        for f in leer_csv(vuelta, 'resultado'):
            if f['move_id_nuevo']:
                viejo, op = int(f['move_id']), int(f['picking_id'])
                movimientos[int(f['move_id_nuevo'])] = movimientos.get(viejo, viejo)
                operaciones[int(f['picking_id_nuevo'])] = operaciones.get(op, op)
    return movimientos, {n: v for n, v in operaciones.items() if n != v}


def volver_y_comparar(t, limpiezas, antes, conteo, primera, al_volver=None):
    """Informe, prueba y commit de cada vuelta, repetición, y una limpieza nueva."""
    vueltas = []
    for limpieza in limpiezas:
        ruta, limpia = ruta_resultado(limpieza), huella()
        for modo in ('informe', 'prueba'):
            corrida, freno = correr(modo, t.salida, clase=CorridaVuelta, RESULTADO=ruta)
            anotar(not freno and huella() == limpia, f'vuelta, {modo} no deja ningún cambio {freno or ""}')
        vuelta, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta)
        vueltas.append(vuelta)
        anotar(not freno and not vuelta.falta and vuelta.guardadas[0] == limpieza.guardadas[0] and not vuelta.resumen,
               f'vuelta, commit repone las {vuelta.guardadas[0]} líneas, {vuelta.guardadas[1]:g} u., '
               f'en {getattr(vuelta, "segundos", 0):.1f} s {freno or vuelta.falta}')
    if al_volver:                       # antes de limpiar otra vez
        al_volver(vueltas)
    movimientos, operaciones = reemplazos(vueltas)
    ahora, sin_copiar = estructura(t, movimientos, operaciones), defaultdict(int)
    ops_nuevas = set(operaciones.values())
    for i in set(movimientos.values()) & antes.keys() & ahora.keys():
        # En lo creado, sólo puede diferir lo que está en la lista de lo que no se copia, y se dice cuánto.
        for tabla, prefijo in (('stock_move', 'linea'), ('stock_picking', 'operacion')):
            if tabla == 'stock_move' or antes[i]['operacion'] in ops_nuevas:
                for c in ns['NO_COPIAR'][tabla]:
                    valores = antes[i].get(f'{prefijo}.{c}'), ahora[i].get(f'{prefijo}.{c}')
                    if valores[0] != valores[1]:
                        sin_copiar[f'{prefijo}.{c}'] += 1
                        ahora[i][f'{prefijo}.{c}'] = valores[0]
    if sin_copiar:
        print(f'      no se copiaron, como dice la lista: {dict(sin_copiar)}')
    distintas = [i for i in antes.keys() | ahora.keys() if antes.get(i) != ahora.get(i)]
    campos = len(next(iter(antes.values()), ()))
    anotar(not distintas, f'vuelta: los {len(antes)} movimientos abiertos quedan iguales en los {campos} campos de la '
           f'línea y su operación, vínculos incluidos; {len(movimientos)} con id nuevo, {len(distintas)} distintos')
    por_campo = defaultdict(int)
    for i in distintas:
        a, b = antes.get(i, {}), ahora.get(i, {})
        for k in a.keys() | b.keys():
            por_campo[k] += a.get(k) != b.get(k)
    if distintas:
        print('      por campo:', {k: n for k, n in por_campo.items() if n})
    for i in distintas[:3]:
        a, b = antes.get(i, {}), ahora.get(i, {})
        print(f'      {i}:', [(k, a.get(k), b.get(k)) for k in a.keys() | b.keys() if a.get(k) != b.get(k)][:8])
    anotar(conteo_por_motivo(t.salida) == conteo, 'vuelta: el conteo por motivo vuelve a dar lo mismo')
    repuesta = huella()
    for limpieza in limpiezas:
        otra, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(limpieza))
        anotar(not freno and not otra.falta and not otra.guardadas[0] and huella() == repuesta,
               f'vuelta repetida: no repone nada {freno or otra.falta}')
    nueva, freno = correr('commit', t.salida)
    viejas = {(str(movimientos.get(int(i), int(i))),) + resto for i, *resto in
              [(d[0], *d[1:]) for d in decisiones(nueva)] for resto in [tuple(resto)]}
    anotar(not freno and viejas == primera, f'una limpieza nueva decide lo mismo que la primera: {len(viejas)} líneas')
    return nueva


def ida_y_vuelta(t):
    antes, conteo = estructura(t), conteo_por_motivo(t.salida)
    limpieza, freno = correr('commit', t.salida)
    anotar(not freno and limpieza.guardadas[0] > 0, f'limpieza: {limpieza.guardadas[0]} líneas {freno or ""}')
    return volver_y_comparar(t, [limpieza], antes, conteo, decisiones(limpieza))


def paso_vuelta():
    t = Tienda(int(os.environ.get('SUCURSAL_VUELTA') or 435))
    otra = Tienda(436 if t.salida != 436 else 435)
    print(f'== Vuelta atrás en {t.salida}')
    for propaga in (False, True):               # todos los casos, no sólo cadenas simples
        armar_casos(t, propaga)
        for hermana in (False, True):
            armar_viva(t, propaga, hermana)
    su.flush_all()
    # Fechas, contacto, documento, prioridad y descripción distintos en cada uno
    cr.execute("""
        UPDATE stock_move SET date = '2026-12-01'::timestamp + id %% 50 * interval '1 hour',
               date_deadline = '2026-12-20'::timestamp + id %% 7 * interval '1 day', origin = 'DOC/' || id,
               partner_id = (SELECT min(id) FROM res_partner) + id %% 3, priority = (id %% 2)::text,
               description_picking = 'descripción ' || id, reservation_date = '2026-12-05', sequence = 10 + id %% 5
         WHERE location_id IN (%s, %s) AND state NOT IN ('done', 'cancel')""", [t.salida, t.transito])
    cr.execute("""
        UPDATE stock_picking p SET scheduled_date = (SELECT min(m.date) FROM stock_move m WHERE m.picking_id = p.id
                                                        AND m.state NOT IN ('done', 'cancel')),
               date_deadline = (SELECT min(m.date_deadline) FROM stock_move m WHERE m.picking_id = p.id), origin = 'OP/' || id, priority = (id %% 2)::text,
               partner_id = (SELECT min(id) FROM res_partner) + id %% 4, note = '<p>nota ' || id || '</p>',
               user_id = (SELECT min(id) FROM res_users WHERE active)
         WHERE EXISTS (SELECT 1 FROM stock_move m WHERE m.picking_id = p.id AND m.location_id IN (%s, %s))""",
               [t.salida, t.transito])
    su.invalidate_all()
    abiertas = Move.search([('location_id', 'in', (t.salida, t.transito)), ('state', 'not in', ('done', 'cancel'))])
    su.add_to_compute(abiertas._fields['delay_alert_date'], abiertas)       # depende de las fechas de arriba
    su.flush_all()
    cr.commit()
    tandas_de(7)
    nueva_limpieza = ida_y_vuelta(t)
    cr.execute("""SELECT DISTINCT c.name FROM res_partner c WHERE c.name <> '' AND c.id IN (
                   SELECT partner_id FROM stock_move WHERE location_id IN (%s, %s) UNION
                   SELECT p.partner_id FROM stock_picking p JOIN stock_move m ON m.picking_id = p.id
                    WHERE m.location_id IN (%s, %s))""", [t.salida, t.transito] * 2)
    personas = [f[0] for f in cr.fetchall()]
    texto = ''.join(open(r, encoding='utf-8').read() for r in glob.glob(os.path.join(CARPETA, 'corrida_*', '*.csv'))
                    if f'_{t.salida}_' in r and os.path.getmtime(r) > INICIO)
    anotar(len(personas) > 2 and not [p for p in personas + ['DOC/', 'OP/', 'descripción ', '<p>nota'] if p in texto],
           f'los CSV no llevan contacto, documento de origen, descripción ni nota ({len(texto)} letras revisadas)')
    borrada = next(int(f['move_id']) for f in leer_csv(nueva_limpieza, 'resultado')
                   if f['paso'] == 'salida' and f['accion'] == 'cancelar' and f['resultado'] == 'guardado')
    como_otro_usuario(lambda e: e['stock.move'].browse(borrada).unlink())
    vuelta, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(nueva_limpieza))
    porque = {int(f['move_id']): f['detalle'] for f in leer_csv(vuelta, 'plan') if f['resultado'] == 'no se repone'}
    anotar(not freno and f'ya no existe: movimiento {borrada}' in porque.get(borrada, '')
           and 0 < vuelta.guardadas[0] < nueva_limpieza.guardadas[0],
           f'la línea cancelada ya no está: esa cadena no se repone y se informa; repone {vuelta.guardadas[0]} '
           f'de {nueva_limpieza.guardadas[0]} {freno or ""}')
    correr('commit', t.salida)

    outs = simples(t, 8)
    conteo = conteo_sql(t.salida)[0]
    limpieza, _f = correr('commit', t.salida)
    ruta, limpia = ruta_resultado(limpieza), huella()

    def frena(nombre, parte, modo='commit', salida=t.salida, **extra):
        extra.setdefault('RESULTADO', ruta)
        _c, freno = correr(modo, salida, clase=CorridaVuelta, **extra)
        anotar(bool(freno) and parte.lower() in freno.lower() and huella() == limpia and not candados(),
               f'vuelta, {nombre}: {freno}')

    def copia(nombre, cambio, con_plan=False):
        destino = os.path.join(CARPETA, f'{time.time_ns()}_{nombre}_resultado.csv')
        if con_plan:
            shutil.copy(ruta.replace('_resultado', '_plan'), destino.replace('_resultado', '_plan'))
        with open(ruta, encoding='utf-8', newline='') as archivo:
            texto = cambio(archivo.read())
        with open(destino, 'w', encoding='utf-8', newline='') as archivo:
            archivo.write(texto)
        return destino

    def reencadenar(texto, cambio):
        """Un CSV coherente pero de otro origen: se rehace la cadena, como haría otra base."""
        filas, huella_ = list(csv.reader(texto.splitlines())), ''
        ruta_ = os.path.join(CARPETA, f'{time.time_ns()}.tmp')
        with open(ruta_, 'w', encoding='utf-8', newline='') as archivo:
            escritor = csv.writer(archivo)
            escritor.writerow(filas[0])
            for f in filas[1:]:
                f = [cambio(v) for v in f[:-1]]
                huella_ = ns['Registro'].encadenar(huella_, f)
                escritor.writerow(f + [huella_])
        with open(ruta_, encoding='utf-8', newline='') as archivo:
            return archivo.read()

    lineas = lambda texto: texto.splitlines(keepends=True)
    frena('modo desconocido', 'modo desconocido', 'volver')
    frena('sin tienda', 'exige una SUCURSAL', 'informe', SUCURSAL=None)
    frena('SUCURSAL con «²»', 'un solo id', 'informe', SUCURSAL='45²')
    frena('sin CSV', 'falta RESULTADO', RESULTADO='/no/existe.csv')
    frena('commit sin CONFIRMAR', 'exige CONFIRMAR', CONFIRMAR=None)
    frena('CONFIRMAR de otra tienda', 'exige CONFIRMAR', CONFIRMAR=f'VOLVER-{otra.salida}')
    frena('CSV de otra tienda', 'es de la Salida', salida=otra.salida, CONFIRMAR=f'VOLVER-{otra.salida}')
    frena('CSV de otra base', 'es de otra base', RESULTADO=copia('otra_base', lambda x: reencadenar(
        x, lambda v: v.replace(base, 'bots_otra'))))
    frena('CSV cortado, sin su plan', 'Copiá al lado el _plan.csv', RESULTADO=copia('medio', lambda x: x[:len(x) // 2]))
    for nombre_, cambio_ in (('CSV cortado a mitad de una fila', lambda x: x[:len(x) // 4]),
                             ('CSV sin las últimas filas', lambda x: ''.join(lineas(x)[:6]))):
        aparte = os.path.join(CARPETA, f'aparte_{time.time_ns()}')      # sin otro CSV que lo explique
        os.makedirs(aparte)
        corta = copia('corto', cambio_, con_plan=True)
        for r in (corta.replace('_resultado', '_plan'), corta):
            r = shutil.move(r, aparte)
        frena(nombre_, 'sin explicación', RESULTADO=r, ACEPTAR_SIN_REPONER=0)
    frena('CSV vacío', 'no es un CSV', RESULTADO=copia('vacio', lambda x: ''))
    frena('CSV con una cantidad cambiada', 'fue cambiado', RESULTADO=copia(
        'cambiado', lambda x: x.replace(',cancelar,sin origen vivo,', ',bajar,sin origen vivo,', 1)))
    frena('CSV con una fila menos', 'fue cambiado', RESULTADO=copia(
        'menos', lambda x: ''.join(lineas(x)[:3] + lineas(x)[4:])))
    frena('el plan en lugar del resultado', 'no es el resultado', RESULTADO=ruta.replace('_resultado', '_plan'))
    prueba, _f = correr('prueba', otra.salida)
    frena('CSV de una prueba', 'no es el resultado de una limpieza guardada', salida=otra.salida,
          CONFIRMAR=f'VOLVER-{otra.salida}', RESULTADO=ruta_resultado(prueba))
    frena('fuera de hora', 'commit corre de', hora='12:00')
    frena('tope superado', 'el tope es 79', LIMITE_U=79)
    frena('conteo distinto', 'se esperaban 7', ESPERADO_LINEAS=7)
    with env.registry.cursor() as cron:  # noqa: F821
        su(cr=cron)['stock.picking']._forum_tomar_candado()
        cron.commit()
        _c, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta)
        anotar('candado' in (freno or ''), f'vuelta, candado tomado por el cron 86: {freno}')
        su(cr=cron)['stock.picking']._forum_soltar_candado()

    # Corte a mitad de camino, y se retoma
    tandas_de(3)

    def cortar(_c, punto, tanda):
        if (punto, tanda) == ('despues_de_guardar', 2):
            raise KeyboardInterrupt()
    corrida, freno = correr('commit', t.salida, cortar, clase=CorridaVuelta, RESULTADO=ruta)
    a_medias = conteo_sql(t.salida)[0]
    anotar(freno and corrida.guardadas[0] == 6 and a_medias == conteo - 2, f'vuelta cortada: repuso 6 de 8. {freno}')
    corrida, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta)
    anotar(not freno and corrida.guardadas[0] == 2 and conteo_sql(t.salida)[0] == conteo,
           f'vuelta retomada: repone las 2 que faltaban {freno or ""}')

    # Cambios de otra persona entre la limpieza y la vuelta: se saltea esa cadena entera
    correr('commit', t.salida)
    tandas_de(200)
    prod = producto()
    rec_doble = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
    dobles = Move.union(*[linea(operacion(2, t.salida, t.transito), prod, q, [rec_doble]) for q in (6, 4)])
    fechar(rec_doble | dobles, VIEJA)
    recortadas = Move
    preparos = Move
    for _i in range(3):
        prod = producto()
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
        out = linea(operacion(2, t.salida, t.transito), prod, 10, [rec])
        pick = linea(operacion(3, EXISTENCIAS, t.salida), prod, 10, [out])
        en_wis(pick.picking_id)
        fechar(out | rec | pick, VIEJA)
        anular(pick.picking_id, {prod: 6})
        recortadas |= out
        preparos |= pick
    viva, salida_viva = armar_viva(t, False, True)
    outs = simples(t, 3)
    su.flush_all()
    cr.commit()
    limpieza, freno = correr('commit', t.salida)
    ruta = ruta_resultado(limpieza)
    anotar(not freno and limpieza.guardadas[0] == 9, f'limpieza para los cambios en el medio: {limpieza.guardadas[0]}')
    como_otro_usuario(lambda e: e['stock.move'].browse(recortadas[0].id).write({'product_uom_qty': 3}))
    como_otro_usuario(lambda e: e['stock.move'].browse(recortadas[1].id).move_dest_ids.write({'product_uom_qty': 5}))
    como_otro_usuario(lambda e: e['stock.move'].browse(preparos[2].id).write({'product_uom_qty': 2}))
    como_otro_usuario(lambda e: e['stock.move'].browse(dobles[1].id).write({'propagate_cancel': True}))
    # El cron 86 de verdad, sobre la recepción que quedó viva con una salida ya hecha
    como_otro_usuario(lambda e: e['stock.picking'].browse(viva.picking_id.id)._forum_autoconfirmar())

    def en_medio(_c, punto, _tanda):
        if punto == 'antes_de_bloquear':
            otra_sesion('UPDATE stock_move SET write_date = now(), procure_method = %s WHERE id = %s',
                        ['make_to_order', un_id])
    un_id = outs[0].id
    vuelta, freno = correr('commit', t.salida, en_medio, clase=CorridaVuelta, RESULTADO=ruta)
    porque = {int(f['move_id']): f['detalle'] for f in leer_csv(vuelta, 'plan') if f['resultado'] == 'no se repone'}
    hecho = {int(f['move_id']): f['resultado'] for f in leer_csv(vuelta, 'resultado')}
    for nombre, moves in (('le cambiaron la salida', recortadas[0]), ('le cambiaron la recepción', recortadas[1]),
                          ('le cambiaron el preparo', recortadas[2]), ('una de sus dos salidas', dobles),
                          ('el cron 86 ya confirmó la recepción', salida_viva)):
        cadena = moves | moves.move_dest_ids
        anotar(all(porque.get(m.id) and m.id not in hecho for m in cadena)
               and not su['ir.model.data'].search_count([
                   ('module', '=', '__vuelta_3911__'), ('name', 'like', f'%\\_{moves[0].id}')]),
               f'cambió en el medio, {nombre}: se saltea la cadena entera. {porque.get(moves[0].id)}')
    anotar(hecho.get(outs[0].id, '').startswith('salteado: cambió el método'),
           f'cambió mientras corría la vuelta: {hecho.get(outs[0].id)}')
    anotar(not freno and vuelta.guardadas[0] == 2, f'y repone las {vuelta.guardadas[0]} que no cambiaron {freno or ""}')

    # Una salida nueva no puede volverse vieja por este camino. La limpieza nunca toca una: se le cambia la
    # fecha a la original después de limpiar, a la línea o a su operación.
    for tabla in ('stock_move', 'stock_picking'):
        nueva, vieja = simples(t, 2)
        limpieza, _f = correr('commit', t.salida)
        otra_sesion(f'UPDATE {tabla} SET create_date = %s WHERE id = %s',
                    [NUEVA, nueva.id if tabla == 'stock_move' else nueva.picking_id.id])
        vuelta, freno = correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(limpieza))
        porque = {int(f['move_id']): f['detalle'] for f in leer_csv(vuelta, 'plan') if f['resultado'] == 'no se repone'}
        marcas = su['ir.model.data'].search_count([('module', '=', '__vuelta_3911__'), ('name', '=', f'{vuelta.origen}_{nueva.id}')])
        anotar(not freno and vuelta.codigo == 4 and porque.get(nueva.id) == f'la salida es nueva: movimiento {nueva.id}'
               and vieja.id not in porque and vuelta.plan['no'][0] == 1 and vuelta.guardadas[0] == limpieza.guardadas[0] - 1
               and not marcas,
               f'la original es nueva por {tabla}: no se repone, está en la lista y termina con código '
               f'{getattr(vuelta, "codigo", 0)}. {porque.get(nueva.id)}')
    out = vieja

    # Sólo lectura
    corrida = CorridaVuelta(env, {'SUCURSAL': str(t.salida), 'RESULTADO': ruta, 'CARPETA': CARPETA})  # noqa: F821
    corrida.leer_parametros()
    corrida.poner_solo_lectura()
    try:
        with mute_logger('odoo.sql_db'):
            cr.execute('UPDATE stock_move SET product_uom_qty = 1 WHERE id = %s', [out.id])
        anotar(False, 'vuelta, informe: escribir no falló')
    except psycopg2.errors.ReadOnlySqlTransaction:
        anotar(True, 'vuelta, informe: PostgreSQL no deja escribir')
    corrida.sacar_solo_lectura()


# ---------------------------------------------------------------- PASO=medio

def correr_cron(t, dias=None):
    """El cron 86 de verdad, con su propio entorno, sobre la tienda. Devuelve lo que hizo."""
    su.flush_all()
    cr.commit()
    almacen = su['stock.picking.type'].browse(t.tipo_recepcion).warehouse_id
    _estado, hechos = env(user=1)['stock.picking']._forum_autoconfirmar_recepciones(  # noqa: F821
        almacen_ids=almacen.ids, dias=dias)
    cr.commit()
    su.invalidate_all()
    errores = [h for h in hechos if h['estado'] == 'error']
    if errores:
        print('      cron 86, errores:', errores[:2])
    return hechos


def volver(t, limpieza, **extra):
    return correr('commit', t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(limpieza), **extra)


def comparar_repuestas(t, titulo, antes, limpiezas, vueltas):
    """Con la base cambiada en el medio: cada línea repuesta tiene que estar como antes de la limpieza."""
    movimientos, operaciones = reemplazos(vueltas)
    ahora = estructura(t, movimientos, operaciones)
    repuestas = {int(f['move_id']) for v in vueltas for f in leer_csv(v, 'resultado') if f['resultado'] == 'guardado'}
    repuestas = {movimientos.get(i, i) for i in repuestas}
    abiertas = {i for i in repuestas if i in antes}
    fuera = [f'linea.{c}' for c in ns['NO_COPIAR']['stock_move'] if c != 'picked'] + ['linea.weight']
    # Entre los estados abiertos no se distingue: el cron, al pasar una línea a un saldo, la confirma de nuevo.
    for lineas in (antes, ahora):
        for f in lineas.values():
            f['linea.state'] = vns['clase'](f['linea.state'])
    distintas = [(i, k, antes[i][k], ahora.get(i, {}).get(k)) for i in sorted(abiertas) for k in antes[i]
                 if (k.startswith('linea.') or k in ('origenes', 'destinos')) and k not in fuera
                 and antes[i][k] != ahora.get(i, {}).get(k)]
    cr.execute("""SELECT count(*) FROM stock_move m JOIN stock_picking p ON p.id = m.picking_id
                   WHERE m.state NOT IN ('done', 'cancel') AND p.state IN ('done', 'cancel')
                     AND (m.location_id = %s OR m.location_id = %s)""", [t.salida, t.transito])
    colgadas = cr.fetchone()[0]
    cr.execute("""SELECT count(*), count(DISTINCT split_part(name, '_', 2)) FROM ir_model_data
                   WHERE module = '__vuelta_3911__' AND model = 'stock.picking' AND split_part(name, '_', 2) = ANY(%s)""",
               [[str(f['picking_id']) for c in limpiezas for f in leer_csv(c, 'resultado')]])
    copias, originales = cr.fetchone()
    cr.rollback()
    anotar(not distintas and not colgadas and copias == originales,
           f'{titulo}: {len(abiertas)} líneas repuestas iguales a antes, {colgadas} abiertas en una operación cerrada, '
           f'{copias} operaciones nuevas para {originales} originales')
    for d in distintas[:6]:
        print('      ', d)
    return repuestas


def armar_clases(t, propaga, juntas=False):
    """Una recepción con una línea de cada clase, y las salidas que la alimentan. {clase: (recepción, salida a limpiar)}."""
    op = operacion(t.tipo_recepcion, t.transito, t.existencias)
    una = operacion(2, t.salida, t.transito) if juntas else None
    todos, hechas, clases = Move, Move, {}

    def salida(rec, cantidad):
        nonlocal todos
        move = linea(una or operacion(2, t.salida, t.transito), rec.product_id, cantidad, [rec], propaga)
        todos |= move
        return move

    def enviada(rec, cantidad):
        nonlocal todos, hechas
        move = linea(operacion(2, t.salida, t.transito), rec.product_id, cantidad, [rec], propaga)
        hacer(move, cantidad)
        hechas |= move
        todos |= move

    def con_preparo(rec, cantidad):
        nonlocal todos
        move = salida(rec, cantidad)
        pick = linea(operacion(3, EXISTENCIAS, t.salida), rec.product_id, cantidad, [move])
        en_wis(pick.picking_id)
        todos |= pick
    for nombre, pide, limpia, hecha, abierta, soltar in (
            ('A', 10, 10, 0, 0, False), ('B1', 10, 6, 0, 4, False), ('B2', 10, 6, 2, 0, True),
            ('B3', 8, 6, 2, 0, False), ('B4', 10, 3, 2, 5, False), ('B5', 10, 6, 2, 0, False),
            ('enviada', 3, 0, 3, 0, False)):
        rec = linea(op, producto(), pide)
        todos |= rec
        if hecha:
            enviada(rec, hecha)
        if abierta:
            con_preparo(rec, abierta)
        if soltar:
            rec._do_unreserve()
        clases[nombre] = rec, limpia and salida(rec, limpia)
    su.flush_all()
    hechas.write({'date': datetime.now() - timedelta(days=15)})
    fechar(todos, VIEJA)
    op.move_ids.write({'procure_method': 'make_to_order'})
    su.flush_all()
    cr.commit()
    return op, clases


def cargar_datos(registros, salvo=('wis_envio_retenido',)):
    """Llena en las originales todo lo que no se copia, como si ya hubieran salido, facturado e impreso."""
    valores, tabla = {}, registros._table
    for c in ns['NO_COPIAR'][tabla]:
        campo = registros._fields.get(c)
        if not campo or not campo.column_type or c in ns['SIN_VALOR'][tabla] or c in salvo:
            continue
        if campo.type == 'many2one':
            cr.execute(f'SELECT min(id) FROM {su[campo.comodel_name]._table}')
            valores[c] = cr.fetchone()[0]
        else:
            valores[c] = {'boolean': True, 'integer': 7, 'float': 7.5, 'datetime': NUEVA, 'date': NUEVA[:10]}.get(
                campo.type, 'dato de la original'[:getattr(campo, 'size', None) or 99])
    valores = {c: v for c, v in valores.items() if v is not None}
    su.flush_all()
    cr.execute(f"""UPDATE {tabla} SET {', '.join(f'"{c}" = %s' for c in valores)} WHERE id = ANY(%s)""",
               list(valores.values()) + [registros.ids])
    cr.commit()
    su.invalidate_all()
    return list(valores)


def probar_lo_que_no_se_copia(t):
    """Lo que no se copia queda vacío en lo repuesto, y si algo se copiara, la vuelta frena y no guarda."""
    op, sale = una_operacion(t, 2)
    antes = estructura(t)
    limpieza, _f = correr('commit', t.salida)
    lineas = (op | sale).move_ids
    # Con una cantidad en la cancelada esa cadena ya no se repone: es otro control.
    cargadas = {'stock_picking': cargar_datos(op | sale), 'stock_move': cargar_datos(lineas, salvo=('quantity',))}
    defecto = {tabla: su[tabla.replace('_', '.')].default_get(cargadas[tabla]) for tabla in cargadas}
    ruta, limpia, probados = ruta_resultado(limpieza), huella(), []
    for tabla, columnas in cargadas.items():
        grupos = defaultdict(list)
        for columna in columnas:
            if defecto[tabla].get(columna) is not True:     # si el valor por defecto es «sí», copiarlo no se nota
                grupos[ns['NO_COPIAR'][tabla][columna]].append(columna)
        for porque, suyas in grupos.items():
            def copiar(c, punto, _tanda, tabla=tabla, suyas=suyas):
                if punto == 'antes_de_verificar':
                    pares = c.nuevos if tabla == 'stock_move' else c.operaciones_nuevas
                    c.cr.execute(f"""UPDATE {tabla} n SET {', '.join(f'"{x}" = v."{x}"' for x in suyas)}
                                       FROM {tabla} v, unnest(%s, %s) AS par(viejo, nuevo)
                                      WHERE v.id = par.viejo AND n.id = par.nuevo""", [list(pares), list(pares.values())])
                    c.env.invalidate_all()
            v, freno = volver_csv(t, ruta, al_llegar=copiar)
            nombradas = [x for x in suyas if f': {x} era ' in (freno or '')]
            probados += suyas
            anotar('no quedó igual que lo cancelado' in (freno or '') and nombradas and not v.guardadas[0] and huella() == limpia,
                   f'si en {tabla} se copiara «{porque}» ({len(suyas)} columnas): frena, nombra {nombradas[:3]} y no guarda nada '
                   f'{"" if nombradas else freno}')
    v, freno = volver_csv(t, ruta)
    movimientos, operaciones = reemplazos([v])
    vacio = lambda valor: valor in (None, False, 0, '')
    llenas = []
    for tabla, pares in (('stock_move', movimientos), ('stock_picking', operaciones)):
        cr.execute(f'SELECT to_jsonb(x) AS fila FROM {tabla} x WHERE id = ANY(%s)', [list(pares)])
        llenas += [f'{tabla}.{x}={f["fila"][x]}' for f in cr.dictfetchall() for x in cargadas[tabla]
                   if not vacio(f['fila'][x]) and f['fila'][x] != defecto[tabla].get(x)]
    mal = quedo_igual(t, antes, [v])
    anotar(not freno and v.guardadas[0] == 2 and len(movimientos) == 4 and len(operaciones) == 2 and not llenas and not mal,
           f'con {len(cargadas["stock_picking"])} columnas llenas en la operación y {len(cargadas["stock_move"])} en la línea '
           f'canceladas, en lo repuesto quedan vacías o con su valor por defecto {freno or ""} {llenas[:5] or ""} {mal[:3] or ""}')
    limpiar_tienda(t)


def probar_cron_en_medio(t, propaga, como):
    """Limpiar, que la tienda o el cron reciban, y volver. `como`: cron | mano."""
    que = f'{"cron 86" if como == "cron" else "recepción a mano"} en el medio ({"propagate" if propaga else "sin propagate"})'
    op, clases = armar_clases(t, propaga)
    antes = estructura(t)
    limpieza, freno = correr('commit', t.salida)
    anotar(not freno and limpieza.guardadas[0] == 6, f'{que}: limpieza de 6 líneas {freno or ""}')
    if como == 'cron':
        correr_cron(t)
    else:
        for m in op.move_ids:
            m.picked = m.quantity > 0
        op.with_context(skip_sms=True, skip_backorder=True).button_validate()
        cr.commit()
        su.invalidate_all()
    print(f'      {op.name} quedó en {op.state}; ' + ', '.join(
        f'{n}: {r.state} {r.product_uom_qty:g} en {r.picking_id.state}' for n, (r, _s) in clases.items()))
    cargadas = cargar_datos(op) if op.state == 'done' else []
    repone = {'A', 'B1'}        # a mano, Odoo le reserva a B2 en el saldo lo que no se recibió: ya cambió
    foto_ = huella()
    _v, freno = volver(t, limpieza, ACEPTAR_SIN_REPONER=None)
    anotar(f'hay {6 - len(repone)} líneas guardadas que no se pueden reponer' in (freno or '') and huella() == foto_,
           f'{que}: sin ACEPTAR_SIN_REPONER no empieza: {freno}')
    vuelta, freno = volver(t, limpieza)
    porque = {int(f['move_id']): f['detalle'] for f in leer_csv(vuelta, 'plan') if f['resultado'] == 'no se repone'}
    anotar(not freno and vuelta.codigo == 4 and vuelta.guardadas[0] == len(repone)
           and {n for n, (r, s) in clases.items() if s and r.id not in porque} == repone,
           f'{que}: repone {sorted(repone)}, y termina con código {getattr(vuelta, "codigo", 0)}: {vuelta.falta}')
    for n, (r, s) in clases.items():
        if s and n not in repone:
            print(f'      {n}: {porque.get(r.id)}')
    comparar_repuestas(t, que, antes, [limpieza], [vuelta])
    movimientos, operaciones = reemplazos([vuelta])
    nueva = Picking.browse(next((n for n, v in operaciones.items() if v == op.id), 0))
    rec = Move.browse(next((n for n, v in movimientos.items() if v == clases['A'][0].id), 0))
    saldos = op.backorder_ids
    anotar(rec.picking_id.id != op.id and rec.picking_id.backorder_id == op and rec.picking_id == nueva
           and rec.picking_id in saldos and not rec.picking_id.date_done,
           f'{que}: lo cancelado vuelve a {nueva.name}, saldo de {op.name}, que está en {op.state}')
    sucias = [c for c in cargadas if nueva[c] and nueva[c] == op[c] and c != 'active_document']       # por defecto, sí
    anotar(not sucias, f'{que}: de los {len(cargadas)} datos fiscales, de WIS y de remito de la original no llevó {sucias or "ninguno"}')
    como_estan = lambda: {i: (vns['clase'](Move.browse(i).state), Move.browse(i).product_uom_qty) for i in movimientos}
    vivas = como_estan()
    correr_cron(t, dias=0)
    anotar(vivas == como_estan(),
           f'{que}: el cron 86 de la noche siguiente no recibe ni cancela lo repuesto')
    otra, freno = volver(t, limpieza)
    anotar(not freno and not otra.guardadas[0], f'{que}: repetir la vuelta no repone nada')
    limpiar_tienda(t)


def limpiar_tienda(t):
    """Cierra todo lo armado, para que el caso siguiente empiece de cero."""
    cr.rollback()
    cr.execute("""UPDATE stock_move SET state = 'cancel', quantity = 0 WHERE state NOT IN ('done', 'cancel') AND product_id = ANY(%s)
                   RETURNING picking_id""", [PRODUCTOS])
    cr.execute("""DELETE FROM stock_move_line l USING stock_move m WHERE m.id = l.move_id AND m.state = 'cancel'""")
    cr.execute("""UPDATE stock_picking p SET state = 'cancel' WHERE state NOT IN ('done', 'cancel') AND EXISTS (
                    SELECT 1 FROM stock_move m WHERE m.picking_id = p.id AND m.product_id = ANY(%s))
                    AND NOT EXISTS (SELECT 1 FROM stock_move m WHERE m.picking_id = p.id AND m.state NOT IN ('done', 'cancel'))""",
               [PRODUCTOS])
    cr.execute("UPDATE stock_quant SET reserved_quantity = 0 WHERE product_id = ANY(%s) AND location_id = %s",
               [PRODUCTOS, t.transito])
    cr.commit()
    su.invalidate_all()


def una_operacion(t, n=6):
    """`n` líneas de una sola recepción y una sola salida, sin origen vivo: todas se cancelan."""
    op, sale = operacion(t.tipo_recepcion, t.transito, t.existencias), operacion(2, t.salida, t.transito)
    moves = Move
    for _i in range(n):
        rec = linea(op, producto(), 10)
        moves |= rec | linea(sale, rec.product_id, 10, [rec])
    fechar(moves, VIEJA)
    cr.commit()
    return op, sale


def limpiar_en_partes(t, partes):
    """La misma limpieza cortada después de cada tanda: un CSV por corrida."""
    def cortar(_c, punto, _tanda):
        if punto == 'despues_de_guardar':
            raise KeyboardInterrupt()
    return [correr('commit', t.salida, cortar if n < partes else None)[0] for n in range(1, partes + 1)]


def probar_partes(t):
    """Seis líneas en una operación, tandas de 2 y tres CSV: se vuelve en cualquier orden, con una sola copia."""
    tandas_de(2)
    for orden in ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0)):
        op, sale = una_operacion(t)
        antes = estructura(t)
        limpiezas = limpiar_en_partes(t, 3)
        bien = [c.guardadas[0] for c in limpiezas] == [2, 2, 2] and op.state == sale.state == 'cancel'
        vueltas = [volver(t, limpiezas[i])[0] for i in orden]
        anotar(bien and [v.guardadas[0] for v in vueltas] == [2, 2, 2] and not any(v.falta for v in vueltas),
               f'tres corridas sobre {op.name}, vueltas en el orden {[i + 1 for i in orden]}: repone 2, 2 y 2')
        comparar_repuestas(t, '   las tres vueltas juntas', antes, limpiezas, vueltas)
        limpiar_tienda(t)

    op, sale = una_operacion(t)
    antes = estructura(t)
    limpiezas = limpiar_en_partes(t, 3)
    vuelta, freno = volver(t, limpiezas[1])
    su.invalidate_all()
    abiertas = Move.search([('location_id', '=', t.salida), ('state', 'not in', ('done', 'cancel')), ('product_id', 'in', PRODUCTOS)])
    anotar(not freno and vuelta.guardadas[0] == 2 and len(abiertas) == 2, 'una corrida vuelta y las otras no: quedan 2 repuestas y 4 canceladas')
    comparar_repuestas(t, '   una de tres', antes, limpiezas, [vuelta])
    limpiar_tienda(t)

    # El cron 86 en el medio de las corridas: media tienda, cron, el resto, cron y las dos vueltas
    for orden in ((0, 1), (1, 0)):
        op, sale = una_operacion(t)
        enviada = linea(op, producto(), 3)
        envio = linea(operacion(2, t.salida, t.transito), enviada.product_id, 3, [enviada])
        hacer(envio, 3)
        envio.write({'date': datetime.now() - timedelta(days=15)})
        fechar(enviada | envio, VIEJA)
        cr.commit()
        antes, saldos = estructura(t), []

        def cortar(_c, punto, tanda):
            if (punto, tanda) == ('despues_de_guardar', 1):
                raise KeyboardInterrupt()
        primera, _f = correr('commit', t.salida, cortar)
        correr_cron(t)
        saldos.append(op.state)
        resto, freno = correr('commit', t.salida)
        correr_cron(t, dias=0)
        vueltas = [volver(t, [primera, resto][i])[0] for i in orden]
        anotar(not freno and (primera.guardadas[0], resto.guardadas[0]) == (2, 4) and op.state == 'done'
               and sum(v.guardadas[0] for v in vueltas) == 6 and not any(v.falta for v in vueltas),
               f'media tienda, cron 86 ({op.name} en {saldos[0]}), el resto, cron 86, y las dos vueltas en el orden '
               f'{[i + 1 for i in orden]}: repone {[v.guardadas[0] for v in vueltas]}')
        comparar_repuestas(t, '   con el cron en el medio', antes, [primera, resto], vueltas)
        limpiar_tienda(t)
    tandas_de(200)

    # Dos limpiezas que bajan la misma recepción: primero se vuelve la última
    prod = producto()
    rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
    sale_a, sale_b = (linea(operacion(2, t.salida, t.transito), prod, q, [rec]) for q in (6, 4))
    pick = linea(operacion(3, EXISTENCIAS, t.salida), prod, 4, [sale_b])
    en_wis(pick.picking_id)
    fechar(rec | sale_a | sale_b | pick, VIEJA)
    cr.commit()
    antes = estructura(t)
    una, _f = correr('commit', t.salida)
    anular(pick.picking_id)
    cr.commit()
    dos, _f = correr('commit', t.salida)
    mal, freno = volver(t, una)
    motivo = next(iter(mal.plan['motivos']), '')
    v2, _f = volver(t, dos)
    v1, _f = volver(t, una)
    movimientos, _o = reemplazos([v2, v1])
    ahora = estructura(t, movimientos)
    anotar((una.guardadas[0], dos.guardadas[0], mal.guardadas[0], v2.guardadas[0], v1.guardadas[0]) == (1, 1, 0, 1, 1)
           and all(ahora[m.id]['linea.product_uom_qty'] == antes[m.id]['linea.product_uom_qty']
                   and ahora[m.id]['destinos'] == antes[m.id]['destinos'] for m in rec | sale_a | sale_b)
           and ahora[rec.id]['origenes'] == antes[rec.id]['origenes'],
           f'dos limpiezas sobre la misma recepción: la primera no vuelve antes que la segunda ({motivo}); después, las dos')
    limpiar_tienda(t)


def probar_operacion_cargada(t):
    """La original abierta o cancelada, con datos de WIS, remito y factura; compras y rutas de la línea."""
    compra = su['purchase.order'].search([('order_line.product_id.type', '=', 'product'), ('state', 'in', ('purchase', 'done'))],
                                         limit=1, order='id desc')
    ruta = su['stock.route'].search([], limit=1)
    for como in ('abierta', 'cancelada'):
        op, sale = una_operacion(t, 3)
        if como == 'abierta':               # una línea con preparo, que no se limpia
            rec = linea(op, producto(), 5)
            out = linea(sale, rec.product_id, 5, [rec])
            pick = linea(operacion(3, EXISTENCIAS, t.salida), rec.product_id, 5, [out])
            en_wis(pick.picking_id)
            fechar(rec | out | pick, VIEJA)
        una = (op | sale).move_ids[:1] | sale.move_ids[:1]
        una.write({'route_ids': [(6, 0, ruta.ids)]})
        renglon = compra.order_line[:1]
        su.flush_all()
        if renglon:
            cr.execute('UPDATE stock_move SET purchase_line_id = %s WHERE id = ANY(%s)', [renglon.id, una.ids])
            su.invalidate_all()
            compra._compute_picking_ids()
            su.flush_all()
        cr.execute("UPDATE stock_move SET picked = true WHERE id = %s", [una[0].id])
        cr.commit()
        su.invalidate_all()
        cuenta = lambda: (su.flush_all(), su.invalidate_all(), renglon.qty_received, renglon.product_qty, renglon.qty_invoiced,
                          compra.state, len(compra.picking_ids.filtered(lambda p: p.state != 'cancel')))[2:]
        antes, compras = estructura(t), cuenta() if renglon else ()
        limpieza, freno = correr('commit', t.salida)
        cargadas = cargar_datos(op | sale)
        otra_sesion("UPDATE stock_picking SET wms_estado = 'preparado' WHERE id = %s", [sale.id])
        nada, freno = volver(t, limpieza)
        anotar(not freno and nada.guardadas[0] == 0 and nada.plan['no'][0] == 3 and '«preparado»' in str(nada.plan['quedan'][0][1]),
               f'original {como}, la salida ya no está en «no_integrado»: no se repone y va a la lista. {nada.plan["quedan"][0][1]}')
        otra_sesion("UPDATE stock_picking SET wms_estado = 'no_integrado' WHERE id = %s", [sale.id])
        cr.rollback()
        cr.execute("""SELECT (SELECT count(*) FROM wis_picking_cola), (SELECT count(*) FROM wis_sync_queue),
                             (SELECT count(*) FROM wis_envio_log), (SELECT count(*) FROM wms_integracion_log)""")
        afuera = cr.fetchone()
        vuelta, freno = volver(t, limpieza)
        cr.execute("""SELECT (SELECT count(*) FROM wis_picking_cola), (SELECT count(*) FROM wis_sync_queue),
                             (SELECT count(*) FROM wis_envio_log), (SELECT count(*) FROM wms_integracion_log)""")
        anotar(cr.fetchone() == afuera, f'original {como}: reponer no deja nada en la cola de WIS ni en sus registros {afuera}')
        su.invalidate_all()
        movimientos, operaciones = reemplazos([vuelta])
        nuevas = {viejo: Picking.browse(nuevo) for nuevo, viejo in operaciones.items()}
        sucias = [c for viejo, nueva in nuevas.items() for c in cargadas
                  if nueva[c] and nueva[c] == Picking.browse(viejo)[c] and c != 'active_document']
        anotar(not freno and vuelta.guardadas[0] == 3 and not vuelta.falta and not sucias
               and len(nuevas) == (0 if como == 'abierta' else 2),
               f'original {como}, con {len(cargadas)} datos cargados: {len(nuevas)} operaciones nuevas, y no llevaron '
               f'{sucias or "ninguno"} {freno or vuelta.falta}')
        comparar_repuestas(t, f'   original {como}', antes, [limpieza], [vuelta])
        repuestas = [Move.browse(n) for n, v in movimientos.items() if v in una.ids]
        anotar(all(m.route_ids == ruta for m in repuestas) and len(repuestas) == 2 and sum(m.picked for m in repuestas) == 1
               and (not renglon or cuenta() == compras),
               f'   original {como}: rutas y «picked» como estaban; la compra cuenta igual que antes {compras}')
        for viejo, nueva in nuevas.items():
            vieja = Picking.browse(viejo)
            anotar(all(nueva[c] == vieja[c] for c in ('codigo_unico', 'idPedidoWMS', 'wms_estado', 'backorder_id', 'create_date')),
                   f'   {nueva.name}: código {nueva.codigo_unico}, {nueva.wms_estado} y fecha de creación como {vieja.name}')
        limpiar_tienda(t)


def probar_freno_previo(t):
    """La limpieza no escribe si después no se podría volver atrás."""
    op, sale = una_operacion(t, 2)

    def frena(nombre, parte, armar, desarmar):
        otra_sesion(armar)
        try:
            antes = huella()
            with contextlib.redirect_stdout(io.StringIO()) as pantalla:
                informe, freno = correr('informe', t.salida)
            anotar(not freno and parte in pantalla.getvalue(), f'{nombre}: el informe la nombra')
            for modo in ('prueba', 'commit'):
                _c, freno = correr(modo, t.salida)
                anotar(parte in (freno or '') and huella() == antes and not candados(), f'{nombre}: {modo} frena. {freno}')
        finally:
            cr.rollback()
            otra_sesion(desarmar)
    frena('columna que nadie decidió', 'stock_picking.x_prueba_3911', 'ALTER TABLE stock_picking ADD COLUMN x_prueba_3911 int',
          'ALTER TABLE stock_picking DROP COLUMN x_prueba_3911')
    frena('columna nueva en la línea', 'stock_move.x_prueba_3911', 'ALTER TABLE stock_move ADD COLUMN x_prueba_3911 int',
          'ALTER TABLE stock_move DROP COLUMN x_prueba_3911')
    frena('relación nueva con datos', 'x_prueba_3911_rel (1)',
          f'CREATE TABLE x_prueba_3911_rel (picking_id int REFERENCES stock_picking(id), otro int); '
          f'INSERT INTO x_prueba_3911_rel VALUES ({sale.id}, 1)', 'DROP TABLE x_prueba_3911_rel')
    frena('salida en otro estado de WIS', f'{sale.name} está en «enviado»',
          f"UPDATE stock_picking SET wms_estado = 'enviado' WHERE id = {sale.id}",
          f"UPDATE stock_picking SET wms_estado = 'no_integrado' WHERE id = {sale.id}")
    frena('recepción en otro estado de WIS', f'{op.name} está en «despachado»',
          f"UPDATE stock_picking SET wms_estado = 'despachado' WHERE id = {op.id}",
          f"UPDATE stock_picking SET wms_estado = 'sin_enviar' WHERE id = {op.id}")
    frena('operación que es una devolución', f'{op.name} tiene return_id={sale.id}',
          f'UPDATE stock_picking SET return_id = {sale.id} WHERE id = {op.id}',
          f'UPDATE stock_picking SET return_id = NULL WHERE id = {op.id}')
    limpieza, freno = correr('commit', t.salida)
    anotar(not freno and limpieza.guardadas[0] == 2, f'sin nada de eso, la limpieza corre {freno or ""}')
    otra_sesion('ALTER TABLE stock_move ADD COLUMN x_prueba_3911 int')
    antes = huella()
    for modo in ('prueba', 'commit'):
        _v, freno = correr(modo, t.salida, clase=CorridaVuelta, RESULTADO=ruta_resultado(limpieza))
        anotar('stock_move.x_prueba_3911' in (freno or '') and huella() == antes, f'la vuelta, {modo}, hace el mismo control: {freno}')
    otra_sesion('ALTER TABLE stock_move DROP COLUMN x_prueba_3911')
    limpiar_tienda(t)


def probar_envio_por_destino(t):
    """Un envío a WIS registrado por la operación donde quedó lo repuesto tiene que frenar la tanda."""
    for como in ('nueva', 'saldo'):
        if como == 'nueva':
            op, _sale = una_operacion(t, 2)
        else:
            op, _clases = armar_clases(t, False)
        limpieza, freno = correr('commit', t.salida)
        if como == 'saldo':
            correr_cron(t)
        saldos, vistos = op.backorder_ids.ids, []
        tandas_de(1)                    # una cadena por tanda: ninguna otra línea de la tanda está en el saldo

        def registrar(c, punto, tanda):
            if (punto, tanda) == ('antes_de_verificar', 1):
                destino = c.destinos[op.id]
                vistos.append((destino, destino in c.operaciones_nuevas.values(), destino in {
                    f['picking_id'] for g in c.plan['grupos'][:1] for f in c._filas([g])}))
                otra_sesion("INSERT INTO wis_envio_log (fecha, picking_ref, endpoint) VALUES (now(), %s, 'armado 3911')", [destino])
        antes = huella()
        vuelta, freno = correr('commit', t.salida, registrar, clase=CorridaVuelta, RESULTADO=ruta_resultado(limpieza))
        otra_sesion("DELETE FROM wis_envio_log WHERE endpoint = 'armado 3911'")
        tandas_de(200)
        bien = len(vistos) == 1 and not vistos[0][2] and (
            vistos[0][1] if como == 'nueva' else op.state == 'done' and vistos[0][0] in saldos and not vistos[0][1])
        anotar(bien and 'salió un envío a WIS' in (freno or '') and not vuelta.guardadas[0] and huella() == antes,
               f'envío a WIS por la operación {"nueva" if como == "nueva" else "de saldo"} donde quedó lo repuesto: '
               f'frena y no guarda ({vistos}). {freno}')
        limpiar_tienda(t)


def paso_medio():
    t = Tienda(int(os.environ.get('SUCURSAL_MEDIO') or 451))
    print(f'== Cambios en el medio, en {t.salida}')
    limpiar_tienda(t)
    probar_freno_previo(t)
    probar_operacion_cargada(t)
    probar_envio_por_destino(t)
    probar_lo_que_no_se_copia(t)
    for propaga in (False, True):
        for como in ('cron', 'mano'):
            probar_cron_en_medio(t, propaga, como)
    probar_partes(t)


def retirar_muestras():
    """Saca de esta base las muestras cargadas antes, con lo que hizo la vuelta: comparten la misma Salida."""
    cr.execute('SELECT DISTINCT product_id, picking_id FROM stock_move WHERE id > 500000000 AND id < 2000000000')
    productos = [f[0] for f in cr.fetchall()]
    # También sus operaciones sin líneas, y las líneas que otra prueba haya metido en ellas.
    cr.execute('SELECT array_agg(id) FROM stock_picking WHERE id > 500000000 AND id < 2000000000')
    operaciones = cr.fetchone()[0] or []
    if not productos and not operaciones:
        return
    cr.execute('SELECT array_agg(id), array_agg(DISTINCT picking_id) FROM stock_move WHERE product_id = ANY(%s) OR picking_id = ANY(%s)',
               [productos, operaciones])
    moves, pickings = cr.fetchone()
    moves, pickings = moves or [], sorted({p for p in pickings or [] if p} | set(operaciones))
    for sql, ids in (('DELETE FROM stock_move_move_rel WHERE move_orig_id = ANY(%s)', moves),
                     ('DELETE FROM stock_move_move_rel WHERE move_dest_id = ANY(%s)', moves),
                     ('DELETE FROM stock_valuation_layer WHERE product_id = ANY(%s)', productos),
                     ('DELETE FROM stock_move_line WHERE product_id = ANY(%s)', productos),
                     ('DELETE FROM stock_move_line WHERE move_id = ANY(%s)', moves),
                     ("DELETE FROM ir_model_data WHERE module = '__vuelta_3911__' AND model = 'stock.move' AND res_id = ANY(%s)", moves),
                     ("DELETE FROM ir_model_data WHERE module = '__vuelta_3911__' AND model = 'stock.picking' AND res_id = ANY(%s)", pickings),
                     ('DELETE FROM stock_move WHERE id = ANY(%s)', moves),
                     ('DELETE FROM stock_quant WHERE product_id = ANY(%s)', productos),
                     ('DELETE FROM stock_warehouse_orderpoint WHERE product_id = ANY(%s)', productos),
                     ('''DELETE FROM stock_picking p WHERE id = ANY(%s)
                          AND NOT EXISTS (SELECT 1 FROM stock_move m WHERE m.picking_id = p.id)''', pickings)):
        cr.execute(sql, [ids])
    cr.commit()
    su.invalidate_all()
    print(f'   se retiró la muestra anterior: {len(moves)} movimientos')


# ---------------------------------------------------------------- PASO=retomar

MOMENTOS = ('antes_de_guardar', 'despues_de_guardar', 'a_mitad_de_confirmar')


class Muerte(BaseException):
    """Hace de SIGKILL: después de esto no se escribe una letra más en el CSV."""


def morir_en(momento, tanda_=2):
    """Para `correr`: la limpieza muere ahí, y deja el CSV como lo deja un proceso que se mata."""
    def al_llegar(c, punto, tanda):
        if tanda != tanda_ or punto != ('despues_de_guardar' if momento == 'a_mitad_de_confirmar' else momento):
            return
        if momento == 'a_mitad_de_confirmar':
            original = c.resultado.escribir_en_disco

            def a_medias(datos):
                c.resultado.largo += original(datos[:len(datos) * 2 // 3])
                c.resultado.agregar = lambda *_a: None
                raise Muerte()
            c.resultado.escribir_en_disco = a_medias
            return
        c.resultado.agregar = lambda *_a: None
        raise Muerte()
    return al_llegar


def juntar(carpeta, origen, nombre):
    """Copia el plan y el resultado de una corrida a la carpeta común. Devuelve la ruta del resultado."""
    os.makedirs(carpeta, exist_ok=True)
    for parte in ('plan', 'resultado'):
        shutil.copy(glob.glob(os.path.join(origen, f'3911_*_{parte}.csv'))[0], os.path.join(carpeta, f'{nombre}_{parte}.csv'))
    return os.path.join(carpeta, f'{nombre}_resultado.csv')


def sin_cierre(ruta):
    with open(ruta, encoding='utf-8', errors='replace') as archivo:
        return ',cierre,' not in archivo.read()


def limpiar_muriendo(t, carpeta, muertes, terminar=True):
    """Una corrida por cada muerte y una que termina. Devuelve [(ruta del CSV, líneas guardadas)]."""
    corridas = []
    for n, momento in enumerate(muertes + ((None,) if terminar else ()), 1):
        corrida, _freno = correr('commit', t.salida, momento and morir_en(momento))
        corridas.append((juntar(carpeta, corrida.carpeta_csv, f'corrida{n}'), corrida.guardadas[0]))
    return corridas


def volver_csv(t, ruta, modo='commit', **extra):
    return correr(modo, t.salida, extra.pop('al_llegar', None), clase=CorridaVuelta, RESULTADO=ruta, **extra)


def quedo_igual(t, antes, vueltas):
    """Todo lo que estaba abierto lo está una sola vez, con los mismos datos. Devuelve lo que no."""
    movimientos, operaciones = reemplazos(vueltas)
    ahora = estructura(t, movimientos, operaciones)
    cr.execute("SELECT count(*) FROM stock_move WHERE location_id IN (%s, %s) AND state NOT IN ('done', 'cancel')", [t.salida, t.transito])
    abiertas = cr.fetchone()[0]
    cr.rollback()
    fuera = {f'linea.{c}' for c in ns['NO_COPIAR']['stock_move']} | {'linea.weight'}
    ver = lambda f: {k: vns['clase'](v) if k == 'linea.state' else v for k, v in f.items()
                     if (k.startswith('linea.') or k in ('origenes', 'destinos')) and k not in fuera}
    mal = [i for i in antes.keys() | ahora.keys() if i not in antes or i not in ahora or ver(antes[i]) != ver(ahora[i])]
    return mal + ([f'{abiertas} abiertas y eran {len(antes)}'] if abiertas != len(antes) else [])


def volver_todas(t, titulo, antes, corridas, orden):
    """Vuelve los CSV en ese orden: cada uno repone lo suyo, sin nada en la lista, y repetir no cambia nada."""
    vueltas = [volver_csv(t, corridas[i][0]) for i in orden]
    dio, tenia = [v.guardadas[0] for v, _f in vueltas], [corridas[i][1] for i in orden]
    mal = quedo_igual(t, antes, [v for v, _f in vueltas if hasattr(v, 'resultado')])
    repetidas = [volver_csv(t, corridas[i][0]) for i in orden]
    anotar(not any(f or v.falta for v, f in vueltas + repetidas) and dio == tenia and not mal
           and not sum(v.guardadas[0] for v, _f in repetidas),
           f'{titulo}, vueltas {[i + 1 for i in orden]}: reponen {dio} de {tenia}; la base queda como antes '
           f'({len(antes)} líneas) y repetir no repone nada '
           f'{next((f or v.falta for v, f in vueltas + repetidas if f or v.falta), "")[:260]} {mal[:3] or ""}')


def tiendas_limpias(n):
    cr.execute("SELECT id FROM stock_location WHERE usage = 'internal' AND complete_name LIKE 'POLO/Salida %%' ORDER BY id")
    elegidas = []
    for (salida,) in cr.fetchall():
        try:
            t = Tienda(salida)
        except TypeError:               # sin rutas completas en esta base
            continue
        cr.execute("""SELECT count(*) FROM stock_move WHERE state NOT IN ('done', 'cancel') AND location_id IN (%s, %s)""",
                   [t.salida, t.transito])
        if not cr.fetchone()[0] and t.transito not in {e.transito for e in elegidas}:
            elegidas.append(t)
        if len(elegidas) == n:
            break
    cr.rollback()
    return elegidas


def lanzar(t, momento, carpeta, **mas):
    """Una limpieza, o una vuelta, en un proceso aparte que muere de verdad."""
    os.makedirs(carpeta)
    return subprocess.Popen(
        [sys.executable, sys.argv[0], 'shell', '-c', config.rcfile, '-d', base, '--no-http', '--log-level=error'],
        stdin=open(os.path.join(SCRIPTS, 'probar_limpiar_salidas_tienda.py')), stdout=open(os.path.join(carpeta, 'pantalla.txt'), 'w'),
        stderr=subprocess.DEVNULL, env=dict(os.environ, PASO='morir', MOMENTO=momento, SUCURSAL_MORIR=str(t.salida),
                                            CARPETA=carpeta, **mas))


# Corte y momento: lo que se le pasa al proceso que muere. Tandas de 2: guarda la primera, y la segunda si llegó.
CORTES = {('SIGKILL', 'antes de guardar'): 'antes_de_guardar', ('SIGKILL', 'justo después de guardar'): 'despues_de_guardar',
          ('SIGKILL', 'al confirmar en el CSV'): 'a_mitad_de_confirmar',
          ('conexión perdida', 'antes de guardar'): 'conexion antes_de_guardar',
          ('conexión perdida', 'justo después de guardar'): 'conexion en_el_commit',
          ('conexión perdida', 'al confirmar en el CSV'): 'conexion despues_de_guardar',
          ('disco lleno', 'antes de guardar'): 'disco antes_de_verificar',
          ('disco lleno', 'justo después de guardar'): 'disco antes_de_guardar',
          ('disco lleno', 'al confirmar en el CSV'): 'disco despues_de_guardar'}


def probar_muertes_reales(cuantas, ordenes):
    """Cada corte en cada momento, en procesos aparte: `cuantas` corridas mueren y una más termina."""
    titulos = list(CORTES)
    casos = [(titulo, orden) for i, titulo in enumerate(titulos) for orden in ordenes(i)]
    libres = tiendas_limpias(9)
    for desde in range(0, len(casos), len(libres)):
        armados = []
        for (titulo, orden), t in zip(casos[desde:], libres):
            simples(t, 10, 5)
            carpeta = os.path.join(CARPETA, f'retomar_{t.salida}_{time.time_ns()}')
            armados.append((titulo, orden, t, carpeta, estructura(t), []))
        for n in range(1, cuantas + 1):
            procesos = []
            for titulo, _o, t, carpeta, _a, corridas in armados:
                antes = conteo_sql(t.salida)[0]
                procesos.append((lanzar(t, CORTES[titulo], f'{carpeta}_p{n}'), t, carpeta, corridas, antes))
            for proceso, t, carpeta, corridas, antes in procesos:
                proceso.wait(300)
                corridas.append((juntar(carpeta, f'{carpeta}_p{n}', f'corrida{n}'), antes - conteo_sql(t.salida)[0]))
        for titulo, orden, t, carpeta, antes, corridas in armados:
            abiertos = all(sin_cierre(ruta) for ruta, _n in corridas)
            corrida, _f = correr('commit', t.salida)
            corridas.append((juntar(carpeta, corrida.carpeta_csv, f'corrida{cuantas + 1}'), corrida.guardadas[0]))
            if not abiertos or sum(n for _r, n in corridas) != 10:
                anotar(False, f'{titulo}: no quedó armado {corridas} {abiertos}')
            volver_todas(t, f'{titulo[0]}, {titulo[1]}, mueren {cuantas}', antes, corridas, orden)
        limpiar_tienda(libres[0])               # cierra lo armado en todas


def probar_ordenes(t):
    """La misma muerte, simulada, con todos los órdenes de vuelta: dos y tres corridas."""
    for momento in MOMENTOS:
        for cuantas in (1, 2):
            for orden in itertools.permutations(range(cuantas + 1)):
                una_operacion(t, 12)
                antes = estructura(t)
                corridas = limpiar_muriendo(t, os.path.join(CARPETA, f'ordenes_{time.time_ns()}'), (momento,) * cuantas)
                volver_todas(t, f'{momento}, mueren {cuantas}', antes, corridas, orden)
                limpiar_tienda(t)


def probar_volver_antes(t):
    for momento in MOMENTOS:
        una_operacion(t, 8)
        antes, carpeta = estructura(t), os.path.join(CARPETA, f'antes_{time.time_ns()}')
        (primera,), vueltas = limpiar_muriendo(t, carpeta, (momento,), terminar=False), []
        v1, f1 = volver_csv(t, primera[0])
        igual = not quedo_igual(t, antes, [v1])
        limpieza, _f = correr('commit', t.salida)
        segunda = juntar(carpeta, limpieza.carpeta_csv, 'corrida2')
        v2, f2 = volver_csv(t, segunda)
        mal = quedo_igual(t, antes, [v1, v2])
        v3, f3 = volver_csv(t, primera[0])
        anotar(not (f1 or f2 or f3 or v1.falta or v2.falta or v3.falta) and igual and not mal
               and (v1.guardadas[0], v2.guardadas[0], v3.guardadas[0]) == (primera[1], 8, 0),
               f'muere {momento}, se vuelve ({v1.guardadas[0]}), se limpia de cero (8), se vuelve ({v2.guardadas[0]}) y se repite la '
               f'primera: la base queda como antes {f1 or f2 or f3 or v3.falta} {mal[:3] or ""}')
        limpiar_tienda(t)


def probar_otra_carpeta(t):
    una_operacion(t, 8)
    antes, carpeta = estructura(t), os.path.join(CARPETA, f'aparte_{time.time_ns()}')
    (primera, segunda) = limpiar_muriendo(t, carpeta, ('despues_de_guardar',))
    lejos = os.path.join(carpeta, 'otra')
    os.makedirs(lejos)
    for parte in ('plan', 'resultado'):
        shutil.move(segunda[0].replace('_resultado', f'_{parte}'), lejos)
    segunda = os.path.join(lejos, os.path.basename(segunda[0])), segunda[1]
    limpia = huella()
    with contextlib.redirect_stdout(io.StringIO()) as pantalla:
        informe, freno = volver_csv(t, primera[0], 'informe')
    texto = pantalla.getvalue()
    anotar(not freno and informe.plan.get('sin') == (4, 40.0) and informe.plan['no'] == (0, 0) and informe.plan['n'] == 4
           and 'ACEPTAR_SIN_REPONER=4' in texto and 'juntá en ' + carpeta in texto and 'busco otras limpiezas' in texto,
           f'el segundo CSV en otra carpeta: el informe repone 4, cuenta 4 aparte y pide juntarlos {freno or ""}')
    _v, freno = volver_csv(t, primera[0], ACEPTAR_SIN_REPONER=None)
    anotar('4 sin explicación' in (freno or '') and huella() == limpia, f'sin ACEPTAR_SIN_REPONER no empieza: {freno}')
    v1, f1 = volver_csv(t, primera[0])
    motivos = [p for g, p in v1.plan['quedan'] if g['cuenta'] == 'sin explicación'] if hasattr(v1, 'plan') else []
    anotar(not f1 and v1.guardadas[0] == 4 and v1.codigo == 4 and len(motivos) == 4,
           f'repone igual las {v1.guardadas[0]} del primero y termina con código {v1.codigo}: {v1.falta or f1} {motivos[:1]}')
    v2, f2 = volver_csv(t, segunda[0])
    v3, f3 = volver_csv(t, primera[0])
    mal = quedo_igual(t, antes, [v1, v2])
    anotar(not (f2 or f3 or v2.falta or v3.falta) and v2.guardadas[0] == 4 and not v3.guardadas[0] and not mal,
           f'después el segundo repone 4, y el primero, repetido, ya no tiene nada sin explicar {f2 or f3 or v3.falta} {mal[:3] or ""}')
    limpiar_tienda(t)


def probar_csv_tocado(t):
    """Filas borradas del final, a mitad de una tanda, y cambios en el medio."""
    def tocar(ruta, nombre, cambio):
        destino = ruta.replace('corrida1_', f'{nombre}_')
        shutil.copy(ruta.replace('_resultado', '_plan'), destino.replace('_resultado', '_plan'))
        with open(ruta, encoding='utf-8', newline='') as archivo:
            filas = archivo.read().splitlines(keepends=True)
        with open(destino, 'w', encoding='utf-8', newline='') as archivo:
            archivo.write(''.join(cambio(filas)))
        return destino
    # Cada tanda son 4 filas «por guardar» y 4 «guardado»; antes van el encabezado y el inicio.
    for nombre, quedan_, repone in (('sin las dos últimas tandas', 2 + 16, 4), ('cortado a mitad de anotar una tanda, con una cadena entera', 2 + 16 + 3, 5),
                                    ('sólo con el inicio', 2, 0), ('sin la última tanda ni el cierre', 2 + 24, 6)):
        una_operacion(t, 8)
        antes, carpeta = estructura(t), os.path.join(CARPETA, f'tocado_{time.time_ns()}')
        (entera,) = limpiar_muriendo(t, carpeta, ())
        corto = tocar(entera[0], 'corto', lambda filas, n=quedan_: filas[:n])
        os.makedirs(os.path.join(carpeta, 'sola'))
        solo = shutil.copy(corto, os.path.join(carpeta, 'sola'))
        shutil.copy(corto.replace('_resultado', '_plan'), os.path.join(carpeta, 'sola'))
        v, freno = volver_csv(t, solo)
        anotar(not freno and v.guardadas[0] == repone and v.codigo == 4 and v.plan.get('sin', (0,))[0] == 8 - repone,
               f'CSV {nombre}: repone {v.guardadas[0]}, deja {v.plan.get("sin", (0,))[0] if hasattr(v, "plan") else "?"} sin '
               f'explicación, código {v.codigo} {freno or ""}')
        vv, freno = volver_csv(t, entera[0])
        mal = quedo_igual(t, antes, [v, vv] if repone else [vv])
        anotar(not freno and vv.guardadas[0] == 8 - repone and not vv.falta and not mal,
               f'   y con el CSV entero vuelve el resto ({vv.guardadas[0]}), una sola vez {freno or ""} {mal[:3] or ""}')
        limpiar_tienda(t)
    una_operacion(t, 8)
    (primera, _segunda) = limpiar_muriendo(t, os.path.join(CARPETA, f'tocado_{time.time_ns()}'), ('despues_de_guardar',))
    limpia = huella()
    for nombre, cambio in (('fila cambiada en el medio', lambda f: f[:4] + [f[4].replace(',cancelar,', ',bajar,')] + f[5:]),
                           ('fila sacada del medio', lambda f: f[:4] + f[5:])):
        _v, freno = volver_csv(t, tocar(primera[0], nombre.split()[1], cambio))
        anotar('fue cambiado' in (freno or '') and huella() == limpia, f'CSV sin cierre, {nombre}: frena. {freno}')
    limpiar_tienda(t)


def probar_otro_la_cambio(t):
    """Muere, y sin segunda corrida otra persona cambia una línea a la que no se había llegado."""
    for que in ('cancela la salida', 'recorta la salida', 'recibe la recepción', 'recorta la que se iba a bajar', 'recibe la que se iba a bajar'):
        # La última cadena del plan es la que no se alcanza: con preparo de 4, se iba a recortar de 10 a 4.
        simples(t, 9)
        prod = producto()
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
        out = linea(operacion(2, t.salida, t.transito), prod, 10, [rec])
        if 'bajar' in que:
            pick = linea(operacion(3, EXISTENCIAS, t.salida), prod, 4, [out])
            en_wis(pick.picking_id)
            fechar(pick, VIEJA)
        fechar(rec | out, VIEJA)
        cr.commit()
        antes, carpeta = estructura(t), os.path.join(CARPETA, f'otro_{time.time_ns()}')
        (primera,) = limpiar_muriendo(t, carpeta, ('despues_de_guardar',), terminar=False)
        if 'recibe' in que:
            hacer(rec, 10)
        elif 'cancela' in que:
            out._action_cancel()
        else:
            out.write({'product_uom_qty': 7})
        su.flush_all()
        cr.commit()
        v, freno = volver_csv(t, primera[0])
        motivos = [p for g, p in v.plan['quedan'] if g['cuenta'] == 'sin explicación'] if hasattr(v, 'plan') else []
        mal = set(quedo_igual(t, antes, [v]) if v.guardadas[0] else ['no repuso']) - {out.id, rec.id}
        mal = {m for m in mal if not (isinstance(m, str) and m.endswith(f'eran {len(antes)}'))}
        otra, f2 = volver_csv(t, primera[0])
        anotar(not freno and not f2 and v.guardadas[0] == 4 and v.codigo == 4 and v.plan.get('sin', (0,))[0] == 1 and len(motivos) == 1
               and ('lo cambió otra persona' in motivos[0]) == ('cancela' not in que) and not mal and not otra.guardadas[0] and otra.codigo == 4,
               f'muere y otra persona {que}: repone {v.guardadas[0]} de 4, deja esa sola aparte y termina con código {v.codigo} '
               f'{freno or motivos[:1]} {list(mal)[:3] or ""}')
        limpiar_tienda(t)


def sin_poder_cerrar(c):
    """El disco se llena justo para el cierre: todo lo anterior queda anotado."""
    original = c.resultado.escribir_en_disco

    def escribir(datos):
        if b',cierre,' in datos:
            raise OSError(errno.ENOSPC, 'No space left on device (simulado)')
        return original(datos)
    c.resultado.escribir_en_disco = escribir


def resultados(ruta):
    """{línea: [(resultado, tiene transacción), ...]} de un CSV, en orden."""
    filas = defaultdict(list)
    for f in ns['Registro'].leer(ruta):
        if f['paso'] in ('salida', 'recepcion'):
            filas[int(f['move_id'])].append((f['resultado'].split(':')[0], bool(f['transaccion'])))
    return filas


def probar_sin_tocar(t):
    """Lo que el CSV dice que esta corrida salteó, no alcanzó o deshizo, y otra persona cambió."""
    cancelar = lambda move: (como_otro_usuario(lambda e: e['stock.move'].browse(move.id)._action_cancel()), cr.rollback(),
                             su.invalidate_all(flush=False))

    def comprobar(que, outs, guardadas, tocada, anotada, limpieza, antes):
        ruta = juntar(os.path.join(CARPETA, f'tocar_{time.time_ns()}'), limpieza.carpeta_csv, 'corrida1')
        dijo = resultados(ruta)[tocada.id][-1] if tocada else None
        v, freno = volver_csv(t, ruta)
        otra, f2 = volver_csv(t, ruta)
        suyas = {tocada.id, *antes[tocada.id]['destinos']} if tocada else set()       # al cancelarla, Odoo borra el vínculo
        mal = [m for m in quedo_igual(t, antes, [v]) if not tocada or m not in suyas
               and not str(m).endswith(f'eran {len(antes)}')]
        anotar(sin_cierre(ruta) and dijo == anotada and not freno and not f2 and v.codigo == otra.codigo == 0
               and v.guardadas[0] == guardadas == limpieza.guardadas[0] and not otra.guardadas[0]
               and v.plan.get('sin') == (0, 0) and not mal,
               f'{que}: repone {v.guardadas[0]} de {guardadas}, código {v.codigo} {freno or v.falta or f2 or ""} {dijo or ""} {mal[:3] or ""}')
        limpiar_tienda(t)
    # 1. Otra persona cancela una mientras corre: la limpieza la saltea, guarda las otras y no puede cerrar
    for como in ('muere al terminar', 'disco lleno al cerrar'):
        outs = simples(t, 6)
        antes = estructura(t)

        def en_medio(c, punto, tanda):
            if (punto, tanda) == ('antes_de_bloquear', 1):
                cancelar(outs[2])
                if como.startswith('disco'):
                    sin_poder_cerrar(c)
            if como.startswith('muere'):
                morir_en('despues_de_guardar', 3)(c, punto, tanda)
        limpieza, _f = correr('commit', t.salida, en_medio)
        comprobar(f'se saltea una que canceló otra persona, y {como}', outs, 5, outs[2],
                  ('salteado', False), limpieza, antes)
    # 2. Corta ordenada después de la primera tanda y no puede cerrar; después otra persona cancela una
    for que, punto_, tocada, anotada in (('a la que no se llegó', 'despues_de_guardar', 4, ('no se llegó', False)),
                                         ('de la tanda deshecha al cortar', 'antes_de_verificar', 2, ('deshecho', False))):
        outs = simples(t, 6)
        antes = estructura(t)

        def cortar(c, punto, tanda):
            if (punto, tanda) == (punto_, 1 if punto_ == 'despues_de_guardar' else 2):
                sin_poder_cerrar(c)
                raise KeyboardInterrupt()
        limpieza, _f = correr('commit', t.salida, cortar)
        cancelar(outs[tocada])
        comprobar(f'corta, no puede cerrar, y otra persona cancela una {que}', outs, 2, outs[tocada], anotada, limpieza, antes)
    # 3. Al revés: la misma cadena figura como no tocada y además quedó guardada. Vale la transacción
    outs, veces = simples(t, 6), []
    antes = estructura(t)

    def repite(c, punto, tanda):                # deshecha por stock nuevo, repetida y guardada; muere en la tanda 2
        if (punto, tanda) == ('antes_de_guardar', 1) and not veces:
            veces.append(1)
            como_otro_usuario(lambda e: e['stock.quant']._update_available_quantity(
                e['product.product'].browse(outs[0].product_id.id), e['stock.location'].browse(t.salida), 2))
        morir_en('despues_de_guardar')(c, punto, tanda)
    limpieza, _f = correr('commit', t.salida, repite)
    comprobar('tanda deshecha, repetida y guardada en la misma corrida, y muere', outs, 3, None, None, limpieza, antes)
    for palabra in ('salteado: ya estaba cancelada o hecha', 'no se llegó'):
        simples(t, 6)
        antes = estructura(t)
        limpieza, _f = correr('commit', t.salida, morir_en('despues_de_guardar'))
        ruta = ruta_resultado(limpieza)
        filas = ns['Registro'].leer(ruta)       # la limpieza no puede dejarlo así: se arma a mano
        os.remove(ruta)
        armado = ns['Registro'](ruta)
        armado.agregar(filas[:1] + [dict(f, resultado=palabra, transaccion='') for f in filas[1:5]] + filas[1:])
        armado.cerrar()
        comprobar(f'CSV armado, dice «{palabra.split(":")[0]}» y después la guarda', None, 4, None, None, limpieza, antes)
    # 4. Con todo guardado, no puede cerrar
    simples(t, 6)
    antes = estructura(t)
    limpieza, _f = correr('commit', t.salida, lambda c, p, n: sin_poder_cerrar(c) if (p, n) == ('antes_de_bloquear', 1) else None)
    comprobar('todo guardado y el disco se llena para el cierre', None, 6, None, None, limpieza, antes)
    simples(t, 4)
    antes, carpeta = estructura(t), os.path.join(CARPETA, f'final_{time.time_ns()}')
    codigo = lanzar(t, 'conexion despues_de_guardar', carpeta).wait(300)        # la tanda 2 es la última
    ruta = glob.glob(os.path.join(carpeta, '*_resultado.csv'))[0]
    v, freno = volver_csv(t, ruta)
    mal = quedo_igual(t, antes, [v])
    anotar(sin_cierre(ruta) and not freno and v.codigo == 0 and v.guardadas[0] == 4 and not mal,
           f'todo guardado y se pierde la conexión para el cierre (terminó con código {codigo}): repone {v.guardadas[0]} de 4, '
           f'código {v.codigo} {freno or v.falta} {mal[:3] or ""}')
    limpiar_tienda(t)


def probar_misma_recepcion(t):
    """La primera muere después de bajar una recepción; la segunda baja la misma."""
    for orden in ((1, 0), (0, 1, 0)):
        prod = producto()
        rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
        a, b = (linea(operacion(2, t.salida, t.transito), prod, q, [rec]) for q in (6, 4))
        pick = linea(operacion(3, EXISTENCIAS, t.salida), prod, 4, [b])
        en_wis(pick.picking_id)
        fechar(rec | a | b | pick, VIEJA)
        simples(t, 4)
        antes, carpeta = estructura(t), os.path.join(CARPETA, f'misma_{time.time_ns()}')
        (primera,) = limpiar_muriendo(t, carpeta, ('despues_de_guardar',), terminar=False)
        anular(pick.picking_id)
        cr.commit()
        limpieza, _f = correr('commit', t.salida)
        corridas = [primera, (juntar(carpeta, limpieza.carpeta_csv, 'corrida2'), limpieza.guardadas[0])]
        vueltas = [volver_csv(t, corridas[i][0]) for i in orden]
        # El preparo lo anuló WIS en el medio: es lo único que no vuelve.
        mal = set(quedo_igual(t, antes, [v for v, _f in vueltas])) - {b.id}
        total, ultima = sum(v.guardadas[0] for v, _f in vueltas), {i: v for i, (v, _f) in zip(orden, vueltas)}
        anotar(not any(f for _v, f in vueltas) and total == 6 and not any(v.falta for v in ultima.values()) and not mal,
               f'dos corridas bajaron la misma recepción, vueltas {[i + 1 for i in orden]}: reponen '
               f'{[v.guardadas[0] for v, _f in vueltas]}, códigos {[v.codigo for v, _f in vueltas]} '
               f'{[f for _v, f in vueltas if f][:1] or ""} {list(mal)[:3] or ""}')
        limpiar_tienda(t)


def probar_vuelta_muerta(t):
    """Muere la vuelta atrás, de verdad y simulada, y se retoma con otros CSV pendientes."""
    for como in ('SIGKILL', *MOMENTOS):
        una_operacion(t, 12)
        antes, carpeta = estructura(t), os.path.join(CARPETA, f'vuelta_{time.time_ns()}')
        corridas = limpiar_muriendo(t, carpeta, ('despues_de_guardar',))        # guarda 4 y después 8
        if como == 'SIGKILL':
            conteo = conteo_sql(t.salida)[0]
            proceso = lanzar(t, 'despues_de_guardar', f'{carpeta}_p', VUELTA_MORIR=corridas[1][0])
            codigo, repuso = proceso.wait(300), conteo_sql(t.salida)[0] - conteo
            muerta = f'{carpeta}_p'
        else:
            v, _f = volver_csv(t, corridas[1][0], al_llegar=morir_en(como))
            codigo, repuso, muerta = -9, v.guardadas[0], v.carpeta_csv
        v1, f1 = volver_csv(t, corridas[0][0])
        v2, f2 = volver_csv(t, corridas[1][0])
        filas = [f for f in csv.DictReader(open(glob.glob(os.path.join(muerta, '*vuelta*_resultado.csv'))[0], encoding='utf-8',
                                                errors='replace')) if f['paso'] in ('salida', 'recepcion')]
        # Lo que repuso la muerta quedó a lo sumo «por guardar» en su CSV: vale lo que está en la base.
        cr.execute("""SELECT split_part(d.name, '_', 2)::int AS viejo, d.res_id, m.picking_id FROM ir_model_data d JOIN stock_move m ON m.id = d.res_id
                       WHERE d.module = '__vuelta_3911__' AND d.model = 'stock.move' AND split_part(d.name, '_', 2) = ANY(%s)""",
                   [[f['move_id'] for f in filas]])
        nuevos = {f['res_id']: (f['viejo'], f['picking_id']) for f in cr.dictfetchall()}
        cr.rollback()
        ahora = estructura(t, {n: v for n, (v, _p) in nuevos.items()} | reemplazos([v1, v2])[0])
        esperado = 2 if como == 'antes_de_guardar' else 4
        anotar(codigo == -9 and repuso == esperado and not (f1 or f2 or v1.falta or v2.falta) and v1.guardadas[0] == 4
               and v2.guardadas[0] == 8 - repuso and ahora.keys() == antes.keys() and len(ahora) == 24
               and all(ahora[i]['linea.product_uom_qty'] == antes[i]['linea.product_uom_qty'] and ahora[i]['origenes'] == antes[i]['origenes']
                       and ahora[i]['destinos'] == antes[i]['destinos'] for i in antes),
               f'la vuelta del segundo CSV muere ({como}) con {repuso} repuestas; sigue el primero ({v1.guardadas[0]}) y se retoma '
               f'el segundo ({v2.guardadas[0]}): todo una sola vez {f1 or f2 or v1.falta or v2.falta}')
        limpiar_tienda(t)


def probar_cron_al_retomar(t):
    for orden in ((0, 1), (1, 0)):
        op, _sale = una_operacion(t, 8)
        enviada = linea(op, producto(), 3)
        envio = linea(operacion(2, t.salida, t.transito), enviada.product_id, 3, [enviada])
        hacer(envio, 3)
        envio.write({'date': datetime.now() - timedelta(days=15)})
        fechar(enviada | envio, VIEJA)
        cr.commit()
        antes, carpeta = estructura(t), os.path.join(CARPETA, f'cron_{time.time_ns()}')
        antes.pop(enviada.id)                   # ésa la recibe el cron
        (primera,) = limpiar_muriendo(t, carpeta, ('despues_de_guardar',), terminar=False)
        correr_cron(t)
        limpieza, _f = correr('commit', t.salida)
        corridas = [primera, (juntar(carpeta, limpieza.carpeta_csv, 'corrida2'), limpieza.guardadas[0])]
        correr_cron(t, dias=0)
        estado_op = op.state
        volver_todas(t, f'muere, cron 86 ({op.name} en {estado_op}), se retoma, cron 86', antes, corridas, orden)
        limpiar_tienda(t)


def probar_nada_guardado(t):
    vacia, _f = correr('commit', t.salida)
    una_operacion(t, 4)
    sin_tandas, _f = correr('commit', t.salida, morir_en('antes_de_guardar', 1))
    for nombre, ruta in (('sin nada que limpiar', ruta_resultado(vacia)), ('muerta en la primera tanda', ruta_resultado(sin_tandas))):
        antes = huella()
        for modo in ('informe', 'prueba', 'commit'):
            with contextlib.redirect_stdout(io.StringIO()) as pantalla:
                v, freno = volver_csv(t, ruta, modo)
            anotar(not freno and v.codigo == 0 and 'no hay nada para reponer' in pantalla.getvalue() and huella() == antes
                   and not glob.glob(os.path.join(v.carpeta_csv, '*.csv')),
                   f'CSV de una limpieza {nombre}, {modo}: dice que no hay nada, código {v.codigo}, sin escribir {freno or ""}')
    limpiar_tienda(t)


def probar_tanda_repetida(t):
    """La tanda 1 se deshace por stock nuevo y se repite: la misma línea queda en dos transacciones."""
    outs = simples(t, 6)
    antes, veces = estructura(t), []

    def llega_stock(_c, punto, tanda):
        if (punto, tanda) == ('antes_de_guardar', 1) and not veces:
            veces.append(1)
            como_otro_usuario(lambda e: e['stock.quant']._update_available_quantity(
                e['product.product'].browse(outs[0].product_id.id), e['stock.location'].browse(t.salida), 2))
    limpieza, _f = correr('commit', t.salida, llega_stock)
    filas = [f for f in csv.DictReader(open(ruta_resultado(limpieza), encoding='utf-8')) if f['paso'] == 'salida' and f['transaccion']]
    dos_veces = {f['move_id'] for f in filas if len({g['transaccion'] for g in filas if g['move_id'] == f['move_id']}) == 2}
    primera, f1 = volver_csv(t, ruta_resultado(limpieza))
    mal = quedo_igual(t, antes, [primera])
    segunda, f2 = volver_csv(t, ruta_resultado(limpieza))
    plan = segunda.plan
    anotar(len(dos_veces) == 1 and not f1 and not primera.falta and primera.guardadas[0] == 5 and not mal,
           f'tanda deshecha y repetida ({len(dos_veces)} línea en dos transacciones): la vuelta repone {primera.guardadas[0]} de 5 {f1 or primera.falta}')
    anotar(not f2 and segunda.codigo == 0 and plan['guardado'] == plan['ya'] == (5, 50.0) and not plan['n'],
           f'   volver otra vez: guardado {plan["guardado"]}, ya repuesto {plan["ya"]}, código {segunda.codigo} {f2 or segunda.falta}')
    limpiar_tienda(t)


class VueltaEnCurso(CorridaVuelta):
    """La base contesta que las transacciones de la limpieza siguen en curso."""

    def _consultar(self, sql, args=None):
        return [{'estado': 'in progress'}] if 'txid_status' in sql else super()._consultar(sql, args)


def probar_en_curso(t):
    # Simulada: la tanda 1 quedó guardada y la 2 no, y la base no lo dice de ninguna
    una_operacion(t, 8)
    antes, carpeta = estructura(t), os.path.join(CARPETA, f'curso_{time.time_ns()}')
    (primera,) = limpiar_muriendo(t, carpeta, ('antes_de_guardar',), terminar=False)
    v, freno = correr('commit', t.salida, clase=VueltaEnCurso, RESULTADO=primera[0])
    mal = quedo_igual(t, antes, [v])
    anotar(not freno and v.codigo == 0 and v.guardadas[0] == 2 and v.plan['guardado'][0] == 2 and not mal,
           f'transacción en curso, sin marca: decide por cómo están las líneas, repone {v.guardadas[0]} de 2 {freno or v.falta} {mal[:3] or ""}')
    v, freno = correr('commit', t.salida, clase=VueltaEnCurso, RESULTADO=primera[0])
    anotar(not freno and v.codigo == 0 and v.plan['guardado'] == v.plan['ya'] == (2, 20.0) and not v.guardadas[0],
           f'transacción en curso, con marca: está repuesta. Guardado {v.plan["guardado"]}, ya {v.plan["ya"]}, código {v.codigo} {freno or v.falta}')
    limpiar_tienda(t)

    # De verdad: la limpieza dejó de responder antes de guardar la tanda 2, y sigue viva en la base
    simples(t, 8)
    antes, carpeta = estructura(t), os.path.join(CARPETA, f'viva_{time.time_ns()}')
    proceso = lanzar(t, 'congelar antes_de_guardar', carpeta)
    _pid, estado_ = os.waitpid(proceso.pid, os.WUNTRACED)
    try:
        ruta = glob.glob(os.path.join(carpeta, '*_resultado.csv'))[0]
        with open(ruta, encoding='utf-8') as archivo:
            transaccion = max(int(f['transaccion']) for f in csv.DictReader(archivo) if f['transaccion'])
        cr.execute('SELECT txid_status(%s)', [transaccion])
        dice = cr.fetchone()[0]
        limpia = huella()
        frenos = [volver_csv(t, ruta, modo, LIMITE_U=1000, ESPERADO_LINEAS=2, ESPERADO_U=20)[1] for modo in ('prueba', 'commit')]
        informe, freno = volver_csv(t, ruta, 'informe')
        anotar(os.WIFSTOPPED(estado_) and dice == 'in progress' and all('candado' in (f or '') for f in frenos) and huella() == limpia,
               f'la limpieza sigue viva en la base ({dice}): prueba y commit no arrancan. {frenos[1]}')
        anotar(not freno and informe.plan['n'] == 2 and informe.plan['guardado'][0] == 2,
               f'   el informe, que no escribe, sí se puede: 2 guardadas y la que está en curso no la cuenta {freno or ""}')
    finally:
        os.kill(proceso.pid, signal.SIGKILL)
        proceso.wait(60)
    for _i in range(100):                       # hasta que PostgreSQL nota que murió
        cr.rollback()
        if not candados():
            break
        time.sleep(0.1)
    v, freno = volver_csv(t, ruta)
    mal = quedo_igual(t, antes, [v])
    anotar(not freno and v.codigo == 0 and v.guardadas[0] == 2 and not mal, f'   cuando muere, la vuelta repone sus {v.guardadas[0]} {freno or ""} {mal[:3] or ""}')
    limpiar_tienda(t)


def probar_csv_ajenos(t, otra):
    """En la carpeta hay de todo: sólo se usa lo de una limpieza guardada de esta tienda."""
    una_operacion(t, 8)
    antes, carpeta = estructura(t), os.path.join(CARPETA, f'ajenos_{time.time_ns()}')
    corridas = limpiar_muriendo(t, carpeta, ('despues_de_guardar',))
    simples(otra, 2)
    ajena, _f = correr('commit', otra.salida)
    juntar(carpeta, ajena.carpeta_csv, 'otra_tienda')
    juntar(carpeta, correr('prueba', otra.salida)[0].carpeta_csv, 'una_prueba')
    with open(corridas[1][0], encoding='utf-8', newline='') as archivo:
        texto = archivo.read()
    for nombre, contenido in (('basura', '\x00\xff no es nada'), ('vacio', ''), ('de_otra_base', texto.replace(base, 'bots_otra')),
                              ('no_cierra', texto.replace(',cancelar,', ',bajar,', 1))):
        with open(os.path.join(carpeta, f'{nombre}_resultado.csv'), 'w', encoding='utf-8', newline='') as archivo:
            archivo.write(contenido)
    with contextlib.redirect_stdout(io.StringIO()) as pantalla:
        informe, freno = volver_csv(t, corridas[0][0], 'informe')
    texto = pantalla.getvalue()
    lineas = [l.strip() for l in texto.splitlines() if '_resultado.csv' in l and ('no uso' in l or 'uso ' in l)]
    anotar(not freno and informe.plan.get('sin') == (0, 0) and 'uso corrida2_resultado.csv: guardó 4 líneas de salida' in texto
           and all(any(f'{n}_resultado.csv' in l and 'no uso' in l for l in lineas)
                   for n in ('basura', 'vacio', 'de_otra_base', 'no_cierra', 'otra_tienda', 'una_prueba')),
           f'CSV ajenos, ilegibles o cambiados: no frenan, se nombran y se ignoran {freno or lineas}')
    # Con el CSV que explica todo dañado, lo suyo queda sin explicación
    os.remove(corridas[1][0])
    informe, freno = volver_csv(t, corridas[0][0], 'informe')
    anotar(not freno and informe.plan.get('sin') == (4, 40.0), f'   si el único que explica no cierra su cadena, no explica nada {freno or ""}')
    limpiar_tienda(t)
    limpiar_tienda(otra)


def paso_retomar():
    tandas_de(2)
    t, otra = tiendas_limpias(2)
    print(f'== Limpiezas que mueren y se retoman, en {t.salida}')
    partes = {
        'reales2': lambda: probar_muertes_reales(1, lambda _i: ((0, 1), (1, 0))),
        'reales3': lambda: probar_muertes_reales(2, lambda i: (list(itertools.permutations(range(3)))[i % 6],)),
        'ordenes': lambda: probar_ordenes(t), 'antes': lambda: probar_volver_antes(t),
        'carpeta': lambda: probar_otra_carpeta(t), 'tocado': lambda: probar_csv_tocado(t),
        'otro': lambda: probar_otro_la_cambio(t), 'sintocar': lambda: probar_sin_tocar(t), 'misma': lambda: probar_misma_recepcion(t), 'vuelta': lambda: probar_vuelta_muerta(t),
        'cron': lambda: probar_cron_al_retomar(t), 'nada': lambda: probar_nada_guardado(t),
        'repetida': lambda: probar_tanda_repetida(t), 'curso': lambda: probar_en_curso(t), 'ajenos': lambda: probar_csv_ajenos(t, otra)}
    for nombre in (os.environ.get('PARTES') or ' '.join(partes)).split():
        try:
            partes[nombre]()
        except Exception as error:  # noqa: BLE001 - que una caída no tape a las demás
            anotar(False, f'{nombre}: se cayó con {type(error).__name__}: {str(error)[:200]}')
            limpiar_tienda(t)
    tandas_de(200)


# ---------------------------------------------------------------- PASO=muestra

def paso_muestra():
    """Carga los CSV de la muestra real y compara id por id con lo esperado.

    Los ids van corridos en `corrimiento`, así se vuelve al de producción restando. Los productos se
    reemplazan por otros de la misma unidad, sin stock ni movimientos en POLO.
    """
    carpeta = os.environ['CARPETA_MUESTRA']
    corrimiento = int(os.environ.get('CORRIMIENTO') or 500_000_000)
    medio = os.environ.get('MEDIO') or ''
    retirar_muestras()

    def tabla(nombre):
        with open(os.path.join(carpeta, f'{nombre}.csv'), encoding='utf-8') as archivo:
            return [{k: (None if v == '' else v) for k, v in f.items()} for f in csv.DictReader(archivo)]

    def corto(valor):
        """Los agregados a mano traen números enormes: se achican para que entren con el corrimiento."""
        return int(valor) if int(valor) < 49_000_000 else 49_000_000 + int(valor) % 900_000

    def ajustar(valor):
        return corto(valor) + corrimiento if valor else None

    def insertar(nombre, filas):
        for f in filas:
            cr.execute(f"INSERT INTO {nombre} ({', '.join(f)}) VALUES ({', '.join(['%s'] * len(f))})",
                       list(f.values()))

    pickings, moves, vinculos = tabla('operaciones'), tabla('movimientos'), tabla('vinculos')
    cr.execute('SELECT count(*) FROM stock_move WHERE id > %s AND id <= %s', [corrimiento, corrimiento + 50_000_000])
    assert not cr.fetchone()[0], 'ya hay una muestra cargada con ese corrimiento'

    # Ubicaciones y tipos: los de esta base; lo que falta (una tienda nueva) se crea.
    ubicaciones, faltan = {}, []
    todas = [u for u in tabla('ubicaciones') if u['usage'] != 'view']
    cr.execute("SELECT complete_name FROM stock_location WHERE usage = 'transit'")
    transitos = {f[0].split(' (')[0] for f in cr.fetchall()}
    nuevas = [u['complete_name'] for u in todas if u['usage'] == 'transit' and u['complete_name'] not in transitos]
    for u in todas:
        tienda = u['complete_name'].split('Transito a ')[-1].split('POLO/Salida ')[-1]
        if nuevas and (u['complete_name'].split('/')[0] == nuevas[0].split('/')[0]
                       or f'Transito a {tienda}' == nuevas[0].split('/')[-1]):
            faltan.append(u)            # la tienda no existe en esta base: se crea entera, cada vez
            continue
        cr.execute("""SELECT id FROM stock_location WHERE usage = %s AND (complete_name = %s
                       OR complete_name LIKE %s) ORDER BY id = %s DESC LIMIT 1""",
                   [u['usage'], u['complete_name'], u['complete_name'] + ' (%', int(u['id'])])
        fila = cr.fetchone()
        if fila:
            ubicaciones[u['id']] = fila[0]
        else:
            faltan.append(u)
    if faltan:
        cr.execute("SELECT count(*) FROM stock_warehouse WHERE code LIKE 'M39%%'")
        n = cr.fetchone()[0]
        almacen = su['stock.warehouse'].create({'name': f'MUESTRA 3911 {n}', 'code': f'M39{n:02d}'})
        madre = {'transit': almacen.view_location_id.id, 'internal': su['stock.location'].browse(11).location_id.id}
        for u in faltan:
            nombre = u['complete_name'].split('/')[-1]
            ubicaciones[u['id']] = almacen.lot_stock_id.id if nombre == 'Existencias' else su[
                'stock.location'].create({'name': nombre, 'usage': u['usage'], 'location_id': madre[u['usage']]}).id
        print(f'   creadas: {[u["complete_name"] for u in faltan]}')
    tipos = {}
    for tipo in tabla('tipos'):
        existe = su['stock.picking.type'].browse(int(tipo['id'])).exists()
        if not existe or existe.code != tipo['code'] or (existe.sequence_code or '') != tipo['sequence_code']:
            assert tipo['code'] == 'incoming', f'falta el tipo {tipo}'
            existe = su['stock.picking.type'].browse(274).copy({
                'name': f'Muestra 3911 {tipo["id"]}', 'sequence_code': f'M{tipo["id"]}-{corrimiento // 10 ** 8}',
                'default_location_dest_id': ubicaciones[tipo['default_location_dest_id']],
                'warehouse_id': su['stock.location'].browse(ubicaciones[tipo['default_location_dest_id']]).warehouse_id.id})
            existe.forum_autoconfirmar_recepcion = tipo['forum_autoconfirmar_recepcion'] == 'True'   # copy() no la trae
            print(f'   tipo {tipo["id"]} ({tipo["sequence_code"]}) creado como {existe.id}')
        tipos[tipo['id']] = existe.id
    su.flush_all()
    cr.execute("""
        SELECT p.id, t.uom_id FROM product_product p JOIN product_template t ON t.id = p.product_tmpl_id
         WHERE p.active AND t.active AND t.type = 'product' AND t.tracking = 'none'
           AND NOT EXISTS (SELECT 1 FROM stock_move m WHERE m.product_id = p.id AND m.picking_type_id IS NOT NULL)
           AND NOT EXISTS (SELECT 1 FROM stock_quant q JOIN stock_location l ON l.id = q.location_id
                            WHERE q.product_id = p.id AND (l.usage = 'transit' OR l.complete_name LIKE 'POLO/%%'))
         ORDER BY (SELECT count(*) FROM stock_warehouse_orderpoint o WHERE o.product_id = p.id), p.id""")
    libres = defaultdict(list)
    for producto_id, uom_id in cr.fetchall():
        libres[uom_id].append(producto_id)          # al final, los que tienen más reglas
    productos = {p['id']: libres[int(p['uom_id'])].pop() for p in tabla('productos')}
    cr.execute('SELECT (SELECT min(id) FROM sale_order), (SELECT min(id) FROM sale_order_line)')
    venta, linea_venta = cr.fetchone()

    def ubicar(f):
        return {k: ubicaciones[f[k]] for k in ('location_id', 'location_dest_id')}

    insertar('stock_picking', [dict(
        ubicar(p), id=ajustar(p['id']), name=f'{p["name"]}/muestra {corrimiento}', picking_type_id=tipos[p['picking_type_id']],
        state=p['state'], sale_id=venta if p['sale_id'] else None, wms_estado=p['wms_estado'],
        codigo_unico=p['codigo_unico'], wis_envio_retenido=p['wis_envio_retenido'], company_id=1, priority='0',
        move_type=p['move_type'], scheduled_date=p['scheduled_date'], create_date=p['create_date'], write_date=p['create_date']) for p in pickings])
    insertar('stock_move', [dict(
        ubicar(m), id=ajustar(m['id']), name='muestra 3911', picking_id=ajustar(m['picking_id']),
        picking_type_id=tipos.get(m['picking_type_id']), product_id=productos[m['product_id']],
        product_uom=m['product_uom'], product_uom_qty=m['product_uom_qty'], product_qty=m['product_qty'],
        quantity=m['quantity'], picked=m['picked'], state=m['state'],
        sale_line_id=linea_venta if m['tiene_linea_venta'] == 'True' else None,
        procure_method=m['procure_method'], propagate_cancel=m['propagate_cancel'], scrapped=m['scrapped'], priority='0',
        company_id=1, date=m['date'], date_deadline=m['date_deadline'], create_date=m['create_date'],
        write_date=m['create_date']) for m in moves])
    ids = {m['id'] for m in moves}
    adentro = [v for v in vinculos if v['move_orig_id'] in ids and v['move_dest_id'] in ids]
    insertar('stock_move_move_rel', [{k: ajustar(v[k]) for k in ('move_orig_id', 'move_dest_id')} for v in adentro])
    insertar('stock_move_line', [dict(
        ubicar(m), id=ajustar(m['id']), move_id=ajustar(m['move_id']), picking_id=ajustar(m['picking_id']),
        product_id=productos[m['product_id']], product_uom_id=m['product_uom_id'], quantity=m['quantity'],
        quantity_product_uom=m['quantity'], picked=m['picked'], state=m['state'], company_id=1, date=NUEVA)
        for m in tabla('detalle')])
    insertar('stock_quant', [dict(
        product_id=productos[q['product_id']], location_id=ubicaciones[q['location_id']], quantity=q['quantity'],
        reserved_quantity=q['reserved_quantity'], company_id=1, in_date=NUEVA) for q in tabla('stock')])
    if os.environ.get('PROPAGA') == 'si':           # la misma muestra, con propagate_cancel en todo
        cr.execute('UPDATE stock_move SET propagate_cancel = true WHERE id > %s AND id <= %s',
                   [corrimiento, corrimiento + 50_000_000])
    if faltan:                                      # la tienda nueva, con una regla manual por producto
        su['stock.warehouse.orderpoint'].create([{
            'product_id': p, 'warehouse_id': almacen.id, 'location_id': almacen.lot_stock_id.id,
            'trigger': 'manual', 'product_min_qty': 1, 'product_max_qty': 2} for p in productos.values()])
    cr.execute("""UPDATE stock_picking p SET date_deadline = (SELECT min(m.date_deadline) FROM stock_move m
                    WHERE m.picking_id = p.id), has_deadline_issue = false WHERE id > %s AND id <= %s""",
               [corrimiento, corrimiento + 50_000_000])
    su.invalidate_all()
    cargados = Move.search([('id', '>', corrimiento), ('id', '<=', corrimiento + 50_000_000)])
    ops, guardado = cargados.picking_id, {}
    for campo in ('state', 'scheduled_date'):
        guardado[campo] = {p.id: p[campo] for p in ops}
    ops.is_locked = True
    # La muestra no trae los campos calculados. El estado y la fecha prevista sí: se recalculan igual,
    # como haría Odoo al tocar la operación, y se dice en cuáles lo guardado no era eso.
    for registros, campos in ((cargados, ('weight', 'is_done', 'unit_factor', 'delay_alert_date')),
                              (ops, ('weight', 'state', 'scheduled_date', 'has_deadline_issue', 'remito_warehouse_id',
                                      'wis_skip_eremito'))):
        for campo in campos:
            su.add_to_compute(registros._fields[campo], registros)
    su.flush_all()
    for campo, valores in guardado.items():
        otras = [(p.name.split('/muestra')[0], valores[p.id], p[campo]) for p in ops if valores[p.id] != p[campo]]
        print(f'   {campo}: {len(otras)} de {len(ops)} operaciones reales no coinciden con lo que calcula Odoo {otras[:3]}')
    if os.path.exists(os.path.join(carpeta, 'cambios_a_mano.csv')):
        # Le cambiaron el estado a algunos movimientos: se acomodan su detalle y su operación.
        rango = [corrimiento, corrimiento + 50_000_000]
        cr.execute("""DELETE FROM stock_move_line l USING stock_move m WHERE m.id = l.move_id AND m.state = 'cancel'
                       AND m.id > %s AND m.id <= %s""", rango)
        cr.execute("""UPDATE stock_move_line l SET state = m.state, picked = (m.state = 'done') FROM stock_move m
                       WHERE m.id = l.move_id AND m.id > %s AND m.id <= %s""", rango)
        cr.execute("""INSERT INTO stock_move_line (move_id, picking_id, product_id, product_uom_id, quantity,
                             quantity_product_uom, picked, state, location_id, location_dest_id, company_id, date)
                      SELECT m.id, m.picking_id, m.product_id, m.product_uom, m.quantity, m.quantity, m.state = 'done',
                             m.state, m.location_id, m.location_dest_id, m.company_id, m.date
                        FROM stock_move m WHERE m.id > %s AND m.id <= %s AND m.quantity > 0 AND m.state <> 'cancel'
                         AND NOT EXISTS (SELECT 1 FROM stock_move_line l WHERE l.move_id = m.id)""", rango)
        cr.execute("""UPDATE stock_picking p SET state = CASE WHEN x.canceladas = x.n THEN 'cancel' ELSE 'done' END
                        FROM (SELECT picking_id, count(*) AS n, count(*) FILTER (WHERE state = 'cancel') AS canceladas,
                                     count(*) FILTER (WHERE state IN ('done', 'cancel')) AS cerradas
                                FROM stock_move WHERE id > %s AND id <= %s GROUP BY picking_id) x
                       WHERE p.id = x.picking_id AND x.cerradas = x.n AND p.state NOT IN ('done', 'cancel')""", rango)
    su.flush_all()
    cr.commit()
    su.invalidate_all()
    print(f'== Muestra {os.path.basename(carpeta)}: {len(moves)} movimientos, {len(pickings)} operaciones, '
          f'{len(adentro)} vínculos ({len(vinculos) - len(adentro)} con una punta afuera)')

    # La muestra lista también las que no son OUT ni OUTCROSS: el script no las lee.
    esperadas = [f for f in tabla('esperado_salidas') if f['motivo'] != 'fuera del filtro: tipo de operación']
    esperadas_rec = tabla('esperado_recepciones')
    for f in esperadas_rec:
        f['accion'] = f['accion'].replace('ya cerrada', 'no se toca')       # el script la lista y no la escribe
    en_base = {corto(m['id']): (m['state'], float(m['product_uom_qty']), float(m['quantity'] or 0)) for m in moves}
    destino = {m['id']: ubicaciones[m['location_id']] for m in moves}
    salidas = sorted({destino[f['id']] for f in esperadas})
    nombres = {'nada': 'no se toca', 'cancelar': 'cancela', 'bajar': 'baja'}

    def comparar(titulo, que, esperado, real):
        distintas = sorted(i for i in esperado.keys() | real.keys() if esperado.get(i) != real.get(i))
        anotar(not distintas, f'{titulo}: {que}, {len(esperado)} esperadas y {len(distintas)} distintas')
        for i in distintas[:30]:
            print(f'      {i}: se esperaba {esperado.get(i)} y dio {real.get(i)}')
        return not distintas

    def comparar_plan(titulo, corridas):
        filas = [f for c in corridas for f in leer_csv(c, 'plan')
                 if corrimiento < int(f['move_id']) <= corrimiento + 50_000_000]
        por_id = lambda paso: {int(f['move_id']) - corrimiento: f for f in filas if f['paso'] == paso}
        bien = comparar(titulo, 'salidas (cantidad, acción y motivo)', {
            corto(f['id']): (float(f['cantidad_antes']), float(f['cantidad_final']), f['accion'], f['motivo'])
            for f in esperadas}, {
            i: (float(f['cantidad_antes']), float(f['cantidad_despues']), nombres[f['accion']], f['motivo'])
            for i, f in por_id('salida').items()})
        motivos_ = {corto(f['id']): f['motivo'] for f in esperadas_rec if f.get('motivo')}
        seguro = {corto(f['id']): float(f['recibido_seguro']) for f in esperadas_rec if f.get('recibido_seguro')}
        reales = {g['recepcion']['id'] - corrimiento: g['recepcion'] for c in corridas for g in c.plan['grupos']}
        bien = comparar(titulo, 'recepciones (motivo)', motivos_, {
            i: f['motivo'] for i, f in por_id('recepcion').items() if i in motivos_}) and bien
        if seguro:
            bien = comparar(titulo, 'recepciones (recibido seguro)', seguro, {
                i: reales[i]['recibida_segura_b'] for i in seguro if i in reales}) and bien
        return comparar(titulo, 'recepciones (cantidad y acción)', {
            corto(f['id']): (float(f['cantidad_antes']), float(f['cantidad_final']), f['accion'])
            for f in esperadas_rec}, {
            i: (float(f['cantidad_antes']), float(f['cantidad_despues']), nombres[f['accion']])
            for i, f in por_id('recepcion').items()}) and bien

    antes = huella()
    for modo in ('informe', 'prueba'):
        corridas = [correr(modo, s) for s in salidas]
        anotar(not any(f for _c, f in corridas) and huella() == antes, f'{modo} no deja ningún cambio')
        if not comparar_plan(modo, [c for c, _f in corridas]):
            print('   NO SE SIGUE: primero se informa la diferencia')
            return
        if os.path.exists(os.path.join(carpeta, 'esperado_avisos.csv')):
            avisos, listados = tabla('esperado_avisos'), {}
            for c, _f in corridas:
                for ruta in glob.glob(os.path.join(c.carpeta_csv, '*_revisar.csv')):
                    listados.update({int(f['move_id']) - corrimiento: f['motivo'] for f in leer_csv(c, 'revisar')})
            comparar(modo, 'avisos (va a la lista, y con qué motivo)',
                     {corto(a['id']): a['motivo_en_la_lista'] for a in avisos},
                     {corto(a['id']): listados.get(corto(a['id'])) for a in avisos})
            contadas = [a for a in avisos if a['aviso'] == 'pedido nuevo con preparo de menos']
            propias = [l for c, _f in corridas for l in c.plan['lineas']
                       if corrimiento < l['id'] <= corrimiento + 50_000_000]
            cuantas = corridas[0][0].nuevos_de_menos(propias)
            cr.rollback()
            anotar(len(cuantas) == len(contadas) and all(nueva for nueva, _u in cuantas),
                   f'{modo}: pedidos nuevos con preparo de menos, sólo contados: {cuantas}')
    fotos = {}
    for s in salidas:
        t = Tienda.__new__(Tienda)
        t.salida = s
        cr.execute("""
            SELECT m.location_dest_id, r.picking_type_id FROM stock_move m
              JOIN stock_location l ON l.id = m.location_dest_id AND l.usage = 'transit'
              LEFT JOIN stock_move_move_rel v ON v.move_orig_id = m.id
              LEFT JOIN stock_move r ON r.id = v.move_dest_id
              LEFT JOIN stock_picking_type k ON k.id = r.picking_type_id AND k.code = 'incoming'
             WHERE m.location_id = %s AND m.id > %s
             GROUP BY 1, 2 ORDER BY bool_or(k.forum_autoconfirmar_recepcion) DESC NULLS LAST, count(*) DESC LIMIT 1""", [s, corrimiento])
        t.transito, t.tipo_recepcion = cr.fetchone()
        fotos[s] = (t, estructura(t), conteo_por_motivo(s))
    inicio, partes = time.time(), {}
    if medio in ('tres', 'muertas'):
        for s in salidas:                           # la misma limpieza, en tres corridas y tres CSV
            tandas_de(max(1, sum(1 for f in esperadas if f['accion'] != 'no se toca') // 10))
            ultima = []

            def cortar(_c, punto, tanda):
                if (punto, tanda) == ('despues_de_guardar', 3):
                    raise KeyboardInterrupt()
            juntas = os.path.join(CARPETA, f'muertas_{time.time_ns()}')
            for n_, al_llegar in enumerate((cortar, cortar, None), 1):
                if medio == 'muertas' and al_llegar:
                    al_llegar = morir_en('despues_de_guardar', 3)
                ultima.append(correr('commit', s, al_llegar))
                if medio == 'muertas':
                    ultima[-1][0].ruta_junta = juntar(juntas, ultima[-1][0].carpeta_csv, f'corrida{n_}')
                    assert sin_cierre(ultima[-1][0].ruta_junta) == (n_ < 3)
            partes[s] = [c for c, _f in ultima]
            tandas_de(200)
            anotar(not ultima[-1][1] and all(c.guardadas[0] for c in partes[s]),
                   f'limpieza en tres corridas: {[c.guardadas[0] for c in partes[s]]} líneas {ultima[-1][1] or ""}')
        corridas = [(partes[s][0], None) for s in salidas]      # el plan de la primera es el entero
    else:
        corridas = [correr('commit', s) for s in salidas]
        partes = {c.sucursal: [c] for c, _f in corridas}
    total = time.time() - inicio
    anotar(not any(f for _c, f in corridas), f'commit termina {[f for _c, f in corridas if f]}')
    comparar_plan('commit', [c for c, _f in corridas])
    finales = {corto(f['id']): float(f['cantidad_final']) for f in esperadas + esperadas_rec
               if f['accion'] != 'no se toca'}
    cr.execute("""SELECT id - %s AS id, state, product_uom_qty::float8 AS pedida, COALESCE(quantity, 0)::float8 AS hecha
                    FROM stock_move WHERE id > %s AND id <= %s""",
               [corrimiento, corrimiento, corrimiento + 50_000_000])
    ahora = {f['id']: (f['state'], f['pedida'], f['hecha']) for f in cr.dictfetchall()}
    comparar('en la base después de commit', 'movimientos que cambian', finales,
             {i: 0.0 if ahora[i][0] == 'cancel' else ahora[i][1] for i in finales})
    comparar('en la base después de commit', 'los demás movimientos, preparos incluidos (estado, pedida, reservada)',
             {i: v for i, v in en_base.items() if i not in finales},
             {i: v for i, v in ahora.items() if i not in finales})
    despues = huella()
    otras = [correr('commit', s) for s in salidas]
    anotar(not any(f for _c, f in otras) and not sum(c.guardadas[0] for c, _f in otras) and huella() == despues,
           'una segunda corrida toca 0 líneas')
    n, u = (sum(c.guardadas[k] for lista in partes.values() for c in lista) for k in (0, 1))
    segundos = sum(c.segundos for lista in partes.values() for c in lista)
    evaluadas = sum(len(c.plan['lineas']) for c, _f in corridas)
    print(f'   commit: {n} salidas y {len(esperadas_rec)} recepciones, {u:g} u., en {segundos:.1f} s de escritura y '
          f'{total:.1f} s en total · {60 * (n + len(esperadas_rec)) / segundos:.0f} líneas por minuto · '
          f'{evaluadas} evaluadas · {sum(c.consultas for c, _f in corridas)} consultas')
    vivas = [r['recepcion'] for c, _f in corridas for r in c.plan['grupos'] if r['recepcion']['sin_salida']]
    print(f'   recepciones que quedan vivas sin salida abierta: '
          f'{[(r["id"] - corrimiento, r["motivo"].split(": ")[-1]) for r in vivas]}')
    su.invalidate_all()
    recs = Move.browse([r['id'] for r in vivas])
    # Pueden reservar lo que les mandó su propio envío y todavía no recibieron; nunca más que eso.
    topes = {r['id']: max(r['reservada'], r['enviada_b'] - r['recibida_segura_b']) for r in vivas}
    antes_reserva = [(m.procure_method, m.move_orig_ids.ids) for m in recs]
    for m in recs:                                   # mercadería ajena en el mismo Tránsito
        stock(m.product_id, m.location_id.id, 50)
    Move.search(su['procurement.group']._get_moves_to_assign_domain(False) + [('id', 'in', recs.ids)])._action_assign()
    for m in recs:
        with contextlib.suppress(Exception):
            m.picking_id.action_assign()
    anotar([(m.procure_method, m.move_orig_ids.ids) for m in recs] == antes_reserva
           and all(m.quantity <= topes[m.id] for m in recs),
           f'ni el planificador ni el botón les reservan mercadería ajena: '
           f'{[(m.id - corrimiento, m.quantity, "de", topes[m.id]) for m in recs]}')
    cr.rollback()
    su.invalidate_all(flush=False)
    hay_esperado = os.path.exists(os.path.join(carpeta, 'esperado_vuelta.csv'))

    def cruzar(vueltas, repuestas=None):
        """La base contra `esperado_vuelta.csv`, que no sale de estas pruebas. Sin `repuestas`, el archivo entero."""
        movimientos, _o = reemplazos(vueltas)
        hoy = {v: n for n, v in movimientos.items()}
        numeros = lambda texto: sorted(corto(i) for i in (texto or '').split())
        debe = {corto(f['id']): (
            float(f['vuelve_a_cantidad']), f['vuelve_a_estado'], float(f['vuelve_a_reservado'] or 0), f['propagate_cancel'],
            f['procure_method'], numeros(f['origenes']), numeros(f['destinos'])) for f in tabla('esperado_vuelta')}
        ids = repuestas if repuestas is not None else {i + corrimiento for i in debe}
        cr.rollback()
        cr.execute("""SELECT m.id, m.state, m.product_uom_qty::float8 AS pide, COALESCE(m.quantity, 0)::float8 AS reserva,
                             COALESCE(m.propagate_cancel, false) AS propaga, m.procure_method AS metodo,
                             ARRAY(SELECT move_orig_id FROM stock_move_move_rel WHERE move_dest_id = m.id) AS origenes,
                             ARRAY(SELECT move_dest_id FROM stock_move_move_rel WHERE move_orig_id = m.id) AS destinos
                        FROM stock_move m WHERE m.id = ANY(%s)""", [[hoy.get(i, i) for i in ids]])
        llevar = lambda ids_: sorted(movimientos.get(i, i) - corrimiento for i in ids_)
        real = {movimientos.get(f['id'], f['id']) - corrimiento: (
            f['pide'], f['state'], f['reserva'], str(f['propaga']), f['metodo'], llevar(f['origenes']),
            llevar(f['destinos'])) for f in cr.dictfetchall()}
        cr.rollback()
        comparar('esperado_vuelta.csv' + ('' if repuestas is not None else ' completo'),
                 'cantidad, estado, reservado, propagate_cancel, método y vínculos',
                 debe if repuestas is None else {i: v for i, v in debe.items() if i in real}, real)
        return real

    for corrida, _f in corridas:
        if not corrida.guardadas[0]:
            continue
        t, foto_, conteo = fotos[corrida.sucursal]
        limpiezas = partes[t.salida][1:] + partes[t.salida][:1]         # en otro orden que el de la ida
        print(f'== Ida y vuelta, Salida {t.salida} {medio}')
        if not medio.startswith('cron'):
            volver_y_comparar(t, limpiezas, foto_, conteo, decisiones(corrida), cruzar if hay_esperado else None)
            continue
        hechos = correr_cron(t, dias=0 if medio == 'cron0' else None)
        anotar(bool(hechos), f'el cron 86 tomó {len(hechos)} recepciones de la muestra')
        resumen = defaultdict(int)
        for h in hechos:
            resumen[h['estado']] += 1
        print(f'   cron 86 {"con todos los envíos vencidos" if medio == "cron0" else "tal cual"}: {len(hechos)} operaciones, '
              f'{dict(resumen)}, recibió {sum(h["recibidas"] for h in hechos):g} u. y canceló {sum(h["canceladas"] for h in hechos):g}')
        vuelta, freno = volver(t, corrida)
        plan = vuelta.plan
        anotar(not freno and vuelta.guardadas[0] + plan['no'][0] == corrida.guardadas[0] and not vuelta.resumen,
               f'vuelta después del cron 86: la limpieza guardó {plan["guardado"]}, repone {vuelta.guardadas}, no se puede '
               f'{plan["no"]} {plan["motivos"]} {freno or ""}')
        en_lista = {g['recepcion']['id'] - corrimiento: p for g, p in plan['quedan']}
        print(f'   recepciones que van a la lista: {len(en_lista)}')
        for i, p in list(en_lista.items())[:40]:
            print(f'      {i}: {p}')
        repuestas = comparar_repuestas(t, 'vuelta después del cron 86', foto_, [corrida], [vuelta])
        if hay_esperado:
            real = cruzar([vuelta], repuestas)
            de_lista = {corto(f['recepcion_id']) for f in tabla('esperado_vuelta')} - {i for i in real}
            anotar(de_lista == en_lista.keys(), f'todo lo de esperado_vuelta.csv está repuesto o en la lista: {len(de_lista)} recepciones en la lista')
        como_esta = lambda m: (vns['clase'](m.state), m.product_uom_qty)
        vivas = {i: como_esta(Move.browse(i)) for i in reemplazos([vuelta])[0]}
        correr_cron(t, dias=0)
        cambiadas = [i for i, v in vivas.items() if v != como_esta(Move.browse(i))]
        anotar(not cambiadas, f'el cron 86 de la noche siguiente no toca lo que se creó de nuevo: {len(vivas)} líneas, {len(cambiadas)} cambiadas')
        otra, freno = volver(t, corrida)
        anotar(not freno and not otra.guardadas[0], f'repetir la vuelta no repone nada {freno or ""}')


PASOS = {'retomar': paso_retomar, 'medio': paso_medio, 'casos': paso_casos, 'frenos': paso_frenos, 'cortes': paso_cortes, 'morir': paso_morir, 'volumen': paso_volumen, 'vuelta': paso_vuelta,
         'muestra': paso_muestra}
for paso in os.environ['PASO'].split(','):
    PASOS[paso]()
if REPONIBLES[0]:
    print(f'\n   la vuelta puede reponer el 100 % después de cada limpieza: {REPONIBLES[0]} limpiezas, '
          f'{REPONIBLES[1]} líneas revisadas')
print(f'\n== {len(FALLAS)} fallas' + ''.join(f'\n   {f}' for f in FALLAS))
