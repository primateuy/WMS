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
  golpe y el CSV quedó sin cierre: lo planeado que no figura en el resultado tiene que seguir en la base
  como antes, o tener una explicación. La tiene si lo guardó otra limpieza de esta tienda, según los otros
  `_resultado.csv` **que estén en la misma carpeta**, o si ya lo repuso una vuelta atrás. Lo que no la
  tiene sale en la lista como «sin explicación»: no impide reponer lo demás, y termina con código 4.

  Sólo commit, y todos obligatorios:
    CONFIRMAR       VOLVER-<SUCURSAL>
    LIMITE_U, ESPERADO_LINEAS, ESPERADO_U, MARGEN_PCT, HORA_CORTE: como en la limpieza. Los
                    esperados salen del informe de este mismo script.
    ACEPTAR_SIN_REPONER   sólo si el informe dice que hay líneas que no se pueden reponer, o sin
                    explicación: el número exacto de líneas de salida, las dos sumadas. Sin él, commit
                    no empieza.

Lo que se bajó vuelve a su cantidad. Lo cancelado no se puede descancelar: se crea una línea nueva con
los datos de la cancelada, su grupo, regla, método, `propagate_cancel` y vínculos de los dos lados.

* **Decide la línea, no la operación.** Si el movimiento, su cantidad, lo reservado, el método,
  `propagate_cancel` y sus vínculos siguen como los dejó la limpieza, se repone, aunque su operación se
  haya cerrado o la línea viva haya pasado a un saldo. Eso es lo que hace el cron 86 cada noche.
* **Dónde va lo que se crea.** En su operación, si sigue abierta. Si no, en el saldo que haya quedado
  abierto, y si no hay, en una operación nueva: una sola por operación original, aunque haya varias
  limpiezas y varios CSV. Nunca en una operación hecha o cancelada.
* **La operación nueva se crea desde cero** con las columnas de `COPIAR` (limpiar_salidas_tienda.py), no
  con `copy()`, que arrastra datos fiscales, de WIS y de caja. Se comprueba que lo copiado quedó igual y
  que lo demás quedó vacío o con su valor por defecto.
* **No le cree al CSV.** Para cada tanda le pregunta a PostgreSQL si esa transacción quedó
  confirmada, y compara cada línea con lo que la limpieza dejó.
* **Si la línea cambió, saltea esa cadena entera** (la recepción con todas sus salidas) y sigue con las
  demás. Nunca repone una cadena a medias, ni una parte de lo que la tienda ya recibió.
* **Las cuentas cierran.** Dice cuántas líneas guardó la limpieza, cuántas repone, cuántas ya estaban
  repuestas y cuántas no puede, con el motivo. Al terminar lo comprueba en la base.
* **No repone dos veces.** Cada línea repuesta deja una marca única en `ir.model.data`
  (`__vuelta_3911__`), en la misma transacción: la segunda corrida la saltea.
* **Las líneas y operaciones creadas llevan la fecha de creación de la original.** La limpieza no toca
  las salidas creadas desde el 24/12 17:07, y las repuestas nacen hoy. La fecha se copia de la base, no
  del CSV, y si la salida original fuera nueva no se repone. De la recepción no se mira, como en la
  limpieza: la de una salida vieja puede ser posterior, y conserva su propia fecha.

Una limpieza hecha en varias corridas se vuelve corriendo este script una vez por cada `_resultado.csv`,
también si alguna murió de golpe. Conviene tener los CSV de todas en la misma carpeta, con sus planes.
Sirve cualquier orden. Si dos corridas bajaron la misma recepción, la primera de las dos no se puede
reponer hasta volver la segunda: sale en la lista, y se la corre de nuevo después.

Hasta cuándo sirve:

* **La vuelta de la etapa 1 se hace antes de empezar la etapa 2.** Si cambió el preparo, por la etapa 2 o
  por un aviso de WIS, esa cadena no se repone y sale en la lista. No es una falla.
* Lo que la tienda ya recibió, o lo que el cron 86 canceló, no se repone: sale en la lista, con cuánto.
* En un CSV sin cierre, una marca o un CSV de un ciclo anterior (limpiar, volver y limpiar de nuevo) puede
  explicar una línea que en realidad cambió después. Entonces no sale en la lista ni termina con código 4.
  Sólo afecta ese aviso, no lo que se repone.
* Dos búsquedas de respaldo del módulo de WIS, por nombre y por `idPedidoWMS`, no filtran por estado y
  toman la primera operación que encuentran (controllers/controllers.py, en los avisos de preparación,
  despacho y anulación). Ya alcanzan hoy a las salidas; la vuelta atrás no cambia ese riesgo.

No valida operaciones, no reserva stock, no llama a WIS y no dispara reposición: las líneas nuevas no
pasan por la confirmación de Odoo, se dejan directamente en el estado que tenían.

Código de salida: 0 repuso todo, 2 frenó o se cortó, 3 quedó una tanda sin confirmar en el CSV, 4 terminó
y algo que guardó la limpieza quedó sin reponer, o algo del plan cambió y no tiene explicación.
"""
import csv
import glob
import json
import os
import re
from collections import defaultdict

_limpieza = {'env': env, 'LIMPIEZA_SIN_CORRER': True}  # noqa: F821 - `env` lo da odoo-bin shell
_ruta = os.path.join(os.environ.get('SCRIPTS') or '.', 'limpiar_salidas_tienda.py')
with open(_ruta, encoding='utf-8') as _archivo:
    exec(compile(_archivo.read(), _ruta, 'exec'), _limpieza)
Limpieza, Freno, Registro = _limpieza['Limpieza'], _limpieza['Freno'], _limpieza['Registro']
COPIAR, NO_COPIAR, PROPIAS = _limpieza['COPIAR'], _limpieza['NO_COPIAR'], _limpieza['PROPIAS']
EPS, decir = _limpieza['EPS'], _limpieza['decir']

CORTE = '2026-12-24 20:07:00'           # UTC, el mismo de SQL_LINEAS
MODULO_MARCA = '__vuelta_3911__'
# Estas tres se copian del CSV, no de la cancelada: la limpieza las cambió.
DEL_CSV = ('product_uom_qty', 'procure_method', 'propagate_cancel')
# Se escriben después, por SQL: Odoo las pisa al crear, o escribirlas se lo propagaría a otras operaciones.
DESPUES = {
    'stock_picking': ('create_date', 'create_uid', 'date', 'group_id', 'company_id', 'picking_properties',
                      'codigo_unico', 'idPedidoWMS', 'wms_estado'),
    'stock_move': ('create_date', 'create_uid', 'date_deadline', 'priority')}
NO_SE_REPONE = ('el número interno de la línea y de la operación, el nombre de la operación, quién y cuándo la '
                'modificó, su historial (mensajes, seguidores y actividades), la caja de un envío ya hecho '
                '(wms_nro_caja) y su lugar en el proceso de reposición: todo eso queda en la cancelada')
ABIERTOS = ('draft', 'waiting', 'confirmed', 'partially_available', 'assigned')


class Incompleta(Freno):
    """Terminó, y algo que guardó la limpieza no está repuesto."""
    codigo = 4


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
        aceptar = (self.parametros.get('ACEPTAR_SIN_REPONER') or '0').strip()
        if not re.fullmatch('[0-9]{1,9}', aceptar):
            raise Freno(f'ACEPTAR_SIN_REPONER tiene que ser un número de líneas: {aceptar!r}')
        self.aceptar = int(aceptar)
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
        cadenas = {}
        for f in lineas:
            if f['transaccion']:                    # sólo lo que llegó a «por guardar»
                cadena = cadenas.setdefault((int(f['transaccion']), int(f['cadena'])), {'filas': {}, 'dijo': ''})
                cadena['filas'][int(f['move_id'])] = f
                cadena['dijo'] = f['resultado']     # la última palabra del CSV sobre esa tanda
        self.sin_explicar = []
        if filas[-1]['paso'] != 'cierre':
            # De éstas el CSV ya dice que esta corrida no las tocó, y es lo último que anota de cada una. Un
            # «deshecho» con transacción no: esa tanda pudo repetirse.
            self.completar_sin_cierre(cadenas, {
                int(f['move_id']) for f in lineas if f['resultado'].startswith('salteado')
                or f['resultado'] in ('no se llegó', 'deshecho') and not f['transaccion']})
        return cadenas

    def completar_sin_cierre(self, cadenas, sin_tocar):
        """Sin cierre no se sabe si el CSV está entero: todo lo planeado que no figure tiene que seguir en la
        base como antes de la limpieza, o tener explicación: lo guardó otra corrida, o ya lo repuso una
        vuelta. El resto va a `sin_explicar`, y no impide reponer lo que sí figura.

        `sin_tocar`: las que el CSV dice que esta corrida salteó o no alcanzó. Si alguna además quedó
        guardada, se repone igual: vale la transacción.
        """
        plan = re.sub(r'_resultado\.csv$', '_plan.csv', self.ruta)
        if not os.path.isfile(plan):
            raise Freno(f'al CSV le falta el cierre y no está el plan para completarlo. Copiá al lado el _plan.csv de esa '
                        f'misma corrida, con este nombre: {plan}')
        decir('>> OJO: al CSV le falta el cierre: la limpieza murió, o está cortado. Lo comparo con su plan')
        filas = Registro.leer(plan)
        if {f['corrida'] for f in filas} != {self.origen}:
            raise Freno('el plan es de otra limpieza')
        planeadas = defaultdict(dict)
        for f in filas:
            if f['resultado'] == 'plan, antes de escribir':
                planeadas[int(f['cadena'])][int(f['move_id'])] = f
        for clave in list(cadenas):
            if clave[1] not in planeadas:
                raise Freno(f'el plan está cortado: no tiene la recepción {clave[1]}, que está en el CSV')
            if planeadas[clave[1]].keys() - cadenas[clave]['filas'].keys():
                del cadenas[clave]          # a medias: con lo que hay no se puede reponer entera
        guardadas = {recepcion for (transaccion, recepcion), cadena in cadenas.items()
                     if self.consta_guardada(transaccion, cadena) is not False}
        faltan = {r: {i: f for i, f in cadena.items() if f['accion'] != 'nada'} for r, cadena in planeadas.items()
                  if r not in guardadas and not sin_tocar & cadena.keys()}
        ahora = {f['id']: f for f in self._consultar("""
            SELECT id, state, product_uom_qty::float8 AS pedida FROM stock_move WHERE id = ANY(%s)""",
                                                     [[i for lineas in faltan.values() for i in lineas]])}
        cambiadas = {}
        for recepcion, lineas in faltan.items():
            cambio = [i for i, f in lineas.items() if i not in ahora or clase(ahora[i]['state']) != 'abierto'
                      or abs(ahora[i]['pedida'] - float(f['cantidad_antes'])) > EPS]
            if cambio:
                cambiadas[recepcion] = sorted(cambio, key=lambda i, de=lineas: de[i]['paso'] != 'salida')
        if not cambiadas:
            return
        explicadas = {int(f['id']) for f in self._consultar("""
            SELECT split_part(name, '_', 2) AS id FROM ir_model_data
             WHERE module = %s AND model = 'stock.move' AND split_part(name, '_', 2) = ANY(%s)""",
                                                            [MODULO_MARCA, [str(i) for c in cambiadas.values() for i in c]])}
        explicadas |= self.guardadas_por_otras()
        salidas = lambda recepcion: sum(f['paso'] == 'salida' for f in planeadas[recepcion].values())
        for recepcion, cambio in cambiadas.items():
            sin = [i for i in cambio if i not in explicadas]
            if not sin:
                continue
            f, a = faltan[recepcion][sin[0]], ahora.get(sin[0])
            hoy = f'está en {a["state"]} y pide {a["pedida"]:g}' if a else 'ya no existe'
            # Como la deja la limpieza: cancelada, o abierta con la cantidad del plan.
            suya = not a or (a['state'] == 'cancel' if f['accion'] == 'cancelar' else
                             clase(a['state']) == 'abierto' and abs(a['pedida'] - float(f['cantidad_despues'])) <= EPS)
            self.sin_explicar.append((recepcion, planeadas[recepcion], (
                f'sin explicación, no figura en el CSV y cambió en la base: movimiento {sin[0]}, el plan lo tenía '
                f'pidiendo {float(f["cantidad_antes"]):g} y {hoy}'
                + ('' if suya else '. La limpieza no lo deja así: lo cambió otra persona o el cron 86'))))
        aparte = sum(salidas(r) for r, _f, _p in self.sin_explicar)
        decir(f'   del plan que no figura en este CSV: {sum(map(salidas, cambiadas)) - aparte} líneas las guardó otra '
              f'limpieza o ya están repuestas; {aparte} sin explicación')
        if self.sin_explicar:
            decir(f'   >> juntá en {os.path.dirname(os.path.abspath(self.ruta))} los CSV de TODAS las limpiezas de esta '
                  f'tienda, y corré de nuevo el informe')

    def guardadas_por_otras(self):
        """Lo que guardaron otras limpiezas de esta tienda, según los CSV que están al lado de éste.

        De un CSV ajeno sólo se usa el número de línea y su transacción: si quedó guardada lo dice la base.
        """
        carpeta, guardadas = os.path.dirname(os.path.abspath(self.ruta)), set()
        decir(f'   busco otras limpiezas de esta tienda en {carpeta}')
        base = self.identidad()
        for ruta in sorted(glob.glob(os.path.join(glob.escape(carpeta), '*_resultado.csv'))):
            if os.path.realpath(ruta) == os.path.realpath(self.ruta):
                continue
            nombre = os.path.basename(ruta)
            try:
                with open(ruta, encoding='utf-8', errors='replace', newline='') as archivo:
                    # Primero sólo de quién es: puede haber una de cada tienda, y son grandes.
                    primera = next(csv.DictReader(archivo), {})
                inicio = json.loads(primera.get('detalle') or '{}')
                if primera.get('paso') != 'inicio' or not isinstance(inicio, dict):
                    raise ValueError('no empieza como un CSV de limpieza')
                if primera['corrida'] == self.origen:
                    continue            # una copia de éste mismo
                if (inicio.get('clase'), inicio.get('modo')) != ('limpieza', 'commit'):
                    raise ValueError('no es de una limpieza guardada')
                if (inicio.get('base'), inicio.get('uuid')) != (base['base'], base['uuid']):
                    raise ValueError('es de otra base')
                if inicio.get('salida') != self.sucursal:
                    raise ValueError('es de otra tienda')
                suyas = defaultdict(lambda: {'dijo': '', 'ids': set(), 'salidas': set()})
                for f in Registro.leer(ruta):
                    if f['paso'] in ('salida', 'recepcion') and f['transaccion']:
                        cadena = suyas[int(f['transaccion']), f['cadena']]
                        cadena['dijo'] = f['resultado']
                        cadena['ids'].add(int(f['move_id']))
                        cadena['salidas'] |= {int(f['move_id'])} if f['paso'] == 'salida' else set()
            except (OSError, ValueError, KeyError, TypeError, csv.Error, Freno) as error:
                decir(f'      no uso {nombre}: {error or type(error).__name__}')
                continue
            valen = [cadena for (transaccion, _r), cadena in suyas.items() if self.consta_guardada(transaccion, cadena)]
            decir(f'      uso {nombre}: guardó {sum(len(c["salidas"]) for c in valen)} líneas de salida')
            guardadas.update(*(c['ids'] for c in valen))
        return guardadas

    def consta_guardada(self, transaccion, cadena):
        """True o False si consta, None si no. Manda la base; el CSV vale si ella ya no lo recuerda."""
        if transaccion not in self.transacciones:
            self.transacciones[transaccion] = self._consultar(
                'SELECT txid_status(%s) AS estado', [transaccion])[0]['estado']
        estado = self.transacciones[transaccion]
        if estado:
            return {'committed': True, 'aborted': False}.get(estado)
        return {'guardado': True, 'deshecho': False}.get(cadena['dijo'])

    def deducir_guardada(self, cadena, ahora):
        """Cuando no consta: cómo están hoy sus líneas. None si tampoco alcanza."""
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
                   COALESCE(m.picked, false) AS picked,
                   COALESCE(m.propagate_cancel, false) AS propagate_cancel, m.location_id, m.location_dest_id,
                   m.group_id, m.rule_id, (um.factor / up.factor)::float8 AS factor, m.create_date AS creada
              FROM stock_move m
              JOIN stock_picking p ON p.id = m.picking_id
              JOIN product_product pp ON pp.id = m.product_id
              JOIN product_template pt ON pt.id = pp.product_tmpl_id
              JOIN uom_uom um ON um.id = m.product_uom
              JOIN uom_uom up ON up.id = pt.uom_id
             WHERE m.id = ANY(%s)""", [ids])}
        origenes = self._vinculos('move_dest_id', 'move_orig_id', ids)
        destinos = self._vinculos('move_orig_id', 'move_dest_id', ids)
        for i, f in filas.items():
            f.update(origenes=origenes[i], destinos=destinos[i])
        return filas

    def leer_reemplazos(self, ids):
        """Por qué movimiento va hoy cada uno, si lo repuso la vuelta de otra limpieza."""
        self.hoy, faltan = {}, set(ids)
        while faltan:
            marcas = {int(f['viejo']): f['res_id'] for f in self._consultar("""
                SELECT split_part(name, '_', 2) AS viejo, res_id FROM ir_model_data
                 WHERE module = %s AND model = 'stock.move' AND split_part(name, '_', 2) = ANY(%s)
                   AND split_part(name, '_', 1) <> %s AND split_part(name, '_', 2) <> res_id::text
                 ORDER BY id""", [MODULO_MARCA, [str(i) for i in faltan], self.origen])}
            self.hoy.update(marcas)
            faltan = set(marcas.values()) - self.hoy.keys()

    def es_hoy(self, i):
        while i in self.hoy:
            i = self.hoy[i]
        return i

    def como_quedaron(self, texto):
        return resumir((self.es_hoy(i), estado, cantidad) for i, estado, cantidad in vinculos(texto))

    def que_cambio(self, cadena, ahora, vecinos):
        """Por qué no se puede reponer esta cadena, o '' si cada línea está como la dejó la limpieza.

        No se mira la operación: el cron 86 la cierra, o pasa a un saldo lo que sigue pendiente, sin
        cambiar la línea. Primero la recepción, para que el motivo diga qué le pasó a ella.
        """
        for i, f in sorted(cadena['filas'].items(), key=lambda x: x[1]['paso']):
            a, que = ahora.get(i), 'la recepción' if f['paso'] == 'recepcion' else 'la salida'
            if not a:
                return f'{que} ya no existe: movimiento {i}'
            if f['paso'] == 'salida' and i in self.nuevas:
                return f'la salida es nueva: movimiento {i}'
            if clase(a['estado']) != clase(f['estado_despues']):
                if a['estado'] == 'done':
                    return (f'{que} ya se {"recibió" if f["paso"] == "recepcion" else "despachó"} después de la '
                            f'limpieza: movimiento {i}, {a["reservada"]:g} de {float(f["cantidad_despues"]):g}')
                return (f'{que} {"se canceló" if a["estado"] == "cancel" else "se reabrió"} después de la '
                        f'limpieza: movimiento {i}, estaba en {f["estado_despues"]} y está en {a["estado"]}')
            pedida = float(f['cantidad_despues'] if f['accion'] == 'bajar' else f['cantidad_antes'])
            if abs(a['pedida'] - pedida) > EPS:
                return f'cambió la cantidad de {que}: movimiento {i}, la limpieza dejó {pedida:g} y pide {a["pedida"]:g}'
            reservada = float(f['reservada_antes']) if f['estado_despues'] != 'cancel' else 0
            if abs(a['reservada'] - reservada) > EPS:
                return f'cambió lo reservado de {que}: movimiento {i}, había {reservada:g} y hay {a["reservada"]:g}'
            if a['procure_method'] != f['metodo_despues']:
                return f'cambió el método de {que}: movimiento {i}, de {f["metodo_despues"]} a {a["procure_method"]}'
            if str(a['propagate_cancel']) != f['propagate_cancel_despues']:
                return f'cambió propagate_cancel de {que}: movimiento {i}, ahora {a["propagate_cancel"]}'
            # Los orígenes que soltó al cancelarse se van a enlazar de nuevo: tienen que seguir iguales.
            propios = [v for v in vinculos(f['origenes']) if v[0] not in cadena['filas']]
            for j, estado, cantidad in propios:
                hay = vecinos.get(self.es_hoy(j))
                if not hay or resumir([(j, estado, cantidad)]) != resumir([(j, hay['state'], hay['cantidad'])]):
                    vecino = 'el preparo' if f['paso'] == 'salida' else 'otra salida de la misma recepción'
                    return (f'cambió {vecino}: movimiento {self.es_hoy(j)}, pedía {cantidad:g} ({estado}) y ahora '
                            + (f'{hay["cantidad"]:g} ({hay["state"]})' if hay else 'no existe'))
            for cuales in ('origenes', 'destinos'):
                if resumir(a[cuales]) != self.como_quedaron(f[cuales + '_despues']):
                    return f'cambiaron los {cuales} de {que}: movimiento {i}'
        return ''

    def leer_destinos(self, operaciones):
        """{operación original: dónde va lo que se crea}: ella, un saldo o copia abierta, o None si se crea.

        Se siguen sus reemplazos y, si está hecha, sus saldos. Sólo vale uno de la misma tienda y tipo, con
        los mismos tres datos de WIS: una salida no puede quedar con otro código que el que tenía.
        """
        datos, destinos = {}, {}

        def leer(ids):
            datos.update({f['id']: f for f in self._consultar("""
                SELECT id, state, picking_type_id, location_id, location_dest_id,
                       concat_ws('|', codigo_unico, "idPedidoWMS", wms_estado) AS wis,
                       ARRAY(SELECT b.id FROM stock_picking b WHERE b.backorder_id = p.id ORDER BY b.id) AS saldos,
                       ARRAY(SELECT d.res_id FROM ir_model_data d WHERE d.module = %s AND d.model = 'stock.picking'
                                AND d.name LIKE 'op\\_' || p.id || '\\_%%' ORDER BY d.id) AS copias
                  FROM stock_picking p WHERE id = ANY(%s)""", [MODULO_MARCA, sorted(set(ids) - datos.keys())])})
        leer(operaciones)
        igual = lambda a, b: all(a[k] == b[k] for k in ('picking_type_id', 'location_id', 'location_dest_id', 'wis'))
        for original in operaciones:
            cola, vistas, destinos[original] = [original], set(), None
            while cola:
                i = cola.pop(0)
                if i in vistas or i not in datos:
                    continue
                vistas.add(i)
                if datos[i]['state'] in ABIERTOS and (i == original or igual(datos[i], datos[original])):
                    destinos[original] = i
                    break
                siguen = datos[i]['copias'] + (datos[i]['saldos'] if datos[i]['state'] == 'done' else [])
                leer(siguen)
                cola += siguen
        return destinos

    def evaluar(self, claves):
        """Separa las cadenas en grupos a reponer y las que no, con su porqué, con datos de ahora."""
        filas = {i: f for c in claves for i, f in self.cadenas[c]['filas'].items()}
        self.leer_reemplazos({i for f in filas.values() for k in ('origenes', 'destinos', 'origenes_despues',
                                                                  'destinos_despues')
                              for i, _e, _c in vinculos(f[k])} | filas.keys())
        leidas = self.leer_ahora([self.es_hoy(i) for i in filas])
        ahora = {i: leidas[self.es_hoy(i)] for i in filas if self.es_hoy(i) in leidas}
        # Como en la limpieza: la línea o la operación que tenía entonces. Un saldo posterior no la hace nueva.
        self.nuevas = {f['id'] for f in self._consultar("""
            SELECT x.id FROM unnest(%s::int[], %s::int[], %s::int[]) AS x(id, hoy, op) JOIN stock_move m ON m.id = x.hoy
              LEFT JOIN stock_picking p ON p.id = x.op
             WHERE GREATEST(m.create_date, p.create_date) >= %s""", [
                list(filas), [self.es_hoy(i) for i in filas], [int(f['picking_id']) for f in filas.values()], CORTE])}
        fuera = {self.es_hoy(v[0]) for f in filas.values() for v in vinculos(f['origenes'])}
        vecinos = {f['id']: f for f in self._consultar("""
            SELECT id, state, product_qty::float8 AS cantidad FROM stock_move WHERE id = ANY(%s)""", [list(fuera)])}
        marcas = {f['name'] for f in self._consultar(
            'SELECT name FROM ir_model_data WHERE module = %s AND name = ANY(%s)',
            [MODULO_MARCA, [f'{self.origen}_{i}' for i in filas]])}
        crear = [dict(ahora[i], paso=f['paso']) for i, f in filas.items() if f['accion'] == 'cancelar' and i in ahora]
        self.destinos = self.leer_destinos({f['picking_id'] for f in crear})
        raras = self.fuera_de_lo_normal(crear) if crear else {}
        grupos, fuera_de_juego = [], []
        for clave in claves:
            cadena = self.cadenas[clave]
            guardada, porque, cuenta = self.consta_guardada(clave[0], cadena), '', 'no'
            repuesta = any(f'{self.origen}_{i}' in marcas for i in cadena['filas'])
            if guardada is None and not repuesta:
                guardada = self.deducir_guardada(cadena, ahora)
            # Primero la transacción: una tanda deshecha y repetida deja la misma línea en dos, y la marca
            # es de la que quedó.
            if repuesta and guardada is not False:
                porque, cuenta = 'ya repuesta', 'ya'
            elif guardada is None:
                porque = 'no se puede saber si la limpieza la guardó'
            elif not guardada:
                porque, cuenta = 'la limpieza no la guardó', 'nunca'
            else:
                porque = self.que_cambio(cadena, ahora, vecinos) or self.no_se_puede_crear(cadena, ahora, raras)
            grupo = dict(self.armar_grupo(clave, cadena, ahora), cuenta=cuenta)
            if porque:
                fuera_de_juego.append((grupo, porque))
            else:
                grupos.append(grupo)
        return grupos, fuera_de_juego

    def no_se_puede_crear(self, cadena, ahora, raras):
        """Lo que la cancelada tiene fuera de lo normal. Lo de una recepción, sólo si hay que crear la operación."""
        for i, f in cadena['filas'].items():
            if f['accion'] == 'cancelar':
                picking = ahora[i]['picking_id']
                porque = raras.get(('línea', ahora[i]['id'])) or (
                    raras.get(('operación', picking)) if f['paso'] == 'salida' or not self.destinos.get(picking) else '')
                if porque:
                    return f'su operación o su línea no se pueden copiar: movimiento {i}, {porque}'
        return ''

    def armar_grupo(self, clave, cadena, ahora):
        """Las filas con la forma que espera la clase base: `pedida` es lo de ahora, `queda` lo que
        va a pedir y `baja_b`, las unidades que se reponen."""
        filas = []
        for i, f in cadena['filas'].items():
            fila = dict(ahora.get(i) or {
                'id': i, 'picking_id': int(f['picking_id']), 'operacion': f['operacion'], 'tipo_id': int(f['tipo_id']),
                'estado_op': '', 'product_id': int(f['producto_id']), 'codigo': f['producto_codigo'],
                'uom_id': int(f['uom_id']), 'estado': 'borrado', 'pedida': 0.0, 'pedida_b': 0.0, 'reservada': 0.0,
                'procure_method': '', 'propagate_cancel': None, 'location_id': int(f['ubicacion_origen_id']),
                'location_dest_id': int(f['ubicacion_destino_id']), 'group_id': None, 'rule_id': None,
                'factor': 1.0, 'origenes': [], 'destinos': []})
            fila.update(paso=f['paso'], motivo=f['motivo'], queda=float(f['cantidad_antes']), limpieza=f, libre_b=None,
                        anotada=i, recepcion_id=clave[1], baja_b=float(f['unidades_que_bajan']))
            if fila['estado'] == 'cancel':
                fila['pedida'] = 0.0
            # Para bloquear: también los orígenes que va a volver a enlazar.
            fila['origenes'] = fila['origenes'] or [(self.es_hoy(j), e, c) for j, e, c in vinculos(f['origenes'])]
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
        # También la operación donde va lo que se crea: que nadie la cierre mientras tanto.
        pickings |= {f['id'] for f in self._consultar(
            'SELECT id FROM stock_picking WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE SKIP LOCKED',
            [sorted({d for d in self.destinos.values() if d} - pickings)])}
        seguir = []
        for grupo in frescos:
            filas = self._filas([grupo])
            necesarios = {f['id'] for f in filas} | {
                i for f in filas for i, estado, _c in f['origenes'] if estado not in ('done', 'cancel')}
            operaciones = {f['picking_id'] for f in filas} | {
                self.destinos[f['picking_id']] for f in filas if self.destinos.get(f['picking_id'])}
            if not necesarios <= movimientos or not operaciones <= pickings:
                saltear.append((grupo, 'bloqueada por otra sesión'))
            elif en_cola & ({f['id'] for f in filas} | {i for f in filas for i, _e, _c in f['origenes']}):
                saltear.append((grupo, 'tiene un envío a WIS en cola'))
            else:
                seguir.append(grupo)
        return seguir, saltear

    def stock_aparecido(self, salida, filas):
        return []                       # reponer un pedido no depende del stock de la Salida

    def _foto(self, filas):
        """También las operaciones donde se agregan líneas."""
        otras = [{'picking_id': d, 'origenes': [], 'destinos': []} for d in self.destinos.values() if d]
        return super()._foto(filas + otras)

    @staticmethod
    def valores(original):
        """Lo que se copia de un registro, en el formato de `create`."""
        campos = original._fields
        return {c: campos[c].convert_to_write(original[c], original)
                for c in COPIAR[original._table] if c in campos and c not in DESPUES[original._table]}

    def aplicar(self, grupos):
        Move, filas = self.env['stock.move'], self._filas(grupos)
        productos = self.env['product.product'].browse({f['product_id'] for f in filas})
        adentro = {f['id'] for f in filas}
        with self.env['reorden.recalculo.pendiente'].diferir(productos=productos, origen='3911 vuelta'):
            operaciones = self.reponer_operaciones(filas)
            self.nuevos = {}
            hoy = lambda i: self.nuevos.get(self.es_hoy(i), self.es_hoy(i))
            for paso in ('recepcion', 'salida'):        # la recepción primero: la salida la enlaza
                crear = [f for f in filas if f['paso'] == paso and self.accion(f) == 'crear de nuevo']
                valores = []
                for f in crear:
                    v, original = f['limpieza'], Move.browse(f['id'])
                    valores.append(dict(
                        self.valores(original), picking_id=operaciones[f['picking_id']],
                        product_uom_qty=f['queda'], procure_method=v['metodo_antes'],
                        propagate_cancel=v['propagate_cancel_antes'] == 'True',
                        route_ids=[(6, 0, original.route_ids.ids)],
                        move_orig_ids=[(6, 0, [hoy(i) for i, _e, _c in vinculos(v['origenes'])
                                               if self.es_hoy(i) not in adentro])],
                        move_dest_ids=[(6, 0, [hoy(i) for i, _e, _c in vinculos(v['destinos'])])]))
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
                            'move_orig_ids': [(6, 0, [hoy(i) for i, _e, _c in vinculos(v['origenes'])])]})
            # Directo al estado que tenían: confirmar reservaría stock y dispararía abastecimiento.
            por_estado = defaultdict(list)
            for f in filas:
                por_estado[f['limpieza']['estado_antes']].append(hoy(f['id']))
            for estado, ids in por_estado.items():
                Move.browse(ids).filtered(lambda m, e=estado: m.state != e).write({'state': estado})
            self.propios |= set(self.nuevos.values())
            self.env['ir.model.data'].create([{
                'module': MODULO_MARCA, 'name': f'{self.origen}_{f["anotada"]}', 'model': 'stock.move',
                'res_id': hoy(f['id']), 'noupdate': True} for f in filas])
            self.env.flush_all()
        self.igualar('stock_move', self.nuevos, DEL_CSV)
        self.cr.execute("""
            UPDATE stock_move m SET picked = x.picked FROM unnest(%s, %s) AS x(id, picked)
             WHERE m.id = x.id AND m.picked IS DISTINCT FROM x.picked""",
                        [[hoy(f['id']) for f in filas], [f['limpieza']['picked_antes'] == 'True' for f in filas]])
        self.env.invalidate_all()
        # La fecha prevista y la límite de una operación salen de sus líneas. No se copian de la
        # cancelada: se fueron corriendo a medida que la limpieza le sacaba líneas.
        tocadas = self.env['stock.picking'].browse(sorted(
            {f['picking_id'] for f in filas} | set(operaciones.values()))).filtered(lambda p: p.state in ABIERTOS)
        nuevas = Move.browse(self.nuevos.values())
        self.env.add_to_compute(nuevas._fields['delay_alert_date'], nuevas)
        for campo in ('scheduled_date', 'date_deadline', 'has_deadline_issue'):
            self.env.add_to_compute(tocadas._fields[campo], tocadas)
        self.env.flush_all()
        if self.operaciones_nuevas:
            self.igualar('stock_picking', self.operaciones_nuevas)
            self.saldos_de_hechas()

    def reponer_operaciones(self, filas):
        """{operación original: dónde van las líneas que se crean}. Crea la que haga falta, vacía y desde cero."""
        Picking, Datos = self.env['stock.picking'], self.env['ir.model.data']
        self.operaciones_nuevas = {}
        for viejo in sorted({f['picking_id'] for f in filas if self.accion(f) == 'crear de nuevo'}):
            if self.destinos[viejo]:
                continue
            nueva = Picking.create(self.valores(Picking.browse(viejo)))
            Datos.create({'module': MODULO_MARCA, 'name': f'op_{viejo}_{nueva.id}', 'model': 'stock.picking',
                          'res_id': nueva.id, 'noupdate': True})
            self.operaciones_nuevas[viejo] = self.destinos[viejo] = nueva.id
        return {viejo: destino for viejo, destino in self.destinos.items() if destino}

    def saldos_de_hechas(self):
        """Si la original está hecha, lo repuesto es su saldo."""
        self.cr.execute("""
            UPDATE stock_picking n SET backorder_id = v.id FROM stock_picking v, unnest(%s, %s) AS par(viejo, nuevo)
             WHERE v.id = par.viejo AND n.id = par.nuevo AND v.state = 'done'""",
                        [list(self.operaciones_nuevas), list(self.operaciones_nuevas.values())])
        self.env.invalidate_all()

    def igualar(self, tabla, pares, salvo=()):
        """Copia las columnas de `COPIAR` de cada original, que sigue en la base, a su reemplazo.

        Por SQL: Odoo recalcula o pisa varias (las fechas), y escribir el código de WIS por el
        módulo se lo propagaría a otras operaciones.
        """
        if not pares:
            return
        self.env.flush_all()
        asignar = ', '.join(f'"{c}" = v."{c}"' for c in COPIAR[tabla] if c not in salvo)
        self.cr.execute(f"""
            UPDATE {tabla} n SET {asignar} FROM {tabla} v, unnest(%s, %s) AS par(viejo, nuevo)
             WHERE v.id = par.viejo AND n.id = par.nuevo""", [list(pares), list(pares.values())])
        self.env.invalidate_all()

    def diferencias(self, tabla, pares, salvo=()):
        """Lo copiado que no quedó igual, y lo que no se copia y no quedó vacío ni con su valor por defecto."""
        if not pares:
            return []
        filas = self._consultar(f"""
            SELECT par.viejo, v.clave, v.valor AS antes, n.valor AS ahora
              FROM unnest(%s, %s) AS par(viejo, nuevo)
              JOIN {tabla} a ON a.id = par.viejo JOIN {tabla} b ON b.id = par.nuevo
             CROSS JOIN LATERAL jsonb_each_text(to_jsonb(a)) AS v(clave, valor)
              JOIN LATERAL jsonb_each_text(to_jsonb(b)) AS n(clave, valor) ON n.clave = v.clave
             WHERE (v.valor IS DISTINCT FROM n.valor AND v.clave = ANY(%s)) OR (
                    v.clave = ANY(%s) AND COALESCE(n.valor, '') NOT IN ('', 'false', '0', '0.0', '0.00'))""",
                                [list(pares), list(pares.values()), [c for c in COPIAR[tabla] if c not in salvo],
                                 list(NO_COPIAR[tabla])])
        modelo = self.env[tabla.replace('_', '.')]
        defecto = {c: str(v).lower() if isinstance(v, bool) else str(v) for c, v in modelo.default_get(
            sorted({f['clave'] for f in filas if f['clave'] in modelo._fields})).items()}
        return [f'{tabla} {f["viejo"]}: {f["clave"]} era {f["antes"]} y quedó {f["ahora"]}' for f in filas
                if f['clave'] in COPIAR[tabla] or defecto.get(f['clave']) != f['ahora']]

    def verificar(self, filas, antes, colas, envio, tanda):
        """Cada línea quedó como antes de la limpieza, no cambió nada más y no sale nada."""
        nuevo = lambda i: self.nuevos.get(self.es_hoy(i), self.es_hoy(i))
        ahora = self.leer_ahora([nuevo(f['id']) for f in filas])
        for f in filas:
            v, a = f['limpieza'], ahora[nuevo(f['id'])]
            esperado = (v['estado_antes'], round(float(v['cantidad_antes']), 4), round(float(v['reservada_antes']), 4),
                        v['metodo_antes'], v['propagate_cancel_antes'], v['picked_antes'], v['grupo_id'], v['regla_id'],
                        int(v['tipo_id']), int(v['ubicacion_origen_id']), int(v['ubicacion_destino_id']),
                        sorted(nuevo(i) for i, _e, _c in vinculos(v['origenes'])),
                        sorted(nuevo(i) for i, _e, _c in vinculos(v['destinos'])))
            real = (a['estado'], round(a['pedida'], 4), round(a['reservada'], 4), a['procure_method'],
                    str(a['propagate_cancel']), str(a['picked']), str(a['group_id'] or ''), str(a['rule_id'] or ''),
                    a['tipo_id'], a['location_id'], a['location_dest_id'],
                    sorted(i for i, _e, _c in a['origenes']), sorted(i for i, _e, _c in a['destinos']))
            if real != esperado:
                raise Freno(f'el movimiento {f["id"]} no quedó como antes: se esperaba {esperado} y quedó {real}')
            if a['estado'] in ABIERTOS and a['estado_op'] not in ABIERTOS:
                raise Freno(f'el movimiento {f["id"]} quedó abierto en {a["operacion"]}, que está en {a["estado_op"]}')
        distintas = (self.diferencias('stock_move', self.nuevos, DEL_CSV) + self.otro_wis(self.nuevos)
                     + self.diferencias('stock_picking', self.operaciones_nuevas, ('backorder_id',)))
        if distintas:
            raise Freno(f'lo repuesto no quedó igual que lo cancelado: {distintas[:5]}')
        propias = {f['id'] for f in filas} | set(self.nuevos.values())
        nuevas = set(self.operaciones_nuevas.values())
        movimientos, wis = self._foto(filas)
        ajenos = [i for i, valores in movimientos.items() if i not in propias and antes[0].get(i) != valores]
        if ajenos or {i: e for i, e in wis.items() if i not in nuevas} != antes[1]:
            raise Freno(f'cambió algo que no es de la tanda: {ajenos[:10] or "el estado de WIS de una operación"}')
        # También por la operación donde quedó lo repuesto: la nueva, o el saldo.
        self.nada_para_salir(filas + [{'picking_id': d} for d in self.destinos.values() if d], colas, envio)
        despues = self.como_quedo([{'id': nuevo(f['id'])} for f in filas])
        return {f['id']: dict(despues[nuevo(f['id'])], id_nuevo=self.nuevos.get(f['id']),
                              picking_nuevo=ahora[nuevo(f['id'])]['picking_id']) for f in filas}

    def otro_wis(self, pares):
        """Líneas creadas en una operación con otro código o estado de WIS, u otras rutas, que la original."""
        return [f'movimiento {f["viejo"]}: era {f["antes"]} y quedó {f["ahora"]}' for f in self._consultar("""
            WITH x AS (
              SELECT par.viejo, par.lado, concat_ws('|', COALESCE(p.codigo_unico, '-'), COALESCE(p."idPedidoWMS", '-'),
                            p.wms_estado, (SELECT string_agg(r.route_id::text, ',' ORDER BY r.route_id)
                                             FROM stock_route_move r WHERE r.move_id = m.id)) AS wis
                FROM (SELECT viejo, viejo AS id, 'antes' AS lado FROM unnest(%s) AS viejo UNION ALL
                      SELECT viejo, nuevo, 'ahora' FROM unnest(%s, %s) AS par(viejo, nuevo)) par
                JOIN stock_move m ON m.id = par.id JOIN stock_picking p ON p.id = m.picking_id)
            SELECT a.viejo, a.wis AS antes, b.wis AS ahora FROM x a JOIN x b ON b.viejo = a.viejo
             WHERE a.lado = 'antes' AND b.lado = 'ahora' AND a.wis IS DISTINCT FROM b.wis""",
            [list(pares), list(pares), list(pares.values())])] if pares else []

    # ------------------------------------------------ corrida

    def contar_repuestas(self):
        """Líneas de salida y unidades de este CSV que están repuestas en la base, releídas al terminar."""
        self._nueva_transaccion()
        anotadas = {f'{self.origen}_{i}': f for c in self.cadenas.values() for i, f in c['filas'].items()
                    if f['paso'] == 'salida'}
        filas = [anotadas[f['name']] for f in self._consultar("""
            SELECT d.name FROM ir_model_data d JOIN stock_move m ON m.id = d.res_id
             WHERE d.module = %s AND d.model = 'stock.move' AND d.name = ANY(%s)""", [MODULO_MARCA, list(anotadas)])]
        return len(filas), round(sum(float(f['unidades_que_bajan']) for f in filas), 4)

    def procesar(self, salida):
        self.transacciones, self.nuevos, self.operaciones_nuevas = {}, {}, {}
        self.tienda = self.salidas[salida].replace('POLO/Salida', '').strip() or 'POLO/Salida'
        sin_decidir = self.sin_clasificar()
        if sin_decidir:
            decir(f'>> OJO: columnas que no están en ninguna lista: {", ".join(sin_decidir)}')
            if self.modo != 'informe':
                raise Freno(f'no se sabe si hay que copiar estas columnas: {", ".join(sin_decidir)}')
        self.cadenas = self.leer_csv()
        grupos, quedan = self.evaluar(list(self.cadenas))
        grupos.sort(key=lambda g: g['salidas'][0]['id'])
        if self.sin_explicar:           # con la forma de un grupo, para las cuentas y el CSV
            de_hoy = self.leer_ahora([i for _r, filas, _p in self.sin_explicar for i in filas])
            quedan += [(dict(self.armar_grupo((0, r), {'filas': filas}, de_hoy), cuenta='sin explicación'), porque)
                       for r, filas, porque in self.sin_explicar]
        contar = lambda lista: (sum(len(g['salidas']) for g in lista),
                                round(sum(f['baja_b'] for g in lista for f in g['salidas']), 4))
        lineas, unidades = contar(grupos)
        ya, no, sin = (contar([g for g, _p in quedan if g['cuenta'] == cual]) for cual in ('ya', 'no', 'sin explicación'))
        guardado = lineas + ya[0] + no[0], round(unidades + ya[1] + no[1], 4)
        decir(f'\n== Vuelta atrás · {self.salidas[salida]} (ubicación {salida}) · {self.modo} · '
              f'{self.ahora():%d/%m %H:%M} de Uruguay · limpieza {self.origen}')
        decir(f'   la limpieza guardó:       {guardado[0]:>6} líneas de salida, {guardado[1]:g} u.')
        decir(f'   ya estaban repuestas:     {ya[0]:>6} líneas, {ya[1]:g} u.')
        decir(f'   se reponen:               {lineas:>6} líneas, {unidades:g} u., en {len(grupos)} cadenas')
        decir(f'   no se pueden reponer:     {no[0]:>6} líneas, {no[1]:g} u.')
        if sin[0]:
            decir(f'   aparte, sin explicación:  {sin[0]:>6} líneas, {sin[1]:g} u.: según este CSV, esta corrida no las guardó')
        motivos = defaultdict(lambda: [0, 0.0])
        for grupo, porque in quedan:
            if grupo['cuenta'] != 'ya':
                motivo = porque.split(': ')[0]
                motivos[motivo][0] += len(grupo['salidas'])
                motivos[motivo][1] += sum(f['baja_b'] for f in grupo['salidas'])
        for motivo, (n, u) in sorted(motivos.items()):
            decir(f'      {motivo}: {n} líneas, {u:g} u.')
        for grupo, porque in [q for q in quedan if q[0]['cuenta'] in ('no', 'sin explicación')][:30]:
            decir(f'      · {grupo["salidas"][0]["operacion"]}, {porque}')
        nuevas = sum(1 for destino in self.destinos.values() if not destino)
        decir(f'   operaciones nuevas que haría falta crear: {nuevas}')
        decir(f'   ESPERADO_LINEAS={lineas} ESPERADO_U={unidades:g} LIMITE_U={unidades:g} CONFIRMAR=VOLVER-{salida}'
              + (f' ACEPTAR_SIN_REPONER={no[0] + sin[0]}' if no[0] + sin[0] else ''))
        if sin[0]:
            decir(f'   (ACEPTAR_SIN_REPONER: {no[0]} que no se pueden reponer + {sin[0]} sin explicación)')
        self.plan = {'grupos': grupos, 'quedan': quedan, 'n': lineas, 'u': unidades, 'guardado': guardado, 'ya': ya,
                     'no': no, 'sin': sin, 'motivos': {m: tuple(v) for m, v in motivos.items()}}
        self.repuestas = guardado
        if not guardado[0] and not sin[0]:
            decir('   esta limpieza no guardó nada: no hay nada para reponer')
            return ''
        if self.modo == 'commit':
            self.controlar_conteos(lineas, unidades, unidades)
            if self.aceptar != no[0] + sin[0]:
                raise Freno(f'hay {no[0]} líneas guardadas que no se pueden reponer y {sin[0]} sin explicación, y '
                            f'ACEPTAR_SIN_REPONER dice {self.aceptar}: mirar la lista del informe')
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
        decir(f'   lo repuesto no conserva: {NO_SE_REPONE}')
        if self.modo == 'commit':
            self.repuestas = self.contar_repuestas()
            decir(f'   repuestas en la base: {self.repuestas[0]} de {guardado[0]} líneas, {self.repuestas[1]:g} de '
                  f'{guardado[1]:g} u.')
        return corte

    def correr(self):
        super().correr()
        (lineas, unidades), sin = self.plan['guardado'], self.plan['sin']
        if self.modo == 'commit' and (self.repuestas != (lineas, unidades) or sin[0]):
            raise Incompleta(
                f'la vuelta terminó y quedaron sin reponer {lineas - self.repuestas[0]} líneas, '
                f'{unidades - self.repuestas[1]:g} u.'
                + (f', y {sin[0]} sin explicación, {sin[1]:g} u.' if sin[0] else '')
                + f' ({self.aceptar} aceptadas). El porqué de cada una está en los CSV')


if not globals().get('VUELTA_SIN_CORRER'):
    _limpieza['terminar'](Vuelta(env, os.environ))  # noqa: F821
