import json
import re
import hmac
import hashlib
import base64
import logging
import threading
import time
from werkzeug.exceptions import HTTPException, abort

from odoo import api, http, fields, SUPERUSER_ID, _
from odoo.exceptions import UserError
from odoo.http import Response, request
from markupsafe import Markup
_logger = logging.getLogger(__name__)


class ErroresProcesados(ValueError):
    """Errores de pedidos que el handler ya registró y dejó en un estado consistente: no hay
    que deshacer nada (la cola confirma lo hecho y sigue con el siguiente)."""


class ReenvioWIS(UserError):
    """WIS volvió a informar una preparación que Odoo ya hizo en otra operación del mismo pedido:
    no hay nada que preparar y no es un error (validación, 18-11-2026: 305 avisos así)."""


class WebhookWIS(http.Controller):

    @http.route('/webhook/wis/callback', type='json', auth='public', methods=['POST'], csrf=False)
    def callback(self, **kwargs):
        signature = request.httprequest.headers.get('X-Hub-Signature')
        body = request.httprequest.get_data()
        
        # ===== LOG INMEDIATO AL LLEGAR =====
        self._log_entrada(body)

        # if not self._verify_signature(body, signature):
        #     return {'status': 401, 'detail': 'Firma inválida'}

        try:
            payload = json.loads(body)
        except Exception as e:
            response = {'status': 400, 'detail': 'JSON inválido'}
            self._log_aparte({
                'fecha': fields.Date.today(),
                'hora': time.strftime('%H:%M:%S'),
                'request': body.decode('utf-8', 'replace') if body else '',
                'respuesta': json.dumps(response, ensure_ascii=False),
                'tipo': 'desconocido',
                'estado': 'error',
            })
            self._responder_error(response)

        try:
            return self._callback_payload(payload)
        except HTTPException:
            raise
        except Exception as e:
            # Lo que no quedó registrado no puede contestarse con 200: WIS lo daría por
            # procesado y no queda nada en Odoo para reprocesar (12 webhooks perdidos así en
            # noviembre de 2026). La transacción se deshace y WIS recibe un HTTP 500.
            _logger.exception("Webhook WIS no registrado: %s", e)
            request.env.cr.rollback()
            self._responder_error({'status': 500, 'detail': f'No se registró en Odoo: {e}'})

    def _log_entrada(self, body):
        """Registro de llegada en una transacción propia: queda aunque la petición falle
        después, que es justo cuando hace falta saber qué llegó."""
        try:
            body_str = body.decode('utf-8') if body else 'BODY VACÍO'
            headers_dict = dict(request.httprequest.headers)
            debug_msg = f"""WEBHOOK RECIBIDO:
IP: {request.httprequest.remote_addr}
Método: {request.httprequest.method}
Headers: {str(headers_dict)[:500]}
Body: {body_str[:500]}"""
            vals = {
                'fecha': fields.Date.today(),
                'hora': time.strftime('%H:%M:%S'),
                'codigo_unico': self._extraer_codigo_wis(body_str),
                'request': debug_msg,
                'respuesta': 'Webhook recibido',
                'tipo': 'ENTRADA_DEBUG',
                'estado': 'exito'
            }
            self._log_aparte(vals)
        except Exception as e:
            _logger.error("Error en log inicial: %s", e)

    @staticmethod
    def _log_aparte(vals):
        """Un `wis.webhook.log` en una transacción propia, que se confirma ya: no se pierde si
        la petición se deshace después."""
        with request.env.registry.cursor() as cr:
            api.Environment(cr, SUPERUSER_ID, {})['wis.webhook.log'].create(vals)

    @staticmethod
    def _responder_error(response):
        """Corta la petición con el código HTTP de verdad. En una ruta `type='json'` Odoo
        contesta 200 a todo (también a una excepción) y WIS mira el código HTTP."""
        status = response.get('status') or 500
        abort(Response(json.dumps(response, ensure_ascii=False), status=status,
                       content_type='application/json'))

    def _callback_payload(self, payload):

        # Webhooks externos: WIS no autentica como usuario Odoo, por lo que el endpoint
        # corre con auth='public' → request.env.user es el Public User, sin permisos
        # sobre stock.* / purchase.* / loyalty.*. Escalamos a SUPERUSER para todo el
        # procesamiento del handler. Si el HMAC se valida (línea 40, hoy deshabilitada),
        # el rate-limit y la firma son el control de acceso real.
        request.update_env(user=SUPERUSER_ID)

        raw_id = payload.get('Id') or payload.get('id') or ''
        event_id = raw_id[0].lower() + raw_id[1:] if raw_id else ''
        numero_interfaz = payload.get('NumeroInterfazEjecucion') or payload.get('numeroInterfazEjecucion') or 0

        handlers = {
            'confirmacionRecepcion':           self._handle_confirmacion_recepcion,
            'confirmacionPedido':              self._handle_confirmacion_pedido,
            'confirmacionMercaderiaPreparada': self._handle_mercaderia_preparada,
            'pedidosAnulados':                 self._handle_pedidos_anulados,
            'ajustes':                         self._handle_ajustes,
            'consultaStock':                   self._handle_consulta_stock,
            'almacenamiento':                  self._handle_almacenamiento,
            'confirmacionProduccion':          self._handle_confirmacion_produccion,
            'test':                            self._handle_test,
        }

        handler = handlers.get(event_id)
        if not handler:
            _logger.warning("Tipo de evento WIS no manejado: %s", event_id)
            response = {'status': 400, 'detail': f'Evento no soportado: {event_id}'}
            self._create_log(payload, response, event_id or 'desconocido', 'error', numero_interfaz)
            return response

        # La notificación se guarda y se procesa en segundo plano (ver wis.notificacion): una
        # de 168 pedidos tarda ~20 min y el servidor corta la petición a los 10, WIS no recibe
        # respuesta y la reenvía. Un reenvío (mismo número de interfaz) no se vuelve a aplicar.
        if event_id not in ('test', 'consultaStock'):
            Notificacion = request.env['wis.notificacion'].sudo()
            notif, nueva = Notificacion._registrar(event_id, numero_interfaz, payload)
            if not nueva:
                estado = dict(Notificacion._fields['estado'].selection).get(notif.estado) if notif else 'en curso'
                response = {'status': 200, 'detail': (
                    f'La notificación {numero_interfaz} ya se había recibido ({estado}); '
                    f'no se vuelve a procesar.')}
                self._create_log(payload, response, event_id, 'exito', numero_interfaz)
                return response
            if self._wis_en_segundo_plano():
                Notificacion._disparar_cron()
                return {'status': 200, 'detail': 'Recibida; se procesa en segundo plano.'}
            # Modo directo (parámetro integracion_wis.webhook_en_segundo_plano = 0): misma
            # lógica, pedido por pedido, dentro de la petición.
            notif._procesar(time.time() + 10 ** 6)
            return {'status': 500 if notif.estado in ('con_errores', 'error') else 200,
                    'detail': notif.errores or notif.estado}

        try:
            self._wis_preparar_evento(event_id, payload, numero_interfaz)
            error = self._wis_ejecutar_handler(event_id, payload)
            response = {'status': 500, 'detail': error} if error else {'status': 200}
            self._create_log(payload, response, event_id, 'error' if error else 'exito', numero_interfaz)
            return response
        except Exception as e:
            _logger.exception("Error procesando evento WIS %s", event_id)
            response = {'status': 500, 'detail': str(e)}
            self._create_log(payload, response, event_id, 'error', numero_interfaz)
            return response

    def _wis_en_segundo_plano(self):
        valor = request.env['ir.config_parameter'].sudo().get_param(
            'integracion_wis.webhook_en_segundo_plano', '1')
        return str(valor).strip().lower() not in ('0', 'false', 'no', '')

    _HANDLERS = {
        'confirmacionRecepcion': '_handle_confirmacion_recepcion',
        'confirmacionPedido': '_handle_confirmacion_pedido',
        'confirmacionMercaderiaPreparada': '_handle_mercaderia_preparada',
        'pedidosAnulados': '_handle_pedidos_anulados',
        'ajustes': '_handle_ajustes',
        'consultaStock': '_handle_consulta_stock',
        'almacenamiento': '_handle_almacenamiento',
        'confirmacionProduccion': '_handle_confirmacion_produccion',
        'test': '_handle_test',
    }

    def _wis_preparar_evento(self, event_id, payload, numero_interfaz, cola=None):
        """Deja en el controlador el contexto del evento que usan los handlers y los logs."""
        pascal_id = event_id[0].upper() + event_id[1:] if event_id else ''
        raw_data = payload.get(event_id) or payload.get(pascal_id) or ({} if event_id else payload)
        self._wis_numero_interfaz = numero_interfaz
        self._wis_evento_actual = event_id
        self._wis_codigo_actual = self._extraer_codigo_wis(raw_data)
        self._wis_cola = cola
        self._wis_despachados = None
        self._wis_retenida = False

    def _wis_ejecutar_handler(self, event_id, payload, pedido=None):
        """Corre el handler del evento. Con `pedido`, sólo para ese pedido (la cola procesa
        de a uno). Devuelve el error como texto, o None si salió bien. No lanza."""
        pascal_id = event_id[0].upper() + event_id[1:] if event_id else ''
        raw_data = payload.get(event_id) or payload.get(pascal_id) or ({} if event_id else payload)
        data = self._normalize_keys(raw_data)
        if pedido:
            propios = [p for p in (data.get('pedidos') or []) if p.get('pedido') == pedido]
            data = dict(data, pedidos=propios or [{'pedido': pedido}])
            self._wis_codigo_actual = pedido
        try:
            getattr(self, self._HANDLERS[event_id])(data)
            return None
        except ErroresProcesados as e:
            # El handler ya dejó cada pedido consistente y el error registrado.
            return str(e)
        except Exception as e:
            _logger.warning("[WIS] %s%s: %s", event_id, f" {pedido}" if pedido else "", e)
            cola = getattr(self, '_wis_cola', None)
            if cola and not getattr(threading.current_thread(), 'testing', False):
                # La transacción puede haber quedado abortada: se descarta lo que no se confirmó
                # (cada pedido confirma lo suyo) y se sigue con el siguiente.
                request.env.cr.rollback()
                request.env.invalidate_all()
            return str(e)

    def _normalize_keys(self, obj):
        """Normaliza recursivamente claves PascalCase a camelCase en dicts/listas."""
        if isinstance(obj, dict):
            return {
                (k[0].lower() + k[1:] if k else k): self._normalize_keys(v)
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [self._normalize_keys(i) for i in obj]
        return obj

    def _verify_signature(self, body, received_signature):
        if not received_signature:
            _logger.warning("[WIS FIRMA] Header X-Hub-Signature ausente o vacío")
            return False

        secret = request.env['ir.config_parameter'].sudo().get_param('wis.webhook_secret', '')
        if not secret:
            _logger.warning("[WIS FIRMA] Parámetro wis.webhook_secret no configurado en Odoo")
            return False

        # WIS firma con HMAC-SHA512 y envía el resultado codificado en Base64
        computed = hmac.new(secret.encode('utf-8'), body, hashlib.sha512).digest()
        computed_b64 = base64.b64encode(computed).decode('utf-8')
        _logger.info("[WIS FIRMA] Body recibido (primeros 200 bytes): %s", body[:200])
        _logger.info("[WIS FIRMA] Firma esperada (Base64): %s", computed_b64)
        _logger.info("[WIS FIRMA] Firma recibida (header): %s", received_signature)
        try:
            signature_bytes = base64.b64decode(received_signature)
        except Exception:
            _logger.warning("X-Hub-Signature no es Base64 válido")
            return False

        return hmac.compare_digest(computed, signature_bytes)

    # Claves donde WIS/Odoo ponen el código identificatorio del pedido/referencia.
    _CLAVES_CODIGO_WIS = {
        'pedido', 'nropedido', 'codigounico', 'referencia', 'numeroreferencia', 'serializado',
    }
    # Regex para sacar el código de texto crudo NO-JSON (ej. el log 'ENTRADA_DEBUG' guarda el
    # request como "WEBHOOK RECIBIDO... Body: {...}", no un JSON parseable).
    _PATRON_CODIGO_WIS = re.compile(
        r'"(?:pedido|nroPedido|codigoUnico|referencia|numeroReferencia|serializado)"'
        r'\s*:\s*"([^"]+)"',
        re.IGNORECASE,
    )

    def _extraer_codigo_wis(self, *fuentes):
        """Busca el/los código(s) WMS en los payloads dados (dict/list/str-JSON/str-crudo).

        Reconoce las claves del código identificatorio del pedido/referencia (case-insensitive,
        cubre PascalCase entrante y respuestas): pedido, nroPedido, codigoUnico, referencia,
        numeroReferencia, serializado. Si el string no es JSON parseable, cae a regex sobre el
        texto crudo. Devuelve los códigos únicos separados por coma."""
        encontrados = []

        def add(val):
            val = str(val).strip()
            if val and val not in encontrados:
                encontrados.append(val)

        def walk(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if (isinstance(k, str) and k.lower() in self._CLAVES_CODIGO_WIS
                            and isinstance(v, (str, int)) and str(v).strip()):
                        add(v)
                    else:
                        walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item)

        for fuente in fuentes:
            if isinstance(fuente, str):
                try:
                    walk(json.loads(fuente))
                except Exception:
                    # No es JSON limpio -> regex sobre el texto crudo.
                    for m in self._PATRON_CODIGO_WIS.findall(fuente):
                        add(m)
            else:
                walk(fuente)
        return ', '.join(encontrados)

    def _wis_ya_aplicado(self, clave):
        """¿Esta parte de la notificación en curso ya se aplicó? (reproceso o aprobación)."""
        cola = getattr(self, '_wis_cola', None)
        if not cola:
            return False
        return bool(request.env['wis.notificacion.aplicado'].sudo().search_count(
            [('notificacion_id', '=', cola.id), ('clave', '=', clave)]))

    def _wis_marcar_aplicado(self, clave):
        """Marca una parte de la notificación como aplicada, en la misma transacción que el
        movimiento: si éste se deshace, la marca también."""
        cola = getattr(self, '_wis_cola', None)
        if cola:
            request.env['wis.notificacion.aplicado'].sudo().create(
                {'notificacion_id': cola.id, 'clave': clave})

    def _wis_saltear_aplicado(self, clave, texto):
        if not self._wis_ya_aplicado(clave):
            return False
        _logger.info("[WIS] %s: ya aplicado en esta notificación, se saltea.", texto)
        self._ilog({
            'fecha': fields.Datetime.now(), 'nivel': 'info', 'modelo': 'wis.notificacion',
            'texto': f"{texto}: ya se había aplicado en esta notificación; no se repite.",
            'picking_id': False, 'resultado': 'omitido',
        })
        return True

    def _ilog(self, vals):
        """Crea un `wms.integracion.log` inyectando `proceso` (evento WIS en curso) y
        `codigo_unico` cuando el call-site no los pasó explícitamente. Así cada log queda
        identificable por proceso + código, además del `picking_id`. El call-site puede
        sobrescribir ambos pasándolos en `vals` (p.ej. el código de una referencia puntual)."""
        vals.setdefault('proceso', getattr(self, '_wis_evento_actual', '') or '')
        vals.setdefault('codigo_unico', getattr(self, '_wis_codigo_actual', '') or '')
        return request.env['wms.integracion.log'].sudo().create(vals)

    def _create_log(self, data, respuesta, tipo, estado='exito', numero_interfaz=0):
        try:
            if isinstance(data, str):
                request_str = data
            else:
                request_str = json.dumps(data, indent=4, ensure_ascii=False)
            if isinstance(respuesta, dict):
                respuesta_str = json.dumps(respuesta, indent=4, ensure_ascii=False)
            else:
                respuesta_str = json.dumps({'message': str(respuesta)}, indent=4, ensure_ascii=False)

            # En un savepoint: si el log falla, la petición sigue viva (antes la dejaba
            # abortada y todo lo que venía después fallaba en cadena).
            with request.env.cr.savepoint():
                request.env['wis.webhook.log'].sudo().create({
                    'fecha': fields.Date.today(),
                    'hora': time.strftime('%H:%M:%S'),
                    'numero_interfaz_ejecucion': numero_interfaz or 0,
                    'codigo_unico': self._extraer_codigo_wis(data, respuesta),
                    'request': request_str,
                    'respuesta': respuesta_str,
                    'tipo': tipo,
                    'estado': estado
                })
        except Exception as e:
            _logger.exception("Error guardando log de webhook WIS: %s", str(e))

    def _handle_confirmacion_recepcion(self, data):
        """Spec sección 1: valida picking de recepción con cantidades reales de WIS.

        Mapeo principal por IdLineaSistemaExterno = 'odoo__stock.move__ID'.
        Fallback por codigo_unico del producto (orden ascendente de ID si hay múltiples
        moves del mismo producto). Se ignoran líneas con Identificador='(AUTO)' que son
        marcadores de lote automático sin cantidad real.
        """

        from datetime import datetime

        referencias = data.get('referencias', [])
        if not referencias:
            raise ValueError("El payload no contiene referencias.")

        fecha_ingreso_raw = data.get('fechaIngreso', '') or data.get('fechaCierre', '')
        fecha_ingreso = fields.Datetime.now()
        if fecha_ingreso_raw:
            for fmt in ('%d/%m/%Y %H:%M', '%d/%m/%Y'):
                try:
                    fecha_ingreso = datetime.strptime(fecha_ingreso_raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                _logger.warning("No se pudo parsear fechaIngreso '%s', usando now()", fecha_ingreso_raw)

        errores = []

        for indice_ref, ref in enumerate(referencias):
            numero_referencia = ref.get('numeroReferencia')
            tipo_referencia   = ref.get('tipoReferencia', '')
            memo              = ref.get('memo', '')
            detalles          = ref.get('detalles', [])

            detalles_raiz = data.get('detalles', [])
            mapa_raiz = {}
            for d in detalles_raiz:
                cod = d.get('producto', '')
                cant = d.get('cantidadRecibida', 0)
                if cod:
                    mapa_raiz[cod] = cant

            if not numero_referencia:
                errores.append("Una referencia no tiene 'numeroReferencia'.")
                continue

            if not detalles:
                errores.append(
                    f"Referencia '{numero_referencia}' no tiene detalles de productos."
                )
                continue

            clave_aplicado = f"recepcion:{indice_ref}:{numero_referencia}"
            if self._wis_saltear_aplicado(clave_aplicado, f"confirmacionRecepcion {numero_referencia}"):
                continue

            self._wis_reconocer_envio(numero_referencia)
            pickings_todos = request.env['stock.picking'].sudo().search(
                [('codigo_unico', '=', numero_referencia)]
            )
            pickings_activos = pickings_todos.filtered(
                lambda p: p.wms_estado not in ('sin_enviar', 'no_integrado') and p.state not in ('done', 'cancel')
            )

            # Fallback por name (spec 1.4 paso 1): si no se encontró por codigo_unico,
            # se busca por name para soportar referencias enviadas con el nombre del picking.
            if len(pickings_activos) == 0:
                pickings_por_name = request.env['stock.picking'].sudo().search(
                    [('name', '=', numero_referencia)]
                )
                pickings_activos = pickings_por_name.filtered(
                    lambda p: p.state not in ('done', 'cancel')
                )

            if len(pickings_activos) == 0:
                _logger.warning(
                    "[WIS] confirmacionRecepcion | Sin pickings activos con codigo_unico/name='%s'. "
                    "Pickings totales encontrados: %s",
                    numero_referencia,
                    pickings_todos.mapped('name'),
                )
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'warning',
                    'modelo': 'stock.picking',
                    'texto': f"confirmacionRecepcion: sin pickings activos para referencia '{numero_referencia}'.",
                    'picking_id': False,
                    'resultado': 'error',
                    'detalle': f"Pickings totales: {pickings_todos.mapped('name')}",
                })
                errores.append(
                    f"Sin pickings activos para referencia '{numero_referencia}' (tipo: {tipo_referencia})."
                )
                continue

            if len(pickings_activos) > 1:
                nombres = ', '.join(pickings_activos.mapped('name'))
                _logger.error(
                    "[WIS] confirmacionRecepcion | Múltiples pickings activos con codigo_unico='%s': %s",
                    numero_referencia, nombres,
                )
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'error',
                    'modelo': 'stock.picking',
                    'texto': (
                        f"confirmacionRecepcion: múltiples pickings activos para '{numero_referencia}'. "
                        f"Intervención manual requerida."
                    ),
                    'picking_id': False,
                    'resultado': 'error',
                    'detalle': f"Pickings en conflicto: {nombres}",
                })
                errores.append(
                    f"Múltiples pickings activos para '{numero_referencia}': {nombres}. "
                    f"Intervención manual requerida."
                )
                continue

            picking = pickings_activos



            try:
                mapa_cantidades = {}
                mapa_por_codigo = {}
                for detalle in detalles:
                    id_linea       = detalle.get('idLineaSistemaExterno', '')
                    cod_producto   = detalle.get('producto', '')
                    cant_consumida = detalle.get('cantidadConsumida', 0)
                    identificador  = (detalle.get('identificador') or '').strip()

                    # Spec 1.3: ignorar líneas '(AUTO)' — son marcadores de lote sin
                    # cantidad real. Cualquier línea con CantidadConsumida<=0 también
                    # se omite (la cantidad real viene en otra línea del mismo move).
                    if identificador == '(AUTO)' or cant_consumida <= 0:
                        continue

                    # Spec 1.4: extraer ID del move desde idLineaSistemaExterno
                    # con split por '__' tomando el último elemento.
                    move_id = None
                    if id_linea:
                        ultimo = id_linea.split('__')[-1]
                        try:
                            move_id = int(ultimo)
                        except (ValueError, TypeError):
                            move_id = None

                    if move_id:
                        mapa_cantidades[move_id] = mapa_cantidades.get(move_id, 0) + cant_consumida
                    if cod_producto:
                        # Por producto se acumulan cantidades para soportar múltiples
                        # líneas WIS del mismo producto sobre un mismo move.
                        mapa_por_codigo[cod_producto] = mapa_por_codigo.get(cod_producto, 0) + cant_consumida

                es_parcial = False

                # Spec 1.4: si hay más de un move con el mismo producto, procesar en
                # orden ascendente de ID para que el mapeo por producto consuma primero
                # los moves más antiguos.
                moves_sorted = picking.move_ids.sorted('id')
                cantidades_por_cod_restante = dict(mapa_por_codigo)

                for move in moves_sorted:
                    cant_recibida = mapa_cantidades.get(move.id)

                    if cant_recibida is None:
                        # Fallback por codigo_unico del producto
                        for cod_buscar in [
                            move.product_id.codigo_unico,
                            move.product_id.default_code,
                            f"PRD-{move.product_id.id}",
                        ]:
                            if cod_buscar and cantidades_por_cod_restante.get(cod_buscar, 0) > 0:
                                # Consume hasta lo que pide el move o lo disponible
                                disponible = cantidades_por_cod_restante[cod_buscar]
                                cant_recibida = min(disponible, move.product_uom_qty)
                                cantidades_por_cod_restante[cod_buscar] = disponible - cant_recibida
                                break
                            if cod_buscar and cod_buscar in mapa_raiz:
                                cant_recibida = mapa_raiz[cod_buscar]
                                break

                    if cant_recibida is None:
                        _logger.warning(
                            "Producto '%s' (id=%s, codigo_unico=%s, default_code=%s) "
                            "no encontrado en detalles WMS para picking %s. qty_done=0.",
                            move.product_id.name,
                            move.product_id.id,
                            move.product_id.codigo_unico,
                            move.product_id.default_code,
                            picking.name,
                        )
                        cant_recibida = 0
                        es_parcial = True

                    if cant_recibida < move.product_uom_qty:
                        es_parcial = True
                        _logger.info(
                            "Recepción parcial - Producto %s: solicitado=%s recibido=%s",
                            move.product_id.name, move.product_uom_qty, cant_recibida,
                        )

                    cant_restante = cant_recibida
                    for move_line in move.move_line_ids:
                        capacidad_linea = move.product_uom_qty
                        if cant_restante <= 0:
                            move_line.sudo().quantity = 0
                        elif cant_restante >= capacidad_linea:
                            move_line.sudo().quantity = capacidad_linea
                            cant_restante -= capacidad_linea
                        else:
                            move_line.sudo().quantity = cant_restante
                            cant_restante = 0



                # Punto 2: marcar origen y campos WIS (location/panel si vienen en payload).
                picking_wis_vals = {'wms_origen': 'recepcion'}
                wis_loc = data.get('locationID') or data.get('LocationID') or data.get('location_id')
                wis_panel = data.get('panelID') or data.get('PanelID') or data.get('panel_id')
                if wis_loc:
                    picking_wis_vals['wis_location_id'] = str(wis_loc)
                if wis_panel:
                    picking_wis_vals['wis_panel_id'] = str(wis_panel)
                picking.with_context(skip_wms_integration=True).sudo().write(picking_wis_vals)

                # Punto 4: autocompletar document_type para que la validación no falle por CFE vacío.
                picking.sudo()._wis_complete_document_type()

                if picking.state == 'assigned':
                    res = picking.with_context(
                        skip_wms_integration=True,
                    ).sudo().button_validate()

                    if isinstance(res, dict) and res.get('res_model') == 'stock.backorder.confirmation':
                        backorder_wiz = (
                            request.env['stock.backorder.confirmation']
                            .with_context(**res.get('context', {}))
                            .sudo()
                            .create({})
                        )
                        if es_parcial:
                            backorder_wiz.process()
                            _logger.info(
                                "Backorder creado para picking %s con remanente.",
                                picking.name
                            )
                        else:
                            backorder_wiz.process_cancel_backorder()

                lineas_html = ""
                for move in picking.move_ids:
                    cant_recibida = mapa_cantidades.get(move.id)
                    if cant_recibida is None:
                        for cod_buscar in [
                            move.product_id.codigo_unico,
                            move.product_id.default_code,
                            f"PRD-{move.product_id.id}", 
                            
                            ]:
                            if cod_buscar and cod_buscar in mapa_por_codigo:
                                cant_recibida = mapa_por_codigo[cod_buscar]
                                break
                            if cod_buscar and cod_buscar in mapa_raiz:
                                cant_recibida = mapa_raiz[cod_buscar]
                                break

                    if cant_recibida is None:
                        _logger.warning(
                            "Producto '%s' (id=%s, codigo_unico=%s, default_code=%s) "
                            "no encontrado en detalles WMS para picking %s. qty_done=0.",
                            move.product_id.name,
                            move.product_id.id,
                            move.product_id.codigo_unico,
                            move.product_id.default_code,
                            picking.name,
                        )
                        cant_recibida = 0
                        es_parcial = True

                    solicitado = move.product_uom_qty
                    lineas_html += (
                        f"<tr>"
                        f"<td style='padding:4px 8px;'>{move.product_id.display_name}</td>"
                        f"<td style='padding:4px 8px; text-align:left;'>{solicitado} {move.product_uom.name}</td>"
                        f"<td style='padding:4px 8px; text-align:left;'>{cant_recibida} {move.product_uom.name}</td>"
                        f"</tr>"
                    )

                picking.sudo().message_post(
                    body=Markup(
                        f"<b>{'Recepción parcial' if es_parcial else 'Recepción total'} "
                        f"confirmada por WMS</b><br/>"
                        f"Referencia WMS: <b>{numero_referencia}</b> (tipo: {tipo_referencia})<br/>"
                        f"Fecha ingreso: {fecha_ingreso}<br/>"
                        f"{'<b>Se generó backorder con el remanente.</b><br/>' if es_parcial else ''}"
                        f"<br/>"
                        f"<table style='border-collapse:collapse; width:100%;'>"
                        f"<thead><tr style='background:#f0f0f0;'>"
                        f"<th style='text-align:left; padding:4px 8px;'>Producto</th>"
                        f"<th style='text-align:left; padding:4px 8px;'>Solicitado</th>"
                        f"<th style='text-align:left; padding:4px 8px;'>Recibido</th>"
                        f"</tr></thead>"
                        f"<tbody>{lineas_html}</tbody>"
                        f"</table>"
                    ),
                    subtype_xmlid='mail.mt_note',
                )

                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'info',
                    'modelo': 'stock.picking',
                    'texto': (
                        f"confirmacionRecepcion: picking {picking.name} validado "
                        f"({'parcial con backorder' if es_parcial else 'total'})."
                    ),
                    'picking_id': picking.id,
                    'resultado': 'exito',
                    'detalle': (
                        f"Ref WMS: {numero_referencia} | "
                        f"Tipo: {tipo_referencia} | "
                        f"Fecha: {fecha_ingreso}"
                    ),
                    'payload_webhook': json.dumps(ref, ensure_ascii=False, indent=2),
                })
                self._wis_marcar_aplicado(clave_aplicado)

            except Exception as e:
                _logger.exception(
                    "Error procesando recepción '%s': %s", numero_referencia, e
                )
                errores.append(f"Error en referencia '{numero_referencia}': {str(e)}")

        if errores:
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': (
                    f"confirmacionRecepcion: {len(errores)} error(s) "
                    f"de {len(referencias)} referencia(s)."
                ),
                'picking_id': False,
                'resultado': 'error',
                'detalle': ' | '.join(errores),
            })
            raise ValueError(
                f"Se procesaron {len(referencias) - len(errores)}/{len(referencias)} referencias. "
                f"Errores: {' | '.join(errores)}"
            )

    def _wis_reconocer_envio(self, codigo):
        """Una notificación de WIS sobre `codigo` prueba que WIS lo tiene: si Odoo todavía lo
        tenía en la cola (timeout sin confirmar, o se rindió y lo dejó «sin enviar»), se da por
        enviado antes de procesar. Sin esto la notificación no encontraba el picking y la cola
        lo volvía a mandar. Ver `wis.picking.cola._confirmar_por_notificacion`."""
        if not codigo:
            return
        pickings = request.env['stock.picking'].sudo().search([
            ('codigo_unico', '=', codigo), ('wms_estado', 'in', ('en_cola', 'sin_enviar')),
        ])
        if pickings:
            request.env['wis.picking.cola'].sudo()._confirmar_por_notificacion(
                pickings, getattr(self, '_wis_evento_actual', '') or 'notificación de WIS')

    @staticmethod
    def _wis_contenedores_del_pedido(contenedores, pedido):
        """Los contenedores del webhook que son de `pedido`, cada uno sólo con sus detalles.

        WIS manda UNA lista de contenedores para todos los pedidos del envío, y cada detalle
        dice de qué pedido es. Sin este filtro cada pedido sumaba lo de todos y se quedaba con
        el primer contenedor (support, 12-10-2026: 5 pedidos en el paquete de uno solo).
        Un detalle sin `pedido` es el formato de un solo pedido por webhook: se conserva.
        Un contenedor sin detalles no se puede atribuir y se conserva, como antes.
        No modifica el payload.
        """
        propios = []
        for contenedor in contenedores or []:
            detalles = contenedor.get('detalles') or []
            if not detalles:
                propios.append(contenedor)
                continue
            del_pedido = [d for d in detalles if not d.get('pedido') or d.get('pedido') == pedido]
            if del_pedido:
                propios.append(dict(contenedor, detalles=del_pedido))
        return propios

    def _wis_paquete_para_contenedor(self, contenedor, nombre_alternativo, destino):
        """El `stock.quant.package` del contenedor, para dejar mercadería en `destino`.

        El nombre es el CodigoBarras (o el NumeroContenedor). Se reusa un paquete con ese
        nombre sólo si no tiene stock fuera de `destino`: WIS reusa los códigos de sus
        contenedores físicos, y meter mercadería nueva en un paquete que sigue con stock en
        otra ubicación es justo lo que el core rechaza («same package … into two location»).
        Si no hay uno libre se crea otro con el mismo nombre.
        """
        codigo_barras = contenedor.get('codigoBarras', '') or ''
        nro_contenedor = contenedor.get('numeroContenedor', '')
        id_externo = contenedor.get('idExternoContenedor', '')
        nombre = codigo_barras or (str(nro_contenedor) if nro_contenedor else nombre_alternativo)
        Package = request.env['stock.quant.package'].sudo()
        for paquete in Package.search([('name', '=', nombre)], order='id desc'):
            ajeno = paquete.quant_ids.filtered(
                lambda q: q.quantity > 0 and not q.location_id._child_of(destino))
            if ajeno:
                continue
            if id_externo and not paquete.wis_id_externo:
                paquete.write({'wis_id_externo': str(id_externo)})
            return paquete
        return Package.create({
            'name': nombre,
            'wis_id_externo': str(id_externo) if id_externo else False,
        })

    # ------------------------------------------------------------------
    # Preparaciones: contenedores aplicados una sola vez, validación y receptor
    # ------------------------------------------------------------------
    @staticmethod
    def _wis_clave_contenedor(contenedor):
        return str(contenedor.get('numeroContenedor') or contenedor.get('codigoBarras')
                   or contenedor.get('idExternoContenedor') or '')

    @staticmethod
    def _wis_nro_preparacion(contenedores):
        nros = sorted({str(c.get('preparacion')) for c in contenedores or [] if c.get('preparacion')})
        return ', '.join(nros)

    def _wis_pedidos_con_cajas(self, pedidos, contenedores):
        """Los pedidos de la lista más los que sólo aparecen en las cajas (642399, 20-10-2026:
        WIS mandó cajas de dos pedidos que no estaban en la lista y Odoo los ignoraba). Si la
        cola está procesando un pedido puntual, sólo ese."""
        if getattr(self, '_wis_cola', None):
            return pedidos
        nombres = [p.get('pedido') for p in pedidos]
        extra = []
        for c in contenedores or []:
            for d in c.get('detalles') or []:
                cod = d.get('pedido')
                if cod and cod not in nombres:
                    nombres.append(cod)
                    extra.append({'pedido': cod})
        if extra:
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'warning',
                'modelo': 'stock.picking',
                'texto': ("La notificación trae cajas de pedidos que no están en su lista de "
                          "pedidos; se procesan igual."),
                'picking_id': False,
                'resultado': 'exito',
                'detalle': ', '.join(e['pedido'] for e in extra),
            })
        return list(pedidos) + extra

    def _wis_sin_aplicar(self, pedido, contenedores):
        claves = [self._wis_clave_contenedor(c) for c in contenedores]
        aplicadas = set(request.env['wis.preparacion.aplicada'].sudo().search([
            ('pedido', '=', pedido), ('contenedor', 'in', [k for k in claves if k])]).mapped('contenedor'))
        return [c for c, k in zip(contenedores, claves) if not k or k not in aplicadas]

    def _wis_registrar_aplicados(self, pedido, contenedores, picking):
        Aplicada = request.env['wis.preparacion.aplicada'].sudo()
        cola = getattr(self, '_wis_cola', None)
        for c in contenedores:
            clave = self._wis_clave_contenedor(c)
            if not clave or Aplicada.search_count([('pedido', '=', pedido), ('contenedor', '=', clave)]):
                continue
            Aplicada.create({
                'pedido': pedido, 'contenedor': clave,
                'nro_preparacion': str(c.get('preparacion') or ''),
                'picking_id': picking.id,
                'notificacion_id': cola.id if cola else False,
            })

    def _wis_saldo_mal_marcado(self, pedido, cajas):
        """El saldo abierto del pedido que figura «preparado» o «despachado» sin que WIS lo haya
        preparado, y tiene pendiente algo de lo que traen `cajas`. Se vuelve a «enviado» y es el
        que recibe la preparación. None si no hay.

        La búsqueda del saldo sólo mira los «enviado»: un saldo marcado de más no se encontraba
        y la preparación caía en una operación hecha («está en estado 'done', no puede recibir
        actualizaciones»). Producción, camión 23760 (01-12-2026): W-P-50207, saldo
        181-A-962791 «despachado» y sin validar desde el 27-10.

        Sólo si ninguna caja quedó registrada en ese saldo: si WIS ya le cargó algo, cargar otra
        caja encima repetiría cantidades.
        """
        productos = {d.get('producto') for c in cajas or [] for d in c.get('detalles') or []
                     if d.get('producto')}
        if not productos:
            return None
        Picking = request.env['stock.picking'].sudo()
        registrados = request.env['wis.preparacion.aplicada'].sudo().search(
            [('pedido', '=', pedido)]).picking_id
        for saldo in Picking.search([
            ('codigo_unico', '=', pedido),
            ('state', 'not in', ('done', 'cancel')),
            ('wms_estado', 'in', ('preparado', 'despachado')),
            ('picking_type_id.metodo_preparacion_wis', '=', True),
        ], order='id'):
            if saldo in registrados:
                continue
            pendientes = saldo.move_ids.filtered(
                lambda m: m.state not in ('done', 'cancel') and m.product_id.codigo_unico in productos)
            if not pendientes:
                continue
            anterior = saldo.wms_estado
            saldo.with_context(skip_wms_integration=True).write({'wms_estado': 'enviado'})
            self._ilog({
                'fecha': fields.Datetime.now(), 'nivel': 'warning', 'modelo': 'stock.picking',
                'texto': (f"{pedido}: el saldo {saldo.name} figuraba «{anterior}» sin estar hecho ni "
                          f"tener cajas de WIS; vuelve a «enviado» y recibe la preparación."),
                'picking_id': saldo.id, 'resultado': 'exito',
            })
            return saldo
        return None

    def _wis_registrar_cajas_de_reenvio(self, pedido, cajas):
        """Registra las `cajas` de una preparación que era un reenvío (todo lo que traen ya estaba
        hecho en el pedido) en la última operación hecha del pedido que tiene esos productos.

        Sin el registro, el despacho de esas cajas no encontraba ninguna operación y fallaba con
        «No hay ninguna operación preparada … con los contenedores de este despacho»: producción,
        camión 23760 (01-12-2026), 15 pedidos con la unidad ya hecha en octubre. Si esa operación
        ya estaba despachada, las cajas quedan despachadas: el despacho es un reenvío también.
        """
        if not cajas:
            return
        productos = {d.get('producto') for c in cajas for d in c.get('detalles') or []
                     if d.get('producto')}
        hechas = request.env['stock.picking'].sudo().search([
            ('codigo_unico', '=', pedido), ('state', '=', 'done'),
            ('wms_estado', 'not in', ('sin_enviar', 'no_integrado')),
        ], order='id desc')
        operacion = hechas.filtered(lambda p: any(
            m.state == 'done' and m.product_id.codigo_unico in productos for m in p.move_ids))[:1]
        if not operacion:
            return
        self._wis_registrar_aplicados(pedido, cajas, operacion)
        if operacion.wms_estado == 'despachado':
            claves = [self._wis_clave_contenedor(c) for c in cajas]
            request.env['wis.preparacion.aplicada'].sudo().search([
                ('pedido', '=', pedido), ('contenedor', 'in', claves), ('picking_id', '=', operacion.id),
                ('despachado', '=', False)]).write({'despachado': True})

    def _wis_compensar_salida_ya_entregada(self, picking):
        """Saca del paquete lo que `picking` dejó en su destino cuando la entrega siguiente ya
        estaba hecha, hasta cubrir el negativo suelto de ese producto en esa ubicación.

        Pasa cuando WIS prepara mercadería cuya entrega a la tienda Odoo ya había validado antes
        (despachos sin preparar, reenvíos de camiones perdidos): la entrega dejó la salida en
        negativo sin paquete y la preparación la repone dentro de la caja de WIS. El total es el
        mismo, pero como positivo con paquete y negativo sin paquete no se compensan, y ninguna
        entrega va a sacar esa caja. Producción, camión 23760 (01-12-2026): 149 unidades en 47
        cajas de las salidas de POLO. Sólo mueve quants dentro de la misma ubicación: no cambia
        el stock ni la valuación.
        """
        Quant = request.env['stock.quant'].sudo()
        compensado = []
        for ml in picking.move_line_ids.filtered(lambda l: l.state == 'done' and l.result_package_id):
            destinos = ml.move_id.move_dest_ids
            if not destinos or destinos.filtered(lambda d: d.state not in ('done', 'cancel')):
                continue
            dominio = [('product_id', '=', ml.product_id.id), ('location_id', '=', ml.location_dest_id.id),
                       ('lot_id', '=', ml.lot_id.id or False)]
            negativo = -sum(Quant.search(dominio + [('package_id', '=', False),
                                                    ('quantity', '<', 0)]).mapped('quantity'))
            en_caja = sum(Quant.search(dominio + [('package_id', '=', ml.result_package_id.id),
                                                  ('quantity', '>', 0)]).mapped('quantity'))
            cantidad = min(ml.quantity, negativo, en_caja)
            if cantidad <= 0:
                continue
            Quant._update_available_quantity(ml.product_id, ml.location_dest_id, -cantidad,
                                             lot_id=ml.lot_id or None, package_id=ml.result_package_id)
            Quant._update_available_quantity(ml.product_id, ml.location_dest_id, cantidad,
                                             lot_id=ml.lot_id or None)
            compensado.append(f"{ml.product_id.codigo_unico or ml.product_id.display_name}: "
                              f"{cantidad:g} de {ml.result_package_id.name}")
        if compensado:
            self._ilog({
                'fecha': fields.Datetime.now(), 'nivel': 'info', 'modelo': 'stock.picking',
                'texto': (f"{picking.name}: la entrega a la tienda ya estaba hecha; lo preparado se "
                          f"saca de la caja para compensar el negativo de {picking.location_dest_id.display_name}."),
                'picking_id': picking.id, 'resultado': 'exito', 'detalle': ' | '.join(compensado),
            })
        return compensado

    def _wis_control_receptor(self, picking):
        """El e-Remito exige el receptor. Con «Es receptor» desmarcado Uruware lo rechaza
        («omite encabezado y/o receptor»): se avisa antes de emitir, con lo que hay que corregir.
        Producción, 21-10-2026: 23 pedidos de Sucursal Portones."""
        if (not getattr(picking, 'uses_cfe', False) or getattr(picking, 'cfe_emitido', False)
                or getattr(picking, 'wis_skip_eremito', False) or not picking.partner_id):
            return None
        try:
            es_receptor = picking.get_es_receptor()
        except Exception:
            return None
        if es_receptor:
            return None
        return _("El contacto %s tiene desmarcado «Es receptor» y el e-Remito lo exige (Uruware lo "
                 "rechaza con «omite encabezado y/o receptor»). Marcar «Es receptor» en el contacto "
                 "y usar «Reprocesar WIS» en la operación.") % picking.partner_id.display_name

    def _wis_validar_preparado(self, picking, es_parcial):
        """Valida una operación con las cantidades que informó WIS. Devuelve el motivo si no
        quedó «Hecha», o None.

        - `skip_sms`: las preparaciones son de tipo salida y la compañía pide confirmar el
          envío de SMS; con un contacto con teléfono (los clientes mayoristas) «Validar»
          devolvía ese asistente, no validaba nada y el log decía éxito (MAY/00011-00018).
        - Cualquier otro asistente, o una operación que no quedó «Hecha», es un error.
        """
        picking.invalidate_recordset()
        if picking.state == 'done':
            return None
        error = self._wis_control_receptor(picking)
        if error:
            return error
        # Líneas en 0 que dejaron versiones anteriores (reserva repartida en dos paquetes): las
        # que acompañan a otra con cantidad se quitan, y los productos que quedaron enteros en 0
        # pasan al saldo. Una línea en 0 bloquea el e-Remito.
        for move in picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')):
            en_cero = move.move_line_ids.filtered(lambda ml: ml.quantity <= 0)
            if en_cero and en_cero != move.move_line_ids:
                en_cero.unlink()
        if self._wis_separar_ceros_a_backorder(picking):
            es_parcial = True
        picking.invalidate_recordset()
        if picking.state != 'assigned':
            return _("La operación %(op)s quedó en estado «%(st)s» con lo informado por WIS; no hay "
                     "cantidades para validar.", op=picking.name, st=picking.state)
        try:
            res = picking.with_context(skip_wms_integration=True, skip_sms=True).button_validate()
            if isinstance(res, dict):
                if res.get('res_model') == 'stock.backorder.confirmation':
                    wiz = (request.env['stock.backorder.confirmation']
                           .with_context(**res.get('context', {})).sudo().create({}))
                    if es_parcial:
                        wiz.with_context(skip_sms=True).process()
                    else:
                        wiz.with_context(skip_sms=True).process_cancel_backorder()
                else:
                    return _("Odoo pidió confirmar «%s» y la operación no se validó.") % (
                        res.get('name') or res.get('res_model'))
            if es_parcial:
                self._wis_unificar_saldos(picking)
        except Exception as e:
            return str(e)
        picking.invalidate_recordset()
        if picking.state != 'done':
            return _("La operación %(op)s quedó en estado «%(st)s» después de validar.",
                     op=picking.name, st=picking.state)
        return None

    def _wis_unificar_saldos(self, picking):
        """Deja UN solo saldo pendiente por pedido.

        Una preparación parcial con productos en 0 generaba dos backorders con el mismo
        código: el de las líneas en 0 (`_wis_separar_ceros_a_backorder`) y el del remanente
        de las que se prepararon a medias (el wizard de backorder). La próxima preparación de
        WIS sólo encontraba el primero y el remanente quedaba colgado. Se pasan los movimientos
        al saldo más viejo y se borra el que queda vacío.
        """
        saldos = request.env['stock.picking'].sudo().search([
            ('backorder_id', '=', picking.id),
            ('state', 'not in', ('done', 'cancel')),
        ], order='id')
        if len(saldos) < 2:
            return saldos
        principal, sobrantes = saldos[0], saldos[1:]
        sin_wis = {'skip_wms_integration': True}
        sobrantes.move_ids.with_context(**sin_wis).write({'picking_id': principal.id})
        sobrantes.move_line_ids.with_context(**sin_wis).write({'picking_id': principal.id})
        _logger.info(
            "[WIS] preparada | saldo de %s unificado en %s (se borran %s vacíos).",
            picking.name, principal.name, ', '.join(sobrantes.mapped('name')))
        sobrantes.with_context(**sin_wis).unlink()
        return principal

    def _wis_unificar_saldos_del_pedido(self, pedido):
        """Deja UN solo saldo pendiente («enviado») por pedido, aunque vengan de operaciones
        distintas.

        `_wis_unificar_saldos` junta los saldos de UNA operación. Cuando se valida una operación
        vieja del pedido, su saldo queda al lado del que ya existía, y la preparación siguiente
        toma el primero por id: si el producto estaba pendiente en el otro, lo daba por reenvío.
        Validación, 20-11-2026: W-P-55947, 55982, 55989 y 56592, cajas que no entraron porque
        su producto estaba en el segundo saldo (POLO/PICK/25153, 25146, 25160, 25159).

        Se juntan en el más viejo sólo los del mismo tipo de operación y las mismas ubicaciones.
        """
        Picking = request.env['stock.picking'].sudo()
        saldos = Picking.search([
            ('codigo_unico', '=', pedido),
            ('state', 'not in', ('done', 'cancel')),
            ('wms_estado', '=', 'enviado'),
            ('picking_type_id.metodo_preparacion_wis', '=', True),
        ], order='id')
        grupos = {}
        for saldo in saldos:
            clave = (saldo.picking_type_id.id, saldo.location_id.id, saldo.location_dest_id.id)
            grupos.setdefault(clave, Picking)
            grupos[clave] |= saldo
        sin_wis = {'skip_wms_integration': True}
        for grupo in grupos.values():
            if len(grupo) < 2:
                continue
            principal, sobrantes = grupo[0], grupo[1:]
            sobrantes.move_ids.with_context(**sin_wis).write({'picking_id': principal.id})
            sobrantes.move_line_ids.with_context(**sin_wis).write({'picking_id': principal.id})
            nombres = ', '.join(sobrantes.mapped('name'))
            sobrantes.with_context(**sin_wis).unlink()
            self._ilog({
                'fecha': fields.Datetime.now(), 'nivel': 'info', 'modelo': 'stock.picking',
                'texto': (f"{pedido}: los saldos pendientes {nombres} se juntaron en "
                          f"{principal.name}; queda uno solo por pedido."),
                'picking_id': principal.id, 'resultado': 'exito',
            })

    def _wis_destrabar_pedido(self, pedido):
        """Valida las operaciones del pedido que WIS ya preparó (o despachó) y quedaron sin validar,
        y junta sus saldos. Devuelve la lista de motivos de las que siguen sin validarse.

        Son operaciones con las cantidades de WIS cargadas que no pasaron a «Hecho» por un error
        de ese momento (e-Remito rechazado, un deadlock) y nadie volvió a intentar: no tenían
        cajas registradas, así que ningún reproceso las encontraba. Mientras siguen abiertas, la
        caja que completa el pedido no tiene dónde entrar —no hay saldo «enviado»— y se tomaba
        por reenvío. Validación, 20-11-2026: 7 pedidos (W-P-41686, 41773, 41776, 41921, 49594,
        50318, 56226) con operaciones así desde octubre.

        Validar emite el e-Remito con la fecha del día. Si la operación ya estaba despachada en
        WIS, además avanza la entrega a la tienda.

        🔴 Apagado por defecto: sólo valida con el parámetro de sistema
        `integracion_wis.validar_operaciones_trabadas` = `1`. En producción hay 244 operaciones
        así (20-11-2026) y validarlas emite e-Remitos con fecha de hoy de mercadería que salió en
        octubre: lo decide Forum. Además, en validación casi todas fallan porque su paquete tiene
        hoy mercadería en otra ubicación (WIS reusa los códigos de caja); sin el interruptor eso
        se reintentaba y se logueaba como error en cada notificación del pedido. Juntar los
        saldos repetidos no depende del interruptor.
        """
        Picking = request.env['stock.picking'].sudo()
        activo = request.env['ir.config_parameter'].sudo().get_param(
            'integracion_wis.validar_operaciones_trabadas', '0') in ('1', 'True', 'true')
        if not activo:
            self._wis_unificar_saldos_del_pedido(pedido)
            return []
        trabadas = Picking.search([
            ('codigo_unico', '=', pedido),
            ('state', 'not in', ('done', 'cancel', 'draft')),
            ('wms_estado', 'in', ('preparado', 'despachado')),
            ('picking_type_id.metodo_preparacion_wis', '=', True),
        ], order='id').filtered(lambda p: any(ml.quantity > 0 for ml in p.move_line_ids))
        motivos = []
        for op in trabadas:
            motivo = self._wis_validar_preparado(op, op._wis_es_parcial())
            if not motivo and op.wms_estado == 'despachado':
                motivo = self._wis_avanzar_cadena(op)
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error' if motivo else 'info',
                'modelo': 'stock.picking',
                'texto': (f"{pedido}: {op.name} estaba preparada por WIS y sin validar; " + (
                    "sigue sin poder validarse." if motivo else "se validó con lo que tenía cargado.")),
                'picking_id': op.id,
                'resultado': 'error' if motivo else 'exito',
                'detalle': motivo or False,
            })
            if motivo:
                motivos.append(f"{op.name}: {motivo}")
        self._wis_unificar_saldos_del_pedido(pedido)
        return motivos

    def _wis_tope_de_cajas_ya_cargadas(self, picking, contenedores):
        """{producto: cantidad máxima a aplicar} para los productos de las cajas que YA están
        cargadas en otra operación del pedido (su paquete figura en ella), o {} si no hay.

        Una caja cargada puede volver en un despacho con productos que esa operación no tomó
        (validación, 20-11-2026: W-P-55947, la caja 40214816 se cargó con 1 de sus 8 productos).
        De ella se aplica sólo lo que falta registrar del pedido: lo informado por WIS en sus
        preparaciones, menos lo hecho y lo cargado en otras operaciones. Si no, los productos
        que ya estaban hechos entraban de nuevo como excedente.

        Una caja que nunca se cargó se aplica entera: su paquete no está en ninguna operación.
        Con eso no hace falta que la preparación de ESA caja esté guardada; las de antes de que
        se guardaran las notificaciones no lo están (W-P-41686: lo informado no cubre lo hecho).
        """
        pedido = picking.codigo_unico
        if not pedido or not contenedores:
            return {}
        nombres = {c.get('codigoBarras') or str(c.get('numeroContenedor') or '') for c in contenedores}
        nombres.discard('')
        if not nombres:
            return {}
        cargadas = set(request.env['stock.move.line'].sudo().search([
            ('picking_id.codigo_unico', '=', pedido),
            ('picking_id', '!=', picking.id),
            ('picking_id.picking_type_id.metodo_preparacion_wis', '=', True),
            ('picking_id.state', '!=', 'cancel'),
            ('result_package_id.name', 'in', list(nombres)),
            ('quantity', '>', 0),
        ]).mapped('result_package_id.name'))
        if not cargadas:
            return {}
        falta = {}
        for contenido in self._wis_informado_en_preparaciones(pedido).values():
            for cod, cant in contenido.items():
                falta[cod] = falta.get(cod, 0) + cant
        ops = request.env['stock.picking'].sudo().search([
            ('codigo_unico', '=', pedido), ('id', '!=', picking.id), ('state', '!=', 'cancel'),
            ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))])
        for move in ops.move_ids.filtered(lambda m: m.state != 'cancel'):
            cod = move.product_id.codigo_unico
            if cod in falta and (move.state == 'done' or move.picked):
                falta[cod] -= move.quantity
        nuevas, de_cargadas = {}, {}
        for caja in contenedores:
            nombre = caja.get('codigoBarras') or str(caja.get('numeroContenedor') or '')
            destino = de_cargadas if nombre in cargadas else nuevas
            for det in caja.get('detalles') or []:
                cod, cant = det.get('producto'), det.get('cantidadPreparada') or 0
                if cod and cant > 0:
                    destino[cod] = destino.get(cod, 0) + cant
        return {cod: nuevas.get(cod, 0) + min(cant, max(falta.get(cod, 0), 0))
                for cod, cant in de_cargadas.items()}

    def _handle_confirmacion_pedido(self, data):
        """Spec sección 2: WIS despachó físicamente un pedido.

        Se despacha lo que viaja en ESTE camión: las operaciones preparadas con los contenedores
        que trae la notificación (`wis.preparacion.aplicada`). Antes se marcaban despachadas
        todas las preparadas del pedido, aunque una tanda viajara en otro camión, y el log quedaba
        sólo en una de ellas.

        Si WIS despacha cajas que Odoo no tiene preparadas (la preparación no llegó, no se pudo
        validar, o WIS despachó sin preparar), se aplican primero como preparación: se validan
        con esas cantidades y se emite el e-Remito. Antes daba «No se encontró picking» y la
        mercadería salía del depósito sin registro en Odoo (W-P-26167, mayoristas).

        La entrega a la tienda avanza siguiendo los movimientos, una vez por notificación, con
        todos los pedidos del camión juntos (`stock.picking._wis_avanzar_cadena`).
        """
        from datetime import datetime

        pedidos = data.get('pedidos', [])
        if not pedidos and not data.get('contenedores'):
            raise ValueError("El payload no contiene pedidos.")

        # Cabecera (spec 2.2)
        matricula          = data.get('matricula', '')
        descripcion_camion = data.get('descripcionCamion', '')
        transportadora     = data.get('transportadora', '')
        fecha_cierre_raw   = data.get('fechaCierre', '') or data.get('fechaFacturacion', '')

        fecha_despacho = fields.Datetime.now()
        if fecha_cierre_raw:
            for fmt in ('%d/%m/%Y %H:%M', '%d/%m/%Y'):
                try:
                    fecha_despacho = datetime.strptime(fecha_cierre_raw, fmt)
                    break
                except ValueError:
                    continue

        contenedores_envio = data.get('contenedores', []) or []
        pedidos = self._wis_pedidos_con_cajas(pedidos, contenedores_envio)
        Picking = request.env['stock.picking'].sudo()
        Aplicada = request.env['wis.preparacion.aplicada'].sudo()
        despachados = Picking.browse()
        errores = []

        for pedido_data in pedidos:
            nombre_pedido = pedido_data.get('pedido')
            codigo_origen = pedido_data.get('codigoOrigen', '')
            memo          = pedido_data.get('memo', '')
            if not nombre_pedido:
                errores.append("Un pedido del array no tiene campo 'pedido'.")
                continue
            self._wis_reconocer_envio(nombre_pedido)
            self._wis_codigo_actual = nombre_pedido

            contenedores = self._wis_contenedores_del_pedido(contenedores_envio, nombre_pedido)
            claves = [k for k in (self._wis_clave_contenedor(c) for c in contenedores) if k]
            # .get(k, default) NO usa el default cuando el valor es None: WIS manda null.
            total_bultos = sum((c.get('cantidadBultos') or 0) for c in contenedores)
            peso_total = sum((c.get('pesoReal') or 0.0) for c in contenedores)
            precintos = ', '.join(filter(None,
                [c.get('precinto1', '') for c in contenedores] +
                [c.get('precinto2', '') for c in contenedores]))

            validos = Picking.search([('codigo_unico', '=', nombre_pedido)]).filtered(
                lambda p: p.wms_estado not in ('sin_enviar', 'no_integrado') and p.state != 'cancel')
            if not validos:
                validos = Picking.search(['|', ('name', '=', nombre_pedido),
                                          ('idPedidoWMS', '=', nombre_pedido)], limit=1)
            if not validos:
                errores.append(f"No se encontró picking para pedido '{nombre_pedido}'.")
                continue

            try:
                # Operaciones que WIS ya preparó y quedaron sin validar, y saldos repetidos: sin
                # esto la caja que completa el pedido no tiene dónde entrar (0.14.3).
                # Validar puede crear un saldo y juntar saldos borra los que sobran.
                self._wis_destrabar_pedido(nombre_pedido)
                validos = (validos.exists() | Picking.search(
                    [('codigo_unico', '=', nombre_pedido)])).filtered(
                    lambda p: p.wms_estado not in ('sin_enviar', 'no_integrado')
                    and p.state != 'cancel')
                aplicadas = Aplicada.search([('pedido', '=', nombre_pedido), ('contenedor', 'in', claves)])
                registrado = Aplicada.search_count([('pedido', '=', nombre_pedido)])
                if not registrado:
                    # Preparado antes de esta versión y sin validar (los mayoristas, el asistente
                    # de SMS): se valida ahora con lo que ya tiene cargado.
                    for pk in validos.filtered(lambda p: p.wms_estado == 'preparado'
                                               and p.state not in ('done', 'cancel')):
                        motivo = self._wis_validar_preparado(pk, pk._wis_es_parcial())
                        if motivo:
                            raise UserError(motivo)
                preparados_previos = validos.filtered(
                    lambda p: p.state == 'done' and p.wms_estado == 'preparado')
                sin_preparar = [c for c in contenedores
                                if self._wis_clave_contenedor(c) not in aplicadas.mapped('contenedor')]
                if not registrado and preparados_previos:
                    # Preparado antes de que existiera el registro de contenedores: se despacha
                    # lo preparado, como hasta ahora.
                    a_despachar = preparados_previos
                else:
                    # Sólo se intenta preparar si queda algo abierto donde aplicar las cajas. Si
                    # no, la preparación rechazaba con «está en estado 'done'» y el despacho se
                    # perdía (validación, 18-11-2026: 263 pedidos).
                    receptivo = validos.filtered(
                        lambda p: p.state not in ('done', 'cancel') and p.wms_estado == 'enviado')
                    # Si no queda nada abierto, una caja desconocida es un reenvío (caso C), salvo
                    # que WIS la haya informado en una preparación que Odoo no llegó a aplicar:
                    # ésa es mercadería nueva y va en una operación nueva del pedido
                    # (`_wis_cajas_preparadas_sin_aplicar`).
                    a_preparar = sin_preparar if receptivo else (
                        self._wis_cajas_preparadas_sin_aplicar(nombre_pedido, sin_preparar)
                        if sin_preparar else [])
                    if a_preparar:
                        # WIS despacha cajas que Odoo no tiene preparadas: se aplican primero.
                        self._wis_en_despacho = True
                        try:
                            self._handle_mercaderia_preparada({
                                'pedidos': [{'pedido': nombre_pedido}],
                                'contenedores': a_preparar,
                                'fechaPreparacion': fecha_cierre_raw,
                            })
                        finally:
                            self._wis_en_despacho = False
                        aplicadas = Aplicada.search([('pedido', '=', nombre_pedido),
                                                     ('contenedor', 'in', claves)])
                    # Preparadas que no se pudieron validar antes (receptor, línea en 0...): se
                    # reintenta ahora, con las cantidades que ya tienen.
                    for pk in aplicadas.picking_id.filtered(lambda p: p.state not in ('done', 'cancel')):
                        motivo = self._wis_validar_preparado(pk, pk._wis_es_parcial())
                        if motivo:
                            raise UserError(motivo)
                    a_despachar = aplicadas.filtered(lambda a: not a.despachado).picking_id.filtered(
                        lambda p: p.state == 'done')
                    if not a_despachar and sin_preparar:
                        a_despachar, reenvio = self._wis_despacho_sin_cajas_registradas(
                            nombre_pedido, validos, sin_preparar)
                        if reenvio:
                            self._ilog({
                                'fecha': fields.Datetime.now(), 'nivel': 'info',
                                'modelo': 'stock.picking',
                                'texto': (f"confirmacionPedido: {nombre_pedido} ya estaba "
                                          f"despachado; es un reenvío y no se repite."),
                                'picking_id': reenvio[:1].id, 'resultado': 'exito',
                                'detalle': ', '.join(claves),
                            })
                            continue
                        aplicadas = Aplicada.search([('pedido', '=', nombre_pedido),
                                                     ('contenedor', 'in', claves)])
                    if not a_despachar and aplicadas and all(aplicadas.mapped('despachado')):
                        self._ilog({
                            'fecha': fields.Datetime.now(), 'nivel': 'info', 'modelo': 'stock.picking',
                            'texto': (f"confirmacionPedido: {nombre_pedido} ya estaba despachado con "
                                      f"estos contenedores; es un reenvío y no se repite."),
                            'picking_id': aplicadas.picking_id[:1].id, 'resultado': 'exito',
                            'detalle': ', '.join(claves),
                        })
                        continue
                if not a_despachar:
                    raise UserError(_("No hay ninguna operación preparada de %s con los contenedores "
                                      "de este despacho.") % nombre_pedido)

                a_despachar.with_context(skip_wms_integration=True).write({
                    'wms_estado':            'despachado',
                    'wms_origen':            'despacho',
                    'wms_fecha_despacho':    fecha_despacho,
                    'wms_transportadora':    str(transportadora) if transportadora else matricula,
                    'wms_descripcion_camion': descripcion_camion,
                    'wms_nro_remito':        codigo_origen,
                    'wms_cantidad_bultos':   total_bultos,
                    'wms_peso_total':        peso_total,
                    'wms_observaciones_preparacion': (
                        f"Despacho — Camión: {matricula} | "
                        f"Precintos: {precintos or '—'} | Memo: {memo or '—'}"),
                })
                aplicadas.filtered(lambda a: a.picking_id in a_despachar).write({'despachado': True})
                despachados |= a_despachar
                for pk in a_despachar:
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'info',
                        'modelo': 'stock.picking',
                        'texto': (f"Webhook confirmacionPedido: {pk.name} despachado "
                                  f"(camión {descripcion_camion or matricula or '—'})."),
                        'picking_id': pk.id,
                        'resultado': 'exito',
                        'detalle': (
                            f"Contenedores: {', '.join(claves) or '—'} | "
                            f"Preparación: {pk.wms_nro_preparacion or '—'} | "
                            f"Transportadora: {transportadora or matricula} | "
                            f"Precintos: {precintos or '—'} | Fecha despacho: {fecha_despacho}"),
                        'payload_webhook': json.dumps({'pedido': pedido_data, 'contenedores': contenedores},
                                                      ensure_ascii=False, indent=2),
                    })
            except Exception as e:
                _logger.warning("[WIS] confirmacionPedido | %s NO se procesó: %s", nombre_pedido, e)
                errores.append(f"{nombre_pedido}: {e}")
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'error',
                    'modelo': 'stock.picking',
                    'texto': f"confirmacionPedido: el despacho de {nombre_pedido} NO se procesó.",
                    'picking_id': validos[:1].id,
                    'resultado': 'error',
                    'detalle': f"Motivo: {e}",
                    'payload_webhook': json.dumps({'pedido': pedido_data, 'contenedores': contenedores},
                                                  ensure_ascii=False, indent=2),
                })

        errores += getattr(self, '_wis_errores_linea_despacho', None) or []
        self._wis_errores_linea_despacho = []
        if getattr(self, '_wis_cola', None):
            # La cola avanza la cadena una vez, con todos los pedidos de la notificación.
            self._wis_despachados = (self._wis_despachados or Picking.browse()) | despachados
        elif despachados:
            error = self._wis_avanzar_cadena(despachados)
            if error:
                errores.append(error)

        if errores and getattr(self, '_wis_cola', None):
            raise ErroresProcesados(' | '.join(errores))
        if errores:
            raise ValueError(
                f"Se procesaron {len(pedidos) - len(errores)}/{len(pedidos)} pedidos. "
                f"Errores: {' | '.join(errores)}")

    def _wis_despacho_sin_cajas_registradas(self, pedido, validos, cajas):
        """WIS despacha cajas que Odoo no tiene registradas y no hay nada abierto que preparar.

        Devuelve `(a_despachar, reenvio)`:
        - las operaciones hechas y preparadas sin cajas registradas (se prepararon antes de que
          existiera el registro de contenedores): son las que viajan, como hacía el despacho
          cuando el pedido no tenía ningún registro. Antes se perdía el despacho y la entrega a
          la tienda quedaba trabada (validación, 18-11-2026: 33 pedidos);
        - o, si todo lo hecho ya está despachado, esas operaciones: es un reenvío.

        Las cajas quedan registradas en la operación, para que un nuevo reenvío se reconozca
        enseguida."""
        Picking = request.env['stock.picking'].sudo()
        Aplicada = request.env['wis.preparacion.aplicada'].sudo()
        validos.invalidate_recordset()
        registradas = Aplicada.search([('pedido', '=', pedido)]).picking_id
        hechos = validos.filtered(lambda p: p.state == 'done')
        sueltos = hechos.filtered(lambda p: p.wms_estado == 'preparado' and p not in registradas)
        if sueltos:
            self._wis_registrar_aplicados(pedido, cajas, sueltos[:1])
            return sueltos, Picking
        if hechos and not hechos.filtered(lambda p: p.wms_estado == 'preparado'):
            self._wis_registrar_aplicados(pedido, cajas, hechos[:1])
            claves = [self._wis_clave_contenedor(c) for c in cajas]
            Aplicada.search([('pedido', '=', pedido), ('contenedor', 'in', claves),
                             ('despachado', '=', False)]).write({'despachado': True})
            return Picking, hechos
        return Picking, Picking

    def _wis_avanzar_cadena(self, despachados, origen='confirmacionPedido'):
        """Avanza la entrega a tienda/cliente de lo despachado. Devuelve el error o None."""
        if not despachados:
            return None
        errores = despachados.sudo()._wis_avanzar_cadena(origen=origen)
        return ' | '.join(errores) if errores else None

    def _wis_informado_en_preparaciones(self, pedido):
        """Lo que WIS informó de `pedido` en sus preparaciones (las notificaciones guardadas),
        por caja: {caja: {producto: cantidad}}. Cada caja cuenta una vez."""
        informado = {}
        Notif = request.env['wis.notificacion'].sudo()
        for notif in Notif.search([('tipo', '=', 'confirmacionMercaderiaPreparada'),
                                   ('payload', 'ilike', f'"{pedido}"')], order='id'):
            try:
                datos = self._normalize_keys(json.loads(notif.payload or '{}'))
            except ValueError:
                continue
            datos = datos.get('confirmacionMercaderiaPreparada') or {}
            for caja in self._wis_contenedores_del_pedido(datos.get('contenedores'), pedido):
                clave = self._wis_clave_contenedor(caja)
                if not clave or clave in informado:
                    continue
                informado[clave] = {}
                for det in caja.get('detalles') or []:
                    cod, cant = det.get('producto'), det.get('cantidadPreparada') or 0
                    if cod and cant > 0:
                        informado[clave][cod] = informado[clave].get(cod, 0) + cant
        return informado

    def _wis_faltante_del_pedido(self, pedido, cajas):
        """Por producto, lo que WIS informó en las preparaciones de `pedido` y Odoo todavía no
        tiene hecho: {producto: cantidad > 0}. None si ninguna de las `cajas` está en una
        preparación guardada (no hay con qué comparar).

        Es la medida de lo que falta registrar de un pedido ya completo: una caja nueva puede
        traer, junto con mercadería nueva, productos que ya se hicieron con otra caja (validación,
        19-11-2026: cajas de 13 unidades de las que faltaban 3)."""
        informado = self._wis_informado_en_preparaciones(pedido)
        if not any(self._wis_clave_contenedor(c) in informado for c in cajas):
            return None
        total = {}
        for contenido in informado.values():
            for cod, cant in contenido.items():
                total[cod] = total.get(cod, 0) + cant
        ops = request.env['stock.picking'].sudo().search([
            ('codigo_unico', '=', pedido), ('state', '=', 'done'),
            ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))])
        for move in ops.move_ids.filtered(lambda m: m.state == 'done'):
            cod = move.product_id.codigo_unico
            if cod in total:
                total[cod] -= move.quantity
        return {cod: cant for cod, cant in total.items() if cant > 0}

    def _wis_cajas_preparadas_sin_aplicar(self, pedido, cajas):
        """De las `cajas` de un despacho que Odoo no tiene registradas, las que traen mercadería
        nueva y no son sólo un reenvío: WIS las informó en una preparación y traen algún producto
        que falta registrar (`_wis_faltante_del_pedido`). Sólo para un pedido ya completo y con
        cajas registradas (`_wis_base_operacion_posterior`); si no, devuelve [].

        Sin esto el despacho tomaba como reenvío cualquier caja desconocida de un pedido ya
        despachado, y si llegaba antes de que se aplicara la preparación de esa caja, la
        mercadería quedaba sin registrar (validación, 19-11-2026: 10 pedidos, 25 unidades). Lo
        que ya está cubierto es un reenvío de verdad (362 líneas, en la misma corrida). La
        preparación aplica después sólo lo que falta.
        """
        if not self._wis_base_operacion_posterior(pedido, cajas):
            return []
        informado = self._wis_informado_en_preparaciones(pedido)
        faltante = self._wis_faltante_del_pedido(pedido, cajas) or {}
        return [c for c in cajas
                if self._wis_clave_contenedor(c) in informado
                and any(faltante.get(d.get('producto'), 0) > 0 for d in c.get('detalles') or [])]

    def _wis_base_operacion_posterior(self, pedido, cajas):
        """WIS informa cajas nuevas de un pedido que en Odoo ya está completo: todas sus operaciones
        de WIS están hechas, ya tiene cajas registradas y ninguna de éstas lo está. Devuelve la
        última operación hecha del pedido, de la que se copia la operación nueva, o None.

        Es un error de procedimiento de WIS: lo que no estaba en el pedido tiene que ir en un
        pedido nuevo. Pero la mercadería salió en el camión, así que se registra igual (decisión
        de Forum, 19-11-2026). Validación, 19-11-2026: 155 notificaciones, casi siempre una caja
        con una unidad de un producto que ya se había entregado completo.

        Los pedidos sin cajas registradas (preparados antes de 0.10.0) no entran: ahí una caja
        sin registrar puede ser un reenvío de lo ya hecho, y lo resuelve `_wis_hecho_en_el_pedido`.
        """
        if not cajas:
            return None
        if not request.env['wis.preparacion.aplicada'].sudo().search_count([('pedido', '=', pedido)]):
            return None
        ops = request.env['stock.picking'].sudo().search([
            ('codigo_unico', '=', pedido), ('state', '!=', 'cancel'),
            ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))])
        if not ops or ops.filtered(lambda p: p.state != 'done' or p.wms_estado == 'anulado'):
            return None
        hechas = ops.filtered(lambda p: p.picking_type_id.metodo_preparacion_wis)
        return hechas.sorted('id')[-1:] or None

    def _wis_anotar_operacion_posterior(self, pedido, original, nueva, cajas, pedido_data):
        """Deja a la vista, en el log y en las operaciones, que la operación nueva existe por un
        error de procedimiento de WIS."""
        entregas = nueva._wis_pasos_siguientes()
        texto = _(
            "WIS informó la caja %(cajas)s del pedido %(pedido)s cuando ese pedido ya estaba "
            "completo en Odoo (%(original)s). Es un error de procedimiento de WIS: la mercadería "
            "que no estaba en el pedido tiene que ir en un pedido nuevo, no agregada a uno ya "
            "cerrado. Como salió en el camión, se registró igual en la operación %(nueva)s, con "
            "entrega aparte %(entregas)s.",
            cajas=', '.join(filter(None, (c.get('codigoBarras') or self._wis_clave_contenedor(c)
                                          for c in cajas))) or '—',
            pedido=pedido, original=original.name, nueva=nueva.name,
            entregas=', '.join(entregas.mapped('name')) or '—')
        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'warning',
            'modelo': 'stock.picking',
            'texto': (f"confirmacionMercaderiaPreparada: caja nueva de {pedido}, que ya estaba "
                      f"completo. Error de procedimiento de WIS; se creó {nueva.name}."),
            'picking_id': nueva.id,
            'resultado': 'exito',
            'detalle': texto,
            'payload_webhook': json.dumps({'pedido': pedido_data, 'contenedores': cajas},
                                          ensure_ascii=False, indent=2),
        })
        # `_message_log`: queda en el historial sin notificar a nadie.
        for op in (original | nueva | entregas):
            op._message_log(body=texto)

    def _wis_hecho_en_el_pedido(self, picking):
        """Cantidad hecha por producto (código único) en las OTRAS operaciones integradas del
        mismo pedido que se prepararon SIN registro de cajas (antes de 0.10.0). Sirve para
        reconocer un reenvío de WIS de lo que ya se preparó: una caja registrada que vuelve se
        reconoce por su número antes de llegar acá, así que lo hecho con cajas registradas no
        cuenta (si no, una caja nueva de verdad se tomaba por reenvío)."""
        if not picking.codigo_unico:
            return {}
        registradas = request.env['wis.preparacion.aplicada'].sudo().search(
            [('pedido', '=', picking.codigo_unico)]).picking_id
        hechos = request.env['stock.picking'].sudo().search([
            ('codigo_unico', '=', picking.codigo_unico), ('id', '!=', picking.id),
            ('state', '=', 'done'), ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))]) - registradas
        cantidades = {}
        for move in hechos.move_ids.filtered(lambda m: m.state == 'done'):
            cod = move.product_id.codigo_unico
            cantidades[cod] = cantidades.get(cod, 0) + move.quantity
        return cantidades

    def _wis_setear_cantidades_y_paquetes_preparada(self, picking, contenedores):
        """confirmacionMercaderiaPreparada: registra MANUALMENTE en el picking lo que WIS informa
        como preparado dentro de los contenedores. NO depende de la reserva/disponibilidad de
        Odoo — WIS es la fuente de verdad de lo físicamente preparado.

        Por cada contenedor crea/obtiene el `stock.quant.package` (CodigoBarras -> name,
        IdExternoContenedor -> wis_id_externo). Por cada `detalle` busca el move del picking por
        `product_id.codigo_unico` y setea su cantidad hecha = `cantidadPreparada` DIRECTO en una
        `stock.move.line` (la cantidad informada en `qty_done` + el paquete del contenedor).

        Primero hace `action_assign` (comprobar disponibilidad) para RESERVAR el stock disponible y
        que el picking quede 'Listo'/assigned con sus move_lines reservadas — clave en backorders no
        reservados: setear qty_done en una línea sin reserva del quant no dejaba el picking 'Listo'.
        La CANTIDAD final la define WIS (se sobrescribe con qty_done, no la disponibilidad).

        Devuelve (paquetes_creados, es_parcial). es_parcial=True si algún producto del picking
        quedó por debajo de su demanda (genera backorder con el remanente al validar).
        """
        SML = request.env['stock.move.line'].sudo()
        paquetes_creados = []
        preparado_por_cod = {}   # codigo_unico producto -> cantidad total preparada (sumada)
        paquete_por_cod = {}     # codigo_unico producto -> paquete que lo contiene

        # Reservar el stock disponible (comprobar disponibilidad): deja el picking 'Listo' con sus
        # move_lines reservadas. Si no hay stock para reservar (ej. encadenado), las cantidades se
        # setean igual a mano más abajo (transferencia forzada).
        if picking.state not in ('done', 'cancel'):
            try:
                picking.with_context(skip_wms_integration=True).action_assign()
            except Exception as e:
                _logger.warning(
                    "[WIS] preparada | action_assign falló en %s: %s", picking.name, e)

        for contenedor in contenedores:
            paquete = self._wis_paquete_para_contenedor(
                contenedor, f"PKG-{picking.name}-{len(paquetes_creados) + 1}",
                picking.location_dest_id)
            paquetes_creados.append(paquete)
            for det in (contenedor.get('detalles') or []):
                cod = det.get('producto', '')
                cant = det.get('cantidadPreparada', 0) or 0
                if not cod or cant <= 0:
                    continue
                preparado_por_cod[cod] = preparado_por_cod.get(cod, 0) + cant
                paquete_por_cod.setdefault(cod, paquete)

        # Lo que informa WIS es lo que salió en el camión (decisión de Forum, 19-11-2026): se
        # procesa TODO, aunque el pedido no lo tenga o tenga menos. Por producto:
        #  - hasta lo pendiente, sobre las líneas del pedido, como siempre;
        #  - lo que pasa de lo pendiente y ya estaba hecho en otra operación del pedido sin cajas
        #    registradas es un reenvío de WIS: no se vuelve a aplicar (stock y e-Remito dobles);
        #  - el resto es un EXCEDENTE: se agrega a la operación y a los pasos siguientes
        #    (`stock.picking._wis_agregar_excedente`), con aviso;
        #  - un producto que no existe en Odoo no se puede procesar: esa línea queda con ERROR y
        #    el resto del pedido sigue (WIS notifica una sola vez).
        # Lo que el pedido tenía y WIS no informó queda en el saldo, como siempre.
        pendientes = picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        avisos, reenvios, errores_linea = [], [], []
        excedentes = []   # (producto, cantidad, cod)
        hecho_por_cod = self._wis_hecho_en_el_pedido(picking)
        # Operación nueva de un pedido ya completo: va sólo lo que falta registrar de lo que WIS
        # informó en sus preparaciones; lo demás de la caja ya estaba hecho (reenvío).
        faltante = (self._wis_faltante_del_pedido(picking.codigo_unico, contenedores)
                    if picking.env.context.get('wis_posterior_de') else None)
        # Caja que ya estaba cargada en otra operación del pedido: va sólo lo que falta registrar
        # (`_wis_tope_de_cajas_ya_cargadas`). La operación nueva ya lo resuelve con `faltante`.
        tope = {} if faltante is not None else self._wis_tope_de_cajas_ya_cargadas(
            picking, contenedores)
        for cod, maximo in tope.items():
            cant = preparado_por_cod.get(cod, 0)
            if cant <= maximo:
                continue
            reenvios.append(_(
                "WIS informó %(cant)s de %(cod)s en una caja ya cargada en otra operación del "
                "pedido y faltaba registrar %(max)s: el resto es un reenvío",
                cant=cant, cod=cod, max=maximo))
            if maximo > 0:
                preparado_por_cod[cod] = maximo
            else:
                del preparado_por_cod[cod]
        Producto = request.env['product.product'].sudo().with_context(active_test=False)
        for cod in list(preparado_por_cod):
            cant_total = preparado_por_cod[cod]
            del_producto = pendientes.filtered(lambda m: m.product_id.codigo_unico == cod)
            pendiente = sum(del_producto.mapped('product_uom_qty'))
            sobra = cant_total - pendiente
            if sobra <= 0:
                continue
            ya_hecho = min(sobra, hecho_por_cod.get(cod, 0))
            if faltante is not None:
                ya_hecho = max(ya_hecho, sobra - faltante.get(cod, 0))
            if ya_hecho:
                reenvios.append(_(
                    "WIS informó %(cant)s de %(cod)s y %(ya)s ya se había hecho en otra operación del "
                    "pedido: es un reenvío", cant=cant_total, cod=cod, ya=ya_hecho))
            extra = sobra - ya_hecho
            if extra > 0:
                producto = del_producto[:1].product_id or Producto.search([('codigo_unico', '=', cod)], limit=1)
                if not producto:
                    errores_linea.append(_(
                        "WIS informó %(cant)s de %(cod)s y ese producto no existe en Odoo: la línea no "
                        "se procesó", cant=extra, cod=cod))
                else:
                    excedentes.append((producto, extra, cod))
                    avisos.append(_(
                        "WIS informó %(cant)s de %(cod)s y el pedido tenía pendiente %(dem)s: se "
                        "agregaron %(extra)s que no estaban en el pedido", cant=cant_total, cod=cod,
                        dem=pendiente, extra=extra))
            if pendiente:
                preparado_por_cod[cod] = pendiente
            else:
                del preparado_por_cod[cod]
        if not preparado_por_cod and not excedentes and reenvios and not avisos and not errores_linea:
            raise ReenvioWIS("; ".join(reenvios))
        if not preparado_por_cod and not excedentes:
            raise UserError(_(
                "Lo preparado no coincide con el pedido %(picking)s: la notificación no trae "
                "cantidades preparadas para este pedido%(det)s.",
                picking=picking.name,
                det=(": " + "; ".join(errores_linea + avisos + reenvios))
                if errores_linea or avisos or reenvios else ""))
        self._wis_avisos_preparada = avisos
        self._wis_reenvios_preparada = reenvios
        self._wis_errores_linea = errores_linea

        es_parcial = False
        cods_aplicados = set()
        for cod, cant_total in preparado_por_cod.items():
            moves = pendientes.filtered(lambda m: m.product_id.codigo_unico == cod).sorted('id')
            cods_aplicados.add(cod)
            paquete = paquete_por_cod.get(cod)
            restante = cant_total
            for move in moves:
                aplicar = min(restante, move.product_uom_qty) if restante > 0 else 0
                restante -= aplicar
                if aplicar < move.product_uom_qty:
                    es_parcial = True
                # Setear la cantidad recibida DIRECTO en el campo `quantity` de la move_line
                # existente (NO se borra la línea). Si el move no tiene línea (picking sin
                # reservar), se crea una con la cantidad informada. El paquete del contenedor
                # se asigna en `result_package_id`.
                # Se setea `qty_done` (no solo `quantity`): qty_done es computado con inverse y
                # deja la línea "hecha" (picked) además de reservada -> el move/picking pasa a
                # 'assigned' AUNQUE venga 'waiting' (ej. un backorder encadenado por move_orig),
                # y el guard del e-Remito (que lee qty_done) ve la cantidad real. Con solo
                # `quantity`, qty_done quedaba en 0 y el picking 'waiting' no se podía procesar.
                lineas = move.move_line_ids
                if lineas:
                    # Lo preparado se reparte entre las líneas que dejó la reserva, en orden y
                    # sin pasar lo reservado en cada una (la última toma el resto). Las que
                    # quedan en 0 se quitan: una línea en 0 bloquea el e-Remito (producción:
                    # CROSS/00375, 00384, 00389 y PICK/00061, stock repartido en dos paquetes).
                    resto_lineas = aplicar
                    sin_cantidad = request.env['stock.move.line']
                    for i, ml in enumerate(lineas):
                        ultima = i == len(lineas) - 1
                        cant = resto_lineas if ultima else min(resto_lineas, ml.quantity)
                        resto_lineas -= cant
                        if cant <= 0:
                            sin_cantidad |= ml
                            continue
                        ml.write({
                            'quantity': cant,
                            'qty_done': cant,
                            'result_package_id': (
                                paquete.id if paquete else ml.result_package_id.id),
                        })
                    if sin_cantidad and sin_cantidad != lineas:
                        sin_cantidad.unlink()
                    elif sin_cantidad:
                        sin_cantidad.write({'quantity': 0, 'qty_done': 0})
                elif aplicar > 0:
                    SML.create({
                        'move_id': move.id,
                        'picking_id': picking.id,
                        'product_id': move.product_id.id,
                        'product_uom_id': move.product_uom.id,
                        'location_id': move.location_id.id,
                        'location_dest_id': move.location_dest_id.id,
                        'quantity': aplicar,
                        'qty_done': aplicar,
                        'result_package_id': paquete.id if paquete else False,
                    })
                # NO se marca `picked` acá: el `quantity` seteado deja el move 'assigned'
                # (o 'partially_available' si es parcial) y el picking en 'assigned'. Si el
                # producto queda en 0, el move queda 'confirmed' y el picking NO 'assigned'.
                # El picked lo setea el button_validate de más abajo al validar.
        # Excedentes: lo que salió en el camión y el pedido no tenía. Línea nueva, con la cantidad
        # y la caja que informó WIS, encadenada hasta la tienda o el cliente.
        for producto, extra, cod in excedentes:
            move = picking._wis_agregar_excedente(producto, extra)
            paquete = paquete_por_cod.get(cod)
            SML.create({
                'move_id': move.id, 'picking_id': picking.id, 'product_id': producto.id,
                'product_uom_id': producto.uom_id.id, 'location_id': move.location_id.id,
                'location_dest_id': move.location_dest_id.id, 'quantity': extra, 'qty_done': extra,
                'result_package_id': paquete.id if paquete else False,
            })
            cods_aplicados.add(cod)
        # Productos del picking que WIS NO informó como preparados -> quedan en 0 (backorder).
        # Se setea quantity=0 en sus líneas (sin borrarlas).
        for move in picking.move_ids:
            if move.state in ('done', 'cancel'):
                continue
            if move.product_id.codigo_unico not in cods_aplicados:
                for ml in move.move_line_ids:
                    ml.quantity = 0
                es_parcial = True

        return paquetes_creados, es_parcial

    def _wis_separar_ceros_a_backorder(self, picking):
        """Caso MIXTO: WIS preparó algunos productos (>0) y otros NO (0). Mueve los moves que
        quedaron en 0 a un BACKORDER nuevo, dejando el picking original SOLO con las líneas que
        tienen cantidad, para validarlo y emitir el e-Remito **sin líneas en 0** (el template del
        remito itera TODOS los `move_ids` y no saltea las de 0). Los moves en 0 quedan pendientes
        en el backorder (para una preparación futura o anulación).

        Solo actúa si hay líneas en 0 Y NO son todas (mezcla). Si no hay ninguna en 0, o si TODAS
        quedaron en 0 (ahí no se valida nada), no hace nada. Devuelve True si separó."""
        activos = picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        moves_cero = activos.filtered(
            lambda m: sum(m.move_line_ids.mapped('quantity')) <= 0)
        if not moves_cero or moves_cero == activos:
            return False
        backorder = picking.with_context(skip_wms_integration=True).copy({
            'move_ids': [],
            'move_line_ids': [],
            'backorder_id': picking.id,
            'origin': picking.origin,
        })
        bo_vals = {}
        if 'codigo_unico' in picking._fields:
            bo_vals['codigo_unico'] = picking.codigo_unico
        # El saldo NO está preparado: queda 'enviado' (pendiente). Si copiáramos el 'preparado'
        # del original, la próxima mercaderiaPreparada de ese saldo no lo encontraría como
        # procesable y daría "ya tiene wms_estado 'preparado', se omite".
        if 'wms_estado' in picking._fields:
            bo_vals['wms_estado'] = 'enviado'
        if bo_vals:
            backorder.with_context(skip_wms_integration=True).write(bo_vals)
        # Las líneas en 0 no aportan al remito; se quitan del original (no tienen valor). El move
        # (ya sin líneas) se mueve al backorder como pendiente; se re-reserva/prepara en una
        # preparación futura. Así el original queda SOLO con las líneas con cantidad.
        moves_cero.move_line_ids.unlink()
        moves_cero.write({'picking_id': backorder.id})
        _logger.info(
            "[WIS] preparada | %s línea(s) en 0 movidas al backorder %s; se valida %s solo con "
            "las líneas con cantidad.", len(moves_cero), backorder.name, picking.name)
        return True

    def _handle_mercaderia_preparada(self, data):
        """Spec sección 3: WIS preparó físicamente la mercadería del pedido.

        Sólo procesa los pickings cuyo picking_type tenga metodo_preparacion_wis=True;
        si no lo tiene, loggea advertencia y continúa SIN error (el tipo simplemente
        no acepta preparaciones desde WMS).

        Para operaciones con eRemito (uses_cfe=True) y aún no emitido, este es el
        momento de emitirlo. Una falla en la emisión NO bloquea el flujo — sólo
        se loggea para intervención manual antes del despacho.
        """
        from datetime import datetime

        pedidos = data.get('pedidos', [])
        if not pedidos:
            raise ValueError("El payload no contiene pedidos.")

        # Campos opcionales: además de Pedidos[].Pedido y FechaPreparacion
        # (obligatorios), el spec permite enviar contenedores en este evento. Si
        # vienen, se crean los paquetes acá (en la preparación), y cuando llegue
        # después confirmacionPedido el helper los reusa por idempotencia.
        fecha_preparacion_raw = (
            data.get('fechaPreparacion', '')
            or data.get('fechaFacturacion', '')
        )
        fecha_preparacion = fields.Datetime.now()
        if fecha_preparacion_raw:
            for fmt in ('%d/%m/%Y %H:%M', '%d/%m/%Y'):
                try:
                    fecha_preparacion = datetime.strptime(fecha_preparacion_raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                _logger.warning(
                    "No se pudo parsear fechaPreparacion '%s', usando now()",
                    fecha_preparacion_raw,
                )

        errores = []
        # Líneas con producto inexistente en pedidos que sí se procesaron (ver más abajo).
        errores_de_linea = []
        pedidos = self._wis_pedidos_con_cajas(pedidos, data.get('contenedores'))

        for pedido_data in pedidos:
            nombre_pedido = pedido_data.get('pedido')

            if not nombre_pedido:
                errores.append("Un pedido del array no tiene campo 'pedido'.")
                continue

            self._wis_reconocer_envio(nombre_pedido)
            # Cada contenedor se aplica una sola vez a cada pedido: un reenvío de WIS (corte por
            # tiempo) o la misma caja en otra notificación no se vuelven a aplicar. Producción,
            # 21 y 22-10-2026: 88 e-Remitos duplicados por aplicar dos veces la misma preparación.
            cajas_pedido = self._wis_contenedores_del_pedido(
                pedido_data.get('contenedores') or data.get('contenedores') or [], nombre_pedido)
            cajas_nuevas = self._wis_sin_aplicar(nombre_pedido, cajas_pedido)
            if cajas_pedido and not cajas_nuevas:
                # Ya aplicadas. Si alguna operación quedó sin validar (Uruware caído, receptor),
                # el reproceso la valida con lo que tiene cargado; no se vuelve a cargar nada.
                claves = [self._wis_clave_contenedor(c) for c in cajas_pedido]
                sin_validar = request.env['wis.preparacion.aplicada'].sudo().search([
                    ('pedido', '=', nombre_pedido), ('contenedor', 'in', claves),
                ]).picking_id.filtered(lambda p: p.state not in ('done', 'cancel'))
                for pk in sin_validar:
                    motivo = self._wis_validar_preparado(pk, pk._wis_es_parcial())
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'error' if motivo else 'info',
                        'modelo': 'stock.picking',
                        'texto': (f"confirmacionMercaderiaPreparada: {pk.name} " + (
                            "sigue sin poder validarse." if motivo else
                            "validado con lo que WIS ya había informado.")),
                        'picking_id': pk.id,
                        'resultado': 'error' if motivo else 'exito',
                        'detalle': motivo or False,
                    })
                    if motivo:
                        errores.append(f"Picking '{pk.name}': {motivo}")
                if sin_validar:
                    continue
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'info',
                    'modelo': 'stock.picking',
                    'texto': (f"confirmacionMercaderiaPreparada: los contenedores de {nombre_pedido} ya "
                              f"se habían aplicado; es un reenvío y no se vuelve a aplicar."),
                    'picking_id': False,
                    'resultado': 'exito',
                    'detalle': ', '.join(self._wis_clave_contenedor(c) for c in cajas_pedido),
                })
                continue
            # Operaciones que WIS ya preparó y quedaron sin validar, y saldos repetidos (0.14.3).
            # En el despacho ya se hizo antes de llegar acá.
            if not getattr(self, '_wis_en_despacho', False):
                self._wis_destrabar_pedido(nombre_pedido)
            # Spec 3.3 paso 1: buscar por codigo_unico el picking PROCESABLE, luego name.
            # Excluir 'no_integrado': operaciones internas (ej. crosspick) que comparten el código
            # del paso WIS anterior; no deben resolver los webhooks entrantes.
            # Tras una preparada PARCIAL quedan 2 pickings con el mismo código: el preparado
            # (done, wms_estado='preparado') y el SALDO/backorder (wms_estado='enviado'). Se
            # prioriza el que TODAVÍA se puede preparar (no done/cancel + wms_estado='enviado'),
            # sino se omitía con "ya tiene wms_estado 'preparado'" al agarrar el preparado.
            picking = request.env['stock.picking'].sudo().search([
                ('codigo_unico', '=', nombre_pedido),
                ('state', 'not in', ('done', 'cancel')),
                ('wms_estado', '=', 'enviado'),
            ], order='id', limit=1)
            if not picking:
                # Saldo abierto marcado «preparado»/«despachado» sin que WIS lo haya preparado.
                picking = self._wis_saldo_mal_marcado(nombre_pedido, cajas_nuevas)
            if not picking:
                # Sin saldo procesable: search general (excluye internas/sin enviar). Si solo
                # existe el preparado/done, el bloque de validación de abajo da el error claro.
                picking = request.env['stock.picking'].sudo().search(
                    [('codigo_unico', '=', nombre_pedido),
                     ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))], limit=1
                )
            if not picking:
                picking = request.env['stock.picking'].sudo().search(
                    [('name', '=', nombre_pedido)], limit=1
                )
            if not picking:
                picking = request.env['stock.picking'].sudo().search(
                    [('idPedidoWMS', '=', nombre_pedido)], limit=1
                )
            if not picking:
                errores.append(
                    f"No se encontró picking para pedido '{nombre_pedido}'."
                )
                continue

            # Spec 3.3 paso 1: si el tipo de operación no acepta preparaciones,
            # warning y continuar SIN error.
            if not picking.picking_type_id.metodo_preparacion_wis:
                _logger.warning(
                    "[WIS] confirmacionMercaderiaPreparada | picking %s: tipo '%s' "
                    "no tiene metodo_preparacion_wis. Se omite.",
                    picking.name, picking.picking_type_id.name,
                )
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'warning',
                    'modelo': 'stock.picking',
                    'texto': (
                        f"confirmacionMercaderiaPreparada: tipo de operación "
                        f"'{picking.picking_type_id.name}' no acepta preparaciones desde WMS."
                    ),
                    'picking_id': picking.id,
                    'resultado': 'omitido',
                    'detalle': f"Pedido WIS: {nombre_pedido}",
                })
                continue

            # Caja nueva de un pedido que ya estaba completo: va en una operación nueva del pedido,
            # con su entrega aparte (ver `_wis_base_operacion_posterior`).
            posterior_de = None
            if picking.state in ('done', 'cancel') or picking.wms_estado != 'enviado':
                posterior_de = self._wis_base_operacion_posterior(nombre_pedido, cajas_nuevas)

            if picking.state in ('done', 'cancel') and not posterior_de:
                errores.append(
                    f"Picking '{picking.name}' está en estado '{picking.state}', "
                    "no puede recibir actualizaciones."
                )
                continue

            if picking.wms_estado in ('preparado', 'despachado', 'anulado') and not posterior_de:
                errores.append(
                    f"Picking '{picking.name}' ya tiene wms_estado "
                    f"'{picking.wms_estado}', se omite."
                )
                continue

            try:
                # Número de preparación que asigna WIS (necesario para anular pedidos de
                # salida, ver Spec 1). La clave exacta del payload está PENDIENTE de confirmar
                # con Polo Oeste; se prueban varias y se preserva el valor existente si no viene.
                nro_preparacion = (
                    pedido_data.get('numeroPreparacion')
                    or pedido_data.get('preparacion')
                    or pedido_data.get('nroPreparacion')
                    or data.get('numeroPreparacion')
                    or picking.wms_nro_preparacion
                    or ''
                )
                # Contenedores que informa WIS con lo preparado. El seteo de cantidades + el
                # armado de paquetes se hace más abajo en UN solo paso (set MANUAL, sin reserva).
                # Sólo los contenedores de ESTE pedido: WIS manda la lista de todo el envío.
                contenedores_envio = (pedido_data.get('contenedores')
                                      or data.get('contenedores') or [])
                contenedores_prep = cajas_nuevas
                # El número de preparación viene en cada contenedor (Contenedores[].Preparacion).
                nro_preparacion = self._wis_nro_preparacion(contenedores_prep) or nro_preparacion
                paquetes_creados = []

                # Spec 3.3 paso 3: el eRemito NO se emite acá. La emisión se difiere a la
                # VALIDACIÓN del picking (button_validate -> _action_done ->
                # _wis_emitir_eremito_si_corresponde), que ocurre más abajo DESPUÉS de setear
                # las cantidades preparadas reales y SOLO si el picking llega a 'done'.
                # Emitir en este punto generaba remitos con cantidad 0 (las cantidades todavía
                # no estaban seteadas) y/o sobre pickings que la validación luego no completaba
                # (el except de más abajo se traga la falla). Ver [[wis-eremito-antes-de-done]].

                # CANTIDADES PREPARADAS (set MANUAL): WIS informa en los contenedores la cantidad
                # efectivamente preparada por producto (cantidadPreparada). Se registra esa
                # cantidad DIRECTO en la línea del producto (matcheado por codigo_unico) y se arma
                # el paquete del contenedor, SIN depender de la reserva/disponibilidad de Odoo —
                # WIS es la fuente de verdad de lo preparado. El button_validate de más abajo
                # emite el e-Remito sobre esas cantidades. Si lo preparado < demanda -> backorder
                # con el remanente. Ver [[wis-cfe-no-emitir-cantidad-cero]].
                es_parcial = False
                error_preparacion = None
                error_validacion = None
                # 1) PREPARACIÓN, en savepoint: estado, cantidades y paquetes que informa WIS,
                #    separación de las líneas en 0 y control de paquetes. Si algo falla, el pedido
                #    queda como estaba. La VALIDACIÓN no entra acá: la emisión del e-Remito
                #    (l10n_uy_einvoice_uruware) hace COMMIT y destruye cualquier savepoint abierto
                #    antes (support, 13-10-2026: «savepoint … does not exist», notificación abortada
                #    y el primer pedido a medias).
                self._wis_avisos_preparada = []
                self._wis_reenvios_preparada = []
                self._wis_errores_linea = []
                reenvio = None
                try:
                    with request.env.cr.savepoint():
                        if posterior_de:
                            # Dentro del savepoint: si no se aplica nada, no queda la operación.
                            picking = posterior_de._wis_operacion_posterior().with_context(
                                wis_posterior_de=posterior_de.id)
                        # Spec 3.3 paso 2: actualizar estado y fecha.
                        picking.with_context(skip_wms_integration=True).write({
                            'wms_estado':            'preparado',
                            'wms_origen':            'mercaderia_preparada',
                            'wms_fecha_preparacion': fecha_preparacion,
                            'wms_nro_preparacion':   nro_preparacion,
                        })
                        # Autocompletar document_type y partner (consistente con los otros
                        # handlers). Si el picking ya tiene partner (ej. la sucursal destino que
                        # asigna el crossdocking) lo respeta: es la dirección del remito.
                        picking.sudo()._wis_complete_document_type()

                        if contenedores_envio and not contenedores_prep:
                            # Hay contenedores, pero ninguno de este pedido: no hay nada que
                            # preparar. Sin esto caía en «sin contenedores» y validaba TODA la
                            # demanda como si WIS la hubiera preparado.
                            raise UserError(_(
                                "Lo preparado no coincide con el pedido %s: la notificación no "
                                "trae cantidades preparadas para este pedido.") % picking.name)
                        if contenedores_prep:
                            paquetes_creados, es_parcial = (
                                self._wis_setear_cantidades_y_paquetes_preparada(
                                    picking, contenedores_prep)
                            )
                        else:
                            # Sin contenedores: validar la demanda completa (comportamiento previo).
                            for move_line in picking.move_line_ids:
                                if move_line.qty_done == 0:
                                    move_line.sudo().qty_done = (
                                        move_line.quantity_product_uom
                                        or move_line.qty_done
                                        or move_line.move_id.product_uom_qty
                                    )

                        # MEZCLA (algunas líneas con cantidad, otras en 0): mover las líneas en 0 a
                        # un backorder para validar/emitir el remito SOLO con las que tienen valor.
                        # Si TODAS quedaron en 0, no separa y el picking no queda 'assigned'.
                        self._wis_separar_ceros_a_backorder(picking)
                        # El paquete se controla ahora, antes de emitir nada.
                        if picking.state == 'assigned':
                            picking._wis_controlar_paquetes()
                except ReenvioWIS as e:
                    reenvio = str(e)
                except Exception as e:
                    error_preparacion = str(e)
                if posterior_de and (reenvio or error_preparacion):
                    # La operación nueva se deshizo con el savepoint.
                    picking = posterior_de

                if reenvio:
                    # Todo lo de la caja ya estaba hecho en otra operación del pedido: el saldo
                    # queda como estaba y no es un error. Las cajas quedan registradas en esa
                    # operación para que el despacho las encuentre.
                    self._wis_registrar_cajas_de_reenvio(nombre_pedido, contenedores_prep)
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'info',
                        'modelo': 'stock.picking',
                        'texto': (f"confirmacionMercaderiaPreparada: lo que informó WIS para "
                                  f"{nombre_pedido} ya estaba hecho; es un reenvío y no se aplica."),
                        'picking_id': picking.id,
                        'resultado': 'omitido',
                        'detalle': reenvio,
                    })
                    continue

                # 2) VALIDACIÓN (emite el e-Remito), fuera de cualquier savepoint del webhook.
                #    `stock.picking._action_done` protege el «Hecho» del core con un savepoint
                #    propio, abierto DESPUÉS de emitir: si el core rechaza, no se mueve stock.
                #    Validar SOLO si el picking quedó 'assigned' (ningún producto en 0 → nunca un
                #    remito con cantidad 0). Sin skip_backorder: si es parcial hace falta el
                #    wizard para el remanente.
                # Las cajas quedan registradas ANTES de validar: la emisión del e-Remito hace
                # commit a mitad de la validación, y si el proceso muere ahí (corte, caída) el
                # reproceso tiene que saber que ya se cargaron y sólo validar, sin volver a
                # cargar ni a emitir (variante V19 de la réplica).
                if not error_preparacion and contenedores_prep:
                    self._wis_registrar_aplicados(nombre_pedido, contenedores_prep, picking)
                if not error_preparacion:
                    error_validacion = self._wis_validar_preparado(picking, es_parcial)

                if error_preparacion:
                    # El savepoint dejó el pedido como estaba: sin preparar, sin backorder.
                    _logger.warning(
                        "[WIS] confirmacionMercaderiaPreparada | picking=%s NO se procesó: %s",
                        picking.name, error_preparacion)
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'error',
                        'modelo': 'stock.picking',
                        'texto': (
                            f"confirmacionMercaderiaPreparada: el picking {picking.name} NO se "
                            f"procesó; quedó como estaba antes de la notificación."),
                        'picking_id': picking.id,
                        'resultado': 'error',
                        'detalle': f"Motivo: {error_preparacion}",
                        'payload_webhook': json.dumps({
                            'pedido': pedido_data,
                            'contenedores': contenedores_prep,
                        }, ensure_ascii=False, indent=2),
                    })
                    errores.append(
                        f"Picking '{picking.name}': no se completó la preparación — "
                        f"{error_preparacion}")
                    continue

                if error_validacion:
                    # Quedó PREPARADO con lo que informó WIS (cantidades y paquetes), sin stock
                    # movido. WIS no reenvía la notificación: se valida desde Odoo una vez resuelto
                    # el motivo. Si el e-Remito ya se emitió, queda registrado y no se reemite.
                    picking.invalidate_recordset()
                    remito = (_(" El e-Remito %s ya está emitido y no se vuelve a emitir.") % picking.name
                              if getattr(picking, 'cfe_emitido', False) else "")
                    _logger.warning(
                        "[WIS] confirmacionMercaderiaPreparada | picking=%s preparado pero NO "
                        "validado: %s", picking.name, error_validacion)
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'error',
                        'modelo': 'stock.picking',
                        'texto': (
                            f"confirmacionMercaderiaPreparada: {picking.name} quedó PREPARADO con lo "
                            f"que informó WIS, pero NO se validó. Validarlo desde Odoo una vez "
                            f"resuelto el motivo.{remito}"),
                        'picking_id': picking.id,
                        'resultado': 'error',
                        'detalle': f"Motivo: {error_validacion}",
                        'payload_webhook': json.dumps({
                            'pedido': pedido_data,
                            'contenedores': contenedores_prep,
                        }, ensure_ascii=False, indent=2),
                    })
                    errores.append(
                        f"Picking '{picking.name}': preparado pero no validado — {error_validacion}")
                    continue

                _logger.info(
                    "Picking %s preparado por WMS y validado (fecha=%s)",
                    picking.name, fecha_preparacion,
                )
                self._wis_compensar_salida_ya_entregada(picking)
                avisos = getattr(self, '_wis_avisos_preparada', None) or []
                self._wis_avisos_preparada = []
                reenvios = getattr(self, '_wis_reenvios_preparada', None) or []
                self._wis_reenvios_preparada = []
                errores_linea = getattr(self, '_wis_errores_linea', None) or []
                self._wis_errores_linea = []
                if errores_linea:
                    # El pedido se procesó; esas líneas no. Queda a la vista como error y la
                    # notificación «con errores», pero no frena el resto (ni el despacho).
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'error',
                        'modelo': 'stock.picking',
                        'texto': (f"confirmacionMercaderiaPreparada: {picking.name} se procesó, pero "
                                  f"WIS informó productos que no existen en Odoo."),
                        'picking_id': picking.id,
                        'resultado': 'error',
                        'detalle': ' | '.join(errores_linea),
                    })
                    errores_de_linea.extend(f"Picking '{picking.name}': {e}" for e in errores_linea)
                if reenvios:
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'info',
                        'modelo': 'stock.picking',
                        'texto': (f"confirmacionMercaderiaPreparada: {picking.name}: parte de lo "
                                  f"que informó WIS ya estaba hecho en el pedido (reenvío)."),
                        'picking_id': picking.id,
                        'resultado': 'exito',
                        'detalle': ' | '.join(reenvios),
                    })
                if avisos:
                    self._ilog({
                        'fecha': fields.Datetime.now(),
                        'nivel': 'warning',
                        'modelo': 'stock.picking',
                        'texto': (
                            f"confirmacionMercaderiaPreparada: {picking.name} se procesó, pero "
                            f"lo que informó WIS no coincide del todo con el pedido."),
                        'picking_id': picking.id,
                        'resultado': 'exito',
                        'detalle': ' | '.join(avisos),
                        'payload_webhook': json.dumps({
                            'pedido': pedido_data,
                            'contenedores': contenedores_prep,
                        }, ensure_ascii=False, indent=2),
                    })

                if posterior_de:
                    self._wis_anotar_operacion_posterior(
                        nombre_pedido, posterior_de, picking, contenedores_prep, pedido_data)

                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'info',
                    'modelo': 'stock.picking',
                    'texto': (
                        f"confirmacionMercaderiaPreparada: picking {picking.name} "
                        f"marcado como preparado."
                        + (
                            f" {len(paquetes_creados)} paquete(s) creados/reusados."
                            if contenedores_prep else ""
                        )
                    ),
                    'picking_id': picking.id,
                    'resultado': 'exito',
                    'detalle': (
                        f"Fecha preparación: {fecha_preparacion}"
                        + (
                            f" | Contenedores: {len(contenedores_prep)}"
                            if contenedores_prep else ""
                        )
                    ),
                    'payload_webhook': json.dumps(pedido_data, ensure_ascii=False, indent=2),
                })

            except Exception as e:
                _logger.exception(
                    "Error procesando preparación para picking '%s': %s",
                    nombre_pedido, e,
                )
                errores.append(f"Error en picking '{nombre_pedido}': {str(e)}")

        if errores_de_linea and getattr(self, '_wis_en_despacho', False) and not errores:
            # Llamada desde el despacho (cajas que no estaban preparadas): lo preparado ya quedó
            # hecho y se tiene que despachar; los errores de línea los suma el despacho.
            self._wis_errores_linea_despacho = (
                getattr(self, '_wis_errores_linea_despacho', None) or []) + errores_de_linea
            return
        errores += errores_de_linea
        if errores and getattr(self, '_wis_cola', None):
            raise ErroresProcesados(' | '.join(errores))
        if errores:
            # WIS no reenvía la notificación: lo que no se procesó tiene que quedar a la vista
            # en el log de integración, no sólo en la respuesta del webhook.
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': (
                    f"confirmacionMercaderiaPreparada: {len(errores)} de {len(pedidos)} "
                    f"pedido(s) NO se procesaron."
                ),
                'picking_id': False,
                'resultado': 'error',
                'detalle': ' | '.join(errores),
            })
            raise ValueError(
                f"Se procesaron {len(pedidos) - len(errores)}/{len(pedidos)} pedidos. "
                f"Errores: {' | '.join(errores)}"
            )

    
    def _conciliar_productos_anulados(self, codigos_productos, picking_origen):
        """Spec 2.4: dispara una conciliación de stock acotada a los productos indicados,
        inmediatamente después de procesar una anulación de WIS.

        Reutiliza `conciliarStockProducto` (en integracion_wis.integracion_wis), que consulta
        el stock en WIS (cantidad_wis=None) y ajusta en Odoo si la diferencia supera el umbral
        configurado. conciliacion_id=None -> no escribe en logs.conciliacion.stock; el resultado
        se registra en wms.integracion.log. Una falla por producto se loggea sin cortar el resto.
        """
        datosAPI = request.env['integracion_wis.integracion_wis'].sudo().search([], limit=1)
        if not datosAPI:
            return
        for codigo in codigos_productos:
            variante = request.env['product.product'].sudo().search(
                [('codigo_unico', '=', codigo)], limit=1
            )
            if not variante:
                _logger.warning("[WIS] conciliar_anulados | producto no encontrado: %s", codigo)
                continue
            try:
                datosAPI.conciliarStockProducto(variante)
                _logger.info(
                    "[WIS] conciliar_anulados | conciliado %s (codigo_unico=%s)",
                    variante.display_name, codigo,
                )
            except Exception as e:
                _logger.exception(
                    "[WIS] conciliar_anulados | error conciliando %s: %s", codigo, e
                )
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'error',
                    'modelo': 'stock.picking',
                    'texto': f"Error en conciliación post-anulación para {codigo}: {str(e)}",
                    'picking_id': picking_origen.id,
                    'resultado': 'error',
                })

    def _handle_pedidos_anulados(self, data):
        """Spec 'Gestión de Anulaciones Parciales de Demanda' (v1.1): WIS anula cantidades
        de demanda sobre operaciones pendientes.

        - Con Detalles[].CantidadAnulada > 0: anulación PARCIAL por producto (reduce
          product_uom_qty, libera/reajusta la reserva, acumula wis_cantidad_anulada). Si tras
          procesar todas las líneas quedan en 0, se cancela la operación completa.
        - Sin cantidades (sin detalles o todas en 0): anulación TOTAL (compat. histórica).

        Verifica picking_type_id.metodo_cancelacion_wis (si False, warning y continuar). No
        re-notifica a WIS (skip_wms_integration). Mapeo por producto (codigo_unico); múltiples
        moves del mismo producto se consumen en orden ascendente de ID.
        """
        from datetime import datetime

        pedidos = data.get('pedidosAnulados', [])
        if not pedidos:
            raise ValueError("El payload no contiene pedidosAnulados.")

        errores = []

        for indice_pedido, pedido_data in enumerate(pedidos):
            nombre_pedido = pedido_data.get('pedido')
            codigo_agente = pedido_data.get('codigoAgente', '')

            if not nombre_pedido:
                errores.append("Un pedido del array no tiene campo 'pedido'.")
                continue

            clave_aplicado = f"anulacion:{indice_pedido}:{nombre_pedido}"
            if self._wis_saltear_aplicado(clave_aplicado, f"pedidosAnulados {nombre_pedido}"):
                continue

            detalles = pedido_data.get('detalles', []) or []
            motivo = next(
                (d.get('motivo', '') for d in detalles if d.get('motivo')),
                'Sin motivo informado'
            )
            fecha_alta_raw = next(
                (d.get('fechaAlta', '') for d in detalles if d.get('fechaAlta')),
                ''
            )

            fecha_anulacion = fields.Datetime.now()
            if fecha_alta_raw:
                for fmt in ('%d/%m/%Y %H:%M', '%d/%m/%Y'):
                    try:
                        fecha_anulacion = datetime.strptime(fecha_alta_raw, fmt)
                        break
                    except ValueError:
                        continue
                else:
                    _logger.warning(
                        "No se pudo parsear fechaAlta '%s', usando now()", fecha_alta_raw
                    )

            # Spec 4.3 paso 1: buscar por codigo_unico, luego name, luego idPedidoWMS.
            # Excluir 'no_integrado' (operaciones internas que comparten el código del
            # paso WIS anterior): la anulación debe resolver al picking que integra.
            picking = request.env['stock.picking'].sudo().search(
                [('codigo_unico', '=', nombre_pedido),
                 ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))], limit=1
            )
            if not picking:
                picking = request.env['stock.picking'].sudo().search(
                    [('name', '=', nombre_pedido)], limit=1
                )
            if not picking:
                picking = request.env['stock.picking'].sudo().search(
                    [('idPedidoWMS', '=', nombre_pedido)], limit=1
                )
            if not picking:
                errores.append(f"No se encontró picking para pedido '{nombre_pedido}'.")
                continue

            # Spec 4.3 paso 1: si el tipo no acepta cancelaciones, warning y continuar.
            # FIX: usar picking_type_id (operation_type_id no existe en stock.picking).
            if not picking.picking_type_id.metodo_cancelacion_wis:
                _logger.warning(
                    "[WIS] pedidosAnulados | picking %s: tipo '%s' no tiene "
                    "metodo_cancelacion_wis. Se omite.",
                    picking.name, picking.picking_type_id.name,
                )
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'warning',
                    'modelo': 'stock.picking',
                    'texto': (
                        f"pedidosAnulados: tipo de operación "
                        f"'{picking.picking_type_id.name}' no acepta cancelaciones desde WMS."
                    ),
                    'picking_id': picking.id,
                    'resultado': 'omitido',
                    'detalle': f"Pedido WIS: {nombre_pedido}",
                })
                continue

            if picking.state == 'done':
                errores.append(
                    f"Picking '{picking.name}' ya fue validado (done), no se puede anular."
                )
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'error',
                    'modelo': 'stock.picking',
                    'texto': (
                        f"pedidosAnulados: picking {picking.name} ya validado (done). "
                        f"Requiere intervención manual."
                    ),
                    'picking_id': picking.id,
                    'resultado': 'error',
                    'detalle': f"Motivo WIS: {motivo}",
                })
                continue

            if picking.state == 'cancel' or picking.wms_estado == 'anulado':
                _logger.warning(
                    "Picking '%s' ya estaba cancelado/anulado, se omite.", picking.name
                )
                continue

            # Agrupar cantidades anuladas por producto (codigo_unico). El payload anula a
            # nivel de producto, no de línea (ver sección 6 de la spec).
            mapa_anular = {}
            for det in detalles:
                prod = det.get('producto')
                cant = det.get('cantidadAnulada', 0) or 0
                if prod and cant > 0:
                    mapa_anular[prod] = mapa_anular.get(prod, 0) + cant

            numero_interfaz = getattr(self, '_wis_numero_interfaz', 0)
            try:
                if mapa_anular:
                    # Anulación PARCIAL de demanda (puede terminar en cancelación total si
                    # todas las líneas quedan en 0).
                    self._anular_picking_parcial(
                        picking, mapa_anular, motivo, fecha_anulacion, codigo_agente,
                        detalles, pedido_data, numero_interfaz, errores)
                else:
                    # Sin cantidades informadas -> cancelación TOTAL (comportamiento histórico).
                    self._anular_picking_total(
                        picking, motivo, fecha_anulacion, codigo_agente, detalles, pedido_data)
                self._wis_marcar_aplicado(clave_aplicado)

            except Exception as e:
                _logger.exception(
                    "Error al anular picking '%s': %s", nombre_pedido, e
                )
                errores.append(f"Error en picking '{nombre_pedido}': {str(e)}")

        if errores:
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': (
                    f"pedidosAnulados: {len(errores)} error(s) "
                    f"de {len(pedidos)} pedido(s)."
                ),
                'picking_id': False,
                'resultado': 'error',
                'detalle': ' | '.join(errores),
            })
            raise ValueError(
                f"Se procesaron {len(pedidos) - len(errores)}/{len(pedidos)} pedidos. "
                f"Errores: {' | '.join(errores)}"
            )

    def _log_anulacion_error(self, picking, msg, pedido_data):
        """Registra un error de línea de anulación (VAL-02/VAL-03) sin abortar el pedido."""
        _logger.warning("[WIS] pedidosAnulados | %s", msg)
        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'error',
            'modelo': 'stock.picking',
            'texto': f"pedidosAnulados: {msg}",
            'picking_id': picking.id,
            'resultado': 'error',
            'detalle': json.dumps(pedido_data, ensure_ascii=False),
        })

    def _anular_picking_total(self, picking, motivo, fecha_anulacion, codigo_agente,
                              detalles, pedido_data):
        """Anulación TOTAL de la operación (sin cantidades parciales informadas): cancela el
        picking completo y registra el detalle. No re-notifica a WIS (skip_wms_integration)."""
        lineas_detalle_html = ""
        for det in detalles:
            prod_cod = det.get('producto', '')
            cant = det.get('cantidadAnulada', 0)
            motivo_lin = det.get('motivo', '')
            fecha_lin = det.get('fechaAlta', '')
            aplicacion = det.get('aplicacion', '')
            lineas_detalle_html += (
                f"<tr>"
                f"<td style='padding:4px 8px;'>{prod_cod}</td>"
                f"<td style='padding:4px 8px;'>{cant}</td>"
                f"<td style='padding:4px 8px;'>{motivo_lin}</td>"
                f"<td style='padding:4px 8px;'>{fecha_lin}</td>"
                f"<td style='padding:4px 8px;'>{aplicacion}</td>"
                f"</tr>"
            )
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'warning',
                'modelo': 'stock.picking',
                'texto': (
                    f"pedidosAnulados (detalle): {prod_cod} cant={cant} "
                    f"motivo='{motivo_lin}' aplicacion='{aplicacion}'"
                ),
                'picking_id': picking.id,
                'resultado': 'exito',
                'detalle': (
                    f"Producto: {prod_cod} | CantidadAnulada: {cant} | "
                    f"FechaAlta: {fecha_lin} | Aplicacion: {aplicacion} | "
                    f"CodigoAgente: {codigo_agente}"
                ),
            })

        picking.with_context(skip_wms_integration=True).write({
            'wms_estado':           'anulado',
            'wms_origen':           'anulacion',
            'wms_fecha_anulacion':  fecha_anulacion,
            'wms_motivo_anulacion': motivo,
        })
        # WIS ya canceló (anulación ENTRANTE): cancelar en Odoo SIN re-notificar a WIS.
        picking.sudo().with_context(skip_wms_integration=True).action_cancel()

        picking.sudo().message_post(
            body=Markup(
                f"<b>WMS — Pedido anulado (total)</b><br/>"
                f"Fecha de anulación: {fecha_anulacion}<br/>"
                f"Motivo agregado: {motivo}<br/>"
                f"Código agente: {codigo_agente or '—'}<br/><br/>"
                f"<table style='border-collapse:collapse; width:100%;'>"
                f"<thead><tr style='background:#f0f0f0;'>"
                f"<th style='text-align:left; padding:4px 8px;'>Producto</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Cantidad anulada</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Motivo</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Fecha</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Aplicación</th>"
                f"</tr></thead>"
                f"<tbody>{lineas_detalle_html}</tbody>"
                f"</table>"
            ),
            subtype_xmlid='mail.mt_note',
        )

        _logger.warning("Picking %s ANULADO (total) por WMS. Motivo: %s", picking.name, motivo)

        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'warning',
            'modelo': 'stock.picking',
            'texto': f"pedidosAnulados: picking {picking.name} cancelado por WMS.",
            'picking_id': picking.id,
            'resultado': 'exito',
            'detalle': (
                f"Motivo: {motivo} | Fecha anulación: {fecha_anulacion} | "
                f"Líneas: {len(detalles)} | CodigoAgente: {codigo_agente}"
            ),
            'payload_webhook': json.dumps(pedido_data, ensure_ascii=False, indent=2),
        })

        if picking.picking_type_id.conciliar_al_anular:
            productos_anulados = list(dict.fromkeys(
                det.get('producto') for det in detalles
                if det.get('producto') and (det.get('cantidadAnulada', 0) or 0) > 0
            ))
            if productos_anulados:
                _logger.info("[WIS] pedidosAnulados | conciliando %s producto(s): %s",
                             len(productos_anulados), productos_anulados)
                self._conciliar_productos_anulados(productos_anulados, picking)

    def _anular_picking_parcial(self, picking, mapa_anular, motivo, fecha_anulacion,
                                codigo_agente, detalles, pedido_data, numero_interfaz, errores):
        """Anulación PARCIAL de demanda: reduce product_uom_qty por producto (consumo
        secuencial entre moves en orden de ID), reajusta la reserva y, si toda la operación
        queda en 0, la cancela. No re-notifica a WIS (skip_wms_integration).

        Errores de línea (VAL-02/VAL-03) se loguean y se continúa con el resto (no abortan el
        pedido ni devuelven 500)."""
        def qty_proc(m):
            # Cantidad ya procesada/registrada manualmente (no anulable). En Odoo 17 lo 'hecho'
            # es la cantidad picked; lo reservado-no-picked NO cuenta como procesado.
            return m.quantity if m.picked else 0.0

        reservado_antes = sum(picking.move_ids.move_line_ids.mapped('quantity'))

        auditoria = []            # filas por producto para el chatter (sección 9)
        productos_afectados = []

        for producto_cod, cant_anular in mapa_anular.items():
            moves = picking.move_ids.filtered(
                lambda m: m.product_id.codigo_unico == producto_cod
                and m.state not in ('done', 'cancel')).sorted('id')
            if not moves:  # VAL-02
                self._log_anulacion_error(
                    picking, f"VAL-02: producto '{producto_cod}' sin move activo en "
                             f"{picking.name}.", pedido_data)
                continue

            capacidad_total = sum(max(m.product_uom_qty - qty_proc(m), 0.0) for m in moves)
            if cant_anular > capacidad_total + 1e-6:  # VAL-03 / VAL-04
                self._log_anulacion_error(
                    picking, f"VAL-03: cantidad anulada {cant_anular} supera el saldo anulable "
                             f"{capacidad_total} del producto '{producto_cod}' en {picking.name}. "
                             f"No se procesa esa línea.", pedido_data)
                continue

            original = sum(m.wis_cantidad_original or 0.0 for m in moves)
            restante = cant_anular
            for m in moves:
                if restante <= 0:
                    break
                cap = max(m.product_uom_qty - qty_proc(m), 0.0)
                aplicar = min(restante, cap)
                if aplicar <= 0:
                    continue
                # Paso 2.3/2.4: reducir demanda + acumular lo anulado. skip_wms_integration evita
                # re-notificar a WIS (la anulación vino DE WIS) y libera la reserva del move.
                m.with_context(skip_wms_integration=True).write({
                    'product_uom_qty':      m.product_uom_qty - aplicar,
                    'wis_cantidad_anulada': m.wis_cantidad_anulada + aplicar,
                })
                restante -= aplicar

            productos_afectados.append(producto_cod)
            auditoria.append({
                'producto':      producto_cod,
                'original':      original,
                'evento':        cant_anular,
                'acumulada':     sum(moves.mapped('wis_cantidad_anulada')),
                'nueva_demanda': sum(moves.mapped('product_uom_qty')),
            })

        # Decisión: re-reservar el saldo restante (libera lo anulado, mantiene reservado el resto).
        picking.with_context(skip_wms_integration=True).action_assign()

        reservado_despues = sum(picking.move_ids.move_line_ids.mapped('quantity'))
        reserva_liberada = max(reservado_antes - reservado_despues, 0.0)

        # RN-04: si todos los moves activos quedaron en 0, cancelar la operación completa.
        moves_activos = picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        cancelado = bool(moves_activos) and all(m.product_uom_qty <= 0 for m in moves_activos)
        if cancelado:
            picking.with_context(skip_wms_integration=True).write({
                'wms_estado':           'anulado',
                'wms_origen':           'anulacion',
                'wms_fecha_anulacion':  fecha_anulacion,
                'wms_motivo_anulacion': motivo,
            })
            picking.sudo().with_context(skip_wms_integration=True).action_cancel()

        # Chatter (sección 9): auditoría por producto.
        filas_html = ""
        for a in auditoria:
            filas_html += (
                f"<tr>"
                f"<td style='padding:4px 8px;'>{a['producto']}</td>"
                f"<td style='padding:4px 8px;'>{a['original']:g}</td>"
                f"<td style='padding:4px 8px;'>{a['evento']:g}</td>"
                f"<td style='padding:4px 8px;'>{a['acumulada']:g}</td>"
                f"<td style='padding:4px 8px;'>{a['nueva_demanda']:g}</td>"
                f"</tr>"
            )
        estado_txt = ("Operación CANCELADA (todas las líneas en 0)." if cancelado
                      else "Operación VIGENTE con saldo pendiente.")
        picking.sudo().message_post(
            body=Markup(
                f"<b>WMS — Anulación parcial de demanda</b><br/>"
                f"Fecha: {fecha_anulacion}<br/>"
                f"Ref. WIS (NumeroInterfazEjecucion): {numero_interfaz or '—'}<br/>"
                f"Motivo: {motivo}<br/>"
                f"Código agente: {codigo_agente or '—'}<br/>"
                f"Reserva liberada: {reserva_liberada:g}<br/>"
                f"<b>{estado_txt}</b><br/><br/>"
                f"<table style='border-collapse:collapse; width:100%;'>"
                f"<thead><tr style='background:#f0f0f0;'>"
                f"<th style='text-align:left; padding:4px 8px;'>Producto</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Cant. original</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Anulada (evento)</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Anulada (acum.)</th>"
                f"<th style='text-align:left; padding:4px 8px;'>Nueva demanda</th>"
                f"</tr></thead>"
                f"<tbody>{filas_html}</tbody>"
                f"</table>"
            ),
            subtype_xmlid='mail.mt_note',
        )

        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'warning',
            'modelo': 'stock.picking',
            'texto': (f"pedidosAnulados (parcial): picking {picking.name} "
                      f"{'cancelado (todo en 0)' if cancelado else 'con saldo vigente'}."),
            'picking_id': picking.id,
            'resultado': 'exito',
            'detalle': (
                f"Productos: {', '.join(productos_afectados) or '—'} | "
                f"Reserva liberada: {reserva_liberada:g} | NumeroInterfaz: {numero_interfaz}"
            ),
            'payload_webhook': json.dumps(pedido_data, ensure_ascii=False, indent=2),
        })

        _logger.info("[WIS] pedidosAnulados parcial | picking=%s productos=%s cancelado=%s",
                     picking.name, productos_afectados, cancelado)

        # Paso 5: conciliación (independiente de si fue parcial o total).
        if picking.picking_type_id.conciliar_al_anular and productos_afectados:
            self._conciliar_productos_anulados(
                list(dict.fromkeys(productos_afectados)), picking)

    def _handle_ajustes(self, data):
        """Spec sección 6: ajustes de stock generados por WIS sin relación a un picking.

        Por cada Ajustes[]:
        - Si TipoAjuste == config.tipo_ajuste_recuento: action_apply_inventory sobre
          stock.quant en la ubicación de existencias (spec 6.6).
        - Sino: crear picking de transferencia interna usando picking_type_ajuste_wis_id
          (entradas con CantidadMovimiento > 0) o su return_picking_type_id (salidas
          con CantidadMovimiento < 0) (spec 6.5).

        Lote/vencimiento: si Identificador != '*', se asigna al lote del move.
        Validación: skip_wms_integration=True.
        """
        from datetime import datetime

        ajustes = data.get('ajustes', []) or data
        if isinstance(ajustes, dict):
            ajustes = ajustes.get('ajustes', []) or []
        if not ajustes:
            raise ValueError("El payload no contiene ajustes.")

        # Spec 6.4: configuración obligatoria
        config = request.env['integracion_wis.integracion_wis'].sudo().search(
            [('company_id', '=', request.env.company.id)], limit=1,
        )
        if not config:
            config = request.env['integracion_wis.integracion_wis'].sudo().search([], limit=1)

        picking_type_ajuste = config.picking_type_ajuste_wis_id if config else False
        tipo_recuento = (config.tipo_ajuste_recuento or '').strip() if config else ''

        errores = []
        procesados_movimiento = 0
        procesados_recuento = 0

        for indice_ajuste, ajuste in enumerate(ajustes):
            cod_producto    = ajuste.get('producto', '')
            cant_movimiento = ajuste.get('cantidadMovimiento', 0) or 0
            tipo_ajuste     = (ajuste.get('tipoAjuste') or '').strip()
            motivo          = ajuste.get('motivo', '')
            desc_motivo     = ajuste.get('descripcionMotivo', '')
            nro_ajuste      = ajuste.get('numeroAjusteStock', 0) or 0
            fecha_real_raw  = ajuste.get('fechaRealizacion', '')
            identificador   = (ajuste.get('identificador') or '').strip()
            vencimiento     = ajuste.get('fechaVencimiento', '')

            if not cod_producto:
                errores.append("Ajuste sin producto.")
                continue

            clave_aplicado = f"ajuste:{indice_ajuste}:{nro_ajuste}:{cod_producto}"
            if self._wis_saltear_aplicado(clave_aplicado, f"ajustes {nro_ajuste} {cod_producto}"):
                continue

            # Spec 6.5 paso 1: buscar el producto
            producto = request.env['product.product'].sudo().search(
                [('codigo_unico', '=', cod_producto)], limit=1,
            )
            if not producto:
                msg = f"ajustes: producto codigo_unico='{cod_producto}' no encontrado."
                _logger.error("[WIS] %s", msg)
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'error',
                    'modelo': 'product.product',
                    'texto': msg,
                    'picking_id': False,
                    'resultado': 'error',
                    'detalle': f"NumeroAjusteStock={nro_ajuste}",
                })
                errores.append(msg)
                continue

            # Parsear fecha
            fecha_real = fields.Datetime.now()
            if fecha_real_raw:
                for fmt in ('%d/%m/%Y %H:%M', '%d/%m/%Y'):
                    try:
                        fecha_real = datetime.strptime(fecha_real_raw, fmt)
                        break
                    except ValueError:
                        continue
                else:
                    _logger.warning(
                        "[WIS] ajustes | fechaRealizacion '%s' no parseable, usando now()",
                        fecha_real_raw,
                    )

            # Un ajuste fuera de escala no se aplica sin aprobación (producción, 14-10-2026:
            # ajuste 275407, motivo «ASD», +430.970 bolsas). Queda retenido en Notificaciones WIS.
            tope = self._wis_tope_ajuste()
            if (tope and abs(cant_movimiento) > tope
                    and not getattr(self, '_wis_ajuste_aprobado', False)):
                self._wis_retenida = True
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'warning',
                    'modelo': 'product.product',
                    'texto': (f"ajustes: el ajuste {nro_ajuste} de {producto.display_name} "
                              f"({cant_movimiento:g} u.) supera el tope de {tope:g} u.; queda "
                              f"retenido, pendiente de aprobación en Notificaciones WIS."),
                    'picking_id': False,
                    'resultado': 'pendiente',
                    'detalle': f"NumeroAjusteStock={nro_ajuste} | Motivo: {desc_motivo or motivo or '—'}",
                })
                continue

            # Spec 6.3: si TipoAjuste coincide con recuento físico → action_apply_inventory.
            es_recuento = bool(tipo_recuento) and (tipo_ajuste == tipo_recuento)

            if es_recuento:
                try:
                    self._aplicar_recuento_fisico(
                        producto=producto,
                        cant_movimiento=cant_movimiento,
                        nro_ajuste=nro_ajuste,
                        desc_motivo=desc_motivo,
                        config=config,
                    )
                    procesados_recuento += 1
                    self._wis_marcar_aplicado(clave_aplicado)
                except Exception as e:
                    _logger.exception(
                        "[WIS] ajustes | error en recuento físico de %s: %s",
                        producto.display_name, e,
                    )
                    errores.append(
                        f"Recuento físico {producto.display_name}: {str(e)}"
                    )
                continue

            # Spec 6.5: ajuste de movimiento (caso general)
            if not picking_type_ajuste:
                msg = (
                    f"ajustes: picking_type_ajuste_wis_id no configurado en "
                    f"integracion_wis. Ajuste NumeroAjusteStock={nro_ajuste} sin procesar."
                )
                _logger.error("[WIS] %s", msg)
                self._ilog({
                    'fecha': fields.Datetime.now(),
                    'nivel': 'error',
                    'modelo': 'integracion_wis.integracion_wis',
                    'texto': msg,
                    'picking_id': False,
                    'resultado': 'error',
                    'detalle': json.dumps(ajuste, ensure_ascii=False, indent=2),
                })
                errores.append(msg)
                continue

            # Spec 6.5 paso 2: determinar tipo de operación según signo
            if cant_movimiento > 0:
                tipo_op = picking_type_ajuste
            else:
                tipo_op = picking_type_ajuste.return_picking_type_id
                if not tipo_op:
                    msg = (
                        f"ajustes: picking_type_ajuste_wis_id '{picking_type_ajuste.name}' "
                        f"sin return_picking_type_id configurado para salidas."
                    )
                    _logger.error("[WIS] %s", msg)
                    errores.append(msg)
                    continue

            try:
                self._crear_picking_ajuste(
                    producto=producto,
                    cant_abs=abs(cant_movimiento),
                    tipo_op=tipo_op,
                    nro_ajuste=nro_ajuste,
                    desc_motivo=desc_motivo,
                    motivo=motivo,
                    fecha_real=fecha_real,
                    identificador=identificador,
                    vencimiento=vencimiento,
                    tipo_ajuste_wis=tipo_ajuste,
                )
                procesados_movimiento += 1
                self._wis_marcar_aplicado(clave_aplicado)
            except Exception as e:
                _logger.exception(
                    "[WIS] ajustes | error creando picking de ajuste para %s: %s",
                    producto.display_name, e,
                )
                errores.append(
                    f"Ajuste {producto.display_name} ({nro_ajuste}): {str(e)}"
                )

        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'info' if not errores else 'warning',
            'modelo': 'integracion_wis.integracion_wis',
            'texto': (
                f"ajustes: procesados {procesados_movimiento} movimiento(s) y "
                f"{procesados_recuento} recuento(s); errores={len(errores)}."
            ),
            'picking_id': False,
            'resultado': 'exito' if not errores else 'error',
            'detalle': ' | '.join(errores) if errores else '',
            'payload_webhook': json.dumps(data, ensure_ascii=False, indent=2),
        })

        if errores:
            raise ValueError(
                f"ajustes: {len(errores)} con error de {len(ajustes)} total. "
                f"{' | '.join(errores)}"
            )

    def _wis_tope_ajuste(self):
        valor = request.env['ir.config_parameter'].sudo().get_param('integracion_wis.ajuste_tope_unidades', '5000')
        try:
            return float(valor or 0)
        except ValueError:
            return 0.0

    def _aplicar_recuento_fisico(self, producto, cant_movimiento, nro_ajuste, desc_motivo, config):
        """Spec 6.6: ajuste directo sobre stock.quant vía action_apply_inventory.

        La ubicación de existencias se toma de config.ubicacionesAConsultar (la primera
        configurada). Si no hay ubicación configurada, se busca el quant principal del
        producto en ubicaciones internas.
        """
        ubicacion = False
        if config and config.ubicacionesAConsultar:
            ubicacion = config.ubicacionesAConsultar[0]

        quant = False
        if ubicacion:
            quant = request.env['stock.quant'].sudo().search([
                ('product_id', '=', producto.id),
                ('location_id', '=', ubicacion.id),
            ], limit=1)
        if not quant:
            # Fallback: tomar el quant del producto en alguna ubicación interna.
            quant = request.env['stock.quant'].sudo().search([
                ('product_id', '=', producto.id),
                ('location_id.usage', '=', 'internal'),
            ], limit=1)

        if quant:
            cant_actual = quant.quantity
            cant_nueva = cant_actual + cant_movimiento
            if cant_nueva < 0:
                _logger.warning(
                    "[WIS] ajustes | recuento físico genera stock negativo para %s "
                    "(actual=%s + delta=%s = %s)",
                    producto.display_name, cant_actual, cant_movimiento, cant_nueva,
                )
            quant.sudo().inventory_quantity = cant_nueva
            quant.sudo().action_apply_inventory()
        else:
            # Si no existe quant, crear uno en la ubicación configurada.
            if not ubicacion:
                raise ValueError(
                    f"Recuento físico para {producto.display_name}: sin quant existente "
                    f"y sin ubicación de existencias configurada en integracion_wis."
                )
            quant = request.env['stock.quant'].sudo().create({
                'product_id': producto.id,
                'location_id': ubicacion.id,
                'inventory_quantity': cant_movimiento,
            })
            quant.sudo().action_apply_inventory()

        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'info',
            'modelo': 'stock.quant',
            'texto': (
                f"ajustes (recuento físico): {producto.display_name} "
                f"delta={cant_movimiento} (NumeroAjusteStock={nro_ajuste})"
            ),
            'picking_id': False,
            'resultado': 'exito',
            'detalle': f"Motivo: {desc_motivo}",
        })

    def _crear_picking_ajuste(self, producto, cant_abs, tipo_op, nro_ajuste, desc_motivo,
                              motivo, fecha_real, identificador, vencimiento, tipo_ajuste_wis):
        """Spec 6.5 paso 3: crea y valida un picking de ajuste (entrada o salida)
        usando el tipo_op pasado por argumento.
        """
        from datetime import datetime

        origin = f"WIS-AJ-{nro_ajuste}"
        if desc_motivo:
            origin = f"{origin} - {desc_motivo}"

        # Punto 4: partner_id de la company es requerido para que el compute de
        # l10n_latam_document_type_id se dispare (depende de partner_id + punto_emision_id).
        company = tipo_op.company_id or request.env.company
        partner_fallback = company.partner_id.id if company and company.partner_id else False

        picking = request.env['stock.picking'].sudo().create({
            'picking_type_id': tipo_op.id,
            'location_id':     tipo_op.default_location_src_id.id,
            'location_dest_id': tipo_op.default_location_dest_id.id,
            'origin':          origin,
            'scheduled_date':  fecha_real,
            'partner_id':      partner_fallback,
            # Punto 2: tipo de evento WIS que generó este picking.
            'wms_origen':      'ajuste',
        })

        move = request.env['stock.move'].sudo().create({
            'name':            producto.display_name,
            'picking_id':      picking.id,
            'product_id':      producto.id,
            'product_uom':     producto.uom_id.id,
            'product_uom_qty': cant_abs,
            'location_id':     tipo_op.default_location_src_id.id,
            'location_dest_id': tipo_op.default_location_dest_id.id,
        })

        # Lote / vencimiento (spec 6.5 paso 3)
        lote_id = False
        if identificador and identificador != '*' and producto.tracking in ('lot', 'serial'):
            lote = request.env['stock.lot'].sudo().search([
                ('name', '=', identificador),
                ('product_id', '=', producto.id),
                ('company_id', '=', picking.company_id.id),
            ], limit=1)
            if not lote:
                lote_vals = {
                    'name': identificador,
                    'product_id': producto.id,
                    'company_id': picking.company_id.id,
                }
                if vencimiento:
                    try:
                        lote_vals['expiration_date'] = datetime.strptime(vencimiento, '%d/%m/%Y')
                    except ValueError:
                        _logger.warning(
                            "[WIS] ajustes | vencimiento '%s' no parseable para lote %s",
                            vencimiento, identificador,
                        )
                lote = request.env['stock.lot'].sudo().create(lote_vals)
            lote_id = lote.id

        picking.with_context(skip_wms_integration=True).sudo().action_confirm()
        picking.with_context(skip_wms_integration=True).sudo().action_assign()

        # Punto 4: forzar el cómputo de l10n_latam_document_type_id ahora que el picking
        # tiene partner_id + picking_type_id (los onchange de vista no se disparan en create()).
        picking.sudo()._wis_complete_document_type()

        # Si el move tiene move_line, asignar lote y cantidad; sino, crearla.
        if move.move_line_ids:
            for ml in move.move_line_ids.sorted('id'):
                ml_vals = {'quantity': cant_abs}
                if lote_id:
                    ml_vals['lot_id'] = lote_id
                ml.sudo().write(ml_vals)
                cant_abs = 0
        if cant_abs > 0:
            ml_vals = {
                'move_id': move.id,
                'product_id': producto.id,
                'product_uom_id': producto.uom_id.id,
                'location_id': move.location_id.id,
                'location_dest_id': move.location_dest_id.id,
                'quantity': cant_abs,
                'picking_id': picking.id,
            }
            if lote_id:
                ml_vals['lot_id'] = lote_id
            request.env['stock.move.line'].sudo().create(ml_vals)

        res = picking.with_context(
            skip_wms_integration=True,
            skip_backorder=True,
        ).sudo().button_validate()
        if isinstance(res, dict) and res.get('res_model') == 'stock.backorder.confirmation':
            backorder_wiz = (
                request.env['stock.backorder.confirmation']
                .with_context(**res.get('context', {}))
                .sudo()
                .create({})
            )
            backorder_wiz.process_cancel_backorder()

        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'info',
            'modelo': 'stock.picking',
            'texto': (
                f"ajustes (movimiento): picking {picking.name} validado "
                f"({tipo_op.name}, producto={producto.display_name}, qty={move.product_uom_qty})."
            ),
            'picking_id': picking.id,
            'resultado': 'exito',
            'detalle': (
                f"NumeroAjusteStock={nro_ajuste} | Motivo={motivo} | "
                f"DescMotivo={desc_motivo} | TipoAjuste WIS='{tipo_ajuste_wis}' | "
                f"Identificador='{identificador}'"
            ),
        })

    def _handle_consulta_stock(self, data):
        pass

    def _handle_almacenamiento(self, data):
        """Spec sección 5: WIS guardó físicamente la mercadería en depósito.

        Corresponde al movimiento interno Entrada → Existencias. Llega después del
        confirmacionRecepcion correspondiente — el picking de recepción ya estará
        validado (state=done).

        Paso 1: buscar el picking de recepción (IMPO) por Serializado / name.
        Paso 2: obtener la OC desde purchase_id; buscar el picking interno (INT)
                relacionado con esa OC en estado pendiente.
        Paso 3: mapear cantidades por producto y asignar lotes desde Identificador
                / Vencimiento.
        Paso 4: validar el picking interno con skip_wms_integration=True (sin
                backorder; la diferencia es crossdocking).
        """
        from datetime import datetime

        serializado    = data.get('serializado', '') or data.get('numeroSerializado', '')
        codigo_agente  = data.get('codigoAgente', '')
        detalles       = data.get('detalles', []) or []

        if not serializado:
            raise ValueError("Almacenamiento sin 'serializado' / 'numeroSerializado'.")
        if not detalles:
            raise ValueError(f"Almacenamiento '{serializado}' sin detalles.")

        # Todos los logs de este almacenamiento se identifican por el código de la recepción.
        self._wis_codigo_actual = serializado

        # Paso 1: buscar picking de recepción
        # Excluir 'no_integrado' (operaciones internas que comparten el código del paso
        # WIS anterior): el almacenamiento debe resolver al picking que integra.
        picking_imp = request.env['stock.picking'].sudo().search(
            [('codigo_unico', '=', serializado),
             ('wms_estado', 'not in', ('sin_enviar', 'no_integrado'))], limit=1
        )
        if not picking_imp:
            picking_imp = request.env['stock.picking'].sudo().search(
                [('name', '=', serializado)], limit=1
            )
        if not picking_imp:
            msg = f"almacenamiento: no se encontró picking de recepción para '{serializado}'."
            _logger.error("[WIS] %s", msg)
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': msg,
                'picking_id': False,
                'resultado': 'error',
                'detalle': f"CodigoAgente: {codigo_agente}",
                'payload_webhook': json.dumps(data, ensure_ascii=False, indent=2),
            })
            raise ValueError(msg)

        if picking_imp.state != 'done':
            msg = (
                f"almacenamiento: picking de recepción '{picking_imp.name}' está en "
                f"state='{picking_imp.state}', se espera 'done'."
            )
            _logger.error("[WIS] %s", msg)
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': msg,
                'picking_id': picking_imp.id,
                'resultado': 'error',
                'detalle': f"State actual: {picking_imp.state}",
            })
            raise ValueError(msg)

        # Paso 2: obtener grupo de abastecimiento y picking interno.
        # Usamos group_id (procurement group) en lugar de purchase_id: stock.picking.purchase_id
        # es un related no-stored (move_ids.purchase_line_id.order_id) que no resuelve cuando los
        # moves del INT chained no heredaron purchase_line_id de su move_orig. group_id en cambio
        # se propaga toda la cadena IMPO→INT.
        group = picking_imp.group_id
        purchase = picking_imp.purchase_id  # solo para mensajes de log
        Picking = request.env['stock.picking'].sudo()
        loc_dest = picking_imp.location_dest_id.id
        # "Lo que se está enviando" = el código WIS del serializado. El interno de guardado adquiere
        # el codigo_unico de la recepción, que normalmente ES el serializado; se contemplan ambos
        # por si la recepción se resolvió por `name` (su código propio puede diferir del serializado).
        codigos_match = [c for c in {serializado, picking_imp.codigo_unico} if c]

        # Lookup PRIMARIO (garantía dura): el/los interno(s) cuyo `codigo_unico` ES el que se está
        # enviando. El código MANDA sobre group_id/ubicación: en flujos ruteados el movimiento de
        # guardado no siempre está en el mismo procurement group de la recepción ni arranca en su
        # ubicación dest, así que esos NO se usan como filtro duro (agarraban el picking equivocado),
        # solo para DESEMPATAR. Contrastar el código es lo que evita validar por error un crosspick
        # de otro pedido (código W-P-…) o una operación de mercadería preparada. Incluye 'done'
        # porque el almacenamiento puede llegar después de que la cascada validó el interno.
        picking_int = request.env['stock.picking']
        if codigos_match:
            candidatos = Picking.search([
                ('picking_type_id.code', '=', 'internal'),
                ('codigo_unico', 'in', codigos_match),
                ('state', '!=', 'cancel'),
            ], order='id desc')
            if len(candidatos) > 1:
                # Desempate: el movimiento de guardado real arranca en la Entrada de la recepción.
                preferidos = candidatos.filtered(lambda p: p.location_id.id == loc_dest)
                picking_int = (preferidos or candidatos)[:1]
            else:
                picking_int = candidatos[:1]

        # FALLBACK SIN código: el interno aún no adquirió `codigo_unico` (propagación pendiente / E2E).
        # Se RESTRINGE a internos sin código o con el de la recepción — NUNCA uno con código ajeno
        # (W-P- de otro pedido) — para no validar por error una operación de mercadería preparada /
        # despacho. Estados abiertos (sin 'done') para no tocar un interno ajeno ya validado.
        if not picking_int and group:
            picking_int = Picking.search([
                ('group_id', '=', group.id),
                ('picking_type_id.code', '=', 'internal'),
                ('codigo_unico', 'in', [False, ''] + codigos_match),
                ('state', 'in', ('waiting', 'confirmed', 'assigned')),
                ('location_id', '=', loc_dest),
            ], order='id desc')[:1]

        if not picking_int:
            picking_int = picking_imp.move_ids.move_dest_ids.picking_id.filtered(
                lambda p: p.picking_type_id.code == 'internal'
                and (not p.codigo_unico or p.codigo_unico in codigos_match)
                and p.state in ('waiting', 'confirmed', 'assigned')
                and p.location_id.id == loc_dest
            ).sorted('id')[-1:]

        if not picking_int:
            ref = purchase.name if purchase else (group.name if group else '—')
            msg = (
                f"almacenamiento: no se encontró picking interno (Entrada→Existencias) para "
                f"la recepción '{picking_imp.name}' (ref '{ref}'), ni por group_id ni por la "
                f"cadena de movimientos."
            )
            _logger.error("[WIS] %s", msg)
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': msg,
                'picking_id': picking_imp.id,
                'resultado': 'error',
                'detalle': f"Grupo: {group.name if group else '(vacío)'} | Recepción: {picking_imp.name}",
            })
            raise ValueError(msg)

        # Si el interno correcto (mismo codigo_unico) ya fue validado por la cascada antes de
        # llegar el almacenamiento, NO se re-procesan cantidades ni se re-valida: solo se registra
        # el log en el picking CORRECTO (identificado por código), para dejar traza sin efectos.
        if picking_int.state == 'done':
            _logger.info(
                "[WIS] almacenamiento | picking interno %s (codigo_unico=%s) ya estaba 'done'; "
                "se registra el log sin re-procesar.", picking_int.name, picking_int.codigo_unico,
            )
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'info',
                'modelo': 'stock.picking',
                'texto': (
                    f"almacenamiento: picking interno {picking_int.name} ya validado "
                    f"(recepción origen: {picking_imp.name}); log registrado sin re-procesar."
                ),
                'picking_id': picking_int.id,
                'resultado': 'exito',
                'detalle': f"State: done | Código: {picking_int.codigo_unico or '—'}",
                'payload_webhook': json.dumps(data, ensure_ascii=False, indent=2),
            })
            return

        # Paso 3: mapear cantidades por producto y asignar lotes/vencimientos
        cant_por_codigo = {}
        lote_por_codigo = {}
        venc_por_codigo = {}
        for det in detalles:
            cod = det.get('producto', '')
            cant = det.get('cantidadAlmacenada', 0) or 0
            identificador = (det.get('identificador') or '').strip()
            vencimiento = det.get('vencimiento', '')
            if not cod or cant <= 0:
                continue
            cant_por_codigo[cod] = cant_por_codigo.get(cod, 0) + cant
            if identificador and identificador != '*':
                # Si llega más de una línea por producto con distintos identificadores,
                # se queda con el primero (el handler de spec 5 no contempla split por lote).
                lote_por_codigo.setdefault(cod, identificador)
            if vencimiento:
                venc_por_codigo.setdefault(cod, vencimiento)

        # Procesar moves del picking interno en orden ascendente de id (spec 5.4 paso 3).
        moves_int = picking_int.move_ids.sorted('id')
        avisos = []
        for move in moves_int:
            cod_prod = move.product_id.codigo_unico
            cant_alm = cant_por_codigo.get(cod_prod, 0)
            if cant_alm <= 0:
                # Producto no presente en este almacenamiento — se deja qty_done=0
                # (la conciliación con la recepción es crossdocking, spec 5.4 paso 4).
                continue

            if cant_alm > move.product_uom_qty:
                _logger.warning(
                    "[WIS] almacenamiento | %s: cantidad %s supera demanda %s en move %s. "
                    "Se trunca al máximo.",
                    cod_prod, cant_alm, move.product_uom_qty, move.id,
                )
                avisos.append(
                    f"{cod_prod}: almacenado={cant_alm} > demanda={move.product_uom_qty}"
                )
                cant_alm = move.product_uom_qty

            # Resolver lote si el producto maneja tracking y llegó identificador
            lote_id = False
            lote_codigo = lote_por_codigo.get(cod_prod)
            venc_str = venc_por_codigo.get(cod_prod)
            if lote_codigo and move.product_id.tracking in ('lot', 'serial'):
                lote = request.env['stock.lot'].sudo().search([
                    ('name', '=', lote_codigo),
                    ('product_id', '=', move.product_id.id),
                    ('company_id', '=', picking_int.company_id.id),
                ], limit=1)
                if not lote:
                    lote_vals = {
                        'name': lote_codigo,
                        'product_id': move.product_id.id,
                        'company_id': picking_int.company_id.id,
                    }
                    if venc_str:
                        try:
                            lote_vals['expiration_date'] = datetime.strptime(venc_str, '%d/%m/%Y')
                        except ValueError:
                            _logger.warning(
                                "[WIS] almacenamiento | vencimiento '%s' no parseable para lote %s",
                                venc_str, lote_codigo,
                            )
                    lote = request.env['stock.lot'].sudo().create(lote_vals)
                lote_id = lote.id

            # Asignar cantidades a las move_lines
            cant_restante = cant_alm
            for ml in move.move_line_ids.sorted('id'):
                if cant_restante <= 0:
                    ml.sudo().quantity = 0
                    continue
                capacidad = ml.quantity_product_uom or move.product_uom_qty
                asignar = min(capacidad, cant_restante)
                update_vals = {'quantity': asignar}
                if lote_id:
                    update_vals['lot_id'] = lote_id
                ml.sudo().write(update_vals)
                cant_restante -= asignar

            # Si no había move_line pero hay que asignar, crear una.
            if not move.move_line_ids and cant_restante > 0:
                ml_vals = {
                    'move_id': move.id,
                    'product_id': move.product_id.id,
                    'product_uom_id': move.product_uom.id,
                    'location_id': move.location_id.id,
                    'location_dest_id': move.location_dest_id.id,
                    'quantity': cant_restante,
                    'picking_id': picking_int.id,
                }
                if lote_id:
                    ml_vals['lot_id'] = lote_id
                request.env['stock.move.line'].sudo().create(ml_vals)

        # Punto 2: marcar origen WIS y propagar location/panel si vienen en payload.
        almacen_vals = {'wms_origen': 'almacenamiento'}
        wis_loc = data.get('locationID') or data.get('LocationID') or data.get('location_id')
        wis_panel = data.get('panelID') or data.get('PanelID') or data.get('panel_id')
        if wis_loc:
            almacen_vals['wis_location_id'] = str(wis_loc)
        if wis_panel:
            almacen_vals['wis_panel_id'] = str(wis_panel)
        picking_int.with_context(skip_wms_integration=True).sudo().write(almacen_vals)

        # Punto 4: autocompletar document_type antes de validar (si aplica CFE).
        picking_int.sudo()._wis_complete_document_type()

        # Paso 4: validar el picking interno (sin backorder)
        try:
            if picking_int.state in ('waiting', 'confirmed'):
                picking_int.sudo().action_assign()
            res = picking_int.with_context(
                skip_wms_integration=True,
                skip_backorder=True,
            ).sudo().button_validate()
            if isinstance(res, dict) and res.get('res_model') == 'stock.backorder.confirmation':
                backorder_wiz = (
                    request.env['stock.backorder.confirmation']
                    .with_context(**res.get('context', {}))
                    .sudo()
                    .create({})
                )
                backorder_wiz.process_cancel_backorder()
        except Exception as e:
            _logger.exception(
                "[WIS] almacenamiento | error al validar picking interno %s: %s",
                picking_int.name, e,
            )
            self._ilog({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': (
                    f"almacenamiento: error validando picking interno {picking_int.name}"
                ),
                'picking_id': picking_int.id,
                'resultado': 'error',
                'detalle': str(e),
                'payload_webhook': json.dumps(data, ensure_ascii=False, indent=2),
            })
            raise

        self._ilog({
            'fecha': fields.Datetime.now(),
            'nivel': 'info',
            'modelo': 'stock.picking',
            'texto': (
                f"almacenamiento: picking interno {picking_int.name} validado "
                f"(recepción origen: {picking_imp.name}, ref: {purchase.name or (group.name if group else '—')})."
            ),
            'picking_id': picking_int.id,
            'resultado': 'exito',
            'detalle': (
                f"Productos almacenados: {len(cant_por_codigo)} | "
                f"Avisos: {' | '.join(avisos) if avisos else 'ninguno'}"
            ),
            'payload_webhook': json.dumps(data, ensure_ascii=False, indent=2),
        })

    def _handle_confirmacion_produccion(self, data):
        pass

    def _handle_test(self, data):
        pass