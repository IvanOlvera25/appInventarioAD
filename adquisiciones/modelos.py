"""Tablas del proceso de adquisición (requerimientos v4.0).

Van aparte de models.py para que todo el módulo se lea junto. Reglas que
aplican a todas:

- Nada del historial se borra: las órdenes, asignaciones, recepciones y
  cotizaciones se cancelan, liberan o marcan, pero la fila se queda.
- Los datos comerciales de una orden (proveedor, cuenta, presentación,
  equivalencia, costo) se copian a la orden. Cambiar después el catálogo no
  altera lo que ya se compró.
"""
from models import db
from utils import now_mx

CANTIDAD = db.Numeric(18, 4)
COSTO = db.Numeric(18, 6)
IMPORTE = db.Numeric(18, 2)

_TABLA = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4'}


class CancellationReason(db.Model):
    """Catálogo de motivos de cancelación."""
    __tablename__ = 'cancellation_reason'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    scope = db.Column(db.String(20), nullable=False, default='solicitud')  # solicitud | orden
    is_active = db.Column(db.Boolean, nullable=False, default=True)


class PurchaseRequestSchedule(db.Model):
    """Fechas en que se reparte una solicitud. No crea solicitudes nuevas.

    Toda solicitud tiene al menos una fila; la suma de las activas es siempre la
    cantidad de la solicitud.
    """
    __tablename__ = 'purchase_request_schedule'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    purchase_request_id = db.Column(db.Integer, db.ForeignKey('purchase_request.id'),
                                    nullable=False, index=True)
    delivery_date = db.Column(db.Date, nullable=True, index=True)
    quantity = db.Column(CANTIDAD, nullable=False)
    notes = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default='activa')  # activa | cancelada
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    cancelled_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancellation_reason_id = db.Column(db.Integer, db.ForeignKey('cancellation_reason.id'), nullable=True)

    purchase_request = db.relationship('PurchaseRequest', backref=db.backref(
        'schedules', order_by='PurchaseRequestSchedule.id'))


# ===== PROVEEDORES =====

class Supplier(db.Model):
    __tablename__ = 'supplier'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    # provID en AD17_Proveedores (maestro de la app de Pagos). NULL = solo local.
    remote_id = db.Column(db.String(40), unique=True, nullable=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    # Nombre sin acentos, mayúsculas ni puntuación: con él se detectan duplicados.
    normalized_name = db.Column(db.String(200), nullable=False, index=True)
    rfc = db.Column(db.String(20))
    address = db.Column(db.Text)
    reference = db.Column(db.String(200))
    notes = db.Column(db.Text)
    contact_name = db.Column(db.String(200))
    contact_secondary = db.Column(db.String(200))
    phone = db.Column(db.String(60))
    email = db.Column(db.String(200))
    credit_days = db.Column(db.Integer, default=0)
    lead_time_days = db.Column(db.Integer)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    # Nombre provisional dado de alta desde Solicitudes por alguien sin acceso a
    # Proveedores. Compras lo completa o lo corrige después.
    is_temporary = db.Column(db.Boolean, nullable=False, default=False)
    # Campos que ya se editaron aquí: la lectura desde Pagos no los pisa.
    locally_edited = db.Column(db.Boolean, nullable=False, default=False)
    synced_at = db.Column(db.DateTime)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)


class SupplierAccount(db.Model):
    """Cuenta o método de pago del proveedor."""
    __tablename__ = 'supplier_account'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False, index=True)
    remote_id = db.Column(db.String(40), unique=True, nullable=True)  # MetodosDePago.regID
    account_type = db.Column(db.String(60), nullable=False, default='Transferencia')
    bank = db.Column(db.String(120))
    holder = db.Column(db.String(200))
    clabe = db.Column(db.String(30))
    account_number = db.Column(db.String(40))
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    supplier = db.relationship('Supplier', backref=db.backref('accounts', order_by='SupplierAccount.id'))


class SupplierPresentation(db.Model):
    """Cómo vende el proveedor un material o herramienta de Almacén."""
    __tablename__ = 'supplier_presentation'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False, index=True)
    material_id = db.Column(db.Integer, db.ForeignKey('material.id'), nullable=True, index=True)
    tool_id = db.Column(db.Integer, db.ForeignKey('tool.id'), nullable=True, index=True)
    sku = db.Column(db.String(120), nullable=False)
    commercial_name = db.Column(db.String(200))
    commercial_unit = db.Column(db.String(50), nullable=False)
    warehouse_unit = db.Column(db.String(50), nullable=False)
    # Unidades de almacén que trae una unidad comercial (1 rollo = 50 m → 50).
    conversion_factor = db.Column(COSTO, nullable=False, default=1)
    unit_cost = db.Column(COSTO, nullable=False, default=0)  # por unidad comercial, sin IVA
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)

    supplier = db.relationship('Supplier', backref='presentations')
    material = db.relationship('Material')
    tool = db.relationship('Tool')


class SupplierPriceHistory(db.Model):
    """Historial de costos de una presentación. Solo se agrega, nunca se edita."""
    __tablename__ = 'supplier_price_history'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    presentation_id = db.Column(db.Integer, db.ForeignKey('supplier_presentation.id'),
                                nullable=False, index=True)
    old_cost = db.Column(COSTO)
    new_cost = db.Column(COSTO, nullable=False)
    source = db.Column(db.String(120))
    changed_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    changed_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    presentation = db.relationship('SupplierPresentation', backref=db.backref(
        'price_history', order_by='SupplierPriceHistory.id.desc()'))
    author = db.relationship('User')


# ===== ÓRDENES DE COMPRA =====

class Purchase(db.Model):
    """Orden de Compra."""
    __tablename__ = 'purchase'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    order_number = db.Column(db.String(40), unique=True, nullable=False)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False, index=True)

    # Fotografía del proveedor y de la cuenta al momento de la orden.
    supplier_name = db.Column(db.String(200), nullable=False)
    supplier_rfc = db.Column(db.String(20))
    supplier_address = db.Column(db.Text)
    account_id = db.Column(db.Integer, db.ForeignKey('supplier_account.id'), nullable=True)
    account_bank = db.Column(db.String(120))
    account_holder = db.Column(db.String(200))
    account_clabe = db.Column(db.String(30))
    account_number = db.Column(db.String(40))

    payment_terms = db.Column(db.String(40), nullable=False, default='Contado')
    payment_method = db.Column(db.String(60))
    payment_deadline = db.Column(db.Date, index=True)
    expected_date = db.Column(db.Date, index=True)

    # Anticipo: es un aviso de lo que hay que entregar, no un pago registrado.
    advance_amount = db.Column(IMPORTE, nullable=False, default=0)
    amount_paid = db.Column(IMPORTE, nullable=False, default=0)

    prices_include_tax = db.Column(db.Boolean, nullable=False, default=False)
    add_tax = db.Column(db.Boolean, nullable=False, default=True)
    tax_rate = db.Column(db.Numeric(6, 4), nullable=False, default=0.16)
    shipping_cost = db.Column(IMPORTE, nullable=False, default=0)
    subtotal = db.Column(IMPORTE, nullable=False, default=0)   # partidas + traslado, sin IVA
    tax_amount = db.Column(IMPORTE, nullable=False, default=0)
    total = db.Column(IMPORTE, nullable=False, default=0)

    notes = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default='pendiente', index=True)
    # pendiente | anticipo_liquidado | parcial | pagado. "Vencido" no se guarda:
    # se deduce de la fecha límite, así no depende de que alguien lo marque.
    payment_status = db.Column(db.String(30), nullable=False, default='pendiente')
    paid_at = db.Column(db.DateTime, nullable=True)
    audit_status = db.Column(db.String(20), nullable=False, default='pendiente')  # pendiente | parcial | auditada

    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    cancelled_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancellation_reason_id = db.Column(db.Integer, db.ForeignKey('cancellation_reason.id'), nullable=True)
    cancellation_notes = db.Column(db.Text)

    supplier = db.relationship('Supplier', backref='orders')
    author = db.relationship('User', foreign_keys=[created_by])
    cancellation_reason = db.relationship('CancellationReason')


class PurchaseItem(db.Model):
    """Partida de una orden."""
    __tablename__ = 'purchase_item'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    purchase_id = db.Column(db.Integer, db.ForeignKey('purchase.id'), nullable=False, index=True)
    item_type = db.Column(db.String(30), nullable=False, default='material')  # material|consumible|herramienta|servicio
    material_id = db.Column(db.Integer, db.ForeignKey('material.id'), nullable=True, index=True)
    tool_id = db.Column(db.Integer, db.ForeignKey('tool.id'), nullable=True)
    presentation_id = db.Column(db.Integer, db.ForeignKey('supplier_presentation.id'), nullable=True)

    # Fotografía de lo que se compró.
    description = db.Column(db.String(255), nullable=False)
    material_code = db.Column(db.String(100))
    category = db.Column(db.String(100))
    sku = db.Column(db.String(120))
    commercial_unit = db.Column(db.String(50), nullable=False)
    commercial_quantity = db.Column(CANTIDAD, nullable=False)
    warehouse_unit = db.Column(db.String(50), nullable=False)
    warehouse_quantity = db.Column(CANTIDAD, nullable=False)     # equivalencia total en almacén
    required_quantity = db.Column(CANTIDAD, nullable=False, default=0)
    surplus_quantity = db.Column(CANTIDAD, nullable=False, default=0)  # comprado de más; de nadie
    is_approximate = db.Column(db.Boolean, nullable=False, default=False)
    needs_physical_count = db.Column(db.Boolean, nullable=False, default=False)

    unit_cost = db.Column(COSTO, nullable=False, default=0)            # como se capturó, por unidad comercial
    unit_cost_net = db.Column(COSTO, nullable=False, default=0)        # sin IVA, por unidad comercial
    warehouse_unit_cost = db.Column(COSTO, nullable=False, default=0)  # sin IVA, por unidad de almacén: costo de la capa
    subtotal = db.Column(IMPORTE, nullable=False, default=0)           # sin IVA

    is_additional = db.Column(db.Boolean, nullable=False, default=False)
    fp_code = db.Column(db.String(100))   # solo partidas adicionales
    notes = db.Column(db.Text)
    is_removed = db.Column(db.Boolean, nullable=False, default=False)  # quitada al editar la orden
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    purchase = db.relationship('Purchase', backref=db.backref('items', order_by='PurchaseItem.id'))
    material = db.relationship('Material')
    tool = db.relationship('Tool')


class PurchaseItemRequest(db.Model):
    """Qué parte de una partida cubre qué solicitud (N:N)."""
    __tablename__ = 'purchase_item_request'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    purchase_item_id = db.Column(db.Integer, db.ForeignKey('purchase_item.id'), nullable=False, index=True)
    purchase_request_id = db.Column(db.Integer, db.ForeignKey('purchase_request.id'), nullable=False, index=True)
    schedule_id = db.Column(db.Integer, db.ForeignKey('purchase_request_schedule.id'), nullable=False, index=True)
    quantity_allocated = db.Column(CANTIDAD, nullable=False)
    quantity_received = db.Column(CANTIDAD, nullable=False, default=0)
    # Con fecha = la asignación ya no aparta cantidad, pero queda en el historial.
    released_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    item = db.relationship('PurchaseItem', backref=db.backref('allocations', order_by='PurchaseItemRequest.id'))
    purchase_request = db.relationship('PurchaseRequest', backref='allocations')
    schedule = db.relationship('PurchaseRequestSchedule', backref='allocations')


# ===== RECEPCIÓN / AUDITORÍA DE INGRESOS =====

class PurchaseDelivery(db.Model):
    """Una visita de recepción de una orden."""
    __tablename__ = 'purchase_delivery'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    purchase_id = db.Column(db.Integer, db.ForeignKey('purchase.id'), nullable=False, index=True)
    # La manda el navegador al abrir el formulario: reenviar el mismo formulario
    # no puede ingresar el material dos veces.
    idempotency_key = db.Column(db.String(64), unique=True, nullable=False)
    result = db.Column(db.String(20), nullable=False)  # parcial | completa
    notes = db.Column(db.Text)
    audited_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    audited_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    purchase = db.relationship('Purchase', backref=db.backref('deliveries', order_by='PurchaseDelivery.id'))
    auditor = db.relationship('User')


class PurchaseDeliveryItem(db.Model):
    __tablename__ = 'purchase_delivery_item'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    purchase_delivery_id = db.Column(db.Integer, db.ForeignKey('purchase_delivery.id'), nullable=False, index=True)
    purchase_item_id = db.Column(db.Integer, db.ForeignKey('purchase_item.id'), nullable=False, index=True)
    expected_commercial = db.Column(CANTIDAD, nullable=False, default=0)
    received_commercial = db.Column(CANTIDAD, nullable=False, default=0)
    rejected_commercial = db.Column(CANTIDAD, nullable=False, default=0)
    expected_warehouse = db.Column(CANTIDAD, nullable=False, default=0)
    accepted_warehouse = db.Column(CANTIDAD, nullable=False, default=0)
    stock_movement_id = db.Column(db.Integer, db.ForeignKey('stock_movement.id'), nullable=True)
    notes = db.Column(db.Text)

    delivery = db.relationship('PurchaseDelivery', backref=db.backref('items', order_by='PurchaseDeliveryItem.id'))
    item = db.relationship('PurchaseItem', backref='delivery_items')


class PurchaseDeliveryRoll(db.Model):
    """Un rollo de tela comprado, de los que se reciben uno por uno.

    UNIQUE(partida, posición): reanudar la auditoría actualiza el mismo rollo.
    """
    __tablename__ = 'purchase_delivery_roll'

    id = db.Column(db.Integer, primary_key=True)
    purchase_item_id = db.Column(db.Integer, db.ForeignKey('purchase_item.id'), nullable=False)
    roll_index = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pendiente')  # pendiente | llego | no_llego
    roll_number = db.Column(db.String(50))
    length = db.Column(CANTIDAD)
    location = db.Column(db.String(100))
    provisioned_by_client = db.Column(db.String(200))
    fabric_roll_id = db.Column(db.Integer, db.ForeignKey('fabric_roll.id'), nullable=True)
    purchase_delivery_id = db.Column(db.Integer, db.ForeignKey('purchase_delivery.id'), nullable=True)
    updated_at = db.Column(db.DateTime, default=now_mx, onupdate=now_mx)

    __table_args__ = (
        db.UniqueConstraint('purchase_item_id', 'roll_index', name='uq_pdr_item_index'),
        _TABLA,
    )

    item = db.relationship('PurchaseItem', backref=db.backref('rolls', order_by='PurchaseDeliveryRoll.roll_index'))
    fabric_roll = db.relationship('FabricRoll')


# ===== COSTEO =====

class InventoryCostLayer(db.Model):
    """Capa de costo: una entrada con su costo y lo que queda de ella.

    Invariante: la suma de quantity_remaining de un material es su existencia.
    """
    __tablename__ = 'inventory_cost_layer'

    id = db.Column(db.Integer, primary_key=True)
    material_id = db.Column(db.Integer, db.ForeignKey('material.id'), nullable=False)
    stock_movement_id = db.Column(db.Integer, nullable=True, index=True)
    purchase_item_id = db.Column(db.Integer, db.ForeignKey('purchase_item.id'), nullable=True)
    # inicial | entrada | compra | ajuste | retorno | faltante | conciliacion
    origin = db.Column(db.String(20), nullable=False, default='entrada')
    quantity_in = db.Column(CANTIDAD, nullable=False)
    quantity_remaining = db.Column(CANTIDAD, nullable=False)
    unit_cost = db.Column(COSTO, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    __table_args__ = (
        db.Index('ix_icl_material_remaining', 'material_id', 'quantity_remaining'),
        _TABLA,
    )


class StockMovementCost(db.Model):
    """Capas que consumió, recuperó o creó cada movimiento."""
    __tablename__ = 'stock_movement_cost'

    id = db.Column(db.Integer, primary_key=True)
    # Sin FK a stock_movement a propósito: al anular un movimiento su costo se
    # conserva y el movimiento pasa a stock_movement_archive.
    stock_movement_id = db.Column(db.Integer, nullable=False, index=True)
    inventory_cost_layer_id = db.Column(db.Integer, db.ForeignKey('inventory_cost_layer.id'),
                                        nullable=False, index=True)
    # consumo: salió de la capa · entrada: creó la capa · recuperacion: volvió de
    # una salida · merma: volvió como desecho (no regresa a la capa) · saldo: la
    # entrada cubrió un faltante previo · anulacion: ajuste al anular un movimiento.
    kind = db.Column(db.String(20), nullable=False)
    quantity = db.Column(CANTIDAD, nullable=False)
    unit_cost = db.Column(COSTO, nullable=False)
    total_cost = db.Column(COSTO, nullable=False)
    # En una devolución: de qué consumo (y por lo tanto de qué salida) viene.
    source_cost_id = db.Column(db.Integer, nullable=True, index=True)
    source_movement_id = db.Column(db.Integer, nullable=True, index=True)
    is_reversed = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    __table_args__ = (_TABLA,)


class StockMovementArchive(db.Model):
    """Movimientos anulados. La fila original sale de stock_movement (los
    reportes y sp_resumen_fp la sumarían) pero se guarda completa aquí."""
    __tablename__ = 'stock_movement_archive'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    stock_movement_id = db.Column(db.Integer, nullable=False, index=True)
    material_id = db.Column(db.Integer, nullable=False, index=True)
    movement_type = db.Column(db.String(50))
    quantity = db.Column(CANTIDAD)
    fp_code = db.Column(db.String(100))
    snapshot = db.Column(db.Text, nullable=False)  # JSON con todas las columnas
    archived_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    archived_at = db.Column(db.DateTime, default=now_mx, nullable=False)


# ===== COTIZACIONES =====

class Quotation(db.Model):
    """Material cotizado para un entregable de una FP."""
    __tablename__ = 'quotation'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    folio = db.Column(db.String(40), unique=True, nullable=False)
    fp_code = db.Column(db.String(100), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    quantity = db.Column(CANTIDAD, nullable=False, default=1)
    is_auditable = db.Column(db.Boolean, nullable=False, default=True)
    unit_total = db.Column(IMPORTE, nullable=False, default=0)
    subtotal = db.Column(IMPORTE, nullable=False, default=0)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)

    author = db.relationship('User', foreign_keys=[created_by])


class QuotationItem(db.Model):
    __tablename__ = 'quotation_item'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    quotation_id = db.Column(db.Integer, db.ForeignKey('quotation.id'), nullable=False, index=True)
    material_id = db.Column(db.Integer, db.ForeignKey('material.id'), nullable=False)
    material_code = db.Column(db.String(100))
    material_name = db.Column(db.String(200), nullable=False)
    area = db.Column(db.String(120))
    # Lo que se capturó…
    unit_used = db.Column(db.String(20), nullable=False)
    quantity_used = db.Column(CANTIDAD, nullable=False)       # por entregable
    # …y su conversión a la unidad de almacén, con la dimensión aplicada.
    warehouse_unit = db.Column(db.String(50), nullable=False)
    quantity_warehouse = db.Column(CANTIDAD, nullable=False)  # por entregable
    dimension_type = db.Column(db.String(10))                 # ancho | largo
    dimension_value = db.Column(CANTIDAD)                     # en metros
    # Costos por unidad_used.
    suggested_cost = db.Column(COSTO)                         # NULL = sin costo histórico
    suggested_source = db.Column(db.String(255))
    unit_cost = db.Column(COSTO, nullable=False, default=0)
    subtotal = db.Column(IMPORTE, nullable=False, default=0)  # por entregable

    quotation = db.relationship('Quotation', backref=db.backref(
        'items', order_by='QuotationItem.id', cascade='all, delete-orphan'))


class QuotationVersion(db.Model):
    """Copia de la cotización en cada cambio."""
    __tablename__ = 'quotation_version'
    __table_args__ = _TABLA

    id = db.Column(db.Integer, primary_key=True)
    quotation_id = db.Column(db.Integer, db.ForeignKey('quotation.id'), nullable=False, index=True)
    action = db.Column(db.String(30), nullable=False)  # alta | edición | auditoría | eliminación | restauración
    snapshot = db.Column(db.Text, nullable=False)
    changed_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    changed_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    author = db.relationship('User')


# ===== NOTIFICACIONES =====

class Notification(db.Model):
    """Aviso para una persona. Una fila por destinatario."""
    __tablename__ = 'notification'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    kind = db.Column(db.String(50), nullable=False)
    severity = db.Column(db.String(20), nullable=False, default='info')
    title = db.Column(db.String(200), nullable=False)
    message = db.Column(db.Text)
    url = db.Column(db.String(255))
    context_type = db.Column(db.String(50))
    context_id = db.Column(db.Integer)
    # Si pide una decisión, qué acción la resuelve (ver notificaciones.ACCIONES).
    action = db.Column(db.String(50))
    result = db.Column(db.String(20))      # aceptada | rechazada | atendida
    resolved_at = db.Column(db.DateTime)
    read_at = db.Column(db.DateTime)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=now_mx, nullable=False)

    __table_args__ = (
        db.Index('ix_notification_user_read', 'user_id', 'read_at'),
        db.Index('ix_notification_context', 'context_type', 'context_id'),
        _TABLA,
    )


class MaterialCosto(db.Model):
    """Costos de cada material y desde cuándo aplica cada uno.

    Es una tabla de AD17 que ya existía en producción; el modelo copia su
    estructura tal cual y solo la crea donde falte. Ver costos_material.py.
    """
    __tablename__ = 'Materiales_costos'

    regID = db.Column(db.Integer, primary_key=True)
    matID = db.Column(db.Integer, nullable=False)   # material.code
    costo = db.Column(db.Double, nullable=True)
    dt_registro = db.Column(db.DateTime, nullable=False, server_default=db.func.current_timestamp())

    __table_args__ = (
        db.Index('IX_MaterialesCostos_MatFecha', 'matID', 'dt_registro'),
        _TABLA,
    )


TABLAS_NUEVAS = [m.__table__ for m in (
    CancellationReason, PurchaseRequestSchedule, Supplier, SupplierAccount,
    SupplierPresentation, SupplierPriceHistory, Purchase, PurchaseItem,
    PurchaseItemRequest, PurchaseDelivery, PurchaseDeliveryItem, PurchaseDeliveryRoll,
    InventoryCostLayer, StockMovementCost, StockMovementArchive,
    Quotation, QuotationItem, QuotationVersion, Notification, MaterialCosto,
)]
