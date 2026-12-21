# -*- coding: utf-8 -*-
from odoo import models

# Campo de /Pedido/Create donde va el pedido web: texto libre de la cabecera, «Información
# adicional» en la API de WIS 10.2. Si WIS pide otro (`memo1`, `anexo1`…), se cambia acá.
CAMPO_WIS_PEDIDO_WEB = 'memo'
LARGO_CAMPO_WIS_PEDIDO_WEB = 1000


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _fenicio_pedido_web(self):
        """Texto que identifica el pedido web: «Pedido WEB #94274 - SOFEN00035» (ticket 3808).

        Primero el número que Fenicio le muestra al cliente, después la venta de Odoo. Lo
        usan la adenda del e-Remito y el pedido a WIS, para que digan siempre lo mismo. En
        una venta anterior a que se guardara el número va el ID de Fenicio, que hasta ahora
        coincide con él.

        Returns:
            str: el texto, o vacío si el traslado no viene de una venta de Fenicio.
        """
        self.ensure_one()
        # sudo: lo arma también el envío a WIS, y un usuario de depósito sin acceso a la
        # compañía de la venta no puede trabar ese envío por leerla.
        venta = self.sudo().sale_id
        numero = venta.numero_orden_fenicio or venta.id_order_fenicio
        if not numero:
            return ''
        # Texto fijo, sin traducir: es un dato para el depósito y para WIS, y tiene que ser el
        # mismo sea cual sea el idioma de quien dispara el envío.
        return f"Pedido WEB #{numero} - {venta.name}"

    def _get_remito_adenda(self):
        """Agrega el pedido web a la adenda del e-Remito, al final (después de los paquetes).

        El depósito identifica el pedido por el número de Fenicio; el e-Remito sólo llevaba
        los paquetes. Sin venta de Fenicio la adenda queda tal cual.
        """
        adenda = super()._get_remito_adenda()
        pedido = self._fenicio_pedido_web()
        if not pedido:
            return adenda
        return f"{adenda}\n{pedido}" if adenda else pedido

    def _wis_extras_pedido(self):
        """Manda a WIS el pedido web, para que el depósito lo identifique (ticket 3808).

        El mismo texto que el e-Remito. Un traslado sin venta de Fenicio no agrega nada.
        """
        extras = super()._wis_extras_pedido()
        pedido = self._fenicio_pedido_web()
        if pedido:
            # WIS mide el largo en bytes (ver el recorte del agente, 0.14.18).
            recortado = pedido.encode()[:LARGO_CAMPO_WIS_PEDIDO_WEB].decode(errors='ignore')
            extras = dict(extras, **{CAMPO_WIS_PEDIDO_WEB: recortado})
        return extras
