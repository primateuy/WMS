from odoo import models, fields, api, tools, _
from odoo.exceptions import ValidationError
import json
import logging
import re
import threading
import time
_logger = logging.getLogger(__name__)

# Mensajes con los que WIS contesta 400 en `/ConsultaDeStock/GetData` y que NO
# son errores: ver `_consulta_stock_request`.
MSG_WIS_SIN_STOCK = "No se encontró stock para los filtros enviados."
MSG_WIS_PRODUCTO_NO_EXISTE = "ProductoNoExiste"


# HTTP que no dicen nada del producto: credenciales, límite de pedidos o WIS caído.
# Un 400 o un 500 sí pueden ser por el producto y se aíslan de a uno.
HTTP_ERROR_GENERAL = {401, 403, 408, 429, 502, 503, 504}


class WisErrorGeneral(ValidationError):
    """WIS no atendió el pedido por algo que no es de los productos enviados.

    Credenciales rechazadas, timeout, conexión caída, WIS fuera de servicio.
    No tiene sentido reintentar producto por producto —todos fallan igual y es
    una llamada más por cada uno—, ni marcar los productos como fallados: se
    corta el envío y la cola lo vuelve a intentar en la próxima corrida.

    Hereda de ValidationError para que quien ya atrapa ese error siga igual.
    """


class WisTimeout(WisErrorGeneral):
    """WIS recibió el pedido y no contestó a tiempo.

    No es «no llegó»: lo más probable es que WIS lo siga procesando. Reenviarlo
    enseguida le carga el mismo trabajo dos veces, que es como un envío pesado
    termina saturando a WIS. Quien lo atrapa espera antes de volver a mandarlo.
    """


# Identificador que WIS adjunta a sus errores no controlados («consulte con
# sistemas indicando el LogId»): es lo que hay que pasarles para que lo busquen.
_RE_LOG_ID_WIS = re.compile(r'"LogI[Dd]"\s*:\s*"([^"]+)"')


def log_id_wis(texto):
    """El LogID de un error de WIS, o False si no trae."""
    encontrado = _RE_LOG_ID_WIS.search(texto or '')
    return encontrado.group(1) if encontrado else False


# Escalones de la pausa general ante WIS sin responder: 1.ª falla seguida, 2.ª, 3.ª o más.
PAUSA_WIS_MINUTOS = (5, 15, 60)
# Largos máximos que acepta /Agente/CreateOrUpdate: un valor más largo hace que WIS rechace
# el alta entera con un 400 (producción, 17-12-2026: «Colonia Del Sacramento» tiene 22).
# WIS valida el largo en caracteres pero lo guarda en bytes: «LAS FLORES - ESTACIÓ» tiene 20
# caracteres y 21 bytes, y el alta termina en un 500 sin explicación. Se recorta por bytes UTF-8.
WIS_AGENTE_DIRECCION_MAX = 100
WIS_AGENTE_LOCALIDAD_MAX = 20


def _recortar_bytes(texto, maximo):
    """Recorta a `maximo` bytes UTF-8 sin partir un carácter."""
    return (texto or '').encode('utf-8')[:maximo].decode('utf-8', 'ignore')
TIMEOUT_API_POR_DEFECTO = 60
TIMEOUT_OPERACIONES_POR_DEFECTO = 120
# Corte que se supone cuando el servidor no corta (sin workers, o límites en 0).
CORTE_ODOO_POR_DEFECTO = 240
# Resguardo entre el fin de la corrida de una cola y el corte de Odoo.
MARGEN_CORRIDA = 40
# Lo mínimo que una corrida de cola sigue empezando envíos (ver `_presupuesto_corrida`).
PRESUPUESTO_MINIMO = 20


def corte_odoo():
    """Segundos de reloj tras los que Odoo mata un proceso en este servidor.

    Sale de la configuración del servidor, no de un valor fijo: con `workers`, Odoo mata
    una petición al pasar `limit_time_real` y un cron al pasar `limit_time_real_cron`
    (-1 = el mismo que las peticiones, 0 = sin corte). Se toma el menor, porque el
    tiempo de espera de WIS lo usan tanto las colas como los envíos desde una pantalla.
    Sin workers Odoo no corta: se supone `CORTE_ODOO_POR_DEFECTO`.
    """
    real = (tools.config.get('limit_time_real') or 0) if tools.config.get('workers') else 0
    cron = tools.config.get('limit_time_real_cron', -1)
    if cron == -1:
        cron = real
    cortes = [c for c in (real, cron) if c and c > 0]
    return min(cortes) if cortes else CORTE_ODOO_POR_DEFECTO


def limite_corrida_cron():
    """Hasta dónde puede llegar una corrida de cola sin que Odoo la mate, con margen.
    Las colas no empiezan un envío que no alcance a terminar antes."""
    return corte_odoo() - MARGEN_CORRIDA


def timeout_maximo():
    """El tiempo de espera de WIS más largo que se puede configurar: un envío que arranca
    al final del presupuesto mínimo todavía termina antes del límite de la corrida."""
    return limite_corrida_cron() - PRESUPUESTO_MINIMO


class ErrorConsultaStockWIS(ValidationError):
    """Error de verdad al consultar stock. Lleva la traza del request."""

    def __init__(self, traza):
        self.traza = traza
        super().__init__(traza.get('mensaje') or _("Error consultando el stock de WIS."))
import datetime;
import requests;
import hashlib;
import random;


class IntegracionWIS(models.Model):
    _name = 'integracion_wis.integracion_wis'
    _description = 'Configuración de la API de WIS para la correcta integración'
    _check_company_auto = True

    client_id = fields.Char(
        string="Cliente ID",
        required=True
    )

    empresa_id = fields.Integer(
        string="ID de Empresa en WIS",
        required=True
    )

    url_access_token = fields.Char(
        string="URL ACCESS TOKEN",
        required=True
    )
    
    client_secret = fields.Char(
        string="Client Secret",
        required=True
    )
    
    apiLink = fields.Char(
        string='Enlace de la API',
        help='Enlace base de la API de WIS para realizar las solicitudes',
        required=True,
    )

   

    token = fields.Char(
        string='api token'
    )

    expiracionToken = fields.Datetime(string="Fecha de expiración del token")


    company_id = fields.Many2one(
        'res.company',
        string='Compañía',
        default=lambda self: self.env.company,
        required=True,
        ondelete='cascade',
        help='Compañía para la cual se configura la integración con WIS'
    )

    ubicacionesAConsultar = fields.Many2many(
    'stock.location',
    string='Ubicaciones a Consultar',
    domain=[('usage', '=', 'internal')])
    
    diferenciaMinima = fields.Integer(
        string='Diferencia Mínima',
        default=1,
        help='Diferencia mínima para registrar un ajuste de stock.'
    )

    ubicacionReponerStock = fields.Many2one('stock.location', string='Ubicación para Reponer Stock', domain=[('usage', '=', 'internal')])
    campo_stock_wis = fields.Selection(
        [('stockGeneral', 'Stock general (disponible + camiones, bloqueados y otros)'),
         ('stockDisponible', 'Stock disponible')],
        string='Qué stock de WIS se compara', default='stockGeneral', required=True,
        help="Los dos los devuelve /ConsultaDeStock/GetData. 'General' incluye lo "
             "que está en camiones, bloqueado y otros estados; 'Disponible' es "
             "sólo lo que se puede usar. Cuál corresponde depende de qué "
             "representa la ubicación de Odoo contra la que se concilia.",
    )

    ultima_sync_productos = fields.Datetime(
        string='Última sincronización de productos',
        readonly=True,
        help='Inicio de la última conciliación de productos que terminó. La siguiente manda '
             'sólo los productos modificados después de esta fecha.',
    )
    productos_rechazados_wis = fields.Text(
        string='Productos rechazados por WIS', readonly=True,
        help='Productos que WIS rechazó y todavía no se corrigieron, con el motivo (JSON: id → '
             'motivo). No se vuelven a mandar hasta que se modifiquen: reenviar el mismo dato no '
             'lo arregla. Al corregirlos entran solos en la próxima conciliación y, si WIS los '
             'acepta, salen de esta lista. Forum, nov-2026: 12 productos con «ProductoEmpresa: '
             'El valor está asignado a otro producto».',
    )

    comunicacion_activa = fields.Boolean(
        string='Comunicación con WIS habilitada',
        default=True,
        help='Si está deshabilitada, Odoo se comporta con su lógica por defecto sin enviar '
             'ninguna comunicación al WMS. Los crons, triggers automáticos y botones '
             'manuales de integración quedan inactivos.',
    )

    # ---------------------------------------------------------------------
    # Integración de productos: rendimiento y control
    # ---------------------------------------------------------------------
    chunk_size_productos = fields.Integer(
        string='Productos por lote',
        default=200,
        help='Cantidad de productos que viajan en cada llamada a '
             '/Producto/CreateOrUpdate. Más grande = menos llamadas HTTP, pero '
             'payloads más pesados. 200 es el valor probado.',
    )

    verificar_barcode_existente = fields.Boolean(
        string='Verificar existencia de códigos de barras',
        default=True,
        help='Antes de enviar un código de barras consulta a WIS si ya existe, '
             'para decidir entre alta (A) y sustitución (S). Es un round-trip '
             'HTTP por código: en integraciones masivas domina el tiempo total. '
             'Si se desactiva, se envía siempre como alta y solo se verifica en '
             'el reintento individual cuando el lote falla.',
    )

    cola_productos_por_corrida = fields.Integer(
        string='Variantes por corrida del cron',
        default=500,
        help='Máximo de variantes que el cron de integración en segundo plano '
             'procesa en cada ejecución.',
    )

    cola_max_intentos = fields.Integer(
        string='Reintentos máximos en la cola',
        default=5,
        help='Cuántas veces la cola reintenta sola una variante que WIS rechazó. '
             'Agotados los intentos queda Pendiente con error, en rojo, y sale '
             'sólo con «Reintentar» o con el botón del producto. Los errores '
             'generales (credenciales, conexión) no cuentan como intento.',
    )

    reintentar_errores_datos = fields.Boolean(
        string='Reintentar solos los rechazos de WIS',
        default=False,
        help='Si está activo, un producto u operación que WIS rechaza por sus datos se '
             'reintenta solo, cada 15 minutos, hasta los reintentos máximos. Apagado '
             '(recomendado por WIS) queda con error y sale sólo con «Reintentar»: '
             'reenviar el mismo dato no lo corrige y le suma carga a WIS. Los problemas '
             'de conexión y los timeouts se reintentan siempre, con espera.',
    )

    timeout_api = fields.Integer(
        string='Tiempo de espera de WIS (s)',
        default=TIMEOUT_API_POR_DEFECTO,
        help='Cuánto espera Odoo la respuesta de WIS en cada llamada (productos, '
             'códigos de barras, consultas). Pasado ese tiempo el envío queda «sin '
             'confirmar» y no se reenvía enseguida.',
    )

    timeout_api_operaciones = fields.Integer(
        string='Tiempo de espera de recepciones y pedidos (s)',
        default=TIMEOUT_OPERACIONES_POR_DEFECTO,
        help='Igual que el anterior, para recepciones, pedidos y devoluciones: una '
             'recepción de cientos de líneas tarda en WIS bastante más que un producto. '
             'El máximo sale del corte de procesos que tiene configurado el servidor de '
             'Odoo, menos 60 s de margen (con un corte de 480 s, 420 s).',
    )

    espera_timeout_minutos = fields.Integer(
        string='Espera tras un timeout (min)',
        default=30,
        help='Después de un timeout la operación no se reenvía hasta pasado este '
             'tiempo, para que WIS termine de procesar lo que ya recibió.',
    )

    pausa_hasta = fields.Datetime(
        string='Envíos a WIS en pausa hasta', readonly=True, copy=False,
        help='WIS no respondió (timeout, caído, sobrecargado): las colas no le mandan '
             'nada hasta esta hora. Cada falla seguida alarga la pausa (5, 15, 60 min); '
             'el primer envío que sale bien la levanta.',
    )

    pausa_fallos = fields.Integer(
        string='Fallas seguidas de WIS', readonly=True, copy=False, default=0)

    bloquear_oc_sin_integrar = fields.Boolean(
        string='Bloquear confirmación de OC con variantes sin integrar',
        default=False,
        help='Si está activo, no se puede confirmar una Orden de Compra cuya '
             'recepción va a WIS mientras tenga variantes sin integrar. '
             'Si está inactivo (default) solo se muestra una advertencia con la '
             'acción "Integrar ahora".',
    )

    exigir_integracion_oc = fields.Boolean(
        string='Exigir integración a todo producto almacenable de la OC',
        default=False,
        help='Por defecto solo se consideran pendientes las variantes marcadas '
             'con "Integración con WMS" (en la variante o en su plantilla). '
             'Con esta opción activa, cualquier producto almacenable de una OC '
             'cuya recepción vaya a WIS y no tenga código WIS se considera '
             'pendiente de integración.',
    )

    # Webhook ajustes (spec sección 6.4)
    picking_type_ajuste_wis_id = fields.Many2one(
        'stock.picking.type',
        string='Tipo de operación para ajustes WIS',
        help='Tipo de operación usado al crear los pickings que reflejan ajustes recibidos '
             'desde el webhook ajustes (entradas). Para los ajustes negativos (salidas) se '
             'usa el return_picking_type_id de este tipo.'
    )

    tipo_ajuste_recuento = fields.Char(
        string='Código TipoAjuste de recuento físico',
        help='Valor exacto del campo TipoAjuste que WIS envía cuando el ajuste corresponde a '
             'un recuento físico. Si el TipoAjuste recibido coincide con este código, el handler '
             'modifica directamente stock.quant vía action_apply_inventory. Cualquier otro '
             'TipoAjuste se procesa como movimiento de stock (picking de transferencia interna). '
             'PENDIENTE: confirmar con WIS el catálogo completo de TipoAjuste y el código exacto '
             'del recuento físico.'
    )

    _sql_constraints = [
        ('company_unique', 'unique(company_id)', '¡Solo puede existir una configuración por compañía!'),
    ]

    @api.constrains('timeout_api', 'timeout_api_operaciones')
    def _check_timeouts(self):
        maximo = timeout_maximo()
        for config in self:
            for valor in (config.timeout_api, config.timeout_api_operaciones):
                if valor and not 5 <= valor <= maximo:
                    raise ValidationError(_(
                        "El tiempo de espera de WIS tiene que estar entre 5 y %(maximo)s "
                        "segundos: este servidor de Odoo corta los procesos a los %(corte)s s.",
                        maximo=maximo, corte=corte_odoo()))

    def _timeout(self, operaciones=False):
        """Segundos de espera por llamada a WIS."""
        if not self:
            return TIMEOUT_OPERACIONES_POR_DEFECTO if operaciones else TIMEOUT_API_POR_DEFECTO
        self.ensure_one()
        if operaciones:
            return self.timeout_api_operaciones or TIMEOUT_OPERACIONES_POR_DEFECTO
        return self.timeout_api or TIMEOUT_API_POR_DEFECTO

    # ------------------------------------------------------------------
    # Pausa general: WIS no responde
    # ------------------------------------------------------------------
    def _wis_en_pausa(self):
        """True si las colas no deben mandarle nada a WIS todavía."""
        return bool(self and self.pausa_hasta and self.pausa_hasta > fields.Datetime.now())

    def _wis_pausar(self, motivo=''):
        """WIS no respondió: las colas paran un rato, más largo cuanto más se repite.

        Sin esto cada cola reintentaba en la corrida siguiente —segundos después—
        y, con WIS lento, cada reintento le sumaba trabajo: así llegaban a WIS
        reintentos sin que nadie estuviera operando en Odoo.
        """
        if not self:
            return
        self.ensure_one()
        fallos = (self.pausa_fallos or 0) + 1
        minutos = PAUSA_WIS_MINUTOS[min(fallos, len(PAUSA_WIS_MINUTOS)) - 1]
        hasta = fields.Datetime.now() + datetime.timedelta(minutes=minutos)
        _logger.warning("[WIS] Envíos a WIS en pausa %s min (falla seguida n.º %s): %s",
                        minutos, fallos, motivo)
        self._wis_grabar_pausa(hasta, fallos)

    def _wis_levantar_pausa(self):
        """WIS respondió: se vuelve a enviar normal. No escribe si no había pausa."""
        if self and (self.pausa_fallos or self.pausa_hasta):
            self._wis_grabar_pausa(False, 0)

    def _wis_grabar_pausa(self, hasta, fallos):
        """Graba la pausa en un cursor propio, como el token: la fila de configuración
        la leen todos los procesos y no puede quedar tomada por la transacción de la cola."""
        if getattr(threading.current_thread(), 'testing', False):
            self.write({'pausa_hasta': hasta, 'pausa_fallos': fallos})
            return
        try:
            with self.env.registry.cursor() as cr:
                cr.execute("SET LOCAL lock_timeout = '3s'")
                cr.execute(
                    'UPDATE integracion_wis_integracion_wis '
                    'SET pausa_hasta = %s, pausa_fallos = %s WHERE id = %s',
                    [hasta or None, fallos, self.id])
        except Exception as e:
            _logger.warning("[WIS] No se pudo grabar la pausa de envíos: %s", e)
        self.env.cache.update(self, self._fields['pausa_hasta'], [hasta or False])
        self.env.cache.update(self, self._fields['pausa_fallos'], [fallos])

    @api.model
    def _presupuesto_corrida(self, llamadas_por_envio=1, operaciones=False):
        """Segundos que una corrida de cola puede seguir empezando envíos.

        Un envío puede tardar el timeout entero (o varios, si son varias llamadas):
        el que arranca al final del presupuesto tiene que terminar antes de que
        Odoo mate la corrida. Matarla a mitad de un envío es peor que un timeout:
        no queda registrado nada.
        """
        timeout = self._get_config()._timeout(operaciones)
        return max(limite_corrida_cron() - llamadas_por_envio * timeout, PRESUPUESTO_MINIMO)

    @api.model
    def _get_config(self):
        """Devuelve la configuración WIS de la compañía activa.

        Existe un constraint de unicidad por compañía, pero los call-sites
        históricos hacían `search([], limit=1)` sin filtrar: en multi-compañía
        eso puede devolver la configuración de otra compañía. Se mantiene el
        fallback al comportamiento anterior para no romper instalaciones donde
        la única configuración existente pertenece a otra compañía.
        """
        config_id = self._wis_config_id_compania(self.env.company.id)
        return self.browse(config_id) if config_id else self.search([], limit=1)

    @api.model
    @tools.ormcache('company_id')
    def _wis_config_id_compania(self, company_id):
        """Id de la configuración de la compañía, en caché.

        Se consulta muchas veces por operación (cada write y validación de un picking pregunta si
        la comunicación está activa): 17 búsquedas por boleta del PDV (prueba de volumen del
        27-11-2026). Los campos se siguen leyendo de la base; sólo se guarda el id, y la caché
        se limpia al crear, cambiar de compañía o borrar una configuración.
        """
        return self.sudo().search([('company_id', '=', company_id)], limit=1).id

    @api.model_create_multi
    def create(self, vals_list):
        registros = super().create(vals_list)
        self.env.registry.clear_cache()
        return registros

    def write(self, vals):
        res = super().write(vals)
        if 'company_id' in vals:
            self.env.registry.clear_cache()
        return res

    def unlink(self):
        res = super().unlink()
        self.env.registry.clear_cache()
        return res

    @api.model
    def _comunicacion_habilitada(self):
        config = self._get_config()
        return bool(config and config.comunicacion_activa)

    def _get_clean_api_url(self):
        self.ensure_one()
        url = (self.apiLink or '').strip()
        while url.endswith('/index.html') or url.endswith('/'):
            if url.endswith('/index.html'):
                url = url[:-11]
            else:
                url = url[:-1]
        return url

    def renovarToken(self):
        if not self.url_access_token or not self.client_id or not self.client_secret:
            raise ValidationError("Datos no válidos para la renovación del token")

        headers = {
            'Content-Type': 'application/x-www-form-urlencoded'
        }

        body = {
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'scope': 'api',
            'grant_type': 'client_credentials'
        }

        try:
            req = requests.post(self.url_access_token, headers=headers, data=body,
                                timeout=self._timeout())
        except requests.exceptions.RequestException as e:
            raise WisErrorGeneral(f"No se pudo conectar con WIS para renovar el token: {e}")

        if req.status_code == 200:
            reqJson = req.json()
            expires_in = reqJson.get('expires_in') or 3600
            self._wis_guardar_token(
                reqJson.get('access_token'),
                datetime.datetime.now() + datetime.timedelta(seconds=expires_in))

        else:
            # Sin token no sale nada: es un error general, no de los productos.
            raise WisErrorGeneral(f"Hubo un problema en la request: {req.text}")

        


    def _wis_guardar_token(self, token, expiracion):
        """Guarda el token renovado sin bloquear la fila de configuración.

        La renovación ocurre en medio de transacciones largas (un armado de crossdock, una
        sincronización de productos). Escribir la fila ahí la deja bloqueada hasta el final de
        esa transacción, y cualquier otro proceso que necesite el token espera; si la larga
        se cae, el token nuevo se pierde. Se graba en un cursor propio, que confirma enseguida,
        y en esta transacción sólo se actualiza el caché.
        """
        self.ensure_one()
        if getattr(threading.current_thread(), 'testing', False):
            self.write({'token': token, 'expiracionToken': expiracion})
            return
        try:
            with self.env.registry.cursor() as cr:
                cr.execute("SET LOCAL lock_timeout = '3s'")
                cr.execute(
                    'UPDATE integracion_wis_integracion_wis '
                    'SET token = %s, "expiracionToken" = %s WHERE id = %s',
                    [token, expiracion, self.id])
        except Exception as e:
            # Sin grabar igual sirve para esta transacción; la próxima renovará otra vez.
            _logger.warning("[WIS] No se pudo grabar el token renovado: %s", e)
        self.env.cache.update(self, self._fields['token'], [token])
        self.env.cache.update(self, self._fields['expiracionToken'], [expiracion])

    def _registrar_envio(self, envio, t0, req=None, error=None):
        """Deja el envío en `wis.envio.log` (menú «Envíos a WIS»)."""
        self.env['wis.envio.log']._registrar(
            envio.get('metodo'), envio.get('endpoint'), params=envio.get('params'),
            body=envio.get('body'), status_http=req.status_code if req is not None else 0,
            respuesta=req.text if req is not None else None,
            duracion_ms=int((time.time() - t0) * 1000), error=error)

    def consultarAPI(self, link, params, body, method='GET', operaciones=False):
        """Llama a WIS. Lanza:

        - `WisTimeout` si WIS no contestó a tiempo (probablemente lo siga procesando);
        - `WisErrorGeneral` si WIS no atendió (credenciales, conexión, 502/503/504...);
        - `ValidationError` si WIS rechazó lo enviado (400, 500 con LogID): un error
          de datos, que no se arregla reenviando.

        `operaciones=True` usa el tiempo de espera de recepciones y pedidos.
        """

        if not self.apiLink or not self.client_id or not self.client_secret or not self.url_access_token or not self.empresa_id:
            raise ValidationError("Faltan datos para acceder a la API")
                
        if not self.token or not self.expiracionToken or self.expiracionToken < datetime.datetime.now():
            self.renovarToken()

        headers = {
            "Content-Type": "application/json",
            "accept-language": "es",
            "Authorization": f"Bearer {self.token}" 
        }

        _logger.info("Llega hasta los headers")

        api_url = self._get_clean_api_url()

        envio = {'metodo': method, 'endpoint': link, 'params': params, 'body': body}
        t0 = time.time()
        try:
            try:
                req = requests.request(url=api_url + link, method=method, json=body, headers=headers,
                                       params=params, timeout=self._timeout(operaciones))
            except Exception as e:
                self._registrar_envio(envio, t0, error=tools.ustr(e))
                raise
            self._registrar_envio(envio, t0, req=req)
            _logger.info(f"REQ: {req.text}")
            _logger.info(f"JSON ES BODY => {body}")
            if req.status_code != 200:
                _logger.error(f"Error en la API: {req.status_code} - {req.text}")
                if req.status_code in HTTP_ERROR_GENERAL:
                    raise WisErrorGeneral(f"Error en la API: {req.status_code} - {req.text}")
                raise ValidationError(f"Error en la API: {req.status_code} - {req.text}")

            try:
                return req.json()
            except ValueError as e:
                _logger.error(f"Error al decodificar JSON: {str(e)}")
                raise ValidationError(f"Error al decodificar la respuesta de la API: {req.text}")

        except WisErrorGeneral:
            raise
        except requests.exceptions.ReadTimeout as e:
            _logger.error(f"WIS no respondió a tiempo: {str(e)}")
            raise WisTimeout(f"WIS no respondió a tiempo (timeout): {str(e)}")
        except requests.exceptions.RequestException as e:
            # Timeout o conexión: WIS pudo haber procesado el lote igual. Reintentar
            # de a uno sólo duplicaría el envío y multiplicaría la espera.
            _logger.error(f"Error de conexión con la API: {str(e)}")
            raise WisErrorGeneral(f"Error en la solicitud a la API: {str(e)}")
        except Exception as e:
            _logger.error(f"Error en la solicitud a la API: {str(e)}")
            raise ValidationError(f"Error en la solicitud a la API: {str(e)}")




        
        

    def actualizarStock(self, vals):
        if not self.apiLink or not self.client_id or not self.client_secret or not self.url_access_token:
            raise ValidationError("Faltan datos para acceder a la API");
            
        if not self.token or self.expiracionToken < datetime.datetime.now():
            self.renovarToken();

            

        payload = {
            "empresa": self.empresa_id,
            "productos": [{
                    "codigoProducto": vals.codigo_unico
            }]
        }

        response = self.consultarAPI(
            link="/Producto/CreateOrUpdate",
            params=payload,
            method="POST",
            body=None
        )


        vals.qty_available = response['cantidadGenerica']
        vals.with_context(_avoid_wms=True).write({'qty_available': vals.qty_available})

        _logger.info(f"El usuario: {self.company_id.id} actualizó el stock del producto {vals.name} - {vals.id} - {vals.codigo_unico} a {vals.qty_available}, en el día {datetime.datetime.now()}");
        return True;


    # Largo máximo de `descripcion` en /Producto/CreateOrUpdate (doc 24.1).
    LARGO_DESCRIPCION_WIS = 65
    # Largo máximo de `descripcionDisplay` (doc 24.1).
    LARGO_DESCRIPCION_DISPLAY_WIS = 100

    @api.model
    def _wis_descripcion_producto(self, variante, limite=None):
        """`nombre (atributos)` acotado al largo que acepta WIS.

        🔴 **Cuando no entra, cede el NOMBRE, nunca los atributos**, que son lo
        único que distingue una variante de sus hermanas. Medido sobre las 1.963
        variantes integradas de Forum: mandando el `display_name` tal cual, 625
        pasan de 65 caracteres y **580 perderían el atributo en el recorte**
        —el `[código]` del principio se come 19 caracteres y el corte se lleva
        la cola—. Con este formato son 7 las que hay que recortar y **ninguna**
        pierde el atributo.

        El código no va acá: viaja en `codigo` y en `codigoProductoEmpresa`.
        """
        limite = limite or self.LARGO_DESCRIPCION_WIS
        nombre = (variante.name or '').strip()
        atributos = variante.product_template_attribute_value_ids._get_combination_name()
        if not atributos:
            return nombre[:limite]
        cola = " (%s)" % atributos
        if len(nombre) + len(cola) <= limite:
            return nombre + cola
        disponible = limite - len(cola)
        if disponible <= 0:
            # Atributos más largos que todo el campo: se manda lo que entre de
            # ellos, que sigue siendo más útil que el nombre repetido.
            return atributos[:limite]
        return nombre[:disponible].rstrip() + cola

    def _build_producto_payload(self, vals):
        """Construye el dict de un producto para /Producto/CreateOrUpdate.

        Los nombres de los campos son los de la doc oficial (WIS - WMS API 10.2,
        sección 24.1). Tres que estaban mal y se corrigieron:

        - `codigoProducto` **no existe** en el contrato: WIS lo ignoraba. El
          código del producto es `codigo`, y para el código adicional está
          `codigoProductoEmpresa`.
        - `activo` **no existe**: la situación del producto es `situacion`,
          15 (activo) o 16 (inactivo). O sea que desactivar un producto en Odoo
          no lo estaba desactivando en WIS.
        - `familia` y `clase` se llaman `codigoFamilia` y `codigoClase`.

        🔴 **`codigoProductoEmpresa` es por qué WIS mostraba el mismo `PRD-…` en
        el código adicional**: la doc dice que *«si no se usa se le asigna el
        mismo código de artículo»*, y nunca se lo mandábamos. Ahí va el código
        de barras, que en Forum es el mismo valor que el SKU en 1.874 de 1.975
        variantes.

        manejoIdentificador y tipoManejoFecha son campos de creación: WIS no
        permite modificarlos si el producto ya tiene movimientos. Solo se
        incluyen cuando el producto todavía no tiene codigo_unico.
        """
        unidad_wis = (vals.uom_id.wis_code or '').strip() or 'UND'
        # Las variantes nuevas todavía no tienen codigo_unico: se les asigna
        # acá para que el alta inicial también pueda viajar por lote.
        codigo = self._wis_codigo_producto(vals)
        payload = {
            "codigo":             codigo,
            "descripcion":        self._wis_descripcion_producto(vals) or codigo,
            # El display_name COMPLETO entra acá: mide 87 en el peor caso de
            # Forum y el campo acepta 100.
            "descripcionDisplay": (vals.display_name or '')[:self.LARGO_DESCRIPCION_DISPLAY_WIS],
            # "codigoFamilia":      1,
            "unidadMedida":       unidad_wis,
            # "codigoClase":        "1",
            "ramo":               1,
            "pesoNeto":           vals.weight,
            "precioVenta":        vals.list_price,
            "categoria1":         (vals.categ_id.name or '')[:40] if vals.categ_id else "",
            "unidadBulto":        1,
            "situacion":          15 if vals.active else 16,
        }
        # Código adicional: el de barras y, si no tiene, la referencia interna.
        # Si no hay ninguno se omite y WIS hace lo de siempre (repetir el
        # código de artículo), que es el comportamiento anterior.
        codigo_empresa = (vals.barcode or vals.default_code or '').strip()
        if codigo_empresa:
            payload["codigoProductoEmpresa"] = codigo_empresa[:40]
        # Solo en la creación inicial (producto nuevo en WIS)
        if not vals.codigo_unico:
            tracking = vals.tracking
            payload["tipoManejoFecha"]    = 'F' if tracking in ('lot', 'serial') else 'D'
            payload["manejoIdentificador"] = 'L' if tracking in ('lot', 'serial') else 'P'
        return payload

    def _enviar_chunk_productos(self, chunk, lote_label):
        """Envía un chunk de productos. Si falla el batch, reintenta uno por uno
        para que un producto con error no bloquee al resto del lote.

        Devuelve (codigos_ok, errores_detalle): la lista de códigos que WIS
        aceptó —el llamador la necesita para persistir el codigo_unico de las
        variantes nuevas— y el detalle de los que fallaron.
        """
        payload = {
            "empresa":      self.empresa_id,
            "dsReferencia": f"Sincronización masiva desde Odoo - {lote_label}",
            "productos":    chunk,
        }
        try:
            self.consultarAPI(link="/Producto/CreateOrUpdate", body=payload,
                              params=None, method="POST")
            return [item.get('codigo') for item in chunk], []
        except WisErrorGeneral:
            raise
        except Exception as batch_err:
            _logger.warning(
                "[WIS] %s | batch falló (%s), reintentando uno por uno...",
                lote_label, str(batch_err)
            )

        # Fallback: reintento individual para aislar el producto problemático
        codigos_ok, errores_detalle = [], []
        for item in chunk:
            single_payload = {
                "empresa":      self.empresa_id,
                "dsReferencia": f"Reintento individual - {item.get('codigo', '?')}",
                "productos":    [item],
            }
            try:
                self.consultarAPI(link="/Producto/CreateOrUpdate", body=single_payload,
                                  params=None, method="POST")
                codigos_ok.append(item.get('codigo'))
            except WisErrorGeneral:
                raise
            except Exception as item_err:
                err_str = str(item_err)
                # WIS no permite modificar manejoIdentificador en productos con
                # movimientos, aunque no lo enviemos (aplica un default y compara).
                # Este caso NO es un error real: el producto ya existe en WIS
                # con el valor correcto — simplemente se omite.
                if 'ManejoIdentificador' in err_str and 'No se permite modificar' in err_str:
                    codigos_ok.append(item.get('codigo'))
                    _logger.warning(
                        "[WIS] reintento individual OMITIDO (manejoIdentificador bloqueado) "
                        "| codigo=%s — producto ya sincronizado en WIS",
                        item.get('codigo', '?')
                    )
                else:
                    errores_detalle.append(
                        f"{item.get('codigo', '?')}: {err_str}"
                    )
                    _logger.error("[WIS] reintento individual ERROR | codigo=%s | %s",
                                  item.get('codigo', '?'), err_str)
        return codigos_ok, errores_detalle

    def insertarProductosMasivo(self, variantes, chunk_size=None, enviar_barcodes=True):
        """Envía productos en lotes a /Producto/CreateOrUpdate.

        En lugar de 1 llamada HTTP por producto, agrupa hasta chunk_size
        productos por request. Para 1400 productos con chunk_size=200
        se realizan 7 llamadas en lugar de 1400.

        Sirve tanto para actualizar productos ya sincronizados como para el
        ALTA INICIAL: a las variantes sin codigo_unico se les asigna uno
        determinístico antes de armar el lote y, cuando WIS acepta el envío,
        se persiste en Odoo. Antes estas variantes se salteaban en silencio y
        el alta terminaba yendo de a una por `enviarWS`.

        Si un chunk falla (ej. un producto con manejoIdentificador bloqueado),
        reintenta cada producto individualmente para no perder los demás.

        Returns dict con 'enviados', 'errores', 'errores_detalle',
        'barcodes_enviados' y 'errores_por_codigo' ({código de producto: motivo}),
        que es lo que la cola usa para saber qué variante falló: el código de
        barras rechazado también cuenta, porque sin él la variante no se puede
        leer en el depósito.

        Un `WisErrorGeneral` (credenciales, conexión) no se atrapa: corta el envío.
        """
        variantes_list = list(variantes)
        total = len(variantes_list)
        chunk_size = chunk_size or self.chunk_size_productos or 200
        enviados = 0
        barcodes_enviados = 0
        todos_errores_detalle = []
        errores_por_codigo = {}
        total_chunks = -(-total // chunk_size)  # ceil division

        _logger.info("[WIS] insertarProductosMasivo | total=%d | chunk_size=%d | chunks=%d",
                     total, chunk_size, total_chunks)

        for chunk_idx in range(0, total, chunk_size):
            chunk_vars = variantes_list[chunk_idx:chunk_idx + chunk_size]
            lote_num = chunk_idx // chunk_size + 1
            lote_label = f"lote {lote_num}/{total_chunks}"

            # codigo -> variante, para poder persistir el código de las nuevas
            # y saber a quién pertenece cada resultado.
            por_codigo = {}
            productos_payload = []
            for v in chunk_vars:
                payload = self._build_producto_payload(v)
                por_codigo[payload['codigo']] = v
                productos_payload.append(payload)

            if not productos_payload:
                continue

            codigos_ok, err_detalle = self._enviar_chunk_productos(productos_payload, lote_label)
            todos_errores_detalle.extend(err_detalle)
            enviados += len(codigos_ok)
            # `_enviar_chunk_productos` arma cada detalle como «<código>: <motivo>».
            for motivo in err_detalle:
                errores_por_codigo[motivo.split(': ', 1)[0]] = motivo

            # Persistir el codigo_unico de las variantes que WIS aceptó y
            # todavía no lo tenían.
            variantes_ok = self.env['product.product']
            for codigo in codigos_ok:
                variante = por_codigo.get(codigo)
                if not variante:
                    continue
                variantes_ok |= variante
                if not variante.codigo_unico:
                    variante.with_context(_avoid_wms=True).write({'codigo_unico': codigo})

            if enviar_barcodes and variantes_ok:
                try:
                    ok_barcodes, err_barcodes = self.insertarBarcodesMasivo(
                        variantes_ok, con_errores=True)
                    barcodes_enviados += ok_barcodes
                except WisErrorGeneral:
                    raise
                except Exception as e:
                    _logger.error("[WIS] %s | error enviando códigos de barras: %s",
                                  lote_label, str(e))
                    err_barcodes = {v.codigo_unico: f"código de barras: {e}"
                                    for v in variantes_ok if v.barcode}
                for codigo, motivo in err_barcodes.items():
                    detalle = f"{codigo}: {motivo}"
                    errores_por_codigo[codigo] = detalle
                    todos_errores_detalle.append(detalle)

            _logger.info("[WIS] insertarProductosMasivo | %s | ok=%d err=%d | acumulado=%d",
                         lote_label, len(codigos_ok), len(err_detalle), enviados)

        errores = len(todos_errores_detalle)
        _logger.info("[WIS] insertarProductosMasivo | FINALIZADO | enviados=%d | errores=%d | barcodes=%d",
                     enviados, errores, barcodes_enviados)
        return {'enviados': enviados, 'errores': errores,
                'errores_detalle': todos_errores_detalle,
                'errores_por_codigo': errores_por_codigo,
                'barcodes_enviados': barcodes_enviados}

    @api.model
    def _wis_codigo_producto(self, variante):
        """Código único de producto para WIS: determinístico por id de variante.

        Antes se sorteaba `PRD-<random de 6 dígitos>` sin verificar unicidad:
        con ~1.400 productos la probabilidad de colisión ronda el 66% (paradoja
        del cumpleaños). `PRD-<id>` es estable y reproducible, y sigue la misma
        convención que los códigos de picking (W-R-, W-P-, W-D-).

        Si el código ya está tomado por otra variante —un código random viejo
        que casualmente coincida con un id— se desambigua con un sufijo.
        """
        if variante.codigo_unico:
            return variante.codigo_unico

        base = f"PRD-{variante.id}"
        codigo = base
        sufijo = 0
        Producto = self.env['product.product'].with_context(active_test=False)
        while Producto.search_count([('codigo_unico', '=', codigo),
                                     ('id', '!=', variante.id)]):
            sufijo += 1
            codigo = f"{base}-{sufijo}"
        return codigo

    def insertarProducto(self, vals):
        """Alta/actualización de UNA variante.

        🔴 Arma el payload con `_build_producto_payload`, el mismo del lote.
        Antes tenía su propia copia y las dos se fueron separando: ésta mandaba
        SIEMPRE `manejoIdentificador` y `tipoManejoFecha`, que son campos de
        creación, y por eso WIS devolvía «No se permite modificar
        ManejoIdentificador» en productos con movimientos. Dos armadores del
        mismo payload son dos versiones de la verdad.
        """
        codigo = self._wis_codigo_producto(vals)
        productos = [self._build_producto_payload(vals)]

        _logger.info("Payload del producto a enviar => %s", productos)

        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"PRODUCTO: {vals.display_name} desde Odoo",
            "productos": productos
        }

        response = self.consultarAPI(
            link="/Producto/CreateOrUpdate",
            body=payload,
            params=None,
            method="POST"
        )

        response['codigoUnico'] = codigo;

        return response



    
    def eliminarCodigoBarra(self, vals, codigoBarra):
        
        codigos = [{
            "codigo": codigoBarra,
            "producto": vals.codigo_unico,
            "tipoCodigo": 1,
            "prioridadUso": 1,
            "cantidadEmbalaje": 1,
            "tipoOperacion": "B"
        }]

        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"CODIGO DE BARRA DE {vals.display_name} agregado desde Odoo",
            "archivo": "Archivo",
            "codigosDeBarras": codigos
        }

        response = self.consultarAPI(
            link="/CodigoBarras/CreateUpdateOrDelete",
            body=payload,
            params=None,
            method="POST"
        )


        return response


    @staticmethod
    def _respuesta_barcode_tiene_datos(data):
        """Interpreta la respuesta de /CodigoBarras/GetCodigoBarras.

        WIS puede devolver una lista, o un dict envolviendo la lista. Se
        considera que el código existe solo si viene contenido real.
        """
        if not data:
            return False
        if isinstance(data, list):
            return bool(data)
        if isinstance(data, dict):
            for clave in ('codigosDeBarras', 'codigosDeBarra', 'data', 'items', 'resultado'):
                if clave in data:
                    return bool(data[clave])
            # Un dict con el código adentro también cuenta como existente.
            return bool(data.get('codigo') or data.get('producto'))
        return False

    def _existe_barcode_codigo(self, codigo):
        """¿El código de barras ya está dado de alta en WIS?

        Define si el envío posterior va con tipoOperacion 'A' (alta) o 'S'
        (sustitución). Ante cualquier duda devuelve False —o sea, alta—, que
        es el caso mayoritario y el que no pisa datos existentes en WIS.
        """
        codigo = (codigo or '').strip()
        if not codigo:
            return False

        if not self.apiLink or not self.client_id or not self.client_secret or not self.url_access_token:
            raise ValidationError("Faltan datos para acceder a la API")

        if not self.token or not self.expiracionToken or self.expiracionToken < datetime.datetime.now():
            self.renovarToken()

        params = {
            "empresa": self.empresa_id,
            "codigo": codigo,
        }

        api_url = self._get_clean_api_url()

        envio = {'metodo': 'GET', 'endpoint': '/CodigoBarras/GetCodigoBarras', 'params': params}
        t0 = time.time()
        try:
            req = requests.get(
                url=f"{api_url}/CodigoBarras/GetCodigoBarras",
                headers={"Authorization": f"Bearer {self.token}"},
                params=params,
                timeout=min(30, self._timeout()),
            )
            self._registrar_envio(envio, t0, req=req)
        except Exception as e:
            self._registrar_envio(envio, t0, error=tools.ustr(e))
            _logger.warning("[WIS] No se pudo consultar el código de barras %s: %s — se asume alta",
                            codigo, e)
            return False

        if req.status_code != 200:
            _logger.info("[WIS] El código de barras %s no existe en WIS (HTTP %s)",
                         codigo, req.status_code)
            return False

        try:
            data = req.json()
        except ValueError:
            _logger.warning("[WIS] Respuesta no-JSON al consultar el código de barras %s — se asume alta",
                            codigo)
            return False

        existe = self._respuesta_barcode_tiene_datos(data)
        _logger.info("[WIS] Código de barras %s: %s en WIS",
                     codigo, "EXISTE" if existe else "NO existe")
        return existe

    def existeBarcode(self, vals):
        """Compatibilidad: recibe el record del producto."""
        return self._existe_barcode_codigo(vals.barcode)

    def _build_barcode_payload(self, variante, verificar_existencia=True):
        """Construye el dict de un código de barras para /CodigoBarras/CreateUpdateOrDelete.

        `verificar_existencia=False` evita el GET previo por código —un round-trip
        por variante, que en una integración masiva domina el tiempo total— y
        asume alta. Ver `verificar_barcode_existente` en la configuración.
        """
        existe = self._existe_barcode_codigo(variante.barcode) if verificar_existencia else False
        return {
            "codigo": variante.barcode,
            "producto": variante.codigo_unico,
            "tipoCodigo": 13,
            "prioridadUso": 1,
            "cantidadEmbalaje": 1,
            "tipoOperacion": "S" if existe else "A",
        }

    def insertarBarcode(self, vals):

        codigos = [self._build_barcode_payload(vals)]

        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"CODIGO DE BARRA DE {vals.display_name} agregado desde Odoo",
            "archivo": "Archivo",
            "codigosDeBarras": codigos
        }

        response = self.consultarAPI(
            link="/CodigoBarras/CreateUpdateOrDelete",
            body=payload,
            params=None,
            method="POST"
        )


        return response

    def insertarBarcodesMasivo(self, variantes, con_errores=False):
        """Envía en UNA sola llamada los códigos de barras de varias variantes.

        `/CodigoBarras/CreateUpdateOrDelete` acepta una lista; el circuito
        original mandaba un código por request. Si el lote falla, reintenta
        uno por uno —verificando existencia— para que un código con problema
        no tire abajo al resto. Devuelve la cantidad enviada correctamente y,
        con `con_errores=True`, también {código de producto: motivo} de los que
        fallaron. Un error general (credenciales, conexión) corta el envío.
        """
        con_barcode = [v for v in variantes if v.barcode and v.codigo_unico]
        errores = {}
        if not con_barcode:
            return (0, errores) if con_errores else 0

        verificar = self.verificar_barcode_existente
        codigos = [self._build_barcode_payload(v, verificar_existencia=verificar)
                   for v in con_barcode]

        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"CÓDIGOS DE BARRA masivos desde Odoo ({len(codigos)})",
            "archivo": "Archivo",
            "codigosDeBarras": codigos,
        }

        try:
            self.consultarAPI(
                link="/CodigoBarras/CreateUpdateOrDelete",
                body=payload,
                params=None,
                method="POST"
            )
            return (len(codigos), errores) if con_errores else len(codigos)
        except WisErrorGeneral:
            raise
        except Exception as e:
            _logger.warning("[WIS] Lote de %d códigos de barras falló (%s), reintentando uno por uno...",
                            len(codigos), str(e))

        enviados = 0
        for variante in con_barcode:
            try:
                # El reintento individual SIEMPRE verifica existencia: si el
                # lote falló por un 'A' sobre un código ya existente, esto lo
                # corrige.
                self.insertarBarcode(variante)
                enviados += 1
            except WisErrorGeneral:
                raise
            except Exception as item_err:
                _logger.error("[WIS] Código de barras ERROR | producto=%s | codigo=%s | %s",
                              variante.codigo_unico, variante.barcode, str(item_err))
                errores[variante.codigo_unico] = (
                    f"código de barras {variante.barcode}: {item_err}")
        return (enviados, errores) if con_errores else enviados


    def transferirStock(self, vals):
        transferencias = []

        for i in vals.move_ids:
            transferencias.append({
                "ubicacion": vals.location_id.name,
                "ubicacionDestino": vals.location_dest_id.name,
                "codigoProducto": i.product_id.codigo_unico,
                "identificador": i.product_id.codigo_unico,
                "cantidad": i.product_uom_qty
            })


        _logger.info("TRANSFERENCIAS: %s", transferencias);
        _logger.info("DESDE STOCK TRANSFERENCIAS");


        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"Transferencia de stock: {vals.id}",
            "archivo": "Archivo",
            "transferencias": transferencias
        }

        response = self.consultarAPI(
            link="/Stock/Transferir",
            body=payload,
            params=None,
            method="POST"
        )


        if response.status == 200:
            _logger.info("Se ejecuto la funcion correctamente", response.json());
    
        else:
            _logger.info("Ocurrio un error en transferir el stock");





    def insertarClienteOrSupplier(self, vals, tipo):

        self.env['logs.res.partner'].create({
            'partner_id': vals.id,
            'fecha': fields.Datetime.now(),
            'texto': 'Empezando operación',
        })



        numeroRandom = random.randint(100000, 999999);
        name_clean = (vals.name or "").upper()
        street_clean = (vals.street or "").upper()
        city_clean = (vals.city or "").upper()
        phone_clean = (vals.phone or "").replace(" ", "").replace("-", "")

        country_code = "UY"  
        if vals.country_id and vals.country_id.code:
            country_code = vals.country_id.code.upper()

        punto_entrega_parts = []
    
        if vals.street:
            punto_entrega_parts.append(f"Calle: {vals.street}")
        if vals.street2:
            punto_entrega_parts.append(f"Esquina: {vals.street2}")
        
        if vals.city:
            ciudad_codigo = vals.city
            if vals.zip:
                ciudad_codigo += f" (CP: {vals.zip})"
            punto_entrega_parts.append(ciudad_codigo)
        elif vals.zip:
            punto_entrega_parts.append(f"CP: {vals.zip}")
        
        if vals.state_id and vals.state_id.name:
            punto_entrega_parts.append(f"Provincia: {vals.state_id.name}")
        
        if hasattr(vals, 'barrio') and vals.barrio:
            punto_entrega_parts.append(f"Barrio: {vals.barrio}")
        elif hasattr(vals, 'l10n_uy_barrio') and vals.l10n_uy_barrio:
            punto_entrega_parts.append(f"Barrio: {vals.l10n_uy_barrio}")
        
        if hasattr(vals, 'ref') and vals.ref:
            punto_entrega_parts.append(f"Ref: {vals.ref}")
        
        punto_entrega = " - ".join(punto_entrega_parts) if punto_entrega_parts else "Sin dirección especificada"
        
        # Se recorta sólo lo que viaja a WIS; la ficha del contacto queda como está.
        punto_entrega = _recortar_bytes(punto_entrega, WIS_AGENTE_DIRECCION_MAX)

        if tipo == 'CLI':
            codigoAgente = vals.codigo_unico_cliente or f"CLI-{numeroRandom}"
        else:
            codigoAgente = vals.codigo_unico_proveedor or f"PRO-{numeroRandom}"

        agentes = [{
            "codigoAgente": codigoAgente,
            "tipo": tipo,
            "descripcion": name_clean,
            "estado": 15,
            "anexo1": "",
            "anexo2": "",
            "anexo3": "",
            "anexo4": "",
            "barrio": "",
            "direccion": punto_entrega,
            "aceptaDevolucion": "S",
            "telefonoPrincipal": phone_clean or "00000000",
            "telefonoSecundario": "",
            "valorManejoVidaUtil": 0,
            "categoria": "",
            "codigoPostal": vals.zip or "",
            "grupoConsulta": "",
            "puntoDeEntrega": "",
            "idClienteFilial": "C",
            "tipoFiscal": "RUT",
            "caracteristicaTelefonica": "",
            "otroDatoFiscal": "",
            "ordenDeCarga": 1,
            "pais": country_code, 
            "subdivision": "",
            "localidad": _recortar_bytes(city_clean, WIS_AGENTE_LOCALIDAD_MAX)
        }]



        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"Creación de agente desde Odoo: {name_clean}",
            "archivo": "Archivo",
            "agentes": agentes
        }

        try: 
            response = self.consultarAPI(
            link="/Agente/CreateOrUpdate",
            body=payload,
            params=None,
            method="POST"
            )

            response['codigoUnico'] = codigoAgente;

        except Exception as e:
            raise ValidationError(f"Error al enviar la información a WIS: {str(e)}")

        

        return response

    def getPedido(self, vals):

        if not vals:
            raise ValidationError("No se ha encontrado información del pedido");

        payload = {
            "empresa": self.empresa_id,
            "numero": vals.codigo_unico,
            "tipoAgente": "CLI",
            "codigoAgente": vals.partner_id.codigo_unico_cliente,
        }


        try:
            response = self.consultarAPI(
                link="/Pedido/GetPedido",
                body=None,
                params=payload,
                method="GET"
            )
            _logger.info("RESPUESTA DEL GET PEDIDO: %s", str(response))
        except Exception as e:
            _logger.error("Error en la solicitud a la API: %s", str(e))
            raise ValidationError(f"Error en la solicitud a la API: {str(e)}")




        return response;


   

    # Largo máximo de `detalles[].memo` en /Pedido/Create (documentación de WIS).
    LARGO_MEMO_WIS = 200

    def _wis_memo_producto(self, producto):
        """Código que ve el operario en la terminal de radiofrecuencia.

        WIS pidió el CB (SKU Forum) en `memo`: `codigoProducto` es el PRD-<id>
        interno, que al operario no le dice nada. Si el producto no tiene código
        de barras se usa la referencia interna, que en Forum es el mismo SKU.
        """
        codigo = (producto.barcode or producto.default_code or '').strip()
        return codigo[:self.LARGO_MEMO_WIS]

    def insertarPedidos(self, vals, tipo):
        
        _logger.info(f"El pedido del tipo es => {tipo}");

        if not tipo:
            raise ValidationError("Debe especificar el tipo de pedido que se va a insertar en WMS");
        # Desde la cola el código se asigna al encolar (es el mismo que va en `nroPedido`):
        # tenerlo no significa que ya se haya enviado.
        if (vals.codigo_unico and vals.picking_type_id != 'creacion_actualiacion'
                and not self.env.context.get('wis_envio_desde_cola')):
            raise ValidationError("El picking ya tiene un código único asignado, no se puede volver a enviar a WMS");



        if not vals:
            raise ValidationError("No se ha encontrado información del pedido");

        # En FINT con cajas, los productos dentro de paquetes viajan por `lpns` (ver más abajo);
        # en `detalles` solo van las líneas sueltas (move lines sin result_package_id). Si todo
        # está empaquetado, `detalles` queda vacío.
        es_fint_con_cajas = (tipo == 'FINT' and bool(vals.wms_nro_caja))

        detalles = [];
        if es_fint_con_cajas:
            # Solo líneas NO empaquetadas, agrupadas por producto (suma de cantidades). Lo que
            # está dentro de un paquete no se repite acá: se manda por `lpns`.
            agrupado = {}
            for ml in vals.move_line_ids:
                if ml.result_package_id:
                    continue
                cantidad = ml.quantity or ml.product_uom_qty or 0
                if cantidad <= 0:
                    continue
                if not ml.product_id.codigo_unico:
                    raise ValidationError(f"El producto '{ml.product_id.name}' no tiene un código WMS asignado. Sincronícelo primero desde el formulario del producto.")
                det = agrupado.get(ml.product_id.id)
                if not det:
                    det = {
                        "codigoProducto": ml.product_id.codigo_unico,
                        "identificador": "*",
                        "cantidad": 0.0,
                        "memo": self._wis_memo_producto(ml.product_id),
                    }
                    agrupado[ml.product_id.id] = det
                det["cantidad"] += cantidad
            detalles = list(agrupado.values())
        else:
            for prod in vals.move_ids:
                if not prod.product_id.codigo_unico:
                    raise ValidationError(f"El producto '{prod.product_id.name}' no tiene un código WMS asignado. Sincronícelo primero desde el formulario del producto.")
                detalles.append({
                    "codigoProducto": prod.product_id.codigo_unico,
                    "identificador": "*",
                    "cantidad": prod.product_uom_qty,
                    "memo": self._wis_memo_producto(prod.product_id),
                })

        _logger.info(f"TERMINANDO DE ASIGNAR DETALLES detalles: {detalles}")

        direccion = f'{vals.location_dest_id.name}';

        if vals.picking_type_id.code and vals.location_id and vals.location_dest_id:
            direccion = f'ORIGEN: {vals.location_id.name} - DESTINO {vals.location_dest_id.name}';


        
        direccion = vals.location_dest_id.name;


        _partner = vals._get_wis_partner()
        tipo_agente = vals.picking_type_id.tipo_agente_wis or 'CLI'
        codigo_agente = (_partner.codigo_unico_cliente if tipo_agente == 'CLI' else _partner.codigo_unico_proveedor) if _partner else ''

        # Código único estandarizado por tipo: W-P-<id del picking> (pedido).
        nro_pedido = vals.codigo_unico or f"W-P-{vals.id}"

        pedido = {
            "tipoExpedicion": vals.picking_type_id.tipo_expedicion_wis or ("WSF" if tipo == 'NORM' else "WIS"),
            "nroPedido": nro_pedido,
            "comparteContenedorEntrega": vals.name,
            "codigoAgente": codigo_agente,
            "tipoAgente": tipo_agente,
            # WIS rechaza una fecha de entrega anterior a la de emisión (400 «no puede ser menor
            # a la fecha Emitida»): una operación con la fecha programada vencida sale con hoy.
            # Producción, 22-10-2026: los 39 CROSS del crossdock P06871.
            "fechaEntrega": max(vals.scheduled_date, fields.Datetime.now()).isoformat(),
            "tipoPedido": tipo,
            "direccion": direccion,
            "detalles": detalles,
        }

        # Lo que agregan otros módulos (el pedido web de Fenicio en `memo`, ticket 3808). Nunca
        # pisa lo que ya va: sin extras, el pedido sale igual que antes.
        for clave, valor in (vals._wis_extras_pedido() or {}).items():
            if valor and clave not in pedido:
                pedido[clave] = valor

        if es_fint_con_cajas:
            # Una línea de LPN por cada paquete del picking (wms_nro_caja = nombres separados por
            # coma). Los detalles de los productos empaquetados ya NO van en `pedido["detalles"]`:
            # viajan como cajas acá. `detalles` queda vacío si todo estaba empaquetado.
            cajas = [c.strip() for c in vals.wms_nro_caja.split(',') if c.strip()]
            pedido["lpns"] = [{
                "idExterno": caja,
                "tipo": "FINTEMP",
            } for caja in cajas]

        pedidos = [pedido]




        payload = {
            "empresa": self.empresa_id,
            "dsReferencia": f"Creación de Pedido desde Odoo: {vals.name}",
            "archivo": "Archivo",
            "pedidos": pedidos,
            
        }

        response = self.consultarAPI(
            link="/Pedido/Create",
            body=payload,
            params=None,
            method="POST", operaciones=True
        )

        response['codigoUnico'] = nro_pedido
        

        _logger.info(f"RESPONSE => {response}")
        return response;


    def insertarDevolucion(self, picking):
            moves = picking.move_ids or (hasattr(picking, 'move_ids_without_package') and picking.move_ids_without_package) or []

            if not moves:
                _logger.info("No hay productos detectados en la devolución %s", picking.name)
                return False

            # Fecha de vencimiento por defecto: WIS la exige para productos perecederos (no
            # duraderos). Se busca la real en el lote/línea; si no hay, se usa la programada del
            # picking, y como último recurso hoy+365 (mismo criterio que insertarReferenciaRecepcion).
            if picking.scheduled_date:
                fecha_venc_default = picking.scheduled_date.date().isoformat()
            else:
                fecha_venc_default = (datetime.datetime.now() + datetime.timedelta(days=365)).date().isoformat()

            detalles = []
            for move in moves:
                codigo_producto = move.product_id.codigo_unico or ''

                # Vencimiento real desde las líneas de movimiento (lotes), si existe.
                fecha_venc = None
                for ml in move.move_line_ids:
                    if hasattr(ml, 'expiration_date') and ml.expiration_date:
                        fecha_venc = ml.expiration_date.date().isoformat()
                        break
                    if hasattr(ml, 'lot_id') and ml.lot_id and getattr(ml.lot_id, 'expiration_date', False):
                        fecha_venc = ml.lot_id.expiration_date.date().isoformat()
                        break

                detalles.append({
                    'idLineaSistemaExterno': f"odoo__stock.move__{move.id}",
                    'codigoProducto': codigo_producto,
                    'cantidadReferencia': move.product_uom_qty,
                    'fechaVencimiento': fecha_venc or fecha_venc_default,
                })

            # Código único estandarizado por tipo: W-D-<id del picking> (devolución).
            codigo = picking.codigo_unico or f"W-D-{picking.id}"
            _tipo_ag_dev = picking.picking_type_id.tipo_agente_wis or 'CLI'
            _partner_dev = picking._get_wis_partner()
            _cod_ag_dev = ''
            if _partner_dev:
                _cod_ag_dev = (_partner_dev.codigo_unico_cliente if _tipo_ag_dev == 'CLI' else _partner_dev.codigo_unico_proveedor) or (picking.partner_id.vat if picking.partner_id else '')
            payload = {
                'empresa': self.empresa_id,
                'dsReferencia': f"DEVOLUCIÓN DE CLIENTE DESDE ODOO: {picking.name}",
                'referencias': [{
                    'referencia': codigo,
                    # tipoReferencia sale del tipo de operación (Tipo de Pedido WIS): para caja
                    # cerrada fin de temporada es 'ODFT'; 'OD' (Orden de Devolución) si no está.
                    'tipoReferencia': picking.picking_type_id.tipo_pedido_wis or 'OD',
                    'codigoAgente': _cod_ag_dev,
                    'tipoAgente': _tipo_ag_dev,
                    'predio': '1',
                    'fechaEstimada': picking.scheduled_date.isoformat() if picking.scheduled_date else None,
                    'observaciones': f"Devolución desde ubicación: {picking.location_id.name}",
                    'detalles': detalles
                }]
            }

            response = self.consultarAPI(
                link="/ReferenciaRecepcion/Create",
                body=payload,
                params=None,
                method="POST", operaciones=True
            )

            response['codigoUnico'] = codigo
            return response

    def insertarLpns(self, picking):
        """Crea en WIS los LPN (cajas) de una devolución de caja cerrada fin de temporada.

        Endpoint: POST /Lpn/Create (spec WIS-WMS API 10.2 §16.1). Crea UN LPN por cada
        `stock.quant.package` presente en las move_lines del picking; sus `detalles` llevan
        el contenido declarado de la caja (producto + cantidad + lote + vencimiento).

        - idExterno = `package.wis_id_externo` o `package.name`.
        - tipo = `picking_type_id.tipo_lpn_wis` (default 'FINTEMP'); si está vacío se omite y
          WIS aplica su parámetro IE_535_TP_LPN_TIPO.
        - cantidadDeclarada = `move_line.quantity` (en 'assigned' ya refleja la caja reservada;
          las cajas viajan por la cadena → el incoming trae `move_line.package_id` del
          predecesor ya en 'assigned', verificado en el flujo 2270->2271).
        - idPacking = número de la referencia de recepción (la misma `referencia` que se envió
          en `insertarDevolucion`), para agrupar los LPN bajo esa referencia. La referencia se
          manda SIEMPRE primero (enviarWS: insertarDevolucion y luego los LPN).

        Fallback (picking sin paquetes): un único LPN con idExterno = `wms_nro_caja` o el
        `codigo_unico`/W-D- y detalles desde `move_ids` (cantidad = product_uom_qty).
        """
        tipo_lpn = (picking.picking_type_id.tipo_lpn_wis or '').strip()
        # Número de la referencia de recepción (idéntico a la `referencia` de insertarDevolucion).
        ref_recepcion = picking.codigo_unico or f"W-D-{picking.id}"
        fecha_venc_default = (datetime.datetime.now() + datetime.timedelta(days=365)).date().isoformat()

        def _fecha_venc(ml):
            """Vencimiento real desde la move_line/lote; None si no aplica."""
            if hasattr(ml, 'expiration_date') and ml.expiration_date:
                return ml.expiration_date.date().isoformat()
            if hasattr(ml, 'lot_id') and ml.lot_id and getattr(ml.lot_id, 'expiration_date', False):
                return ml.lot_id.expiration_date.date().isoformat()
            return None

        # Agrupar move_lines por paquete (la caja cerrada). Prioriza el paquete origen
        # (package_id, el que llega por la cadena); si no, el destino (result_package_id).
        lineas_por_paquete = {}   # paquete -> [move_line, ...]
        sin_paquete = []
        for ml in picking.move_line_ids:
            if (ml.quantity or 0) <= 0:
                continue
            paquete = ml.package_id or ml.result_package_id
            if paquete:
                lineas_por_paquete.setdefault(paquete, []).append(ml)
            else:
                sin_paquete.append(ml)

        lpns = []

        def _detalles_desde_move_lines(move_lines):
            """Consolida move_lines por (producto, lote) en detalles de LPN."""
            agrupado = {}  # (product_id, lot_id) -> dict detalle acumulado
            for ml in move_lines:
                codigo_producto = ml.product_id.codigo_unico or ''
                if not codigo_producto:
                    raise ValidationError(
                        f"No se encontró código único WIS en el producto: {ml.product_id.name}. "
                        f"Sincronícelo con WIS antes de crear el LPN.")
                clave = (ml.product_id.id, ml.lot_id.id if ml.lot_id else False)
                det = agrupado.get(clave)
                if not det:
                    det = {
                        'idLineaSistemaExterno': f"odoo__stock.move.line__{ml.id}",
                        'codigoProducto': codigo_producto,
                        'cantidadDeclarada': 0.0,
                        'fechaVencimiento': _fecha_venc(ml) or fecha_venc_default,
                    }
                    if ml.lot_id:
                        det['identificador'] = ml.lot_id.name
                    agrupado[clave] = det
                det['cantidadDeclarada'] += ml.quantity
            return list(agrupado.values())

        # Caso principal: un LPN por paquete.
        for paquete, move_lines in lineas_por_paquete.items():
            lpn = {
                'idExterno': paquete.wis_id_externo or paquete.name,
                'idPacking': ref_recepcion,
                'detalles': _detalles_desde_move_lines(move_lines),
            }
            if tipo_lpn:
                lpn['tipo'] = tipo_lpn
            lpns.append(lpn)

        # Fallback: el picking no tiene cajas modeladas como paquetes.
        if not lpns:
            detalles_fb = []
            fuente = sin_paquete or picking.move_line_ids
            if fuente:
                detalles_fb = _detalles_desde_move_lines(fuente)
            else:
                for move in picking.move_ids:
                    codigo_producto = move.product_id.codigo_unico or ''
                    if not codigo_producto:
                        raise ValidationError(
                            f"No se encontró código único WIS en el producto: {move.product_id.name}.")
                    detalles_fb.append({
                        'idLineaSistemaExterno': f"odoo__stock.move__{move.id}",
                        'codigoProducto': codigo_producto,
                        'cantidadDeclarada': move.product_uom_qty,
                        'fechaVencimiento': fecha_venc_default,
                    })
            if not detalles_fb:
                _logger.info("[WIS] insertarLpns: picking %s sin líneas para LPN", picking.name)
                return False
            id_externo = picking.wms_nro_caja or picking.codigo_unico or f"W-D-{picking.id}"
            lpn = {'idExterno': id_externo, 'idPacking': ref_recepcion, 'detalles': detalles_fb}
            if tipo_lpn:
                lpn['tipo'] = tipo_lpn
            lpns.append(lpn)

        payload = {
            'empresa': self.empresa_id,
            'dsReferencia': f"Creación de LPN desde Odoo: {picking.name}",
            'lpns': lpns,
        }

        response = self.consultarAPI(
            link="/Lpn/Create",
            body=payload,
            params=None,
            method="POST", operaciones=True
        )
        _logger.info("[WIS] insertarLpns: %s LPN(s) creados para %s", len(lpns), picking.name)
        return response

    def insertarReferenciaRecepcion(self, picking):

        moves = picking.move_ids or (hasattr(picking, 'move_ids_without_package') and picking.move_ids_without_package) or []

        if not moves:
            self.env['wms.integracion.log'].create({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': f"No se detectaron líneas en el picking {picking.name} (state: {picking.state})",
                'picking_id': picking.id,
                'resultado': 'error',
                'detalle': 'move_ids vacío al intentar insertar referencia recepción'
            })
            return False

        
        if picking.scheduled_date:
            fecha_venc_default = picking.scheduled_date.date().isoformat()
        else:
            fecha_venc_default = (datetime.datetime.now() + datetime.timedelta(days=365)).date().isoformat()

        detalles = []
        colocarFecha = False;
        for move in moves:
            codigo_producto = move.product_id.codigo_unico or ''

            if not codigo_producto:
                raise ValidationError(f"No se encontró código único WIS en el producto: {move.product_id.name}. Por favor, asegúrese de que el producto esté sincronizado con WIS antes de enviar el movimiento.")

            # Buscar fecha de vencimiento real en líneas de movimiento (lotes)
            fecha_venc = None
            for ml in move.move_line_ids:
                if hasattr(ml, 'expiration_date') and ml.expiration_date:
                    fecha_venc = ml.expiration_date.date().isoformat()
                    break
                if hasattr(ml, 'lot_id') and ml.lot_id and hasattr(ml.lot_id, 'expiration_date') and ml.lot_id.expiration_date:
                    fecha_venc = ml.lot_id.expiration_date.date().isoformat()
                    break

            detalles.append({
                'idLineaSistemaExterno': f"odoo__stock.move__{move.id}",
                'codigoProducto': codigo_producto,
                'cantidadReferencia': move.product_uom_qty,
                'fechaVencimiento': fecha_venc or fecha_venc_default,
            })

            colocarFecha = True if fecha_venc else False;

        # Código único estandarizado por tipo: W-R-<id del picking> (recepción).
        codigo = picking.codigo_unico or f"W-R-{picking.id}"
        tipo_agente = picking.picking_type_id.tipo_agente_wis or 'PRO'
        _partner_rec = picking._get_wis_partner()
        codigo_agente = (_partner_rec.codigo_unico_cliente if tipo_agente == 'CLI' else _partner_rec.codigo_unico_proveedor) if _partner_rec else ''

        if tipo_agente == 'CLI' and not codigo_agente:
            self.env['wms.integracion.log'].create({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': f"El cliente asociado al picking {picking.name} no tiene un código único de cliente para WIS. Por favor, sincronice el cliente con WIS antes de enviar la referencia de recepción.",
                'picking_id': picking.id,
                'resultado': 'error',
                'detalle': 'El cliente asociado al picking no tiene un código único de cliente para WIS. Por favor, sincronice el cliente con WIS antes de enviar la referencia de recepción.'
            })

            raise ValidationError(f"El cliente asociado al picking {picking.name} no tiene un código único de cliente para WIS. Por favor, sincronice el cliente con WIS antes de enviar la referencia de recepción.")

        if tipo_agente == 'PRO' and not codigo_agente:
            self.env['wms.integracion.log'].create({
                'fecha': fields.Datetime.now(),
                'nivel': 'error',
                'modelo': 'stock.picking',
                'texto': f"El proveedor asociado al picking {picking.name} no tiene un código único de proveedor para WIS. Por favor, sincronice el proveedor con WIS antes de enviar la referencia de recepción.",
                'picking_id': picking.id,
                'resultado': 'error',
                'detalle': 'El proveedor asociado al picking no tiene un código único de proveedor para WIS. Por favor, sincronice el proveedor con WIS antes de enviar la referencia de recepción.'
            })

            raise ValidationError(f"El proveedor asociado al picking {picking.name} no tiene un código único de proveedor para WIS. Por favor, sincronice el proveedor con WIS antes de enviar la referencia de recepción.")



        payload = {
            'empresa': self.empresa_id,
            'dsReferencia': f"RECEPCIÓN DESDE ODOO: {picking.name}",
            'referencias': [{
                'referencia': codigo,
                # tipoReferencia sale del tipo de operación (Tipo de Pedido WIS); 'OC' si no está.
                'tipoReferencia': picking.picking_type_id.tipo_pedido_wis or 'OC',
                'fechaVencimientoOrden': picking.date_done.isoformat() if (colocarFecha and picking.date_done) else None,
                'codigoAgente': codigo_agente,
                'tipoAgente': tipo_agente,
                'predio': '1',
                'fechaEstimada': picking.scheduled_date.isoformat() if picking.scheduled_date else None,
                'detalles': detalles
            }]
        }

        response = self.consultarAPI(
            link="/ReferenciaRecepcion/Create",
            body=payload,
            params=None,
            method="POST", operaciones=True
        )

        response['codigoUnico'] = codigo
        return response

    def actualizarReferenciaRecepcion(self, picking):
        detalles = []
        for move in picking.move_ids:
            codigo_producto = move.product_id.codigo_unico or ''
            if not codigo_producto:
                raise ValidationError(f"No se encontró código único WIS en el producto: {move.product_id.name}.")
            detalles.append({
                'idLineaSistemaExterno': f"odoo__stock.move__{move.id}",
                'codigoProducto': codigo_producto,
                'cantidadOperacion': move.product_uom_qty,
                'tipoOperacion': 'M'
            })

        tipo_agente = picking.picking_type_id.tipo_agente_wis or 'PRO'
        _partner_act = picking._get_wis_partner()
        codigo_agente = (_partner_act.codigo_unico_cliente if tipo_agente == 'CLI' else _partner_act.codigo_unico_proveedor) if _partner_act else ''

        payload = {
            'empresa': self.empresa_id,
            'dsReferencia': f"ACTUALIZACIÓN DESDE ODOO: {picking.name}",
            'referencias': [{
                'referencia': picking.codigo_unico,
                # tipoReferencia sale del tipo de operación (Tipo de Pedido WIS); 'OC' si no está.
                'tipoReferencia': picking.picking_type_id.tipo_pedido_wis or 'OC',
                'codigoAgente': codigo_agente,
                'tipoAgente': tipo_agente,
                'predio': '1',
                'fechaEstimada': picking.scheduled_date.isoformat() if picking.scheduled_date else None,
                'detalles': detalles
            }]
        }

        return self.consultarAPI(
            link="/ModificarDetalleReferencia/Update",
            body=payload,
            params=None,
            method="POST"
        )

    def anularReferenciaRecepcion(self, picking):
        """Spec 1.4: anula una referencia de recepción en WIS (cancelación saliente Odoo→WIS).
        Endpoint: POST /AnulacionReferenciaRecepcion/Update. Identifica la operación por su
        `codigo_unico`. Lanza excepción si WIS responde error (la maneja `action_cancel`).
        """
        partner = picking._get_wis_partner()
        tipo_agente = picking.picking_type_id.tipo_agente_wis or 'PRO'
        codigo_agente = ''
        if partner:
            codigo_agente = (partner.codigo_unico_proveedor if tipo_agente == 'PRO'
                             else partner.codigo_unico_cliente) or ''
        body = {
            'empresa': self.empresa_id,
            'dsReferencia': f'Anulación desde Odoo: {picking.name}',
            'referencias': [{
                'referencia': picking.codigo_unico,
                # tipoReferencia sale del tipo de operación (Tipo de Pedido WIS); 'OC' si no está.
                'tipoReferencia': picking.picking_type_id.tipo_pedido_wis or 'OC',
                'codigoAgente': codigo_agente,
                'tipoAgente': tipo_agente,
            }],
        }
        return self.consultarAPI(
            link='/AnulacionReferenciaRecepcion/Update',
            body=body,
            params=None,
            method='POST',
        )

    def consultar(self):
        _logger.info("ESTO ES SOLO UNA PRUEBA");
        return True;
    
    
    
    def editarReferencia(self, vals):
        detalles = [];


        for line in vals.order_line:
            codigo_producto = line.product_id.codigo_unico or ''
            
            detalles.append({
                'idLineaSistemaExterno': f"odoo__purchase.order.line__{line.id}", 
                'codigoProducto': codigo_producto,
                'cantidadOperacion': line.product_qty,
                "tipoOperacion": "M"
            })


        payload = {
            'empresa': self.empresa_id,
            'dsReferencia': "CREACION DE ORDEN DE COMPRA DESDE ODOO", 
            'referencias': [{
                'referencia': vals.referencia,
                'tipoReferencia': 'OC',
                'codigoAgente': vals.partner_id.codigo_unico_proveedor,
                'tipoAgente': 'PRO',
                'predio': "1",
                'detalles': detalles
            }]
        }

        response = self.consultarAPI(
            link="/ModificarDetalleReferencia/Update",
            body=payload,
            params=None,
            method="POST"
        )

        response['referencia'] = vals.name;

        return response
    
    

    def _consulta_stock_request(self, pagina, filtros=None):
        """Una llamada cruda a `/ConsultaDeStock/GetData`, con su traza.

        No pasa por `consultarAPI` porque ése convierte cualquier status que no
        sea 200 en excepción, y acá **el 400 es una respuesta normal**. Medido
        contra el WIS de pruebas (28-09-2026):

            página más allá del final       400 «No se encontró stock para los filtros enviados.»
            filtro por producto sin stock   400 «No se encontró stock para los filtros enviados.»
            filtro por producto inexistente 400 «Producto: WMSAPI_msg_Error_ProductoNoExiste»

        🔴 Tomar el primero como error fue lo que dejó la conciliación de
        producción repitiendo su última tanda durante horas.

        Devuelve un dict con lo enviado, lo recibido y la clase de respuesta:
        `ok`, `fin` (no hay stock para lo pedido), `no_existe` o `error`.
        """
        self.ensure_one()
        body = {"empresa": self.empresa_id, "pagina": pagina, "filtros": filtros or {}}
        traza = {
            'endpoint': '/ConsultaDeStock/GetData', 'body': body, 'pagina': pagina,
            'producto': (filtros or {}).get('producto'), 'status': 0, 'ms': 0,
            'filas': [], 'clase': 'error', 'mensaje': False, 'respuesta': False,
        }
        t0 = time.time()
        try:
            if not self.apiLink or not self.client_id or not self.client_secret \
                    or not self.url_access_token or not self.empresa_id:
                raise ValidationError(_("Faltan datos para acceder a la API"))
            if not self.token or not self.expiracionToken \
                    or self.expiracionToken < datetime.datetime.now():
                self.renovarToken()
            req = requests.request(
                url=self._get_clean_api_url() + traza['endpoint'], method='POST',
                json=body, timeout=self._timeout(),
                headers={"Content-Type": "application/json", "accept-language": "es",
                         "Authorization": f"Bearer {self.token}"})
        except Exception as e:
            traza.update(ms=int((time.time() - t0) * 1000),
                         mensaje=tools.ustr(e)[:1000])
            return traza

        texto = req.text or ''
        traza.update(status=req.status_code, ms=int((time.time() - t0) * 1000),
                     respuesta=texto[:4000])
        # Los mensajes se buscan también en el JSON decodificado: si el
        # servidor escapa la «ó» como \u00f3, en el texto crudo no aparece.
        busqueda = texto
        try:
            busqueda += json.dumps(req.json(), ensure_ascii=False)
        except Exception:
            pass
        if req.status_code == 200:
            try:
                datos = req.json()
            except ValueError:
                traza['mensaje'] = _("La respuesta no es JSON.")
                return traza
            traza['filas'] = (datos.get('stock') or []) if isinstance(datos, dict) else []
            traza['clase'] = 'ok' if traza['filas'] else 'fin'
        elif req.status_code == 400 and MSG_WIS_SIN_STOCK in busqueda:
            traza.update(clase='fin', mensaje=MSG_WIS_SIN_STOCK)
        elif req.status_code == 400 and MSG_WIS_PRODUCTO_NO_EXISTE in busqueda:
            traza.update(clase='no_existe', mensaje=_("El producto no existe en WIS."))
        else:
            traza['mensaje'] = "HTTP %s: %s" % (req.status_code, texto[:500])
        return traza

    def consultaStockPaginado(self, pagina, filtros=None, traza=None):
        """Una página de `/ConsultaDeStock/GetData` (doc §10.1).

        Devuelve la lista de `{producto, stockGeneral, stockDisponible}`. Lista
        vacía cuando no hay más páginas —WIS lo dice con un 400, ver
        `_consulta_stock_request`—. El tamaño de página lo decide WIS —hoy
        10—: no se puede pedir más desde acá.

        Si se pasa `traza` (un dict), se completa con lo enviado y lo recibido.
        Un error de verdad levanta `ErrorConsultaStockWIS`, que también la lleva.
        """
        resultado = self._consulta_stock_request(pagina, filtros)
        if traza is not None:
            traza.update(resultado)
        if resultado['clase'] == 'error':
            raise ErrorConsultaStockWIS(resultado)
        return resultado['filas']

    def consultaStockProducto(self, codigo, traza=None):
        """Stock de WIS para UN código, distinguiendo por qué no hay número.

        Devuelve `(clase, cantidad)`:
            ('ok', n)            WIS informa stock
            ('sin_stock', 0.0)   el producto existe y WIS dice que no tiene stock
            ('no_existe', None)  WIS no conoce el producto

        Un error de comunicación levanta `ErrorConsultaStockWIS`.
        """
        campo = self.campo_stock_wis or 'stockGeneral'
        resultado = self._consulta_stock_request(1, {"producto": codigo})
        if traza is not None:
            traza.update(resultado)
        clase = resultado['clase']
        if clase == 'error':
            raise ErrorConsultaStockWIS(resultado)
        if clase == 'no_existe':
            return 'no_existe', None
        if clase == 'fin':
            return 'sin_stock', 0.0
        filas = [f for f in resultado['filas'] if f.get('producto') == codigo] \
            or resultado['filas']
        cantidad = filas[0].get(campo)
        if cantidad is None:
            raise ErrorConsultaStockWIS(dict(resultado, mensaje=_(
                "WIS contestó sin el campo %s.") % campo))
        return 'ok', float(cantidad)

    def consultaStockCodigo(self, codigo):
        """Stock de WIS para un código de producto. `None` si WIS no lo informa.

        🔴 **Sale de `/ConsultaDeStock/GetData`, no de `/Producto/GetProducto`.**
        Antes se leía `cantidadGenerica` de la ficha del producto, que es un
        dato del MAESTRO y no el stock. Medido contra el WIS de pruebas:

            producto      cantidadGenerica   stockGeneral
            PR2                        1,0        4.820,0
            PRD-1                     12,0          132,0
            PRD-103779                 0,0        1.117,0

        O sea que la conciliación comparaba el stock de Odoo contra un número
        que no era stock, y con ese 0 de PRD-103779 habría puesto en cero un
        producto con 1.117 unidades en WIS.

        🔴 Devolver `None` y no `0` es deliberado: quien llama tiene que poder
        distinguir «WIS dice que no hay» de «WIS no contestó». Tomar lo segundo
        como cero pone en cero productos que sólo no se pudieron consultar, y
        eso termina en movimientos de inventario con valuación y asientos.
        """
        if not codigo:
            return None
        filas = self.consultaStockPaginado(1, {"producto": codigo})
        if not filas:
            return None
        return filas[0].get(self.campo_stock_wis or 'stockGeneral')

    def consultaStock(self, vals):
        return self.consultaStockCodigo(vals['codigo_unico']) or 0

    def consultaStockBulk(self, variantes):
        
        if not self.token or self.expiracionToken < datetime.datetime.now():
            self.renovarToken()

        resultado = {}
        for var in variantes:
            if not var.codigo_unico:
                continue
            try:
                resultado[var.id] = self.consultaStockCodigo(var.codigo_unico)
            except Exception as e:
                _logger.warning(f"No se pudo obtener stock WIS para {var.display_name}: {str(e)}")
                resultado[var.id] = None
        return resultado

    def sincronizarClientesDesdeWIS(self, clientes, conciliacion_id=None):
        """Consulta cada cliente en WIS y, si los datos difieren, actualiza Odoo.

        WIS es la fuente de verdad. Campos sincronizados WIS → Odoo:
          descripcion → name
          telefonoPrincipal → phone
          direccion → street

        Returns dict con 'actualizados', 'sin_cambios', 'errores', 'errores_detalle'.
        """
        actualizados = 0
        sin_cambios  = 0
        errores      = 0
        errores_detalle = []

        for cliente in clientes:
            if not cliente.codigo_unico:
                continue
            try:
                wis = self.getCliente(cliente.codigo_unico)

                cambios = {}
                detalle_diffs = []

                # descripcion → name
                desc_wis = (wis.get('descripcion') or '').strip()
                if desc_wis and desc_wis != (cliente.name or '').strip():
                    cambios['name'] = desc_wis
                    detalle_diffs.append(f"name: Odoo='{cliente.name}' → WIS='{desc_wis}'")

                # telefonoPrincipal → phone
                tel_wis = (wis.get('telefonoPrincipal') or '').strip()
                if tel_wis and tel_wis != (cliente.phone or '').strip():
                    cambios['phone'] = tel_wis
                    detalle_diffs.append(f"phone: Odoo='{cliente.phone}' → WIS='{tel_wis}'")

                # direccion → street (primer segmento de la dirección)
                dir_wis = (wis.get('direccion') or '').strip()
                if dir_wis and dir_wis != (cliente.street or '').strip():
                    cambios['street'] = dir_wis
                    detalle_diffs.append(f"street: Odoo='{cliente.street}' → WIS='{dir_wis}'")

                if cambios:
                    cliente.with_context(no_reindex=True, skip_wis_sync=True).write(cambios)
                    cliente.message_post(
                        body=f"Cliente actualizado desde WIS. Cambios: {', '.join(detalle_diffs)}"
                    )
                    actualizados += 1
                    _logger.info("[WIS] sincronizarClientesDesdeWIS | %s actualizado | %s",
                                 cliente.name, ', '.join(detalle_diffs))
                    if conciliacion_id:
                        self.env['logs.conciliacion'].create({
                            'conciliacion_id': conciliacion_id,
                            'texto': f"{cliente.name} actualizado en Odoo desde WIS: {', '.join(detalle_diffs)}",
                            'modelo': 'res.partner',
                            'nivel': 'info',
                            'fecha': fields.Datetime.now(),
                        })
                else:
                    sin_cambios += 1

            except Exception as e:
                errores += 1
                errores_detalle.append(f"{cliente.name}: {str(e)}")
                _logger.error("[WIS] sincronizarClientesDesdeWIS | error en %s: %s",
                              cliente.name, str(e))
                if conciliacion_id:
                    self.env['logs.conciliacion'].create({
                        'conciliacion_id': conciliacion_id,
                        'texto': f"Error al sincronizar cliente {cliente.name} desde WIS: {str(e)}",
                        'modelo': 'res.partner',
                        'nivel': 'error',
                        'fecha': fields.Datetime.now(),
                    })

        _logger.info(
            "[WIS] sincronizarClientesDesdeWIS | FINALIZADO | actualizados=%d | sin_cambios=%d | errores=%d",
            actualizados, sin_cambios, errores
        )
        return {
            'actualizados':    actualizados,
            'sin_cambios':     sin_cambios,
            'errores':         errores,
            'errores_detalle': errores_detalle,
        }

    def sincronizarProductosDesdeWIS(self, variantes, conciliacion_id=None):
        """Consulta cada producto en WIS y, si los datos difieren, actualiza Odoo.

        WIS es la fuente de verdad. Odoo se actualiza para reflejar lo que WIS tiene.

        Returns dict con 'actualizados', 'sin_cambios', 'errores', 'errores_detalle'.
        """
        actualizados = 0
        sin_cambios = 0
        errores = 0
        errores_detalle = []

        # Campos que se sincronizan WIS → Odoo
        # clave WIS : (campo Odoo, función de conversión opcional)
        CAMPOS_SYNC = {
            'descripcion': 'name',
            'pesoNeto':    'weight',
            'precioVenta': 'list_price',
            'activo':      'active',
        }

        for variant in variantes:
            if not variant.codigo_unico:
                continue
            try:
                wis = self.getProducto(variant.codigo_unico)

                cambios = {}
                detalle_diffs = []

                for campo_wis, campo_odoo in CAMPOS_SYNC.items():
                    val_wis  = wis.get(campo_wis)
                    val_odoo = getattr(variant, campo_odoo)

                    # Normalizar nombre: WIS puede devolverlo en mayúsculas
                    if campo_wis == 'descripcion' and val_wis:
                        val_wis = val_wis.strip()

                    if val_wis is not None and val_wis != val_odoo:
                        cambios[campo_odoo] = val_wis
                        detalle_diffs.append(
                            f"{campo_wis}: Odoo='{val_odoo}' → WIS='{val_wis}'"
                        )

                # Categoría: buscar por nombre en Odoo
                cat_wis = wis.get('categoria1', '').strip() if wis.get('categoria1') else ''
                if cat_wis and variant.categ_id.name != cat_wis:
                    categoria = self.env['product.category'].search(
                        [('name', '=', cat_wis)], limit=1
                    )
                    if categoria:
                        cambios['categ_id'] = categoria.id
                        detalle_diffs.append(
                            f"categoria1: Odoo='{variant.categ_id.name}' → WIS='{cat_wis}'"
                        )

                if cambios:
                    variant.with_context(_avoid_wms=True).write(cambios)
                    variant.message_post(
                        body=f"Producto actualizado desde WIS. Cambios: {', '.join(detalle_diffs)}"
                    )
                    actualizados += 1
                    _logger.info("[WIS] sincronizarDesdeWIS | %s actualizado | %s",
                                 variant.display_name, ', '.join(detalle_diffs))

                    if conciliacion_id:
                        self.env['logs.conciliacion'].create({
                            'conciliacion_id': conciliacion_id,
                            'texto': f"{variant.name} actualizado en Odoo desde WIS: {', '.join(detalle_diffs)}",
                            'modelo': 'product.product',
                            'nivel': 'info',
                            'fecha': fields.Datetime.now(),
                        })
                else:
                    sin_cambios += 1

            except Exception as e:
                errores += 1
                errores_detalle.append(f"{variant.display_name}: {str(e)}")
                _logger.error("[WIS] sincronizarDesdeWIS | error en %s: %s",
                              variant.display_name, str(e))
                if conciliacion_id:
                    self.env['logs.conciliacion'].create({
                        'conciliacion_id': conciliacion_id,
                        'texto': f"Error al sincronizar {variant.name} desde WIS: {str(e)}",
                        'modelo': 'product.product',
                        'nivel': 'error',
                        'fecha': fields.Datetime.now(),
                    })

        _logger.info(
            "[WIS] sincronizarDesdeWIS | FINALIZADO | actualizados=%d | sin_cambios=%d | errores=%d",
            actualizados, sin_cambios, errores
        )
        return {
            'actualizados': actualizados,
            'sin_cambios':  sin_cambios,
            'errores':      errores,
            'errores_detalle': errores_detalle,
        }

    def getProducto(self, codigo):
        payload = {
            "empresa": self.empresa_id,
            "codigo": codigo
        }

        response = self.consultarAPI(
            link="/Producto/GetProducto",
            params=payload,
            method="GET",
            body=None
        )

        return response

    def getCliente(self, vat):
        payload = {
            "empresa": self.empresa_id,
            "codigo": vat,
            "tipo": "CLI"
        }

        response = self.consultarAPI(
            link="/Agente/GetAgente",
            params=payload,
            method="GET",
            body="None"
        )

        return response

    def getAgente(self, codigo, tipo):
        """Consulta un agente en WIS por código y tipo ('CLI' o 'PRO')."""
        payload = {
            "empresa": self.empresa_id,
            "codigo": codigo,
            "tipo": tipo,
        }
        return self.consultarAPI(
            link="/Agente/GetAgente",
            params=payload,
            method="GET",
            body=None,
        )

    def conciliarClientes(self, clientes, conciliacion_id=None):
        cantidad = 0;

        for vals in clientes:
            try:
                vat_clean = vals.codigo_unico;
                name_clean = (vals.name or "").upper()
                street_clean = (vals.street or "").upper()
                city_clean = (vals.city or "").upper()
                phone_clean = (vals.phone or "").replace(" ", "").replace("-", "");

                country_code = "UY"  
                if vals.country_id and vals.country_id.code:
                    country_code = vals.country_id.code.upper()

                punto_entrega_parts = []
            
                if vals.street:
                    punto_entrega_parts.append(f"Calle: {vals.street}")
                if vals.street2:
                    punto_entrega_parts.append(f"Esquina: {vals.street2}")
                
                if vals.city:
                    ciudad_codigo = vals.city
                    if vals.zip:
                        ciudad_codigo += f" (CP: {vals.zip})"
                    punto_entrega_parts.append(ciudad_codigo)
                elif vals.zip:
                    punto_entrega_parts.append(f"CP: {vals.zip}")
                
                if vals.state_id and vals.state_id.name:
                    punto_entrega_parts.append(f"Provincia: {vals.state_id.name}")
                
                if hasattr(vals, 'barrio') and vals.barrio:
                    punto_entrega_parts.append(f"Barrio: {vals.barrio}")
                elif hasattr(vals, 'l10n_uy_barrio') and vals.l10n_uy_barrio:
                    punto_entrega_parts.append(f"Barrio: {vals.l10n_uy_barrio}")
                
                if hasattr(vals, 'ref') and vals.ref:
                    punto_entrega_parts.append(f"Ref: {vals.ref}")
                
                punto_entrega = " - ".join(punto_entrega_parts) if punto_entrega_parts else "Sin dirección especificada"
                
                punto_entrega = punto_entrega[:200] 

                try:

                    response = self.getCliente(vat_clean);

                except Exception as e:
                    _logger.info("No se encontró el cliente en WIS, se intentará crear uno nuevo. Error: %s", str(e))
                    self.insertarClienteOrSupplier(vals, 'CLI');
                    continue

                if response.get('codigoAgente') != f"CLI-{vat_clean}" or response.get('descripcion') != name_clean or response.get('direccion') != punto_entrega or response.get('telefonoPrincipal') != phone_clean:
                    if conciliacion_id:
                        self.env['logs.conciliacion'].create({
                            'texto': f"El cliente/proveedor {vals.name} será actualizado en WIS.",
                            'modelo': 'res.partner',
                            'fecha': fields.Datetime.now(),
                            'conciliacion_id': conciliacion_id
                        })

                        if response.get('codigoAgente') != f"CLI-{vat_clean}":
                            self.env['logs.conciliacion'].create({
                                'texto': f"Actualizando código de {vals.name} de {response.get('codigoAgente')} a CLI-{vat_clean}",
                                'modelo': 'res.partner',
                                'fecha': fields.Datetime.now(),
                                'conciliacion_id': conciliacion_id
                            })

                        if response.get('descripcion') != name_clean:
                            self.env['logs.conciliacion'].create({
                                'texto': f"Actualizando nombre de {vals.name} de '{response.get('descripcion')}' a '{name_clean}'",
                                'modelo': 'res.partner',
                                'fecha': fields.Datetime.now(),
                                'conciliacion_id': conciliacion_id
                            })

                        if response.get('direccion') != punto_entrega:
                            self.env['logs.conciliacion'].create({
                                'texto': f"Actualizando dirección de {vals.name} de '{response.get('direccion')}' a '{punto_entrega}'",
                                'modelo': 'res.partner',
                                'fecha': fields.Datetime.now(),
                                'conciliacion_id': conciliacion_id
                            })
                        
                        


                    response = self.insertarClienteOrSupplier(vals, 'CLI');

                    if conciliacion_id:
                        self.env['logs.conciliacion'].create({
                            'texto': f"Respuesta de la API para {vals.name}: {response}",
                            'modelo': 'res.partner',
                            'fecha': fields.Datetime.now(),
                            'conciliacion_id': conciliacion_id
                        })
                    vals.message_post(body=f"El cliente/proveedor {vals.name} será actualizado en WIS.")
                



                if conciliacion_id:
                    self.env['logs.conciliacion'].create({
                        'texto': f"Respuesta de la API para {vals.name}: {response}",
                        'modelo': 'res.partner',
                        'fecha': fields.Datetime.now(),
                        'conciliacion_id': conciliacion_id
                    })

                cantidad += 1;
                vals.message_post(body=f"Se insertó/actualizó el cliente en WIS. Respuesta de la API: {response}")
            except Exception as e:
                self.env['logs.conciliacion'].create({
                    'texto': f"Error al procesar {vals.name}: {str(e)}",
                    'modelo': 'res.partner',
                    'nivel': 'error',
                    'fecha': fields.Datetime.now(),
                    'conciliacion_id': conciliacion_id
                })


        self.env['logs.conciliacion'].create({
            'texto': f"Se insertaron/actualizaron: {cantidad} clientes/proveedores",
            'modelo': 'res.partner',
            'fecha': fields.Datetime.now(),
            'conciliacion_id': self.id
        })
        return;

    

    def consultarProductos(self, variantes, conciliacion_id=None):
        cantidad = 0
        cantidadErrores = 0;

        for vals in variantes:
            try:
                response = self.getProducto(vals.codigo_unico)

                if conciliacion_id:
                    self.env['logs.conciliacion'].create({
                        'texto': f"Consultando producto {vals.name} en WIS...",
                        'modelo': 'product.product',
                        'fecha': fields.Datetime.now(),
                        'conciliacion_id': conciliacion_id
                    })

                nombre_odoo = vals.name[:65] if len(vals.name) > 65 else vals.name
                categoria_odoo = vals.categ_id.name if vals.categ_id else ""

                comparaciones = {
                    'descripcion':      (response.get('descripcion'),     nombre_odoo),
                    'precioVenta':    (response.get('precioVenta'),    vals.list_price),
                    
                    'pesoNeto':         (response.get('pesoNeto'),         vals.weight),
                    'categoria1':       (response.get('categoria1'),       categoria_odoo),
                    'activo':           (response.get('activo'),           vals.active),
                }

                diferencias = {
                    campo: {'wis': val_wis, 'odoo': val_odoo}
                    for campo, (val_wis, val_odoo) in comparaciones.items()
                    if val_wis != val_odoo
                }

                if diferencias:
                    detalle_diffs = ", ".join(
                        f"{campo}: WIS='{d['wis']}' → Odoo='{d['odoo']}'"
                        for campo, d in diferencias.items()
                    )

                    if conciliacion_id:
                        self.env['logs.conciliacion'].create({
                            'texto': f"Diferencias encontradas en {vals.name}: {detalle_diffs}",
                            'modelo': 'product.product',
                            'fecha': fields.Datetime.now(),
                            'conciliacion_id': conciliacion_id
                        })

                    try:
                        resAPI = self.insertarProducto(vals)

                        if conciliacion_id:
                            self.env['logs.conciliacion'].create({
                                'texto': f"Producto {vals.name} actualizado en WIS. Respuesta: {resAPI}",
                                'modelo': 'product.product',
                                'fecha': fields.Datetime.now(),
                                'conciliacion_id': conciliacion_id
                            })

                        vals.message_post(body=f"Producto actualizado en WIS. Cambios: {detalle_diffs}")
                        cantidad += 1

                    except Exception as update_err:
                        err_str = str(update_err)
                        if 'ManejoIdentificador' in err_str and 'No se permite modificar' in err_str:
                            # El producto ya existe en WIS con tracking asignado.
                            # Este campo no se puede cambiar una vez que hay movimientos.
                            # Se omite sin contar como error.
                            if conciliacion_id:
                                self.env['logs.conciliacion'].create({
                                    'texto': f"Producto {vals.name} omitido: manejoIdentificador bloqueado en WIS (producto en uso). Sin impacto.",
                                    'modelo': 'product.product',
                                    'nivel': 'warning',
                                    'fecha': fields.Datetime.now(),
                                    'conciliacion_id': conciliacion_id
                                })
                        else:
                            raise

                else:
                    if conciliacion_id:
                        self.env['logs.conciliacion'].create({
                            'texto': f"Producto {vals.name} está sincronizado con WIS, sin diferencias.",
                            'modelo': 'product.product',
                            'fecha': fields.Datetime.now(),
                            'conciliacion_id': conciliacion_id
                        })

            except Exception as e:
                self.env['logs.conciliacion'].create({
                    'texto': f"Error al procesar {vals.name}: {str(e)}",
                    'modelo': 'product.product',
                    'nivel': 'error',
                    'fecha': fields.Datetime.now(),
                    'conciliacion_id': conciliacion_id
                })
                cantidadErrores += 1

        _logger.info("Conciliación finalizada. Productos actualizados: %s, Errores: %s", cantidad, cantidadErrores)

        self.env['logs.conciliacion'].create({
            'texto': f"Conciliación finalizada. Productos actualizados: {cantidad}",
            'modelo': 'product.product',
            'fecha': fields.Datetime.now(),
            'conciliacion_id': conciliacion_id
        })

        if conciliacion_id:
            conciliacion = self.env['conciliacion.maestros'].browse(conciliacion_id)
            if cantidadErrores == 0:
                conciliacion.estado = 'completado'
            else:
                conciliacion.estado = 'completado_con_errores'
        return


    def conciliarStockProducto(self, variant, conciliacion_id=None, cantidad_wis=None):

        if not self.ubicacionesAConsultar:
            if conciliacion_id:
                self.env['logs.conciliacion.stock'].create({
                    'texto': 'No hay ubicaciones configuradas para consultar stock en la integración WIS.',
                    'nivel': 'warning',
                    'conciliacion_id': conciliacion_id
                })
            return

        if not variant.codigo_unico:
            if conciliacion_id:
                self.env['logs.conciliacion.stock'].create({
                    'texto': f'El producto {variant.display_name} no tiene código único en WIS. Se omite.',
                    'nivel': 'warning',
                    'conciliacion_id': conciliacion_id
                })
            return

        quants = self.env['stock.quant'].search([
            ('product_id', '=', variant.id),
            ('location_id', 'in', self.ubicacionesAConsultar.ids)
        ])
        cantidad_odoo = sum(quants.mapped('quantity'))

        if cantidad_wis is None:
            cantidad_wis = self.consultaStock(variant)

        diferencia = abs(cantidad_odoo - cantidad_wis)

        if diferencia >= self.diferenciaMinima:
            if conciliacion_id:
                self.env['logs.conciliacion.stock'].create({
                    'texto': (
                        f'Diferencia de stock en {variant.display_name}: '
                        f'Odoo={cantidad_odoo} | WIS={cantidad_wis} | Diferencia={diferencia}'
                    ),
                    'nivel': 'warning',
                    'conciliacion_id': conciliacion_id
                })


                if not self.ubicacionReponerStock:
                    if conciliacion_id:
                        self.env['logs.conciliacion.stock'].create({
                            'texto': (
                                f'No se puede ajustar stock de {variant.display_name}: '
                                f'no hay ubicación de reposición configurada.'
                            ),
                            'nivel': 'error',
                            'conciliacion_id': conciliacion_id
                        })
                    return

                quant_ajuste = self.env['stock.quant'].search([
                    ('product_id', '=', variant.id),
                    ('location_id', '=', self.ubicacionReponerStock.id),
                ], limit=1)

                if quant_ajuste:
                    quant_ajuste.write({
                        'inventory_quantity': cantidad_wis,
                    })
                else:
                    self.env['stock.quant'].create({
                        'product_id': variant.id,
                        'location_id': self.ubicacionReponerStock.id,
                        'inventory_quantity': cantidad_wis
                    })
        else:
            if conciliacion_id:
                self.env['logs.conciliacion.stock'].create({
                    'texto': (
                        f'Stock de {variant.display_name} dentro del margen. '
                        f'Odoo={cantidad_odoo} | WIS={cantidad_wis}'
                    ),
                    'nivel': 'info',
                    'conciliacion_id': conciliacion_id
                })

    def consultarCodigosBarras(self, variantes, conciliacion_id):

        
        self.env['logs.conciliacion'].create({
            'texto': f"Comenzando la consulta de códigos de barra en WIS para {len(variantes)} productos",
            'modelo': 'product.product',
            'fecha': fields.Datetime.now(),
            'conciliacion_id': conciliacion_id
        })

        for vals in variantes:
            try:

                if not vals.barcode:
                    continue;

                codigosBarras = vals.barcode.split(',');

                for cod in codigosBarras:
                    # `cod` es un string: se consulta por código, no por record.
                    response = self._existe_barcode_codigo(cod);

                    insertar = None

                    if response == False:
                        self.env['logs.conciliacion'].create({
                            'texto': f"El código de barra {cod} no existe en WIS para el producto {vals.name}, se procederá a insertarlo.",
                            'modelo': 'product.product',
                            'fecha': fields.Datetime.now(),
                            'conciliacion_id': conciliacion_id
                        })

                        insertar = self.insertarBarcode(vals);
                    else:
                        self.env['logs.conciliacion'].create({
                            'texto': f"El código de barra {cod} ya existe en WIS para el producto {vals.name}, no se realizará ninguna acción.",
                            'modelo': 'product.product',
                            'fecha': fields.Datetime.now(),
                            'conciliacion_id': conciliacion_id
                        })

                    vals.message_post(body=f"Se procesó el código de barra {cod}. Respuesta de la API: {insertar if response == False else 'El código ya existía, no se insertó.'}")



                pass
            except Exception as e:
                self.env['logs.conciliacion'].create({
                    'texto': f"Error al procesar {vals.name}: {str(e)}",
                    'modelo': 'product.product',
                    'nivel': 'error',
                    'fecha': fields.Datetime.now(),
                    'conciliacion_id': conciliacion_id
                })




class IntegracionWISWebHooks(models.Model):
    _name = "integracion_wis.integracion_wis_webhook"
    _description = "Configuración de Webhooks para la integración con WIS"

    company_id = fields.Many2one(
        'res.company',
        string='Compañía',
        required=True,
        ondelete='cascade',
        help='Compañía para la cual se configura el Webhook'
    )

    claveSecreta = fields.Char(
        string='Clave Secreta',
        help="Clave secreta para autenticar las solicitudes del Webhook",
        required=True
    )

