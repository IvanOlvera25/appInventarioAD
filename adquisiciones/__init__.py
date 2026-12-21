"""Proceso de adquisición: solicitudes, proveedores, órdenes, auditoría de
ingresos, costeo por capas, cotizaciones y notificaciones.

app.py llama a preparar_base() en el arranque (también bajo WSGI) y a
registrar(app) para montar las páginas.
"""


def registrar(app):
    from . import (auditoria, costeo, costos_material, cotizaciones, notificaciones, ordenes, proveedores,
                   proyectos, solicitudes)
    for modulo in (notificaciones, proyectos, solicitudes, proveedores, ordenes, auditoria, cotizaciones, costeo):
        app.register_blueprint(modulo.bp)
    costeo.activar()
    costos_material.activar()
