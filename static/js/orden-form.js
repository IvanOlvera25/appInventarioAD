/* Formulario único de Orden de Compra. Lo abren Órdenes (nueva y editar) y
   Solicitudes de Compra (con las fechas elegidas ya marcadas):

       OrdenForm.abrir({ elegidas: [idFecha…], orden: idOrden, alGuardar: fn })

   Una partida junta las solicitudes del mismo artículo; cada servicio va aparte.
   Los importes que se ven aquí son una vista previa: el servidor recalcula todo. */
window.OrdenForm = (function () {
    'use strict';
    const { esc, pesos, cant, fecha, num, redondear } = AD;
    const sinAcento = t => String(t || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    const centavos = v => Math.round((v + Number.EPSILON) * 100) / 100;
    const sumarDias = d => { const x = new Date(); x.setDate(x.getDate() + d); return `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}-${String(x.getDate()).padStart(2, '0')}`; };

    async function abrir({ elegidas = [], orden = null, alGuardar } = {}) {
        const base = await AD.get('/api/ordenes/formulario', orden ? { orden } : null);
        const o = base.order, solicitudes = new Map(base.requests.map(r => [r.schedule_id, r]));
        const partidas = [];
        let llave = 0, proveedor = null, cuentas = [], presentaciones = [], ultimas = {}, consultados = new Set(), anticipoPor = 'importe', guardada = false;
        const pedidas = new Set(elegidas.filter(i => solicitudes.has(i)));

        const lista = [...base.requests].sort((a, b) => pedidas.has(b.schedule_id) - pedidas.has(a.schedule_id));
        const v = AD.ventana({
            titulo: o ? `Editar orden ${esc(o.number)}` : `Nueva orden de compra <span class="chico">${esc(base.next_number)}</span>`, ancho: 'modal-orden', estatica: true,
            cuerpo: `
            <section class="aq-seccion"><h6><span class="paso">1</span>Proveedor y condiciones</h6><div class="aq-campos">
                <div class="c6"><label class="form-label">Proveedor *</label><div><input class="form-control" data-o="proveedor" placeholder="Escribe y elige de la lista"></div></div>
                <div class="c6"><label class="form-label">Cuenta destino</label><select class="form-select" data-o="cuenta"><option value="">Elige primero el proveedor</option></select><div class="chico mt-1" data-o="cuentaInfo"></div></div>
                <div class="c3"><label class="form-label">Método de pago *</label><select class="form-select" data-o="metodo"><option value="">Elige…</option>${base.methods.map(m => `<option>${esc(m)}</option>`).join('')}</select></div>
                <div class="c3"><label class="form-label">Condiciones de pago *</label><select class="form-select" data-o="condiciones"><option value="">Elige…</option>${Object.keys(base.terms).map(t => `<option>${esc(t)}</option>`).join('')}</select></div>
                <div class="c3"><label class="form-label">Entrega esperada *</label><input type="date" class="form-control" data-o="entrega"></div>
                <div class="c3"><label class="form-label">Límite de pago</label><input type="date" class="form-control" data-o="limite"></div>
                ${o ? '' : '<div class="c3"><label class="form-label">Registrar como</label><select class="form-select" data-o="estado"><option value="pendiente">Pendiente de entrega</option><option value="cotizacion">Cotización</option></select></div>'}
                <div class="${o ? 'c12' : 'c9'}"><label class="form-label">Observaciones</label><input class="form-control" data-o="notas" maxlength="3000"></div></div></section>

            <section class="aq-seccion"><h6><span class="paso">2</span>Solicitudes a cubrir <span class="pill" data-o="nSolicitudes"></span></h6>
                <div class="d-flex flex-wrap gap-2 mb-2"><div class="flex-grow-1" style="min-width:220px"><input type="search" class="form-control" data-o="filtro" placeholder="Artículo, código, folio, FP, cliente o proyecto" aria-label="Filtrar solicitudes"></div>
                    <label class="d-flex align-items-center gap-2 chico">Requeridas antes del <input type="date" class="form-control" style="width:auto" data-o="antes"></label></div>
                <div class="aq-scroll" style="max-height:290px"><table class="aq-tabla"><thead><tr><th></th><th>Solicitud</th><th>Artículo / servicio</th><th>FP</th><th>Fecha requerida</th><th class="num">Disponible</th><th class="num">Asignar</th></tr></thead><tbody data-o="solicitudes">
                ${lista.map(r => `<tr data-s="${r.schedule_id}"><td><input type="checkbox" class="form-check-input" aria-label="Cubrir ${esc(r.folio)}"></td><td class="folio">${esc(r.folio)}</td>
                    <td><span class="fw-semibold">${r.code ? esc(r.code) + ' · ' : ''}${esc(r.description)}</span>${AD.nota(r.notes)}<div class="chico">${esc([r.category, r.supplier].filter(Boolean).join(' · '))}</div></td>
                    <td>${AD.fp(r.fp)}</td><td>${fecha(r.date)}</td><td class="num">${cant(r.free, r.unit)}</td>
                    <td class="num"><input type="number" class="form-control form-control-sm text-end" style="width:96px;display:inline-block" min="0" max="${r.free}" step="${r.integer ? 1 : 'any'}" value="${r.free}" disabled ${r.type === 'servicio' ? 'readonly' : ''} aria-label="Cantidad de ${esc(r.folio)}"></td></tr>`).join('')
                || '<tr><td colspan="7" class="text-center chico py-3">No hay solicitudes con cantidad disponible. Puedes agregar partidas directamente.</td></tr>'}</tbody></table></div>
                <div class="chico mt-1" data-o="ocultas"></div></section>

            <section class="aq-seccion"><h6><span class="paso">3</span>Partidas <span class="ms-auto"></span><button type="button" class="btn btn-sm btn-outline-primary" data-o="agregar"><i class="fas fa-plus me-1"></i>Agregar partida</button></h6><div data-o="partidas"></div></section>

            <section class="aq-seccion mb-0"><h6><span class="paso">4</span>Costos e IVA</h6><div class="row g-3"><div class="col-lg-7"><div class="aq-campos">
                <div class="c6"><label class="form-label">IVA (${num(base.tax_rate * 100, 0)}%)</label><select class="form-select" data-o="iva"><option value="mas">Agregar IVA al subtotal</option><option value="incluido">Los costos ya incluyen IVA</option><option value="sin">Sin IVA</option></select></div>
                <div class="c6"><label class="form-label">Traslado</label><div class="input-group"><span class="input-group-text">$</span><input type="number" class="form-control" data-o="traslado" min="0" step="0.01" inputmode="decimal"></div></div>
                <div class="c6"><label class="form-label">Anticipo, importe</label><div class="input-group"><span class="input-group-text">$</span><input type="number" class="form-control" data-o="anticipo" min="0" step="0.01" inputmode="decimal"></div></div>
                <div class="c6"><label class="form-label">Anticipo, porcentaje</label><div class="input-group"><input type="number" class="form-control" data-o="anticipoPct" min="0" max="100" step="any" inputmode="decimal"><span class="input-group-text">%</span></div></div>
                <div class="c12 aq-aviso">El anticipo es solo lo acordado con el proveedor: no registra un pago. El pago se registra desde el estado de pago de la orden.</div></div></div>
                <div class="col-lg-5"><div class="aq-totales" data-o="totales"></div></div></div></section>`,
            pie: `<div class="me-auto chico" data-o="resumen"></div><button class="btn btn-light border" data-bs-dismiss="modal">Cerrar</button><button class="btn btn-primary" data-guardar>${o ? 'Guardar cambios' : 'Registrar orden'}</button>`
        });
        const O = n => v.$(`[data-o="${n}"]`);

        // ── Partidas ────────────────────────────────────────────
        const clave = x => x.material_id ? `m${x.material_id}` : x.tool_id ? `t${x.tool_id}` : `s${x.schedule_id || ''}`;
        const requerido = p => p.allocations.length ? redondear(p.allocations.reduce((t, a) => t + a.quantity, 0)) : p.required_quantity;
        const presentacionDe = p => presentaciones.find(x => x.id === p.presentation_id);
        const factorDe = pr => pr.same_unit ? 1 : (ultimas[`p${pr.id}`]?.factor || pr.factor);
        const ajustar = (valor, entera) => entera ? Math.ceil(valor - 1e-6) : redondear(valor);
        const conIva = neto => O('iva').value === 'incluido' ? redondear(neto * (1 + base.tax_rate), 6) : neto;

        function nuevaPartida(datos) {
            const p = { k: ++llave, allocations: [], presentation_id: null, commercial_quantity: 0, warehouse_quantity: 0, factor: 1, is_approximate: false, unit_cost: 0, notes: '', is_additional: false, required_quantity: 0, fp_code: '', manual: false, costoManual: false, ...datos };
            partidas.push(p); return p;
        }
        // Elige presentación (la última comprada si la hay) y propone cantidad y costo.
        function proponer(p, presentacionId) {
            if (p.type === 'servicio' || p.received) return;
            const propias = presentaciones.filter(x => clave(x) === clave(p));
            const id = presentacionId || p.presentation_id || ultimas[clave(p)]?.presentation_id;
            const pr = propias.find(x => x.id === id) || propias[0];
            if (!pr) { p.presentation_id = null; return; }
            const cambio = p.presentation_id !== pr.id;
            p.presentation_id = pr.id;
            if (cambio) { p.factor = factorDe(pr); p.manual = false; p.is_approximate = false; if (!p.costoManual || presentacionId) { p.unit_cost = conIva(ultimas[`p${pr.id}`]?.cost ?? pr.cost); p.costoManual = false; } }
            cubrir(p);
        }
        function cubrir(p) {
            const pr = presentacionDe(p); if (!pr || p.manual) return;
            p.commercial_quantity = ajustar(requerido(p) / p.factor, pr.integer);
            p.warehouse_quantity = equivalencia(p, pr);
        }
        const equivalencia = (p, pr) => pr.same_unit ? p.commercial_quantity : pr.warehouse_integer ? Math.round(p.commercial_quantity * p.factor) : redondear(p.commercial_quantity * p.factor);

        async function consultar() {
            if (!proveedor) return;
            const faltan = partidas.filter(p => p.type !== 'servicio' && !consultados.has(clave(p)));
            if (faltan.length || !consultados.size) {
                const para = proveedor.id;
                const d = await AD.enviar(`/api/proveedores/${para}/opciones`, { materials: faltan.map(p => p.material_id).filter(Boolean), tools: faltan.map(p => p.tool_id).filter(Boolean), presentations: faltan.map(p => p.presentation_id).filter(Boolean) });
                if (!proveedor || proveedor.id !== para) return;
                consultados.add('listo'); faltan.forEach(p => consultados.add(clave(p)));
                const ids = new Set(presentaciones.map(x => x.id));
                presentaciones.push(...d.presentations.filter(x => !ids.has(x.id)));
                Object.entries(d.last).forEach(([k, x]) => { if (!ultimas[k]) ultimas[k] = x; });
                cuentas = d.accounts; proveedor.datos = d.supplier;
                faltan.forEach(p => { if (!p.cargada) proponer(p); p.cargada = false; });
            }
            pintarPartidas();
        }

        async function elegirProveedor(p, conservar) {
            proveedor = p; O('proveedor').value = p.name;
            presentaciones = []; ultimas = {}; consultados = new Set();
            if (!conservar) partidas.forEach(x => { if (x.type !== 'servicio') { x.presentation_id = null; x.costoManual = x.manual = false; } });
            await consultar();
            O('cuenta').innerHTML = `<option value="">${cuentas.length ? 'Sin cuenta destino' : 'El proveedor no tiene cuentas registradas'}</option>` + cuentas.map(c => `<option value="${c.id}">${esc([c.type, c.bank, c.holder].filter(Boolean).join(' · '))}</option>`).join('');
            if (!conservar) {
                if (cuentas.length === 1) O('cuenta').value = cuentas[0].id;
                const dias = proveedor.datos.credit_days, plazo = Object.entries(base.terms).find(([, d]) => d === dias);
                if (!O('condiciones').value && plazo) { O('condiciones').value = plazo[0]; }
                if (!O('entrega').value && proveedor.datos.lead_time_days) O('entrega').value = sumarDias(proveedor.datos.lead_time_days);
                ponerLimite();
            }
            cuentaInfo();
        }
        const cuentaInfo = () => { const c = cuentas.find(x => x.id === Number(O('cuenta').value)); O('cuentaInfo').textContent = c ? [c.bank, c.holder && `Titular: ${c.holder}`, c.clabe && `CLABE: ${c.clabe}`, c.number && `Cuenta: ${c.number}`].filter(Boolean).join(' · ') : ''; };
        function ponerLimite() {
            const dias = base.terms[O('condiciones').value];
            if (O('condiciones').value === '') return;
            O('limite').value = dias === null ? O('entrega').value : sumarDias(dias);
        }

        // ── Selección de solicitudes ────────────────────────────
        function marcar(id, si, cantidad) {
            const r = solicitudes.get(id), fila = v.$(`[data-s="${id}"]`); if (!r || !fila) return;
            const campo = fila.querySelector('input[type=number]');
            fila.querySelector('input[type=checkbox]').checked = si; campo.disabled = !si;
            if (cantidad !== undefined) campo.value = cantidad;
            let p = partidas.find(x => x.allocations.some(a => a.schedule_id === id));
            if (!si) {
                campo.value = r.free;
                if (p) { p.allocations = p.allocations.filter(a => a.schedule_id !== id); if (p.allocations.length) cubrir(p); else partidas.splice(partidas.indexOf(p), 1); }
                return;
            }
            const q = Number(campo.value) || 0;
            if (p) { p.allocations.find(a => a.schedule_id === id).quantity = q; cubrir(p); return; }
            p = r.type !== 'servicio' && partidas.find(x => !x.received && !x.is_additional && clave(x) === clave(r));
            if (p) { p.allocations.push({ schedule_id: id, quantity: q }); cubrir(p); return; }
            p = nuevaPartida({ type: r.type, material_id: r.material_id, tool_id: r.tool_id, code: r.code, description: r.description, warehouse_unit: r.unit, allocations: [{ schedule_id: id, quantity: q }] });
            if (r.type === 'servicio') Object.assign(p, { commercial_quantity: 1, warehouse_quantity: 1, unit_cost: r.amount || 0, costoManual: true });
            else if (consultados.has(clave(p))) proponer(p);
        }
        function filtrar() {
            // Solo oculta renglones: lo ya marcado sigue marcado aunque no se vea.
            const q = sinAcento(O('filtro').value.trim()), antes = O('antes').value; let ocultas = 0;
            v.$$('[data-s]').forEach(f => {
                const r = solicitudes.get(Number(f.dataset.s));
                const texto = sinAcento([r.folio, r.code, r.description, r.category, r.supplier, r.fp && Object.values(r.fp).join(' ')].filter(Boolean).join(' '));
                f.hidden = !((!q || q.split(/\s+/).every(x => texto.includes(x))) && (!antes || (r.date && r.date < antes)));
                if (f.hidden && f.querySelector('input').checked) ocultas++;
            });
            O('ocultas').textContent = ocultas ? `${ocultas} solicitud${ocultas === 1 ? '' : 'es'} marcada${ocultas === 1 ? '' : 's'} no se ve${ocultas === 1 ? '' : 'n'} por el filtro y sigue${ocultas === 1 ? '' : 'n'} en la orden.` : '';
        }

        // ── Dibujo de las partidas ──────────────────────────────
        const situacion = p => {
            if (p.type === 'servicio' || !p.presentation_id) return '';
            const dif = redondear(p.warehouse_quantity - requerido(p));
            return dif < 0 ? `<span class="pill rojo">Faltan ${cant(-dif, p.warehouse_unit)}</span>` : dif > 0 ? `<span class="pill azul">Sobran ${cant(dif, p.warehouse_unit)}</span>` : '<span class="pill verde">Cubierto</span>';
        };
        const conteo = p => p.type !== 'servicio' && p.presentation_id && (p.is_approximate || redondear(p.warehouse_quantity - requerido(p)) > 0);
        function pintarPartidas() {
            const caja = O('partidas');
            caja.innerHTML = !partidas.length ? '<p class="chico mb-0">Marca solicitudes arriba o agrega una partida.</p>' : `<div class="aq-scroll"><table class="aq-tabla" style="min-width:980px"><thead><tr><th style="width:30%">Presentación del proveedor</th><th class="num">Requerido</th><th>Cant. comercial</th><th>Equiv. almacén</th><th>Costo unitario</th><th class="num">Importe</th><th></th></tr></thead><tbody>
                ${partidas.map(p => {
                const pr = presentacionDe(p), servicio = p.type === 'servicio', propias = presentaciones.filter(x => clave(x) === clave(p)), ult = pr && ultimas[`p${pr.id}`], bloq = p.received ? 'disabled' : '';
                const etiquetas = (p.is_additional ? ' <span class="pill violeta">Partida adicional</span>' : '') + (p.received ? ' <span class="pill gris"><i class="fas fa-lock me-1"></i>Con material recibido</span>' : '');
                const folios = p.allocations.map(a => { const r = solicitudes.get(a.schedule_id); return r ? `${r.folio}${r.fp ? ` (FP ${r.fp.fp})` : ''}: ${num(a.quantity, 4)}` : ''; }).filter(Boolean).join('\n');
                return `<tr data-k="${p.k}"><td>${servicio ? `<span class="fw-semibold">${esc(p.description)}</span>` : `<select class="form-select form-select-sm" data-i="presentacion" ${!proveedor || p.received ? 'disabled' : ''} aria-label="Presentación de ${esc(p.description)}">
                        ${!proveedor ? '<option>Elige el proveedor</option>' : (pr ? '' : `<option value="">${propias.length ? 'Elige la presentación…' : 'Este proveedor no la tiene registrada'}</option>`)
                        + propias.map(x => `<option value="${x.id}" ${x.id === p.presentation_id ? 'selected' : ''}>${esc(x.sku)} · ${esc(x.unit)}${x.commercial_name ? ' · ' + esc(x.commercial_name) : ''}</option>`).join('')
                        + (p.received && !pr ? `<option selected>${esc(p.sku || '')}</option>` : '') + '<option value="nueva">+ Registrar nueva presentación…</option>'}</select>
                        <div class="chico mt-1">${p.code ? esc(p.code) + ' · ' : ''}${esc(p.description)}</div>`}
                        <div class="chico">${folios ? AD.nota(folios, 'Solicitudes que cubre') + `${p.allocations.length} solicitud${p.allocations.length === 1 ? '' : 'es'}` : ''}${p.fp_code ? AD.fp(p.fp_code) : ''}${etiquetas}${p.notes ? AD.nota(p.notes) : ''}</div></td>
                    <td class="num">${servicio ? '1 serv.' : cant(requerido(p), p.warehouse_unit)}</td>
                    ${servicio ? '<td>1 serv.</td><td class="chico">No aplica</td>' : `<td><div class="input-group input-group-sm flex-nowrap" style="width:140px"><input type="number" class="form-control text-end" data-i="comercial" min="0" step="${pr?.integer ? 1 : 'any'}" value="${pr || p.received ? p.commercial_quantity : ''}" ${pr ? bloq : 'disabled'} aria-label="Cantidad comercial"><span class="input-group-text">${esc(pr ? pr.unit : p.commercial_unit || '—')}</span></div></td>
                    <td><div class="d-flex gap-1"><button type="button" class="btn btn-sm ${p.is_approximate ? 'btn-warning' : 'btn-light border'}" data-i="aprox" ${!pr || pr.same_unit || p.received ? 'disabled' : ''} aria-pressed="${p.is_approximate}" title="Equivalencia aproximada: Almacén contará al recibir">≈</button>
                        <div class="input-group input-group-sm flex-nowrap" style="width:140px"><input type="number" class="form-control text-end" data-i="almacen" min="0" step="${pr?.warehouse_integer ? 1 : 'any'}" value="${pr || p.received ? p.warehouse_quantity : ''}" ${!pr || pr.same_unit || p.received ? 'disabled' : ''} aria-label="Equivalencia en almacén"><span class="input-group-text">${esc(p.warehouse_unit)}</span></div></div>
                        <div class="mt-1" data-d="situacion"></div><div class="chico" data-d="proporcion"></div>${ult && !p.received ? `<div class="chico">Última compra: ${esc(ult.order)}</div>` : ''}</td>`}
                    <td><div class="input-group input-group-sm flex-nowrap" style="width:140px"><span class="input-group-text">$</span><input type="number" class="form-control text-end" data-i="costo" min="0" step="any" value="${p.unit_cost}" ${servicio || pr ? bloq : 'disabled'} aria-label="Costo unitario"></div></td>
                    <td class="num fw-semibold" data-d="importe"></td>
                    <td class="text-end">${p.received ? '' : AD.boton('fa-trash', p.is_additional ? 'Quitar partida' : 'Quitar y desmarcar sus solicitudes', 'data-i="quitar"', 'rojo')}</td></tr>`;
            }).join('')}</tbody></table></div>`;
            partidas.forEach(refrescar); totales();
        }
        const filaDe = p => v.$(`[data-k="${p.k}"]`);
        function refrescar(p) {
            const f = filaDe(p); if (!f) return;
            const pone = (n, h) => { const c = f.querySelector(`[data-d="${n}"]`); if (c) c.innerHTML = h; };
            const pr = presentacionDe(p);
            pone('situacion', situacion(p) + (conteo(p) ? ' <span class="pill ambar"><i class="fas fa-ruler me-1"></i>Conteo físico en Almacén</span>' : ''));
            pone('proporcion', pr && !pr.same_unit && p.commercial_quantity > 0 ? `1 ${esc(pr.unit)} ${p.is_approximate ? '≈' : '='} ${cant(p.warehouse_quantity / p.commercial_quantity, p.warehouse_unit)}` : '');
            pone('importe', pesos(p.unit_cost * p.commercial_quantity));
        }
        function calcular() {
            const modo = O('iva').value, traslado = centavos(Number(O('traslado').value) || 0);
            const neto = partidas.reduce((t, p) => t + centavos((modo === 'incluido' ? p.unit_cost / (1 + base.tax_rate) : p.unit_cost) * p.commercial_quantity), 0);
            const iva = modo === 'incluido' ? centavos(partidas.reduce((t, p) => t + p.unit_cost * p.commercial_quantity, 0)) - neto : modo === 'mas' ? centavos(neto * base.tax_rate) : 0;
            return { neto: centavos(neto), traslado, iva: centavos(iva), total: centavos(neto + traslado + iva) };
        }
        function totales() {
            const t = calcular();
            if (anticipoPor === 'porcentaje') O('anticipo').value = O('anticipoPct').value === '' ? '' : centavos(t.total * (Number(O('anticipoPct').value) || 0) / 100);
            else O('anticipoPct').value = O('anticipo').value === '' || !t.total ? '' : redondear(Number(O('anticipo').value) / t.total * 100, 2);
            const anticipo = Number(O('anticipo').value) || 0;
            O('totales').innerHTML = `<div><span>Partidas</span><span>${pesos(t.neto)}</span></div><div><span>Traslado</span><span>${pesos(t.traslado)}</span></div><div><span>Subtotal</span><span>${pesos(t.neto + t.traslado)}</span></div><div><span>IVA</span><span>${pesos(t.iva)}</span></div>
                <div class="total"><span>Total</span><span>${pesos(t.total)}</span></div>${anticipo ? `<div><span>Anticipo acordado</span><span>${pesos(anticipo)}</span></div><div><span>Resto</span><span>${pesos(t.total - anticipo)}</span></div>` : ''}`;
            const n = partidas.filter(conteo).length, s = partidas.reduce((x, p) => x + p.allocations.length, 0);
            O('nSolicitudes').textContent = `${s} marcada${s === 1 ? '' : 's'}`;
            O('resumen').innerHTML = `${partidas.length} partida${partidas.length === 1 ? '' : 's'} · <strong>${pesos(t.total)}</strong>${n ? ` · <span style="color:var(--aq-ambar)"><i class="fas fa-ruler me-1"></i>${n} con conteo físico en Almacén</span>` : ''}`;
        }

        // ── Eventos ─────────────────────────────────────────────
        AD.combo(O('proveedor'), {
            buscar: async q => base.suppliers.filter(s => sinAcento(s.name).includes(sinAcento(q === proveedor?.name ? '' : q))).slice(0, 40),
            limpiar: () => { if (proveedor) { proveedor = null; cuentas = []; O('cuenta').innerHTML = '<option value="">Elige primero el proveedor</option>'; cuentaInfo(); pintarPartidas(); } },
            pintar: s => esc(s.name) + (s.temporary ? ' <span class="chico">Datos por completar</span>' : ''),
            elegir: s => elegirProveedor({ ...s }).catch(e => AD.aviso(e.message, 'error'))
        });
        if (o && o.items.some(i => i.received)) { O('proveedor').disabled = true; O('proveedor').title = 'La orden ya tiene material recibido'; }
        O('cuenta').onchange = cuentaInfo;
        O('condiciones').onchange = ponerLimite;
        O('entrega').onchange = () => { if (base.terms[O('condiciones').value] === null) ponerLimite(); };
        O('filtro').oninput = filtrar; O('antes').onchange = O('antes').oninput = filtrar;
        O('solicitudes').addEventListener('change', e => {
            const f = e.target.closest('[data-s]'); if (!f) return;
            const id = Number(f.dataset.s), r = solicitudes.get(id);
            if (e.target.type === 'checkbox') marcar(id, e.target.checked);
            else {
                let q = Number(e.target.value);
                if (!(q > 0) || q > r.free || (r.integer && !Number.isInteger(q))) { AD.aviso(`${r.folio}: escribe una cantidad ${r.integer ? 'entera ' : ''}mayor que 0 y de hasta ${num(r.free, 4)} ${r.unit}.`, 'error'); q = r.free; }
                marcar(id, true, q);
            }
            consultar().catch(err => AD.aviso(err.message, 'error')); if (!proveedor) pintarPartidas(); filtrar();
        });
        const partidaDe = e => partidas.find(p => p.k === Number(e.target.closest('[data-k]')?.dataset.k));
        O('partidas').addEventListener('input', e => {
            const p = partidaDe(e), i = e.target.dataset.i, pr = p && presentacionDe(p); if (!p || !i) return;
            const n = Number(e.target.value) || 0;
            if (i === 'comercial') { p.commercial_quantity = n; p.manual = true; p.warehouse_quantity = equivalencia(p, pr); const c = filaDe(p).querySelector('[data-i="almacen"]'); c.value = p.warehouse_quantity; }
            else if (i === 'almacen') { p.warehouse_quantity = n; p.manual = true; if (p.commercial_quantity > 0 && n > 0) p.factor = n / p.commercial_quantity; }
            else if (i === 'costo') { p.unit_cost = n; p.costoManual = true; }
            else return;
            refrescar(p); totales();
        });
        O('partidas').addEventListener('change', e => {
            const p = partidaDe(e); if (!p || e.target.dataset.i !== 'presentacion') return;
            if (e.target.value === 'nueva') {
                pintarPartidas();
                PresentacionForm.abrir({
                    proveedor: proveedor.id, unidades: base.units, origen: 'Orden de compra', articulo: { material_id: p.material_id, tool_id: p.tool_id, code: p.code, name: p.description, warehouse_unit: p.warehouse_unit },
                    alGuardar: x => { presentaciones.push(x); proponer(p, x.id); pintarPartidas(); }
                });
            } else { proponer(p, Number(e.target.value)); pintarPartidas(); }
        });
        O('partidas').addEventListener('click', e => {
            const b = e.target.closest('button[data-i]'), p = partidaDe(e); if (!b || !p) return;
            if (b.dataset.i === 'aprox') { p.is_approximate = !p.is_approximate; pintarPartidas(); }
            else if (b.dataset.i === 'quitar') { if (p.allocations.length) [...p.allocations].forEach(a => marcar(a.schedule_id, false)); else partidas.splice(partidas.indexOf(p), 1); pintarPartidas(); filtrar(); }
        });
        let modoIva = 'mas';
        O('iva').onchange = () => {
            // Los costos propuestos vienen sin IVA; los que se teclearon se respetan tal cual.
            const antes = modoIva === 'incluido', ahora = O('iva').value === 'incluido'; modoIva = O('iva').value;
            if (antes !== ahora) partidas.forEach(p => { if (!p.costoManual) p.unit_cost = redondear(ahora ? p.unit_cost * (1 + base.tax_rate) : p.unit_cost / (1 + base.tax_rate), 6); });
            pintarPartidas();
        };
        O('traslado').oninput = totales;
        O('anticipo').oninput = () => { anticipoPor = 'importe'; totales(); };
        O('anticipoPct').oninput = () => { anticipoPor = 'porcentaje'; totales(); };
        O('agregar').onclick = () => adicional(p => { nuevaPartida(p); if (p.type === 'servicio' || !proveedor) pintarPartidas(); else { const n = partidas[partidas.length - 1]; if (consultados.has(clave(n))) { proponer(n); pintarPartidas(); } else consultar().catch(e => AD.aviso(e.message, 'error')); } });

        v.$('[data-guardar]').onclick = e => AD.ocupado(e.currentTarget, async () => {
            if (!proveedor) throw new Error('Elige el proveedor de la lista.');
            if (!partidas.length) throw new Error('Marca al menos una solicitud o agrega una partida.');
            const sin = partidas.find(p => p.type !== 'servicio' && !p.presentation_id && !p.received);
            if (sin) throw new Error(`Falta la presentación del proveedor para ${sin.description}.`);
            const corta = partidas.find(p => !p.received && p.type !== 'servicio' && redondear(p.warehouse_quantity - requerido(p)) < 0);
            if (corta) throw new Error(`A ${corta.description} le faltan ${num(requerido(corta) - corta.warehouse_quantity, 4)} ${corta.warehouse_unit}. Aumenta la cantidad comercial o reduce lo asignado.`);
            const enCero = partidas.filter(p => !p.received && !(p.unit_cost > 0));
            if (enCero.length && !await AD.confirmar({ titulo: 'Partidas sin costo', texto: `${enCero.map(p => p.description).join(', ')}: el costo está en $0.00 y así entrará al inventario. ¿Continuar?`, si: 'Continuar' })) return;
            const datos = {
                supplier_id: proveedor.id, account_id: Number(O('cuenta').value) || null, payment_terms: O('condiciones').value, payment_method: O('metodo').value,
                payment_deadline: O('limite').value, expected_date: O('entrega').value, advance_amount: Number(O('anticipo').value) || 0,
                prices_include_tax: O('iva').value === 'incluido', add_tax: O('iva').value === 'mas', shipping_cost: Number(O('traslado').value) || 0,
                notes: O('notas').value.trim(), status: O('estado') ? O('estado').value : undefined,
                items: partidas.map(p => ({
                    id: p.id, type: p.type, material_id: p.material_id, tool_id: p.tool_id, description: p.description, presentation_id: p.presentation_id,
                    commercial_quantity: p.commercial_quantity, warehouse_quantity: p.warehouse_quantity, is_approximate: p.is_approximate, unit_cost: p.unit_cost,
                    is_additional: p.is_additional, fp_code: p.fp_code, required_quantity: p.required_quantity, notes: p.notes, allocations: p.allocations
                }))
            };
            const d = o ? await AD.enviar(`/api/ordenes/${o.id}`, datos, 'PUT') : await AD.enviar('/api/ordenes', datos);
            guardada = true; v.cerrar(); AD.aviso(d.message); if (alGuardar) alGuardar(d);
        });

        // ── Carga inicial ───────────────────────────────────────
        if (o) {
            o.items.forEach(i => {
                nuevaPartida({ ...i, factor: i.commercial_quantity ? i.warehouse_quantity / i.commercial_quantity : 1, manual: true, costoManual: true, cargada: true });
                i.allocations.forEach(a => {
                    const fila = v.$(`[data-s="${a.schedule_id}"]`); if (!fila) return;
                    const caja = fila.querySelector('input[type=checkbox]'), campo = fila.querySelector('input[type=number]');
                    caja.checked = true; campo.value = a.quantity; campo.disabled = i.received; caja.disabled = i.received;
                    fila.parentElement.prepend(fila);
                });
            });
            O('metodo').value = o.payment_method || ''; O('condiciones').value = o.payment_terms || ''; O('entrega').value = o.expected_date || ''; O('limite').value = o.payment_deadline || '';
            O('notas').value = o.notes; O('traslado').value = o.shipping_cost || ''; O('anticipo').value = o.advance_amount || '';
            O('iva').value = modoIva = o.prices_include_tax ? 'incluido' : o.add_tax ? 'mas' : 'sin';
            const s = base.suppliers.find(x => x.id === o.supplier_id);
            if (s) { await elegirProveedor({ ...s }, true); O('cuenta').value = o.account_id || ''; cuentaInfo(); }
        } else {
            pedidas.forEach(i => marcar(i, true));
            const deServicio = [...new Set([...pedidas].map(i => solicitudes.get(i).supplier_id).filter(Boolean))];
            const unico = deServicio.length === 1 && base.suppliers.find(s => s.id === deServicio[0]);
            if (unico) await elegirProveedor({ ...unico });
        }
        pintarPartidas(); filtrar();
        return v;
    }

    // Partida que no viene de una solicitud.
    function adicional(agregar) {
        let tipo = 'material', articulo = null, fpElegida = '';
        const v = AD.ventana({
            titulo: 'Agregar partida', ancho: 'modal-lg',
            cuerpo: '<div class="aq-opciones mb-3" data-tipos><button type="button" data-tipo="material">Material</button><button type="button" data-tipo="herramienta">Herramienta</button><button type="button" data-tipo="servicio">Servicio</button></div><div class="aq-campos" data-campos></div>',
            pie: '<button class="btn btn-light border" data-bs-dismiss="modal">Volver</button><button class="btn btn-primary" data-si>Agregar partida</button>'
        });
        const C = n => v.$(`[data-c="${n}"]`);
        const pintar = () => {
            articulo = null; fpElegida = '';
            v.$$('[data-tipo]').forEach(b => b.classList.toggle('activa', b.dataset.tipo === tipo));
            const fpHtml = '<div class="c6"><label class="form-label">FP (opcional)</label><div><input class="form-control" data-c="fp" placeholder="Número, cliente o proyecto"></div></div>';
            v.$('[data-campos]').innerHTML = (tipo === 'servicio'
                ? `<div class="c12"><label class="form-label">Descripción *</label><input class="form-control" data-c="descripcion" maxlength="255"></div>${fpHtml}<div class="c6"><label class="form-label">Importe *</label><input type="number" class="form-control" data-c="importe" min="0" step="0.01" inputmode="decimal"></div>`
                : `<div class="c9"><label class="form-label">${tipo === 'material' ? 'Material' : 'Herramienta'} *</label><div><input class="form-control" data-c="articulo" placeholder="Busca por código o nombre y elige de la lista"></div></div><div class="c3"><label class="form-label">Cantidad * <span data-c="unidad"></span></label><input type="number" class="form-control" data-c="cantidad" min="0" step="any" inputmode="decimal"></div>${tipo === 'material' ? fpHtml : ''}`)
                + '<div class="c12"><label class="form-label">Nota</label><input class="form-control" data-c="nota" maxlength="1000"></div>';
            if (C('articulo')) AD.combo(C('articulo'), {
                buscar: async q => (await AD.get('/api/solicitudes/catalogo', { tipo, q })).items, limpiar: () => { articulo = null; },
                pintar: f => `<strong>${esc(f.code)}</strong> ${esc(f.name)}<div class="chico">${esc([f.category, f.unit].filter(Boolean).join(' · '))}</div>`,
                elegir: (f, i) => { articulo = f; i.value = `${f.code} · ${f.name}`; C('unidad').textContent = `(${f.unit})`; C('cantidad').focus(); }
            });
            if (C('fp')) AD.comboFP(C('fp'), (f, i) => { fpElegida = f.fp; i.value = `${f.fp} · ${f.project}`; }, () => { fpElegida = ''; });
        };
        v.$('[data-tipos]').onclick = e => { const b = e.target.closest('[data-tipo]'); if (b && b.dataset.tipo !== tipo) { tipo = b.dataset.tipo; pintar(); } };
        v.$('[data-si]').onclick = () => {
            const mal = t => AD.aviso(t, 'error');
            if (C('fp') && C('fp').value.trim() && !fpElegida) return mal('Elige la FP de la lista o deja el campo vacío.');
            const comun = { type: tipo, is_additional: true, notes: C('nota').value.trim(), fp_code: fpElegida };
            if (tipo === 'servicio') {
                if (!C('descripcion').value.trim()) return mal('Describe el servicio.');
                if (!(Number(C('importe').value) > 0)) return mal('Escribe el importe del servicio.');
                agregar({ ...comun, description: C('descripcion').value.trim(), warehouse_unit: 'serv.', commercial_quantity: 1, warehouse_quantity: 1, required_quantity: 1, unit_cost: Number(C('importe').value), costoManual: true });
            } else {
                const q = Number(C('cantidad').value);
                if (!articulo) return mal('Elige el artículo de la lista.');
                if (!(q > 0) || (articulo.integer && !Number.isInteger(q))) return mal(`Escribe una cantidad ${articulo.integer ? 'entera ' : ''}mayor que 0.`);
                agregar({ ...comun, [tipo === 'material' ? 'material_id' : 'tool_id']: articulo.id, code: articulo.code, description: articulo.name, warehouse_unit: articulo.unit, required_quantity: q });
            }
            v.cerrar();
        };
        pintar();
    }
    return { abrir };
})();
