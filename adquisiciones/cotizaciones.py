"""Cotizaciones: material y costo por entregable de una FP, antes de comprar.

Cotizar no mueve inventario ni requisiciones ni precios del proveedor. Cada
renglón guarda el costo sugerido y el aplicado, y la dimensión con la que se
convirtió, para que el cálculo de hoy se pueda explicar dentro de un año.
"""
import json
import re

from flask import Blueprint, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload, selectinload

from models import Material, User, db
from permisos import has_perm, requiere
from utils import now_mx
from .comun import (CERO, D, Rechazo, bitacora, bloquear, contiene, cuerpo, datos_fp, excel, exigir_unidad, f,
                    folio, folio_provisional, momento, normalizar, numero, paginar, pesos,
                    proyectos_que_coinciden, q4, q6, responder, texto, unidad_canonica, validar_fp)
from .modelos import Purchase, PurchaseItem, Quotation, QuotationItem, QuotationVersion, SupplierPresentation

bp = Blueprint('cotizaciones', __name__)

MESES_REFERENCIA = 6
ETIQUETA_UNIDAD = {'m2': 'm²'}


# ===== COSTO SUGERIDO =====

def _hace_seis_meses():
    hoy = now_mx()
    mes = hoy.month - MESES_REFERENCIA
    anio, mes = (hoy.year, mes) if mes > 0 else (hoy.year - 1, mes + 12)
    # El 31 de agosto menos seis meses es el último día de febrero.
    for dia in range(hoy.day, 27, -1):
        try:
            return hoy.replace(year=anio, month=mes, day=dia)
        except ValueError:
            continue
    return hoy.replace(year=anio, month=mes)


def costos_sugeridos(materiales):
    """{material_id: (costo por unidad de almacén sin IVA o None, de dónde salió)}.

    1. El mayor costo de las órdenes PAGADAS en los últimos seis meses.
    2. Si no hubo, el último costo que se conozca, sin límite de antigüedad.
    Solo se comparan compras hechas en la unidad de almacén que hoy tiene el material.
    """
    ids = [m.id for m in materiales]
    unidad = {m.id: unidad_canonica(m.unit) for m in materiales}
    salida = {}
    compras = (db.session.query(PurchaseItem, Purchase).join(Purchase)
               .filter(PurchaseItem.material_id.in_(ids or [0]), PurchaseItem.is_removed.is_(False),
                       PurchaseItem.warehouse_unit_cost > 0, Purchase.status.notin_(('cancelada', 'cotizacion')))
               .order_by(Purchase.created_at.desc(), PurchaseItem.id.desc()).all())
    limite, ultimas = _hace_seis_meses(), {}
    for item, orden in compras:
        mid = item.material_id
        if unidad_canonica(item.warehouse_unit) != unidad[mid]:
            continue
        ultimas.setdefault(mid, (item, orden))
        if orden.payment_status == 'pagado' and orden.paid_at and orden.paid_at >= limite:
            if mid not in salida or D(item.warehouse_unit_cost) > salida[mid][0]:
                salida[mid] = (D(item.warehouse_unit_cost),
                               f'Mayor costo pagado en {MESES_REFERENCIA} meses · {orden.order_number} · '
                               f'{orden.paid_at:%d/%m/%Y}')
    for mid, (item, orden) in ultimas.items():
        salida.setdefault(mid, (D(item.warehouse_unit_cost),
                                f'Último costo de compra · {orden.order_number} · {orden.created_at:%d/%m/%Y}'))
    faltan = [i for i in ids if i not in salida]
    for p in (SupplierPresentation.query.options(joinedload(SupplierPresentation.supplier))
              .filter(SupplierPresentation.material_id.in_(faltan or [0]), SupplierPresentation.unit_cost > 0)
              .order_by(func.coalesce(SupplierPresentation.updated_at, SupplierPresentation.created_at).desc()).all()):
        if unidad_canonica(p.warehouse_unit) == unidad[p.material_id] and D(p.conversion_factor) > 0:
            salida.setdefault(p.material_id, (q6(D(p.unit_cost) / D(p.conversion_factor)),
                                              f'Costo registrado de {p.supplier.name}'))
    for m in materiales:
        if (m.unit_cost or 0) > 0:
            salida.setdefault(m.id, (D(str(m.unit_cost)), 'Costo registrado en Materiales'))
        salida.setdefault(m.id, (None, 'Sin costo histórico'))
    return salida


# ===== CONVERSIÓN POR DIMENSIONES =====

def _metros(ancho):
    """El ancho se capturó unas veces en centímetros (150) y otras en metros (1.5)."""
    ancho = D(str(ancho or 0))
    return q4(ancho / 100 if ancho > 10 else ancho)


def _largo_del_nombre(nombre):
    """'Tubo Redondo 2" x 6.10 m' → 6.10. Es una sugerencia que se puede corregir."""
    hallados = re.findall(r'(\d+(?:[.,]\d+)?)\s*(?:m|mts?|metros)\b(?!\s*m)', nombre or '', flags=re.I)
    return D(hallados[-1].replace(',', '.')) if hallados else CERO


def conversion(material):
    """Unidad alterna y dimensión que la hace posible, o None.

    Telas: m ↔ m² con el ancho. Aluminio-Metal: pza ↔ m con el largo del tramo, o
    m ↔ m² con el ancho si se controla en metros.
    """
    categoria, unidad = normalizar(material.category), unidad_canonica(material.unit)
    tela, metal = 'tela' in categoria, 'aluminio' in categoria or 'metal' in categoria
    if (tela or metal) and unidad in ('m', 'm2'):
        return {'type': 'ancho', 'unit': 'm2' if unidad == 'm' else 'm', 'value': _metros(material.fabric_width)}
    if metal and unidad == 'pza':
        return {'type': 'largo', 'unit': 'm', 'value': q4(_largo_del_nombre(material.name))}
    return None


def _factor(material, unidad_usada, dimension):
    """Cuánto de la unidad de almacén equivale a UNA unidad usada."""
    base = unidad_canonica(material.unit)
    if unidad_canonica(unidad_usada) == base:
        return D(1)
    # m² → m: se divide entre el ancho. m → m²: se multiplica. m → pza: se divide entre el largo.
    return dimension if base == 'm2' else D(1) / dimension


def _opcion(material, sugerencia):
    alterna = conversion(material)
    costo, fuente = sugerencia
    return {'id': material.id, 'code': material.code, 'name': material.name, 'area': material.category or '',
            'unit': material.unit, 'cost': f(costo), 'source': fuente,
            'alt': alterna and {'type': alterna['type'], 'unit': alterna['unit'],
                                'label': ETIQUETA_UNIDAD.get(alterna['unit'], alterna['unit']),
                                'value': f(alterna['value']) or None}}


# ===== LISTADO =====

def _filtrar(args):
    consulta = Quotation.query
    q = (args.get('q') or '').strip()
    if q:
        consulta = consulta.join(User, User.id == Quotation.created_by).filter(or_(
            contiene([Quotation.folio, Quotation.name, Quotation.description, User.username], q),
            Quotation.fp_code.in_(proyectos_que_coinciden(q))))
    if (args.get('autor') or '').isdigit():
        consulta = consulta.filter(Quotation.created_by == int(args['autor']))
    return consulta


_TABS = {
    'todas': lambda c: c.filter(Quotation.deleted_at.is_(None)),
    'auditables': lambda c: c.filter(Quotation.deleted_at.is_(None), Quotation.is_auditable.is_(True)),
    'no_auditables': lambda c: c.filter(Quotation.deleted_at.is_(None), Quotation.is_auditable.is_(False)),
    'eliminadas': lambda c: c.filter(Quotation.deleted_at.isnot(None)),
}
_ORDEN = {'recientes': Quotation.id.desc(), 'antiguas': Quotation.id.asc(), 'subtotal': Quotation.subtotal.desc()}


def puede_editar(cot):
    return has_perm(current_user, 'quotes_manage') or (
        has_perm(current_user, 'quotes_capture') and cot.created_by == current_user.id)


def _suma(consulta):
    return f(consulta.with_entities(func.coalesce(func.sum(Quotation.subtotal), 0)).scalar())


@bp.route('/cotizaciones')
@login_required
@requiere('quotes_view')
def pagina():
    autores = (db.session.query(User.id, User.username).filter(
        User.id.in_(db.session.query(Quotation.created_by))).order_by(User.username).all())
    areas = [a for (a,) in db.session.query(Material.category).filter(Material.is_active.isnot(False))
             .distinct().order_by(Material.category).all() if a]
    return render_template('cotizaciones.html', autores=autores, areas=areas)


@bp.route('/api/cotizaciones')
@login_required
@requiere('quotes_view')
def listar():
    base = _filtrar(request.args)
    consulta = _TABS.get(request.args.get('tab'), _TABS['todas'])(base)
    filas, paginas = paginar(consulta.options(joinedload(Quotation.author), selectinload(Quotation.items))
                             .order_by(_ORDEN.get(request.args.get('orden'), _ORDEN['recientes']), Quotation.id.desc()))
    fps = datos_fp({c.fp_code for c in filas})
    todas = Quotation.query
    return {'success': True, 'pagination': paginas, 'tabs': {k: t(base).count() for k, t in _TABS.items()},
            'kpis': {'activas': _TABS['todas'](todas).count(), 'auditables': _TABS['auditables'](todas).count(),
                     'subtotal': _suma(_TABS['todas'](todas)), 'subtotal_auditable': _suma(_TABS['auditables'](todas))},
            'items': [{
                'id': c.id, 'folio': c.folio, 'author': c.author.username, 'date': momento(c.created_at),
                'fp': fps.get(c.fp_code) or {'fp': c.fp_code}, 'name': c.name, 'description': c.description or '',
                'quantity': f(c.quantity), 'unit_total': f(c.unit_total), 'subtotal': f(c.subtotal),
                'materials': len(c.items), 'auditable': c.is_auditable, 'deleted': c.deleted_at is not None,
                'can_edit': puede_editar(c), 'can_delete': has_perm(current_user, 'quotes_manage'),
            } for c in filas]}


@bp.route('/api/cotizaciones/exportar')
@login_required
@requiere('quotes_view')
def exportar():
    consulta = _TABS.get(request.args.get('tab'), _TABS['todas'])(_filtrar(request.args))
    filas = []
    cotizaciones = consulta.options(joinedload(Quotation.author), selectinload(Quotation.items)).order_by(
        Quotation.id.desc()).all()
    fps = datos_fp({c.fp_code for c in cotizaciones})
    for c in cotizaciones:
        p = fps.get(c.fp_code, {})
        for i in c.items:
            filas.append({
                'Cotización': c.folio, 'Autor': c.author.username, 'Fecha': momento(c.created_at), 'FP': c.fp_code,
                'Cliente': p.get('client', ''), 'Proyecto': p.get('project', ''), 'Entregable': c.name,
                'Descripción': c.description or '', 'Entregables': f(c.quantity),
                'Auditable': 'Sí' if c.is_auditable else 'No', 'Código': i.material_code, 'Material': i.material_name,
                'Área': i.area or '', 'Unidad': ETIQUETA_UNIDAD.get(i.unit_used, i.unit_used),
                'Cant. por entregable': f(i.quantity_used), 'Cant. total': f(i.quantity_used * c.quantity),
                'Cant. total en almacén': f(i.quantity_warehouse * c.quantity), 'Unidad de almacén': i.warehouse_unit,
                'Costo sugerido': f(i.suggested_cost), 'Origen del costo': i.suggested_source or '',
                'Costo aplicado': f(i.unit_cost), 'Subtotal por entregable': f(i.subtotal),
                'Subtotal total': f(pesos(D(i.subtotal) * D(c.quantity)))})
    return excel(filas or [{'Cotización': 'Sin resultados'}], 'cotizaciones', 'Cotizaciones')


# ===== FORMULARIO =====

@bp.route('/api/cotizaciones/materiales')
@login_required
@requiere('quotes_capture')
def materiales():
    consulta = Material.query.filter(Material.is_active.isnot(False))
    if request.args.get('area'):
        consulta = consulta.filter(Material.category == request.args['area'])
    q = (request.args.get('q') or '').strip()
    if q:
        for palabra in q.split():   # "tubo 2" encuentra 'Tubo Redondo Recto 2"'
            consulta = consulta.filter(contiene([Material.code, Material.name], palabra))
    filas = consulta.order_by(Material.code != q, Material.name).limit(40).all()
    costos = costos_sugeridos(filas)
    return {'success': True, 'items': [_opcion(m, costos[m.id]) for m in filas]}


def _version(cot):
    return QuotationVersion.query.filter_by(quotation_id=cot.id).count()


def _foto(cot):
    return {'fp': cot.fp_code, 'entregable': cot.name, 'descripcion': cot.description or '',
            'cantidad': f(cot.quantity), 'auditable': cot.is_auditable, 'subtotal': f(cot.subtotal),
            'materiales': [{
                'codigo': i.material_code, 'material': i.material_name, 'unidad': i.unit_used,
                'cantidad': f(i.quantity_used), 'dimension': i.dimension_type, 'medida': f(i.dimension_value),
                'sugerido': f(i.suggested_cost), 'origen': i.suggested_source, 'aplicado': f(i.unit_cost),
                'subtotal': f(i.subtotal)} for i in cot.items]}


def _anotar(cot, accion):
    db.session.add(QuotationVersion(quotation_id=cot.id, action=accion, changed_by=current_user.id,
                                    snapshot=json.dumps(_foto(cot), ensure_ascii=False)))
    bitacora('quotation', cot.id, {'alta': 'INSERT', 'eliminación': 'DELETE'}.get(accion, 'UPDATE'),
             notas=f'{cot.folio}: {accion}')


@bp.route('/api/cotizaciones/<int:cot_id>')
@login_required
@requiere('quotes_view')
def detalle(cot_id):
    c = db.session.get(Quotation, cot_id)
    if not c:
        return {'success': False, 'message': 'La cotización ya no existe.'}, 404
    mats = {m.id: m for m in Material.query.filter(Material.id.in_([i.material_id for i in c.items] or [0])).all()}
    actuales = costos_sugeridos(list(mats.values()))
    versiones = (QuotationVersion.query.options(joinedload(QuotationVersion.author))
                 .filter_by(quotation_id=c.id).order_by(QuotationVersion.id.desc()).all())
    fps = datos_fp({c.fp_code})
    return {'success': True, 'quotation': {
        'id': c.id, 'folio': c.folio, 'fp': fps.get(c.fp_code) or {'fp': c.fp_code}, 'name': c.name,
        'description': c.description or '', 'quantity': f(c.quantity), 'auditable': c.is_auditable,
        'author': c.author.username, 'date': momento(c.created_at), 'deleted': c.deleted_at is not None,
        'can_edit': puede_editar(c) and c.deleted_at is None, 'version': len(versiones),
        'items': [{**_opcion(mats[i.material_id], actuales[i.material_id]), 'line_id': i.id,
                   'unit_used': i.unit_used, 'quantity': f(i.quantity_used), 'dimension': f(i.dimension_value),
                   'suggested': f(i.suggested_cost), 'suggested_source': i.suggested_source or '',
                   'unit_cost': f(i.unit_cost)} for i in c.items],
        'history': [{'action': v.action, 'user': v.author.username if v.author else '', 'date': momento(v.changed_at),
                     'data': json.loads(v.snapshot)} for v in versiones]}}


def _aplicar(cot, datos):
    cot.fp_code = validar_fp(datos)
    if not cot.fp_code:
        raise Rechazo('Elige la FP.')
    cot.name = texto(datos, 'name', 200, 'Falta el nombre del entregable.')
    cot.description = texto(datos, 'description', 3000)
    cantidad = numero(datos.get('quantity'), 'La cantidad de entregables')
    if cantidad != cantidad.to_integral_value():
        raise Rechazo('La cantidad de entregables debe ser un número entero.')
    cot.quantity = cantidad
    cot.is_auditable = bool(datos.get('auditable'))

    renglones = datos.get('items') or []
    if not renglones:
        raise Rechazo('Agrega al menos un material.')
    ids = {int(r.get('material_id') or 0) for r in renglones}
    mats = {m.id: m for m in Material.query.filter(Material.id.in_(ids)).all()}
    costos = costos_sugeridos(list(mats.values()))
    previos, vistos, conservar = {i.id: i for i in cot.items}, set(), []
    for r in renglones:
        m = mats.get(int(r.get('material_id') or 0))
        if not m:
            raise Rechazo('Uno de los materiales ya no existe. Quítalo de la lista.')
        previo = previos.get(int(r.get('line_id') or 0))
        if previo and previo.material_id != m.id:
            previo = None
        usada = str(r.get('unit_used') or m.unit)
        alterna, medida = conversion(m), None
        if unidad_canonica(usada) == unidad_canonica(m.unit):
            usada = m.unit
        elif alterna and unidad_canonica(usada) == alterna['unit']:
            usada = alterna['unit']
            medida = q4(numero(r.get('dimension'), f"El {alterna['type']} de {m.name}"))
        else:
            raise Rechazo(f'{m.name} no se puede cotizar en {usada}.')
        clave = (m.id, unidad_canonica(usada), medida)
        if clave in vistos:
            raise Rechazo(f'{m.name} está repetido con la misma unidad. Suma las cantidades en un solo renglón.')
        vistos.add(clave)
        cantidad = exigir_unidad(numero(r.get('quantity'), f'La cantidad de {m.name}'), usada, f'La cantidad de {m.name}')
        factor = _factor(m, usada, medida)
        i = previo or QuotationItem(quotation=cot, material_id=m.id)
        # El sugerido se queda como estaba si el renglón no cambió de unidad: es la
        # referencia que tuvo enfrente quien cotizó.
        if not previo or previo.unit_used != usada or D(previo.dimension_value) != D(medida):
            sugerido, fuente = costos[m.id]
            i.suggested_cost = q6(sugerido * factor) if sugerido is not None else None
            i.suggested_source = fuente
        i.material_code, i.material_name, i.area = m.code, m.name, m.category
        i.unit_used, i.quantity_used = usada, cantidad
        i.warehouse_unit, i.quantity_warehouse = m.unit, q4(cantidad * factor)
        i.dimension_type, i.dimension_value = (alterna['type'], medida) if medida is not None else (None, None)
        i.unit_cost = q6(numero(r.get('unit_cost'), f'El costo de {m.name}', permitir_cero=True))
        i.subtotal = pesos(i.unit_cost * cantidad)
        conservar.append(i)
    for i in list(cot.items):
        if i not in conservar:
            cot.items.remove(i)
    cot.unit_total = sum((i.subtotal for i in conservar), CERO)
    cot.subtotal = pesos(cot.unit_total * cot.quantity)


@bp.route('/api/cotizaciones', methods=['POST'])
@login_required
@requiere('quotes_capture')
def crear():
    def operacion():
        cot = Quotation(folio=folio_provisional(), created_by=current_user.id, created_at=now_mx())
        with db.session.no_autoflush:
            _aplicar(cot, cuerpo())
        db.session.add(cot)
        db.session.flush()
        folio(Quotation, 'folio', 'COT', cot)
        db.session.flush()
        _anotar(cot, 'alta')
        return {'message': f'{cot.folio} guardada', 'id': cot.id}
    return responder(operacion)


def _para_cambiar(cot_id):
    bloquear(Quotation, cot_id, 'La cotización ya no existe.')
    cot = db.session.get(Quotation, cot_id)
    if not puede_editar(cot):
        raise Rechazo('Solo quien la capturó o un Administrador puede cambiar esta cotización.', 403)
    return cot


@bp.route('/api/cotizaciones/<int:cot_id>', methods=['PUT'])
@login_required
@requiere('quotes_capture')
def editar(cot_id):
    def operacion():
        datos, cot = cuerpo(), _para_cambiar(cot_id)
        if cot.deleted_at:
            raise Rechazo('La cotización está eliminada. Restáurala para editarla.')
        if int(datos.get('version') or 0) != _version(cot):
            raise Rechazo('Otra persona cambió esta cotización mientras la editabas. Vuelve a abrirla.', 409)
        with db.session.no_autoflush:
            _aplicar(cot, datos)
        cot.updated_by, cot.updated_at = current_user.id, now_mx()
        db.session.flush()
        _anotar(cot, 'edición')
        return {'message': f'{cot.folio} actualizada', 'id': cot.id}
    return responder(operacion)


@bp.route('/api/cotizaciones/<int:cot_id>/auditable', methods=['POST'])
@login_required
@requiere('quotes_capture')
def marcar(cot_id):
    def operacion():
        cot = _para_cambiar(cot_id)
        if cot.deleted_at:
            raise Rechazo('La cotización está eliminada.')
        cot.is_auditable = bool(cuerpo().get('auditable'))
        cot.updated_by, cot.updated_at = current_user.id, now_mx()
        _anotar(cot, 'marcada como auditable' if cot.is_auditable else 'marcada como no auditable')
        return {'message': f"{cot.folio} quedó como {'auditable' if cot.is_auditable else 'no auditable'}"}
    return responder(operacion)


@bp.route('/api/cotizaciones/<int:cot_id>/<any(eliminar, restaurar):accion>', methods=['POST'])
@login_required
@requiere('quotes_manage')
def eliminar_o_restaurar(cot_id, accion):
    def operacion():
        cot = _para_cambiar(cot_id)
        borrar = accion == 'eliminar'
        if borrar == bool(cot.deleted_at):
            raise Rechazo('La cotización ya estaba ' + ('eliminada.' if borrar else 'activa.'))
        cot.deleted_at = now_mx() if borrar else None
        cot.deleted_by = current_user.id if borrar else None
        _anotar(cot, 'eliminación' if borrar else 'restauración')
        return {'message': f"{cot.folio} {'pasó a Eliminadas' if borrar else 'restaurada'}"}
    return responder(operacion)
