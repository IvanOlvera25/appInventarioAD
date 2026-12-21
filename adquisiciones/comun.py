"""Piezas que comparten las páginas del proceso de adquisición."""
import io
import re
import secrets
import unicodedata
from datetime import datetime

import pandas as pd
from flask import current_app, has_request_context, jsonify, request, send_file
from flask_login import current_user
from sqlalchemy import or_, text

from models import AuditLog, Project, User, db
from utils import today_mx
from .costeo import CERO, D, q4, q6  # noqa: F401  (también los usan los demás módulos)

IVA = D('0.16')
POR_PAGINA = 25
EPS = D('0.0005')


def pesos(valor):
    """Redondeo a centavos."""
    return D(valor).quantize(D('0.01'))


class Rechazo(ValueError):
    """Error de validación con un mensaje para quien está capturando."""

    def __init__(self, mensaje, codigo=400):
        super().__init__(mensaje)
        self.codigo = codigo


_nivel = None


def _aislamiento():
    """READ COMMITTED, salvo que el servidor lleve bitácora binaria por sentencia:
    ahí InnoDB lo rechaza y se usa SERIALIZABLE."""
    global _nivel
    if _nivel is None:
        try:
            with db.engine.connect() as conn:
                activa, formato = conn.execute(text('SELECT @@global.log_bin, @@session.binlog_format')).first()
            _nivel = 'SERIALIZABLE' if int(activa) and str(formato).upper() == 'STATEMENT' else 'READ COMMITTED'
        except Exception:
            return 'READ COMMITTED'
    return _nivel


def sin_candados():
    """¿Puede leerse el procedimiento de FP sin bloquear lo que otros están moviendo?"""
    return _aislamiento() == 'READ COMMITTED'


def transaccion_nueva():
    """Empieza la operación viendo siempre lo último que guardaron los demás.

    Con el aislamiento de fábrica (REPEATABLE READ) la foto de la base se toma al
    cargar al usuario. Quien espera el candado de una orden seguía viéndola como
    estaba antes, y se podía recibir o pedir dos veces lo mismo.
    """
    db.session.rollback()
    db.session.connection(execution_options={'isolation_level': _aislamiento()})


def responder(funcion):
    """Ejecuta una operación en una sola transacción y la contesta en JSON.

    Con Rechazo se deshace todo y se devuelve el mensaje. Cualquier otro error
    también deshace, pero se registra y no se le enseña el detalle al usuario.
    """
    try:
        transaccion_nueva()
        datos = funcion() or {}
        db.session.commit()
        return jsonify({'success': True, **datos})
    except Rechazo as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), e.codigo
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Error en %s %s', request.method, request.path)
        return jsonify({'success': False, 'message': 'No se pudo completar la operación. '
                                                     'No se guardó nada; intenta de nuevo.'}), 500


def bloquear(modelo, registro_id, si_no_existe='El registro ya no existe.'):
    """Toma la fila para esta transacción: dos personas no la cambian a la vez."""
    if not db.session.query(modelo.id).filter(modelo.id == registro_id).with_for_update().first():
        raise Rechazo(si_no_existe, 404)


# ===== LECTURA DE DATOS CAPTURADOS =====

def cuerpo():
    return request.get_json(silent=True) or request.form.to_dict() or {}


def texto(datos, clave, maximo=255, requerido=None):
    valor = str(datos.get(clave) or '').strip()
    if not valor and requerido:
        raise Rechazo(requerido)
    if len(valor) > maximo:
        raise Rechazo(f'El texto es demasiado largo (máximo {maximo} caracteres).')
    return valor or None


def fecha(datos, clave, etiqueta='La fecha'):
    valor = str(datos.get(clave) or '').strip()
    if not valor:
        return None
    try:
        return datetime.strptime(valor, '%Y-%m-%d').date()
    except ValueError:
        raise Rechazo(f'{etiqueta} no es válida.')


def numero(valor, etiqueta, minimo=None, permitir_cero=False, omision=None):
    if valor in (None, ''):
        if omision is not None:
            return D(omision)
        raise Rechazo(f'{etiqueta} es obligatorio.')
    try:
        n = D(str(valor).replace(',', '').strip())
        if not n.is_finite():
            raise ValueError
    except Exception:
        raise Rechazo(f'{etiqueta} no es un número válido.')
    piso = CERO if minimo is None else D(minimo)
    if n < piso or (n == 0 and not permitir_cero):
        raise Rechazo(f'{etiqueta} debe ser mayor a {piso.normalize():f}.')
    return n


_SINONIMOS = {
    'pza': ('pieza', 'piezas', 'pz', 'pzas', 'pzs'), 'm': ('metro', 'metros', 'mt', 'mts', 'ml'),
    'm2': ('metro cuadrado', 'metros cuadrados', 'mt2', 'mts2'), 'rollo': ('rol', 'rollos', 'roles'),
    'lt': ('l', 'litro', 'litros', 'lts'), 'kg': ('kilo', 'kilos', 'kilogramo', 'kilogramos', 'kgs'),
    'paquete': ('paquetes', 'paq'), 'caja': ('cajas',), 'cubeta': ('cubetas',), 'millar': ('millares',),
    'serv': ('servicio', 'servicios'), 'juego': ('juegos', 'jgo'), 'par': ('pares',),
}
_CANONICA = {alias: base for base, lista in _SINONIMOS.items() for alias in lista}
_ENTERAS = {'pza', 'paquete', 'rollo', 'cubeta', 'millar', 'caja', 'serv', 'juego', 'par'}


def unidad_canonica(unidad):
    """'Piezas', 'pz' y 'pza' son la misma unidad."""
    n = normalizar(unidad)
    return _CANONICA.get(n, n)


def es_entera(unidad):
    return unidad_canonica(unidad) in _ENTERAS


def exigir_unidad(cantidad, unidad, etiqueta='La cantidad'):
    """Las piezas van enteras; los metros y demás medidas admiten decimales."""
    if es_entera(unidad) and cantidad != cantidad.to_integral_value():
        raise Rechazo(f'{etiqueta} debe ser un número entero de {unidad}.')
    return q4(cantidad)


def normalizar(valor):
    """Sin acentos, mayúsculas ni puntuación: para comparar nombres."""
    s = unicodedata.normalize('NFKD', str(valor or '')).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', ' ', s.casefold()).strip()


def patron(termino):
    """LIKE literal: escapa los comodines que escriba el usuario."""
    return '%' + termino.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'


def contiene(columnas, termino):
    p = patron(termino)
    return or_(*[c.ilike(p, escape='!') for c in columnas])


# ===== FP =====

def proyectos_que_coinciden(termino):
    """Subconsulta con las FP cuyo número, nombre, cliente, vendedor o líder coincide."""
    limpio = re.sub(r'^\s*fp\s*', '', termino, flags=re.I) or termino
    return db.session.query(Project.fp_code).filter(or_(
        contiene([Project.fp_code, Project.name, Project.client, Project.seller, Project.leader], termino),
        Project.fp_code.ilike(patron(limpio), escape='!')))


def datos_fp(codigos):
    """{fp: datos de la nota contextual} para pintar las FP sin una consulta por renglón."""
    codigos = {c for c in codigos if c}
    if not codigos:
        return {}
    return {p.fp_code: {'fp': p.fp_code, 'client': p.client or '', 'project': p.name or '',
                        'seller': p.seller or '', 'leader': p.leader or ''}
            for p in Project.query.filter(Project.fp_code.in_(codigos)).all()}


def validar_fp(datos, clave='fp_code'):
    fp = re.sub(r'^\s*fp\s*', '', str(datos.get(clave) or ''), flags=re.I).strip()
    if not fp:
        return None
    if not Project.query.filter_by(fp_code=fp).first():
        raise Rechazo(f'No existe la FP {fp}. Elígela de la lista de sugerencias.')
    return fp


def es_lider_del_proyecto(user, proyecto):
    """El líder viene de AD17_Proyectos como nombre; se compara con el del empleado."""
    lider = normalizar(getattr(proyecto, 'leader', None))
    return bool(lider) and lider in {normalizar(user.employee_name), normalizar(user.username)}


# ===== BITÁCORA =====

def bitacora(tabla, registro_id, accion, cambios=None, notas=None):
    """Anota en audit_log dentro de la transacción en curso."""
    usuario = current_user.id if has_request_context() and current_user.is_authenticated else None
    ip = request.remote_addr if has_request_context() else None
    base = dict(table_name=tabla, record_id=registro_id, action=accion, changed_by=usuario,
                ip_address=ip, notes=notas)
    if not cambios:
        db.session.add(AuditLog(**base))
        return
    for campo, (antes, despues) in cambios.items():
        if str(antes if antes is not None else '') != str(despues if despues is not None else ''):
            db.session.add(AuditLog(**base, field_name=campo,
                                    old_value=None if antes is None else str(antes),
                                    new_value=None if despues is None else str(despues)))


def historial(tabla, registro_ids):
    ids = registro_ids if isinstance(registro_ids, (list, tuple, set)) else [registro_ids]
    filas = (AuditLog.query.filter(AuditLog.table_name == tabla, AuditLog.record_id.in_(list(ids) or [0]))
             .order_by(AuditLog.id.desc()).limit(100).all())
    return [{'date': momento(f.changed_at), 'user': f.author.username if f.author else 'Sistema',
             'action': f.action, 'field': f.field_name, 'old': f.old_value, 'new': f.new_value,
             'notes': f.notes or ''} for f in filas]


# ===== SALIDA =====

def momento(dt):
    return dt.strftime('%d/%m/%Y %H:%M') if dt else ''


def iso(d):
    return d.isoformat() if d else None


def f(valor):
    """Decimal → float para JSON."""
    return float(valor) if valor is not None else None


def nombres_de_usuario(ids):
    ids = {i for i in ids if i}
    return dict(db.session.query(User.id, User.username).filter(User.id.in_(ids)).all()) if ids else {}


def paginar(consulta, por_pagina=POR_PAGINA):
    p = consulta.paginate(page=request.args.get('page', 1, type=int), per_page=por_pagina, error_out=False)
    return p.items, {'page': p.page, 'pages': max(p.pages, 1), 'total': p.total, 'per_page': por_pagina}


def excel(filas, nombre, hoja='Datos'):
    """Descarga un .xlsx con el ancho de columnas ajustado."""
    salida = io.BytesIO()
    datos = [{k: _celda(v) for k, v in fila.items()} for fila in filas]
    with pd.ExcelWriter(salida, engine='openpyxl') as escritor:
        tabla = pd.DataFrame(datos)
        tabla.to_excel(escritor, index=False, sheet_name=hoja[:31])
        ws = escritor.sheets[hoja[:31]]
        for i, columna in enumerate(tabla.columns, start=1):
            largo = max([len(str(columna))] + [len(str(v)) for v in tabla[columna].head(500)])
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(largo + 2, 60)
        ws.freeze_panes = 'A2'
    salida.seek(0)
    return send_file(salida, as_attachment=True,
                     download_name=f"{nombre}_{today_mx().strftime('%Y%m%d')}.xlsx",
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _celda(valor):
    # Un texto que empieza con = + - @ se ejecutaría como fórmula al abrir el archivo.
    if isinstance(valor, str) and valor[:1] in ('=', '+', '-', '@'):
        return "'" + valor
    return valor


def folio(modelo, columna, prefijo, registro):
    """Folio consecutivo a partir del id: SC-001482, OC-000231, COT-000312."""
    setattr(registro, columna, f'{prefijo}-{registro.id:06d}')


def folio_provisional():
    return 'TMP-' + secrets.token_hex(12)

