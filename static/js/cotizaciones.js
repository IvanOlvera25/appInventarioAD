(function () {
    'use strict';
    const { esc, pesos, costo, cant, num, boton, redondear } = AD;
    const raiz = document.getElementById('cotizaciones'), porId = new Map();
    const centavos = v => Math.round((v + Number.EPSILON) * 100) / 100;

    const lista = new AD.Lista({
        raiz, url: '/api/cotizaciones', pestana: 'todas', exportar: '/api/cotizaciones/exportar',
        pintar: d => {
            d.items.forEach(c => porId.set(c.id, c));
            return d.items.length ? `<div class="table-responsive"><table class="aq-tabla tarjetas"><thead><tr><th>Cotización</th><th>FP</th><th>Entregable</th><th>Descripción</th><th class="num">Cantidad</th><th class="num">Costo unitario</th><th class="num">Subtotal</th><th>Auditoría</th><th class="acciones">Acciones</th></tr></thead><tbody>${d.items.map(c => `<tr>
                <td data-t="Cotización"><span class="folio">${esc(c.folio)}</span><div class="chico">${esc(c.author)}</div><div class="chico">${esc(c.date)}</div></td><td data-t="FP">${AD.fp(c.fp)}</td><td class="principal" data-t="Entregable"><strong>${esc(c.name)}</strong><div class="chico">${c.materials} material${c.materials === 1 ? '' : 'es'}</div></td>
                <td class="ancha chico" data-t="Descripción" style="max-width:280px">${esc(c.description) || '—'}</td><td class="num" data-t="Cantidad">${num(c.quantity, 0)}</td><td class="num" data-t="Costo unitario">${pesos(c.unit_total)}</td><td class="num fw-bold" data-t="Subtotal">${pesos(c.subtotal)}</td>
                <td data-t="Auditoría">${AD.pill(c.auditable ? 'entregada' : 'cancelada', c.auditable ? 'Auditable' : 'No auditable')}</td>
                <td class="acciones">${c.deleted ? boton('fa-eye', 'Ver cotización', `data-a="ver" data-id="${c.id}"`) + (c.can_delete ? boton('fa-rotate-left', 'Restaurar', `data-a="restaurar" data-id="${c.id}"`) : '')
                    : (c.can_edit ? boton(c.auditable ? 'fa-toggle-on' : 'fa-toggle-off', c.auditable ? 'Marcar como no auditable' : 'Marcar como auditable', `data-a="auditable" data-id="${c.id}" style="color:${c.auditable ? 'var(--aq-verde)' : ''}"`) : '')
                    + boton(c.can_edit ? 'fa-pen-to-square' : 'fa-eye', c.can_edit ? 'Editar' : 'Ver cotización', `data-a="ver" data-id="${c.id}"`) + (c.can_delete ? boton('fa-trash', 'Eliminar', `data-a="eliminar" data-id="${c.id}"`, 'rojo') : '')}</td></tr>`).join('')}</tbody></table></div>` : AD.vacio('No hay cotizaciones con esos filtros.', 'fa-calculator');
        },
        alCargar: d => { raiz.querySelector('[data-kpis]').innerHTML = AD.kpis([
            { icono: 'fa-calculator', color: 'azul', valor: num(d.kpis.activas, 0), texto: 'Cotizaciones activas' }, { icono: 'fa-circle-check', color: 'verde', valor: num(d.kpis.auditables, 0), texto: 'Auditables' },
            { icono: 'fa-dollar-sign', color: 'ambar', valor: pesos(d.kpis.subtotal), texto: 'Subtotal cotizado' }, { icono: 'fa-clipboard-check', color: 'violeta', valor: pesos(d.kpis.subtotal_auditable), texto: 'Subtotal auditable' }]); }
    });
    raiz.addEventListener('click', async e => {
        const b = e.target.closest('[data-a]'); if (!b) return;
        const c = porId.get(Number(b.dataset.id)), a = b.dataset.a;
        if (a === 'ver') return AD.ocupado(b, async () => formulario((await AD.get(`/api/cotizaciones/${c.id}`)).quotation));
        if (a === 'eliminar' && !await AD.confirmar({ titulo: `Eliminar ${c.folio}`, texto: `"${c.name}" pasará a la pestaña Eliminadas. Se puede restaurar cuando quieras.`, si: 'Eliminar', peligro: true })) return;
        AD.ocupado(b, async () => { const d = await AD.enviar(`/api/cotizaciones/${c.id}/${a}`, { auditable: !c.auditable }); AD.aviso(d.message); lista.cargar(); });
    });
    const nueva = document.getElementById('nuevaCotizacion'); if (nueva) nueva.onclick = () => formulario(null);

    function formulario(c) {
        const lectura = c && !c.can_edit, bloq = lectura ? 'disabled' : '';
        let fpElegida = c ? c.fp.fp : '', auditable = c ? c.auditable : true, llave = 0;
        const renglones = [];
        // Costo por unidad usada a partir del costo por unidad de almacén.
        const factor = r => r.unidad === 'alt' ? (!(Number(r.dimension) > 0) ? null : r.alt.type === 'ancho' && r.alt.unit === 'm' ? Number(r.dimension) : 1 / Number(r.dimension)) : 1;
        const sugerir = r => { const f = factor(r); r.suggested = r.cost === null || f === null ? null : redondear(r.cost * f, 6); };
        const unidadDe = r => r.unidad === 'alt' ? r.alt.label : r.unit;
        const v = AD.ventana({
            titulo: c ? `${esc(c.folio)}${c.deleted ? ' <span class="pill gris">Eliminada</span>' : ''}` : 'Nueva cotización', ancho: 'modal-orden', estatica: true,
            cuerpo: `<section class="aq-seccion"><h6><span class="paso">1</span>Datos del entregable</h6><div class="aq-campos">
                    <div class="c4"><label class="form-label">FP *</label><div><input class="form-control" data-c="fp" placeholder="Número, cliente o proyecto" value="${c ? esc([c.fp.fp, c.fp.project].filter(Boolean).join(' · ')) : ''}" ${bloq}></div></div>
                    <div class="c6"><label class="form-label">Nombre del entregable *</label><input class="form-control" data-c="nombre" maxlength="200" value="${esc(c?.name)}" ${bloq}></div><div class="c2"><label class="form-label">Cantidad *</label><input type="number" class="form-control" data-c="cantidad" min="1" step="1" inputmode="numeric" value="${c ? c.quantity : 1}" ${bloq}></div>
                    <div class="c8"><label class="form-label">Descripción</label><textarea class="form-control" rows="2" maxlength="3000" data-c="descripcion" ${bloq}>${esc(c?.description)}</textarea></div>
                    <div class="c4"><label class="form-label">Auditoría</label><div class="aq-opciones d-flex" data-aud><button type="button" class="flex-fill" data-v="1" ${bloq}>Sí auditable</button><button type="button" class="flex-fill" data-v="0" ${bloq}>No auditable</button></div></div></div></section>
                ${lectura ? '' : `<section class="aq-seccion"><h6><span class="paso">2</span>Agregar material</h6><div class="aq-campos"><div class="c4"><label class="form-label">Área</label><select class="form-select" data-c="area"><option value="">Todas las áreas</option>${PAGINA.areas.map(a => `<option>${esc(a)}</option>`).join('')}</select></div>
                    <div class="c8"><label class="form-label">Material</label><div><input class="form-control" data-c="buscar" placeholder="Código o nombre"></div></div></div></section>`}
                <section class="aq-seccion mb-0"><h6><span class="paso">${lectura ? 2 : 3}</span>Materiales incluidos</h6><div data-tabla></div><div class="aq-totales mt-3" data-totales></div></section>
                ${c ? `<details class="mt-3"><summary class="fw-semibold">Historial de cambios</summary><ul class="list-unstyled mt-2 mb-0">${c.history.map(h => `<li class="border-bottom py-2"><strong>${esc(h.action.charAt(0).toUpperCase() + h.action.slice(1))}</strong><div class="chico">${esc(h.user)} · ${esc(h.date)} · ${num(h.data.cantidad, 0)} entregable(s), ${h.data.materiales.length} material(es), ${pesos(h.data.subtotal)}</div></li>`).join('')}</ul></details>` : ''}`,
            pie: lectura ? '<button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button>' : `<button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button><button class="btn btn-primary" data-guardar>${c ? 'Guardar cambios' : 'Guardar cotización'}</button>`
        });
        const C = n => v.$(`[data-c="${n}"]`);
        const piezas = () => Math.max(0, Number(C('cantidad').value) || 0);

        function pintar() {
            v.$('[data-tabla]').innerHTML = !renglones.length ? '<p class="chico mb-0">Busca un material arriba para agregarlo.</p>' : `<div class="aq-scroll"><table class="aq-tabla" style="min-width:980px"><thead><tr><th>Material</th><th>Unidad</th><th>Cant. por entregable</th><th class="num">Cant. total</th><th>Costo unitario</th><th class="num">Subtotal por entregable</th><th></th></tr></thead><tbody>${renglones.map(r => `<tr data-k="${r.k}">
                <td><span class="fw-semibold">${esc(r.code)} · ${esc(r.name)}</span><div class="chico">${esc(r.area)}</div></td>
                <td>${r.alt ? `<div class="aq-opciones"><button type="button" class="${r.unidad === 'base' ? 'activa' : ''}" data-u="base" ${bloq}>${esc(r.unit)}</button><button type="button" class="${r.unidad === 'alt' ? 'activa' : ''}" data-u="alt" ${bloq}>${esc(r.alt.label)}</button></div>${r.unidad === 'alt' ? `<label class="chico d-flex align-items-center gap-1 mt-1">${r.alt.type === 'ancho' ? 'Ancho' : 'Largo'} <input type="number" class="form-control form-control-sm" style="width:80px" min="0" step="any" data-f="dimension" value="${r.dimension ?? ''}" ${bloq}> m</label>` : ''}` : esc(r.unit)}</td>
                <td><div class="input-group input-group-sm flex-nowrap" style="width:140px"><input type="number" class="form-control text-end" min="0" step="any" data-f="quantity" value="${r.quantity}" ${bloq} aria-label="Cantidad por entregable"><span class="input-group-text">${esc(unidadDe(r))}</span></div></td><td class="num" data-d="total"></td>
                <td><div class="input-group input-group-sm flex-nowrap" style="width:150px"><span class="input-group-text">$</span><input type="number" class="form-control text-end" min="0" step="any" data-f="unit_cost" value="${r.unit_cost}" ${bloq} aria-label="Costo unitario"></div><div class="chico mt-1" data-d="referencia"></div></td>
                <td class="num fw-semibold" data-d="subtotal"></td><td class="text-end">${lectura ? '' : boton('fa-trash', 'Quitar material', 'data-quitar', 'rojo')}</td></tr>`).join('')}</tbody></table></div>`;
            renglones.forEach(refrescar); totales();
        }
        function refrescar(r) {
            const f = v.$(`[data-k="${r.k}"]`); if (!f) return;
            const pone = (n, h) => { f.querySelector(`[data-d="${n}"]`).innerHTML = h; };
            pone('total', cant((Number(r.quantity) || 0) * piezas(), unidadDe(r)));
            pone('subtotal', pesos(centavos((Number(r.quantity) || 0) * (Number(r.unit_cost) || 0))));
            const dif = r.suggested === null ? 0 : redondear((Number(r.unit_cost) || 0) - r.suggested, 4);
            pone('referencia', r.suggested === null ? 'Sin costo histórico: captúralo' : `${dif ? `<span style="color:var(--aq-ambar);font-weight:600"><i class="fas fa-triangle-exclamation me-1"></i>${costo(Math.abs(dif))} ${dif > 0 ? 'arriba' : 'abajo'} del sugerido (${costo(r.suggested)})</span><br>` : ''}${esc(r.suggested_source)}`);
        }
        function totales() {
            const u = centavos(renglones.reduce((t, r) => t + centavos((Number(r.quantity) || 0) * (Number(r.unit_cost) || 0)), 0));
            v.$('[data-totales]').innerHTML = `<div><span>Costo por entregable</span><span>${pesos(u)}</span></div><div><span>Entregables</span><span>${num(piezas(), 0)}</span></div><div class="total"><span>Subtotal de la cotización</span><span>${pesos(u * piezas())}</span></div>`;
        }
        const marcarAud = () => v.$$('[data-v]').forEach(b => b.classList.toggle('activa', (b.dataset.v === '1') === auditable));
        v.$('[data-aud]').onclick = e => { const b = e.target.closest('[data-v]'); if (b) { auditable = b.dataset.v === '1'; marcarAud(); } };
        C('cantidad').oninput = () => { renglones.forEach(refrescar); totales(); };
        if (!lectura) {
            AD.comboFP(C('fp'), (f, i) => { fpElegida = f.fp; i.value = [f.fp, f.project].filter(Boolean).join(' · '); }, () => { fpElegida = ''; });
            AD.combo(C('buscar'), {
                buscar: async q => (await AD.get('/api/cotizaciones/materiales', { q, area: C('area').value })).items,
                pintar: m => `<strong>${esc(m.code)}</strong> ${esc(m.name)}<div class="chico">${esc(m.area)} · ${esc(m.unit)} · ${m.cost === null ? 'Sin costo histórico' : `${costo(m.cost)} por ${esc(m.unit)}`}</div>`,
                elegir: (m, i) => {
                    i.value = '';
                    if (renglones.some(r => r.id === m.id && !(r.alt && r.unidad === 'base'))) return AD.aviso(`${m.name} ya está en la lista. Cambia su cantidad ahí.`, 'aviso');
                    const r = { ...m, k: ++llave, unidad: 'base', dimension: m.alt ? m.alt.value : null, quantity: 1, suggested_source: m.source };
                    // Un mismo material puede ir dos veces solo si se captura en unidades distintas.
                    if (renglones.some(x => x.id === m.id)) r.unidad = 'alt';
                    sugerir(r); r.unit_cost = r.suggested ?? 0; renglones.push(r); pintar();
                    const q = v.$(`[data-k="${r.k}"] [data-f="quantity"]`); if (q) { q.focus(); q.select(); }
                }
            });
            C('area').onchange = () => C('buscar').focus();
        }
        v.$('[data-tabla]').addEventListener('input', e => {
            const r = renglones.find(x => x.k === Number(e.target.closest('[data-k]')?.dataset.k)), f = e.target.dataset.f; if (!r || !f) return;
            const igual = Number(r.unit_cost) === r.suggested;
            r[f] = e.target.value;
            if (f === 'dimension') { sugerir(r); r.suggested_source = r.source; if (igual && r.suggested !== null) { r.unit_cost = r.suggested; v.$(`[data-k="${r.k}"] [data-f="unit_cost"]`).value = r.unit_cost; } }
            refrescar(r); totales();
        });
        v.$('[data-tabla]').addEventListener('click', e => {
            const r = renglones.find(x => x.k === Number(e.target.closest('[data-k]')?.dataset.k)), u = e.target.closest('[data-u]'); if (!r) return;
            if (e.target.closest('[data-quitar]')) { renglones.splice(renglones.indexOf(r), 1); pintar(); }
            else if (u && u.dataset.u !== r.unidad) {
                const antes = factor(r), igual = r.suggested === null || Number(r.unit_cost) === r.suggested;
                r.unidad = u.dataset.u; const ahora = factor(r); sugerir(r); r.suggested_source = r.source;
                // El costo sugerido se cambia de unidad; el que se tecleó se convierte en la misma proporción.
                if (igual) r.unit_cost = r.suggested ?? r.unit_cost; else if (antes && ahora) r.unit_cost = redondear(r.unit_cost * ahora / antes, 6);
                pintar();
            }
        });
        const guardar = v.$('[data-guardar]');
        if (guardar) guardar.onclick = e => AD.ocupado(e.currentTarget, async () => {
            if (!fpElegida) throw new Error('Elige la FP de la lista.');
            if (!C('nombre').value.trim()) throw new Error('Escribe el nombre del entregable.');
            if (!renglones.length) throw new Error('Agrega al menos un material.');
            const mala = renglones.find(r => !(Number(r.quantity) > 0) || (r.unidad === 'alt' && !(Number(r.dimension) > 0)));
            if (mala) throw new Error(`Revisa la cantidad${mala.unidad === 'alt' ? ` y el ${mala.alt.type}` : ''} de ${mala.name}.`);
            const datos = {
                fp_code: fpElegida, name: C('nombre').value.trim(), description: C('descripcion').value.trim(), quantity: C('cantidad').value, auditable, version: c?.version,
                items: renglones.map(r => ({ line_id: r.line_id, material_id: r.id, unit_used: r.unidad === 'alt' ? r.alt.unit : r.unit, dimension: r.unidad === 'alt' ? r.dimension : null, quantity: r.quantity, unit_cost: r.unit_cost }))
            };
            const d = c ? await AD.enviar(`/api/cotizaciones/${c.id}`, datos, 'PUT') : await AD.enviar('/api/cotizaciones', datos);
            v.cerrar(); AD.aviso(d.message); lista.cargar();
        });
        if (c) c.items.forEach(i => renglones.push({ ...i, k: ++llave, unidad: i.unit_used === i.unit || !i.alt ? 'base' : 'alt', dimension: i.dimension || (i.alt && i.alt.value) }));
        marcarAud(); pintar();
    }

    lista.cargar();
})();
