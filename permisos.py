"""Qué puede hacer cada perfil. Es la única lista: la usan las rutas y las plantillas.

Un permiso nuevo se agrega aquí y se exige con @requiere('permiso') en la ruta y
has_perm('permiso') en la plantilla. Ocultar un botón nunca basta: la ruta
también tiene que negarse.
"""
from functools import wraps

from flask import flash, jsonify, redirect, request, url_for
from flask_login import current_user

_REQUISITADOR = {
    'view_inventory', 'create_requisition', 'list_requisitions',
    'view_project_deliveries', 'view_movements_readonly', 'view_tools', 'reserve_tools',
    'purchase_requests_view', 'purchase_requests_create',
}
_ALMACENISTA = _REQUISITADOR | {
    'register_movements', 'view_material_usage_charts', 'manage_tools',
    'manage_materials', 'supply_requisitions', 'receipts_audit',
}

ROLE_PERMISSIONS = {
    'requisitador': _REQUISITADOR,
    # Hereda a Requisitador y además captura material cotizado por FP.
    'auditor': _REQUISITADOR | {'quotes_view', 'quotes_capture'},
    'almacenista': _ALMACENISTA,
    # Administrador en Materiales, Herramientas, Movimientos, Apartado de
    # Herramientas y Auditoría de Ingresos; Almacenista en todo lo demás.
    'almacenista_admin': _ALMACENISTA | {'warehouse_admin', 'view_costs', 'delete_movement', 'delete_tools'},
    # Solo consulta, acotada a su área y sin importes.
    'jefe_area': {
        'view_project_deliveries', 'view_movements_readonly', 'view_tools', 'reserve_tools',
        'purchase_requests_view',
    },
    # Consulta las páginas actuales y opera la sección COMPRAS.
    'ejecutivo_compras': {
        'view_inventory', 'list_requisitions', 'view_project_deliveries', 'view_movements_readonly',
        'view_material_usage_charts', 'view_tools', 'view_costs',
        'purchase_requests_view', 'purchase_requests_create', 'purchase_requests_manage',
        'suppliers_manage', 'orders_manage',
    },
    'admin': {'*'},
}

ROLE_LABELS = {
    'requisitador': 'Requisitador',
    'auditor': 'Auditor',
    'almacenista': 'Almacenista',
    'almacenista_admin': 'Almacenista Admin',
    'jefe_area': 'Jefe de Área',
    'ejecutivo_compras': 'Ejecutivo de Compras',
    'admin': 'Administrador',
}

# Roles que se comportan como requisitador (ven sus requisiciones, no las operan).
ROLES_REQUISITADOR = ('requisitador', 'auditor')
# Roles que atienden requisiciones desde almacén.
STAFF_ROLES = ('admin', 'almacenista', 'almacenista_admin')


def has_perm(user, perm):
    if not user.is_authenticated:
        return False
    perms = ROLE_PERMISSIONS.get(user.role, set())
    return '*' in perms or perm in perms


def roles_con(perm):
    return [rol for rol, perms in ROLE_PERMISSIONS.items() if '*' in perms or perm in perms]


def sin_permiso(mensaje='No tienes permiso para esta acción.'):
    """403 en JSON para las APIs; aviso y regreso al Dashboard para las páginas."""
    if request.path.startswith('/api/') or request.is_json or request.method != 'GET':
        return jsonify({'success': False, 'message': mensaje}), 403
    flash(mensaje, 'warning')
    return redirect(url_for('dashboard'))


def requiere(*perms):
    """Deja pasar si el usuario tiene alguno de los permisos."""
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            if not any(has_perm(current_user, p) for p in perms):
                return sin_permiso()
            return f(*a, **kw)
        return wrapper
    return deco
