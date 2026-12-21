"""Costeo del inventario por capas: salidas FIFO, devoluciones LIFO por FP.

Todo StockMovement que se guarda pasa por aquí dentro de la misma transacción
(evento after_flush), así que da igual desde qué pantalla se registre: o quedan
el movimiento, la existencia y las capas, o no queda nada.

    entrada / ajuste positivo → capa nueva
    salida / ajuste negativo  → consume las capas más antiguas (FIFO)
    retorno reutilizable      → recupera el costo de las salidas más recientes
                                de ese material y esa FP (LIFO)
    retorno por desecho       → descuenta de lo pendiente de devolver, sin capa

Invariante: la suma de quantity_remaining de un material es su existencia. Con
"Stock: Libre" la existencia puede quedar negativa; ese hueco se guarda como
una capa 'faltante' con saldo negativo que la siguiente entrada cubre primero.
"""
import json
from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import event, func, inspect as sa_inspect, text
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from models import Material, Project, StockMovement, db
from utils import now_mx
from .modelos import InventoryCostLayer, StockMovementArchive, StockMovementCost
from permisos import requiere

bp = Blueprint('costeo', __name__)

CERO = Decimal('0')
Q4 = Decimal('0.0001')
Q6 = Decimal('0.000001')
CLAVE_INICIAL = 'costeo_capas_iniciales'

capas = InventoryCostLayer.__table__
costos = StockMovementCost.__table__


def D(valor):
    """Decimal a partir de lo que venga (float, str, None)."""
    if isinstance(valor, Decimal):
        return valor
    return Decimal(str(valor if valor not in (None, '') else 0))


def q4(valor):
    return D(valor).quantize(Q4, ROUND_HALF_UP)


def q6(valor):
    return D(valor).quantize(Q6, ROUND_HALF_UP)


def tolerancia(existencia):
    """material.current_stock es FLOAT: con números grandes pierde decimales."""
    return max(Decimal('0.01'), abs(D(existencia)) * Decimal('0.00001'))


# ===== MIGRACIÓN INICIAL =====

def sembrar_capas_iniciales(conn):
    """Una capa por material con su existencia y su costo de hoy. Una sola vez.

    No toca ningún movimiento anterior. Se deshace con revertir_costeo.py.
    """
    if conn.execute(text("SELECT 1 FROM `system_config` WHERE `key` = :k"), {'k': CLAVE_INICIAL}).first():
        return
    ahora = now_mx()
    conn.execute(text("""
        INSERT INTO `inventory_cost_layer`
            (material_id, origin, quantity_in, quantity_remaining, unit_cost, created_at)
        SELECT id, IF(current_stock > 0, 'inicial', 'faltante'),
               GREATEST(ROUND(current_stock, 4), 0), ROUND(current_stock, 4),
               COALESCE(unit_cost, 0), :ahora
        FROM `material` WHERE ABS(COALESCE(current_stock, 0)) >= 0.0001
    """), {'ahora': ahora})
    n, sin_costo = conn.execute(text(
        "SELECT COUNT(*), SUM(unit_cost = 0) FROM `inventory_cost_layer` WHERE origin = 'inicial'")).first()
    diferencias = len(_descuadres(conn))
    conn.execute(text("INSERT INTO `system_config` (`key`, `value`, `updated_at`) VALUES (:k, :v, :a)"),
                 {'k': CLAVE_INICIAL, 'v': ahora.strftime('%Y-%m-%d %H:%M:%S'), 'a': ahora})
    print(f"  ✅ Costeo: {n} capas iniciales ({int(sin_costo or 0)} con costo 0), {diferencias} descuadre(s)")


def _descuadres(conn, material_id=None):
    """Materiales cuya existencia no coincide con la suma de sus capas."""
    filas = conn.execute(text(f"""
        SELECT m.id, m.code, m.name, m.unit, COALESCE(m.current_stock, 0) AS existencia,
               COALESCE(c.saldo, 0) AS capas
        FROM `material` m
        LEFT JOIN (SELECT material_id, SUM(quantity_remaining) AS saldo
                   FROM `inventory_cost_layer` GROUP BY material_id) c ON c.material_id = m.id
        WHERE ABS(COALESCE(m.current_stock, 0) - COALESCE(c.saldo, 0)) > 0.005
        {'AND m.id = :m' if material_id else ''}
    """), {'m': material_id} if material_id else {}).mappings().all()
    return [f for f in filas if abs(D(f['existencia']) - D(f['capas'])) > tolerancia(f['existencia'])]


# ===== OPERACIONES SOBRE CAPAS =====

def _bloquear(conn, material_id):
    """Serializa las operaciones de un mismo material."""
    fila = conn.execute(text("SELECT unit_cost FROM `material` WHERE id = :m FOR UPDATE"), {'m': material_id}).first()
    return q6(fila[0]) if fila else CERO


def _insertar_costo(conn, mov_id, capa_id, tipo, cantidad, costo, origen=None, salida=None):
    conn.execute(costos.insert().values(
        stock_movement_id=mov_id, inventory_cost_layer_id=capa_id, kind=tipo,
        quantity=cantidad, unit_cost=costo, total_cost=q6(cantidad * costo),
        source_cost_id=origen, source_movement_id=salida, is_reversed=False, created_at=now_mx()))


def _crear_capa(conn, material_id, cantidad, costo, origen, mov_id=None, partida_id=None):
    """Alta de una capa. Lo primero que cubre es lo que se haya sacado de más."""
    capa_id = conn.execute(capas.insert().values(
        material_id=material_id, stock_movement_id=mov_id, purchase_item_id=partida_id, origin=origen,
        quantity_in=cantidad, quantity_remaining=cantidad, unit_cost=costo, created_at=now_mx())
    ).inserted_primary_key[0]

    resto = cantidad
    faltantes = conn.execute(text(
        "SELECT id, quantity_remaining FROM `inventory_cost_layer` "
        "WHERE material_id = :m AND quantity_remaining < 0 ORDER BY id FOR UPDATE"), {'m': material_id}).fetchall()
    for faltante_id, saldo in faltantes:
        if resto <= 0:
            break
        cubre = min(resto, -D(saldo))
        _mover_saldo(conn, faltante_id, cubre)
        resto -= cubre
        if mov_id:
            _insertar_costo(conn, mov_id, faltante_id, 'saldo', cubre, costo)
    if resto != cantidad:
        _mover_saldo(conn, capa_id, resto - cantidad)
    return capa_id


def _mover_saldo(conn, capa_id, delta):
    conn.execute(capas.update().where(capas.c.id == capa_id)
                 .values(quantity_remaining=capas.c.quantity_remaining + delta))


def _consumir(conn, material_id, cantidad, mov_id=None, tipo='consumo', referencia=CERO):
    """Saca `cantidad` de las capas más antiguas. Devuelve el costo total."""
    total, resto, ultimo = CERO, cantidad, None
    filas = conn.execute(text(
        "SELECT id, quantity_remaining, unit_cost FROM `inventory_cost_layer` "
        "WHERE material_id = :m AND quantity_remaining > 0 ORDER BY created_at, id FOR UPDATE"),
        {'m': material_id}).fetchall()
    for capa_id, saldo, costo in filas:
        if resto <= 0:
            break
        toma, costo = min(resto, D(saldo)), D(costo)
        _mover_saldo(conn, capa_id, -toma)
        if mov_id:
            _insertar_costo(conn, mov_id, capa_id, tipo, toma, costo)
        total += toma * costo
        resto -= toma
        ultimo = costo
    if resto > 0:
        # Se sacó más de lo que había: el hueco queda apuntado al último costo conocido.
        costo = ultimo if ultimo is not None else referencia
        capa_id = conn.execute(capas.insert().values(
            material_id=material_id, stock_movement_id=mov_id, origin='faltante', quantity_in=CERO,
            quantity_remaining=-resto, unit_cost=costo, created_at=now_mx())).inserted_primary_key[0]
        if mov_id:
            _insertar_costo(conn, mov_id, capa_id, tipo, resto, costo)
        total += resto * costo
    return total


def _salidas_pendientes(conn, material_id, fp_code, mov_id):
    """Lo que falta por devolver de cada salida, de la más reciente a la más vieja.

    Cada elemento es una porción con un solo costo. Las salidas anteriores al
    costeo por capas no tienen desglose: valen como una sola porción a su costo
    registrado y se les descuentan los retornos que ya existían entonces.
    """
    salidas = conn.execute(text("""
        SELECT id, quantity, unit_cost FROM `stock_movement`
        WHERE material_id = :m AND fp_code = :fp AND movement_type = 'salida' AND id <> :id
        ORDER BY created_at DESC, id DESC
    """), {'m': material_id, 'fp': fp_code, 'id': mov_id}).fetchall()
    if not salidas:
        return []
    ids = [s[0] for s in salidas]

    consumos = {}
    for f in conn.execute(costos.select().where(
            costos.c.stock_movement_id.in_(ids), costos.c.kind == 'consumo',
            costos.c.is_reversed.is_(False)).order_by(costos.c.id.desc())).mappings():
        consumos.setdefault(f['stock_movement_id'], []).append(f)

    devuelto_por_costo, devuelto_por_salida = {}, {}
    for f in conn.execute(costos.select().where(
            costos.c.source_movement_id.in_(ids), costos.c.kind.in_(('recuperacion', 'merma')),
            costos.c.is_reversed.is_(False))).mappings():
        if f['source_cost_id']:
            devuelto_por_costo[f['source_cost_id']] = devuelto_por_costo.get(f['source_cost_id'], CERO) + f['quantity']
        else:
            devuelto_por_salida[f['source_movement_id']] = (
                devuelto_por_salida.get(f['source_movement_id'], CERO) + f['quantity'])

    # Retornos previos al costeo: no tienen renglones de costo que los liguen a
    # una salida, así que se descuentan con la misma regla LIFO.
    previos = D(conn.execute(text("""
        SELECT COALESCE(SUM(sm.quantity), 0) FROM `stock_movement` sm
        WHERE sm.material_id = :m AND sm.fp_code = :fp AND sm.movement_type = 'retorno' AND sm.id <> :id
          AND COALESCE(sm.condition_on_return, 'reutilizable') <> 'reciclable'
          AND NOT EXISTS (SELECT 1 FROM `stock_movement_cost` c WHERE c.stock_movement_id = sm.id)
    """), {'m': material_id, 'fp': fp_code, 'id': mov_id}).scalar())

    porciones = []
    for salida_id, cantidad, costo in salidas:
        if salida_id in consumos:
            for c in consumos[salida_id]:
                libre = D(c['quantity']) - devuelto_por_costo.get(c['id'], CERO)
                if libre > 0:
                    porciones.append({'salida': salida_id, 'origen': c['id'], 'libre': libre,
                                      'costo': D(c['unit_cost']), 'capa': c['inventory_cost_layer_id']})
        else:
            libre = q4(cantidad) - devuelto_por_salida.get(salida_id, CERO)
            descuento = min(max(libre, CERO), previos)
            previos -= descuento
            libre -= descuento
            if libre > 0:
                porciones.append({'salida': salida_id, 'origen': None, 'libre': libre,
                                  'costo': q6(costo) if costo is not None else None, 'capa': None})
    return porciones


def _devolver(conn, mov, cantidad, referencia, regresa_a_stock):
    """Asigna una devolución a las salidas más recientes de ese material y FP."""
    resto, total = cantidad, CERO
    por_costo = {}   # costo → capa creada en esta devolución
    asignado = []
    for p in _salidas_pendientes(conn, mov.material_id, mov.fp_code, mov.id):
        if resto <= 0:
            break
        toma = min(resto, p['libre'])
        costo = p['costo'] if p['costo'] is not None else referencia
        asignado.append((toma, costo, p))
        por_costo[costo] = por_costo.get(costo, CERO) + toma
        resto -= toma
    if resto > 0:
        # Regresó más de lo que consta como salido a esa FP. Entra a existencia,
        # pero no se le carga a ninguna salida.
        asignado.append((resto, referencia, None))
        por_costo[referencia] = por_costo.get(referencia, CERO) + resto

    capas_nuevas = {}
    if regresa_a_stock:
        for costo, suma in por_costo.items():
            capas_nuevas[costo] = _crear_capa(conn, mov.material_id, suma, costo, 'retorno', mov.id)
    for toma, costo, p in asignado:
        capa_id = capas_nuevas.get(costo) or (p and p['capa'])
        if not capa_id:
            # Desecho de una salida anterior al costeo: se anota con una capa vacía.
            capa_id = conn.execute(capas.insert().values(
                material_id=mov.material_id, stock_movement_id=mov.id, origin='retorno', quantity_in=CERO,
                quantity_remaining=CERO, unit_cost=costo, created_at=now_mx())).inserted_primary_key[0]
        _insertar_costo(conn, mov.id, capa_id, 'recuperacion' if regresa_a_stock else 'merma', toma, costo,
                        origen=p and p['origen'], salida=p and p['salida'])
        total += toma * costo
    return total


# ===== ENGANCHE CON LOS MOVIMIENTOS =====

def costear(conn, mov):
    """Aplica a las capas un movimiento recién insertado y le fija su costo."""
    tipo = (mov.movement_type or '').strip().lower()
    cantidad = q4(mov.quantity)
    condicion = (mov.condition_on_return or '').strip().lower()
    if tipo == 'salida':
        efecto = -cantidad
    elif tipo in ('entrada', 'ajuste', 'devolucion', 'produccion'):
        efecto = cantidad
    elif tipo == 'retorno' and condicion in ('reutilizable', 'bueno', 'desecho'):
        efecto = cantidad
    else:
        return   # 'sistema', retorno reciclable, retorno importado: no mueven capas
    if not efecto:
        return

    referencia = _bloquear(conn, mov.material_id)
    if efecto < 0:
        total = _consumir(conn, mov.material_id, -efecto, mov.id, referencia=referencia)
    elif tipo == 'retorno' and mov.fp_code:
        total = _devolver(conn, mov, efecto, referencia, regresa_a_stock=condicion != 'desecho')
    elif condicion == 'desecho':
        return
    else:
        costo = q6(mov.unit_cost) if mov.unit_cost is not None else referencia
        partida_id = getattr(mov, 'purchase_item_id', None)
        origen = 'compra' if partida_id else ('retorno' if tipo == 'retorno' else tipo)
        capa_id = _crear_capa(conn, mov.material_id, efecto, costo, origen, mov.id, partida_id)
        _insertar_costo(conn, mov.id, capa_id, 'entrada', efecto, costo)
        total = efecto * costo

    unitario = float(q6(total / abs(efecto)))
    conn.execute(text("UPDATE `stock_movement` SET unit_cost = :c WHERE id = :id"), {'c': unitario, 'id': mov.id})
    set_committed_value(mov, 'unit_cost', unitario)


def _al_guardar(session, _contexto):
    nuevos = [o for o in session.new if isinstance(o, StockMovement)]
    if nuevos:
        conn = session.connection()
        for mov in sorted(nuevos, key=lambda m: m.id):
            costear(conn, mov)


def _existencia_relativa(session, _contexto, _instancias):
    """Convierte `stock = 90` en `stock = stock - 10` al guardar.

    La app lee la existencia, le suma o resta y la vuelve a escribir. Con dos
    personas a la vez, la segunda escritura borraba el movimiento de la primera.
    """
    for obj in session.dirty:
        if not isinstance(obj, Material):
            continue
        cambio = sa_inspect(obj).attrs.current_stock.history
        if not (cambio.added and cambio.deleted):
            continue
        nuevo, anterior = cambio.added[0], cambio.deleted[0]
        if isinstance(nuevo, (int, float)) and isinstance(anterior, (int, float)) and nuevo != anterior:
            obj.current_stock = func.round(func.coalesce(Material.current_stock, 0) + float(nuevo - anterior), 4)


def activar():
    for nombre, funcion in (('after_flush', _al_guardar), ('before_flush', _existencia_relativa)):
        if not event.contains(Session, nombre, funcion):
            event.listen(Session, nombre, funcion)


# ===== ANULACIÓN Y CONCILIACIÓN =====

class NoSePuedeAnular(ValueError):
    pass


def anular_movimiento(mov, efecto, user_id):
    """Deshace un movimiento en las capas y lo archiva (no se pierde el registro).

    `efecto` es lo que ese movimiento le sumó (+) o restó (-) a la existencia.
    """
    if mov.reference_type == 'compra':
        raise NoSePuedeAnular('Este ingreso viene de una Auditoría de Ingresos y no se puede eliminar. '
                              'Si la cantidad no es correcta, registra un ajuste de inventario.')
    db.session.flush()
    conn = db.session.connection()
    referencia = _bloquear(conn, mov.material_id)
    efecto = q4(efecto)

    devoluciones = conn.execute(text(
        "SELECT COUNT(*) FROM `stock_movement_cost` WHERE source_movement_id = :id AND is_reversed = 0"),
        {'id': mov.id}).scalar()
    if devoluciones:
        raise NoSePuedeAnular('Esta salida ya tiene devoluciones registradas. Elimina primero la devolución.')

    if efecto < 0:
        filas = conn.execute(costos.select().where(
            costos.c.stock_movement_id == mov.id, costos.c.kind == 'consumo',
            costos.c.is_reversed.is_(False))).mappings().all()
        for f in filas:
            _mover_saldo(conn, f['inventory_cost_layer_id'], f['quantity'])
        faltante = -efecto - sum((D(f['quantity']) for f in filas), CERO)
        if faltante > 0:   # salida anterior al costeo
            _crear_capa(conn, mov.material_id, faltante, q6(mov.unit_cost) if mov.unit_cost else referencia,
                        'conciliacion')
    elif efecto > 0:
        resto = efecto
        for capa_id, saldo in conn.execute(text(
                "SELECT id, quantity_remaining FROM `inventory_cost_layer` "
                "WHERE stock_movement_id = :id AND quantity_remaining > 0 FOR UPDATE"), {'id': mov.id}).fetchall():
            toma = min(resto, D(saldo))
            _mover_saldo(conn, capa_id, -toma)
            resto -= toma
        if resto > 0:   # lo que ya se había consumido de esa entrada sale de otras capas
            _consumir(conn, mov.material_id, resto, mov.id, 'anulacion', referencia)

    conn.execute(costos.update().where(costos.c.stock_movement_id == mov.id).values(is_reversed=True))
    columnas = {c.name: getattr(mov, c.name) for c in StockMovement.__table__.columns}
    db.session.add(StockMovementArchive(
        stock_movement_id=mov.id, material_id=mov.material_id, movement_type=mov.movement_type,
        quantity=mov.quantity, fp_code=mov.fp_code, archived_by=user_id,
        snapshot=json.dumps(columnas, default=str, ensure_ascii=False)))


def conciliar(material_id):
    """Iguala las capas de un material con su existencia. Devuelve la diferencia.

    Hace falta cuando alguien edita current_stock directo en la base.
    """
    conn = db.session.connection()
    referencia = _bloquear(conn, material_id)
    filas = _descuadres(conn, material_id)
    if not filas:
        return CERO
    diferencia = q4(D(filas[0]['existencia']) - D(filas[0]['capas']))
    if diferencia > 0:
        _crear_capa(conn, material_id, diferencia, referencia, 'conciliacion')
    else:
        _consumir(conn, material_id, -diferencia, referencia=referencia)
    return diferencia


def conciliar_todo():
    """Concilia los descuadrados; cada material en su transacción."""
    pendientes = _descuadres(db.session.connection())
    db.session.rollback()
    hechos = []
    for f in pendientes:
        diferencia = conciliar(f['id'])
        db.session.commit()
        if diferencia:
            hechos.append({'material_id': f['id'], 'code': f['code'], 'name': f['name'],
                           'difference': float(diferencia)})
            current_app.logger.warning('Costeo: %s (%s) conciliado en %s', f['name'], f['code'], diferencia)
    return hechos


# ===== CONSULTAS =====

def valor_inventario(material_ids=None):
    """{material_id: valor} = suma de saldo × costo de sus capas con existencia."""
    consulta = (db.session.query(InventoryCostLayer.material_id,
                                 func.sum(InventoryCostLayer.quantity_remaining * InventoryCostLayer.unit_cost))
                .filter(InventoryCostLayer.quantity_remaining > 0).group_by(InventoryCostLayer.material_id))
    if material_ids is not None:
        consulta = consulta.filter(InventoryCostLayer.material_id.in_(list(material_ids) or [0]))
    return {m: float(v or 0) for m, v in consulta.all()}


@bp.route('/api/costeo/materiales/<int:material_id>/capas')
@login_required
@requiere('view_costs')
def capas_de_material(material_id):
    material = db.get_or_404(Material, material_id)
    ahora = now_mx()
    filas = (InventoryCostLayer.query.filter(InventoryCostLayer.material_id == material_id,
                                             InventoryCostLayer.quantity_remaining != 0)
             .order_by(InventoryCostLayer.created_at, InventoryCostLayer.id).all())
    return jsonify({'success': True, 'material': material.name, 'unit': material.unit,
                    'stock': material.current_stock or 0,
                    'value': round(sum(float(c.quantity_remaining * c.unit_cost)
                                       for c in filas if c.quantity_remaining > 0), 2),
                    'layers': [{
                        'id': c.id, 'origin': c.origin, 'created_at': c.created_at.strftime('%d/%m/%Y %H:%M'),
                        'age_days': (ahora - c.created_at).days, 'quantity_in': float(c.quantity_in),
                        'quantity_remaining': float(c.quantity_remaining), 'unit_cost': float(c.unit_cost),
                        'value': round(float(c.quantity_remaining * c.unit_cost), 2),
                    } for c in filas]})


@bp.route('/api/costeo/movimientos/<int:movimiento_id>')
@login_required
@requiere('view_costs')
def costo_de_movimiento(movimiento_id):
    filas = StockMovementCost.query.filter_by(stock_movement_id=movimiento_id).order_by(StockMovementCost.id).all()
    return jsonify({'success': True, 'costs': [{
        'kind': f.kind, 'layer_id': f.inventory_cost_layer_id, 'quantity': float(f.quantity),
        'unit_cost': float(f.unit_cost), 'total_cost': round(float(f.total_cost), 2),
        'source_movement_id': f.source_movement_id,
    } for f in filas]})


def costo_por_fp(fp_code=None):
    """Costo neto de material por FP: lo que salió menos lo que se devolvió.

    Las salidas anteriores al costeo usan el costo que quedó en el movimiento.
    """
    filas = db.session.execute(text(f"""
        SELECT sm.fp_code, sm.material_id, m.code, m.name, m.unit, m.category,
               SUM(IF(sm.movement_type = 'salida', sm.quantity, 0)) AS salidas,
               SUM(IF(sm.movement_type = 'retorno' AND sm.condition_on_return IN ('reutilizable', 'bueno'),
                      sm.quantity, 0)) AS devoluciones,
               SUM(CASE WHEN sm.movement_type = 'salida' THEN COALESCE(c.consumo, sm.quantity * sm.unit_cost, 0)
                        WHEN sm.condition_on_return IN ('reutilizable', 'bueno')
                             THEN -COALESCE(c.recuperado, sm.quantity * sm.unit_cost, 0)
                        ELSE 0 END) AS costo
        FROM `stock_movement` sm
        JOIN `material` m ON m.id = sm.material_id
        LEFT JOIN (SELECT stock_movement_id,
                          SUM(IF(kind = 'consumo', total_cost, 0)) AS consumo,
                          SUM(IF(kind IN ('recuperacion', 'entrada'), total_cost, 0)) AS recuperado
                   FROM `stock_movement_cost` WHERE is_reversed = 0 GROUP BY stock_movement_id) c
               ON c.stock_movement_id = sm.id
        WHERE sm.movement_type IN ('salida', 'retorno') AND COALESCE(sm.fp_code, '') <> ''
        {'AND sm.fp_code = :fp' if fp_code else ''}
        GROUP BY sm.fp_code, sm.material_id, m.code, m.name, m.unit, m.category
        ORDER BY sm.fp_code DESC, costo DESC
    """), {'fp': fp_code} if fp_code else {}).mappings().all()
    return [dict(f) for f in filas]


@bp.route('/reportes/costeo')
@login_required
@requiere('view_costs')
def reporte():
    """Valor del inventario por capas y costo de material por FP."""
    fp = (request.args.get('fp') or '').strip()
    valores = valor_inventario()
    materiales = {m.id: m for m in Material.query.filter(Material.id.in_(list(valores) or [0])).all()}
    inventario = sorted(({'material': materiales[i], 'valor': v} for i, v in valores.items() if i in materiales),
                        key=lambda f: -f['valor'])
    por_fp = {}
    detalle = costo_por_fp(fp or None)
    for f in detalle:
        por_fp[f['fp_code']] = por_fp.get(f['fp_code'], 0) + float(f['costo'] or 0)
    proyectos = {p.fp_code: p for p in Project.query.filter(Project.fp_code.in_(list(por_fp) or [''])).all()}
    if request.args.get('exportar'):
        from .comun import excel  # comun importa de este módulo
        if fp:
            return excel([{
                'FP': d['fp_code'], 'Código': d['code'], 'Material': d['name'], 'Área': d['category'] or '',
                'Unidad': d['unit'], 'Salidas': float(d['salidas'] or 0), 'Devoluciones': float(d['devoluciones'] or 0),
                'Usado': float(d['salidas'] or 0) - float(d['devoluciones'] or 0), 'Costo': round(float(d['costo'] or 0), 2),
            } for d in detalle] or [{'FP': fp}], f'costeo_fp_{fp}', 'Costo por FP')
        return excel([{
            'Código': i['material'].code, 'Material': i['material'].name, 'Área': i['material'].category or '',
            'Existencia': i['material'].current_stock or 0, 'Unidad': i['material'].unit, 'Valor': round(i['valor'], 2),
        } for i in inventario] or [{'Código': 'Sin existencias'}], 'valor_inventario', 'Valor de inventario')
    return render_template('reporte_costeo.html', inventario=inventario, total=sum(valores.values()),
                           por_fp=sorted(por_fp.items(), key=lambda f: -f[1]), proyectos=proyectos,
                           detalle=detalle if fp else [], fp=fp,
                           descuadres=_descuadres(db.session.connection()))


@bp.route('/api/costeo/conciliar', methods=['POST'])
@login_required
@requiere('warehouse_admin')
def conciliar_ahora():
    hechos = conciliar_todo()
    return jsonify({'success': True, 'reconciled': hechos,
                    'message': f'{len(hechos)} material(es) conciliados' if hechos else 'Todo cuadra: no había diferencias'})
