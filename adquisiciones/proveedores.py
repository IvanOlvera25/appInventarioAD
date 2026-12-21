"""Proveedores: ficha, cuentas, catálogo de presentaciones e historial de costos.

El maestro vive en AD17_Proveedores (app de Pagos). De ahí se importa y se
actualiza en un solo sentido, Pagos → Inventario: lo que se edita aquí no se
escribe allá, y lo ya editado aquí no se pisa.
"""
from flask import Blueprint, current_app, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import case, func, or_

from models import Material, Tool, db
from permisos import requiere
from utils import now_mx
from .comun import (D, Rechazo, bitacora, bloquear, contiene, cuerpo, es_entera, excel, f, historial, momento,
                    nombres_de_usuario, normalizar, numero, paginar, q4, q6, responder, texto,
                    unidad_canonica)
from .modelos import (Purchase, PurchaseItem, Supplier, SupplierAccount, SupplierPresentation,
                      SupplierPriceHistory)

bp = Blueprint('proveedores', __name__)

UNIDADES = ('pza', 'm', 'm²', 'kg', 'lt', 'paquete', 'rollo', 'caja', 'cubeta', 'millar', 'juego', 'serv.')
VIVAS = ('cotizacion', 'pendiente', 'en_ruta', 'parcial')
CAMPOS = {'name': 200, 'rfc': 20, 'address': 1000, 'reference': 200, 'notes': 2000, 'contact_name': 200,
          'contact_secondary': 200, 'phone': 60, 'email': 200}


# ===== IMPORTACIÓN DESDE PAGOS (solo lectura) =====

CONSULTA_DATOS = """
    SELECT i.id AS prov_id, d.nombre, d.rfc, d.direccion, d.referencia,
           c.contacto, c.telefono, c.email
    FROM AD17_Proveedores.ID AS i
    JOIN AD17_Proveedores.Datos AS d
      ON d.regID = (SELECT MAX(x.regID) FROM AD17_Proveedores.Datos AS x WHERE x.provID = i.id)
    LEFT JOIN AD17_Proveedores.Contactos AS c
      ON c.regID = (SELECT MAX(x.regID) FROM AD17_Proveedores.Contactos AS x WHERE x.provID = i.id)
"""
CONSULTA_CUENTAS = """
    SELECT p.regID AS reg_id, p.provID AS prov_id, m.forma, p.banco, p.beneficiario, p.clabe
    FROM AD17_Proveedores.MetodosDePago AS p
    LEFT JOIN AD17_Proveedores.Metodos AS m ON m.regID = p.metodo
"""


def importar_de_pagos():
    """Trae proveedores y cuentas del maestro. Devuelve (nuevos, actualizados, cuentas)."""
    remota = current_app.extensions['ad17']['remote_db']
    with remota.get_connection(database='AD17_Proveedores') as conn:
        with conn.cursor() as cursor:
            cursor.execute(CONSULTA_DATOS)
            datos = cursor.fetchall()
            cursor.execute(CONSULTA_CUENTAS)
            cuentas = cursor.fetchall()

    todos = Supplier.query.all()
    por_remoto = {s.remote_id: s for s in todos if s.remote_id}
    # Un proveedor dado de alta aquí primero se liga con el de Pagos por nombre.
    por_nombre = {s.normalized_name: s for s in todos if not s.remote_id}
    ahora, nuevos, actualizados = now_mx(), 0, 0

    def limpio(valor, largo):
        return (str(valor).strip()[:largo] or None) if valor is not None else None

    for r in datos:
        remoto, nombre = str(r['prov_id']), limpio(r['nombre'], 200)
        if not nombre:
            continue
        clave = normalizar(nombre)[:200]
        prov = por_remoto.get(remoto) or por_nombre.pop(clave, None)
        campos = {'name': nombre, 'normalized_name': clave, 'rfc': limpio(r['rfc'], 20),
                  'address': limpio(r['direccion'], 1000), 'reference': limpio(r['referencia'], 200),
                  'contact_name': limpio(r['contacto'], 200), 'phone': limpio(r['telefono'], 60),
                  'email': limpio(r['email'], 200)}
        if prov is None:
            prov = Supplier(remote_id=remoto, synced_at=ahora, **campos)
            db.session.add(prov)
            por_remoto[remoto] = prov
            nuevos += 1
            continue
        prov.remote_id, prov.synced_at, prov.is_temporary = remoto, ahora, False
        por_remoto[remoto] = prov
        cambio = False
        for campo, valor in campos.items():
            actual = getattr(prov, campo)
            # Editado aquí: solo se completa lo que esté vacío.
            if valor and valor != actual and not (prov.locally_edited and actual):
                setattr(prov, campo, valor)
                cambio = True
        actualizados += cambio
    db.session.flush()

    existentes = {c.remote_id for c in SupplierAccount.query.filter(SupplierAccount.remote_id.isnot(None))}
    agregadas = 0
    for r in cuentas:
        prov = por_remoto.get(str(r['prov_id']))
        if not prov or str(r['reg_id']) in existentes:
            continue
        clabe = limpio(r['clabe'], 30)
        repetida = clabe and SupplierAccount.query.filter_by(supplier_id=prov.id, clabe=clabe).first()
        if repetida:
            repetida.remote_id = repetida.remote_id or str(r['reg_id'])
            continue
        db.session.add(SupplierAccount(
            supplier_id=prov.id, remote_id=str(r['reg_id']), account_type=limpio(r['forma'], 60) or 'Transferencia',
            bank=limpio(r['banco'], 120), holder=limpio(r['beneficiario'], 200), clabe=clabe))
        agregadas += 1
    db.session.commit()
    return nuevos, actualizados, agregadas


# ===== RESÚMENES =====

def resumen_compras(ids=None):
    """Órdenes y saldos por proveedor. El saldo pendiente es total − pagado."""
    viva = Purchase.status != 'cancelada'
    por_entregar = Purchase.status.in_(VIVAS)
    por_pagar = (Purchase.status != 'cancelada') & (Purchase.payment_status != 'pagado') & (Purchase.status != 'cotizacion')
    saldo = Purchase.total - Purchase.amount_paid
    consulta = db.session.query(
        Purchase.supplier_id,
        func.sum(case((viva, 1), else_=0)),
        func.sum(case((por_entregar, 1), else_=0)),
        func.sum(case((por_pagar, 1), else_=0)),
        func.sum(case((por_pagar, saldo), else_=0)),
        # Parte del saldo que corresponde a importe sin IVA.
        func.sum(case((por_pagar & (Purchase.total > 0), saldo * Purchase.subtotal / Purchase.total), else_=0)),
    ).group_by(Purchase.supplier_id)
    if ids is not None:
        consulta = consulta.filter(Purchase.supplier_id.in_(list(ids) or [0]))
    return {i: {'orders': int(n or 0), 'to_deliver': int(e or 0), 'to_pay': int(p or 0),
                'pending_total': round(float(t or 0), 2), 'pending_net': round(float(s or 0), 2)}
            for i, n, e, p, t, s in consulta.all()}


SIN_COMPRAS = {'orders': 0, 'to_deliver': 0, 'to_pay': 0, 'pending_total': 0, 'pending_net': 0}


def _cuentas_por_proveedor(ids):
    return dict(db.session.query(SupplierAccount.supplier_id, func.count(SupplierAccount.id))
                .filter(SupplierAccount.supplier_id.in_(list(ids) or [0]), SupplierAccount.is_active.is_(True))
                .group_by(SupplierAccount.supplier_id).all())


def _filtrar(args, con_pestana=True):
    consulta = Supplier.query
    q = (args.get('q') or '').strip()
    if q:
        consulta = consulta.filter(contiene(
            [Supplier.name, Supplier.normalized_name, Supplier.rfc, Supplier.email, Supplier.phone,
             Supplier.contact_name, Supplier.reference, Supplier.remote_id], q))
    con_cuenta = db.session.query(SupplierAccount.supplier_id).filter(SupplierAccount.is_active.is_(True))
    if args.get('pago') == 'con':
        consulta = consulta.filter(Supplier.id.in_(con_cuenta))
    elif args.get('pago') == 'sin':
        consulta = consulta.filter(Supplier.id.notin_(con_cuenta))
    elif args.get('pago'):
        consulta = consulta.filter(Supplier.id.in_(con_cuenta.filter(SupplierAccount.account_type == args['pago'])))
    if args.get('ordenes') == 'entrega':
        consulta = consulta.filter(Supplier.id.in_(
            db.session.query(Purchase.supplier_id).filter(Purchase.status.in_(VIVAS))))
    elif args.get('ordenes') == 'pago':
        consulta = consulta.filter(Supplier.id.in_(db.session.query(Purchase.supplier_id).filter(
            Purchase.status.notin_(('cancelada', 'cotizacion')), Purchase.payment_status != 'pagado')))
    if con_pestana and args.get('tab') == 'habilitados':
        consulta = consulta.filter(Supplier.is_active.is_(True))
    elif con_pestana and args.get('tab') == 'deshabilitados':
        consulta = consulta.filter(Supplier.is_active.is_(False))
    return consulta


def _ordenar(consulta, orden):
    if orden == 'za':
        return consulta.order_by(Supplier.name.desc())
    if orden == 'ordenes':
        n = db.session.query(func.count(Purchase.id)).filter(
            Purchase.supplier_id == Supplier.id, Purchase.status != 'cancelada').correlate(Supplier).scalar_subquery()
        return consulta.order_by(n.desc(), Supplier.name)
    return consulta.order_by(Supplier.name)


def _filas(proveedores):
    ids = [p.id for p in proveedores]
    compras, cuentas = resumen_compras(ids), _cuentas_por_proveedor(ids)
    return [{
        'id': p.id, 'code': p.remote_id or f'P-{p.id:04d}', 'name': p.name, 'rfc': p.rfc or '',
        'contact': p.contact_name or '', 'phone': p.phone or '', 'email': p.email or '',
        'active': p.is_active, 'temporary': p.is_temporary, 'accounts': cuentas.get(p.id, 0),
        **compras.get(p.id, SIN_COMPRAS),
    } for p in proveedores]


# ===== PÁGINA Y LISTADO =====

@bp.route('/proveedores')
@login_required
@requiere('suppliers_manage')
def pagina():
    tipos = [t for (t,) in db.session.query(SupplierAccount.account_type).distinct()
             .order_by(SupplierAccount.account_type).all()]
    return render_template('proveedores.html', unidades=UNIDADES, tipos_cuenta=tipos)


@bp.route('/api/proveedores')
@login_required
@requiere('suppliers_manage')
def listar():
    proveedores, paginas = paginar(_ordenar(_filtrar(request.args), request.args.get('orden')))
    base = _filtrar(request.args, con_pestana=False)
    habilitados = base.filter(Supplier.is_active.is_(True)).count()
    total = base.count()
    con_cuenta = db.session.query(SupplierAccount.supplier_id).filter(SupplierAccount.is_active.is_(True))
    return {'success': True, 'items': _filas(proveedores), 'pagination': paginas,
            'tabs': {'todos': total, 'habilitados': habilitados, 'deshabilitados': total - habilitados},
            'kpis': {'total': Supplier.query.count(),
                     'habilitados': Supplier.query.filter(Supplier.is_active.is_(True)).count(),
                     'por_entregar': db.session.query(func.count(func.distinct(Purchase.supplier_id)))
                     .filter(Purchase.status.in_(VIVAS)).scalar(),
                     'sin_metodo': Supplier.query.filter(Supplier.is_active.is_(True),
                                                         Supplier.id.notin_(con_cuenta)).count()}}


@bp.route('/api/proveedores/exportar')
@login_required
@requiere('suppliers_manage')
def exportar():
    filas = _filas(_ordenar(_filtrar(request.args), request.args.get('orden')).all())
    return excel([{
        'Código': p['code'], 'Proveedor': p['name'], 'RFC': p['rfc'], 'Contacto': p['contact'],
        'Teléfono': p['phone'], 'Correo': p['email'], 'Métodos de pago': p['accounts'] or 'Sin método',
        'Órdenes': p['orders'], 'Pendientes de entrega': p['to_deliver'], 'Pendientes de pago': p['to_pay'],
        'Por pagar sin IVA': p['pending_net'], 'Por pagar con IVA': p['pending_total'],
        'Estado': 'Habilitado' if p['active'] else 'Deshabilitado',
    } for p in filas], 'proveedores', 'Proveedores')


# ===== FICHA =====

def _presentacion(p, usuarios=None, con_historial=False):
    articulo = p.material or p.tool
    fila = {'id': p.id, 'material_id': p.material_id, 'tool_id': p.tool_id,
            'code': articulo.code if articulo else '', 'name': articulo.name if articulo else '',
            'category': (p.material.category if p.material else (p.tool.tool_type if p.tool else '')) or '',
            'sku': p.sku, 'commercial_name': p.commercial_name or '', 'unit': p.commercial_unit,
            'warehouse_unit': p.warehouse_unit, 'factor': f(p.conversion_factor), 'cost': f(p.unit_cost),
            'active': p.is_active, 'integer': es_entera(p.commercial_unit),
            'warehouse_integer': es_entera(p.warehouse_unit),
            'same_unit': unidad_canonica(p.commercial_unit) == unidad_canonica(p.warehouse_unit)}
    if con_historial:
        fila['history'] = [{'old': f(h.old_cost), 'new': f(h.new_cost), 'source': h.source or '',
                            'user': (usuarios or {}).get(h.changed_by, 'Sistema'), 'date': momento(h.changed_at)}
                           for h in p.price_history]
    return fila


@bp.route('/api/proveedores/<int:prov_id>')
@login_required
@requiere('suppliers_manage')
def ficha(prov_id):
    p = db.get_or_404(Supplier, prov_id)
    usuarios = nombres_de_usuario([h.changed_by for x in p.presentations for h in x.price_history])
    return {'success': True, 'supplier': {
        'id': p.id, 'code': p.remote_id or f'P-{p.id:04d}', 'from_pagos': bool(p.remote_id),
        'active': p.is_active, 'temporary': p.is_temporary,
        **{c: getattr(p, c) or '' for c in CAMPOS},
        'credit_days': p.credit_days or 0, 'lead_time_days': p.lead_time_days,
        'summary': resumen_compras([p.id]).get(p.id, SIN_COMPRAS),
        'accounts': [{'id': c.id, 'type': c.account_type, 'bank': c.bank or '', 'holder': c.holder or '',
                      'clabe': c.clabe or '', 'number': c.account_number or '', 'active': c.is_active}
                     for c in p.accounts],
        'presentations': [_presentacion(x, usuarios, True) for x in
                          sorted(p.presentations, key=lambda x: (not x.is_active, x.sku.casefold()))],
        'history': historial('supplier', p.id),
    }}


def _aplicar_datos(p, datos):
    nombre = texto(datos, 'name', 200, 'Escribe el nombre del proveedor.')
    clave = normalizar(nombre)[:200]
    if not clave:
        raise Rechazo('El nombre del proveedor no es válido.')
    igual = Supplier.query.filter(Supplier.normalized_name == clave, Supplier.id != (p.id or 0)).first()
    if igual:
        raise Rechazo(f'Ya existe el proveedor "{igual.name}".')
    rfc = (texto(datos, 'rfc', 20) or '').upper().replace(' ', '').replace('-', '') or None
    if rfc and len(rfc) not in (12, 13):
        raise Rechazo('El RFC debe tener 12 o 13 caracteres.')
    if rfc and rfc not in ('XAXX010101000', 'XEXX010101000'):
        otro = Supplier.query.filter(func.replace(Supplier.rfc, '-', '') == rfc, Supplier.id != (p.id or 0)).first()
        if otro:
            raise Rechazo(f'El RFC {rfc} ya está registrado en "{otro.name}".')
    cambios = {}

    def poner(campo, valor):
        if getattr(p, campo) != valor:
            cambios[campo] = (getattr(p, campo), valor)
            setattr(p, campo, valor)
    for campo, largo in CAMPOS.items():
        poner(campo, {'name': nombre, 'rfc': rfc}.get(campo, texto(datos, campo, largo)))
    p.normalized_name = clave
    poner('credit_days', int(numero(datos.get('credit_days'), 'Los días de crédito', permitir_cero=True, omision=0)))
    dias = datos.get('lead_time_days')
    poner('lead_time_days', None if dias in (None, '') else int(numero(dias, 'El tiempo de entrega', permitir_cero=True)))
    return cambios


def _guardar_cuentas(p, cuentas):
    actuales = {c.id: c for c in p.accounts}
    for c in cuentas:
        cuenta = actuales.get(int(c.get('id') or 0))
        if c.get('id') and not cuenta:
            raise Rechazo('Una de las cuentas ya no existe. Actualiza la ficha.')
        datos = {'account_type': texto(c, 'type', 60) or 'Transferencia', 'bank': texto(c, 'bank', 120),
                 'holder': texto(c, 'holder', 200), 'clabe': (texto(c, 'clabe', 30) or '').replace(' ', '') or None,
                 'account_number': (texto(c, 'number', 40) or '').replace(' ', '') or None,
                 'is_active': c.get('active') is not False}
        if datos['clabe'] and not (datos['clabe'].isdigit() and len(datos['clabe']) == 18) \
                and (not cuenta or cuenta.clabe != datos['clabe']):
            raise Rechazo('La CLABE debe tener 18 dígitos.')
        if cuenta is None:
            if not any(datos[k] for k in ('bank', 'holder', 'clabe', 'account_number')) \
                    and datos['account_type'] == 'Transferencia':
                continue
            db.session.add(SupplierAccount(supplier_id=p.id, **datos))
            bitacora('supplier', p.id, 'UPDATE', notas=f"{p.name}: método de pago {datos['account_type']} agregado")
            continue
        cambios = {f'cuenta.{k}': (getattr(cuenta, k), v) for k, v in datos.items() if getattr(cuenta, k) != v}
        for k, v in datos.items():
            setattr(cuenta, k, v)
        if cambios:
            bitacora('supplier', p.id, 'UPDATE', cambios, f'{p.name}: método de pago modificado')


@bp.route('/api/proveedores', methods=['POST'])
@login_required
@requiere('suppliers_manage')
def crear():
    def operacion():
        datos = cuerpo()
        p = Supplier(created_by=current_user.id, locally_edited=True)
        with db.session.no_autoflush:
            _aplicar_datos(p, datos)
        db.session.add(p)
        db.session.flush()
        _guardar_cuentas(p, datos.get('accounts') or [])
        bitacora('supplier', p.id, 'CREATE', notas=f'Proveedor {p.name}')
        return {'message': f'Proveedor "{p.name}" registrado', 'id': p.id}
    return responder(operacion)


@bp.route('/api/proveedores/<int:prov_id>', methods=['PUT'])
@login_required
@requiere('suppliers_manage')
def editar(prov_id):
    def operacion():
        bloquear(Supplier, prov_id, 'El proveedor ya no existe.')
        p, datos = db.session.get(Supplier, prov_id), cuerpo()
        with db.session.no_autoflush:
            cambios = _aplicar_datos(p, datos)
        p.is_temporary, p.locally_edited = False, True
        p.updated_by, p.updated_at = current_user.id, now_mx()
        if cambios:
            bitacora('supplier', p.id, 'UPDATE', cambios, f'Proveedor {p.name}')
        _guardar_cuentas(p, datos.get('accounts') or [])
        return {'message': f'"{p.name}" actualizado'}
    return responder(operacion)


@bp.route('/api/proveedores/<int:prov_id>/estado', methods=['POST'])
@login_required
@requiere('suppliers_manage')
def cambiar_estado(prov_id):
    def operacion():
        bloquear(Supplier, prov_id, 'El proveedor ya no existe.')
        p = db.session.get(Supplier, prov_id)
        activo = bool(cuerpo().get('active'))
        if p.is_active != activo:
            bitacora('supplier', p.id, 'UPDATE', {'is_active': (p.is_active, activo)},
                     f"Proveedor {p.name} {'habilitado' if activo else 'deshabilitado'}")
            p.is_active, p.updated_by, p.updated_at = activo, current_user.id, now_mx()
        return {'message': f"\"{p.name}\" {'habilitado' if activo else 'deshabilitado'}"}
    return responder(operacion)


@bp.route('/api/proveedores/importar', methods=['POST'])
@login_required
@requiere('suppliers_manage')
def importar():
    def operacion():
        try:
            nuevos, cambiados, cuentas = importar_de_pagos()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('No se pudo leer AD17_Proveedores')
            raise Rechazo('No se pudo leer el catálogo de Pagos. Intenta de nuevo en un momento.', 502)
        return {'message': f'Desde Pagos: {nuevos} nuevos, {cambiados} actualizados, {cuentas} cuentas'}
    return responder(operacion)


# ===== PRESENTACIONES =====

def guardar_presentacion(proveedor, datos, previa=None):
    """Alta o edición de una presentación. La usan la ficha y el formulario de orden."""
    material = db.session.get(Material, int(datos.get('material_id') or 0)) if datos.get('material_id') else None
    herramienta = db.session.get(Tool, int(datos.get('tool_id') or 0)) if datos.get('tool_id') else None
    if previa:
        material, herramienta = previa.material, previa.tool
    if not material and not herramienta:
        raise Rechazo('Elige el material de almacén.')
    clave = texto(datos, 'sku', 120, 'Escribe la clave o modelo del proveedor.')
    unidad = texto(datos, 'unit', 50, 'Elige el tipo de unidad.')
    costo = q6(numero(datos.get('cost'), 'El costo', permitir_cero=True))
    unidad_almacen = material.unit if material else 'pza'
    misma = unidad_canonica(unidad) == unidad_canonica(unidad_almacen)
    factor = D(1) if misma else q6(numero(datos.get('factor'), 'La proporción con la unidad de almacén'))

    repetida = SupplierPresentation.query.filter(
        SupplierPresentation.supplier_id == proveedor.id, func.lower(SupplierPresentation.sku) == clave.lower(),
        SupplierPresentation.commercial_unit == unidad,
        SupplierPresentation.material_id == (material.id if material else None),
        SupplierPresentation.tool_id == (herramienta.id if herramienta else None),
        SupplierPresentation.id != (previa.id if previa else 0)).first()
    if repetida:
        raise Rechazo(f'Ya existe la presentación {clave} en {unidad} para este material.')

    p = previa or SupplierPresentation(supplier_id=proveedor.id, material_id=material.id if material else None,
                                       tool_id=herramienta.id if herramienta else None, created_by=current_user.id)
    antes = {k: getattr(p, k) for k in ('sku', 'commercial_name', 'commercial_unit', 'conversion_factor', 'is_active')}
    costo_anterior = p.unit_cost if previa else None
    p.sku, p.commercial_name = clave, texto(datos, 'commercial_name', 200)
    p.commercial_unit, p.warehouse_unit, p.conversion_factor, p.unit_cost = unidad, unidad_almacen, factor, costo
    if 'active' in datos:
        p.is_active = bool(datos['active'])
    if previa:
        p.updated_by, p.updated_at = current_user.id, now_mx()
    db.session.add(p)
    db.session.flush()
    registrar_costo(p, costo_anterior, costo, datos.get('source') or 'Catálogo de proveedor')
    articulo = (material or herramienta).name
    if previa:
        bitacora('supplier_presentation', p.id, 'UPDATE', {k: (v, getattr(p, k)) for k, v in antes.items()},
                 f'{proveedor.name}: {clave} de {articulo}')
    else:
        bitacora('supplier_presentation', p.id, 'CREATE', notas=f'{proveedor.name}: {clave} de {articulo}')
    return p


def registrar_costo(presentacion, anterior, nuevo, origen):
    if anterior is None or D(anterior) != D(nuevo):
        db.session.add(SupplierPriceHistory(
            presentation_id=presentacion.id, old_cost=anterior, new_cost=nuevo, source=origen[:120],
            changed_by=current_user.id))


@bp.route('/api/proveedores/<int:prov_id>/presentaciones', methods=['POST'])
@login_required
@requiere('suppliers_manage')
def crear_presentacion(prov_id):
    def operacion():
        bloquear(Supplier, prov_id, 'El proveedor ya no existe.')
        p = guardar_presentacion(db.session.get(Supplier, prov_id), cuerpo())
        return {'message': f'Presentación {p.sku} registrada', 'presentation': _presentacion(p)}
    return responder(operacion)


@bp.route('/api/presentaciones/<int:pres_id>', methods=['PUT'])
@login_required
@requiere('suppliers_manage')
def editar_presentacion(pres_id):
    def operacion():
        bloquear(SupplierPresentation, pres_id, 'La presentación ya no existe.')
        previa = db.session.get(SupplierPresentation, pres_id)
        p = guardar_presentacion(previa.supplier, cuerpo(), previa)
        return {'message': f'Presentación {p.sku} actualizada', 'presentation': _presentacion(p)}
    return responder(operacion)


@bp.route('/api/proveedores/<int:prov_id>/opciones', methods=['POST'])
@login_required
@requiere('orders_manage')
def opciones_de_compra(prov_id):
    """Presentaciones habilitadas y última compra de cada artículo con este proveedor."""
    p = db.get_or_404(Supplier, prov_id)
    datos = cuerpo()
    materiales = [int(i) for i in datos.get('materials') or []]
    herramientas = [int(i) for i in datos.get('tools') or []]
    presentaciones = (SupplierPresentation.query.filter(
        SupplierPresentation.supplier_id == prov_id,
        # al editar una orden, sus presentaciones siguen valiendo aunque ya se hayan deshabilitado
        or_(SupplierPresentation.is_active.is_(True),
            SupplierPresentation.id.in_([int(i) for i in datos.get('presentations') or []] or [0])),
        or_(SupplierPresentation.material_id.in_(materiales or [0]),
            SupplierPresentation.tool_id.in_(herramientas or [0]))).order_by(SupplierPresentation.id).all())
    ultimas = {}
    for item, numero_oc in (db.session.query(PurchaseItem, Purchase.order_number).join(Purchase).filter(
            Purchase.supplier_id == prov_id, Purchase.status != 'cancelada', PurchaseItem.is_removed.is_(False),
            PurchaseItem.presentation_id.isnot(None), PurchaseItem.commercial_quantity > 0,
            or_(PurchaseItem.material_id.in_(materiales or [0]), PurchaseItem.tool_id.in_(herramientas or [0])))
            .order_by(PurchaseItem.id.desc()).limit(400).all()):
        clave = f'm{item.material_id}' if item.material_id else f't{item.tool_id}'
        dato = {'presentation_id': item.presentation_id, 'order': numero_oc, 'cost': f(item.unit_cost_net),
                'factor': f(q4(D(item.warehouse_quantity) / D(item.commercial_quantity)))}
        ultimas.setdefault(clave, dato)
        ultimas.setdefault(f'p{item.presentation_id}', dato)
    return {'success': True, 'presentations': [_presentacion(x) for x in presentaciones], 'last': ultimas,
            'accounts': [{'id': c.id, 'type': c.account_type, 'bank': c.bank or '', 'holder': c.holder or '',
                          'clabe': c.clabe or '', 'number': c.account_number or ''} for c in p.accounts if c.is_active],
            'supplier': {'id': p.id, 'name': p.name, 'rfc': p.rfc or '', 'address': p.address or '',
                         'credit_days': p.credit_days or 0, 'lead_time_days': p.lead_time_days,
                         'temporary': p.is_temporary}}


