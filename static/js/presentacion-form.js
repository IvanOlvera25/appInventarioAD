/* Alta y edición de una presentación comercial (clave/modelo de un proveedor).
   La usan la ficha del proveedor y el formulario de Orden de Compra. */
window.PresentacionForm = (function () {
    'use strict';
    const { esc } = AD;
    // El servidor tiene la última palabra; esto solo decide si se pide la proporción.
    const ALIAS = { pieza: 'pza', piezas: 'pza', pz: 'pza', pzas: 'pza', pzs: 'pza', metro: 'm', metros: 'm', mt: 'm', mts: 'm', ml: 'm', l: 'lt', litro: 'lt', litros: 'lt', lts: 'lt', rollos: 'rollo', kilo: 'kg', kilos: 'kg', cajas: 'caja', paquetes: 'paquete', cubetas: 'cubeta' };
    const limpia = u => { const n = String(u || '').normalize('NFKD').replace(/[^\w ]/g, '').toLowerCase().trim(); return ALIAS[n] || n; };

    // `articulo`: {material_id|tool_id, code, name, warehouse_unit}. Sin él se elige de la lista.
    function abrir({ proveedor, unidades, articulo, previa, origen, alGuardar }) {
        let elegido = previa ? { material_id: previa.material_id, tool_id: previa.tool_id, code: previa.code, name: previa.name, warehouse_unit: previa.warehouse_unit } : articulo;
        const opciones = previa && !unidades.includes(previa.unit) ? [previa.unit, ...unidades] : unidades;
        const v = AD.ventana({
            titulo: previa ? 'Editar presentación' : 'Registrar nueva presentación', ancho: 'modal-lg', estatica: true,
            cuerpo: `<div class="aq-campos">
                <div class="c12"><label class="form-label">Artículo de almacén *</label><div><input class="form-control" data-p="articulo" placeholder="Busca por código o nombre y elige de la lista" ${elegido ? 'readonly' : ''} value="${elegido ? esc(`${elegido.code} · ${elegido.name}`) : ''}"></div></div>
                <div class="c4"><label class="form-label">Clave / modelo del proveedor *</label><input class="form-control" data-p="sku" maxlength="120" value="${esc(previa?.sku)}"></div>
                <div class="c8"><label class="form-label">Nombre comercial</label><input class="form-control" data-p="nombre" maxlength="200" value="${esc(previa?.commercial_name)}"></div>
                <div class="c4"><label class="form-label">Se compra por *</label><select class="form-select" data-p="unidad"><option value="">Elige la unidad…</option>${opciones.map(u => `<option ${u === previa?.unit ? 'selected' : ''}>${esc(u)}</option>`).join('')}</select></div>
                <div class="c4"><label class="form-label">Costo por unidad, sin IVA *</label><div class="input-group"><span class="input-group-text">$</span><input type="number" class="form-control" data-p="costo" min="0" step="any" inputmode="decimal" value="${previa ? previa.cost : ''}"></div></div>
                <div class="c4" data-p="cajaFactor"><label class="form-label">Equivale en almacén a *</label><div class="input-group"><span class="input-group-text" data-p="uno">1 =</span><input type="number" class="form-control" data-p="factor" min="0" step="any" inputmode="decimal" value="${previa ? previa.factor : ''}"><span class="input-group-text" data-p="ualm"></span></div></div>
                <div class="c12 chico" data-p="nota"></div></div>`,
            pie: '<button class="btn btn-light border" data-bs-dismiss="modal">Volver</button><button class="btn btn-primary" data-guardar>Guardar presentación</button>'
        });
        const P = n => v.$(`[data-p="${n}"]`);
        const misma = () => elegido && P('unidad').value && limpia(P('unidad').value) === limpia(elegido.warehouse_unit);
        const acomodar = () => {
            P('ualm').textContent = elegido ? elegido.warehouse_unit : '';
            P('uno').textContent = `1 ${P('unidad').value || ''} =`;
            P('cajaFactor').hidden = !!misma();
            P('nota').textContent = misma() ? 'Se compra en la misma unidad que maneja Almacén: no necesita equivalencia.' : elegido ? `Almacén lo maneja en ${elegido.warehouse_unit}; esa unidad no cambia.` : '';
        };
        P('unidad').onchange = acomodar;
        if (!elegido) {
            const buscar = async q => {
                const [m, h] = await Promise.all([AD.get('/api/solicitudes/catalogo', { tipo: 'material', q }), AD.get('/api/solicitudes/catalogo', { tipo: 'herramienta', q })]);
                return [...m.items.map(x => ({ ...x, clase: 'Material' })), ...h.items.map(x => ({ ...x, clase: 'Herramienta' }))];
            };
            AD.combo(P('articulo'), {
                buscar, limpiar: () => { elegido = null; acomodar(); },
                pintar: f => `<strong>${esc(f.code)}</strong> ${esc(f.name)}<div class="chico">${esc([f.clase, f.category, f.unit].filter(Boolean).join(' · '))}</div>`,
                elegir: (f, i) => { elegido = { [f.clase === 'Material' ? 'material_id' : 'tool_id']: f.id, code: f.code, name: f.name, warehouse_unit: f.unit }; i.value = `${f.code} · ${f.name}`; acomodar(); }
            });
        }
        v.$('[data-guardar]').onclick = e => AD.ocupado(e.currentTarget, async () => {
            if (!elegido) throw new Error('Elige el artículo de almacén de la lista.');
            const datos = {
                material_id: elegido.material_id, tool_id: elegido.tool_id, sku: P('sku').value.trim(), commercial_name: P('nombre').value.trim(),
                unit: P('unidad').value, cost: P('costo').value, factor: misma() ? 1 : P('factor').value, source: origen
            };
            const d = previa ? await AD.enviar(`/api/presentaciones/${previa.id}`, datos, 'PUT') : await AD.enviar(`/api/proveedores/${proveedor}/presentaciones`, datos);
            v.cerrar(); AD.aviso(d.message); alGuardar(d.presentation);
        });
        acomodar();
    }
    return { abrir };
})();
