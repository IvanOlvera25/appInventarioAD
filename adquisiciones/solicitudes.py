"""Solicitudes de Compra: una por artículo o servicio, repartida por fechas.

Lo comprometido nunca se guarda como un número aparte: se calcula siempre de
las asignaciones a órdenes (purchase_item_request).
"""
from datetime import timedelta

from flask import Blueprint, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import case, func, or_
from sqlalchemy.orm import joinedload, selectinload

from models import Material, Project, PurchaseRequest, Request, RequestItem, Tool, db
from permisos import has_perm, requiere
from utils import now_mx, today_mx
from . import notificaciones as avisos
from .comun import (CERO, D, EPS, Rechazo, bitacora, bloquear, contiene, cuerpo, datos_fp, es_entera,
                    es_lider_del_proyecto, excel, exigir_unidad, f, fecha, folio, folio_provisional,
                    historial, iso, momento, nombres_de_usuario, normalizar, numero, paginar,
                    proyectos_que_coinciden, q4, responder, texto, validar_fp)
from .modelos import (CancellationReason, PurchaseItem, PurchaseItemRequest,
                      PurchaseRequestSchedule, Supplier)

bp = Blueprint('solicitudes', __name__)

TIPOS = {'material': 'Material', 'consumible': 'Consumible', 'herramienta': 'Herramienta', 'servicio': 'Servicio'}
CERRADAS = ('entregada', 'cancelada')
ESTADO_ORDEN = {'cotizacion': 'Cotización', 'pendiente': 'Pendiente de entrega', 'en_ruta': 'En ruta',
                'parcial': 'Entrega parcial', 'entregada': 'Entregada', 'cancelada': 'Cancelada'}


# ===== SALDOS =====

def _activa(asignacion):
    return asignacion.released_at is None and asignacion.item.purchase.status not in CERRADAS


def consumido(asignacion):
    """Lo que una asignación le quita a la solicitud: lo apartado mientras la
    orden vive; ya entregada o cancelada, solo lo que de verdad llegó. Así lo que
    faltó queda libre para otra orden."""
    recibido = D(asignacion.quantity_received)
    return max(D(asignacion.quantity_allocated), recibido) if _activa(asignacion) else recibido


def comprometido(fecha_programada, excepto_orden=None):
    return sum((consumido(a) for a in fecha_programada.allocations
                if excepto_orden is None or a.item.purchase_id != excepto_orden), CERO)


def libre(fecha_programada, excepto_orden=None):
    if fecha_programada.status != 'activa':
        return CERO
    return max(CERO, q4(D(fecha_programada.quantity) - comprometido(fecha_programada, excepto_orden)))


def fechas_activas(sol):
    return sorted((s for s in sol.schedules if s.status == 'activa'),
                  key=lambda s: (s.delivery_date is None, s.delivery_date or today_mx(), s.id))


def _recibido(sol):
    return sum((D(a.quantity_received) for s in sol.schedules for a in s.allocations), CERO)


def con_asignaciones(consulta):
    """Carga lo necesario para calcular saldos sin una consulta por renglón."""
    return consulta.options(
        joinedload(PurchaseRequest.material), joinedload(PurchaseRequest.tool),
        joinedload(PurchaseRequest.request).joinedload(Request.project),
        selectinload(PurchaseRequest.schedules)
        .selectinload(PurchaseRequestSchedule.allocations)
        .joinedload(PurchaseItemRequest.item).joinedload(PurchaseItem.purchase))


def recalcular(sol):
    """Estado y fecha más próxima de una solicitud a partir de sus asignaciones."""
    if sol.status == 'cancelada':
        return
    fechas = fechas_activas(sol)
    total = sum((D(s.quantity) for s in fechas), CERO)
    asignaciones = [a for s in sol.schedules for a in s.allocations]
    recibido = _recibido(sol)
    if total > 0 and recibido >= total - EPS:
        sol.status = 'entregada'
    elif recibido > EPS:
        sol.status = 'parcial'
    elif any(_activa(a) for a in asignaciones):
        sol.status = 'en_orden'
    else:
        sol.status = 'pendiente'
    pendientes = [s.delivery_date for s in fechas if s.delivery_date
                  and sum((D(a.quantity_received) for a in s.allocations), CERO) < D(s.quantity) - EPS]
    sol.deadline = min(pendientes) if pendientes else next((s.delivery_date for s in fechas if s.delivery_date), None)
    espejo_en_requisicion(sol)


def espejo_en_requisicion(sol):
    """sp_resumen_fp lee request_item.quantity_to_purchase: se mantiene igual a lo
    que falta por recibir. La fuente de verdad es la solicitud."""
    if not sol.request_item_id:
        return
    partida = sol.item or db.session.get(RequestItem, sol.request_item_id)
    partida.quantity_to_purchase = por_recibir(partida)


def por_recibir(partida):
    """Lo que una partida de requisición todavía espera de Compras."""
    return float(q4(sum((max(CERO, D(sol.quantity) - _recibido(sol)) for sol in partida.purchases
                         if sol.status not in CERRADAS), CERO)))


# ===== ALTA, CAMBIO Y CANCELACIÓN =====

def crear(*, cantidad, unidad, descripcion, tipo, usuario_id, fecha_requerida=None, **campos):
    ahora = now_mx()
    sol = PurchaseRequest(request_number=folio_provisional(), quantity=float(q4(cantidad)), unit=unidad,
                          description=descripcion[:255], item_type=tipo, requested_by=usuario_id,
                          status='pendiente', deadline=fecha_requerida, created_at=ahora, **campos)
    sol.schedules = [PurchaseRequestSchedule(delivery_date=fecha_requerida, quantity=q4(cantidad),
                                             created_by=usuario_id, created_at=ahora)]
    db.session.add(sol)
    db.session.flush()
    folio(sol, 'request_number', 'SC', sol)
    return sol


def _motivo_automatico(nombre):
    motivo = CancellationReason.query.filter_by(name=nombre, scope='solicitud').first()
    return motivo.id if motivo else None


def cancelar(sol, usuario, motivo_id=None, notas=None):
    """Cancela una solicitud sin borrar nada. Falla si tiene cantidad en una orden viva."""
    if any(_activa(a) for s in sol.schedules for a in s.allocations):
        raise Rechazo(f'{sol.request_number} tiene cantidad en una orden de compra activa. '
                      'Cancela o edita la orden primero.')
    anterior, ahora = sol.status, now_mx()
    sol.status = 'cancelada'
    sol.cancelled_by, sol.cancelled_at = usuario.id, ahora
    sol.cancellation_reason_id, sol.cancellation_notes = motivo_id, notas
    espejo_en_requisicion(sol)
    motivo = db.session.get(CancellationReason, motivo_id) if motivo_id else None
    bitacora('purchase_request', sol.id, 'UPDATE', {'status': (anterior, 'cancelada')},
             f"{sol.request_number} cancelada. Motivo: {motivo.name if motivo else 'sin especificar'}"
             + (f'. {notas}' if notas else ''))
    avisos.avisar(avisos.usuarios_con('purchase_requests_manage'), 'solicitud_cancelada',
                  f'Solicitud {sol.request_number} cancelada',
                  f"{usuario.username} canceló {sol.quantity:g} {sol.unit or ''} de {sol.description}."
                  f" Motivo: {motivo.name if motivo else 'sin especificar'}.",
                  url=f'/solicitudes-compra?tab=cancelada&q={sol.request_number}', severidad='warning',
                  contexto=('purchase_request', sol.id), excepto=usuario.id)


def ajustar_cantidad(sol, nueva, usuario, fecha_requerida=None):
    """Cambia la cantidad de una solicitud respetando lo que ya está en órdenes."""
    nueva = q4(nueva)
    fechas = fechas_activas(sol)
    apartado = sum((comprometido(s) for s in fechas), CERO)
    if nueva < apartado - EPS:
        raise Rechazo(f'{sol.request_number} ya tiene {apartado.normalize():f} {sol.unit or ""} en órdenes de compra; '
                      'no se puede reducir por debajo de esa cantidad.')
    anterior = q4(sol.quantity)
    if fecha_requerida and len(fechas) == 1 and fechas[0].delivery_date != fecha_requerida:
        fechas[0].delivery_date = fecha_requerida
        fechas[0].updated_by, fechas[0].updated_at = usuario.id, now_mx()
    diferencia = nueva - anterior
    if diferencia > 0:
        if fechas:
            fechas[-1].quantity = D(fechas[-1].quantity) + diferencia
        else:
            db.session.add(PurchaseRequestSchedule(purchase_request=sol, delivery_date=fecha_requerida,
                                                   quantity=nueva, created_by=usuario.id))
    for s in reversed(fechas):   # las reducciones salen de lo libre, empezando por la fecha más lejana
        if diferencia >= 0:
            break
        quita = min(-diferencia, libre(s))
        s.quantity = D(s.quantity) - quita
        if D(s.quantity) <= 0:
            s.status, s.cancelled_by, s.cancelled_at = 'cancelada', usuario.id, now_mx()
        s.updated_by, s.updated_at = usuario.id, now_mx()
        diferencia += quita
    sol.quantity, sol.updated_by = float(nueva), usuario.id
    if anterior != nueva:
        bitacora('purchase_request', sol.id, 'UPDATE', {'quantity': (f'{anterior.normalize():f}', f'{nueva.normalize():f}')},
                 f'{sol.request_number}: cantidad ajustada')
    db.session.flush()
    recalcular(sol)


def solicitud_viva(partida):
    """La solicitud abierta de una partida de requisición (a lo más una)."""
    vivas = _tomar(PurchaseRequest.query.filter_by(request_item_id=partida.id)) if partida.id else []
    return max((c for c in vivas if c.status not in CERRADAS), key=lambda c: c.id, default=None)


def _tomar(consulta):
    """Bloquea las solicitudes y las vuelve a leer, por si Compras las acaba de poner en una orden."""
    ids = [i for (i,) in consulta.with_entities(PurchaseRequest.id).order_by(PurchaseRequest.id)
           .with_for_update().all()]
    return (con_asignaciones(PurchaseRequest.query).filter(PurchaseRequest.id.in_(ids))
            .populate_existing().all()) if ids else []


def sincronizar_con_partida(partida, cantidad, fecha_requerida=None, usuario=None, motivo='Se cubrió con existencias'):
    """Deja la solicitud de una partida de requisición en `cantidad`.

    Crea, ajusta o cancela según haga falta; nunca borra. Devuelve la solicitud o None.
    """
    cantidad = q4(cantidad)
    sol = solicitud_viva(partida)
    if cantidad <= 0:
        partida.quantity_to_purchase = 0
        if sol and _recibido(sol) > 0:
            ajustar_cantidad(sol, _recibido(sol), usuario)   # queda en lo que sí llegó
        elif sol:
            cancelar(sol, usuario, _motivo_automatico(motivo))
        return None
    if sol:
        recibido = _recibido(sol)
        ajustar_cantidad(sol, cantidad + recibido, usuario, fecha_requerida)
        return sol
    material = partida.material
    sol = crear(cantidad=cantidad, unidad=(material.unit if material else partida.new_material_unit) or '',
                descripcion=(material.name if material else partida.new_material_name) or 'Material',
                tipo='consumible' if material and material.is_consumible else 'material',
                usuario_id=usuario.id if usuario else partida.request.user_id,
                fecha_requerida=fecha_requerida or partida.request.acquisition_deadline,
                material_id=partida.material_id, request_id=partida.request_id, request_item_id=partida.id,
                notes=None)
    partida.quantity_to_purchase = float(cantidad)
    bitacora('purchase_request', sol.id, 'CREATE',
             notas=f'{sol.request_number} generada por el análisis de existencias de {partida.request.request_number}')
    return sol


def soltar_requisicion(req, usuario):
    """Al cancelar una requisición se cancelan sus solicitudes. Lo que ya está en una
    orden sigue su curso, y se avisa a Compras para que decida qué hacer con él."""
    motivo = _motivo_automatico('Requisición cancelada')
    for sol in _tomar(PurchaseRequest.query.filter_by(request_id=req.id)):
        if sol.status in CERRADAS:
            continue
        apartado = sum((comprometido(s) for s in fechas_activas(sol)), CERO)
        if apartado <= EPS:
            cancelar(sol, usuario, motivo)
            continue
        ajustar_cantidad(sol, apartado, usuario)
        ordenes = {a.item.purchase.order_number for s in sol.schedules for a in s.allocations if _activa(a)}
        if ordenes:
            avisos.avisar(avisos.usuarios_con('orders_manage'), 'requisicion_cancelada',
                          f'Se canceló {req.request_number} con material en orden',
                          f"{apartado.normalize():f} {sol.unit or ''} de {sol.description} siguen en "
                          f"{', '.join(sorted(ordenes))}. Decide si la orden se modifica o se cancela.",
                          url=f'/ordenes-compra?q={sorted(ordenes)[0]}', severidad='warning',
                          contexto=('request', req.id), excepto=usuario.id)


def mover_fecha(sol, anterior, nueva, usuario):
    """Lleva a la solicitud el cambio de fecha límite de su requisición.

    Solo cambia fechas libres que seguían la de la requisición; las propias y las
    que ya están en una orden se respetan.
    """
    if sol.status in CERRADAS:
        return
    fechas = fechas_activas(sol)
    if any(s.delivery_date == nueva for s in fechas):
        return
    for s in fechas:
        if s.delivery_date in (None, anterior) and comprometido(s) <= EPS:
            s.delivery_date, s.updated_by, s.updated_at = nueva, usuario.id, now_mx()
            break
    recalcular(sol)


def registrar_recibido(asignaciones):
    """Lleva lo recibido en almacén a la solicitud y a la requisición de origen."""
    from flask import current_app
    vistas = {}
    for asignacion, cantidad in asignaciones:
        asignacion.quantity_received = D(asignacion.quantity_received) + cantidad
        sol = asignacion.purchase_request
        vistas.setdefault(sol.id, [sol, CERO])[1] += cantidad
    requisiciones = {}
    for sol, cantidad in vistas.values():
        recalcular(sol)
        partida = sol.item
        if partida and partida.item_status == 'pendiente_compra':
            surtido = min(D(partida.quantity_requested), D(partida.quantity_supplied) + cantidad)
            partida.quantity_supplied = float(q4(surtido))
            if surtido >= D(partida.quantity_requested) - EPS:
                partida.item_status = 'abastecido'
                avisos.avisar([partida.request.user_id], 'material_abastecido',
                              f'{sol.description} ya llegó',
                              f'El material de {partida.request.request_number} quedó abastecido con la compra.',
                              url=f'/requests/{partida.request_id}/edit', severidad='success',
                              contexto=('request', partida.request_id))
            requisiciones[partida.request_id] = partida.request
    for req in requisiciones.values():
        current_app.extensions['ad17']['recalcular_requisicion'](req)


# ===== PERMISOS POR SOLICITUD =====

def puede_gestionar(sol, usuario):
    """Dividir o cancelar: Compras y Admin siempre; los demás, solo las que
    pidieron directo, las de sus requisiciones o las de proyectos que lideran."""
    if has_perm(usuario, 'purchase_requests_manage'):
        return True
    if not has_perm(usuario, 'purchase_requests_create'):
        return False
    if sol.request_id is None and sol.requested_by == usuario.id:
        return True
    if sol.request and sol.request.user_id == usuario.id:
        return True
    proyecto = sol.request.project if sol.request else (
        Project.query.filter_by(fp_code=sol.fp_code).first() if sol.fp_code else None)
    return bool(proyecto) and es_lider_del_proyecto(usuario, proyecto)


def _para_modificar(sol_id):
    bloquear(PurchaseRequest, sol_id, 'La solicitud ya no existe.')
    return con_asignaciones(PurchaseRequest.query).filter(PurchaseRequest.id == sol_id).one()


def _exigir_gestion(sol):
    if not puede_gestionar(sol, current_user):
        raise Rechazo('Solo puedes modificar solicitudes que pediste tú, que salieron de tus requisiciones '
                      'o de proyectos que lideras.', 403)


# ===== LISTADO =====

def _folio_fecha(sol, fechas, s):
    return f'{sol.request_number}-{fechas.index(s) + 1}' if len(fechas) > 1 else sol.request_number


def visibles(consulta):
    """El Jefe de Área ve solo lo que pidió su área, igual que en el resto de la app."""
    if not current_user.is_area_chief:
        return consulta
    area = (current_user.scoped_area or '').lower()
    return consulta.filter(PurchaseRequest.request.has(func.lower(func.trim(Request.area)) == area) if area
                           else PurchaseRequest.id == 0)


def _filtrar(consulta, args, con_estado=True):
    consulta = visibles(consulta)
    q = (args.get('q') or '').strip()
    if q:
        fps = proyectos_que_coinciden(q)
        consulta = consulta.filter(or_(
            contiene([PurchaseRequest.request_number, PurchaseRequest.description, PurchaseRequest.supplier,
                      PurchaseRequest.notes], q),
            PurchaseRequest.material.has(contiene([Material.code, Material.name], q)),
            PurchaseRequest.request.has(or_(contiene([Request.request_number], q),
                                            Request.project.has(Project.fp_code.in_(fps)))),
            PurchaseRequest.fp_code.in_(fps)))
    if args.get('tipo') in TIPOS:
        consulta = consulta.filter(PurchaseRequest.item_type == args['tipo'])
    if args.get('origen') == 'requisicion':
        consulta = consulta.filter(PurchaseRequest.request_id.isnot(None))
    elif args.get('origen') == 'directa':
        consulta = consulta.filter(PurchaseRequest.request_id.is_(None))
    if con_estado and args.get('estado') in ('pendiente', 'en_orden', 'parcial'):
        consulta = consulta.filter(PurchaseRequest.status == args['estado'])
    return consulta


def _pestana(consulta, tab):
    if tab in CERRADAS:
        return consulta.filter(PurchaseRequest.status == tab)
    return consulta.filter(PurchaseRequest.status.notin_(CERRADAS))


def _filas(solicitudes):
    ve_importes = has_perm(current_user, 'view_costs')
    fps = datos_fp({s.project_fp for s in solicitudes})
    usuarios = nombres_de_usuario([s.requested_by for s in solicitudes] + [s.cancelled_by for s in solicitudes])
    motivos = {m.id: m.name for m in CancellationReason.query.all()}
    hoy = today_mx()
    filas = []
    for sol in solicitudes:
        fechas = fechas_activas(sol)
        gestiona = sol.status not in CERRADAS and puede_gestionar(sol, current_user)
        lineas = []
        for s in fechas:
            asignaciones = [a for a in s.allocations if _activa(a) or D(a.quantity_received) > 0]
            saldo = libre(s) if sol.status not in CERRADAS else CERO
            recibido = sum((D(a.quantity_received) for a in s.allocations), CERO)
            lineas.append({
                'id': s.id, 'folio': _folio_fecha(sol, fechas, s), 'date': iso(s.delivery_date),
                'days': (s.delivery_date - hoy).days if s.delivery_date else None,
                'quantity': f(s.quantity), 'free': f(saldo), 'received': f(recibido), 'notes': s.notes or '',
                'locked': bool(asignaciones),
                'orders': [{'id': a.item.purchase_id, 'number': a.item.purchase.order_number,
                            'quantity': f(a.quantity_allocated), 'status': a.item.purchase.status,
                            'label': ESTADO_ORDEN[a.item.purchase.status]} for a in asignaciones],
            })
        fila = {
            'id': sol.id, 'folio': sol.request_number, 'description': sol.description or '',
            'code': sol.material.code if sol.material else (sol.tool.code if sol.tool else ''),
            'category': (sol.material.category if sol.material else (sol.tool.tool_type if sol.tool else '')) or '',
            'type': sol.item_type or 'material', 'type_label': TIPOS.get(sol.item_type, 'Material'),
            'quantity': sol.quantity, 'unit': sol.unit or '', 'integer': es_entera(sol.unit),
            'fp': fps.get(sol.project_fp) or ({'fp': sol.project_fp} if sol.project_fp else None),
            'request_id': sol.request_id, 'request_number': sol.request.request_number if sol.request else None,
            'supplier': sol.supplier or '', 'notes': sol.notes or '', 'status': sol.status,
            'status_label': sol.status_label, 'requested_by': usuarios.get(sol.requested_by, ''),
            'created_at': momento(sol.created_at), 'lines': lineas, 'can_manage': gestiona,
            'cancelled': {'by': usuarios.get(sol.cancelled_by, ''), 'at': momento(sol.cancelled_at),
                          'reason': motivos.get(sol.cancellation_reason_id, ''),
                          'notes': sol.cancellation_notes or ''} if sol.status == 'cancelada' else None,
        }
        if ve_importes and sol.purchase_cost:
            fila['amount'] = sol.purchase_cost
        filas.append(fila)
    return filas


def _orden(consulta, sentido):
    sin_fecha = case((PurchaseRequest.deadline.is_(None), 1), else_=0)
    campo = PurchaseRequest.deadline.desc() if sentido == 'desc' else PurchaseRequest.deadline.asc()
    return consulta.order_by(sin_fecha, campo, PurchaseRequest.id.desc())


def abiertas():
    """Para el contador del menú."""
    return visibles(PurchaseRequest.query).filter(PurchaseRequest.status.notin_(CERRADAS)).count()


@bp.route('/solicitudes-compra')
@login_required
@requiere('purchase_requests_view')
def pagina():
    return render_template('solicitudes_compra.html', tipos=TIPOS,
                           motivos=CancellationReason.query.filter_by(scope='solicitud', is_active=True).all())


@bp.route('/api/solicitudes')
@login_required
@requiere('purchase_requests_view')
def listar():
    base = _filtrar(PurchaseRequest.query, request.args)
    solicitudes, paginas = paginar(_orden(
        con_asignaciones(_pestana(base, request.args.get('tab', 'activa'))), request.args.get('orden')))

    conteo = dict(_filtrar(db.session.query(PurchaseRequest.status, func.count(PurchaseRequest.id)), request.args)
                  .group_by(PurchaseRequest.status).all())
    limite = today_mx() + timedelta(days=7)
    recibido = (db.session.query(func.coalesce(func.sum(PurchaseItemRequest.quantity_received), 0))
                .filter(PurchaseItemRequest.schedule_id == PurchaseRequestSchedule.id).scalar_subquery())
    vencen = (visibles(db.session.query(func.count(PurchaseRequestSchedule.id)).join(PurchaseRequest))
              .filter(PurchaseRequest.status.notin_(CERRADAS), PurchaseRequestSchedule.status == 'activa',
                      PurchaseRequestSchedule.delivery_date <= limite,
                      recibido < PurchaseRequestSchedule.quantity).scalar())
    global_ = dict(visibles(db.session.query(PurchaseRequest.status, func.count(PurchaseRequest.id)))
                   .group_by(PurchaseRequest.status).all())
    return {'success': True, 'items': _filas(solicitudes), 'pagination': paginas,
            'tabs': {'activa': sum(n for e, n in conteo.items() if e not in CERRADAS),
                     'cancelada': conteo.get('cancelada', 0), 'entregada': conteo.get('entregada', 0)},
            'kpis': {'sin_orden': global_.get('pendiente', 0), 'en_orden': global_.get('en_orden', 0),
                     'parcial': global_.get('parcial', 0), 'vencen': vencen}}


@bp.route('/api/solicitudes/exportar')
@login_required
@requiere('purchase_requests_view')
def exportar():
    consulta = _orden(con_asignaciones(_pestana(_filtrar(PurchaseRequest.query, request.args),
                                                request.args.get('tab', 'activa'))), request.args.get('orden'))
    filas = []
    for s in _filas(consulta.all()):
        fp = s['fp'] or {}
        for linea in s['lines'] or [{'folio': s['folio'], 'quantity': s['quantity'], 'date': None, 'orders': []}]:
            filas.append({
                'Folio': linea['folio'], 'Código': s['code'], 'Artículo / servicio': s['description'],
                'Tipo': s['type_label'], 'Cantidad': linea['quantity'], 'Unidad': s['unit'],
                'Fecha requerida': linea['date'] or '', 'FP': fp.get('fp', ''), 'Cliente': fp.get('client', ''),
                'Proyecto': fp.get('project', ''), 'Origen': s['request_number'] or 'Solicitud directa',
                'Estado': s['status_label'],
                'Órdenes': ', '.join(f"{o['number']} ({o['quantity']:g})" for o in linea['orders']),
                'Solicitó': s['requested_by'], 'Notas': s['notes']})
    return excel(filas, 'solicitudes_compra', 'Solicitudes')


@bp.route('/api/solicitudes/<int:sol_id>')
@login_required
@requiere('purchase_requests_view')
def detalle(sol_id):
    sol = con_asignaciones(visibles(PurchaseRequest.query)).filter(PurchaseRequest.id == sol_id).first_or_404()
    return {'success': True, 'item': _filas([sol])[0], 'history': historial('purchase_request', sol.id)}


# ===== SOLICITUD DIRECTA =====

@bp.route('/api/solicitudes/catalogo')
@login_required
@requiere('purchase_requests_view', 'quotes_view')
def catalogo():
    """Materiales, herramientas o proveedores para los buscadores. Sin importes."""
    q, tipo = (request.args.get('q') or '').strip(), request.args.get('tipo', 'material')
    if tipo == 'proveedor':
        consulta = Supplier.query.filter(Supplier.is_active.is_(True))
        if q:
            consulta = consulta.filter(contiene([Supplier.name, Supplier.normalized_name], q))
        return {'success': True, 'items': [{'id': s.id, 'name': s.name, 'temporary': s.is_temporary}
                                           for s in consulta.order_by(Supplier.name).limit(20).all()]}
    if tipo == 'herramienta':
        consulta = Tool.query.filter(Tool.is_active.is_(True))
        if q:
            consulta = consulta.filter(contiene([Tool.code, Tool.name, Tool.brand, Tool.model], q))
        return {'success': True, 'items': [
            {'id': t.id, 'code': t.code, 'name': t.name, 'unit': 'pza', 'category': t.tool_type or '', 'integer': True}
            for t in consulta.order_by(Tool.name).limit(30).all()]}
    consulta = Material.query.filter(Material.is_active.is_(True))
    if q:
        consulta = consulta.filter(contiene([Material.code, Material.name], q))
    return {'success': True, 'items': [
        {'id': m.id, 'code': m.code, 'name': m.name, 'unit': m.unit, 'category': m.category or '',
         'integer': es_entera(m.unit), 'stock': m.current_stock or 0}
        for m in consulta.order_by((Material.code == q).desc(), Material.name).limit(30).all()]}


def proveedor_por_nombre(nombre, usuario):
    """Busca el proveedor o lo registra solo con su nombre, como provisional."""
    clave = normalizar(nombre)
    if not clave:
        raise Rechazo('Escribe el nombre del proveedor.')
    existente = Supplier.query.filter_by(normalized_name=clave).first()
    if existente:
        return existente
    proveedor = Supplier(name=nombre.strip()[:200], normalized_name=clave[:200], is_temporary=True,
                         created_by=usuario.id)
    db.session.add(proveedor)
    db.session.flush()
    bitacora('supplier', proveedor.id, 'CREATE', notas=f'Nombre provisional "{proveedor.name}" desde Solicitudes de Compra')
    avisos.avisar(avisos.usuarios_con('suppliers_manage'), 'proveedor_provisional',
                  f'Proveedor por completar: {proveedor.name}',
                  f'{usuario.username} registró este nombre desde una solicitud. Falta confirmar sus datos.',
                  url=f'/proveedores?abrir={proveedor.id}', contexto=('supplier', proveedor.id), excepto=usuario.id)
    return proveedor


@bp.route('/api/solicitudes', methods=['POST'])
@login_required
@requiere('purchase_requests_create')
def crear_directa():
    def operacion():
        datos, extra = cuerpo(), {}
        tipo = datos.get('type')
        requerida = fecha(datos, 'date', 'La fecha requerida')
        if requerida and requerida < today_mx():
            raise Rechazo('La fecha requerida ya pasó.')
        if tipo == 'servicio':
            cantidad, unidad = D(1), 'serv.'
            descripcion = texto(datos, 'description', requerido='Describe el servicio que necesitas.')
            nombre = texto(datos, 'supplier', 200, 'Elige o escribe el proveedor.')
            proveedor = proveedor_por_nombre(nombre, current_user)
            extra.update(supplier_id=proveedor.id, supplier=proveedor.name, fp_code=validar_fp(datos))
            if datos.get('amount'):
                extra['purchase_cost'] = float(numero(datos['amount'], 'El importe'))
        elif tipo == 'herramienta':
            herramienta = db.session.get(Tool, int(datos.get('item_id') or 0))
            if not herramienta:
                raise Rechazo('Elige la herramienta de la lista.')
            unidad, descripcion = 'pza', herramienta.name
            cantidad = exigir_unidad(numero(datos.get('quantity'), 'La cantidad'), unidad)
            extra['tool_id'] = herramienta.id
        elif tipo == 'material':
            material = db.session.get(Material, int(datos.get('item_id') or 0))
            if not material or not material.is_active:
                raise Rechazo('Elige el material de la lista.')
            unidad, descripcion = material.unit, material.name
            cantidad = exigir_unidad(numero(datos.get('quantity'), 'La cantidad'), unidad)
            extra.update(material_id=material.id, fp_code=validar_fp(datos))
            tipo = 'consumible' if material.is_consumible else 'material'
        else:
            raise Rechazo('Elige qué vas a solicitar: material, herramienta o servicio.')
        sol = crear(cantidad=cantidad, unidad=unidad, descripcion=descripcion, tipo=tipo,
                    usuario_id=current_user.id, fecha_requerida=requerida, notes=texto(datos, 'notes', 2000), **extra)
        bitacora('purchase_request', sol.id, 'CREATE', notas=f'{sol.request_number}: solicitud directa de {descripcion}')
        return {'message': f'Solicitud {sol.request_number} creada', 'id': sol.id, 'folio': sol.request_number}
    return responder(operacion)


# ===== DIVIDIR FECHAS =====

@bp.route('/api/solicitudes/<int:sol_id>/fechas', methods=['POST'])
@login_required
@requiere('purchase_requests_create', 'purchase_requests_manage')
def programar(sol_id):
    """Guarda la programación completa. Lo comprometido en una orden no se mueve."""
    def operacion():
        sol = _para_modificar(sol_id)
        _exigir_gestion(sol)
        if sol.status in CERRADAS:
            raise Rechazo(f'La solicitud está {sol.status_label.lower()} y ya no se puede dividir.')
        nuevas = cuerpo().get('lines') or []
        if not nuevas:
            raise Rechazo('Indica al menos una fecha.')

        actuales = {s.id: s for s in fechas_activas(sol)}
        vistas, total, limpias = set(), CERO, []
        for n in nuevas:
            cuando = fecha(n, 'date', 'La fecha de entrega')
            cantidad = exigir_unidad(numero(n.get('quantity'), 'La cantidad de cada fecha'), sol.unit)
            if len(nuevas) > 1 and not cuando:
                raise Rechazo('Cada entrega necesita su fecha.')
            if cuando in vistas:
                raise Rechazo(f'La fecha {cuando:%d/%m/%Y} está repetida.')
            vistas.add(cuando)
            total += cantidad
            previa = actuales.get(int(n['id'])) if n.get('id') else None
            if n.get('id') and not previa:
                raise Rechazo('La programación cambió mientras la editabas. Vuelve a abrirla.')
            limpias.append((previa, cuando, cantidad, texto(n, 'notes', 1000)))
        if abs(total - q4(sol.quantity)) > EPS:
            raise Rechazo(f'Las fechas suman {total.normalize():f} y la solicitud es de {sol.quantity:g} {sol.unit}. '
                          'La suma debe ser igual.')

        conservadas = {p.id for p, *_ in limpias if p}
        for s in actuales.values():
            if comprometido(s) > 0:
                nueva = next((x for x in limpias if x[0] is s), None)
                if not nueva or nueva[1] != s.delivery_date or nueva[2] < comprometido(s) - EPS:
                    raise Rechazo(f'La entrega del {s.delivery_date:%d/%m/%Y} ya está en una orden de compra '
                                  'y no se puede mover ni reducir por debajo de lo asignado.'
                                  if s.delivery_date else 'Esa entrega ya está en una orden de compra.')
        antes = '; '.join(f"{s.delivery_date or 'sin fecha'}: {D(s.quantity).normalize():f}" for s in actuales.values())
        ahora = now_mx()
        for s in actuales.values():
            if s.id not in conservadas:
                s.status, s.cancelled_by, s.cancelled_at = 'cancelada', current_user.id, ahora
        for previa, cuando, cantidad, nota in limpias:
            if previa is None:
                db.session.add(PurchaseRequestSchedule(purchase_request=sol, delivery_date=cuando, quantity=cantidad,
                                                       notes=nota, created_by=current_user.id, created_at=ahora))
            elif (previa.delivery_date, D(previa.quantity), previa.notes) != (cuando, cantidad, nota):
                previa.delivery_date, previa.quantity, previa.notes = cuando, cantidad, nota
                previa.updated_by, previa.updated_at = current_user.id, ahora
        db.session.flush()
        recalcular(sol)
        despues = '; '.join(f"{c or 'sin fecha'}: {q.normalize():f}" for _, c, q, _ in limpias)
        if antes == despues:
            return {'message': 'Programación guardada'}
        bitacora('purchase_request', sol.id, 'UPDATE', {'programación': (antes, despues)},
                 f'{sol.request_number}: fechas de entrega modificadas')
        avisos.avisar(avisos.usuarios_excepto_rol('jefe_area'), 'fechas_divididas',
                      f'{sol.request_number}: fechas de entrega modificadas',
                      f'{current_user.username} repartió {sol.quantity:g} {sol.unit} de {sol.description} '
                      f'en {len(limpias)} fecha(s).',
                      url=f'/solicitudes-compra?q={sol.request_number}',
                      contexto=('purchase_request', sol.id), excepto=current_user.id)
        return {'message': f'{sol.request_number}: {len(limpias)} fecha(s) programadas'}
    return responder(operacion)


@bp.route('/api/solicitudes/<int:sol_id>/cancelar', methods=['POST'])
@login_required
@requiere('purchase_requests_create', 'purchase_requests_manage')
def cancelar_solicitud(sol_id):
    """Cancela la solicitud completa o solo una de sus fechas (schedule_id)."""
    def operacion():
        sol = _para_modificar(sol_id)
        _exigir_gestion(sol)
        if sol.status in CERRADAS:
            raise Rechazo(f'La solicitud ya está {sol.status_label.lower()}.')
        datos = cuerpo()
        motivo = db.session.get(CancellationReason, int(datos.get('reason_id') or 0))
        if not motivo or motivo.scope != 'solicitud':
            raise Rechazo('Elige el motivo de la cancelación.')
        notas = texto(datos, 'notes', 1000)

        fechas = fechas_activas(sol)
        una = next((s for s in fechas if s.id == int(datos.get('schedule_id') or 0)), None)
        if datos.get('schedule_id') and not una:
            raise Rechazo('Esa entrega ya no existe. Actualiza la página.')
        if una and len(fechas) > 1:
            if comprometido(una) > 0:
                raise Rechazo('Esa entrega ya está en una orden de compra y no se puede cancelar.')
            anterior = q4(sol.quantity)
            una.status, una.cancelled_by, una.cancelled_at = 'cancelada', current_user.id, now_mx()
            una.cancellation_reason_id = motivo.id
            sol.quantity = float(anterior - D(una.quantity))
            sol.updated_by = current_user.id
            db.session.flush()
            recalcular(sol)
            bitacora('purchase_request', sol.id, 'UPDATE', {'quantity': (f'{anterior.normalize():f}', f'{sol.quantity:g}')},
                     f"{sol.request_number}: se canceló la entrega del {una.delivery_date or 'día sin fecha'}. "
                     f'Motivo: {motivo.name}' + (f'. {notas}' if notas else ''))
            avisos.avisar(avisos.usuarios_con('purchase_requests_manage'), 'solicitud_cancelada',
                          f'{sol.request_number}: entrega cancelada',
                          f'{current_user.username} canceló {D(una.quantity).normalize():f} {sol.unit} de '
                          f'{sol.description}. Motivo: {motivo.name}.',
                          url=f'/solicitudes-compra?q={sol.request_number}', severidad='warning',
                          contexto=('purchase_request', sol.id), excepto=current_user.id)
            return {'message': 'Entrega cancelada'}
        if _recibido(sol) > 0:
            # Ya llegó una parte: se cancela el saldo y la solicitud queda entregada.
            anterior = sol.quantity
            ajustar_cantidad(sol, _recibido(sol), current_user)
            bitacora('purchase_request', sol.id, 'UPDATE',
                     notas=f'{sol.request_number}: se canceló el saldo pendiente ({anterior - sol.quantity:g} {sol.unit}). '
                           f'Motivo: {motivo.name}' + (f'. {notas}' if notas else ''))
            return {'message': f'Se canceló el saldo pendiente de {sol.request_number}'}
        cancelar(sol, current_user, motivo.id, notas)
        return {'message': f'{sol.request_number} cancelada'}
    return responder(operacion)


# ===== PARA EL FORMULARIO DE ORDEN =====

def disponibles(orden_id=None):
    """Fechas con saldo libre. Al editar una orden, su propia asignación cuenta como libre."""
    consulta = con_asignaciones(PurchaseRequest.query)
    propias = []
    if orden_id:
        propias = [i for (i,) in db.session.query(PurchaseItemRequest.purchase_request_id)
                   .join(PurchaseItem).filter(PurchaseItem.purchase_id == orden_id,
                                              PurchaseItemRequest.released_at.is_(None)).all()]
    consulta = consulta.filter(or_(PurchaseRequest.status.notin_(CERRADAS), PurchaseRequest.id.in_(propias or [0])))
    solicitudes = consulta.order_by(PurchaseRequest.deadline.is_(None), PurchaseRequest.deadline,
                                    PurchaseRequest.id).all()
    fps = datos_fp({s.project_fp for s in solicitudes})
    filas = []
    for sol in solicitudes:
        fechas = fechas_activas(sol)
        for s in fechas:
            saldo = libre(s, excepto_orden=orden_id)
            if saldo <= EPS:
                continue
            filas.append({
                'schedule_id': s.id, 'request_id': sol.id, 'folio': _folio_fecha(sol, fechas, s),
                'type': sol.item_type or 'material', 'material_id': sol.material_id, 'tool_id': sol.tool_id,
                'code': sol.material.code if sol.material else (sol.tool.code if sol.tool else ''),
                'description': sol.description or '', 'category': (sol.material.category if sol.material else '') or '',
                'fp': fps.get(sol.project_fp) or ({'fp': sol.project_fp} if sol.project_fp else None),
                'date': iso(s.delivery_date), 'free': f(saldo), 'unit': sol.unit or '',
                'integer': es_entera(sol.unit), 'supplier_id': sol.supplier_id, 'supplier': sol.supplier or '',
                'amount': sol.purchase_cost, 'notes': s.notes or sol.notes or '',
            })
    return filas


