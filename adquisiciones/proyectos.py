"""FP: vendedor y líder del proyecto, y buscador para los formularios."""
from flask import Blueprint, current_app, request
from flask_login import login_required
from sqlalchemy import case

from models import Project, db
from .comun import datos_fp, proyectos_que_coinciden

bp = Blueprint('proyectos', __name__)

CONSULTA_REMOTA = """
    SELECT i.regID AS fp, v.nombre AS vendedor, l.nombre AS lider
    FROM AD17_Proyectos.ID AS i
    LEFT JOIN AD17_Proyectos.Datos AS d
      ON d.regID = (SELECT MAX(x.regID) FROM AD17_Proyectos.Datos AS x WHERE x.fp = i.regID)
    LEFT JOIN AD17_Vendedores.Datos AS v
      ON v.regID = (SELECT MAX(x.regID) FROM AD17_Vendedores.Datos AS x WHERE x.vendID = d.vendedora)
    LEFT JOIN AD17_Lideres.Datos AS l
      ON l.regID = (SELECT MAX(x.regID) FROM AD17_Lideres.Datos AS x WHERE x.lideID = d.lider)
"""


def sincronizar_responsables():
    """Copia vendedor y líder de AD17_Proyectos a los proyectos locales.

    Solo lee de la base remota. Hace falta localmente para poder buscar por esos
    nombres y para saber quién lidera un proyecto.
    """
    remota = current_app.extensions['ad17']['remote_db']
    with remota.get_connection(database='AD17_Proyectos') as conn:
        with conn.cursor() as cursor:
            cursor.execute(CONSULTA_REMOTA)
            filas = {str(r['fp']): r for r in cursor.fetchall()}
    cambiados = 0
    for p in Project.query.all():
        r = filas.get(p.fp_code)
        if not r:
            continue
        vendedor, lider = (r['vendedor'] or '').strip() or None, (r['lider'] or '').strip() or None
        if (p.seller, p.leader) != (vendedor, lider):
            p.seller, p.leader = vendedor, lider
            cambiados += 1
    db.session.commit()
    return cambiados


@bp.route('/api/fp/buscar')
@login_required
def buscar():
    """FP por número, cliente, proyecto, vendedor o líder."""
    q = (request.args.get('q') or '').strip()
    consulta = Project.query
    if q:
        consulta = consulta.filter(Project.fp_code.in_(proyectos_que_coinciden(q)))
    filas = consulta.order_by(case((Project.fp_code.startswith(q, autoescape=True), 0), else_=1),
                              Project.id.desc()).limit(20).all()
    return {'success': True, 'items': [
        {'fp': p.fp_code, 'client': p.client or '', 'project': p.name or '',
         'seller': p.seller or '', 'leader': p.leader or ''} for p in filas]}


@bp.route('/api/fp/<fp_code>')
@login_required
def detalle(fp_code):
    return {'success': True, 'fp': datos_fp([fp_code]).get(fp_code)}
