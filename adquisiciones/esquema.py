"""Migraciones del proceso de adquisición.

Corren en cada arranque, también bajo WSGI. Son aditivas e idempotentes: no
borran columnas ni filas, y cada paso va en su propia transacción para que un
fallo no se lleve a los demás. preparar_base() devuelve la lista de fallos.
"""
from sqlalchemy import inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

from utils import now_mx
from .modelos import TABLAS_NUEVAS

COLUMNAS = {
    'purchase_request': {
        'tool_id': 'INT NULL', 'description': 'VARCHAR(255) NULL',
        'item_type': "VARCHAR(30) NULL DEFAULT 'material'", 'unit': 'VARCHAR(50) NULL',
        'supplier_id': 'INT NULL', 'fp_code': 'VARCHAR(100) NULL', 'updated_by': 'INT NULL',
        'cancelled_by': 'INT NULL', 'cancelled_at': 'DATETIME NULL',
        'cancellation_reason_id': 'INT NULL', 'cancellation_notes': 'TEXT NULL',
    },
    'project': {'seller': 'VARCHAR(200) NULL', 'leader': 'VARCHAR(200) NULL'},
}

MOTIVOS = {
    'solicitud': ('Ya no se requiere', 'Se cubrió con existencias', 'Error en la captura',
                  'Cambio de material', 'Requisición cancelada'),
    'orden': ('Proveedor sin existencias', 'Precio fuera de presupuesto', 'Error en la captura',
              'Cambio de proveedor', 'Requerimiento cancelado por producción'),
}


def _crear_tablas(conn):
    # MySQL en macOS guarda los nombres en minúsculas; en Linux los respeta.
    existentes = {t.lower() for t in inspect(conn).get_table_names()}
    for tabla in TABLAS_NUEVAS:
        if tabla.name.lower() in existentes:
            continue
        try:
            conn.execute(CreateTable(tabla))
        except Exception as e:
            # Si alguna tabla vieja no admite llaves foráneas (otro motor u otro
            # tipo de id), es preferible quedarse sin la restricción que sin módulo.
            print(f"  ⚠️ {tabla.name} sin llaves foráneas: {e}")
            conn.execute(CreateTable(tabla, include_foreign_key_constraints=[]))
        for indice in tabla.indexes:
            conn.execute(CreateIndex(indice))
        print(f"  ✅ Tabla '{tabla.name}' creada")


def _agregar_columnas(conn):
    for tabla, columnas in COLUMNAS.items():
        actuales = {f[0] for f in conn.execute(text(
            "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t"), {'t': tabla})}
        faltan = [f'ADD COLUMN `{c}` {ddl}' for c, ddl in columnas.items() if c not in actuales]
        if faltan:
            conn.execute(text(f"ALTER TABLE `{tabla}` {', '.join(faltan)}"))
            print(f"  ✅ {tabla}: {len(faltan)} columna(s) agregadas")


def _material_opcional(conn):
    """purchase_request.material_id admite NULL: un servicio no tiene material."""
    fila = conn.execute(text(
        "SELECT IS_NULLABLE, COLUMN_TYPE FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'purchase_request' AND COLUMN_NAME = 'material_id'")).first()
    if fila and fila[0] == 'NO':
        conn.execute(text(f"ALTER TABLE `purchase_request` MODIFY `material_id` {fila[1]} NULL"))


def _sin_unique_en_partida(conn):
    """request_item_id deja de ser UNIQUE (criterio de aceptación 1)."""
    indices = conn.execute(text(
        "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
        "AND TABLE_NAME = 'purchase_request' AND COLUMN_NAME = 'request_item_id' AND NON_UNIQUE = 0")).fetchall()
    for (nombre,) in indices:
        conn.execute(text("CREATE INDEX `ix_purchase_request_item` ON `purchase_request` (`request_item_id`)"))
        conn.execute(text(f"DROP INDEX `{nombre}` ON `purchase_request`"))


def _sembrar_motivos(conn):
    if conn.execute(text("SELECT COUNT(*) FROM `cancellation_reason`")).scalar():
        return
    for alcance, nombres in MOTIVOS.items():
        for nombre in nombres:
            conn.execute(text("INSERT INTO `cancellation_reason` (name, scope, is_active) VALUES (:n, :s, 1)"),
                         {'n': nombre, 's': alcance})


def _completar_solicitudes(conn):
    """Lleva las compras existentes al modelo nuevo, sin tocar cantidades ni folios."""
    conn.execute(text("""
        UPDATE `purchase_request` pr
        LEFT JOIN `material` m ON m.id = pr.material_id
        SET pr.description = COALESCE(pr.description, m.name, 'Artículo sin descripción'),
            pr.unit = COALESCE(pr.unit, m.unit, ''),
            pr.item_type = IF(m.is_consumible = 1, 'consumible', 'material')
        WHERE pr.description IS NULL
    """))
    # Los estados del catálogo anterior se traducen a los operativos.
    conn.execute(text("""
        UPDATE `purchase_request` pr
        LEFT JOIN `purchase_status` ps ON ps.id = pr.status_id
        SET pr.status = CASE
              WHEN ps.is_final = 1 AND LOWER(ps.name) LIKE 'cancel%' THEN 'cancelada'
              WHEN ps.is_final = 1 THEN 'entregada'
              WHEN pr.status_id IS NULL AND pr.status IN ('completada', 'recibida') THEN 'entregada'
              WHEN pr.status_id IS NULL AND pr.status = 'cancelada' THEN 'cancelada'
              ELSE 'pendiente' END
        WHERE pr.status IS NULL
           OR pr.status NOT IN ('pendiente', 'en_orden', 'parcial', 'entregada', 'cancelada')
           OR (pr.status = 'pendiente' AND ps.is_final = 1)
    """))
    # request_id debe ser el de la requisición a la que pertenece la partida.
    conn.execute(text("""
        UPDATE `purchase_request` pr JOIN `request_item` ri ON ri.id = pr.request_item_id
        SET pr.request_id = ri.request_id
        WHERE pr.request_id IS NULL OR pr.request_id <> ri.request_id
    """))
    # Cada solicitud lleva al menos una fecha programada con su cantidad completa.
    n = conn.execute(text("""
        INSERT INTO `purchase_request_schedule`
            (purchase_request_id, delivery_date, quantity, status, created_by, created_at)
        SELECT pr.id, pr.deadline, ROUND(pr.quantity, 4), 'activa', pr.requested_by, COALESCE(pr.created_at, :ahora)
        FROM `purchase_request` pr
        WHERE NOT EXISTS (SELECT 1 FROM `purchase_request_schedule` s WHERE s.purchase_request_id = pr.id)
    """), {'ahora': now_mx()}).rowcount
    if n:
        print(f"  ✅ {n} solicitud(es) con su fecha programada")


def _costos_por_material(conn):
    from .costos_material import preparar
    preparar(conn)


def _capas_iniciales(conn):
    from .costeo import sembrar_capas_iniciales
    sembrar_capas_iniciales(conn)


PASOS = (_crear_tablas, _agregar_columnas, _material_opcional, _sin_unique_en_partida,
         _sembrar_motivos, _completar_solicitudes, _costos_por_material, _capas_iniciales)


def preparar_base(engine):
    """Aplica los pasos de uno en uno. Varios workers arrancan a la vez, así que
    el candado de MySQL hace que solo uno migre y los demás esperen."""
    fallos = []
    with engine.connect() as guardia:
        guardia.execute(text("SELECT GET_LOCK('ad17_adquisiciones', 60)"))
        try:
            for paso in PASOS:
                try:
                    with engine.begin() as conn:
                        paso(conn)
                except Exception as e:
                    fallos.append((paso.__name__, str(e)))
                    print(f"  ❌ Migración de adquisiciones, {paso.__name__}: {e}")
        finally:
            guardia.execute(text("SELECT RELEASE_LOCK('ad17_adquisiciones')"))
    return fallos
