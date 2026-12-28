# -*- coding: utf-8 -*-
"""Vuelta atrás de limpiar_salidas_tienda.py (tarea 3911, Forum).

Repone lo que guardó UNA limpieza de UNA tienda, a partir de su `_resultado.csv`. Se corre con
`odoo-bin shell`. Los parámetros van por variables de entorno:

    SCRIPTS         carpeta donde está limpiar_salidas_tienda.py: usa sus mismas defensas
    MODO            informe (por defecto) | prueba | commit
    SUCURSAL        id de la Salida de la tienda. Obligatoria siempre
    RESULTADO       ruta del `_resultado.csv` de la limpieza. Obligatoria siempre
    CARPETA         dónde dejar los CSV (/tmp por defecto)

  El `_plan.csv` de la misma limpieza tiene que estar al lado. Sólo se usa si el proceso murió de
  golpe y el CSV quedó sin cierre: todo lo planeado que no figure en el resultado tiene que seguir en
  la base como antes de la limpieza. Si no, frena.

  Sólo commit, y todos obligatorios:
    CONFIRMAR       VOLVER-<SUCURSAL>
    LIMITE_U, ESPERADO_LINEAS, ESPERADO_U, MARGEN_PCT, HORA_CORTE: como en la limpieza. Los
                    esperados salen del informe de este mismo script.

Lo que se bajó vuelve a su cantidad. Lo cancelado no se puede descancelar: se crea una línea nueva,
copia de la cancelada, con su grupo, regla, método, `propagate_cancel` y vínculos de los dos lados,
en su operación o en una copia si quedó cancelada.

* **No le cree al CSV.** Para cada tanda le pregunta a PostgreSQL si esa transacción quedó
  confirmada, y compara cada línea con lo que la limpieza dejó.
* **Si algo cambió desde la limpieza, saltea esa cadena entera** (la recepción con todas sus
  salidas) y sigue con las demás. Nunca repone una cadena a medias.
* **No repone dos veces.** Cada línea repuesta deja una marca única en `ir.model.data`
  (`__vuelta_3911__`), en la misma transacción: la segunda corrida la saltea.
* **Las líneas repuestas llevan la fecha de creación de la original.** La limpieza no toca las
  salidas creadas desde el 24/12 17:07, y las repuestas nacen hoy. La fecha se copia de la línea
  cancelada que sigue en la base, no del CSV, y si la original fuera nueva no se repone: así ningún
  pedido nuevo puede pasar por viejo.

No valida operaciones, no reserva stock, no llama a WIS y no dispara reposición: las líneas nuevas no
pasan por la confirmación de Odoo, se dejan directamente en el estado que tenían.
"""
import json
import os
import re
from collections import defaultdict

_limpieza = {'env': env, 'LIMPIEZA_SIN_CORRER': True}  # noqa: F821 - `env` lo da odoo-bin shell
_ruta = os.path.join(os.environ.get('SCRIPTS') or '.', 'limpiar_salidas_tienda.py')
with open(_ruta, encoding='utf-8') as _archivo:
    exec(compile(_archivo.read(), _ruta, 'exec'), _limpieza)
Limpieza, Freno, Registro = _limpieza['Limpieza'], _limpieza['Freno'], _limpieza['Registro']
EPS, decir = _limpieza['EPS'], _limpieza['decir']

CORTE = '2026-12-24 20:07:00'           # UTC, el mismo de SQL_LINEAS
MODULO_MARCA = '__vuelta_3911__'
# Lo repuesto se iguala, columna por columna, a su original cancelado, que sigue en la base. Lo único
# que cambia es esto. Vínculos, estado, método y propagate_cancel se comparan contra el CSV. La alerta
# de demora de la línea, y la fecha prevista y la límite de la operación, se recalculan como hace Odoo.
MOVIMIENTO_CAMBIA = ('id', 'picking_id', 'reference', 'state', 'is_done', 'procure_method', 'propagate_cancel',
                     'picked', 'quantity', 'delay_alert_date', 'write_uid', 'write_date')
OPERACION_CAMBIA = ('id', 'name', 'state', 'is_locked', 'scheduled_date', 'date_deadline', 'has_deadline_issue',
                    'write_uid', 'write_date')
NO_SE_REPONE = ('el número interno de la línea y de la operación, el nombre de la operación, quién y cuándo la '
                'modificó, y su historial (mensajes, seguidores y actividades), que queda en la cancelada')
ABIERTOS = ('draft', 'waiting', 'confirmed', 'partially_available', 'assigned')


def clase(estado):
    """Entre los estados abiertos no se distingue: cambian solos y no cambian la cadena."""
    return 'abierto' if estado in ABIERTOS else estado


def vinculos(texto):
    return [(int(i), estado, float(cantidad)) for i, estado, cantidad in (v.split(':') for v in texto.split())]


def resumir(lista):
    return sorted((i, clase(estado), round(cantidad, 4)) for i, estado, cantidad in lista)


class Vuelta(Limpieza):
    PREFIJO = 'vuelta_'

    def leer_parametros(self):
        super().leer_parametros()
        if not self.sucursal:
            raise Freno('la vuelta atrás exige una SUCURSAL')
        self.ruta = self.parametros.get('RESULTADO') or ''
        if not os.path.isfile(self.ruta):
            raise Freno(f'falta RESULTADO, o no existe: {self.ruta!r}')
        if self.modo == 'commit' and self.parametros.get('CONFIRMAR') != f'VOLVER-{self.sucursal}':
            raise Freno(f'commit exige CONFIRMAR=VOLVER-{self.sucursal}')

    # ------------------------------------------------ el CSV

    def leer_csv(self):
        """Comprueba el CSV y arma las cadenas: {(transacción, recepción): {...}}."""
        filas = Registro.leer(self.ruta)
        if not filas or filas[0]['paso'] != 'inicio':
            raise Freno('el CSV está vacío o cortado')
        inicio, base = json.loads(filas[0]['detalle']), self.identidad()
        if (inicio['base'], inicio['uuid']) != (base['base'], base['uuid']):
            raise Freno(f'el CSV es de otra base: {inicio["base"]}')
        if (inicio['clase'], inicio['modo']) != ('limpieza', 'commit') or not self.ruta.endswith('_resultado.csv'):
            raise Freno(f'el CSV no es el resultado de una limpieza guardada: {inicio["clase"]}, {inicio["modo"]}')
        if inicio['salida'] != self.sucursal:
            raise Freno(f'el CSV es de la Salida {inicio["salida"]}, no de la {self.sucursal}')
        corridas = {f['corrida'] for f in filas}
        lineas = [f for f in filas if f['paso'] in ('salida', 'recepcion')]
        if len(corridas) > 1 or any(f['ubicacion_origen_id'] != str(self.sucursal)
                                    for f in lineas if f['paso'] == 'salida'):
            raise Freno('el CSV mezcla corridas o tiendas')
        self.origen = corridas.pop()
        self.estado_operacion = {int(f['picking_id']): f['estado_operacion_despues']
                                 for f in filas if f['paso'] == 'operacion'}
        cadenas = {}
        for f in lineas:
            if f['transaccion']:                    # sólo lo que llegó a «por guardar»
                cadena = cadenas.setdefault((int(f['transaccion']), int(f['cadena'])), {'filas': {}, 'dijo': ''})
                cadena['filas'][int(f['move_id'])] = f
                cadena['dijo'] = f['resultado']     # la última palabra del CSV sobre esa tanda
        if filas[-1]['paso'] != 'cierre':
            self.completar_sin_cierre(cadenas)
        return cadenas

    def completar_sin_cierre(self, cadenas):
        """Sin cierre no se sabe si el CSV está entero: todo lo planeado que no figure tiene que
        seguir en la base como antes de la limpieza."""
        plan = re.sub(r'_resultado\.csv$', '_plan.csv', self.ruta)
        if not os.path.isfile(plan):
            raise Freno(f'al CSV le falta el cierre y no está el plan para completarlo: {plan}')
        decir('>> OJO: al CSV le falta el cierre: la limpieza murió, o está cortado. Lo comparo con su plan')
        filas = [f for f in Registro.leer(plan) if f['accion'] in ('cancelar', 'bajar')]
        if {f['corrida'] for f in filas} != {self.origen}:
            raise Freno('el plan es de otra limpieza')
        anotadas = {i for c in cadenas.values() for i in c['filas']}
        faltan = {int(f['move_id']): f for f in filas if int(f['move_id']) not in anotadas}
        ahora = {f['id']: f for f in self._consultar("""
            SELECT id, state, product_uom_qty::float8 AS pedida FROM stock_move WHERE id = ANY(%s)""", [list(faltan)])}
        tocadas = [i for i, f in faltan.items() if i not in ahora or clase(ahora[i]['state']) != 'abierto'
                   or abs(ahora[i]['pedida'] - float(f['cantidad_antes'])) > EPS]
        if tocadas:
            raise Freno(f'faltan en el CSV {len(tocadas)} líneas del plan que cambiaron en la base: {tocadas[:20]}')
        ids = [int(f['picking_id']) for c in cadenas.values() for f in c['filas'].values()]
        self.estado_operacion = {f['id']: f['state'] for f in self._consultar(
            'SELECT id, state FROM stock_picking WHERE id = ANY(%s)', [ids])}

    def quedo_guardada(self, transaccion, cadena, ahora):
        """True, False o None si no se puede saber. La base manda sobre lo que dice el CSV."""
        if transaccion not in self.transacciones:
            self.transacciones[transaccion] = self._consultar(
                'SELECT txid_status(%s) AS estado', [transaccion])[0]['estado']
        estado = self.transacciones[transaccion]
        if estado:
            return estado == 'committed'
        if cadena['dijo'] in ('guardado', 'deshecho'):  # muy vieja: PostgreSQL ya no lo recuerda
            return cadena['dijo'] == 'guardado'
        como = {True: 0, False: 0}
        for i, f in cadena['filas'].items():
            if f['accion'] != 'nada' and i in ahora:
                como[(ahora[i]['estado'] == 'cancel', round(ahora[i]['pedida'], 4))
                     == (f['accion'] == 'cancelar', round(float(
                         f['cantidad_antes' if f['accion'] == 'cancelar' else 'cantidad_despues']), 4))] += 1
        return None if como[True] and como[False] else bool(como[True])

    # ------------------------------------------------ qué se puede reponer

    def leer_ahora(self, ids):
        filas = {f['id']: f for f in self._consultar("""
            SELECT m.id, m.picking_id, p.name AS operacion, p.picking_type_id AS tipo_id, p.state AS estado_op,
                   m.product_id, pp.default_code AS codigo, m.product_uom AS uom_id, m.state AS estado,
                   m.product_uom_qty::float8 AS pedida, m.product_qty::float8 AS pedida_b,
                   COALESCE(m.quantity, 0)::float8 AS reservada, m.procure_method,
                   COALESCE(m.propagate_cancel, false) AS propagate_cancel, m.location_id, m.location_dest_id,
                   m.group_id, m.rule_id, (um.factor / up.factor)::float8 AS factor,
                   (GREATEST(m.create_date, p.create_date) >= %s) AS nueva
              FROM stock_move m
              JOIN stock_picking p ON p.id = m.picking_id
              JOIN product_product pp ON pp.id = m.product_id
              JOIN product_template pt ON pt.id = pp.product_tmpl_id
              JOIN uom_uom um ON um.id = m.product_uom
              JOIN uom_uom up ON up.id = pt.uom_id
             WHERE m.id = ANY(%s)""", [CORTE, ids])}
        origenes = self._vinculos('move_dest_id', 'move_orig_id', ids)
        destinos = self._vinculos('move_orig_id', 'move_dest_id', ids)
        for i, f in filas.items():
            f.update(origenes=origenes[i], destinos=destinos[i])
        return filas

    def que_cambio(self, cadena, ahora, vecinos):
        """Por qué no se puede reponer esta cadena, o '' si está como la dejó la limpieza."""
        for i, f in cadena['filas'].items():
            a, viva = ahora.get(i), f['estado_despues'] != 'cancel'
            if not a:
                return f'el movimiento {i} ya no existe'
            if a['nueva']:
                return f'el movimiento {i} es de una salida nueva'
            if clase(a['estado']) != clase(f['estado_despues']):
                return f'el movimiento {i} está en {a["estado"]} y la limpieza lo dejó en {f["estado_despues"]}'
            pedida = float(f['cantidad_despues'] if f['accion'] == 'bajar' else f['cantidad_antes'])
            if abs(a['pedida'] - pedida) > EPS:
                return f'el movimiento {i} pide {a["pedida"]:g} y la limpieza lo dejó en {pedida:g}'
            if abs(a['reservada'] - (float(f['reservada_antes']) if viva else 0)) > EPS:
                return f'cambió lo reservado o hecho en el movimiento {i}'
            if (a['procure_method'], str(a['propagate_cancel'])) != (f['metodo_despues'], f['propagate_cancel_despues']):
                return f'cambió el método o propagate_cancel del movimiento {i}'
            for que in ('origenes', 'destinos'):
                if resumir(a[que]) != resumir(vinculos(f[que + '_despues'])):
                    return f'cambiaron los {que} del movimiento {i}'
            if clase(a['estado_op']) != clase(self.estado_operacion.get(a['picking_id'], '')):
                return f'la operación {a["operacion"]} está en {a["estado_op"]} y la limpieza no la dejó así'
            # Los orígenes que soltó al cancelarse tienen que seguir iguales: se van a enlazar de nuevo.
            propios = [v for v in vinculos(f['origenes']) if v[0] not in cadena['filas']]
            if resumir(propios) != resumir([vecinos[v[0]] for v in propios if v[0] in vecinos]):
                return f'cambió un origen del movimiento {i}'
        return ''

    def evaluar(self, claves):
        """Separa las cadenas en grupos a reponer y las que no, con su porqué, con datos de ahora."""
        ids = [i for c in claves for i in self.cadenas[c]['filas']]
        ahora = self.leer_ahora(ids)
        fuera = {v[0] for c in claves for f in self.cadenas[c]['filas'].values() for v in vinculos(f['origenes'])}
        vecinos = {f['id']: (f['id'], f['state'], f['cantidad']) for f in self._consultar("""
            SELECT id, state, product_qty::float8 AS cantidad FROM stock_move WHERE id = ANY(%s)""", [list(fuera)])}
        marcas = {f['name'] for f in self._consultar(
            'SELECT name FROM ir_model_data WHERE module = %s AND name = ANY(%s)',
            [MODULO_MARCA, [f'{self.origen}_{i}' for i in ids]])}
        grupos, fuera_de_juego = [], []
        for clave in claves:
            cadena = self.cadenas[clave]
            guardada = self.quedo_guardada(clave[0], cadena, ahora)
            if any(f'{self.origen}_{i}' in marcas for i in cadena['filas']):
                porque = 'ya repuesta'
            elif guardada is None:
                porque = 'no se puede saber si la limpieza la guardó'
            elif not guardada:
                porque = 'la limpieza no la guardó'
            else:
                porque = self.que_cambio(cadena, ahora, vecinos)
                porque = porque and f'cambió desde la limpieza: {porque}'
            grupo = self.armar_grupo(clave, cadena, ahora)
            if porque:
                fuera_de_juego.append((grupo, porque))
            else:
                grupos.append(grupo)
        return grupos, fuera_de_juego

    def armar_grupo(self, clave, cadena, ahora):
        """Las filas con la forma que espera la clase base: `pedida` es lo de ahora, `queda` lo que
        va a pedir y `baja_b`, las unidades que se reponen."""
        filas = []
        for i, f in cadena['filas'].items():
            a = ahora.get(i)
            antes = float(f['cantidad_antes'])
            fila = dict(a or {
                'id': i, 'picking_id': int(f['picking_id']), 'operacion': f['operacion'], 'tipo_id': int(f['tipo_id']),
                'estado_op': '', 'product_id': int(f['producto_id']), 'codigo': f['producto_codigo'],
                'uom_id': int(f['uom_id']), 'estado': 'borrado', 'pedida': 0.0, 'pedida_b': 0.0, 'reservada': 0.0,
                'procure_method': '', 'propagate_cancel': None, 'location_id': int(f['ubicacion_origen_id']),
                'location_dest_id': int(f['ubicacion_destino_id']), 'group_id': None, 'rule_id': None,
                'factor': 1.0, 'origenes': [], 'destinos': []})
            fila.update(paso=f['paso'], motivo=f['motivo'], queda=antes, limpieza=f, libre_b=None,
                        recepcion_id=clave[1], baja_b=float(f['unidades_que_bajan']))
            if fila['estado'] == 'cancel':
                fila['pedida'] = 0.0
            # Para bloquear: también los orígenes que va a volver a enlazar.
            fila['origenes'] = fila['origenes'] or vinculos(f['origenes'])
            filas.append(fila)
        return {'clave': clave, 'salidas': [f for f in filas if f['paso'] == 'salida'],
                'recepcion': next(f for f in filas if f['paso'] == 'recepcion')}

    @staticmethod
    def accion(fila):
        return {'cancelar': 'crear de nuevo', 'bajar': 'subir', 'nada': 'enlazar'}[fila['limpieza']['accion']]

    # ------------------------------------------------ una tanda: la recorre la clase base

    def separar(self, salida, grupos):
        movimientos, pickings = self.bloquear(grupos)
        en_cola = self.con_envio_en_cola(grupos)
        frescos, saltear = self.evaluar([g['clave'] for g in grupos])
        seguir = []
        for grupo in frescos:
            filas = self._filas([grupo])
            necesarios = {f['id'] for f in filas} | {
                i for f in filas for i, estado, _c in f['origenes'] if estado not in ('done', 'cancel')}
            if not necesarios <= movimientos or not {f['picking_id'] for f in filas} <= pickings:
                saltear.append((grupo, 'bloqueada por otra sesión'))
            elif en_cola & ({f['id'] for f in filas} | {i for f in filas for i, _e, _c in f['origenes']}):
                saltear.append((grupo, 'tiene un envío a WIS en cola'))
            else:
                seguir.append(grupo)
        return seguir, saltear

    def stock_aparecido(self, salida, filas):
        return []                       # reponer un pedido no depende del stock de la Salida

    def aplicar(self, grupos):
        Move, filas = self.env['stock.move'], self._filas(grupos)
        productos = self.env['product.product'].browse({f['product_id'] for f in filas})
        with self.env['reorden.recalculo.pendiente'].diferir(productos=productos, origen='3911 vuelta'):
            operaciones = self.reponer_operaciones(filas)
            self.nuevos = {}
            for paso in ('recepcion', 'salida'):        # la recepción primero: la salida la enlaza
                crear = [f for f in filas if f['paso'] == paso and self.accion(f) == 'crear de nuevo']
                valores = []
                for f in crear:
                    v = f['limpieza']
                    original = Move.browse(f['id'])
                    datos = original.copy_data({
                        'picking_id': operaciones.get(f['picking_id'], f['picking_id']),
                        'product_uom_qty': f['queda'], 'procure_method': v['metodo_antes'],
                        'propagate_cancel': v['propagate_cancel_antes'] == 'True',
                        'group_id': int(v['grupo_id'] or 0) or False, 'rule_id': int(v['regla_id'] or 0) or False,
                        'reservation_date': original.reservation_date,
                        'move_orig_ids': [(6, 0, [i for i, _e, _c in vinculos(v['origenes'])
                                                  if i not in {x['id'] for x in filas}])],
                        'move_dest_ids': [(6, 0, [self.nuevos.get(i, i) for i, _e, _c in vinculos(v['destinos'])])],
                    })[0]
                    valores.append(datos)
                for f, nuevo in zip(crear, Move.create(valores)):
                    self.nuevos[f['id']] = nuevo.id
            for f in filas:
                v = f['limpieza']
                if self.accion(f) != 'crear de nuevo':
                    move = Move.browse(f['id'])
                    if abs(move.product_uom_qty - f['queda']) > EPS:
                        move.write({'product_uom_qty': f['queda']})
                    if f['paso'] == 'recepcion':
                        move.write({
                            'procure_method': v['metodo_antes'],
                            'move_orig_ids': [(6, 0, [self.nuevos.get(i, i) for i, _e, _c in vinculos(v['origenes'])])]})
            # Directo al estado que tenían: confirmar reservaría stock y dispararía abastecimiento.
            por_estado = defaultdict(list)
            for f in filas:
                por_estado[f['limpieza']['estado_antes']].append(self.nuevos.get(f['id'], f['id']))
            for estado, ids in por_estado.items():
                Move.browse(ids).filtered(lambda m, e=estado: m.state != e).write({'state': estado})
            self.propios |= set(self.nuevos.values())
            self.env['ir.model.data'].create([{
                'module': MODULO_MARCA, 'name': f'{self.origen}_{f["id"]}', 'model': 'stock.move',
                'res_id': self.nuevos.get(f['id'], f['id']), 'noupdate': True} for f in filas])
            self.env.flush_all()
        self.igualar('stock_move', self.columnas('stock_move', MOVIMIENTO_CAMBIA), self.nuevos)
        # La fecha prevista y la límite de una operación salen de sus líneas. No se copian de la
        # cancelada: se fueron corriendo a medida que la limpieza le sacaba líneas.
        tocadas = self.env['stock.picking'].browse(sorted(
            {f['picking_id'] for f in filas if f['estado_op'] != 'cancel'} | set(self.operaciones_nuevas.values())))
        nuevas = Move.browse(self.nuevos.values())
        self.env.add_to_compute(nuevas._fields['delay_alert_date'], nuevas)
        for campo in ('scheduled_date', 'date_deadline', 'has_deadline_issue'):
            self.env.add_to_compute(tocadas._fields[campo], tocadas.filtered(lambda p: p.state not in ('done', 'cancel')))
        self.env.flush_all()
        self.igualar('stock_picking', self.columnas('stock_picking', OPERACION_CAMBIA), self.operaciones_nuevas)

    def reponer_operaciones(self, filas):
        """Una copia, sin líneas, de cada operación cancelada. La misma para todas las tandas."""
        Picking, Datos = self.env['stock.picking'], self.env['ir.model.data']
        nuevas = {}
        for viejo in sorted({f['picking_id'] for f in filas
                             if f['estado_op'] == 'cancel' and self.accion(f) == 'crear de nuevo'}):
            marca = f'{self.origen}_op_{viejo}'
            fila = Datos.search([('module', '=', MODULO_MARCA), ('name', '=', marca)], limit=1)
            if fila:
                nuevas[viejo] = fila.res_id
                continue
            original = Picking.browse(viejo)
            nueva = original.copy({'move_ids': [], 'move_line_ids': [], 'backorder_id': original.backorder_id.id,
                                   'origin': original.origin})
            Datos.create({'module': MODULO_MARCA, 'name': marca, 'model': 'stock.picking', 'res_id': nueva.id,
                          'noupdate': True})
            nuevas[viejo] = nueva.id
        self.operaciones_nuevas = nuevas
        return nuevas

    def igualar(self, tabla, columnas, pares):
        """Copia esas columnas de cada original, que sigue en la base, a su reemplazo.

        Por SQL: Odoo recalcula o pisa varias (las fechas), y escribir el código de WIS por el
        módulo se lo propagaría a otras operaciones.
        """
        if not pares:
            return
        self.env.flush_all()
        asignar = ', '.join(f'"{c}" = v."{c}"' for c in columnas)
        self.cr.execute(f"""
            UPDATE {tabla} n SET {asignar} FROM {tabla} v, unnest(%s, %s) AS par(viejo, nuevo)
             WHERE v.id = par.viejo AND n.id = par.nuevo""", [list(pares), list(pares.values())])
        self.env.invalidate_all()

    def columnas(self, tabla, salvo):
        return tuple(f['column_name'] for f in self._consultar("""
            SELECT column_name FROM information_schema.columns
             WHERE table_name = %s AND table_schema = 'public' AND column_name <> ALL(%s)
             ORDER BY column_name""", [tabla, list(salvo)]))

    def diferencias(self, tabla, pares, columnas):
        """De esas columnas, en cuáles un reemplazo no es igual a su original."""
        filas = self._consultar(f"""
            SELECT par.viejo, v.clave, v.valor AS antes, n.valor AS ahora
              FROM unnest(%s, %s) AS par(viejo, nuevo)
              JOIN {tabla} a ON a.id = par.viejo JOIN {tabla} b ON b.id = par.nuevo
             CROSS JOIN LATERAL jsonb_each_text(to_jsonb(a)) AS v(clave, valor)
              JOIN LATERAL jsonb_each_text(to_jsonb(b)) AS n(clave, valor) ON n.clave = v.clave
             WHERE v.valor IS DISTINCT FROM n.valor AND v.clave = ANY(%s)""",
                                [list(pares), list(pares.values()), list(columnas)]) if pares else []
        return [f'{tabla} {f["viejo"]}: {f["clave"]} era {f["antes"]} y quedó {f["ahora"]}' for f in filas]

    def verificar(self, filas, antes, colas, envio, tanda):
        """Cada línea quedó como antes de la limpieza, no cambió nada más y no sale nada."""
        nuevo = lambda i: self.nuevos.get(i, i)
        ahora = self.leer_ahora([nuevo(f['id']) for f in filas])
        for f in filas:
            v, a = f['limpieza'], ahora[nuevo(f['id'])]
            esperado = (v['estado_antes'], round(float(v['cantidad_antes']), 4), round(float(v['reservada_antes']), 4),
                        v['metodo_antes'], v['propagate_cancel_antes'], v['grupo_id'], v['regla_id'],
                        int(v['tipo_id']), int(v['ubicacion_origen_id']), int(v['ubicacion_destino_id']), False,
                        sorted(nuevo(i) for i, _e, _c in vinculos(v['origenes'])),
                        sorted(nuevo(i) for i, _e, _c in vinculos(v['destinos'])))
            real = (a['estado'], round(a['pedida'], 4), round(a['reservada'], 4), a['procure_method'],
                    str(a['propagate_cancel']), str(a['group_id'] or ''), str(a['rule_id'] or ''), a['tipo_id'],
                    a['location_id'], a['location_dest_id'], a['nueva'],
                    sorted(i for i, _e, _c in a['origenes']), sorted(i for i, _e, _c in a['destinos']))
            if real != esperado:
                raise Freno(f'el movimiento {f["id"]} no quedó como antes: se esperaba {esperado} y quedó {real}')
        distintas = (
            self.diferencias('stock_move', self.nuevos, self.columnas('stock_move', MOVIMIENTO_CAMBIA))
            + self.diferencias('stock_picking', self.operaciones_nuevas, self.columnas('stock_picking', OPERACION_CAMBIA)))
        if distintas:
            raise Freno(f'lo repuesto no quedó igual que lo cancelado: {distintas[:5]}')
        propias = {f['id'] for f in filas} | set(self.nuevos.values())
        movimientos, wis = self._foto(filas)
        ajenos = [i for i, valores in movimientos.items() if i not in propias and antes[0].get(i) != valores]
        if ajenos or wis != antes[1]:
            raise Freno(f'cambió algo que no es de la tanda: {ajenos[:10] or "el estado de WIS de una operación"}')
        self.nada_para_salir(filas, colas, envio)
        despues = self.como_quedo([{'id': nuevo(f['id'])} for f in filas])
        return {f['id']: dict(despues[nuevo(f['id'])], id_nuevo=self.nuevos.get(f['id']),
                              picking_nuevo=ahora[nuevo(f['id'])]['picking_id']) for f in filas}

    # ------------------------------------------------ corrida

    def procesar(self, salida):
        self.transacciones, self.nuevos, self.operaciones_nuevas = {}, {}, {}
        self.tienda = self.salidas[salida].replace('POLO/Salida', '').strip() or 'POLO/Salida'
        self.cadenas = self.leer_csv()
        grupos, quedan = self.evaluar(list(self.cadenas))
        grupos.sort(key=lambda g: g['salidas'][0]['id'])
        lineas = sum(len(g['salidas']) for g in grupos)
        unidades = round(sum(f['baja_b'] for g in grupos for f in g['salidas']), 4)
        decir(f'\n== Vuelta atrás · {self.salidas[salida]} (ubicación {salida}) · {self.modo} · '
              f'{self.ahora():%d/%m %H:%M} de Uruguay · limpieza {self.origen}')
        decir(f'   se reponen: {len(grupos)} cadenas, {lineas} líneas de salida, {unidades:g} u.')
        motivos = defaultdict(lambda: [0, 0])
        for grupo, porque in quedan:
            motivo = re.sub(r'\d+', 'N', porque.split(' está en ')[0].split(' pide ')[0])
            motivos[motivo][0] += 1
            motivos[motivo][1] += len(grupo['salidas'])
        for motivo, (cadenas, n) in sorted(motivos.items()):
            decir(f'   no se repone, {motivo}: {cadenas} cadenas, {n} líneas de salida')
        decir(f'   ESPERADO_LINEAS={lineas} ESPERADO_U={unidades:g} LIMITE_U={unidades:g} CONFIRMAR=VOLVER-{salida}')
        self.plan = {'grupos': grupos, 'quedan': quedan, 'n': lineas, 'u': unidades}
        if self.modo == 'commit':
            self.controlar_conteos(lineas, unidades, unidades)
        planes = self.abrir_csv(salida, 'plan')
        self.escribir(planes, self._filas(grupos), 'se repondría')
        for grupo, porque in quedan:
            self.escribir(planes, self._filas([grupo]), 'no se repone', detalle=porque)
        planes.cerrar()
        if self.modo == 'informe':
            return ''
        corte = self.ejecutar(salida, grupos)
        verbo = 'repuestas' if self.modo == 'commit' else 'ensayadas y deshechas'
        decir(f'\n== Resultado: {self.guardadas[0]} líneas {verbo}, {self.guardadas[1]:g} u. en {self.segundos:.1f} s')
        for motivo, (n, _u) in sorted(self.resumen.items()):
            decir(f'   {motivo}: {n} líneas')
        decir(f'   sin reponer: {sum(len(g["salidas"]) for g, _p in quedan)} líneas de salida; el porqué de cada una '
              f'está en el CSV del plan')
        decir(f'   lo repuesto no conserva: {NO_SE_REPONE}')
        return corte


if not globals().get('VUELTA_SIN_CORRER'):
    _limpieza['terminar'](Vuelta(env, os.environ))  # noqa: F821
