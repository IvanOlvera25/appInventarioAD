"""Órdenes de Compra: un solo formulario para alta y edición, desde dos páginas.

La orden consolida solicitudes de distintos proyectos. purchase_item_request dice
qué parte de cada partida cubre cada solicitud; lo comprado de más se guarda como
excedente y no se le carga a nadie.
"""
from datetime import timedelta

from flask import Blueprint, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload, selectinload

from models import Material, Project, PurchaseRequest, Request, Tool, User, db
from permisos import requiere
from utils import now_mx, today_mx
from . import solicitudes as sc
from .comun import (CERO, D, EPS, IVA, Rechazo, bitacora, bloquear, contiene, cuerpo, datos_fp, excel,
                    exigir_unidad, f, fecha, folio, folio_provisional, historial, iso, momento,
                    nombres_de_usuario, numero, paginar, pesos, proyectos_que_coinciden, q4, q6, responder, texto,
                    unidad_canonica, validar_fp)
from .modelos import (CancellationReason, Purchase, PurchaseItem, PurchaseItemRequest,
                      PurchaseRequestSchedule, Supplier, SupplierAccount, SupplierPresentation)
from .proveedores import UNIDADES, registrar_costo

bp = Blueprint('ordenes', __name__)

ESTADOS = {'cotizacion': 'Cotización', 'pendiente': 'Pendiente de entrega', 'en_ruta': 'En ruta',
           'parcial': 'Entrega parcial', 'entregada': 'Entregada', 'cancelada': 'Cancelada'}
PAGOS = {'pendiente': 'Pendiente', 'anticipo_liquidado': 'Anticipo liquidado', 'parcial': 'Pago parcial',
         'pagado': 'Pagado'}
CONDICIONES = {'Contado': 0, 'Contra entrega': None, 'Crédito 8 días': 8, 'Crédito 15 días': 15,
               'Crédito 30 días': 30, 'Crédito 45 días': 45}
METODOS = ('BBVA Sin factura', 'BBVA Con factura', 'Santander', 'HSBC', 'TDC Corp', 'TDC personal', 'Efectivo')
SIN_ADEUDO = ('cancelada', 'cotizacion')


def es_fisica(item):
    """Lo que pasa por Auditoría de Ingresos. Un servicio no se recibe en almacén."""
    return item.item_type != 'servicio'


def aceptado(item):
    """Unidades comerciales ya recibidas en buen estado. Lo rechazado sigue pendiente."""
    return sum((D(d.received_commercial) - D(d.rejected_commercial) for d in item.delivery_items), CERO)


def partidas(orden):
    return [i for i in orden.items if not i.is_removed]


def vencida(orden):
    return bool(orden.payment_deadline and orden.payment_deadline < today_mx()
                and orden.payment_status != 'pagado' and orden.status not in SIN_ADEUDO)


def _con_partidas(consulta):
    asignaciones = selectinload(Purchase.items).selectinload(PurchaseItem.allocations)
    return consulta.options(
        joinedload(Purchase.author),
        asignaciones.joinedload(PurchaseItemRequest.purchase_request)
        .joinedload(PurchaseRequest.request).joinedload(Request.project))


def fps_de(orden):
    """FP de la orden sin repetir, en el orden de sus partidas."""
    vistas = {}
    for item in partidas(orden):
        if item.fp_code:
            vistas[item.fp_code] = True
        for a in item.allocations:
            if a.released_at is None or orden.status == 'cancelada':
                if a.purchase_request.project_fp:
                    vistas[a.purchase_request.project_fp] = True
    return list(vistas)


# ===== LISTADO =====

def _filtrar(consulta, args, con_pestana=True):
    q = (args.get('q') or '').strip()
    if q:
        fps = proyectos_que_coinciden(q)
        por_fp = (db.session.query(PurchaseItem.purchase_id)
                  .outerjoin(PurchaseItemRequest).outerjoin(PurchaseRequest)
                  .outerjoin(Request, Request.id == PurchaseRequest.request_id)
                  .outerjoin(Project, Project.id == Request.project_id)
                  .filter(or_(PurchaseItem.fp_code.in_(fps), PurchaseRequest.fp_code.in_(fps),
                              Project.fp_code.in_(fps),
                              contiene([PurchaseItem.description, PurchaseItem.material_code, PurchaseItem.sku,
                                        PurchaseRequest.request_number], q))))
        consulta = consulta.filter(or_(contiene([Purchase.order_number, Purchase.supplier_name], q),
                                       Purchase.author.has(contiene([User.username], q)), Purchase.id.in_(por_fp)))
    if (args.get('proveedor') or '').isdigit():
        consulta = consulta.filter(Purchase.supplier_id == int(args['proveedor']))
    pago = args.get('pago')
    if pago == 'vencido':
        consulta = consulta.filter(Purchase.payment_deadline < today_mx(), Purchase.payment_status != 'pagado',
                                   Purchase.status.notin_(SIN_ADEUDO))
    elif pago in PAGOS:
        consulta = consulta.filter(Purchase.payment_status == pago, Purchase.status != 'cancelada')
    if args.get('desde'):
        consulta = consulta.filter(Purchase.payment_deadline >= fecha(args, 'desde'))
    if args.get('hasta'):
        consulta = consulta.filter(Purchase.payment_deadline <= fecha(args, 'hasta'))
    if con_pestana and args.get('tab') in ESTADOS:
        consulta = consulta.filter(Purchase.status == args['tab'])
    return consulta


def _fila(o, fps):
    codigos = fps_de(o)
    return {
        'id': o.id, 'number': o.order_number, 'author': o.author.username if o.author else '',
        'created_at': momento(o.created_at), 'supplier': o.supplier_name, 'supplier_id': o.supplier_id,
        'fps': [fps.get(c) or {'fp': c} for c in codigos],
        'subtotal': f(o.subtotal), 'tax': f(o.tax_amount), 'total': f(o.total), 'paid': f(o.amount_paid),
        'status': o.status, 'status_label': ESTADOS[o.status], 'payment_status': o.payment_status,
        'payment_label': 'Cancelado' if o.status == 'cancelada' else (
            'Vencido' if vencida(o) else PAGOS[o.payment_status]),
        'overdue': vencida(o), 'deadline': iso(o.payment_deadline), 'expected': iso(o.expected_date),
        'advance': f(o.advance_amount), 'audit_status': o.audit_status,
        'editable': o.status not in ('cancelada', 'entregada'),
    }


def pendientes():
    """Órdenes sin terminar, para el contador del menú."""
    return Purchase.query.filter(Purchase.status.notin_(('entregada', 'cancelada'))).count()


@bp.route('/ordenes-compra')
@login_required
@requiere('orders_manage')
def pagina():
    motivos = CancellationReason.query.filter_by(scope='orden', is_active=True).all()
    proveedores = db.session.query(Supplier.id, Supplier.name).filter(
        Supplier.id.in_(db.session.query(Purchase.supplier_id))).order_by(Supplier.name).all()
    return render_template('ordenes_compra.html', motivos=motivos, estados=ESTADOS, pagos=PAGOS,
                           proveedores=proveedores)


@bp.route('/api/ordenes')
@login_required
@requiere('orders_manage')
def listar():
    try:
        ordenes, paginas = paginar(_con_partidas(_filtrar(Purchase.query, request.args))
                                   .order_by(Purchase.id.desc()))
        conteo = dict(_filtrar(db.session.query(Purchase.status, func.count(Purchase.id)), request.args, False)
                      .group_by(Purchase.status).all())
    except Rechazo as e:
        return {'success': False, 'message': str(e)}, 400
    fps = datos_fp({c for o in ordenes for c in fps_de(o)})
    hoy = today_mx()
    inicio = hoy.replace(day=1)
    siguiente = (inicio + timedelta(days=32)).replace(day=1)
    adeudo = Purchase.query.filter(Purchase.payment_status != 'pagado', Purchase.status.notin_(SIN_ADEUDO))
    por_estado = dict(db.session.query(Purchase.status, func.count(Purchase.id)).group_by(Purchase.status).all())
    return {'success': True, 'items': [_fila(o, fps) for o in ordenes], 'pagination': paginas,
            'tabs': {'todas': sum(conteo.values()), **{e: conteo.get(e, 0) for e in ESTADOS}},
            'kpis': {
                'pendientes': por_estado.get('pendiente', 0) + por_estado.get('en_ruta', 0),
                'parciales': por_estado.get('parcial', 0),
                'por_pagar': float(adeudo.filter(Purchase.payment_deadline >= inicio,
                                                 Purchase.payment_deadline < siguiente)
                                   .with_entities(func.coalesce(func.sum(Purchase.total - Purchase.amount_paid), 0))
                                   .scalar()),
                'vencidos': adeudo.filter(Purchase.payment_deadline < hoy).count()}}


@bp.route('/api/ordenes/exportar')
@login_required
@requiere('orders_manage')
def exportar():
    ordenes = _con_partidas(_filtrar(Purchase.query, request.args)).order_by(Purchase.id.desc()).all()
    filas = []
    for o in ordenes:
        fila = _fila(o, {})
        for i in partidas(o):
            filas.append({
                'Orden': fila['number'], 'Fecha': fila['created_at'], 'Autor': fila['author'],
                'Proveedor': fila['supplier'], 'Estado': fila['status_label'], 'Pago': fila['payment_label'],
                'Límite de pago': fila['deadline'] or '', 'Entrega esperada': fila['expected'] or '',
                'FP': ', '.join(x['fp'] for x in fila['fps']), 'Código': i.material_code or '',
                'Artículo': i.description, 'Clave proveedor': i.sku or '',
                'Cant. comercial': f(i.commercial_quantity), 'Unidad': i.commercial_unit,
                'Equiv. almacén': f(i.warehouse_quantity), 'Unidad almacén': i.warehouse_unit,
                'Excedente': f(i.surplus_quantity), 'Costo unitario sin IVA': f(i.unit_cost_net),
                'Subtotal partida': f(i.subtotal), 'IVA de la orden': fila['tax'], 'Total de la orden': fila['total']})
    return excel(filas, 'ordenes_compra', 'Órdenes')


# ===== FORMULARIO COMPARTIDO =====

@bp.route('/api/ordenes/formulario')
@login_required
@requiere('orders_manage')
def formulario():
    """Todo lo que necesita el formulario: solicitudes con saldo, proveedores y catálogos.

    Con ?orden=ID devuelve además los datos reales de esa orden para editarla.
    """
    orden_id = request.args.get('orden', type=int)
    orden = None
    if orden_id:
        orden = _con_partidas(Purchase.query).filter(Purchase.id == orden_id).first_or_404()
    proveedores = Supplier.query.filter(or_(Supplier.is_active.is_(True),
                                            Supplier.id == (orden.supplier_id if orden else 0))).order_by(Supplier.name)
    siguiente = (db.session.query(func.max(Purchase.id)).scalar() or 0) + 1
    return {'success': True,
            'requests': sc.disponibles(orden_id),
            'suppliers': [{'id': s.id, 'name': s.name, 'temporary': s.is_temporary} for s in proveedores.all()],
            'units': UNIDADES, 'terms': CONDICIONES, 'methods': METODOS, 'tax_rate': float(IVA),
            'next_number': orden.order_number if orden else f'OC-{siguiente:06d}',
            'order': _para_editar(orden) if orden else None}


def _para_editar(o):
    return {
        **{k: getattr(o, k) for k in ('id', 'supplier_id', 'account_id', 'payment_terms', 'payment_method',
                                      'prices_include_tax', 'add_tax', 'status')},
        'number': o.order_number, 'notes': o.notes or '', 'payment_deadline': iso(o.payment_deadline),
        'expected_date': iso(o.expected_date), 'advance_amount': f(o.advance_amount),
        'shipping_cost': f(o.shipping_cost),
        'items': [{
            'id': i.id, 'type': i.item_type, 'material_id': i.material_id, 'tool_id': i.tool_id,
            'code': i.material_code or '', 'description': i.description, 'category': i.category or '',
            'presentation_id': i.presentation_id, 'sku': i.sku or '', 'commercial_unit': i.commercial_unit,
            'commercial_quantity': f(i.commercial_quantity), 'warehouse_unit': i.warehouse_unit,
            'warehouse_quantity': f(i.warehouse_quantity), 'is_approximate': i.is_approximate,
            'unit_cost': f(i.unit_cost), 'is_additional': i.is_additional, 'fp_code': i.fp_code or '',
            'required_quantity': f(i.required_quantity), 'notes': i.notes or '', 'received': bool(i.delivery_items),
            'allocations': [{'schedule_id': a.schedule_id, 'quantity': f(a.quantity_allocated)}
                            for a in i.allocations if a.released_at is None],
        } for i in partidas(o)]}


def _asignaciones(item_datos, orden_id, usados):
    """Valida las cantidades asignadas de una partida contra el saldo de cada fecha."""
    limpias = []
    for a in item_datos.get('allocations') or []:
        s = db.session.get(PurchaseRequestSchedule, int(a.get('schedule_id') or 0))
        if not s or s.status != 'activa' or s.purchase_request.status == 'cancelada':
            raise Rechazo('Una de las solicitudes elegidas ya no está disponible. Vuelve a abrir el formulario.')
        sol = s.purchase_request
        cantidad = exigir_unidad(numero(a.get('quantity'), f'La cantidad de {sol.request_number}'), sol.unit,
                                 f'La cantidad de {sol.request_number}')
        usados[s.id] = usados.get(s.id, CERO) + cantidad
        disponible = sc.libre(s, excepto_orden=orden_id)
        if usados[s.id] > disponible + EPS:
            raise Rechazo(f'{sol.request_number} solo tiene {disponible.normalize():f} {sol.unit} libres '
                          'y se están asignando más.', 409)
        limpias.append((s, sol, cantidad))
    return limpias


def _llenar_partida(item, d, proveedor, orden_id, usados, con_iva_incluido):
    """Pasa lo capturado a una partida. Devuelve sus asignaciones validadas."""
    asignadas = _asignaciones(d, orden_id, usados)
    tipo = d.get('type')
    item.is_additional = not asignadas
    if item.is_additional and not d.get('is_additional'):
        raise Rechazo('Una partida se quedó sin solicitudes asignadas. Quítala o asígnale cantidad.')
    if tipo not in sc.TIPOS:
        raise Rechazo('Tipo de partida no válido.')
    item.item_type = tipo
    item.notes = texto(d, 'notes', 1000)
    item.material_id = item.tool_id = item.presentation_id = None
    item.sku = item.category = item.material_code = None

    if tipo == 'servicio':
        if len(asignadas) > 1:
            raise Rechazo('Cada servicio va en su propia partida.')
        item.description = (asignadas[0][1].description if asignadas else
                            texto(d, 'description', requerido='Describe el servicio.'))
        item.commercial_unit = item.warehouse_unit = 'serv.'
        requerido = D(1)
        comercial = almacen = D(1)
        item.is_approximate = False
    else:
        modelo, campo = (Tool, 'tool_id') if tipo == 'herramienta' else (Material, 'material_id')
        articulo = db.session.get(modelo, int(d.get(campo) or 0))
        if not articulo:
            raise Rechazo('Una partida no tiene artículo.')
        if any(getattr(sol, campo) != articulo.id for _, sol, _ in asignadas):
            raise Rechazo(f'Hay solicitudes de otro artículo asignadas a {articulo.name}.')
        setattr(item, campo, articulo.id)
        item.description, item.material_code = articulo.name, articulo.code
        item.category = articulo.category if tipo != 'herramienta' else articulo.tool_type
        item.warehouse_unit = articulo.unit if tipo != 'herramienta' else 'pza'

        presentacion = db.session.get(SupplierPresentation, int(d.get('presentation_id') or 0))
        if not presentacion or presentacion.supplier_id != proveedor.id or getattr(presentacion, campo) != articulo.id:
            raise Rechazo(f'Elige la presentación del proveedor para {articulo.name}.')
        item.presentation_id, item.sku = presentacion.id, presentacion.sku
        item.commercial_unit = presentacion.commercial_unit

        comercial = exigir_unidad(numero(d.get('commercial_quantity'), f'La cantidad comercial de {articulo.name}'),
                                  item.commercial_unit, f'La cantidad comercial de {articulo.name}')
        misma = unidad_canonica(item.commercial_unit) == unidad_canonica(item.warehouse_unit)
        almacen = comercial if misma else exigir_unidad(
            numero(d.get('warehouse_quantity'), f'La equivalencia en almacén de {articulo.name}'),
            item.warehouse_unit, f'La equivalencia en almacén de {articulo.name}')
        requerido = sum((c for _, _, c in asignadas), CERO) if asignadas else exigir_unidad(
            numero(d.get('required_quantity'), f'La cantidad requerida de {articulo.name}'), item.warehouse_unit)
        if almacen < requerido - EPS:
            falta = (requerido - almacen).normalize()
            raise Rechazo(f'Faltan {falta:f} {item.warehouse_unit} de {articulo.name} para cubrir lo asignado. '
                          'Aumenta la cantidad comercial o reduce lo asignado.')
        item.is_approximate = bool(d.get('is_approximate')) and not misma

    item.fp_code = validar_fp(d) if item.is_additional and tipo != 'herramienta' else None
    item.commercial_quantity, item.warehouse_quantity, item.required_quantity = comercial, almacen, requerido
    item.surplus_quantity = max(CERO, almacen - requerido)
    item.needs_physical_count = tipo != 'servicio' and (item.is_approximate or item.surplus_quantity > EPS)

    costo = q6(numero(d.get('unit_cost'), f'El costo de {item.description}', permitir_cero=True))
    neto = costo / (1 + IVA) if con_iva_incluido else costo
    item.unit_cost, item.unit_cost_net = costo, q6(neto)
    item.subtotal = pesos(neto * comercial)
    item.warehouse_unit_cost = q6(neto * comercial / almacen)
    return asignadas


def _asignar(item, asignadas):
    """Actualiza las asignaciones de una partida; las que sobran se liberan, no se borran."""
    vigentes = {a.schedule_id: a for a in item.allocations if a.released_at is None}
    for s, sol, cantidad in asignadas:
        a = vigentes.pop(s.id, None)
        if a is None:
            db.session.add(PurchaseItemRequest(item=item, purchase_request=sol, schedule=s,
                                               quantity_allocated=cantidad))
        elif D(a.quantity_allocated) != cantidad:
            bitacora('purchase', item.purchase_id, 'UPDATE',
                     {f'asignado a {sol.request_number}': (f(a.quantity_allocated), f(cantidad))}, item.description)
            a.quantity_allocated = cantidad
    for a in vigentes.values():
        a.released_at = now_mx()
        bitacora('purchase', item.purchase_id, 'UPDATE',
                 notas=f'{a.purchase_request.request_number}: {f(a.quantity_allocated):g} liberados de {item.description}')


def _bloquear_solicitudes(datos_items, orden_id):
    """Toma todas las solicitudes involucradas, siempre en el mismo orden."""
    fechas = {int(a.get('schedule_id') or 0) for d in datos_items for a in d.get('allocations') or []}
    ids = {i for (i,) in db.session.query(PurchaseRequestSchedule.purchase_request_id)
           .filter(PurchaseRequestSchedule.id.in_(fechas or {0})).all()}
    if orden_id:
        ids |= {i for (i,) in db.session.query(PurchaseItemRequest.purchase_request_id).join(PurchaseItem)
                .filter(PurchaseItem.purchase_id == orden_id).all()}
    if ids:
        db.session.query(PurchaseRequest.id).filter(PurchaseRequest.id.in_(ids)).order_by(
            PurchaseRequest.id).with_for_update().all()
    return ids


def _guardar(orden, datos):
    items = datos.get('items') or []
    if not items:
        raise Rechazo('Elige al menos una solicitud o agrega una partida.')
    es_nueva = orden.id is None
    involucradas = _bloquear_solicitudes(items, orden.id)

    proveedor = db.session.get(Supplier, int(datos.get('supplier_id') or 0))
    if not proveedor:
        raise Rechazo('Elige el proveedor.')
    if not proveedor.is_active and proveedor.id != orden.supplier_id:
        raise Rechazo(f'{proveedor.name} está deshabilitado.')
    recibidas = {} if es_nueva else {i.id: i for i in partidas(orden) if i.delivery_items}
    if recibidas and proveedor.id != orden.supplier_id:
        raise Rechazo('No se puede cambiar el proveedor: la orden ya tiene material recibido.')

    antes = {} if es_nueva else {k: getattr(orden, k) for k in (
        'supplier_name', 'payment_terms', 'payment_method', 'payment_deadline', 'expected_date', 'advance_amount',
        'shipping_cost', 'total', 'notes')}
    if orden.supplier_id != proveedor.id:
        orden.supplier_id, orden.supplier_name = proveedor.id, proveedor.name
        orden.supplier_rfc, orden.supplier_address = proveedor.rfc, proveedor.address

    cuenta = db.session.get(SupplierAccount, int(datos.get('account_id') or 0))
    if cuenta and cuenta.supplier_id != proveedor.id:
        raise Rechazo('La cuenta elegida no es de este proveedor.')
    if es_nueva or orden.account_id != (cuenta.id if cuenta else None):
        orden.account_id = cuenta.id if cuenta else None
        orden.account_bank, orden.account_holder = (cuenta.bank, cuenta.holder) if cuenta else (None, None)
        orden.account_clabe, orden.account_number = (cuenta.clabe, cuenta.account_number) if cuenta else (None, None)

    if datos.get('payment_terms') not in CONDICIONES:
        raise Rechazo('Elige las condiciones de pago.')
    if datos.get('payment_method') not in METODOS:
        raise Rechazo('Elige el método de pago.')
    orden.payment_terms, orden.payment_method = datos['payment_terms'], datos['payment_method']
    orden.payment_deadline = fecha(datos, 'payment_deadline', 'La fecha límite de pago')
    orden.expected_date = fecha(datos, 'expected_date', 'La fecha esperada de entrega')
    if not orden.expected_date:
        raise Rechazo('Indica la fecha esperada de entrega.')
    orden.notes = texto(datos, 'notes', 3000)
    incluye, agrega = bool(datos.get('prices_include_tax')), bool(datos.get('add_tax'))
    if recibidas and incluye != orden.prices_include_tax:
        raise Rechazo('No se puede cambiar si el costo incluye IVA: la orden ya tiene material recibido.')
    orden.prices_include_tax, orden.add_tax, orden.tax_rate = incluye, agrega, IVA
    orden.shipping_cost = pesos(numero(datos.get('shipping_cost'), 'El traslado', permitir_cero=True, omision=0))
    if es_nueva:
        db.session.add(orden)
        db.session.flush()
        folio(orden, 'order_number', 'OC', orden)

    usados, conservadas = {}, set()
    for item in recibidas.values():   # lo ya recibido no se toca; su asignación sí cuenta
        conservadas.add(item.id)
        for a in item.allocations:
            if a.released_at is None:
                usados[a.schedule_id] = usados.get(a.schedule_id, CERO) + D(a.quantity_allocated)
    actuales = {} if es_nueva else {i.id: i for i in partidas(orden)}
    for d in items:
        item = actuales.get(int(d.get('id') or 0))
        if d.get('id') and not item:
            raise Rechazo('La orden cambió mientras la editabas. Vuelve a abrirla.')
        if item and item.id in recibidas:
            continue
        if item is None:
            item = PurchaseItem(purchase=orden, unit_cost=0, commercial_unit='', warehouse_unit='', description='',
                                commercial_quantity=0, warehouse_quantity=0)
        with db.session.no_autoflush:
            asignadas = _llenar_partida(item, d, proveedor, orden.id, usados, incluye)
        db.session.add(item)
        db.session.flush()
        conservadas.add(item.id)
        _asignar(item, asignadas)
        if item.presentation_id and orden.status != 'cotizacion':
            presentacion = db.session.get(SupplierPresentation, item.presentation_id)
            if D(presentacion.unit_cost) != D(item.unit_cost_net):
                registrar_costo(presentacion, presentacion.unit_cost, item.unit_cost_net, orden.order_number)
                presentacion.unit_cost = item.unit_cost_net
    for item in actuales.values():
        if item.id not in conservadas:
            item.is_removed = True
            _asignar(item, [])
            bitacora('purchase', orden.id, 'UPDATE', notas=f'Partida quitada: {item.description}')
    db.session.flush()
    db.session.expire(orden, ['items'])

    _totalizar(orden)
    orden.advance_amount = pesos(numero(datos.get('advance_amount'), 'El anticipo', permitir_cero=True, omision=0))
    if orden.advance_amount > orden.total:
        raise Rechazo('El anticipo no puede ser mayor que el total de la orden.')
    if D(orden.amount_paid) > orden.total:
        raise Rechazo('El total quedaría por debajo de lo que ya está pagado.')
    if not es_nueva:
        orden.updated_by, orden.updated_at = current_user.id, now_mx()
        bitacora('purchase', orden.id, 'UPDATE', {k: (v, getattr(orden, k)) for k, v in antes.items()} or None,
                 f'{orden.order_number} editada')
        conciliar_entrega(orden)
    _recalcular_solicitudes(involucradas)


def _totalizar(orden):
    """Los costos se guardan sin IVA. El traslado se suma tal como se capturó."""
    vivas = partidas(orden)
    neto = sum((D(i.subtotal) for i in vivas), CERO)
    if orden.prices_include_tax:
        impuesto = pesos(sum((D(i.unit_cost) * D(i.commercial_quantity) for i in vivas), CERO)) - neto
    else:
        impuesto = pesos(neto * IVA) if orden.add_tax else CERO
    orden.subtotal, orden.tax_amount = pesos(neto + D(orden.shipping_cost)), pesos(impuesto)
    orden.total = orden.subtotal + orden.tax_amount


def _recalcular_solicitudes(ids):
    db.session.flush()
    db.session.expire_all()
    for sol in sc.con_asignaciones(PurchaseRequest.query).filter(PurchaseRequest.id.in_(ids or {0})).all():
        sc.recalcular(sol)


@bp.route('/api/ordenes', methods=['POST'])
@login_required
@requiere('orders_manage')
def crear():
    def operacion():
        datos = cuerpo()
        orden = Purchase(order_number=folio_provisional(), created_by=current_user.id, created_at=now_mx(),
                         status='cotizacion' if datos.get('status') == 'cotizacion' else 'pendiente',
                         supplier_name='', amount_paid=0)
        _guardar(orden, datos)
        bitacora('purchase', orden.id, 'CREATE', notas=f'{orden.order_number} para {orden.supplier_name}')
        return {'message': f'Orden {orden.order_number} registrada', 'id': orden.id, 'number': orden.order_number}
    return responder(operacion)


@bp.route('/api/ordenes/<int:orden_id>', methods=['PUT'])
@login_required
@requiere('orders_manage')
def editar(orden_id):
    def operacion():
        bloquear(Purchase, orden_id, 'La orden ya no existe.')
        orden = db.session.get(Purchase, orden_id)
        if orden.status in ('cancelada', 'entregada'):
            raise Rechazo(f'La orden está {ESTADOS[orden.status].lower()} y ya no se puede editar.')
        _guardar(orden, cuerpo())
        return {'message': f'Orden {orden.order_number} actualizada', 'id': orden.id}
    return responder(operacion)


# ===== DETALLE =====

@bp.route('/api/ordenes/<int:orden_id>')
@login_required
@requiere('orders_manage')
def detalle(orden_id):
    o = _con_partidas(Purchase.query).filter(Purchase.id == orden_id).first_or_404()
    fps = datos_fp(fps_de(o))
    usuarios = nombres_de_usuario([o.cancelled_by] + [d.audited_by for d in o.deliveries])
    items = []
    for i in o.items:
        if i.is_removed:
            continue
        items.append({
            'id': i.id, 'type': i.item_type, 'code': i.material_code or '', 'description': i.description,
            'category': i.category or '', 'sku': i.sku or '', 'additional': i.is_additional,
            'commercial_quantity': f(i.commercial_quantity), 'commercial_unit': i.commercial_unit,
            'warehouse_quantity': f(i.warehouse_quantity), 'warehouse_unit': i.warehouse_unit,
            'surplus': f(i.surplus_quantity), 'physical_count': i.needs_physical_count,
            'unit_cost': f(i.unit_cost_net), 'subtotal': f(i.subtotal), 'notes': i.notes or '',
            'fp': fps.get(i.fp_code) or ({'fp': i.fp_code} if i.fp_code else None),
            'received_commercial': f(aceptado(i)),
            'received_warehouse': f(sum((D(d.accepted_warehouse) for d in i.delivery_items), CERO)),
            'allocations': [{
                'folio': a.purchase_request.request_number, 'quantity': f(a.quantity_allocated),
                'received': f(a.quantity_received), 'released': a.released_at is not None,
                'fp': fps.get(a.purchase_request.project_fp) or (
                    {'fp': a.purchase_request.project_fp} if a.purchase_request.project_fp else None),
            } for a in i.allocations],
        })
    return {'success': True, 'order': {
        **_fila(o, fps), 'items': items, 'rfc': o.supplier_rfc or '', 'address': o.supplier_address or '',
        'account': {'bank': o.account_bank or '', 'holder': o.account_holder or '', 'clabe': o.account_clabe or '',
                    'number': o.account_number or ''} if o.account_id else None,
        'terms': o.payment_terms, 'method': o.payment_method or '', 'shipping': f(o.shipping_cost),
        'notes': o.notes or '', 'audit_status': o.audit_status,
        'pending_physical': any(es_fisica(i) for i in partidas(o)) and o.audit_status != 'auditada',
        'has_deliveries': bool(o.deliveries),
        'deliveries': [{'date': momento(d.audited_at), 'user': usuarios.get(d.audited_by, ''),
                        'result': 'Completa' if d.result == 'completa' else 'Parcial', 'notes': d.notes or ''}
                       for d in o.deliveries],
        'cancelled': {'by': usuarios.get(o.cancelled_by, ''), 'at': momento(o.cancelled_at),
                      'reason': o.cancellation_reason.name if o.cancellation_reason else '',
                      'notes': o.cancellation_notes or ''} if o.status == 'cancelada' else None,
        'history': historial('purchase', o.id)}}


# ===== ESTADOS =====

def conciliar_entrega(orden):
    """Ajusta el estado de la orden a lo que de verdad ha recibido Almacén."""
    if orden.status == 'cancelada' or not orden.deliveries:
        return
    fisicas = [i for i in partidas(orden) if es_fisica(i)]
    completas = all(aceptado(i) >= D(i.commercial_quantity) - EPS for i in fisicas)
    orden.audit_status = 'auditada' if completas else 'parcial'
    servicios = any(not es_fisica(i) for i in partidas(orden))
    anterior = orden.status
    orden.status = 'entregada' if completas and not servicios else 'parcial'
    if anterior != orden.status:
        bitacora('purchase', orden.id, 'UPDATE', {'status': (ESTADOS[anterior], ESTADOS[orden.status])},
                 f'{orden.order_number}: estado según Auditoría de Ingresos')


@bp.route('/api/ordenes/<int:orden_id>/estado', methods=['POST'])
@login_required
@requiere('orders_manage')
def cambiar_estado(orden_id):
    def operacion():
        bloquear(Purchase, orden_id, 'La orden ya no existe.')
        o, nuevo = db.session.get(Purchase, orden_id), cuerpo().get('status')
        if o.status == 'cancelada':
            raise Rechazo('La orden está cancelada.')
        if nuevo not in ('cotizacion', 'pendiente', 'en_ruta', 'entregada'):
            raise Rechazo('Ese estado lo define Auditoría de Ingresos o la cancelación, no se elige a mano.')
        if nuevo == o.status:
            return {'message': 'Sin cambios'}
        pendiente_fisico = any(es_fisica(i) for i in partidas(o)) and o.audit_status != 'auditada'
        if nuevo == 'entregada':
            if pendiente_fisico:
                raise Rechazo('La orden tiene material por recibir. Se marcará como Entregada al completar '
                              'su Auditoría de Ingresos.')
            servicios = [i for i in partidas(o) if not es_fisica(i)]
            sc.registrar_recibido([(a, D(a.quantity_allocated) - D(a.quantity_received)) for i in servicios
                                   for a in i.allocations
                                   if a.released_at is None and D(a.quantity_received) < D(a.quantity_allocated)])
        elif o.status == 'entregada':
            raise Rechazo('La orden ya está entregada.')
        elif o.deliveries:
            raise Rechazo('La orden ya tiene material recibido; su estado depende de Auditoría de Ingresos.')
        bitacora('purchase', o.id, 'UPDATE', {'status': (ESTADOS[o.status], ESTADOS[nuevo])}, o.order_number)
        o.status, o.updated_by, o.updated_at = nuevo, current_user.id, now_mx()
        return {'message': f'{o.order_number}: {ESTADOS[nuevo]}'}
    return responder(operacion)


@bp.route('/api/ordenes/<int:orden_id>/pago', methods=['POST'])
@login_required
@requiere('orders_manage')
def cambiar_pago(orden_id):
    def operacion():
        bloquear(Purchase, orden_id, 'La orden ya no existe.')
        o, datos = db.session.get(Purchase, orden_id), cuerpo()
        nuevo = datos.get('payment_status')
        if o.status == 'cancelada':
            raise Rechazo('La orden está cancelada.')
        if nuevo not in PAGOS:
            raise Rechazo('Elige el estado de pago. "Vencido" se marca solo al pasar la fecha límite.')
        if nuevo == 'anticipo_liquidado':
            if D(o.advance_amount) <= 0:
                raise Rechazo('La orden no tiene un anticipo registrado.')
            pagado = D(o.advance_amount)
        elif nuevo == 'parcial':
            pagado = pesos(numero(datos.get('amount_paid'), 'El importe pagado'))
            if pagado >= D(o.total):
                raise Rechazo('El importe cubre el total: marca la orden como Pagada.')
        else:
            pagado = D(o.total) if nuevo == 'pagado' else CERO
        bitacora('purchase', o.id, 'UPDATE', {'payment_status': (PAGOS[o.payment_status], PAGOS[nuevo]),
                                              'amount_paid': (f(o.amount_paid), f(pagado))}, o.order_number)
        o.payment_status, o.amount_paid = nuevo, pagado
        o.paid_at = now_mx() if nuevo == 'pagado' else None
        o.updated_by, o.updated_at = current_user.id, now_mx()
        return {'message': f'{o.order_number}: pago {PAGOS[nuevo].lower()}'}
    return responder(operacion)


@bp.route('/api/ordenes/<int:orden_id>/cancelar', methods=['POST'])
@login_required
@requiere('orders_manage')
def cancelar(orden_id):
    def operacion():
        bloquear(Purchase, orden_id, 'La orden ya no existe.')
        o, datos = db.session.get(Purchase, orden_id), cuerpo()
        if o.status in ('cancelada', 'entregada'):
            raise Rechazo(f'La orden ya está {ESTADOS[o.status].lower()}.')
        motivo = db.session.get(CancellationReason, int(datos.get('reason_id') or 0))
        if not motivo or motivo.scope != 'orden':
            raise Rechazo('Elige el motivo de la cancelación.')
        ids = _bloquear_solicitudes([], o.id)
        anterior, ahora = o.status, now_mx()
        o.status, o.cancelled_by, o.cancelled_at = 'cancelada', current_user.id, ahora
        o.cancellation_reason_id, o.cancellation_notes = motivo.id, texto(datos, 'notes', 1000)
        for i in o.items:
            for a in i.allocations:
                a.released_at = a.released_at or ahora
        bitacora('purchase', o.id, 'UPDATE', {'status': (ESTADOS[anterior], 'Cancelada')},
                 f'{o.order_number} cancelada. Motivo: {motivo.name}'
                 + (f'. {o.cancellation_notes}' if o.cancellation_notes else ''))
        numero_oc = o.order_number
        _recalcular_solicitudes(ids)
        return {'message': f'{numero_oc} cancelada; sus cantidades quedaron libres'}
    return responder(operacion)


