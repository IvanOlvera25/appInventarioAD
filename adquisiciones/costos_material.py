"""Historial de costos por material: tabla Materiales_costos de AD17_Almacen.

La tabla es de AD17, no de este módulo: matID es el código del material, costo va
por unidad de almacén sin IVA y dt_registro dice desde cuándo aplica. Aquí no se
le cambia la estructura ni se modifican renglones; solo se lee y se agregan nuevos.

El costo de un material es el del último renglón con costo mayor a cero (los NULL
y los ceros son registros sin dato). La app lo copia a material.unit_cost al
arrancar y en cada sincronización, así que para corregir un costo desde la base
basta con agregar un renglón.

Se agrega un renglón cuando se cambia el costo en la app y cuando una compra
auditada llega con un costo distinto. Lo que ya estaba en existencia no se
revalúa: conserva el costo de sus capas (requerimientos v4.0, sección 8).
"""
from sqlalchemy import bindparam, event, inspect as sa_inspect, select, text
from sqlalchemy.orm import Session

from models import Material, StockMovement, db
from utils import now_mx
from .costeo import D
from .modelos import MaterialCosto

tabla = MaterialCosto.__table__
LOTE = 200

_lista = False   # la tabla existe y tiene las columnas esperadas


def _ahora():
    # DATETIME redondea las fracciones: sin esto un renglón podría quedar un segundo en el futuro.
    return now_mx().replace(microsecond=0)


def _igual(a, b):
    """material.unit_cost es FLOAT y MySQL solo devuelve seis cifras."""
    a, b = D(a), D(b)
    return abs(a - b) <= max(D('0.000001'), abs(b) * D('0.00001'))


def _mat_id(codigo):
    codigo = (codigo or '').strip()
    return int(codigo) if codigo.isdecimal() else None


# ===== DE LA TABLA A LA APP =====

def preparar(conn):
    """Corre en cada arranque, antes de las capas iniciales, para que la existencia
    actual se valúe con el costo real de cada material."""
    global _lista
    columnas = [f[0] for f in conn.execute(text('SHOW COLUMNS FROM `Materiales_costos`'))]
    _lista = {c.name for c in tabla.columns} <= set(columnas)
    if not _lista:
        print(f"  ⚠️ Materiales_costos cambió de estructura ({', '.join(columnas)}): no se usa ni se modifica")
        return
    cambios = aplicar(conn)
    if cambios:
        print(f"  ✅ Materiales_costos: {len(cambios)} costo(s) actualizados en Materiales")
    for codigo, antes, despues in cambios:
        if antes:
            print(f"     {codigo}: {antes} → {despues}")


def _ultimos(conn, mat_ids=None, candado=False):
    """{matID: último costo conocido}. El candado hace que se lea lo más reciente
    aunque la transacción ya tuviera su foto de la base."""
    consulta = (select(tabla.c.matID, tabla.c.costo)
                .where(tabla.c.costo > 0, tabla.c.dt_registro <= _ahora())
                .order_by(tabla.c.dt_registro, tabla.c.regID))
    if mat_ids is not None:
        consulta = consulta.where(tabla.c.matID.in_(mat_ids))
    if candado:
        consulta = consulta.with_for_update(read=True)
    return {m: c for m, c in conn.execute(consulta)}


def aplicar(conn):
    """Lleva a material.unit_cost los costos que cambiaron en la tabla."""
    ultimos = _ultimos(conn)
    distintos = [(i, _mat_id(codigo)) for i, codigo, costo in conn.execute(
        text('SELECT id, code, unit_cost FROM `material` ORDER BY id'))
        if _mat_id(codigo) in ultimos and not _igual(costo, ultimos[_mat_id(codigo)])]
    cambios = []
    for n in range(0, len(distintos), LOTE):
        lote = distintos[n:n + LOTE]
        # Se relee con candado: alguien pudo cambiar el costo desde la app mientras tanto.
        actuales = conn.execute(text('SELECT id, code, unit_cost FROM `material` WHERE id IN :ids FOR UPDATE')
                                .bindparams(bindparam('ids', expanding=True)), {'ids': [i for i, _ in lote]}).fetchall()
        nuevos = _ultimos(conn, [m for _, m in lote], candado=True)
        casos, valores = [], {}
        for i, codigo, costo in actuales:
            nuevo = nuevos.get(_mat_id(codigo))
            if nuevo is None or _igual(costo, nuevo):
                continue
            casos.append(f'WHEN :i{i} THEN :c{i}')
            valores.update({f'i{i}': i, f'c{i}': nuevo})
            cambios.append((codigo, costo, nuevo))
        if casos:
            conn.execute(text(f"UPDATE `material` SET unit_cost = CASE id {' '.join(casos)} ELSE unit_cost END "
                              f"WHERE id IN ({', '.join(':' + k for k in valores if k[0] == 'i')})"), valores)
    return cambios


def aplicar_costos():
    """Tarea periódica: recoge lo que se haya agregado directo en la tabla."""
    if _lista:
        aplicar(db.session.connection())
        db.session.commit()


# ===== DE LA APP A LA TABLA =====

def _agregar(conn, mat_id, costo):
    conn.execute(tabla.insert().values(matID=mat_id, costo=float(costo), dt_registro=_ahora()))


def _al_guardar(session, _contexto):
    if not _lista:
        return
    for obj in [*session.new, *session.dirty]:
        if not isinstance(obj, Material):
            continue
        estado = sa_inspect(obj)
        costo, codigo = estado.attrs.unit_cost.history, estado.attrs.code.history
        cambio = costo.added and (not costo.deleted or D(costo.added[0]) != D(costo.deleted[0]))
        # Al darlo de alta, el material trae un código temporal y recibe el definitivo después.
        if (cambio or codigo.added) and _mat_id(obj.code) is not None and D(obj.unit_cost) > 0:
            _agregar(session.connection(), _mat_id(obj.code), obj.unit_cost)
    compras = [o for o in session.new if isinstance(o, StockMovement) and getattr(o, 'purchase_item_id', None)
               and D(o.unit_cost) > 0]
    for mov in sorted(compras, key=lambda m: m.id):
        _anotar_compra(session.connection(), mov)


def _anotar_compra(conn, mov):
    """El costo de una compra auditada pasa a ser el último costo del material."""
    codigo = conn.execute(text('SELECT code FROM `material` WHERE id = :m'), {'m': mov.material_id}).scalar()
    mat_id = _mat_id(codigo)
    if mat_id is None:
        return
    ultimo = _ultimos(conn, [mat_id]).get(mat_id)
    if ultimo is not None and _igual(mov.unit_cost, ultimo):
        return
    _agregar(conn, mat_id, mov.unit_cost)
    conn.execute(text('UPDATE `material` SET unit_cost = :c WHERE id = :m'),
                 {'c': mov.unit_cost, 'm': mov.material_id})


def activar():
    """Va después de costeo.activar(): necesita el costo que ese motor le puso al movimiento."""
    if not event.contains(Session, 'after_flush', _al_guardar):
        event.listen(Session, 'after_flush', _al_guardar)


# ===== CONSULTA =====

def historial(material):
    """Costos de un material, del más reciente al más antiguo."""
    mat_id = _mat_id(material.code)
    if not _lista or mat_id is None:
        return []
    return (MaterialCosto.query.filter(MaterialCosto.matID == mat_id, MaterialCosto.costo > 0)
            .order_by(MaterialCosto.dt_registro.desc(), MaterialCosto.regID.desc()).all())
