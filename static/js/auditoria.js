(function () {
    'use strict';
    // Esta página no maneja importes: la API tampoco los envía.
    const { esc, cant, num, fecha, pill, redondear } = AD;
    const raiz = document.getElementById('auditoria');
    const estado = o => o.cancelled ? pill('cancelada', 'Cancelada') : o.audit_status === 'auditada' ? pill('entregada', 'Auditada') : pill(o.status, o.status_label);
    const material = i => `<span class="fw-semibold">${i.code ? esc(i.code) + ' · ' : ''}${esc(i.name)}</span>${i.category ? ` <span class="pill gris">${esc(i.category)}</span>` : ''}`;

    const lista = new AD.Lista({
        raiz, url: '/api/auditoria', pestana: 'pendientes',
        pintar: d => d.items.length ? `<div class="table-responsive"><table class="aq-tabla tarjetas"><thead><tr><th>Orden de compra</th><th>Proveedor</th><th>FP incluidas</th><th>Entrega estimada</th><th class="num">Artículos distintos</th><th class="acciones">Acciones</th></tr></thead><tbody>${d.items.map(o => `<tr>
            <td data-t="Orden de compra"><span class="folio">${esc(o.number)}</span><div>${estado(o)}</div></td><td class="principal fw-semibold" data-t="Proveedor">${esc(o.supplier)}</td><td data-t="FP incluidas">${AD.fps(o.fps)}</td>
            <td data-t="Entrega estimada">${fecha(o.expected)}${o.late_days ? `<div class="chico" style="color:var(--aq-rojo)"><i class="fas fa-clock me-1"></i>Retraso de ${o.late_days} día${o.late_days === 1 ? '' : 's'}</div>` : ''}</td><td class="num" data-t="Artículos distintos">${o.items}</td>
            <td class="acciones">${o.audit_status !== 'pendiente' ? `<button type="button" class="btn btn-sm btn-light border" data-ver="${o.id}"><i class="fas fa-eye me-1"></i>Ver auditoría</button> ` : ''}${o.can_audit ? `<button type="button" class="btn btn-sm text-white" style="background:var(--primary-color)" data-auditar="${o.id}"><i class="fas fa-clipboard-check me-1"></i>${o.audit_status === 'parcial' ? 'Reanudar' : 'Auditar'}</button>` : ''}</td></tr>`).join('')}</tbody></table></div>` : AD.vacio('No hay órdenes con esos filtros.', 'fa-clipboard-check'),
        alCargar: d => { raiz.querySelector('[data-kpis]').innerHTML = AD.kpis([
            { icono: 'fa-truck', color: 'ambar', valor: num(d.kpis.por_recibir, 0), texto: 'Pendientes de entrega' }, { icono: 'fa-clock', color: 'rojo', valor: num(d.kpis.atrasadas, 0), texto: 'Con retraso' },
            { icono: 'fa-boxes-stacked', color: 'azul', valor: num(d.kpis.parciales, 0), texto: 'Entrega parcial' }, { icono: 'fa-circle-check', color: 'verde', valor: num(d.kpis.auditadas, 0), texto: 'Auditadas en los últimos 30 días' }]); }
    });
    raiz.addEventListener('click', e => {
        const a = e.target.closest('[data-auditar]'), v = e.target.closest('[data-ver]');
        if (a) AD.ocupado(a, () => auditar(Number(a.dataset.auditar)));
        else if (v) AD.ocupado(v, () => ver(Number(v.dataset.ver)));
    });

    // ── Consulta ────────────────────────────────────────────────
    async function ver(id) {
        const o = (await AD.get(`/api/auditoria/${id}`)).order;
        const E = { llego: ['entregada', 'Llegó'], no_llego: ['vencido', 'No llegó'], pendiente: ['pendiente', 'Pendiente'] };
        AD.ventana({
            titulo: `Auditoría de ${esc(o.number)}`, ancho: 'modal-xl',
            cuerpo: `<p>${esc(o.supplier)} · Entrega estimada: ${fecha(o.expected)}</p><h6 class="fw-bold">Recibido contra pedido</h6>${o.items.map(i => {
                const metros = i.by_roll ? i.rolls.filter(r => r.done).reduce((t, r) => t + r.length, 0) : 0;
                return `<div class="aq-seccion"><div>${material(i)}</div><dl class="aq-datos mt-2"><div><dt>Pedido</dt><dd>${cant(i.ordered_commercial, i.commercial_unit)}</dd></div><div><dt>Recibido</dt><dd>${cant(i.received_commercial, i.commercial_unit)}</dd></div>${i.same_unit ? '' : `<div><dt>Ingresado a almacén</dt><dd>${cant(i.received_warehouse, i.warehouse_unit)}</dd></div>`}<div><dt>Falta</dt><dd>${i.pending_commercial > 0 ? cant(i.pending_commercial, i.commercial_unit) : 'Nada'}</dd></div></dl>
                    ${i.by_roll ? `<div class="aq-scroll mt-2"><table class="aq-tabla"><thead><tr><th>Rollo</th><th>Estado</th><th>Número</th><th class="num">Longitud</th><th>Ubicación</th><th>Provisionado por cliente</th></tr></thead><tbody>${i.rolls.map(r => `<tr><td>${r.index}</td><td>${r.status ? pill(...E[r.status]) : pill('pendiente', 'Sin revisar')}</td><td>${esc(r.number || '—')}</td><td class="num">${r.length ? cant(r.length, 'm') : '—'}</td><td>${esc(r.location || '—')}</td><td>${esc(r.client || '—')}</td></tr>`).join('')}</tbody></table></div><div class="text-end fw-bold mt-1">Total: ${cant(metros, 'm')}</div>` : ''}</div>`;
            }).join('')}
                <h6 class="fw-bold">Recepciones registradas</h6>${o.deliveries.map(d => `<details class="aq-seccion mb-2"><summary>${pill(d.result === 'completa' ? 'entregada' : 'parcial', d.result === 'completa' ? 'Completa' : 'Parcial')} <strong>${esc(d.date)}</strong> · ${esc(d.user)}</summary>${d.notes ? `<p class="mt-2 mb-1" style="white-space:pre-line">${esc(d.notes)}</p>` : ''}
                    <ul class="list-unstyled mb-0 mt-2">${d.items.map(x => `<li class="border-top py-1">${x.code ? esc(x.code) + ' · ' : ''}${esc(x.name)}: <strong>${cant(x.received, x.unit)}</strong>${x.unit === x.warehouse_unit ? '' : `, ${cant(x.accepted_warehouse, x.warehouse_unit)} a almacén`}${x.rejected ? `, <span style="color:var(--aq-rojo)">${cant(x.rejected, x.unit)} rechazados</span>` : ''}${x.notes ? `<div class="chico">${esc(x.notes)}</div>` : ''}</li>`).join('')}</ul></details>`).join('') || '<p class="chico">Todavía no hay recepciones.</p>'}`
        });
    }

    // ── Auditar o reanudar ──────────────────────────────────────
    async function auditar(id) {
        const d = await AD.get(`/api/auditoria/${id}`), o = d.order;
        const items = o.items.filter(i => i.pending_commercial > 0).map(i => ({ ...i, r: { modo: '', received: '', rejected: '', warehouse: '', notes: '' }, rolls: i.by_roll ? i.rolls.map(r => ({ ...r, status: r.done ? 'llego' : '', location: r.location || PAGINA.telas })) : null }));
        const listos = o.items.filter(i => !(i.pending_commercial > 0));
        let siguiente = d.roll_next;
        const v = AD.ventana({
            titulo: `${o.audit_status === 'parcial' ? 'Reanudar' : 'Auditar'} ${esc(o.number)}`, ancho: 'modal-xl', estatica: true,
            cuerpo: `<div class="d-flex flex-wrap gap-3 mb-3"><strong>${esc(o.supplier)}</strong><span>Entrega estimada: ${fecha(o.expected)}</span><span>${AD.fps(o.fps).replaceAll('<br>', ' ')}</span></div>
                ${listos.length ? `<div class="aq-aviso verde mb-3"><i class="fas fa-circle-check me-1"></i>Ya se recibió completo: ${listos.map(i => esc(i.name)).join(', ')}.</div>` : ''}<div data-items></div>
                <label class="form-label">Observaciones generales</label><textarea class="form-control" rows="2" maxlength="3000" data-notas placeholder="Daños, faltantes o diferencias de la entrega"></textarea>`,
            pie: '<div class="me-auto chico" data-avance></div><button class="btn btn-light border" data-bs-dismiss="modal">Cancelar</button><button class="btn btn-success" data-completar disabled>Completar auditoría</button>'
        });

        const bueno = i => redondear((i.r.modo === 'completo' ? i.pending_commercial : Number(i.r.received) || 0) - (Number(i.r.rejected) || 0));
        const esperado = i => redondear(bueno(i) * i.pending_warehouse / i.pending_commercial);
        // Devuelve el motivo por el que la partida no está lista, o '' si ya se revisó.
        function falta(i) {
            if (i.by_roll) {
                const n = i.rolls.find(r => !r.done && !r.status); if (n) return `Falta el estado del rollo ${n.index}`;
                const m = i.rolls.find(r => !r.done && r.status === 'llego' && (!(Number(r.length) > 0) || !r.number.trim())); if (m) return `Falta la longitud o el número del rollo ${m.index}`;
                const usados = i.rolls.concat(...items.filter(x => x !== i && x.by_roll).map(x => x.rolls)).filter(r => r.status === 'llego').map(r => r.number.trim().toLowerCase());
                const rep = i.rolls.find(r => !r.done && r.status === 'llego' && usados.filter(x => x === r.number.trim().toLowerCase()).length > 1); if (rep) return `El número ${rep.number} está repetido`;
                return '';
            }
            const { modo, received, rejected, warehouse } = i.r;
            if (!modo) return 'Indica si llegó completo';
            if (modo === 'parcial') {
                const n = Number(received);
                if (received === '' || !(n >= 0)) return 'Escribe cuánto llegó';
                if (n > i.pending_commercial) return `Solo faltaban ${num(i.pending_commercial, 4)} ${i.commercial_unit}. Si llegó de más, avisa a Compras para que ajuste la orden`;
                if (i.commercial_integer && !Number.isInteger(n)) return `${i.commercial_unit} se cuenta en enteros`;
            }
            if (Number(rejected) < 0 || bueno(i) < 0) return 'No se puede rechazar más de lo que llegó';
            if (!i.same_unit && bueno(i) > 0) {
                if (!(Number(warehouse) > 0)) return `Escribe cuántos ${i.warehouse_unit} entran a almacén`;
                if (i.warehouse_integer && !Number.isInteger(Number(warehouse))) return `${i.warehouse_unit} se cuenta en enteros`;
            }
            return '';
        }
        const completa = i => i.by_roll ? i.rolls.every(r => r.status === 'llego') : bueno(i) >= i.pending_commercial;
        const comparar = (real, meta, u) => { const dif = redondear(real - meta); return !dif ? '<span class="pill verde">Coincide con lo esperado</span>' : `<span class="pill ambar">Difiere ${cant(Math.abs(dif), u)} ${dif > 0 ? 'de más' : 'de menos'} de lo que registró Compras</span>`; };

        function tarjetaRollo(i, r, k) {
            if (r.done) return `<div class="aq-seccion mb-0" style="background:#f0fdf4"><strong>Rollo ${r.index}</strong> <span class="pill verde">Ya ingresado</span><div class="chico mt-1">${esc(r.number)} · ${cant(r.length, 'm')}<br>${esc(r.location)}</div></div>`;
            const b = (s, t) => `<button type="button" class="${r.status === s ? 'activa' : ''}" data-rollo="${k}" data-s="${s}">${t}</button>`;
            return `<div class="aq-seccion mb-0"><div class="d-flex justify-content-between align-items-center mb-2 flex-wrap gap-2"><strong>Rollo ${r.index}</strong><div class="aq-opciones">${b('llego', 'Llegó')}${b('no_llego', 'No llegó')}${b('pendiente', 'Pendiente')}</div></div>
                ${r.status === 'llego' ? `<div class="aq-campos"><div class="c6"><label class="form-label">Número de rollo *</label><input class="form-control" maxlength="50" data-campo="number" data-rollo="${k}" value="${esc(r.number)}"></div><div class="c6"><label class="form-label">Longitud total (m) *</label><input type="number" class="form-control" min="0" step="any" inputmode="decimal" data-campo="length" data-rollo="${k}" value="${r.length ?? ''}" placeholder="Previsto: ${num(i.meters_per_roll, 4)}"></div>
                    <div class="c6"><label class="form-label">Ubicación</label><select class="form-select" data-campo="location" data-rollo="${k}">${PAGINA.ubicaciones.map(u => `<option ${u === r.location ? 'selected' : ''}>${esc(u)}</option>`).join('')}</select></div><div class="c6"><label class="form-label">Provisionado por cliente</label><input class="form-control" maxlength="200" data-campo="client" data-rollo="${k}" value="${esc(r.client)}" placeholder="Opcional"></div></div>` : ''}</div>`;
        }
        function pintarItem(i, k) {
            const cabeza = `<h6><span class="paso">${k + 1}</span>${material(i)}<span class="ms-auto" data-listo></span></h6>
                <div class="chico mb-2">${i.sku ? `Clave del proveedor: ${esc(i.sku)} · ` : ''}Por recibir: <strong>${cant(i.pending_commercial, i.commercial_unit)}</strong>${i.same_unit ? '' : ` ${i.approximate ? '≈' : '='} ${cant(i.pending_warehouse, i.warehouse_unit)}`}${i.received_commercial ? ` · Ya recibido: ${cant(i.received_commercial, i.commercial_unit)}` : ''} ${AD.fps(i.fps).replaceAll('<br>', ' ')}${AD.nota(i.notes)}</div>
                ${i.physical_count ? '<div class="aq-aviso mb-3"><i class="fas fa-ruler me-1"></i><strong>Conteo físico en Almacén.</strong> La equivalencia es aproximada o se pidió de más: mide o cuenta antes de registrar.</div>' : ''}`;
            if (i.by_roll) return `${cabeza}<div class="row g-2">${i.rolls.map((r, n) => `<div class="col-md-6">${tarjetaRollo(i, r, n)}</div>`).join('')}</div><div class="mt-2" data-metros></div>
                <div class="mt-2"><label class="form-label">Observaciones de esta tela</label><input class="form-control" maxlength="1000" data-r="notes" value="${esc(i.r.notes)}"></div>`;
            const m = i.r.modo;
            return `${cabeza}<div class="mb-2"><strong>Paso 1.</strong> ¿Llegaron ${cant(i.pending_commercial, i.commercial_unit)}?</div>
                <div class="aq-opciones mb-2"><button type="button" class="${m === 'completo' ? 'activa' : ''}" data-modo="completo">Sí, completo</button><button type="button" class="${m === 'parcial' ? 'activa' : ''}" data-modo="parcial">Llegó otra cantidad</button></div>
                ${m ? `<div class="aq-campos">${m === 'parcial' ? `<div class="c4"><label class="form-label">Llegaron (${esc(i.commercial_unit)}) *</label><input type="number" class="form-control" min="0" max="${i.pending_commercial}" step="${i.commercial_integer ? 1 : 'any'}" inputmode="decimal" data-r="received" value="${esc(i.r.received)}" placeholder="0 si no llegó nada"></div>` : ''}
                    <div class="c4"><label class="form-label">De eso, rechazado por daño</label><input type="number" class="form-control" min="0" step="${i.commercial_integer ? 1 : 'any'}" inputmode="decimal" data-r="rejected" value="${esc(i.r.rejected)}" placeholder="0"></div></div>
                    ${i.same_unit ? '' : `<div data-paso2><hr class="my-3"><div class="mb-2"><strong>Paso 2.</strong> ¿Cuántos ${esc(i.warehouse_unit)} entran a almacén?</div><div class="aq-campos"><div class="c4"><label class="form-label">Cantidad física (${esc(i.warehouse_unit)}) *</label><input type="number" class="form-control" min="0" step="${i.warehouse_integer ? 1 : 'any'}" inputmode="decimal" data-r="warehouse" value="${esc(i.r.warehouse)}"></div><div class="c8 d-flex align-items-end" data-compara></div></div></div>`}` : ''}
                <div class="mt-2"><label class="form-label">Observaciones</label><input class="form-control" maxlength="1000" data-r="notes" value="${esc(i.r.notes)}"></div>`;
        }
        const caja = v.$('[data-items]');
        caja.innerHTML = items.map((i, k) => `<section class="aq-seccion" data-k="${k}">${pintarItem(i, k)}</section>`).join('');
        function revisar() {
            let listas = 0;
            items.forEach((i, k) => {
                const s = caja.children[k], f = falta(i); if (!f) listas++;
                s.querySelector('[data-listo]').innerHTML = f ? `<span class="chico fw-normal">${esc(f)}</span>` : '<span class="pill verde"><i class="fas fa-check me-1"></i>Revisado</span>';
                if (i.by_roll) {
                    const ok = i.rolls.filter(r => r.status === 'llego'), metros = redondear(ok.reduce((t, r) => t + (Number(r.length) || 0), 0)), meta = redondear(ok.length * i.meters_per_roll);
                    s.querySelector('[data-metros]').innerHTML = `Esperado por ${ok.length} de ${i.rolls.length} rollos: <strong>${cant(meta, 'm')}</strong> · Registrado: <strong>${cant(metros, 'm')}</strong> ${ok.length ? comparar(metros, meta, 'm') : ''}`;
                } else if (!i.same_unit && i.r.modo) {
                    const b = bueno(i); s.querySelector('[data-paso2]').hidden = !(b > 0);
                    s.querySelector('[data-compara]').innerHTML = `<div>Según la orden serían ${i.approximate ? 'aproximadamente ' : ''}<strong>${cant(esperado(i), i.warehouse_unit)}</strong><br>${Number(i.r.warehouse) > 0 ? comparar(Number(i.r.warehouse), esperado(i), i.warehouse_unit) : ''}</div>`;
                }
            });
            const todo = listas === items.length, b = v.$('[data-completar]');
            v.$('[data-avance]').textContent = `${listas} de ${items.length} artículos revisados`;
            b.disabled = !todo; b.textContent = todo && !items.every(completa) ? 'Guardar entrega parcial' : 'Completar auditoría';
        }
        const itemDe = e => { const s = e.target.closest('[data-k]'); return s ? [items[Number(s.dataset.k)], s, Number(s.dataset.k)] : []; };
        caja.addEventListener('click', e => {
            const [i, s, k] = itemDe(e), b = e.target.closest('button'); if (!i || !b) return;
            if (b.dataset.modo) { i.r.modo = b.dataset.modo; if (i.r.modo === 'completo') i.r.received = ''; }
            else if (b.dataset.s) {
                const r = i.rolls[Number(b.dataset.rollo)]; r.status = b.dataset.s;
                if (r.status === 'llego' && !r.number) r.number = d.roll_prefix + String(siguiente++).padStart(3, '0');
            } else return;
            s.innerHTML = pintarItem(i, k); revisar();
            const foco = b.dataset.modo ? s.querySelector('[data-r="received"],[data-r="warehouse"]') : s.querySelector(`[data-campo="length"][data-rollo="${b.dataset.rollo}"]`); if (foco) foco.focus();
        });
        const capturar = e => { const [i] = itemDe(e), t = e.target; if (!i) return; if (t.dataset.r) i.r[t.dataset.r] = t.value; else if (t.dataset.campo) i.rolls[Number(t.dataset.rollo)][t.dataset.campo] = t.value; revisar(); };
        caja.addEventListener('input', capturar); caja.addEventListener('change', capturar);

        v.$('[data-completar]').onclick = e => AD.ocupado(e.currentTarget, async () => {
            const parcial = !items.every(completa);
            if (parcial && !await AD.confirmar({ titulo: 'Entrega parcial', texto: `${o.number} seguirá en Pendientes con lo que falta. Lo aceptado entra hoy a almacén. ¿Guardar?`, si: 'Guardar entrega parcial' })) return;
            const r = await AD.enviar(`/api/auditoria/${id}`, {
                key: d.key ?? o.key, deliveries_seen: d.deliveries_seen ?? o.deliveries_seen, notes: v.$('[data-notas]').value.trim(),
                items: items.map(i => i.by_roll ? { id: i.id, notes: i.r.notes, rolls: i.rolls.filter(x => !x.done).map(x => ({ index: x.index, status: x.status, number: x.number, length: x.length, location: x.location, client: x.client })) }
                    : { id: i.id, complete: i.r.modo === 'completo', received: i.r.received, rejected: i.r.rejected || 0, warehouse: i.r.warehouse, notes: i.r.notes })
            });
            v.cerrar(); AD.aviso(r.message); lista.cargar();
        }).then(() => { if (v.el.isConnected) revisar(); });
        revisar();
    }

    lista.cargar();
    const abrir = new URLSearchParams(location.search).get('abrir'); if (abrir) ver(Number(abrir)).catch(e => AD.aviso(e.message, 'error'));
})();
