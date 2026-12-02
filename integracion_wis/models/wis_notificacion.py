# -*- coding: utf-8 -*-
"""Notificaciones de WIS procesadas en segundo plano.

WIS manda la preparación y el despacho de decenas de pedidos en una sola notificación, y a
7-8 segundos por pedido (validar, emitir el e-Remito) una de 168 pedidos tarda unos 20 minutos.
Procesada dentro de la petición, el servidor la cortaba a los 10 (`limit_time_real`), WIS no
recibía respuesta y la reenviaba, y Odoo volvía a aplicar lo que ya había aplicado: 88 e-Remitos
duplicados en producción el 21 y 22-10-2026.

Ahora:

* **El webhook sólo guarda y responde.** La notificación queda acá y un cron la procesa.
* **Un reenvío no se vuelve a aplicar.** El número de interfaz (`NumeroInterfazEjecucion`) es
  único por tipo; si llega de nuevo se contesta OK y no se procesa otra vez. Además cada
  contenedor de una preparación se aplica una sola vez por pedido (`wis.preparacion.aplicada`),
  aunque venga en otra notificación.
* **Pedido por pedido, cada uno en su transacción.** La corrida respeta el corte del servidor:
  si no le alcanza el tiempo, graba lo hecho y sigue en la corrida siguiente.
* **El despacho avanza las entregas a tienda de a una, cada una en su transacción.** Al terminar
  los pedidos, la notificación arma la lista de entregas (POLO/OUT) con líneas que vienen de lo
  despachado y las valida una por una, con el mismo tope de tiempo y retomando donde quedó. Cada
  entrega usa como origen TODO lo despachado por la notificación, así una caja compartida entre
  tiendas se mueve una sola vez.

  🔴 Antes se validaban todas juntas en una sola transacción. Con 163 y 273 pedidos (producción,
  17/18-11-2026) pasaban los 600 s del cron, Odoo cortaba, se deshacía todo y la notificación
  volvía a empezar: 43 y 38 intentos, unas 8.000 entregas parciales creadas y deshechas, y el
  stock de POLO bloqueado 10 minutos cada vez. Una entrega que corta la corrida
  `MAX_CORTES_ENTREGA` veces se saltea con error, para que no se repita el bucle.
* **La corrida también cuida la CPU.** Con workers, Odoo no mata un cron por `limit_time_cpu`:
  le lanza «CPU time limit exceeded.» en medio de lo que esté haciendo, y lo repite cada
  segundo. Esa excepción se registraba como error del pedido o de la entrega que estaba en
  curso, y los siguientes fallaban igual. Ahora la corrida termina antes de quedarse sin CPU, y
  si igual llega la excepción se trata como un corte: lo que estaba en curso queda pendiente.
"""
import json
import logging
import resource
import threading
import time
from datetime import timedelta

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError
from odoo.http import _request_stack
from psycopg2.errors import UniqueViolation

_logger = logging.getLogger(__name__)

# Notificaciones que se procesan pedido por pedido.
TIPOS_POR_PEDIDO = ('confirmacionMercaderiaPreparada', 'confirmacionPedido')
PROCESANDO_COLGADA = timedelta(minutes=30)
# Margen sobre el corte de Odoo para dar por colgada una notificación «procesando»: la corrida
# confirma después de cada pedido, así que una viva nunca pasa tanto sin escribir.
MARGEN_COLGADA = 120


def _procesando_colgada():
    """Cuánto sin escribir para que una notificación «procesando» se dé por colgada.

    Una corrida que Odoo mató deja la notificación «procesando». Con un tope fijo de 30 min,
    en la prueba de volumen del 27-11-2026 quedó parada media hora; ahora se retoma al pasar
    el corte de Odoo más un margen (≈ 12 min con los 600 s de producción). Sin corte
    configurado se mantienen los 30 min.
    """
    from .models import corte_odoo
    corte = corte_odoo()
    if not corte or corte <= 0:
        return PROCESANDO_COLGADA
    return min(PROCESANDO_COLGADA, timedelta(seconds=corte + MARGEN_COLGADA))
# Sin las marcas de `wis.notificacion.aplicado` se aplicarían de nuevo: el resto se protege
# solo (picking ya validado, contenedor ya aplicado).
TIPOS_SIN_GUARDA_PROPIA = ('ajustes', 'pedidosAnulados')
# Veces que una misma entrega puede cortar la corrida (worker matado) antes de saltearla.
MAX_CORTES_ENTREGA = 3
# Lo que manda Odoo cuando un worker se pasa de `limit_time_cpu` (odoo/service/server.py).
CPU_EXCEDIDA = 'CPU time limit exceeded'
MARGEN_CPU_MAXIMO = 60


def _en_test():
    return getattr(threading.current_thread(), 'testing', False)


def _cpu_restante():
    """Segundos de CPU que le quedan a este proceso antes del límite de Odoo, o None si no
    hay límite (sin workers). Odoo lo fija con RLIMIT_CPU al empezar cada tanda de trabajo."""
    try:
        blando, _duro = resource.getrlimit(resource.RLIMIT_CPU)
    except (ValueError, OSError):
        return None
    if blando == resource.RLIM_INFINITY or blando <= 0:
        return None
    uso = resource.getrusage(resource.RUSAGE_SELF)
    return blando - (uso.ru_utime + uso.ru_stime)


def _sin_tiempo(limite):
    """La corrida no debe empezar otra unidad de trabajo: pasó el tope de reloj o le queda
    poca CPU. El margen es el 20 % del límite de CPU (60 s con los 300 s de producción)."""
    if time.time() > limite:
        return True
    restante = _cpu_restante()
    if restante is None:
        return False
    margen = min(MARGEN_CPU_MAXIMO, max(5.0, (tools.config.get('limit_time_cpu') or 0) * 0.2))
    return restante < margen


def _es_corte_de_cpu(error):
    return bool(error) and CPU_EXCEDIDA in str(error)


class RequestCola:
    """Lo mínimo de `request` que usan los handlers del webhook (`request.env`), para correrlos
    fuera de una petición HTTP. Es falso en un `if request:`, así el resto de Odoo (el render
    QWeb del e-Remito, por ejemplo) se comporta como en un cron, sin sesión ni petición."""

    def __init__(self, env):
        self.env = env

    def update_env(self, user=None, context=None, su=None):
        pass

    def __bool__(self):
        return False


class WisNotificacion(models.Model):
    _name = 'wis.notificacion'
    _description = 'Notificación recibida de WIS'
    _order = 'id desc'
    _rec_name = 'display_name'

    numero_interfaz = fields.Integer(string="Número de interfaz", index=True, readonly=True)
    tipo = fields.Char(required=True, index=True, readonly=True)
    payload = fields.Text(readonly=True, help="La notificación tal como la mandó WIS.")
    estado = fields.Selection([
        ('pendiente', 'Pendiente'),
        ('procesando', 'Procesando'),
        ('hecho', 'Procesada'),
        ('con_errores', 'Procesada con errores'),
        ('retenida', 'Retenida: requiere aprobación'),
        ('error', 'Error'),
    ], default='pendiente', required=True, index=True, readonly=True)
    pedidos_total = fields.Integer(readonly=True)
    pedidos_hechos = fields.Integer(readonly=True)
    pendientes = fields.Text(readonly=True, help="Pedidos que faltan procesar (JSON).")
    fase = fields.Selection([('pedidos', 'Pedidos'), ('cadena', 'Entrega a tienda'), ('fin', 'Terminada')],
                            default='pedidos', readonly=True)
    despachado_ids = fields.Many2many(
        'stock.picking', 'wis_notificacion_picking_rel', 'notificacion_id', 'picking_id',
        string="Operaciones despachadas", readonly=True)
    despachado_previo_ids = fields.Many2many(
        'stock.picking', 'wis_notificacion_picking_previo_rel', 'notificacion_id', 'picking_id',
        string="Despachadas en corridas anteriores", readonly=True,
        help="Lo que esta notificación ya había despachado cuando se reprocesó. El reproceso no "
             "avanza sus entregas: ya se avanzaron en esa corrida (ver `_preparar_entregas`).")
    entregas_total = fields.Integer(string="Entregas a tienda", readonly=True)
    entregas_hechas = fields.Integer(string="Entregas avanzadas", readonly=True)
    entregas_pendientes = fields.Text(
        readonly=True, help="Entregas a tienda que faltan avanzar (JSON con los ids).")
    entrega_en_curso_id = fields.Many2one(
        'stock.picking', string="Entrega en curso", readonly=True, ondelete='set null',
        help="La que se estaba validando cuando se cortó la corrida, si se cortó.")
    entrega_cortes = fields.Integer(
        readonly=True, help="Veces que la entrega en curso cortó la corrida.")
    errores = fields.Text(readonly=True)
    intentos = fields.Integer(readonly=True)
    recibida = fields.Datetime(default=fields.Datetime.now, readonly=True)
    inicio = fields.Datetime(readonly=True)
    fin = fields.Datetime(readonly=True)
    marca_aplicado = fields.Boolean(
        default=True, readonly=True,
        help="Registra qué partes aplicó (wis.notificacion.aplicado). Las procesadas antes de "
             "integracion_wis 0.11.0 no lo hacían.")
    aprobada_por = fields.Many2one('res.users', readonly=True, ondelete='set null',
                                   help="Quien aprobó aplicar lo que superaba los topes.")

    def init(self):
        # Un reenvío de WIS trae el mismo número de interfaz: no se guarda dos veces.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS wis_notificacion_tipo_interfaz_uniq
            ON wis_notificacion (tipo, numero_interfaz) WHERE numero_interfaz > 0
        """)

    @api.depends('tipo', 'numero_interfaz')
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = f"{rec.tipo} {rec.numero_interfaz or ''}".strip()

    # ------------------------------------------------------------------
    # Recepción
    # ------------------------------------------------------------------
    @api.model
    def _registrar(self, tipo, numero_interfaz, payload):
        """Guarda la notificación. Devuelve (registro, es_nueva).

        Si ya se recibió una con el mismo tipo y número de interfaz devuelve esa, sin crear
        nada: es un reenvío de WIS.
        """
        if numero_interfaz:
            existente = self.search([('tipo', '=', tipo), ('numero_interfaz', '=', numero_interfaz)], limit=1)
            if existente:
                return existente, False
        datos = payload.get(tipo) or payload.get(tipo[:1].upper() + tipo[1:]) or {}
        pedidos = self._pedidos_de(tipo, datos)
        vals = {
            'tipo': tipo,
            'numero_interfaz': numero_interfaz or 0,
            'payload': json.dumps(payload, ensure_ascii=False),
            'pedidos_total': len(pedidos),
            'pendientes': json.dumps(pedidos),
        }
        try:
            with self.env.cr.savepoint():
                rec = self.create(vals)
        except UniqueViolation:
            # Dos copias de la misma notificación al mismo tiempo: la otra ganó. Es un reenvío
            # (la de esta transacción puede no verla todavía).
            return self.search([('tipo', '=', tipo), ('numero_interfaz', '=', numero_interfaz)], limit=1), False
        return rec, True

    @api.model
    def _pedidos_de(self, tipo, datos):
        """Los pedidos de la notificación: los de la lista y los que sólo aparecen en las cajas.

        WIS mandó al menos una vez (642399, 20-10-2026) cajas de pedidos que no estaban en la
        lista `Pedidos`. Procesando sólo la lista, esos pedidos quedaban sin preparar y sin aviso.
        """
        if tipo not in TIPOS_POR_PEDIDO:
            return []
        vistos = []
        for p in datos.get('Pedidos') or datos.get('pedidos') or []:
            cod = p.get('Pedido') or p.get('pedido')
            if cod and cod not in vistos:
                vistos.append(cod)
        for c in datos.get('Contenedores') or datos.get('contenedores') or []:
            for d in c.get('Detalles') or c.get('detalles') or []:
                cod = d.get('Pedido') or d.get('pedido')
                if cod and cod not in vistos:
                    vistos.append(cod)
        return vistos

    @api.model
    def _disparar_cron(self):
        cron = self.env.ref('integracion_wis.ir_cron_wis_notificaciones', raise_if_not_found=False)
        if not cron:
            return
        try:
            cron.sudo()._trigger()
        except Exception as e:
            _logger.warning("[WIS] No se pudo disparar el cron de notificaciones: %s", e)

    # ------------------------------------------------------------------
    # Procesamiento
    # ------------------------------------------------------------------
    @api.model
    def _cron_procesar(self):
        colgadas = self.search([('estado', '=', 'procesando'),
                                ('write_date', '<', fields.Datetime.now() - _procesando_colgada())])
        colgadas.write({'estado': 'pendiente'})
        if not _en_test():
            self.env.cr.commit()
        Config = self.env['integracion_wis.integracion_wis']
        inicio = time.time()
        presupuesto = Config._presupuesto_corrida(operaciones=True)
        while time.time() - inicio < presupuesto:
            notif = self._siguiente()
            if not notif:
                return True
            terminada = notif._procesar(inicio + presupuesto)
            if not _en_test():
                self.env.cr.commit()
            if not terminada:
                break
        # Quedó algo: la corrida siguiente arranca enseguida.
        self._disparar_cron()
        return True

    @api.model
    def _siguiente(self):
        self.env.cr.execute("""
            SELECT id FROM wis_notificacion
            WHERE estado = 'pendiente' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
        fila = self.env.cr.fetchone()
        return self.browse(fila[0]) if fila else self.browse()

    def _procesar(self, limite):
        """Procesa esta notificación hasta terminarla o hasta `limite` (epoch). True si terminó."""
        self.ensure_one()
        from odoo.addons.integracion_wis.controllers.controllers import WebhookWIS
        self.write({'estado': 'procesando', 'intentos': self.intentos + 1,
                    'inicio': self.inicio or fields.Datetime.now()})
        if not _en_test():
            self.env.cr.commit()
        payload = json.loads(self.payload or '{}')
        ctrl = WebhookWIS()
        env = self.env(su=True)
        _request_stack.push(RequestCola(env))
        try:
            ctrl._wis_preparar_evento(self.tipo, payload, self.numero_interfaz, cola=self)
            if self.tipo in TIPOS_POR_PEDIDO:
                terminada = self._procesar_por_pedido(ctrl, payload, limite)
            else:
                terminada = self._procesar_entera(ctrl, payload)
        finally:
            _request_stack.pop()
        return terminada

    def _procesar_entera(self, ctrl, payload):
        error = ctrl._wis_ejecutar_handler(self.tipo, payload)
        retenida = getattr(ctrl, '_wis_retenida', False)
        self._terminar([error] if error else [], retenida=retenida)
        return True

    def _procesar_por_pedido(self, ctrl, payload, limite):
        errores = json.loads(self.errores or '[]')
        pendientes = json.loads(self.pendientes or '[]')
        # El pedido más lento de esta corrida: no se empieza otro si no queda el doble de ese
        # tiempo. Bajo carga un pedido tardó minutos y Odoo cortó la corrida a mitad de uno
        # (prueba de volumen del 27-11-2026).
        mas_lento = 0.0
        while pendientes and self.fase == 'pedidos':
            if _sin_tiempo(limite - 2 * mas_lento):
                self.write({'estado': 'pendiente', 'pendientes': json.dumps(pendientes),
                            'errores': json.dumps(errores, ensure_ascii=False)})
                return False
            pedido = pendientes.pop(0)
            inicio_pedido = time.time()
            error = ctrl._wis_ejecutar_handler(self.tipo, payload, pedido=pedido)
            mas_lento = max(mas_lento, time.time() - inicio_pedido)
            if _es_corte_de_cpu(error):
                # No es un error del pedido: se acabó la CPU de la corrida. El handler ya
                # deshizo lo suyo; el pedido vuelve a la fila y sigue la corrida siguiente.
                pendientes.insert(0, pedido)
                self.write({'estado': 'pendiente', 'pendientes': json.dumps(pendientes),
                            'errores': json.dumps(errores, ensure_ascii=False)})
                return False
            if error:
                errores.append(f"{pedido}: {error}")
            despachados = getattr(ctrl, '_wis_despachados', None)
            vals = {'pendientes': json.dumps(pendientes), 'pedidos_hechos': self.pedidos_hechos + 1,
                    'errores': json.dumps(errores, ensure_ascii=False)}
            if despachados:
                vals['despachado_ids'] = [(4, pid) for pid in despachados.ids]
                ctrl._wis_despachados = None
            self.write(vals)
            if not _en_test():
                self.env.cr.commit()
        if self.tipo == 'confirmacionPedido' and self.fase == 'pedidos':
            self._preparar_entregas()
        if self.fase == 'cadena' and not self._procesar_entregas(limite, errores):
            return False
        self._terminar(errores)
        return True

    def _preparar_entregas(self, confirmar=True, solo_nuevos=True):
        """Pasa a la fase de entregas con la lista de las que hay que avanzar.

        Se confirma enseguida: si no, un corte durante las entregas volvía la notificación a la
        fase de pedidos y la corrida siguiente arrancaba otra vez de cero.

        Con `solo_nuevos` (el procesamiento normal y el reproceso) sólo cuentan las operaciones
        que despachó ESTA corrida: lo despachado en una corrida anterior ya avanzó sus entregas.
        Producción, 02-12-2026: el reproceso de la notificación 1986 (camión 23760) validó los
        12 saldos de entrega que la primera corrida había dejado, con 324 unidades de cajas que
        ya habían salido: doble despacho al tránsito de 12 sucursales. Para volver a intentar
        entregas que fallaron está «Avanzar entregas» (`solo_nuevos=False`).
        """
        self.ensure_one()
        despachados = self.despachado_ids.sudo()
        if solo_nuevos:
            despachados -= self.despachado_previo_ids
        hechos = despachados._wis_movimientos_despachados()
        entregas = self.env['stock.picking'].sudo()._wis_entregas_a_avanzar(hechos)
        if solo_nuevos and self.despachado_previo_ids:
            previas = self.env['stock.picking'].sudo()._wis_entregas_a_avanzar(
                self.despachado_previo_ids.sudo()._wis_movimientos_despachados()) - entregas
            if previas:
                self.env['wms.integracion.log'].sudo().create({
                    'fecha': fields.Datetime.now(), 'nivel': 'warning', 'modelo': 'stock.picking',
                    'proceso': 'confirmacionPedido',
                    'texto': _("Reproceso de la notificación %(n)s: no se avanzan %(c)s entrega(s) "
                               "pendientes de lo despachado en una corrida anterior. Si de verdad "
                               "faltan, usar «Avanzar entregas».", n=self.numero_interfaz, c=len(previas)),
                    'resultado': 'omitido', 'detalle': ', '.join(previas.mapped('name')),
                })
        self.write({
            'fase': 'cadena',
            'entregas_pendientes': json.dumps(entregas.ids),
            'entregas_total': len(entregas),
            'entregas_hechas': 0,
            'entrega_en_curso_id': False,
            'entrega_cortes': 0,
        })
        if confirmar and not _en_test():
            self.env.cr.commit()

    def _procesar_entregas(self, limite, errores):
        """Avanza las entregas pendientes de a una, confirmando cada una. False si se acabó el
        tiempo: la corrida siguiente sigue con las que faltan. `errores` se completa acá.

        La entrega se anota «en curso» y se confirma ANTES de validarla. Si la corrida se corta
        en medio (Odoo mata el proceso), al retomar se sabe cuál fue y cuántas veces cortó; a
        las `MAX_CORTES_ENTREGA` se saltea con error en vez de volver a intentarla para siempre.
        """
        self.ensure_one()
        Picking = self.env['stock.picking'].sudo()
        despachados = self.despachado_ids.sudo()
        hechos = despachados._wis_movimientos_despachados()
        origen = f"confirmacionPedido {self.numero_interfaz}"
        pendientes = json.loads(self.entregas_pendientes or '[]')

        def avanzar(hecha, en_curso=False, cortes=0):
            pendientes.pop(0)
            self.write({
                'entregas_pendientes': json.dumps(pendientes),
                'entregas_hechas': self.entregas_hechas + (1 if hecha else 0),
                'errores': json.dumps(errores, ensure_ascii=False) if errores else False,
                'entrega_en_curso_id': en_curso,
                'entrega_cortes': cortes,
            })
            if not _en_test():
                self.env.cr.commit()

        def cortar():
            self.write({'estado': 'pendiente', 'entregas_pendientes': json.dumps(pendientes),
                        'errores': json.dumps(errores, ensure_ascii=False) if errores else False})
            return False

        while pendientes:
            if _sin_tiempo(limite):
                return cortar()
            entrega = Picking.browse(pendientes[0]).exists()
            if not entrega:
                avanzar(False)
                continue
            cortes = self.entrega_cortes + 1 if self.entrega_en_curso_id == entrega else 1
            if cortes > MAX_CORTES_ENTREGA:
                motivo = _("la corrida se cortó %s veces validando esta entrega; se saltea para no "
                           "repetir el bucle. Avanzarla a mano o reprocesar la notificación.") % (cortes - 1)
                _logger.warning("[WIS] %s | %s: %s", origen, entrega.name, motivo)
                errores.append(f"{entrega.name}: {motivo}")
                Picking._wis_registrar_error_entrega(entrega, origen, motivo)
                avanzar(False)
                continue
            self.write({'entrega_en_curso_id': entrega.id, 'entrega_cortes': cortes})
            if not _en_test():
                self.env.cr.commit()

            # En un test no hay commit ni rollback: el error lo registra el propio método.
            error = despachados._wis_avanzar_entrega(entrega, hechos, origen,
                                                     registrar_error=_en_test())
            if _es_corte_de_cpu(error):
                # Se acabó la CPU en medio de la entrega: no es un error suyo. Se deshace y queda
                # primera, «en curso»: si es ella la que no entra nunca, cuenta como corte.
                if not _en_test():
                    self.env.cr.rollback()
                    self.env.invalidate_all()
                return cortar()
            if error:
                if not _en_test():
                    # Una entrega con e-Remito no va en savepoint: la transacción puede haber
                    # quedado abortada. Se descarta (sólo tenía esta entrega) y se registra.
                    self.env.cr.rollback()
                    self.env.invalidate_all()
                    Picking._wis_registrar_error_entrega(entrega, origen, error)
                errores.append(error)
            avanzar(not error)
        return True

    def _terminar(self, errores, retenida=False):
        estado = 'retenida' if retenida else ('con_errores' if errores else 'hecho')
        self.write({'estado': estado, 'fase': 'fin', 'fin': fields.Datetime.now(),
                    'errores': json.dumps(errores, ensure_ascii=False) if errores else False,
                    'pendientes': '[]'})
        respuesta = {'status': 200, 'detail': _("Procesada en segundo plano.")}
        if errores:
            respuesta = {'status': 500, 'detail': ' | '.join(errores)[:4000]}
        self.env['wis.webhook.log'].sudo().create({
            'notificacion_id': self.id,
            'fecha': fields.Date.today(),
            'hora': time.strftime('%H:%M:%S'),
            'numero_interfaz_ejecucion': self.numero_interfaz or 0,
            'request': self.payload,
            'respuesta': json.dumps(respuesta, indent=4, ensure_ascii=False),
            'tipo': self.tipo,
            'estado': 'error' if errores else 'exito',
        })

    # ------------------------------------------------------------------
    # Acciones
    # ------------------------------------------------------------------
    def action_reprocesar(self):
        """Vuelve a la cola la notificación, con el JSON que ya mandó WIS: sirve para corregir
        en Odoo lo que falló y aplicarla sin pedirle a WIS que la reenvíe.

        Lo ya aplicado no se repite: cada contenedor de una preparación se aplica una sola vez
        (`wis.preparacion.aplicada`) y cada referencia, ajuste, anulación o almacenamiento de
        esta notificación también (`wis.notificacion.aplicado`). Por eso se puede reprocesar
        incluso una que terminó bien: sólo entra lo que no había entrado."""
        for rec in self.filtered(lambda r: r.estado == 'hecho' and not r.marca_aplicado
                                 and r.tipo in TIPOS_SIN_GUARDA_PROPIA):
            raise UserError(_(
                "La notificación %s se procesó antes de que Odoo registrara qué partes aplicaba: "
                "reprocesar un «%s» que terminó bien lo aplicaría dos veces.") % (rec.display_name, rec.tipo))
        for rec in self.filtered(lambda r: r.estado in ('con_errores', 'error', 'hecho')):
            datos = json.loads(rec.payload or '{}')
            datos = datos.get(rec.tipo) or datos.get(rec.tipo[:1].upper() + rec.tipo[1:]) or {}
            if rec.despachado_ids:
                # Lo ya despachado no vuelve a avanzar sus entregas (ver `_preparar_entregas`).
                rec.despachado_previo_ids = [(4, pid) for pid in rec.despachado_ids.ids]
            rec.write({'estado': 'pendiente', 'fase': 'pedidos', 'errores': False, 'pedidos_hechos': 0,
                       'pendientes': json.dumps(self._pedidos_de(rec.tipo, datos)),
                       'entregas_pendientes': '[]', 'entregas_total': 0, 'entregas_hechas': 0,
                       'entrega_en_curso_id': False, 'entrega_cortes': 0})
        self._disparar_cron()

    def action_avanzar_entregas(self):
        """Vuelve a la cola sólo las entregas a tienda de un despacho, sin reprocesar los
        pedidos: los despachados ya están registrados en la notificación.

        Es lo que hace falta cuando los pedidos se aplicaron y lo que falló o quedó sin hacer
        fueron las entregas (producción, 18-11-2026: las notificaciones 514 y 516 se apartaron a
        mano porque la validación de todas juntas no entraba en el tiempo del cron). Las entregas
        que ya avanzaron no tienen nada pendiente y no entran.
        """
        candidatas = self.filtered(
            lambda r: r.tipo == 'confirmacionPedido' and r.despachado_ids
            and r.estado in ('hecho', 'con_errores', 'error'))
        if not candidatas:
            raise UserError(_("No hay despachos con entregas para avanzar en lo seleccionado."))
        for rec in candidatas:
            rec._preparar_entregas(confirmar=False, solo_nuevos=False)
            rec.write({'estado': 'pendiente', 'errores': False, 'pendientes': '[]'})
        self._disparar_cron()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {
                'title': _("Entregas a tienda"),
                'message': _("%s entrega(s) en la cola: se avanzan de a una en segundo plano.")
                % sum(candidatas.mapped('entregas_total')),
                'type': 'info',
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def action_aprobar(self):
        """Aplica una notificación retenida (por ejemplo un ajuste por encima del tope)."""
        for rec in self.filtered(lambda r: r.estado == 'retenida'):
            rec.with_context(wis_ajuste_aprobado=True)._aprobar_y_procesar()

    def _aprobar_y_procesar(self):
        self.write({'estado': 'pendiente', 'fase': 'pedidos', 'aprobada_por': self.env.user.id})
        from odoo.addons.integracion_wis.controllers.controllers import WebhookWIS
        payload = json.loads(self.payload or '{}')
        ctrl = WebhookWIS()
        ctrl._wis_ajuste_aprobado = True
        _request_stack.push(RequestCola(self.env(su=True)))
        try:
            ctrl._wis_preparar_evento(self.tipo, payload, self.numero_interfaz, cola=self)
            error = ctrl._wis_ejecutar_handler(self.tipo, payload)
        finally:
            _request_stack.pop()
        self._terminar([error] if error else [])


class WisPreparacionAplicada(models.Model):
    """Cada contenedor de una preparación de WIS, aplicado a un pedido. Un contenedor se aplica
    una sola vez: si WIS lo vuelve a mandar (reenvío por timeout, otra notificación) se ignora."""
    _name = 'wis.preparacion.aplicada'
    _description = 'Contenedor de WIS aplicado a un pedido'
    _order = 'id desc'

    pedido = fields.Char(required=True, index=True)
    contenedor = fields.Char(required=True, index=True, help="NumeroContenedor de WIS (o el código de barras).")
    nro_preparacion = fields.Char(index=True)
    picking_id = fields.Many2one('stock.picking', ondelete='set null', index=True)
    notificacion_id = fields.Many2one('wis.notificacion', ondelete='set null')
    despachado = fields.Boolean(index=True)

    _sql_constraints = [
        ('pedido_contenedor_uniq', 'unique(pedido, contenedor)',
         'Ese contenedor de WIS ya se aplicó a ese pedido.'),
    ]


class WisNotificacionAplicado(models.Model):
    """Lo que una notificación ya aplicó: una referencia de recepción, una línea de ajuste,
    un pedido anulado, un almacenamiento. Se graba en la misma transacción que el movimiento
    de stock, así que si éste se deshace, la marca también. Al reprocesar la notificación
    (o aprobar una retenida) lo marcado se saltea."""
    _name = 'wis.notificacion.aplicado'
    _description = 'Parte de una notificación de WIS ya aplicada'
    _order = 'id'

    notificacion_id = fields.Many2one('wis.notificacion', required=True, ondelete='cascade', index=True)
    clave = fields.Char(required=True, help="Tipo, posición en la notificación y código de lo aplicado.")

    _sql_constraints = [
        ('notificacion_clave_uniq', 'unique(notificacion_id, clave)',
         'Esa parte de la notificación ya se aplicó.'),
    ]
