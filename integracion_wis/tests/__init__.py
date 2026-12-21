# E2E de webhooks: run_webhooks_e2e.py (contra Odoo en background).
# Benchmark de productos: bench_productos_wis.py (sin Odoo).
from . import test_integracion_productos
from . import test_conciliacion_stock_fases
from . import test_pedido_memo
from . import test_cola_pickings
from . import test_rendimiento_wis
from . import test_cola_productos_prioridad
from . import test_reintentos_wis
from . import test_webhook_multipedido
from . import test_wizard_integrar_sin_respuesta
from . import test_no_agrupar_parciales
from . import test_envios_y_reproceso
from . import test_notificacion_entregas
from . import test_conciliacion_productos
from . import test_recuperar_lineas
from . import test_webhook_camion_grande
from . import test_config_cache
from . import test_cola_bajo_carga
from . import test_reenvio_camion
from . import test_reproceso_no_redespacha
from . import test_anulacion_lineas_cero
from . import test_almacenamiento_parcial
from . import test_reenvio_envio_fallido
from . import test_agente_largos
from . import test_pedido_extras
