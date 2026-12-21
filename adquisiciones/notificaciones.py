"""Notificaciones por persona: campana, panel lateral, lectura y decisiones."""
from flask import Blueprint
from flask_login import current_user, login_required

from models import User, db
from permisos import roles_con
from utils import now_mx
from .comun import Rechazo, cuerpo, momento, nombres_de_usuario, responder
from .modelos import Notification

bp = Blueprint('notificaciones', __name__)

# acción → función(context_id, decision) que la resuelve. La registra quien es
# dueño del proceso (ver registrar_accion).
ACCIONES = {}


def registrar_accion(nombre, funcion):
    ACCIONES[nombre] = funcion


def avisar(usuarios, kind, titulo, mensaje=None, url=None, severidad='info',
           contexto=(None, None), accion=None, excepto=None):
    """Crea un aviso por destinatario en la transacción en curso.

    `usuarios` acepta ids o usuarios; `excepto` es el id de quien hizo el cambio.
    """
    autor = current_user.id if current_user and current_user.is_authenticated else None
    ids = {getattr(u, 'id', u) for u in usuarios} - {excepto, None}
    for user_id in ids:
        db.session.add(Notification(
            user_id=user_id, kind=kind, title=titulo[:200], message=mensaje, url=url, severity=severidad,
            context_type=contexto[0], context_id=contexto[1], action=accion, created_by=autor))
    return len(ids)


def usuarios_con(perm):
    return [i for (i,) in db.session.query(User.id).filter(User.role.in_(roles_con(perm))).all()]


def usuarios_excepto_rol(*roles):
    return [i for (i,) in db.session.query(User.id).filter(User.role.notin_(roles)).all()]


def cerrar_contexto(tipo, contexto_id, resultado):
    """Marca como resueltos los avisos de algo que ya se decidió por otro lado."""
    ahora = now_mx()
    Notification.query.filter(Notification.context_type == tipo, Notification.context_id == contexto_id,
                              Notification.action.isnot(None), Notification.resolved_at.is_(None)).update(
        {'result': resultado, 'resolved_at': ahora, 'read_at': db.func.coalesce(Notification.read_at, ahora)},
        synchronize_session=False)


def sin_leer(user):
    return Notification.query.filter_by(user_id=user.id, read_at=None).count()


def _mias():
    return Notification.query.filter_by(user_id=current_user.id)


@bp.route('/api/notificaciones')
@login_required
def listar():
    filas = _mias().order_by(Notification.id.desc()).limit(60).all()
    autores = nombres_de_usuario([n.created_by for n in filas])
    return {'success': True, 'unread': sin_leer(current_user), 'items': [{
        'id': n.id, 'kind': n.kind, 'severity': n.severity, 'title': n.title, 'message': n.message or '',
        'url': n.url, 'read': n.read_at is not None, 'date': momento(n.created_at),
        'author': autores.get(n.created_by, 'Sistema'),
        'needs_decision': bool(n.action in ACCIONES and not n.resolved_at),
        'result': n.result, 'resolved_at': momento(n.resolved_at),
    } for n in filas]}


@bp.route('/api/notificaciones/contador')
@login_required
def contador():
    return {'success': True, 'unread': sin_leer(current_user)}


@bp.route('/api/notificaciones/leer', methods=['POST'])
@login_required
def marcar_leidas():
    """Marca una (id) o todas."""
    def operacion():
        consulta = _mias().filter(Notification.read_at.is_(None))
        una = cuerpo().get('id')
        if una:
            consulta = consulta.filter(Notification.id == int(una))
        consulta.update({'read_at': now_mx()}, synchronize_session=False)
        return {'unread': sin_leer(current_user)}
    return responder(operacion)


@bp.route('/api/notificaciones/<int:aviso_id>/resolver', methods=['POST'])
@login_required
def resolver(aviso_id):
    def operacion():
        aviso = _mias().filter_by(id=aviso_id).first()
        if not aviso:
            raise Rechazo('Esa notificación no es tuya o ya no existe.', 404)
        if aviso.action not in ACCIONES:
            raise Rechazo('Esta notificación no pide una decisión.')
        if aviso.resolved_at:
            raise Rechazo('Esta solicitud ya se resolvió.')
        decision = (cuerpo().get('decision') or '').strip()
        if decision not in ('aceptar', 'rechazar'):
            raise Rechazo('Indica si aceptas o rechazas.')
        mensaje = ACCIONES[aviso.action](aviso.context_id, decision)
        cerrar_contexto(aviso.context_type, aviso.context_id, 'aceptada' if decision == 'aceptar' else 'rechazada')
        return {'message': mensaje, 'unread': sin_leer(current_user)}
    return responder(operacion)


