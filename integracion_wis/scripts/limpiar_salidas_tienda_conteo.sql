-- Tarea 3911, etapa 1: conteos esperados de UNA tienda, para limpiar_salidas_tienda.py.
-- Sólo lee. Son las mismas reglas que SQL_LINEAS del script, sumadas por motivo. Si cambia una hay
-- que cambiar la otra: la prueba «casos» compara las dos motivo por motivo.
-- Antes de correrla, cambiar el 0 de «l.id = 0» por el id de la Salida de la tienda.
-- ESPERADO_LINEAS y ESPERADO_U: suma de «lineas» y de «u_bajan» de las filas con se_limpia = true.
WITH salida AS MATERIALIZED (
  SELECT l.id, l.parent_path
    FROM stock_location l
   WHERE l.id = 0 AND l.usage = 'internal' AND l.complete_name LIKE 'POLO/Salida%'
), lin AS MATERIALIZED (
  SELECT m.id, p.state AS estado_op, m.product_id,
         m.product_uom_qty::float8 AS pedida, m.product_qty::float8 AS pedida_b,
         COALESCE(m.quantity, 0)::float8 AS reservada,
         (p.sale_id IS NOT NULL OR m.sale_line_id IS NOT NULL) AS con_venta,
         (GREATEST(m.create_date, p.create_date) >= '2026-12-24 20:07:00') AS nueva,
         COALESCE(p.wis_envio_retenido, false) AS retenida,
         (um.factor / up.factor)::float8 AS factor, um.rounding::float8 AS redondeo
    FROM salida s
    JOIN stock_move m ON m.location_id = s.id AND m.state NOT IN ('done', 'cancel')
    JOIN stock_picking p ON p.id = m.picking_id AND p.picking_type_id IN (2, 313)
    JOIN stock_location d ON d.id = m.location_dest_id AND d.usage = 'transit'
    JOIN product_product pp ON pp.id = m.product_id
    JOIN product_template pt ON pt.id = pp.product_tmpl_id
    JOIN uom_uom um ON um.id = m.product_uom
    JOIN uom_uom up ON up.id = pt.uom_id
   WHERE true
), ori AS MATERIALIZED (
  SELECT lin.id,
         count(*) FILTER (WHERE mo.state = 'done') AS hechos,
         count(*) FILTER (WHERE mo.state NOT IN ('done', 'cancel')) AS vivos,
         COALESCE(sum(mo.product_qty) FILTER (WHERE mo.state NOT IN ('done', 'cancel')),
                  0)::float8 AS abierta_b,
         count(*) FILTER (WHERE mo.state NOT IN ('done', 'cancel')
                            AND COALESCE(po.create_date, mo.create_date)
                                >= '2026-12-24 20:07:00') AS nuevos,
         count(*) FILTER (WHERE mo.state NOT IN ('done', 'cancel')
                            AND (SELECT count(*) FROM stock_move_move_rel r2
                                  WHERE r2.move_orig_id = mo.id) <> 1) AS compartidos
    FROM lin
    JOIN stock_move_move_rel r ON r.move_dest_id = lin.id
    JOIN stock_move mo ON mo.id = r.move_orig_id
    LEFT JOIN stock_picking po ON po.id = mo.picking_id
   GROUP BY lin.id
), des AS MATERIALIZED (
  SELECT lin.id, count(*) AS destinos, min(r.move_dest_id) AS recepcion_id,
         count(*) FILTER (WHERE re.state = 'done') AS recibidas,
         count(*) FILTER (WHERE re.state = 'cancel') AS anuladas,
         bool_or(rl.usage <> 'transit' OR re.product_id <> lin.product_id
                 OR re.picking_id IS NULL OR rp.sale_id IS NOT NULL OR re.sale_line_id IS NOT NULL
                 OR EXISTS (SELECT 1 FROM stock_move_move_rel r3
                              JOIN stock_move sig ON sig.id = r3.move_dest_id
                             WHERE r3.move_orig_id = re.id
                               AND sig.state NOT IN ('done', 'cancel'))) AS rara
    FROM lin
    JOIN stock_move_move_rel r ON r.move_orig_id = lin.id
    JOIN stock_move re ON re.id = r.move_dest_id
    JOIN stock_location rl ON rl.id = re.location_id
    LEFT JOIN stock_picking rp ON rp.id = re.picking_id
   GROUP BY lin.id
), stk AS MATERIALIZED (
  SELECT q.product_id,
         sum(GREATEST(q.quantity - q.reserved_quantity, 0))::float8 AS libre,
         sum(q.quantity - q.reserved_quantity)::float8 AS neto
    FROM salida s
    JOIN stock_location l ON l.parent_path LIKE s.parent_path || '%'
    JOIN stock_quant q ON q.location_id = l.id
   WHERE q.product_id IN (SELECT lin.product_id FROM lin)
   GROUP BY q.product_id
), dec AS MATERIALIZED (
  SELECT lin.pedida, lin.pedida_b, lin.factor,
         LEAST(lin.pedida, CEIL((COALESCE(ori.abierta_b, 0) * lin.factor / lin.redondeo
                                 - 0.0001)::numeric)::float8 * lin.redondeo) AS cubierta,
         CASE
           WHEN lin.estado_op NOT IN ('assigned', 'confirmed', 'waiting')
                THEN 'fuera del filtro: operación en otro estado'
           WHEN lin.con_venta THEN 'fuera del filtro: con venta'
           WHEN lin.reservada <> 0 THEN 'fuera del filtro: con cantidad reservada'
           WHEN lin.retenida THEN 'fuera del filtro: operación retenida'
           WHEN COALESCE(ori.hechos, 0) > 0 THEN 'origen con algo hecho'
           WHEN COALESCE(ori.compartidos, 0) > 0 THEN 'origen compartido'
           WHEN COALESCE(ori.nuevos, 0) > 0 THEN 'pedido nuevo'
           WHEN lin.pedida_b - COALESCE(ori.abierta_b, 0) < 0.0001 THEN 'coincide con su origen'
           WHEN lin.nueva THEN 'REVISAR salida nueva: ' || gru.grupo
           WHEN COALESCE(stk.libre, 0) > 0.0001 THEN 'REVISAR stock libre en la Salida: ' || gru.grupo
           WHEN des.recibidas > 0 THEN 'REVISAR recepción ya hecha: ' || gru.grupo
           WHEN des.anuladas = des.destinos AND COALESCE(ori.vivos, 0) > 0
                THEN 'REVISAR recepciones canceladas: ' || gru.grupo
           WHEN COALESCE(des.destinos, 0) <> 1 AND COALESCE(des.anuladas, 0) <> COALESCE(des.destinos, -1)
                THEN 'REVISAR sin una sola recepción: ' || gru.grupo
           WHEN des.rara THEN 'REVISAR recepción fuera de lo esperado: ' || gru.grupo
           ELSE gru.grupo
         END AS motivo
    FROM lin
    LEFT JOIN ori ON ori.id = lin.id
    LEFT JOIN des ON des.id = lin.id
    LEFT JOIN stk ON stk.product_id = lin.product_id
   CROSS JOIN LATERAL (
         SELECT CASE WHEN COALESCE(ori.vivos, 0) = 0 THEN 'sin origen vivo'
                     WHEN ori.abierta_b < 0.0001 THEN 'preparo en 0'
                     ELSE 'recorte' END AS grupo) gru
), fin AS MATERIALIZED (
  SELECT dec.pedida_b, dec.factor, dec.motivo,
         CASE WHEN dec.motivo IN ('sin origen vivo', 'preparo en 0') THEN 0
              WHEN dec.motivo = 'recorte' THEN dec.cubierta
              ELSE dec.pedida END AS queda
    FROM dec
)
SELECT '3911-conteo'::text AS consulta,
       (fin.pedida_b - fin.queda / fin.factor > 0.0001) AS se_limpia, fin.motivo,
       count(*) AS lineas, sum(fin.pedida_b) AS u_pedidas,
       sum(fin.pedida_b - fin.queda / fin.factor) AS u_bajan
  FROM fin
 GROUP BY 1, 2, 3
 ORDER BY 2 DESC, 3
 LIMIT 40
