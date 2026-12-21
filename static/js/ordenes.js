(function () {
    'use strict';
    const { esc, pesos, costo, cant, fecha, pill, boton } = AD;
    const raiz = document.getElementById('ordenes'), porId = new Map();
    const pillPago = o => pill(o.status === 'cancelada' ? 'cancelado' : o.overdue ? 'vencido' : o.payment_status, o.payment_label);

    const fila = o => {
        const viva = o.status !== 'cancelada';
        return `<tr class="${viva ? '' : 'tachada'}">
            <td data-t="Orden"><span class="folio">${esc(o.number)}</span><div class="chico">${esc(o.author)}</div><div class="chico">${esc(o.created_at)}</div></td>
            <td class="principal fw-semibold" data-t="Proveedor">${esc(o.supplier)}</td>
            <td class="legible" data-t="FP asociadas">${AD.fps(o.fps)}</td>
            <td class="num" data-t="Importe"><strong>${pesos(o.total)}</strong>${o.tax ? `<div class="chico">Incluye ${pesos(o.tax)} de IVA</div>` : '<div class="chico">Sin IVA</div>'}</td>
            <td class="legible" data-t="Estado de la orden">${pill(o.status, o.status_label)}</td>
            <td class="legible" data-t="Estado de pago">${pillPago(o)}${o.paid > 0 && o.paid < o.total ? `<div class="chico">Pagado ${pesos(o.paid)}</div>` : ''}</td>
            <td data-t="Límite de pago" ${o.overdue ? 'style="color:var(--aq-rojo);font-weight:700"' : ''}>${fecha(o.deadline)}</td>
            <td class="acciones">${boton('fa-eye', 'Ver detalle', `data-a="ver" data-id="${o.id}"`)}${boton('fa-truck', 'Editar estado de la orden', `data-a="estado" data-id="${o.id}" ${o.editable ? '' : 'disabled'}`)}
                ${boton('fa-hand-holding-dollar', 'Editar estado de pago', `data-a="pago" data-id="${o.id}" ${viva ? '' : 'disabled'}`)}${boton('fa-pen-to-square', 'Editar orden', `data-a="editar" data-id="${o.id}" ${o.editable ? '' : 'disabled'}`)}
                ${boton('fa-ban', 'Cancelar orden', `data-a="cancelar" data-id="${o.id}" ${o.editable ? '' : 'disabled'}`, 'rojo')}</td></tr>`;
    };
    const lista = new AD.Lista({
        raiz, url: '/api/ordenes', pestana: 'todas', exportar: '/api/ordenes/exportar',
        pintar: d => {
            d.items.forEach(o => porId.set(o.id, o));
            return d.items.length ? `<div class="table-responsive"><table class="aq-tabla tarjetas"><thead><tr><th>Orden</th><th>Proveedor</th><th>FP asociadas</th><th class="num">Importe</th><th>Estado de la orden</th><th>Estado de pago</th><th>Límite de pago</th><th class="acciones">Acciones</th></tr></thead><tbody>${d.items.map(fila).join('')}</tbody></table></div>` : AD.vacio('No hay órdenes con esos filtros.');
        },
        alCargar: d => {
            raiz.querySelector('[data-kpis]').innerHTML = AD.kpis([
                { icono: 'fa-truck', color: 'ambar', valor: AD.num(d.kpis.pendientes, 0), texto: 'Pendientes de entrega' }, { icono: 'fa-boxes-stacked', color: 'azul', valor: AD.num(d.kpis.parciales, 0), texto: 'Entregas parciales' },
                { icono: 'fa-dollar-sign', color: 'verde', valor: pesos(d.kpis.por_pagar), texto: 'Por pagar este mes' }, { icono: 'fa-calendar-xmark', color: 'rojo', valor: AD.num(d.kpis.vencidos, 0), texto: 'Pagos vencidos' }]);
        }
    });

    raiz.addEventListener('click', e => {
        const b = e.target.closest('[data-a]'); if (!b) return;
        const o = porId.get(Number(b.dataset.id));
        ({ ver: () => ver(o.id), estado: () => estado(o), pago: () => pago(o), cancelar: () => cancelar(o), editar: () => AD.ocupado(b, () => OrdenForm.abrir({ orden: o.id, alGuardar: () => lista.cargar() })) })[b.dataset.a]();
    });
    const nueva = document.getElementById('nuevaOrden');
    nueva.onclick = () => AD.ocupado(nueva, () => OrdenForm.abrir({ alGuardar: () => lista.cambiar('todas') }));

    // ── Estados ─────────────────────────────────────────────────
    // Recibida o parcial no se elige a mano: lo define Auditoría de Ingresos.
    async function estado(o) {
        let d; try { d = (await AD.get(`/api/ordenes/${o.id}`)).order; } catch (e) { return AD.aviso(e.message, 'error'); }
        const opciones = d.has_deliveries ? [] : ['cotizacion', 'pendiente', 'en_ruta'];
        if (!d.pending_physical) opciones.push('entregada');
        const nota = d.pending_physical ? 'Entrega parcial y Entregada los marca Auditoría de Ingresos cuando Almacén recibe el material.' : 'Esta orden no tiene material por recibir: puedes marcarla como entregada al terminar el servicio.';
        if (!opciones.length) return AD.aviso(`${o.number} ya tiene material recibido: su estado lo define Auditoría de Ingresos.`, 'aviso');
        const v = AD.ventana({
            titulo: `Estado de ${esc(o.number)}`, cuerpo: `<p>Estado actual: ${pill(o.status, o.status_label)}</p><label class="form-label">Nuevo estado</label>
                <select class="form-select mb-3" data-e>${opciones.map(s => `<option value="${s}" ${s === o.status ? 'selected' : ''}>${esc(PAGINA.estados[s])}</option>`).join('')}</select><div class="aq-aviso azul">${nota}</div>`,
            pie: '<button class="btn btn-light border" data-bs-dismiss="modal">Volver</button><button class="btn btn-primary" data-si>Guardar estado</button>'
        });
        v.$('[data-si]').onclick = e => AD.ocupado(e.currentTarget, async () => { const r = await AD.enviar(`/api/ordenes/${o.id}/estado`, { status: v.$('[data-e]').value }); v.cerrar(); AD.aviso(r.message); lista.cargar(); });
    }
    function pago(o) {
        const v = AD.ventana({
            titulo: `Pago de ${esc(o.number)}`,
            cuerpo: `<dl class="aq-datos mb-3"><div><dt>Total</dt><dd>${pesos(o.total)}</dd></div><div><dt>Pagado</dt><dd>${pesos(o.paid)}</dd></div><div><dt>Anticipo acordado</dt><dd>${o.advance ? pesos(o.advance) : 'Sin anticipo'}</dd></div><div><dt>Límite</dt><dd>${fecha(o.deadline)}</dd></div></dl>
                <label class="form-label">Estado de pago</label><select class="form-select mb-3" data-e>${Object.entries(PAGINA.pagos).map(([k, t]) => `<option value="${k}" ${k === o.payment_status ? 'selected' : ''} ${k === 'anticipo_liquidado' && !o.advance ? 'disabled' : ''}>${esc(t)}</option>`).join('')}</select>
                <div data-importe hidden><label class="form-label">Importe pagado hasta hoy *</label><div class="input-group mb-3"><span class="input-group-text">$</span><input type="number" class="form-control" min="0" step="0.01" inputmode="decimal" data-m value="${o.payment_status === 'parcial' ? o.paid : ''}"></div></div>
                <div class="aq-aviso azul">"Vencido" se marca solo cuando pasa la fecha límite y la orden no está pagada.</div>`,
            pie: '<button class="btn btn-light border" data-bs-dismiss="modal">Volver</button><button class="btn btn-primary" data-si>Guardar pago</button>'
        });
        const ver = () => { v.$('[data-importe]').hidden = v.$('[data-e]').value !== 'parcial'; }; v.$('[data-e]').onchange = ver; ver();
        v.$('[data-si]').onclick = e => AD.ocupado(e.currentTarget, async () => { const r = await AD.enviar(`/api/ordenes/${o.id}/pago`, { payment_status: v.$('[data-e]').value, amount_paid: v.$('[data-m]').value }); v.cerrar(); AD.aviso(r.message); lista.cargar(); });
    }
    const cancelar = o => AD.pedirMotivo({
        titulo: `Cancelar ${o.number}`, si: 'Cancelar orden', motivos: PAGINA.motivos,
        texto: `${o.supplier}, ${pesos(o.total)}. Lo que no se ha recibido vuelve a quedar libre en Solicitudes de Compra; el historial se conserva.` + (o.paid > 0 ? ` Tiene ${pesos(o.paid)} pagados: acuerda la devolución con el proveedor.` : ''),
        hacer: async datos => { const r = await AD.enviar(`/api/ordenes/${o.id}/cancelar`, datos); AD.aviso(r.message); lista.cargar(); }
    });

    // ── Detalle ─────────────────────────────────────────────────
    async function ver(id) {
        try {
            const o = (await AD.get(`/api/ordenes/${id}`)).order;
            const partidas = o.items.map(i => `<tr><td><span class="fw-semibold">${i.code ? esc(i.code) + ' · ' : ''}${esc(i.description)}</span>${AD.nota(i.notes)}<div class="chico">${i.sku ? `Clave ${esc(i.sku)}` : esc(i.category)}</div>
                ${i.additional ? '<span class="pill violeta">Partida adicional</span> ' : ''}${i.physical_count ? '<span class="pill ambar">Conteo físico</span>' : ''}</td>
                <td class="num">${cant(i.commercial_quantity, i.commercial_unit)}<div class="chico">${i.commercial_unit === i.warehouse_unit ? '' : cant(i.warehouse_quantity, i.warehouse_unit) + ' en almacén'}</div></td>
                <td class="num">${i.type === 'servicio' ? '—' : `${cant(i.received_commercial, i.commercial_unit)}${i.commercial_unit === i.warehouse_unit ? '' : `<div class="chico">${cant(i.received_warehouse, i.warehouse_unit)}</div>`}`}</td>
                <td>${i.allocations.map(a => `<div class="${a.released ? 'text-decoration-line-through chico' : ''}"><a class="text-decoration-none fw-semibold" href="/solicitudes-compra?q=${encodeURIComponent(a.folio)}">${esc(a.folio)}</a> ${cant(a.quantity, i.warehouse_unit)} ${AD.fp(a.fp)}</div>`).join('') || (i.fp ? AD.fp(i.fp) : '<span class="chico">Sin solicitud</span>')}${i.surplus > 0 ? `<div class="chico">Excedente sin asignar: ${cant(i.surplus, i.warehouse_unit)}</div>` : ''}</td>
                <td class="num">${costo(i.unit_cost)}</td><td class="num">${pesos(i.subtotal)}</td></tr>`).join('');
            const v = AD.ventana({
                titulo: `${esc(o.number)} ${pill(o.status, o.status_label)} ${pillPago(o)}`, ancho: 'modal-orden',
                cuerpo: `<dl class="aq-datos mb-3"><div><dt>Proveedor</dt><dd>${esc(o.supplier)}<div class="chico">${esc(o.rfc)}</div></dd></div><div><dt>Condiciones</dt><dd>${esc(o.terms)}<div class="chico">${esc(o.method)}</div></dd></div>
                    <div><dt>Entrega esperada</dt><dd>${fecha(o.expected)}</dd></div><div><dt>Límite de pago</dt><dd>${fecha(o.deadline)}</dd></div><div><dt>Registró</dt><dd>${esc(o.author)}<div class="chico">${esc(o.created_at)}</div></dd></div>
                    ${o.account ? `<div><dt>Cuenta destino</dt><dd>${esc(o.account.bank)}<div class="chico">${esc([o.account.holder, o.account.clabe && `CLABE ${o.account.clabe}`, o.account.number && `Cuenta ${o.account.number}`].filter(Boolean).join(' · '))}</div></dd></div>` : ''}</dl>
                    ${o.notes ? `<div class="aq-aviso mb-3" style="white-space:pre-line">${esc(o.notes)}</div>` : ''}
                    ${o.cancelled ? `<div class="aq-aviso rojo mb-3"><strong>${esc(o.cancelled.reason)}</strong>${o.cancelled.notes ? `<br>${esc(o.cancelled.notes)}` : ''}<br>${esc(o.cancelled.by)} · ${esc(o.cancelled.at)}</div>` : ''}
                    <div class="aq-scroll mb-3"><table class="aq-tabla" style="min-width:900px"><thead><tr><th>Partida</th><th class="num">Cantidad</th><th class="num">Recibido</th><th>Solicitudes y FP</th><th class="num">Costo sin IVA</th><th class="num">Importe</th></tr></thead><tbody>${partidas}</tbody></table></div>
                    <div class="row g-3"><div class="col-lg-7">${o.deliveries.length ? `<h6 class="fw-bold">Recepciones</h6><ul class="list-unstyled">${o.deliveries.map(d => `<li class="border-bottom py-2">${pill(d.result === 'Completa' ? 'entregada' : 'parcial', d.result)} ${esc(d.user)} · ${esc(d.date)}${d.notes ? `<div class="chico">${esc(d.notes)}</div>` : ''}</li>`).join('')}</ul>` : ''}
                        <h6 class="fw-bold">Historial</h6><div style="max-height:260px;overflow:auto">${AD.historial(o.history)}</div></div>
                        <div class="col-lg-5"><div class="aq-totales">${o.shipping ? `<div><span>Partidas</span><span>${pesos(o.subtotal - o.shipping)}</span></div><div><span>Traslado</span><span>${pesos(o.shipping)}</span></div>` : ''}<div><span>Subtotal</span><span>${pesos(o.subtotal)}</span></div><div><span>IVA</span><span>${pesos(o.tax)}</span></div>
                        <div class="total"><span>Total</span><span>${pesos(o.total)}</span></div>${o.advance ? `<div><span>Anticipo acordado</span><span>${pesos(o.advance)}</span></div>` : ''}<div><span>Pagado</span><span>${pesos(o.paid)}</span></div><div><span>Por pagar</span><span>${pesos(o.total - o.paid)}</span></div></div></div></div>`,
                pie: o.editable ? '<button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button><button class="btn btn-primary" data-editar>Editar orden</button>' : ''
            });
            const ed = v.$('[data-editar]'); if (ed) ed.onclick = () => AD.ocupado(ed, async () => { await OrdenForm.abrir({ orden: id, alGuardar: () => lista.cargar() }); v.cerrar(); });
        } catch (e) { AD.aviso(e.message, 'error'); }
    }

    lista.cargar();
    const abrir = new URLSearchParams(location.search).get('abrir'); if (abrir) ver(Number(abrir));
})();
