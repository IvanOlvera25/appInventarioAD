"""Auditoría de Ingresos: comprobar lo recibido antes de que entre a existencia.

Regla de este archivo: ninguna respuesta lleva importes, ni siquiera en campos que
la pantalla no use. El costo de la capa sale de la partida en el servidor.
"""
import secrets
from datetime import timedelta

from flask import Blueprint, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import case, func, or_
from sqlalchemy.orm import joinedload, selectinload

from models import FabricRoll, Material, Project, PurchaseRequest, Request, StockMovement, WarehouseLocation, db
from permisos import requiere
from utils import now_mx, today_mx
from . import solicitudes as sc
from .comun import (CERO, D, EPS, Rechazo, bitacora, bloquear, contiene, cuerpo, datos_fp, es_entera,
                    exigir_unidad, f, iso, momento, normalizar, numero, paginar, proyectos_que_coinciden, q4,
                    responder, texto, unidad_canonica)
from .modelos import (Purchase, PurchaseDelivery, PurchaseDeliveryItem, PurchaseDeliveryRoll, PurchaseItem,
                      PurchaseItemRequest)
from .ordenes import aceptado, conciliar_entrega, es_fisica, fps_de, partidas

bp = Blueprint('auditoria', __name__)

ABIERTAS = ('pendiente', 'en_ruta', 'parcial')
UBICACION_TELAS = 'Almacén de Telas'


def por_rollo(item):
    """Tela que se controla en metros y se compra por rollo: se recibe rollo a rollo."""
    return ('tela' in normalizar(item.category) and unidad_canonica(item.warehouse_unit) == 'm'
            and unidad_canonica(item.commercial_unit) == 'rollo')


def misma_unidad(item):
    return unidad_canonica(item.commercial_unit) == unidad_canonica(item.warehouse_unit)


def pendiente(item):
    return max(CERO, D(item.commercial_quantity) - aceptado(item))


# ===== LISTADO =====

def _auditables():
    """Órdenes con algo físico que recibir o ya recibido."""
    fisicas = db.session.query(PurchaseItem.purchase_id).filter(
        PurchaseItem.is_removed.is_(False), PurchaseItem.item_type != 'servicio')
    con_recepcion = db.session.query(PurchaseDelivery.purchase_id)
    return Purchase.query.filter(Purchase.id.in_(fisicas),
                                 or_(Purchase.status.in_(ABIERTAS), Purchase.id.in_(con_recepcion)))


def _pendientes(consulta):
    return consulta.filter(Purchase.status.in_(ABIERTAS), Purchase.audit_status != 'auditada')


def _completadas(consulta):
    return consulta.filter(Purchase.audit_status == 'auditada')


def por_auditar():
    """Para el contador del menú."""
    return _pendientes(_auditables()).count()


def _filtrar(consulta, args):
    if (args.get('proveedor') or '').isdigit():
        consulta = consulta.filter(Purchase.supplier_id == int(args['proveedor']))
    fp = (args.get('fp') or '').strip()
    if fp:
        fps = proyectos_que_coinciden(fp)
        consulta = consulta.filter(Purchase.id.in_(
            db.session.query(PurchaseItem.purchase_id).outerjoin(PurchaseItemRequest).outerjoin(PurchaseRequest)
            .outerjoin(Request, Request.id == PurchaseRequest.request_id)
            .outerjoin(Project, Project.id == Request.project_id)
            .filter(or_(PurchaseItem.fp_code.in_(fps), PurchaseRequest.fp_code.in_(fps), Project.fp_code.in_(fps)))))
    material = (args.get('material') or '').strip()
    if material:
        consulta = consulta.filter(Purchase.id.in_(db.session.query(PurchaseItem.purchase_id).filter(
            PurchaseItem.is_removed.is_(False),
            contiene([PurchaseItem.description, PurchaseItem.material_code], material))))
    q = (args.get('q') or '').strip()
    if q:
        consulta = consulta.filter(contiene([Purchase.order_number, Purchase.supplier_name], q))
    return consulta


@bp.route('/auditoria-ingresos')
@login_required
@requiere('receipts_audit')
def pagina():
    proveedores = (db.session.query(Purchase.supplier_id, Purchase.supplier_name)
                   .filter(Purchase.id.in_(_auditables().with_entities(Purchase.id)))
                   .group_by(Purchase.supplier_id, Purchase.supplier_name).order_by(Purchase.supplier_name).all())
    ubicaciones = [u.name for u in WarehouseLocation.query.filter_by(is_active=True, location_type='almacen')
                   .order_by(WarehouseLocation.sort_order, WarehouseLocation.name).all()]
    if UBICACION_TELAS not in ubicaciones:
        ubicaciones.insert(0, UBICACION_TELAS)
    return render_template('auditoria_ingresos.html', proveedores=proveedores, ubicaciones=ubicaciones,
                           ubicacion_telas=UBICACION_TELAS)


@bp.route('/api/auditoria')
@login_required
@requiere('receipts_audit')
def listar():
    tab = request.args.get('tab', 'pendientes')
    base = _filtrar(_auditables(), request.args)
    consulta = {'pendientes': _pendientes, 'completadas': _completadas}.get(tab, lambda c: c)(base)
    sin_fecha = case((Purchase.expected_date.is_(None), 1), else_=0)
    orden = request.args.get('orden') or ('fecha_desc' if tab == 'completadas' else 'fecha_asc')
    criterios = {
        'fecha_asc': (sin_fecha, Purchase.expected_date.asc(), Purchase.id.asc()),
        'fecha_desc': (sin_fecha, Purchase.expected_date.desc(), Purchase.id.desc()),
        'oc_asc': (Purchase.id.asc(),), 'oc_desc': (Purchase.id.desc(),),
        'proveedor': (Purchase.supplier_name, Purchase.id),
    }
    asignaciones = selectinload(Purchase.items).selectinload(PurchaseItem.allocations)
    ordenes, paginas = paginar(consulta.options(
        asignaciones.joinedload(PurchaseItemRequest.purchase_request)
        .joinedload(PurchaseRequest.request).joinedload(Request.project))
        .order_by(*criterios.get(orden, criterios['fecha_asc'])))
    fps = datos_fp({c for o in ordenes for c in fps_de(o)})
    hoy = today_mx()
    por_recibir = _pendientes(_auditables())
    return {'success': True, 'pagination': paginas,
            'kpis': {'por_recibir': por_recibir.filter(Purchase.status != 'parcial').count(),
                     'parciales': por_recibir.filter(Purchase.status == 'parcial').count(),
                     'atrasadas': por_recibir.filter(Purchase.expected_date < hoy).count(),
                     'auditadas': db.session.query(func.count(func.distinct(PurchaseDelivery.purchase_id)))
                     .filter(PurchaseDelivery.result == 'completa',
                             PurchaseDelivery.audited_at >= now_mx() - timedelta(days=30)).scalar()},
            'tabs': {'pendientes': _pendientes(base).count(), 'todas': base.count(),
                     'completadas': _completadas(base).count()},
            'items': [{
                'id': o.id, 'number': o.order_number, 'supplier': o.supplier_name,
                'fps': [fps.get(c) or {'fp': c} for c in fps_de(o)], 'expected': iso(o.expected_date),
                'late_days': max(0, (hoy - o.expected_date).days) if o.expected_date
                and o.audit_status != 'auditada' and o.status in ABIERTAS else 0,
                'items': len({(i.material_id, i.tool_id, i.description) for i in partidas(o) if es_fisica(i)}),
                'audit_status': o.audit_status, 'can_audit': o.status in ABIERTAS and o.audit_status != 'auditada',
                'status': o.status, 'status_label': sc.ESTADO_ORDEN[o.status],
                'cancelled': o.status == 'cancelada',
            } for o in ordenes]}


# ===== DETALLE Y FORMULARIO =====

def _siguiente_rollo():
    """Consecutivo del día para sugerir ROL-AAAAMMDD-NNN."""
    prefijo = f"ROL-{today_mx():%Y%m%d}-"
    usados = [n for (n,) in db.session.query(FabricRoll.roll_number)
              .filter(FabricRoll.roll_number.like(f'{prefijo}%')).all()]
    numeros = [int(n[len(prefijo):]) for n in usados if n[len(prefijo):].isdigit()]
    return prefijo, max(numeros, default=0) + 1


def _partida(i, fps):
    recibido_almacen = sum((D(d.accepted_warehouse) for d in i.delivery_items), CERO)
    falta = pendiente(i)
    proporcion = D(i.warehouse_quantity) / D(i.commercial_quantity)
    codigos = [i.fp_code] if i.fp_code else list(dict.fromkeys(
        a.purchase_request.project_fp for a in i.allocations if a.released_at is None and a.purchase_request.project_fp))
    fila = {
        'id': i.id, 'type': i.item_type, 'code': i.material_code or '', 'name': i.description,
        'category': i.category or '', 'sku': i.sku or '', 'notes': i.notes or '',
        'commercial_unit': i.commercial_unit, 'warehouse_unit': i.warehouse_unit,
        'ordered_commercial': f(i.commercial_quantity), 'ordered_warehouse': f(i.warehouse_quantity),
        'received_commercial': f(aceptado(i)), 'received_warehouse': f(recibido_almacen),
        'pending_commercial': f(q4(falta)), 'pending_warehouse': f(q4(falta * proporcion)),
        'same_unit': misma_unidad(i), 'commercial_integer': es_entera(i.commercial_unit),
        'warehouse_integer': es_entera(i.warehouse_unit), 'physical_count': i.needs_physical_count,
        'approximate': i.is_approximate, 'by_roll': por_rollo(i), 'fps': [fps.get(c) or {'fp': c} for c in codigos],
    }
    if fila['by_roll']:
        guardados = {r.roll_index: r for r in i.rolls}
        fila['meters_per_roll'] = f(q4(proporcion))
        fila['rolls'] = [{
            'index': n, 'status': r.status if r else '', 'number': (r.roll_number if r else '') or '',
            'length': f(r.length) if r else None, 'location': (r.location if r else '') or '',
            'client': (r.provisioned_by_client if r else '') or '', 'done': bool(r and r.fabric_roll_id),
            'date': momento(r.updated_at) if r else '',
        } for n in range(1, int(i.commercial_quantity) + 1) for r in [guardados.get(n)]]
    return fila


def _orden_auditable(orden_id):
    return _auditables().filter(Purchase.id == orden_id).options(
        joinedload(Purchase.deliveries).joinedload(PurchaseDelivery.auditor)).first()


@bp.route('/api/auditoria/<int:orden_id>')
@login_required
@requiere('receipts_audit')
def detalle(orden_id):
    o = _orden_auditable(orden_id)
    if not o:
        return {'success': False, 'message': 'Esa orden no está disponible para auditoría.'}, 404
    fps = datos_fp(fps_de(o))
    nombres = {i.id: i for i in o.items}
    prefijo, consecutivo = _siguiente_rollo()
    return {'success': True, 'order': {
        'id': o.id, 'number': o.order_number, 'supplier': o.supplier_name, 'expected': iso(o.expected_date),
        'audit_status': o.audit_status, 'can_audit': o.status in ABIERTAS and o.audit_status != 'auditada',
        'fps': [fps.get(c) or {'fp': c} for c in fps_de(o)],
        'items': [_partida(i, fps) for i in partidas(o) if es_fisica(i)],
        'deliveries': [{
            'id': d.id, 'date': momento(d.audited_at), 'user': d.auditor.username if d.auditor else '',
            'result': d.result, 'notes': d.notes or '',
            'items': [{'name': nombres[x.purchase_item_id].description, 'code': nombres[x.purchase_item_id].material_code,
                       'received': f(x.received_commercial), 'rejected': f(x.rejected_commercial),
                       'unit': nombres[x.purchase_item_id].commercial_unit, 'accepted_warehouse': f(x.accepted_warehouse),
                       'warehouse_unit': nombres[x.purchase_item_id].warehouse_unit, 'notes': x.notes or ''}
                      for x in d.items]} for d in o.deliveries]},
        'key': secrets.token_hex(16), 'deliveries_seen': len(o.deliveries),
        'roll_prefix': prefijo, 'roll_next': consecutivo}


# ===== REGISTRO DE LA RECEPCIÓN =====

def _ingresar(orden, item, cantidad, rollo=None):
    """Entrada a existencia. El motor de costos crea la capa con el costo de la partida."""
    ahora = now_mx()
    material = db.session.get(Material, item.material_id)
    fps = {a.purchase_request.project_fp for a in item.allocations if a.released_at is None}
    mov = StockMovement(
        idm=f'{orden.order_number}-{item.id}' + (f'-{rollo.roll_number}' if rollo else ''),
        material_id=material.id, movement_type='entrada', quantity=float(cantidad), rollos=1 if rollo else 0,
        fp_code=item.fp_code or (fps.pop() if len(fps) == 1 else None), fecha=ahora.date(), hora=ahora.time(),
        personal=current_user.username, area='Almacén', unit_cost=float(item.warehouse_unit_cost),
        reference_type='compra', reference_id=orden.id, fabric_roll_id=rollo.id if rollo else None,
        user_id=current_user.id, created_at=ahora,
        notes=f'Auditoría de Ingresos de {orden.order_number}' + (f', rollo {rollo.roll_number}' if rollo else ''))
    mov.idm = mov.idm[:50]
    mov.purchase_item_id = item.id   # lo lee el motor de costos para ligar la capa
    material.current_stock = (material.current_stock or 0) + float(cantidad)
    material.last_movement = ahora
    db.session.add(mov)
    db.session.flush()
    return mov


def _repartir(item, cantidad):
    """Lo recibido cubre primero las solicitudes con fecha más próxima."""
    reparto, resto = [], cantidad
    vivas = [a for a in item.allocations if a.released_at is None]
    vivas.sort(key=lambda a: (a.schedule.delivery_date is None, a.schedule.delivery_date or today_mx(), a.id))
    for a in vivas:
        toma = min(resto, D(a.quantity_allocated) - D(a.quantity_received))
        if toma > 0:
            reparto.append((a, toma))
            resto -= toma
    return reparto


def _recibir_rollos(orden, item, capturados, recepcion):
    """Registra el estado de cada rollo. Devuelve (rollos nuevos, metros nuevos)."""
    guardados = {r.roll_index: r for r in item.rolls}
    por_indice = {int(r.get('index') or 0): r for r in capturados}
    llegaron, metros = 0, CERO
    for n in range(1, int(item.commercial_quantity) + 1):
        previo = guardados.get(n)
        if previo and previo.fabric_roll_id:
            continue   # ya ingresó en una recepción anterior
        r = por_indice.get(n)
        estado = (r or {}).get('status')
        if estado not in ('llego', 'no_llego', 'pendiente'):
            raise Rechazo(f'Indica qué pasó con el rollo {n} de {item.description}.')
        fila = previo or PurchaseDeliveryRoll(purchase_item_id=item.id, roll_index=n)
        fila.status, fila.purchase_delivery_id, fila.updated_at = estado, recepcion.id, now_mx()
        if estado == 'llego':
            etiqueta = f'el rollo {n} de {item.description}'
            numero_rollo = texto(r, 'number', 50, f'Falta el número de {etiqueta}.')
            largo = q4(numero(r.get('length'), f'La longitud de {etiqueta}'))
            if FabricRoll.query.filter_by(roll_number=numero_rollo).first():
                raise Rechazo(f'El número de rollo {numero_rollo} ya existe.')
            material = db.session.get(Material, item.material_id)
            fila.roll_number, fila.length = numero_rollo, largo
            fila.location = texto(r, 'location', 100) or UBICACION_TELAS
            fila.provisioned_by_client = texto(r, 'client', 200)
            rollo = FabricRoll(material_id=item.material_id, roll_number=numero_rollo, total_length=float(largo),
                               remaining_length=float(largo), width=material.fabric_width, status='disponible',
                               location=fila.location, provisioned_by_client=fila.provisioned_by_client,
                               created_at=now_mx(), created_by=current_user.id)
            db.session.add(rollo)
            db.session.flush()
            fila.fabric_roll_id = rollo.id
            _ingresar(orden, item, largo, rollo)
            llegaron += 1
            metros += largo
        db.session.add(fila)
        db.session.flush()
    return D(llegaron), metros


@bp.route('/api/auditoria/<int:orden_id>', methods=['POST'])
@login_required
@requiere('receipts_audit')
def registrar(orden_id):
    def operacion():
        datos = cuerpo()
        clave = texto(datos, 'key', 64, 'Vuelve a abrir la auditoría.')
        bloquear(Purchase, orden_id, 'La orden ya no existe.')
        previa = PurchaseDelivery.query.filter_by(idempotency_key=clave).first()
        if previa:   # el mismo formulario enviado dos veces
            return {'message': 'Esta recepción ya estaba registrada', 'result': previa.result}
        orden = db.session.get(Purchase, orden_id)
        if orden.status not in ABIERTAS or orden.audit_status == 'auditada':
            raise Rechazo('Esta orden ya no admite recepciones.')
        if int(datos.get('deliveries_seen') or 0) != len(orden.deliveries):
            raise Rechazo('Otra persona registró una recepción de esta orden. Vuelve a abrirla para ver lo pendiente.', 409)

        capturado = {int(i.get('id') or 0): i for i in datos.get('items') or []}
        recepcion = PurchaseDelivery(purchase_id=orden.id, idempotency_key=clave, result='parcial',
                                     notes=texto(datos, 'notes', 3000), audited_by=current_user.id, audited_at=now_mx())
        db.session.add(recepcion)
        db.session.flush()
        asignaciones, hubo, herramientas = [], False, False
        for item in [i for i in partidas(orden) if es_fisica(i)]:
            falta = q4(pendiente(item))
            if falta <= EPS:
                continue
            d = capturado.get(item.id)
            if d is None:
                raise Rechazo(f'Falta revisar {item.description}.')
            esperado_almacen = q4(falta * D(item.warehouse_quantity) / D(item.commercial_quantity))
            rechazado, mov = CERO, None
            if por_rollo(item):
                recibido, almacen = _recibir_rollos(orden, item, d.get('rolls') or [], recepcion)
            else:
                nombre = item.description
                recibido = falta if d.get('complete') else exigir_unidad(
                    numero(d.get('received'), f'La cantidad recibida de {nombre}', permitir_cero=True),
                    item.commercial_unit, f'La cantidad recibida de {nombre}')
                if recibido > falta + EPS:
                    raise Rechazo(f'Se capturaron {recibido.normalize():f} {item.commercial_unit} de {nombre}, pero solo '
                                  f'faltan {falta.normalize():f}. Si llegó de más, Compras debe ajustar la orden.')
                rechazado = exigir_unidad(numero(d.get('rejected'), f'Lo rechazado de {nombre}', permitir_cero=True,
                                                 omision=0), item.commercial_unit, f'Lo rechazado de {nombre}')
                if rechazado > recibido:
                    raise Rechazo(f'No se puede rechazar más de lo que llegó de {nombre}.')
                bueno = recibido - rechazado
                almacen = bueno
                if bueno > 0 and not misma_unidad(item):
                    almacen = exigir_unidad(
                        numero(d.get('warehouse'), f'La cantidad de almacén de {nombre}'), item.warehouse_unit,
                        f'La cantidad de almacén de {nombre}')
                if almacen > 0 and item.material_id:
                    mov = _ingresar(orden, item, almacen)
                elif almacen > 0:
                    herramientas = True
            fila = PurchaseDeliveryItem(
                purchase_delivery_id=recepcion.id, purchase_item_id=item.id, expected_commercial=falta,
                received_commercial=recibido, rejected_commercial=rechazado, expected_warehouse=esperado_almacen,
                accepted_warehouse=almacen, notes=texto(d, 'notes', 1000),
                stock_movement_id=mov.id if mov else None)
            db.session.add(fila)
            asignaciones += _repartir(item, almacen)
            hubo = hubo or recibido > 0
        db.session.flush()
        db.session.expire_all()
        orden = db.session.get(Purchase, orden_id)
        conciliar_entrega(orden)
        recepcion.result = 'completa' if orden.audit_status == 'auditada' else 'parcial'
        db.session.flush()
        sc.registrar_recibido(asignaciones)
        # Las solicitudes sin material nuevo también cambian si la orden quedó cerrada.
        for sol in {a.purchase_request for i in partidas(orden) for a in i.allocations}:
            sc.recalcular(sol)
        bitacora('purchase', orden.id, 'UPDATE', notas=f'{orden.order_number}: recepción {recepcion.result} '
                 f'registrada por Auditoría de Ingresos' + ('' if hubo else ' (no llegó nada)'))
        mensaje = (f'{orden.order_number} auditada' if recepcion.result == 'completa'
                   else f'{orden.order_number} queda en Entrega parcial')
        if herramientas:
            mensaje += '. Da de alta las herramientas recibidas en la página Herramientas'
        return {'message': mensaje, 'result': recepcion.result}
    return responder(operacion)
