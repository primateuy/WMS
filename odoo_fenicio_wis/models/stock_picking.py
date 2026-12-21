# -*- coding: utf-8 -*-
from odoo import _, models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _fenicio_pedido_web(self):
        """Texto que identifica el pedido web: «Pedido WEB #94274 - SOFEN00035» (ticket 3808).

        Primero el número que Fenicio le muestra al cliente, después la venta de Odoo. Lo
        usa todo lo que tenga que nombrar el pedido (la adenda del e-Remito), para que diga
        siempre lo mismo. En una venta anterior a que se guardara el número va el ID de
        Fenicio, que hasta ahora coincide con él.

        Returns:
            str: el texto, o vacío si el traslado no viene de una venta de Fenicio.
        """
        self.ensure_one()
        venta = self.sale_id
        numero = venta.numero_orden_fenicio or venta.id_order_fenicio
        if not numero:
            return ''
        return _("Pedido WEB #%(numero)s - %(venta)s", numero=numero, venta=venta.name)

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
