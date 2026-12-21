(function () {
    'use strict';
    const { esc, pesos, costo, cant, boton } = AD;
    const raiz = document.getElementById('proveedores'), porId = new Map();
    let vista = localStorage.getItem('proveedores_vista') === 'tarjetas' ? 'tarjetas' : 'tabla';

    const ordenes = p => p.orders ? `<a class="fw-bold text-decoration-none" href="/ordenes-compra?proveedor=${p.id}" title="Ver sus órdenes">${p.orders}</a>` : '0';
    const metodo = p => p.accounts ? `<span class="pill azul">${p.accounts} método${p.accounts === 1 ? '' : 's'}</span>` : '<span class="pill rojo">Sin método</span>';
    const pendientes = p => p.pending_total ? `<strong>${pesos(p.pending_total)}</strong><div class="chico">${pesos(p.pending_net)} sin IVA</div>` : '<span class="chico">Sin adeudo</span>';
    const acciones = p => boton('fa-pen-to-square', 'Abrir ficha', `data-a="ficha" data-id="${p.id}"`) + boton('fa-power-off', p.active ? 'Deshabilitar' : 'Habilitar', `data-a="estado" data-id="${p.id}"`, p.active ? 'rojo' : '');
    const etiquetas = p => (p.temporary ? ' <span class="pill ambar">Datos por completar</span>' : '') + (p.active ? '' : ' <span class="pill gris">Deshabilitado</span>');
    const contacto = p => [p.contact, p.phone, p.email].filter(Boolean).map(esc).join('<br>') || '<span class="chico">Sin contacto</span>';

    const tabla = d => `<div class="table-responsive"><table class="aq-tabla tarjetas"><thead><tr><th>Proveedor</th><th>Contacto</th><th>Pago</th><th class="num">Órdenes</th><th class="num">Por entregar</th><th class="num">Por pagar</th><th class="num">Importe pendiente</th><th class="acciones">Acciones</th></tr></thead><tbody>
        ${d.items.map(p => `<tr class="${p.active ? '' : 'apagado'}"><td class="principal" data-t="Proveedor"><strong>${esc(p.name)}</strong>${etiquetas(p)}<div class="chico">${esc([p.code, p.rfc].filter(Boolean).join(' · '))}</div></td><td data-t="Contacto" class="chico">${contacto(p)}</td><td data-t="Pago">${metodo(p)}</td>
            <td class="num" data-t="Órdenes">${ordenes(p)}</td><td class="num" data-t="Por entregar">${p.to_deliver}</td><td class="num" data-t="Por pagar">${p.to_pay}</td><td class="num" data-t="Importe pendiente">${pendientes(p)}</td><td class="acciones">${acciones(p)}</td></tr>`).join('')}</tbody></table></div>`;
    const tarjetas = d => `<div class="aq-rejilla">${d.items.map(p => `<div class="aq-tarjeta ${p.active ? '' : 'apagado'}"><div class="d-flex justify-content-between gap-2"><strong>${esc(p.name)}</strong>${metodo(p)}</div><div class="chico mb-2">${esc([p.code, p.rfc].filter(Boolean).join(' · '))}${etiquetas(p)}</div><div class="chico mb-2">${contacto(p)}</div>
        <dl class="aq-datos mt-auto" style="grid-template-columns:repeat(3,1fr)"><div><dt>Órdenes</dt><dd>${ordenes(p)}</dd></div><div><dt>Por entregar</dt><dd>${p.to_deliver}</dd></div><div><dt>Por pagar</dt><dd>${p.to_pay}</dd></div></dl><div class="mt-2">${pendientes(p)}</div><div class="pie">${acciones(p)}</div></div>`).join('')}</div>`;

    const lista = new AD.Lista({
        raiz, url: '/api/proveedores', pestana: 'todos', exportar: '/api/proveedores/exportar',
        pintar: d => { d.items.forEach(p => porId.set(p.id, p)); return d.items.length ? (vista === 'tabla' ? tabla(d) : tarjetas(d)) : AD.vacio('No hay proveedores con esos filtros.', 'fa-store'); },
        alCargar: d => { raiz.querySelector('[data-kpis]').innerHTML = AD.kpis([
            { icono: 'fa-store', color: 'azul', valor: AD.num(d.kpis.total, 0), texto: 'Proveedores' }, { icono: 'fa-circle-check', color: 'verde', valor: AD.num(d.kpis.habilitados, 0), texto: 'Habilitados para compra' },
            { icono: 'fa-truck', color: 'ambar', valor: AD.num(d.kpis.por_entregar, 0), texto: 'Con orden pendiente de entrega' }, { icono: 'fa-credit-card', color: 'rojo', valor: AD.num(d.kpis.sin_metodo, 0), texto: 'Sin método de pago' }]); }
    });
    const marcarVista = () => raiz.querySelectorAll('[data-vista]').forEach(b => { b.classList.toggle('activa', b.dataset.vista === vista); b.setAttribute('aria-pressed', b.dataset.vista === vista); });
    raiz.addEventListener('click', async e => {
        const w = e.target.closest('[data-vista]'), b = e.target.closest('[data-a]');
        if (w) { vista = w.dataset.vista; localStorage.setItem('proveedores_vista', vista); marcarVista(); if (lista.datos) raiz.querySelector('[data-lista]').innerHTML = lista.pintar(lista.datos); return; }
        if (!b) return;
        const p = porId.get(Number(b.dataset.id));
        if (b.dataset.a === 'ficha') return abrirFicha(p.id);
        const si = p.active ? 'Deshabilitar' : 'Habilitar';
        if (await AD.confirmar({ titulo: `${si} proveedor`, peligro: p.active, si, texto: p.active ? `${p.name} dejará de aparecer al crear órdenes y solicitudes. Sus órdenes e historial no cambian.` : `${p.name} volverá a estar disponible para comprar.` }))
            AD.ocupado(b, async () => { const d = await AD.enviar(`/api/proveedores/${p.id}/estado`, { active: !p.active }); AD.aviso(d.message); lista.cargar(); });
    });
    const imp = document.getElementById('importar');
    imp.onclick = () => AD.ocupado(imp, async () => { const d = await AD.enviar('/api/proveedores/importar', {}); AD.aviso(d.message); lista.cargar(); });
    document.getElementById('nuevoProveedor').onclick = () => ficha(null);

    async function abrirFicha(id, pestana) {
        try { ficha((await AD.get(`/api/proveedores/${id}`)).supplier, pestana); } catch (e) { AD.aviso(e.message, 'error'); }
    }

    // ── Ficha ───────────────────────────────────────────────────
    function ficha(p, pestana = 'general') {
        const s = p ? p.summary : null, val = k => esc(p ? p[k] : '');
        const campo = (k, t, c, extra = '') => `<div class="${c}"><label class="form-label">${t}</label><input class="form-control" data-g="${k}" value="${val(k)}" ${extra}></div>`;
        const v = AD.ventana({
            titulo: p ? `${esc(p.name)} ${p.active ? '' : '<span class="pill gris">Deshabilitado</span>'}` : 'Nuevo proveedor', ancho: 'modal-xl', estatica: true,
            cuerpo: `${p ? `<dl class="aq-datos mb-3"><div><dt>Órdenes</dt><dd>${s.orders ? `<a href="/ordenes-compra?proveedor=${p.id}">${s.orders}</a>` : 0}</dd></div><div><dt>Por entregar</dt><dd>${s.to_deliver}</dd></div><div><dt>Por pagar</dt><dd>${s.to_pay}</dd></div><div><dt>Pendiente sin IVA</dt><dd>${pesos(s.pending_net)}</dd></div><div><dt>Pendiente con IVA</dt><dd>${pesos(s.pending_total)}</dd></div></dl>` : ''}
                <div class="aq-pestanas mb-3" style="padding:0"><button type="button" data-p="general">Datos y contacto</button><button type="button" data-p="cuentas">Datos de pago<span class="n" data-n="cuentas"></span></button>${p ? '<button type="button" data-p="materiales">Materiales<span class="n" data-n="materiales"></span></button><button type="button" data-p="historial">Historial</button>' : ''}</div>
                <div data-hoja="general"><div class="aq-campos">${campo('name', 'Nombre o razón social *', 'c6', 'maxlength="200"')}${campo('rfc', 'RFC', 'c3', 'maxlength="20" style="text-transform:uppercase"')}${campo('reference', 'Referencia', 'c3', 'maxlength="200"')}
                    ${campo('address', 'Domicilio', 'c12', 'maxlength="1000"')}${campo('contact_name', 'Contacto', 'c6', 'maxlength="200"')}${campo('contact_secondary', 'Contacto alterno', 'c6', 'maxlength="200"')}
                    ${campo('phone', 'Teléfono', 'c3', 'maxlength="60" type="tel"')}${campo('email', 'Correo', 'c5', 'maxlength="200" type="email"')}${campo('credit_days', 'Días de crédito', 'c2', 'type="number" min="0" step="1"')}${campo('lead_time_days', 'Entrega (días)', 'c2', 'type="number" min="0" step="1"')}
                    <div class="c12"><label class="form-label">Notas</label><textarea class="form-control" rows="2" maxlength="2000" data-g="notes">${val('notes')}</textarea></div>
                    ${p && p.from_pagos ? '<div class="c12 aq-aviso azul">Este proveedor viene de la app de Pagos. Lo que cambies aquí queda solo en Inventario: no modifica Pagos.</div>' : ''}</div></div>
                <div data-hoja="cuentas" hidden></div><div data-hoja="materiales" hidden></div><div data-hoja="historial" hidden>${p ? AD.historial(p.history) : ''}</div>`,
            pie: `<button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button><button class="btn btn-primary" data-guardar>${p ? 'Guardar cambios' : 'Registrar proveedor'}</button>`
        });
        const hoja = n => v.$(`[data-hoja="${n}"]`);
        const mostrar = n => { v.$$('[data-p]').forEach(b => b.classList.toggle('activa', b.dataset.p === n)); v.$$('[data-hoja]').forEach(h => { h.hidden = h.dataset.hoja !== n; }); v.$('[data-guardar]').hidden = n === 'materiales' || n === 'historial'; };
        v.$$('[data-p]').forEach(b => { b.onclick = () => mostrar(b.dataset.p); });

        // Cuentas
        const cuentas = p ? p.accounts.map(c => ({ ...c })) : [];
        const TIPOS = [...new Set(['Transferencia', 'Efectivo', 'Tarjeta', 'Cheque', ...PAGINA.tipos.filter(Boolean)])];
        const pintarCuentas = () => {
            v.$('[data-n="cuentas"]').textContent = cuentas.filter(c => c.active !== false).length;
            hoja('cuentas').innerHTML = (cuentas.length ? cuentas.map((c, i) => `<div class="aq-seccion ${c.active === false ? 'opacity-50' : ''}" data-i="${i}"><div class="aq-campos">
                <div class="c3"><label class="form-label">Tipo</label><select class="form-select" data-k="type">${[...new Set([c.type || 'Transferencia', ...TIPOS])].map(t => `<option ${t === c.type ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select></div>
                <div class="c4"><label class="form-label">Banco</label><input class="form-control" data-k="bank" maxlength="120" value="${esc(c.bank)}"></div><div class="c5"><label class="form-label">Titular</label><input class="form-control" data-k="holder" maxlength="200" value="${esc(c.holder)}"></div>
                <div class="c5"><label class="form-label">CLABE (18 dígitos)</label><input class="form-control" data-k="clabe" maxlength="24" inputmode="numeric" value="${esc(c.clabe)}"></div><div class="c4"><label class="form-label">Número de cuenta</label><input class="form-control" data-k="number" maxlength="40" value="${esc(c.number)}"></div>
                <div class="c3 d-flex align-items-end justify-content-end"><button type="button" class="btn btn-sm btn-light border" data-quitar>${c.id ? (c.active === false ? 'Habilitar' : 'Deshabilitar') : 'Quitar'}</button></div></div></div>`).join('') : '<p><span class="pill rojo">Sin método</span> Este proveedor no tiene datos de pago.</p>')
                + '<button type="button" class="btn btn-outline-primary btn-sm" data-agregar><i class="fas fa-plus me-1"></i>Agregar método de pago</button>';
        };
        hoja('cuentas').addEventListener('input', e => { const f = e.target.closest('[data-i]'); if (f && e.target.dataset.k) cuentas[Number(f.dataset.i)][e.target.dataset.k] = e.target.value; });
        hoja('cuentas').addEventListener('click', e => {
            if (e.target.closest('[data-agregar]')) { cuentas.push({ type: 'Transferencia', bank: '', holder: '', clabe: '', number: '', active: true }); pintarCuentas(); }
            else if (e.target.closest('[data-quitar]')) { const i = Number(e.target.closest('[data-i]').dataset.i); if (cuentas[i].id) cuentas[i].active = cuentas[i].active === false; else cuentas.splice(i, 1); pintarCuentas(); }
        });

        // Materiales y presentaciones
        const pintarMateriales = () => {
            v.$('[data-n="materiales"]').textContent = p.presentations.filter(x => x.active).length;
            hoja('materiales').innerHTML = `<div class="text-end mb-2"><button type="button" class="btn btn-primary btn-sm" data-nueva><i class="fas fa-plus me-1"></i>Agregar material o presentación</button></div>
                ${p.presentations.length ? `<div class="aq-scroll"><table class="aq-tabla" style="min-width:860px"><thead><tr><th>Clave / modelo</th><th>Artículo de almacén</th><th>Se compra por</th><th>Equivale a</th><th class="num">Costo sin IVA</th><th>Estado</th><th></th></tr></thead><tbody>${p.presentations.map(x => `<tr class="${x.active ? '' : 'apagado'}">
                    <td><strong>${esc(x.sku)}</strong><div class="chico">${esc(x.commercial_name)}</div></td><td>${esc(x.code)} · ${esc(x.name)}<div class="chico">${esc(x.category)}</div></td><td>${esc(x.unit)}</td><td>${x.same_unit ? '<span class="chico">Misma unidad de almacén</span>' : `1 ${esc(x.unit)} = ${cant(x.factor, x.warehouse_unit)}`}</td><td class="num">${costo(x.cost)}</td>
                    <td>${AD.pill(x.active ? 'entregada' : 'cancelada', x.active ? 'Habilitada' : 'Deshabilitada')}</td><td class="acciones">${boton('fa-clock-rotate-left', 'Historial de costos', `data-m="historial" data-id="${x.id}"`)}${boton('fa-pen', 'Editar presentación', `data-m="editar" data-id="${x.id}"`)}${boton('fa-power-off', x.active ? 'Deshabilitar' : 'Habilitar', `data-m="estado" data-id="${x.id}"`, x.active ? 'rojo' : '')}</td></tr>`).join('')}</tbody></table></div>`
                    : AD.vacio('Aún no tiene materiales. Agrega la clave con la que vende cada uno, su unidad y su costo.', 'fa-boxes-stacked')}`;
        };
        const recargar = async () => { p.presentations = (await AD.get(`/api/proveedores/${p.id}`)).supplier.presentations; pintarMateriales(); };
        hoja('materiales').addEventListener('click', e => {
            if (e.target.closest('[data-nueva]')) return PresentacionForm.abrir({ proveedor: p.id, unidades: PAGINA.unidades, alGuardar: recargar });
            const b = e.target.closest('[data-m]'); if (!b) return;
            const x = p.presentations.find(y => y.id === Number(b.dataset.id));
            if (b.dataset.m === 'editar') PresentacionForm.abrir({ proveedor: p.id, unidades: PAGINA.unidades, previa: x, alGuardar: recargar });
            else if (b.dataset.m === 'historial') AD.ventana({
                titulo: `Costos de ${esc(x.sku)}`, ancho: 'modal-lg',
                cuerpo: x.history.length ? `<div class="aq-scroll"><table class="aq-tabla"><thead><tr><th>Fecha</th><th class="num">Antes</th><th class="num">Después</th><th>Origen</th><th>Quién</th></tr></thead><tbody>${x.history.map(h => `<tr><td>${esc(h.date)}</td><td class="num">${costo(h.old)}</td><td class="num fw-semibold">${costo(h.new)}</td><td>${esc(h.source)}</td><td>${esc(h.user)}</td></tr>`).join('')}</tbody></table></div><p class="chico mt-2 mb-0">Costo por ${esc(x.unit)}, sin IVA. Los cambios no alteran las órdenes ya registradas.</p>` : AD.vacio('Sin cambios de costo.')
            });
            else AD.ocupado(b, async () => {
                await AD.enviar(`/api/presentaciones/${x.id}`, { sku: x.sku, commercial_name: x.commercial_name, unit: x.unit, factor: x.factor, cost: x.cost, active: !x.active }, 'PUT');
                AD.aviso(`${x.sku} ${x.active ? 'deshabilitada' : 'habilitada'}`); await recargar();
            });
        });

        v.$('[data-guardar]').onclick = e => AD.ocupado(e.currentTarget, async () => {
            const datos = { accounts: cuentas }; v.$$('[data-g]').forEach(c => { datos[c.dataset.g] = c.value.trim(); });
            if (!datos.name) { mostrar('general'); throw new Error('Escribe el nombre del proveedor.'); }
            const d = p ? await AD.enviar(`/api/proveedores/${p.id}`, datos, 'PUT') : await AD.enviar('/api/proveedores', datos);
            v.cerrar(); AD.aviso(d.message); lista.cargar();
            if (!p) abrirFicha(d.id, 'materiales');     // lo siguiente es capturar lo que vende
        });
        pintarCuentas(); if (p) pintarMateriales(); mostrar(pestana);
    }

    marcarVista(); lista.cargar();
    const abrir = new URLSearchParams(location.search).get('abrir'); if (abrir) abrirFicha(Number(abrir));
})();
