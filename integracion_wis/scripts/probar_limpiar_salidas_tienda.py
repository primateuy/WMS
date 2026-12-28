# -*- coding: utf-8 -*-
"""Pruebas de limpiar_salidas_tienda.py con datos ARMADOS (tarea 3911).

Escribe y confirma: se niega a correr en una base que no empiece con «bots_», con WIS activo o
apuntando a una dirección real, con crones activos o con correo saliente activo.

    SCRIPTS=<carpeta de este archivo> PASO=casos  odoo-bin shell -c ... -d bots_... --no-http < este

PASO (uno, o varios separados por comas):
    casos      cada regla, con propagate_cancel en falso y en verdadero; informe, prueba, commit y
               otra vez commit
    frenos     candado, reglas, avisos, colas, tope, horario, parámetros, errores y otra sesión
    volumen    una tienda de unas 2.900 líneas y otra más chica, generadas con las rutas reales
    vuelta     commit de una tienda y reposición usando sólo el CSV
    muestra    carga la muestra real de CARPETA_MUESTRA y compara id por id con lo esperado

Las anulaciones de WIS entran por `wis.notificacion`, el mismo camino de producción. La hora de
commit se simula en la clase, sin tocar la de la máquina.
"""
import csv
import glob
import os
import random
import time
from collections import defaultdict
from datetime import datetime

import psycopg2
import pytz

from odoo.tools import mute_logger

SCRIPTS = os.environ['SCRIPTS']
CARPETA = os.environ.get('CARPETA') or '/tmp'
ns = {'env': env, 'LIMPIEZA_SIN_CORRER': True}  # noqa: F821 - `env` lo da odoo-bin shell
exec(compile(open(os.path.join(SCRIPTS, 'limpiar_salidas_tienda.py')).read(),
             'limpiar_salidas_tienda.py', 'exec'), ns)
Limpieza, Freno, EPS = ns['Limpieza'], ns['Freno'], ns['EPS']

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
     ORDER BY p.id""")
PRODUCTOS = [f[0] for f in cr.fetchall()]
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

class Corrida(Limpieza):
    hora = '23:45'
    al_llegar = None

    def ahora(self):
        horas, minutos = map(int, self.hora.split(':'))
        return pytz.timezone('America/Montevideo').localize(datetime(2026, 12, 28, horas, minutos))

    def punto(self, nombre, tanda):
        if self.al_llegar:
            self.al_llegar(self, nombre, tanda)


def correr(modo, salida, al_llegar=None, hora=None, **extra):
    """Devuelve (corrida, freno). Los CSV llevan la hora simulada: se separan por carpeta."""
    carpeta = os.path.join(CARPETA, f'corrida_{time.time_ns()}')
    os.makedirs(carpeta)
    parametros = {'MODO': modo, 'SUCURSAL': str(salida), 'CARPETA': carpeta}
    if modo == 'commit':
        parametros.update(LIMITE_U='1000000', ESPERADO_LINEAS='0', ESPERADO_U='0', MARGEN_PCT='0')
        if 'ESPERADO_LINEAS' not in extra:
            # Los esperados salen de la consulta suelta, como se haría en producción.
            n, u = conteo_sql(salida)
            parametros.update(ESPERADO_LINEAS=str(n), ESPERADO_U=str(u))
    parametros.update({k: str(v) for k, v in extra.items() if v is not None})
    for k, v in extra.items():
        if v is None:
            parametros.pop(k, None)
    corrida, freno = Corrida(env, parametros), None  # noqa: F821
    consultas = cr.sql_log_count
    corrida.al_llegar, corrida.hora = al_llegar, hora or corrida.hora
    try:
        corrida.correr()
    except Freno as error:
        freno = str(error)
    corrida.carpeta_csv, corrida.consultas = carpeta, cr.sql_log_count - consultas
    return corrida, freno


def conteo_sql(salida):
    texto = open(os.path.join(SCRIPTS, 'limpiar_salidas_tienda_conteo.sql')).read()
    assert texto.count('l.id = 0 ') == 1
    cr.execute(texto.replace('l.id = 0 ', f'l.id = {int(salida)} ').replace('%', '%%'), [])
    filas = [f for f in cr.dictfetchall() if f['se_limpia']]
    cr.rollback()
    return sum(f['lineas'] for f in filas), sum(f['u_bajan'] for f in filas)


def leer_csv(corrida, parte):
    rutas = glob.glob(os.path.join(corrida.carpeta_csv, f'*_{parte}.csv'))
    with open(rutas[0], encoding='utf-8') as archivo:
        return list(csv.DictReader(archivo))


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
        if en_operacion:
            cr.execute('UPDATE stock_picking SET sale_id = (SELECT min(id) FROM sale_order) WHERE id = %s',
                       [out.picking_id.id])
        else:
            cr.execute('UPDATE stock_move SET sale_line_id = (SELECT min(id) FROM sale_order_line) '
                       'WHERE id = %s', [out.id])
        caso(f'5 con venta en la {"operación" if en_operacion else "línea"}', {out: 10, rec: 10}, 'fuera del filtro: con venta')

    # 6. Pedido nuevo
    prod = producto()
    out, rec = salida(prod, 10)
    pick = preparo(prod, 10, out, NUEVA)
    anular(pick.picking_id, {prod: 6})
    caso('6 pedido nuevo', {out: 10, rec: 10, pick: 4}, 'pedido nuevo')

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
    out.write({'move_dest_ids': [(5, 0, 0)]})       # una regla de empuje le crea la recepción sola
    caso('raro: salida sin recepción', {out: 10}, 'REVISAR sin una sola recepción: sin origen vivo')
    prod = producto()
    out, rec = salida(prod, 10)
    otra = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, 10)
    out.write({'move_dest_ids': [(4, otra.id)]})
    caso('raro: salida con dos recepciones', {out: 10, rec: 10, otra: 10}, 'REVISAR sin una sola recepción: sin origen vivo')
    prod = producto()
    a, rec_a = salida(prod, 5)
    b, rec_b = salida(prod, 5)
    comun = preparo(prod, 10, a)
    comun.write({'move_dest_ids': [(4, b.id)]})
    anular(comun.picking_id, {prod: 4})
    caso('raro: un origen para dos salidas', {a: 5, b: 5, rec_a: 5, rec_b: 5}, 'origen compartido', 'origen compartido')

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
    anotar((n, round(u, 4)) == (informe.plan['n'], informe.plan['u']),
           f'la consulta de conteo da lo mismo que el informe: {n} líneas, {u:g} u.')
    for tanda in (200, 1, 3):
        ns['TANDA'] = tanda
        prueba, freno = correr('prueba', t.salida)
        anotar(not freno and huella() == antes, f'prueba con tandas de {tanda} no deja ningún cambio {freno or ""}')
        anotar(decisiones(prueba) == decisiones(informe) == decisiones(prueba, 'resultado'),
               f'prueba con tandas de {tanda} decide y ejecuta lo mismo que el informe')
    commit, freno = correr('commit', t.salida)         # con tandas de 3
    ns['TANDA'] = 200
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
    anotar(foto(ajenos) == ajenos_antes, '9 web, mayorista, guardado del 313 y otra tienda quedan igual')
    despues = huella()
    segunda, freno = correr('commit', t.salida)
    anotar(not freno and segunda.guardadas[0] == 0 and huella() == despues, f'10 repetir no cambia nada {freno or ""}')
    return casos


# ---------------------------------------------------------------- PASO=frenos

def paso_frenos():
    t = Tienda(int(os.environ.get('SUCURSAL') or 420))
    print(f'== Frenos en {t.salida}')

    def simples(n, cantidad=10):
        outs = Move
        for _i in range(n):
            prod = producto()
            rec = linea(operacion(t.tipo_recepcion, t.transito, t.existencias), prod, cantidad)
            outs |= linea(operacion(2, t.salida, t.transito), prod, cantidad, [rec])
        fechar(outs | outs.move_dest_ids, VIEJA)
        cr.commit()
        return outs

    outs = simples(6)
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
    frena('conteo de unidades distinto', 'unidades: se esperaban 50', ESPERADO_LINEAS=6, ESPERADO_U=50,
          MARGEN_PCT=19)
    corrida, freno = correr('commit', t.salida, lambda c, p, n: (_ for _ in ()).throw(Freno('hasta acá')),
                            ESPERADO_LINEAS=5, ESPERADO_U=50, MARGEN_PCT=20)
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
    ns['TANDA'] = 2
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
    simples(6)

    def pasa_la_hora(corrida, punto, tanda):
        if punto == 'antes_de_verificar' and tanda == 1:
            corrida.hora = '05:00'
    corrida, freno = correr('commit', t.salida, pasa_la_hora, hora='04:59')
    anotar('fuera de hora' in (freno or '') and corrida.guardadas[0] == 2, f'llega la hora de corte: {freno}')
    correr('commit', t.salida)

    # Cambios de otra persona, antes y en medio
    ns['TANDA'] = 200
    outs = simples(8)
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
    a = simples(1, 6)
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
    outs = simples(2)
    veces = []

    def choque(_corrida, punto, _tanda):
        if punto == 'antes_de_verificar':
            veces.append(1)
            if len(veces) == 1:
                raise psycopg2.errors.SerializationFailure('armado')
    corrida, freno = correr('commit', t.salida, choque)
    anotar(not freno and corrida.guardadas[0] == 2 and len(veces) == 2, 'un choque se deshace y se reintenta una vez')

    # Sólo lectura de verdad
    outs = simples(1)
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


# ---------------------------------------------------------------- PASO=vuelta

def volver(filas):
    """Repone lo guardado usando SÓLO el CSV de resultado de commit."""
    filas = [f for f in filas if f['resultado'] == 'guardado' and f['accion'] != 'nada']
    nuevos, operaciones = {}, {}
    vinculos = lambda texto: [int(v.split(':')[0]) for v in texto.split()]
    for f in sorted(filas, key=lambda f: f['paso']):            # las recepciones primero
        viejo, cantidad = int(f['move_id']), float(f['cantidad_antes'])
        if f['accion'] == 'bajar':
            Move.browse(viejo).write({'product_uom_qty': cantidad})
            continue
        op = Picking.browse(int(f['picking_id']))
        if op.state == 'cancel':
            if op.id not in operaciones:
                operaciones[op.id] = operacion(int(f['tipo_id']), int(f['ubicacion_origen_id']),
                                               int(f['ubicacion_destino_id']))
            op = operaciones[op.id]
        origenes = Move.browse(vinculos(f['origenes'])).filtered(lambda m: m.state not in ('done', 'cancel'))
        if f['paso'] == 'recepcion':
            origenes = origenes.filtered(lambda m: str(m.id) not in {x['move_id'] for x in filas})
        nuevos[viejo] = Move.create({
            'name': 'repuesto 3911', 'product_id': int(f['producto_id']), 'product_uom': int(f['uom_id']),
            'product_uom_qty': cantidad, 'picking_id': op.id, 'picking_type_id': int(f['tipo_id']),
            'location_id': int(f['ubicacion_origen_id']), 'location_dest_id': int(f['ubicacion_destino_id']),
            'group_id': int(f['grupo_id'] or 0) or False, 'rule_id': int(f['regla_id'] or 0) or False,
            'procure_method': 'make_to_stock', 'propagate_cancel': f['propagate_cancel_antes'] == 'True',
            'move_orig_ids': [(6, 0, origenes.ids)],
            'move_dest_ids': [(6, 0, [nuevos[d].id if d in nuevos else d for d in vinculos(f['destinos'])])]})
    Move.union(*nuevos.values())._action_confirm(merge=False)
    su.flush_all()
    cr.commit()
    return len(nuevos)


def paso_vuelta():
    t = Tienda(int(os.environ.get('SUCURSAL_VUELTA') or 428))
    print(f'== Vuelta atrás en {t.salida}')

    def pedido():
        cr.rollback()
        cr.execute("""SELECT picking_type_id, product_id, sum(product_qty)::float8 FROM stock_move
                       WHERE state NOT IN ('done', 'cancel') AND (location_id = %s OR location_id = %s)
                       GROUP BY 1, 2 HAVING sum(product_qty) > 0 ORDER BY 1, 2""", [t.salida, t.transito])
        return cr.fetchall()
    antes, conteo = pedido(), conteo_sql(t.salida)
    corrida, freno = correr('commit', t.salida)
    anotar(not freno and conteo[0] > 0 and pedido() != antes, f'commit guardó {corrida.guardadas[0]} líneas {freno or ""}')
    n = volver(leer_csv(corrida, 'resultado'))
    anotar(pedido() == antes, f'con el CSV se vuelve a pedir lo mismo por producto y paso; {n} movimientos nuevos')
    anotar(conteo_sql(t.salida) == conteo, f'y el conteo vuelve a dar {conteo}: los vínculos quedaron como estaban')


# ---------------------------------------------------------------- PASO=muestra

def paso_muestra():
    """Carga los CSV de la muestra real y compara id por id con lo esperado.

    Los ids van corridos en `corrimiento`, así se vuelve al de producción restando. Los productos se
    reemplazan por otros de la misma unidad, sin stock ni movimientos en POLO.
    """
    carpeta = os.environ['CARPETA_MUESTRA']
    corrimiento = int(os.environ.get('CORRIMIENTO') or 500_000_000)

    def tabla(nombre):
        with open(os.path.join(carpeta, f'{nombre}.csv'), encoding='utf-8') as archivo:
            return [{k: (None if v == '' else v) for k, v in f.items()} for f in csv.DictReader(archivo)]

    def ajustar(valor):
        return int(valor) + corrimiento if valor else None

    def insertar(nombre, filas):
        for f in filas:
            cr.execute(f"INSERT INTO {nombre} ({', '.join(f)}) VALUES ({', '.join(['%s'] * len(f))})",
                       list(f.values()))

    pickings, moves, vinculos = tabla('operaciones'), tabla('movimientos'), tabla('vinculos')
    cr.execute('SELECT count(*) FROM stock_move WHERE id > %s AND id <= %s', [corrimiento, corrimiento + 100_000_000])
    assert not cr.fetchone()[0], 'ya hay una muestra cargada con ese corrimiento'

    # Ubicaciones y tipos: los de esta base; lo que falta (una tienda nueva) se crea.
    ubicaciones, faltan = {}, []
    for u in tabla('ubicaciones'):
        if u['usage'] == 'view':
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
        almacen = su['stock.warehouse'].create({'name': 'MUESTRA 3911', 'code': 'M3911'})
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
                'name': f'Muestra 3911 {tipo["id"]}', 'sequence_code': f'M{tipo["id"]}',
                'default_location_dest_id': ubicaciones[tipo['default_location_dest_id']]})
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
        ubicar(p), id=ajustar(p['id']), name=f'{p["name"]}/muestra', picking_type_id=tipos[p['picking_type_id']],
        state=p['state'], sale_id=venta if p['sale_id'] else None, wms_estado=p['wms_estado'],
        codigo_unico=p['codigo_unico'], wis_envio_retenido=p['wis_envio_retenido'], company_id=1,
        move_type=p['move_type'], create_date=p['create_date'], write_date=p['create_date']) for p in pickings])
    insertar('stock_move', [dict(
        ubicar(m), id=ajustar(m['id']), name='muestra 3911', picking_id=ajustar(m['picking_id']),
        picking_type_id=tipos.get(m['picking_type_id']), product_id=productos[m['product_id']],
        product_uom=m['product_uom'], product_uom_qty=m['product_uom_qty'], product_qty=m['product_qty'],
        quantity=m['quantity'], picked=m['picked'], state=m['state'],
        sale_line_id=linea_venta if m['tiene_linea_venta'] == 'True' else None,
        procure_method=m['procure_method'], propagate_cancel=m['propagate_cancel'], scrapped=m['scrapped'],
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
    if faltan:                                      # la tienda nueva, con una regla manual por producto
        su['stock.warehouse.orderpoint'].create([{
            'product_id': p, 'warehouse_id': almacen.id, 'location_id': almacen.lot_stock_id.id,
            'trigger': 'manual', 'product_min_qty': 1, 'product_max_qty': 2} for p in productos.values()])
    su.flush_all()
    cr.commit()
    su.invalidate_all()
    print(f'== Muestra {os.path.basename(carpeta)}: {len(moves)} movimientos, {len(pickings)} operaciones, '
          f'{len(adentro)} vínculos ({len(vinculos) - len(adentro)} con una punta afuera)')

    esperadas, esperadas_rec = tabla('esperado_salidas'), tabla('esperado_recepciones')
    en_base = {int(m['id']): (m['state'], float(m['product_uom_qty']), float(m['quantity'] or 0)) for m in moves}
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
        filas = [f for c in corridas for f in leer_csv(c, 'plan') if int(f['move_id']) > corrimiento]
        por_id = lambda paso: {int(f['move_id']) - corrimiento: f for f in filas if f['paso'] == paso}
        bien = comparar(titulo, 'salidas (cantidad, acción y motivo)', {
            int(f['id']): (float(f['cantidad_antes']), float(f['cantidad_final']), f['accion'], f['motivo'])
            for f in esperadas}, {
            i: (float(f['cantidad_antes']), float(f['cantidad_despues']), nombres[f['accion']], f['motivo'])
            for i, f in por_id('salida').items()})
        return comparar(titulo, 'recepciones (cantidad y acción)', {
            int(f['id']): (float(f['cantidad_antes']), float(f['cantidad_final']), f['accion'])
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
    inicio = time.time()
    corridas = [correr('commit', s) for s in salidas]
    total = time.time() - inicio
    anotar(not any(f for _c, f in corridas), f'commit termina {[f for _c, f in corridas if f]}')
    comparar_plan('commit', [c for c, _f in corridas])
    finales = {int(f['id']): float(f['cantidad_final']) for f in esperadas + esperadas_rec
               if f['accion'] != 'no se toca'}
    cr.execute("""SELECT id - %s AS id, state, product_uom_qty::float8 AS pedida, COALESCE(quantity, 0)::float8 AS hecha
                    FROM stock_move WHERE id > %s AND id <= %s""",
               [corrimiento, corrimiento, corrimiento + 100_000_000])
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
    n, u = sum(c.guardadas[0] for c, _f in corridas), sum(c.guardadas[1] for c, _f in corridas)
    segundos = sum(c.segundos for c, _f in corridas)
    evaluadas = sum(len(c.plan['lineas']) for c, _f in corridas)
    print(f'   commit: {n} salidas y {len(esperadas_rec)} recepciones, {u:g} u., en {segundos:.1f} s de escritura y '
          f'{total:.1f} s en total · {60 * (n + len(esperadas_rec)) / segundos:.0f} líneas por minuto · '
          f'{evaluadas} evaluadas · {sum(c.consultas for c, _f in corridas)} consultas')


PASOS = {'casos': paso_casos, 'frenos': paso_frenos, 'volumen': paso_volumen, 'vuelta': paso_vuelta,
         'muestra': paso_muestra}
for paso in os.environ['PASO'].split(','):
    PASOS[paso]()
print(f'\n== {len(FALLAS)} fallas' + ''.join(f'\n   {f}' for f in FALLAS))
