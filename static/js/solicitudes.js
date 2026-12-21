(function () {
    'use strict';
    const { esc, cant, fecha, pill, boton } = AD;
    const raiz = document.getElementById('solicitudes');
    const elegidas = new Map();     // schedule_id → folio; se conserva al cambiar de página o de filtro
    const porId = new Map();

    const vence = (l, abierta) => {
        if (!abierta || l.days === null || l.days > 7 || l.received >= l.quantity) return '';
        const t = l.days < 0 ? `Venció hace ${-l.days} día${l.days === -1 ? '' : 's'}` : l.days === 0 ? 'Vence hoy' : `Vence en ${l.days} día${l.days === 1 ? '' : 's'}`;
        return `<div class="chico" style="color:var(--aq-rojo)"><i class="fas fa-clock me-1"></i>${t}</div>`;
    };
    const ordenes = (l, unidad) => l.orders.length ? l.orders.map(o => `<div class="mb-1">${PAGINA.ordenes ? `<a class="fw-semibold text-decoration-none" href="/ordenes-compra?abrir=${o.id}">${esc(o.number)}</a>` : `<span class="fw-semibold">${esc(o.number)}</span>`}
        <span class="chico">${cant(o.quantity, unidad)}</span><br>${pill(o.status, o.label)}</div>`).join('') : '<span class="pill gris">Sin orden</span>';
    const casilla = (ids, folio, etiqueta) => {
        if (!PAGINA.ordenes) return '';
        const marcadas = ids.filter(i => elegidas.has(i)).length;
        return `<input type="checkbox" class="form-check-input" data-elegir="${ids.join(',')}" data-folio="${esc(folio)}" ${ids.length ? '' : 'disabled'}
            ${ids.length && marcadas === ids.length ? 'checked' : ''} ${marcadas && marcadas < ids.length ? 'data-medias' : ''} aria-label="${esc(etiqueta)}" title="${ids.length ? esc(etiqueta) : 'Ya está comprometida en una orden'}">`;
    };

    function fila(s) {
        const abierta = s.status !== 'cancelada' && s.status !== 'entregada', varias = s.lines.length > 1, unica = s.lines[0];
        const libres = abierta ? s.lines.filter(l => l.free > 0).map(l => l.id) : [];
        const conOrden = s.lines.filter(l => l.orders.length).length;
        const puedeCancelar = s.can_manage && s.lines.some(l => l.free > 0), sinMover = !s.lines.some(l => l.free > 0);
        const orden = varias ? (conOrden ? `<span class="pill violeta">${conOrden} de ${s.lines.length} en orden</span>` : '<span class="pill gris">Sin orden</span>')
            : unica ? ordenes(unica, s.unit) : '<span class="pill gris">Sin orden</span>';
        let html = `<tr class="${s.status === 'cancelada' ? 'tachada' : ''}">
            ${PAGINA.ordenes ? `<td class="casilla">${abierta ? casilla(libres, s.folio, `Elegir ${s.folio}`) : ''}</td>` : ''}
            <td data-t="Solicitud"><span class="folio">${esc(s.folio)}</span><div class="chico">${esc(s.requested_by)}</div></td>
            <td class="principal" data-t="Artículo / servicio"><span class="fw-semibold">${s.code ? esc(s.code) + ' · ' : ''}${esc(s.description)}</span>${AD.nota(s.notes)}
                <div class="chico">${esc(s.category)}${s.supplier ? `${s.category ? ' · ' : ''}Proveedor: ${esc(s.supplier)}` : ''}${s.amount ? ` · ${AD.pesos(s.amount)}` : ''}</div></td>
            <td data-t="Tipo">${pill(s.type, s.type_label)}</td>
            <td data-t="FP">${AD.fp(s.fp)}</td>
            <td data-t="Requisición origen">${s.request_id ? `<a class="fw-semibold text-decoration-none" href="/requests?search=${encodeURIComponent(s.request_number)}">${esc(s.request_number)}</a>` : '<span class="pill gris">Solicitud directa</span>'}</td>
            <td class="num" data-t="Cantidad"><strong style="color:var(--aq-azul)">${cant(s.quantity, s.unit)}</strong>${!varias && unica && unica.free > 0 && unica.free < unica.quantity ? `<div class="chico">Libre: ${cant(unica.free, s.unit)}</div>` : ''}</td>
            <td data-t="Fecha requerida">${unica ? fecha(unica.date) : '—'}${varias ? `<div><span class="pill violeta">${s.lines.length} fechas</span></div>` : unica ? vence(unica, abierta) + (unica.notes && unica.notes !== s.notes ? AD.nota(unica.notes) : '') : ''}</td>
            <td class="legible" data-t="${abierta ? 'Orden de compra' : s.cancelled ? 'Motivo' : 'Orden de compra'}">${s.cancelled ? `<span class="fw-semibold">${esc(s.cancelled.reason || 'Cancelada')}</span>${AD.nota(s.cancelled.notes, 'Cancelación')}<div class="chico">${esc(s.cancelled.by)} · ${esc(s.cancelled.at)}</div>` : orden}</td>
            <td class="acciones">${boton('fa-eye', 'Ver detalle', `data-ver="${s.id}"`)}
                ${s.can_manage ? boton('fa-calendar-days', varias ? 'Editar fechas' : 'Dividir fechas', `data-dividir="${s.id}" ${sinMover ? 'disabled' : ''}`) : ''}
                ${s.can_manage ? boton('fa-ban', 'Cancelar solicitud', `data-cancelar="${s.id}" ${puedeCancelar ? '' : 'disabled'}`, 'rojo') : ''}</td></tr>`;
        if (varias) html += s.lines.map((l, i) => `<tr class="sub">
            ${PAGINA.ordenes ? `<td class="casilla">${abierta ? casilla(l.free > 0 ? [l.id] : [], l.folio, `Elegir ${l.folio}`) : ''}</td>` : ''}
            <td class="principal" colspan="5"><span class="folio">${esc(l.folio)}</span> <span class="chico">Entrega ${i + 1} de ${s.lines.length}</span>${AD.nota(l.notes)}</td>
            <td class="num" data-t="Cantidad"><strong style="color:var(--aq-azul)">${cant(l.quantity, s.unit)}</strong>${l.free > 0 && l.free < l.quantity ? `<div class="chico">Libre: ${cant(l.free, s.unit)}</div>` : ''}</td>
            <td data-t="Fecha requerida">${fecha(l.date)}${vence(l, abierta)}</td>
            <td data-t="Orden de compra">${ordenes(l, s.unit)}</td>
            <td class="acciones">${s.can_manage ? boton('fa-scissors', 'Dividir esta fecha', `data-dividir="${s.id}" data-linea="${l.id}" ${l.locked ? 'disabled' : ''}`)
                + boton('fa-ban', 'Cancelar esta fecha', `data-cancelar="${s.id}" data-linea="${l.id}" ${l.locked ? 'disabled' : ''}`, 'rojo') : ''}</td></tr>`).join('');
        return html;
    }

    const lista = new AD.Lista({
        raiz, url: '/api/solicitudes', pestana: 'activa', exportar: '/api/solicitudes/exportar',
        pintar: d => {
            d.items.forEach(s => porId.set(s.id, s));
            return d.items.length ? `<div class="table-responsive"><table class="aq-tabla tarjetas"><thead><tr>${PAGINA.ordenes ? '<th></th>' : ''}<th>Solicitud</th><th>Artículo / servicio</th><th>Tipo</th><th>FP</th>
                <th>Requisición origen</th><th class="num">Cantidad</th><th>Fecha requerida</th><th>${lista.pestana === 'cancelada' ? 'Cancelación' : 'Orden de compra'}</th><th class="acciones">Acciones</th></tr></thead><tbody>${d.items.map(fila).join('')}</tbody></table></div>`
                : AD.vacio('No hay solicitudes con esos filtros.');
        },
        alCargar: d => {
            raiz.querySelector('[data-kpis]').innerHTML = AD.kpis([
                { icono: 'fa-hourglass-start', color: 'violeta', valor: AD.num(d.kpis.sin_orden, 0), texto: 'Sin orden de compra' },
                { icono: 'fa-truck', color: 'ambar', valor: AD.num(d.kpis.en_orden, 0), texto: 'En orden · pendientes de entrega' },
                { icono: 'fa-boxes-stacked', color: 'azul', valor: AD.num(d.kpis.parcial, 0), texto: 'Entrega parcial' },
                { icono: 'fa-clock', color: 'rojo', valor: AD.num(d.kpis.vencen, 0), texto: 'Vencen en 7 días' }]);
            raiz.querySelectorAll('[data-medias]').forEach(c => { c.indeterminate = true; });
        }
    });

    function contar() {
        const b = document.getElementById('aOrden'); if (!b) return;
        b.disabled = !elegidas.size;
        document.getElementById('aOrdenN').textContent = elegidas.size ? ` (${elegidas.size})` : '';
    }

    raiz.addEventListener('change', e => {
        const c = e.target.closest('[data-elegir]'); if (!c) return;
        c.dataset.elegir.split(',').filter(Boolean).forEach(i => c.checked ? elegidas.set(Number(i), c.dataset.folio) : elegidas.delete(Number(i)));
        // La casilla de la solicitud y las de sus fechas se mantienen de acuerdo.
        raiz.querySelectorAll('[data-elegir]').forEach(x => {
            const ids = x.dataset.elegir.split(',').filter(Boolean).map(Number), n = ids.filter(i => elegidas.has(i)).length;
            x.checked = !!ids.length && n === ids.length; x.indeterminate = n > 0 && n < ids.length;
        });
        contar();
    });
    raiz.addEventListener('click', e => {
        const b = e.target.closest('button'); if (!b) return;
        const linea = b.dataset.linea ? Number(b.dataset.linea) : null;
        if (b.dataset.ver) ver(Number(b.dataset.ver));
        else if (b.dataset.dividir) dividir(porId.get(Number(b.dataset.dividir)), linea);
        else if (b.dataset.cancelar) cancelar(porId.get(Number(b.dataset.cancelar)), linea);
    });

    // ── Detalle ─────────────────────────────────────────────────
    async function ver(id) {
        try {
            const d = await AD.get(`/api/solicitudes/${id}`), s = d.item;
            AD.ventana({
                titulo: `${esc(s.folio)} ${pill(s.status, s.status_label)}`, ancho: 'modal-lg',
                cuerpo: `<dl class="aq-datos mb-3">
                    <div><dt>Artículo / servicio</dt><dd>${s.code ? esc(s.code) + ' · ' : ''}${esc(s.description)}</dd></div><div><dt>Tipo</dt><dd>${esc(s.type_label)}</dd></div>
                    <div><dt>Cantidad</dt><dd>${cant(s.quantity, s.unit)}</dd></div><div><dt>FP</dt><dd>${AD.fp(s.fp)}</dd></div>
                    <div><dt>Origen</dt><dd>${esc(s.request_number || 'Solicitud directa')}</dd></div><div><dt>Solicitó</dt><dd>${esc(s.requested_by)}<div class="chico">${esc(s.created_at)}</div></dd></div>
                    ${s.supplier ? `<div><dt>Proveedor</dt><dd>${esc(s.supplier)}</dd></div>` : ''}${s.amount ? `<div><dt>Importe</dt><dd>${AD.pesos(s.amount)}</dd></div>` : ''}</dl>
                    ${s.notes ? `<div class="aq-aviso mb-3" style="white-space:pre-line">${esc(s.notes)}</div>` : ''}
                    ${s.cancelled ? `<div class="aq-aviso rojo mb-3"><strong>${esc(s.cancelled.reason || 'Cancelada')}</strong>${s.cancelled.notes ? `<br>${esc(s.cancelled.notes)}` : ''}<br>${esc(s.cancelled.by)} · ${esc(s.cancelled.at)}</div>` : ''}
                    ${s.lines.length ? `<div class="aq-scroll mb-3"><table class="aq-tabla"><thead><tr><th>Entrega</th><th>Fecha</th><th class="num">Cantidad</th><th class="num">Recibido</th><th class="num">Libre</th><th>Orden de compra</th></tr></thead><tbody>
                        ${s.lines.map(l => `<tr><td class="folio">${esc(l.folio)}${AD.nota(l.notes)}</td><td>${fecha(l.date)}</td><td class="num">${cant(l.quantity, s.unit)}</td><td class="num">${cant(l.received, s.unit)}</td><td class="num">${cant(l.free, s.unit)}</td><td>${ordenes(l, s.unit)}</td></tr>`).join('')}</tbody></table></div>` : ''}
                    <h6 class="fw-bold">Historial</h6>${AD.historial(d.history)}`
            });
        } catch (err) { AD.aviso(err.message, 'error'); }
    }

    // ── Cancelar ────────────────────────────────────────────────
    function cancelar(s, linea) {
        const l = linea && s.lines.find(x => x.id === linea), libre = s.lines.reduce((t, x) => t + x.free, 0);
        const enOrden = !l && libre < s.quantity;
        AD.pedirMotivo({
            titulo: l ? `Cancelar ${l.folio}` : `Cancelar ${s.folio}`, si: 'Cancelar solicitud', motivos: PAGINA.motivos,
            texto: `${s.description}: se cancelan ${AD.num(l ? l.free : libre, 4)} ${s.unit}.` + (enOrden ? ' Lo que ya está en una orden de compra se conserva.' : ''),
            hacer: async datos => { const d = await AD.enviar(`/api/solicitudes/${s.id}/cancelar`, linea ? { ...datos, schedule_id: linea } : datos); s.lines.forEach(x => elegidas.delete(x.id)); contar(); AD.aviso(d.message); lista.cargar(); }
        });
    }

    // ── Dividir fechas ──────────────────────────────────────────
    function dividir(s, linea) {
        const original = () => s.lines.map(l => ({ id: l.id, date: l.date || '', quantity: l.quantity, notes: l.notes, locked: l.locked }));
        let lineas = original();
        let i = Math.max(0, linea ? lineas.findIndex(l => l.id === linea) : lineas.findIndex(l => !l.locked));
        const dec = s.integer ? 0 : 4, paso = s.integer ? 1 : 'any';
        const v = AD.ventana({
            titulo: 'Dividir fechas', ancho: 'modal-xl', estatica: true,
            cuerpo: `<div class="d-flex flex-wrap gap-3 align-items-center mb-3"><div><span class="folio">${esc(s.folio)}</span> <strong>${s.code ? esc(s.code) + ' · ' : ''}${esc(s.description)}</strong></div>
                    <div>${AD.fp(s.fp)}</div><div class="ms-auto">Total solicitado: <strong>${cant(s.quantity, s.unit)}</strong></div></div>
                <div class="row g-3"><div class="col-lg-5"><h6 class="fw-bold">Fechas programadas</h6><div data-fechas></div></div><div class="col-lg-7"><div class="aq-seccion mb-0" data-form></div></div></div>`,
            pie: '<button class="btn btn-light border me-auto" data-restablecer>Restablecer</button><button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button><button class="btn btn-primary" data-guardar>Guardar programación</button>'
        });
        const cambio = () => JSON.stringify(lineas) !== JSON.stringify(original());

        function pintar() {
            v.$('[data-fechas]').innerHTML = lineas.map((l, k) => {
                const pct = s.quantity ? l.quantity / s.quantity * 100 : 0;
                return `<div class="aq-seccion mb-2 ${k === i ? 'border-warning' : ''}" style="${l.locked ? 'background:#f8fafc' : 'cursor:pointer'}" data-k="${k}">
                    <div class="d-flex justify-content-between gap-2"><strong>${l.date ? fecha(l.date) : 'Sin fecha'}</strong><span>${cant(l.quantity, s.unit)} <span class="chico">${AD.num(pct, 1)}%</span></span></div>
                    <div class="progress my-2" style="height:6px"><div class="progress-bar" style="width:${pct}%;background:var(--aq-violeta)"></div></div>
                    <div class="d-flex justify-content-between align-items-center chico"><span>${l.locked ? '<i class="fas fa-lock me-1"></i>En orden de compra' : esc(l.notes || 'Sin notas')}</span>
                    ${!l.locked && lineas.filter(x => !x.locked).length > 1 ? `<button class="btn btn-sm btn-link text-danger p-0 text-decoration-none" data-unir="${k}">Quitar y unir</button>` : ''}</div></div>`;
            }).join('');
            const l = lineas[i];
            if (!l || l.locked) { v.$('[data-form]').innerHTML = '<p class="mb-0">Todas las fechas están en órdenes de compra y no se pueden dividir.</p>'; return; }
            v.$('[data-form]').innerHTML = `<h6><i class="fas fa-calendar-day"></i>Entrega de ${cant(l.quantity, s.unit)}</h6><div class="aq-campos">
                <div class="c6"><label class="form-label">Fecha de esta entrega${lineas.length > 1 ? ' *' : ''}</label><input type="date" class="form-control" data-f="fecha" value="${l.date}"></div>
                <div class="c6"><label class="form-label">Nota de esta entrega</label><input class="form-control" data-f="nota" maxlength="1000" value="${esc(l.notes)}"></div></div>
                <hr><h6><i class="fas fa-scissors"></i>Pasar una parte a otra fecha</h6><div class="aq-campos">
                <div class="c3"><label class="form-label">Cantidad que se queda</label><input type="number" class="form-control" data-f="queda" min="0" step="${paso}" inputmode="decimal"></div>
                <div class="c3"><label class="form-label">Cantidad nueva</label><input class="form-control" data-f="nueva" readonly tabindex="-1"></div>
                <div class="c6"><label class="form-label">Fecha de la nueva entrega *</label><input type="date" class="form-control" data-f="nuevaFecha" min="${AD.hoy()}"></div>
                <div class="c12"><label class="form-label">Nota de la nueva entrega</label><input class="form-control" data-f="nuevaNota" maxlength="1000"></div>
                <div class="c12" data-previa></div>
                <div class="c12 text-end"><button class="btn btn-outline-primary" data-partir disabled><i class="fas fa-scissors me-1"></i>Dividir fecha</button></div></div>`;
            const F = n => v.$(`[data-f="${n}"]`);
            const repetida = (f, salvo) => f && lineas.some((x, k) => k !== salvo && x.date === f);
            F('fecha').onchange = e => { if (repetida(e.target.value, i)) { AD.aviso('Ya hay una entrega en esa fecha.', 'error'); e.target.value = l.date; return; } l.date = e.target.value; pintar(); };
            F('nota').onchange = e => { l.notes = e.target.value.trim(); pintar(); };
            const revisar = () => {
                const queda = Number(F('queda').value), nueva = AD.redondear(l.quantity - queda, dec), f = F('nuevaFecha').value;
                F('nueva').value = F('queda').value === '' ? '' : AD.num(nueva, 4);
                let error = '';
                if (F('queda').value === '') error = ' ';
                else if (!(queda > 0) || !(nueva > 0)) error = `Escribe una cantidad mayor que 0 y menor que ${AD.num(l.quantity, 4)}.`;
                else if (s.integer && !Number.isInteger(queda)) error = `${s.unit} se maneja en enteros.`;
                else if (!f) error = 'Elige la fecha de la nueva entrega.';
                else if (repetida(f, -1)) error = 'Ya hay una entrega en esa fecha.';
                const a = l.quantity ? Math.max(0, Math.min(100, queda / l.quantity * 100)) : 0;
                v.$('[data-previa]').innerHTML = error.trim() ? `<div class="aq-aviso">${esc(error)}</div>` : error ? '' : `<div class="d-flex rounded overflow-hidden text-white small fw-semibold" style="height:34px">
                    <div class="d-flex align-items-center justify-content-center text-truncate" style="width:${a}%;background:var(--aq-violeta)">${cant(queda, s.unit)}</div><div class="d-flex align-items-center justify-content-center text-truncate" style="width:${100 - a}%;background:var(--primary-color)">${cant(nueva, s.unit)}</div></div>
                    <div class="d-flex justify-content-between chico mt-1"><span>${l.date ? fecha(l.date) : 'Sin fecha'}</span><span>${fecha(f)}</span></div>`;
                v.$('[data-partir]').disabled = !!error;
                return { queda, nueva, f };
            };
            ['queda', 'nuevaFecha'].forEach(n => F(n).addEventListener('input', revisar));
            v.$('[data-partir]').onclick = () => {
                const r = revisar(); if (v.$('[data-partir]').disabled) return;
                l.quantity = r.queda; lineas.push({ date: r.f, quantity: r.nueva, notes: F('nuevaNota').value.trim(), locked: false });
                lineas.sort((a, b) => (a.date || '9999').localeCompare(b.date || '9999')); i = lineas.indexOf(l); pintar();
            };
        }
        v.$('[data-fechas]').onclick = e => {
            const u = e.target.closest('[data-unir]'), t = e.target.closest('[data-k]');
            if (u) {
                const k = Number(u.dataset.unir), quitada = lineas[k];
                lineas.splice(k, 1);
                const destino = lineas.find(l => !l.locked); destino.quantity = AD.redondear(destino.quantity + quitada.quantity, dec);
                i = lineas.indexOf(destino); pintar();
            } else if (t && !lineas[Number(t.dataset.k)].locked) { i = Number(t.dataset.k); pintar(); }
        };
        v.$('[data-restablecer]').onclick = () => { lineas = original(); i = Math.max(0, lineas.findIndex(l => !l.locked)); pintar(); };
        v.$('[data-guardar]').onclick = e => AD.ocupado(e.currentTarget, async () => {
            if (!cambio()) { v.cerrar(); return; }
            const d = await AD.enviar(`/api/solicitudes/${s.id}/fechas`, { lines: lineas.map(({ id, date, quantity, notes }) => ({ id, date, quantity, notes })) });
            v.cerrar(); s.lines.forEach(x => elegidas.delete(x.id)); contar(); AD.aviso(d.message); lista.cargar();
        });
        pintar();
    }

    // ── Solicitud directa ───────────────────────────────────────
    function directa() {
        let tipo = 'material', articulo = null, fpElegida = '', proveedor = null;
        const v = AD.ventana({
            titulo: 'Solicitud directa', ancho: 'modal-lg', estatica: true,
            cuerpo: `<div class="aq-opciones mb-3" data-tipos><button type="button" data-tipo="material">Material</button><button type="button" data-tipo="herramienta">Herramienta</button><button type="button" data-tipo="servicio">Servicio</button></div><div class="aq-campos" data-campos></div>`,
            pie: '<button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button><button class="btn btn-primary" data-guardar>Crear solicitud</button>'
        });
        const C = n => v.$(`[data-c="${n}"]`);
        const campoFP = '<div class="c6"><label class="form-label">FP (opcional)</label><div><input class="form-control" data-c="fp" placeholder="Número, cliente o proyecto"></div></div>';
        const comunes = `<div class="c6"><label class="form-label">Fecha requerida (opcional)</label><input type="date" class="form-control" data-c="fecha" min="${AD.hoy()}"></div>`;
        const nota = '<div class="c12"><label class="form-label">Nota</label><textarea class="form-control" rows="2" maxlength="2000" data-c="nota"></textarea></div>';
        function pintar() {
            articulo = proveedor = null; fpElegida = '';
            v.$$('[data-tipo]').forEach(b => b.classList.toggle('activa', b.dataset.tipo === tipo));
            const buscador = n => `<div class="c9"><label class="form-label">${n} *</label><div><input class="form-control" data-c="articulo" placeholder="Busca por código o nombre y elige de la lista"></div></div>
                <div class="c3"><label class="form-label">Cantidad * <span data-c="unidad"></span></label><input type="number" class="form-control" data-c="cantidad" min="0" step="any" inputmode="decimal"></div>`;
            v.$('[data-campos]').innerHTML = tipo === 'material' ? buscador('Material') + campoFP + comunes + nota
                : tipo === 'herramienta' ? buscador('Herramienta') + comunes + nota
                : `<div class="c12"><label class="form-label">Descripción del servicio *</label><input class="form-control" data-c="descripcion" maxlength="255"></div>${campoFP}${comunes}
                   <div class="c6"><label class="form-label">Proveedor *</label><div><input class="form-control" data-c="proveedor" maxlength="200" placeholder="Elige uno o escribe el nombre"></div><div class="chico mt-1" data-c="nuevo"></div></div>
                   <div class="c6"><label class="form-label">Importe (opcional)</label><input type="number" class="form-control" data-c="importe" min="0" step="0.01" inputmode="decimal"></div>${nota}`;
            if (C('articulo')) AD.combo(C('articulo'), {
                buscar: async q => (await AD.get('/api/solicitudes/catalogo', { tipo, q })).items, limpiar: () => { articulo = null; },
                pintar: f => `<strong>${esc(f.code)}</strong> ${esc(f.name)}<div class="chico">${esc([f.category, f.unit, f.stock !== undefined ? `Existencia: ${AD.num(f.stock, 4)}` : ''].filter(Boolean).join(' · '))}</div>`,
                elegir: (f, i) => { articulo = f; i.value = `${f.code} · ${f.name}`; C('unidad').textContent = `(${f.unit})`; C('cantidad').step = f.integer ? 1 : 'any'; C('cantidad').focus(); }
            });
            if (C('fp')) AD.comboFP(C('fp'), (f, i) => { fpElegida = f.fp; i.value = `${f.fp} · ${f.project}`; }, () => { fpElegida = ''; });
            if (C('proveedor')) AD.combo(C('proveedor'), {
                buscar: async q => (await AD.get('/api/solicitudes/catalogo', { tipo: 'proveedor', q })).items,
                limpiar: () => { proveedor = null; C('nuevo').textContent = C('proveedor').value.trim() ? 'Si no está en la lista se registra solo con su nombre; Compras completa sus datos.' : ''; },
                pintar: f => esc(f.name), elegir: (f, i) => { proveedor = f; i.value = f.name; C('nuevo').textContent = ''; }
            });
        }
        v.$('[data-tipos]').onclick = e => { const b = e.target.closest('[data-tipo]'); if (b && b.dataset.tipo !== tipo) { tipo = b.dataset.tipo; pintar(); } };
        v.$('[data-guardar]').onclick = e => AD.ocupado(e.currentTarget, async () => {
            if (C('articulo') && !articulo) throw new Error(`Elige ${tipo === 'material' ? 'el material' : 'la herramienta'} de la lista.`);
            if (C('fp') && C('fp').value.trim() && !fpElegida) throw new Error('Elige la FP de la lista o deja el campo vacío.');
            const d = await AD.enviar('/api/solicitudes', {
                type: tipo, item_id: articulo ? articulo.id : null, quantity: C('cantidad') ? C('cantidad').value : 1, date: C('fecha').value, notes: C('nota').value.trim(),
                fp_code: fpElegida, description: C('descripcion') ? C('descripcion').value.trim() : '', supplier: C('proveedor') ? C('proveedor').value.trim() : '', amount: C('importe') ? C('importe').value : ''
            });
            v.cerrar(); AD.aviso(d.message); lista.cambiar('activa');
        });
        pintar();
    }
    const nueva = document.getElementById('nuevaDirecta'); if (nueva) nueva.onclick = directa;

    const aOrden = document.getElementById('aOrden');
    if (aOrden) aOrden.onclick = () => AD.ocupado(aOrden, () => OrdenForm.abrir({ elegidas: [...elegidas.keys()], alGuardar: () => { elegidas.clear(); contar(); lista.cargar(); } })).then(contar);

    lista.cargar();
    const abrir = new URLSearchParams(location.search).get('abrir'); if (abrir) ver(Number(abrir));
})();
