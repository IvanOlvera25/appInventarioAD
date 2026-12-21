/* Núcleo compartido: peticiones, avisos, notas de FP, listados y ventanas.
   Todo lo que venga del servidor se pinta pasando por AD.esc. */
window.AD = (function () {
    'use strict';

    const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
    const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ESC[c]);
    const nf = {};
    const num = (v, dec = 2) => (nf[dec] ||= new Intl.NumberFormat('es-MX', { maximumFractionDigits: dec })).format(Number(v) || 0);
    const pesosFmt = new Intl.NumberFormat('es-MX', { style: 'currency', currency: 'MXN' });
    const pesos = v => v === null || v === undefined || v === '' ? '—' : pesosFmt.format(Number(v) || 0);
    const costoFmt = new Intl.NumberFormat('es-MX', { style: 'currency', currency: 'MXN', maximumFractionDigits: 4 });
    const costo = v => v === null || v === undefined || v === '' ? '—' : costoFmt.format(Number(v) || 0);
    const cant = (v, unidad) => `${num(v, 4)}${unidad ? ' ' + esc(unidad) : ''}`;
    const MESES = ['ene', 'feb', 'mar', 'abr', 'may', 'jun', 'jul', 'ago', 'sep', 'oct', 'nov', 'dic'];
    function fecha(iso, hora) {
        if (!iso) return '—';
        const m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}:\d{2}))?/.exec(iso);
        if (!m) return esc(iso);
        return `${m[3]}/${MESES[m[2] - 1]}/${m[1]}` + (hora && m[4] ? ` ${m[4]}` : '');
    }
    const hoy = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };
    const redondear = (v, dec = 4) => Math.round((Number(v) || 0) * 10 ** dec) / 10 ** dec;
    const espera = (fn, ms = 300) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

    // ── Peticiones ──────────────────────────────────────────────
    async function pedir(url, opciones) {
        let r, d;
        try { r = await fetch(url, opciones); } catch (e) { throw new Error('No hay conexión con el servidor. Revisa tu red e inténtalo de nuevo.'); }
        if (r.redirected && r.url.includes('/login')) { location.href = '/login'; throw new Error('Tu sesión terminó. Vuelve a entrar.'); }
        try { d = await r.json(); } catch (e) { throw new Error(`El servidor respondió con un error (${r.status}). Inténtalo de nuevo.`); }
        if (!r.ok || d.success === false) { const err = new Error(d.message || `Error ${r.status}`); err.datos = d; err.status = r.status; throw err; }
        return d;
    }
    const consulta = p => new URLSearchParams(Object.entries(p || {}).filter(([, v]) => v !== '' && v !== null && v !== undefined)).toString();
    const get = (url, params) => pedir(params ? `${url}?${consulta(params)}` : url, { headers: { Accept: 'application/json' } });
    const enviar = (url, datos, metodo = 'POST') => pedir(url, { method: metodo, headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, body: JSON.stringify(datos || {}) });

    // Bloquea el botón mientras la petición está en curso: un doble clic no guarda dos veces.
    async function ocupado(boton, fn) {
        if (boton && boton.disabled) return;
        const antes = boton ? boton.innerHTML : '';
        if (boton) { boton.disabled = true; boton.innerHTML = `<span class="spinner-border spinner-border-sm me-1"></span>${esc(boton.textContent.trim())}`; }
        try { return await fn(); }
        catch (e) { aviso(e.message, 'error'); }
        finally { if (boton) { boton.disabled = false; boton.innerHTML = antes; } }
    }

    function aviso(texto, tipo) {
        let caja = document.querySelector('.aq-toasts');
        if (!caja) { caja = document.createElement('div'); caja.className = 'aq-toasts'; caja.setAttribute('role', 'status'); caja.setAttribute('aria-live', 'polite'); document.body.append(caja); }
        const t = document.createElement('div');
        t.className = 'aq-toast' + (tipo === 'error' ? ' error' : tipo === 'aviso' ? ' aviso-t' : '');
        t.textContent = texto;
        caja.append(t);
        setTimeout(() => t.remove(), tipo === 'error' ? 7000 : 4000);
    }

    // ── Ventanas ────────────────────────────────────────────────
    function ventana({ titulo, cuerpo, pie, ancho = '', alCerrar, estatica = false }) {
        const el = document.createElement('div');
        el.className = 'modal fade aq-modal';
        el.tabIndex = -1;
        el.innerHTML = `<div class="modal-dialog modal-dialog-scrollable ${ancho}"><div class="modal-content">
            <div class="modal-header"><h2 class="modal-title">${titulo}</h2><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>
            <div class="modal-body">${cuerpo || ''}</div>${pie ? `<div class="modal-footer">${pie}</div>` : ''}</div></div>`;
        document.body.append(el);
        const m = new bootstrap.Modal(el, estatica ? { backdrop: 'static' } : {});
        // Al abrir una ventana sobre otra, la de abajo no debe tapar a la nueva.
        const abiertas = document.querySelectorAll('.modal.show').length;
        el.style.zIndex = 1055 + abiertas * 20;
        el.addEventListener('shown.bs.modal', () => {
            const fondos = document.querySelectorAll('.modal-backdrop');
            if (fondos.length) fondos[fondos.length - 1].style.zIndex = 1050 + abiertas * 20;
            const primero = el.querySelector('[autofocus]'); if (primero) primero.focus();
        });
        el.addEventListener('hidden.bs.modal', () => {
            el.remove();
            if (document.querySelector('.modal.show')) document.body.classList.add('modal-open');
            if (alCerrar) alCerrar();
        });
        m.show();
        return { el, $: s => el.querySelector(s), $$: s => [...el.querySelectorAll(s)], cerrar: () => m.hide() };
    }

    function confirmar({ titulo, texto, si = 'Aceptar', peligro = false }) {
        return new Promise(res => {
            let ok = false;
            const v = ventana({
                titulo: esc(titulo), cuerpo: `<p class="mb-0">${esc(texto)}</p>`, alCerrar: () => res(ok),
                pie: `<button class="btn btn-light border" data-bs-dismiss="modal">Volver</button><button class="btn ${peligro ? 'btn-danger' : 'btn-primary'}" data-si>${esc(si)}</button>`
            });
            v.$('[data-si]').onclick = () => { ok = true; v.cerrar(); };
        });
    }

    // Cancelaciones: el motivo es obligatorio. `hacer` recibe {reason_id, notes, ...extra} y puede fallar sin cerrar.
    function pedirMotivo({ titulo, texto, motivos, extra = '', si = 'Cancelar', leerExtra, hacer }) {
        const v = ventana({
            titulo: esc(titulo),
            cuerpo: `${texto ? `<p>${esc(texto)}</p>` : ''}${extra}
                <label class="form-label">Motivo *</label>
                <select class="form-select mb-3" data-motivo><option value="">Selecciona un motivo…</option>${motivos.map(m => `<option value="${m.id}">${esc(m.name)}</option>`).join('')}</select>
                <label class="form-label">Observaciones</label><textarea class="form-control" rows="3" maxlength="500" data-notas></textarea>`,
            pie: `<button class="btn btn-light border" data-bs-dismiss="modal">Volver</button><button class="btn btn-danger" data-si disabled>${esc(si)}</button>`
        });
        v.$('[data-motivo]').onchange = e => { v.$('[data-si]').disabled = !e.target.value; };
        v.$('[data-si]').onclick = e => ocupado(e.currentTarget, async () => {
            await hacer({ reason_id: Number(v.$('[data-motivo]').value), notes: v.$('[data-notas]').value.trim(), ...(leerExtra ? leerExtra(v) : {}) });
            v.cerrar();
        });
        return v;
    }

    // ── Pastillas y piezas comunes ──────────────────────────────
    const COLOR = {
        pendiente: 'ambar', en_orden: 'indigo', parcial: 'azul', entregada: 'verde', cancelada: 'gris', cancelado: 'gris',
        cotizacion: 'gris', en_ruta: 'indigo', anticipo_liquidado: 'teal', pagado: 'verde', vencido: 'rojo', completada: 'verde',
        material: 'azul', consumible: 'ambar', herramienta: 'verde', servicio: 'violeta'
    };
    const pill = (clave, texto) => `<span class="pill ${COLOR[clave] || 'gris'}">${esc(texto)}</span>`;
    function fp(o) {
        if (!o) return '<span class="chico">Sin FP</span>';
        const c = typeof o === 'string' ? { fp: o } : o;
        if (!c.fp) return '<span class="chico">Sin FP</span>';
        // Sin datos a la mano se piden al abrir la nota.
        const datos = c.client !== undefined || c.project !== undefined ? ` data-fp-info="${esc(JSON.stringify(c))}"` : '';
        return `<button type="button" class="fp-chip" data-fp-chip="${esc(c.fp)}"${datos} aria-label="Datos del FP ${esc(c.fp)}">${esc(c.fp)}<i class="fas fa-circle-info"></i></button>`;
    }
    const fps = lista => !lista || !lista.length ? '<span class="chico">Sin FP</span>'
        : lista.slice(0, 2).map(fp).join('<br>') + (lista.length > 2 ? `<br><button type="button" class="fp-chip chico" data-nota="${esc(lista.slice(2).map(f => [f.fp, f.project, f.client].filter(Boolean).join(' · ')).join('\n'))}" data-nota-titulo="Otros FP de la orden">+${lista.length - 2} FP más</button>` : '');
    const nota = (texto, titulo = 'Notas') => texto ? `<button type="button" class="nota-chip" data-nota="${esc(texto)}" data-nota-titulo="${esc(titulo)}" aria-label="Ver notas"><i class="fas fa-note-sticky"></i></button>` : '';
    const boton = (icono, texto, attrs = '', clase = '') => `<button type="button" class="aq-icono ${clase}" title="${esc(texto)}" aria-label="${esc(texto)}" ${attrs}><i class="fas ${icono}"></i></button>`;
    const kpis = lista => lista.map(k => `<div class="aq-kpi t-${k.color}"><span class="redondo"><i class="fas ${k.icono}"></i></span><div><div class="numero">${k.valor}</div><div class="etiqueta">${esc(k.texto)}</div></div></div>`).join('');
    const vacio = (texto, icono = 'fa-inbox') => `<div class="aq-vacio"><i class="fas ${icono}"></i>${esc(texto)}</div>`;

    const CAMPOS = { status: 'Estado', payment_status: 'Estado de pago', quantity: 'Cantidad', amount_paid: 'Pagado', is_active: 'Habilitado', cost: 'Costo', factor: 'Equivalencia',
        supplier_id: 'Proveedor', payment_terms: 'Condiciones', payment_method: 'Método de pago', payment_deadline: 'Límite de pago', expected_date: 'Entrega esperada', advance_amount: 'Anticipo', shipping_cost: 'Flete', total: 'Total', subtotal: 'Subtotal', tax_amount: 'IVA', notes: 'Notas' };
    function historial(lista) {
        if (!lista || !lista.length) return '<p class="chico mb-0">Sin movimientos registrados.</p>';
        const QUE = { CREATE: 'Alta', INSERT: 'Alta', UPDATE: 'Cambio', DELETE: 'Baja' };
        return `<ul class="list-unstyled mb-0">${lista.map(h => `<li class="border-bottom py-2">
            <div class="fw-semibold" style="white-space:pre-line">${esc(h.notes || QUE[h.action] || h.action)}</div>
            ${h.field ? `<div class="chico">${esc(CAMPOS[h.field] || h.field)}: ${esc(h.old ?? '—')} → <strong>${esc(h.new ?? '—')}</strong></div>` : ''}
            <div class="chico">${esc(h.user || 'Sistema')} · ${fecha(h.date, true)}</div></li>`).join('')}</ul>`;
    }

    // ── Listado con pestañas, filtros y páginas ─────────────────
    // Los filtros son los campos con [data-filtro] dentro de `raiz`.
    class Lista {
        constructor({ raiz, url, pestana, pintar, alCargar, exportar }) {
            // Los avisos y contadores enlazan con filtros ya puestos: ?q=SC-000123&tab=cancelada
            const inicial = new URLSearchParams(location.search);
            raiz.querySelectorAll('[data-filtro]').forEach(c => { const v = inicial.get(c.dataset.filtro); if (v) c.value = v; });
            if (raiz.querySelector(`.aq-pestanas button[data-tab="${CSS.escape(inicial.get('tab') || '')}"]`)) pestana = inicial.get('tab');
            Object.assign(this, { raiz, url, pintar, alCargar, pestana, pagina: 1, vuelta: 0 });
            const recargar = espera(() => this.ir(1), 300);
            raiz.querySelectorAll('[data-filtro]').forEach(c => {
                c.addEventListener(c.tagName === 'INPUT' && c.type !== 'date' ? 'input' : 'change', recargar);
            });
            raiz.querySelectorAll('.aq-pestanas button').forEach(b => {
                b.classList.toggle('activa', b.dataset.tab === pestana);
                b.addEventListener('click', () => { this.cambiar(b.dataset.tab); });
            });
            raiz.querySelector('[data-paginas]').addEventListener('click', e => { const b = e.target.closest('[data-pag]'); if (b) this.ir(Number(b.dataset.pag)); });
            if (exportar) raiz.querySelector('[data-exportar]').addEventListener('click', () => { location.href = `${exportar}?${consulta(this.filtros())}`; });
        }
        cambiar(tab) {
            this.pestana = tab;
            this.raiz.querySelectorAll('.aq-pestanas button').forEach(b => b.classList.toggle('activa', b.dataset.tab === tab));
            return this.ir(1);
        }
        filtros() {
            const f = { tab: this.pestana };
            this.raiz.querySelectorAll('[data-filtro]').forEach(c => { if (c.value.trim()) f[c.dataset.filtro] = c.value.trim(); });
            return f;
        }
        ir(p) { this.pagina = p; return this.cargar(); }
        async cargar() {
            const vuelta = ++this.vuelta;       // si el usuario sigue escribiendo, solo vale la última respuesta
            const caja = this.raiz.querySelector('[data-lista]');
            caja.classList.add('aq-cargando');
            try {
                const d = await get(this.url, { ...this.filtros(), page: this.pagina });
                if (vuelta !== this.vuelta) return;
                if (!d.items.length && this.pagina > 1) return this.ir(Math.max(1, d.pagination.pages));
                this.datos = d;
                caja.innerHTML = this.pintar(d);
                this.raiz.querySelectorAll('.aq-pestanas button').forEach(b => { const n = b.querySelector('.n'); if (n && d.tabs) n.textContent = d.tabs[b.dataset.tab] ?? 0; });
                this.raiz.querySelector('[data-paginas]').innerHTML = paginas(d.pagination);
                if (this.alCargar) this.alCargar(d);
            } catch (e) {
                if (vuelta === this.vuelta) caja.innerHTML = vacio(e.message, 'fa-triangle-exclamation');
            } finally { if (vuelta === this.vuelta) caja.classList.remove('aq-cargando'); }
        }
    }
    function paginas(p) {
        if (!p || !p.total) return '';
        const desde = (p.page - 1) * p.per_page + 1, hasta = Math.min(p.total, p.page * p.per_page);
        const nums = []; for (let i = Math.max(1, p.page - 2); i <= Math.min(p.pages, p.page + 2); i++) nums.push(i);
        return `<div class="aq-paginas"><span>${desde}–${hasta} de ${num(p.total, 0)}</span>${p.pages > 1 ? `<span class="botones">
            <button data-pag="${p.page - 1}" ${p.page <= 1 ? 'disabled' : ''} aria-label="Anterior"><i class="fas fa-chevron-left"></i></button>
            ${nums.map(i => `<button data-pag="${i}" class="${i === p.page ? 'actual' : ''}">${i}</button>`).join('')}
            <button data-pag="${p.page + 1}" ${p.page >= p.pages ? 'disabled' : ''} aria-label="Siguiente"><i class="fas fa-chevron-right"></i></button></span>` : ''}</div>`;
    }

    // ── Buscador con lista ──────────────────────────────────────
    // `buscar(texto)` devuelve filas; `pintar(fila)` HTML ya escapado; `elegir(fila)` al seleccionar.
    // El valor solo vale si se eligió de la lista: escribir de nuevo limpia la selección.
    function combo(input, { buscar, pintar, elegir, limpiar, minimo = 0 }) {
        const caja = input.parentElement; caja.style.position = 'relative';
        let lista = null, filas = [], sobre = -1, vuelta = 0;
        input.autocomplete = 'off'; input.setAttribute('role', 'combobox');
        const cerrar = () => { if (lista) { lista.remove(); lista = null; } sobre = -1; };
        const marcar = i => { sobre = i; lista.querySelectorAll('button').forEach((b, k) => { b.classList.toggle('sobre', k === i); if (k === i) b.scrollIntoView({ block: 'nearest' }); }); };
        const tomar = i => { const f = filas[i]; cerrar(); if (f) elegir(f, input); };
        const abrir = async () => {
            const mia = ++vuelta, texto = input.value.trim();
            if (texto.length < minimo) return cerrar();
            let r; try { r = await buscar(texto); } catch (e) { r = []; aviso(e.message, 'error'); }
            if (mia !== vuelta || document.activeElement !== input) return;
            filas = r || [];
            if (!lista) { lista = document.createElement('div'); lista.className = 'aq-lista-combo'; caja.append(lista); lista.addEventListener('mousedown', e => { e.preventDefault(); const b = e.target.closest('button'); if (b) tomar(Number(b.dataset.i)); }); }
            lista.innerHTML = filas.length ? filas.map((f, i) => `<button type="button" tabindex="-1" data-i="${i}">${pintar(f)}</button>`).join('') : '<div class="vacia">Sin resultados</div>';
            sobre = -1;
        };
        const lento = espera(abrir, 250);
        input.addEventListener('input', () => { if (limpiar) limpiar(); lento(); });
        input.addEventListener('focus', abrir);
        input.addEventListener('blur', () => { vuelta++; cerrar(); });
        input.addEventListener('keydown', e => {
            if (!lista) return;
            if (e.key === 'ArrowDown') { e.preventDefault(); marcar(Math.min(filas.length - 1, sobre + 1)); }
            else if (e.key === 'ArrowUp') { e.preventDefault(); marcar(Math.max(0, sobre - 1)); }
            else if (e.key === 'Enter') { e.preventDefault(); tomar(sobre < 0 ? 0 : sobre); }
            else if (e.key === 'Escape') { e.stopPropagation(); cerrar(); }
        });
        return { cerrar };
    }
    const comboFP = (input, elegir, limpiar) => combo(input, {
        buscar: async q => (await get('/api/fp/buscar', { q })).items, limpiar, elegir,
        pintar: f => `<strong>${esc(f.fp)}</strong> ${esc(f.project || '')}<div class="chico">${esc([f.client, f.seller].filter(Boolean).join(' · '))}</div>`
    });

    // ── Notas flotantes (FP y observaciones) ────────────────────
    const memoria = {};
    let flotante = null, dueno = null, fijada = false;
    function cerrarNota() { if (flotante) flotante.remove(); if (dueno) dueno.classList.remove('fija'); flotante = dueno = null; fijada = false; }
    const filasFP = c => `<dl><dt>Cliente</dt><dd>${esc(c.client || '—')}</dd><dt>Proyecto</dt><dd>${esc(c.project || '—')}</dd><dt>Vendedor</dt><dd>${esc(c.seller || '—')}</dd><dt>Líder</dt><dd>${esc(c.leader || '—')}</dd></dl>`;
    function acomodar() {
        if (!flotante || !dueno) return;
        const r = dueno.getBoundingClientRect(), n = flotante.getBoundingClientRect();
        let x = Math.min(Math.max(8, r.left), innerWidth - n.width - 8), y = r.bottom + 6;
        if (y + n.height > innerHeight - 8) y = Math.max(8, r.top - n.height - 6);
        flotante.style.left = `${x}px`; flotante.style.top = `${y}px`;
    }
    async function abrirNota(chip, fijar) {
        if (dueno === chip && flotante) { if (fijar) { fijada = true; flotante.classList.add('fija'); chip.classList.add('fija'); } return; }
        cerrarNota();
        dueno = chip; fijada = fijar;
        flotante = document.createElement('div');
        flotante.className = 'aq-nota' + (fijar ? ' fija' : ''); flotante.setAttribute('role', 'tooltip');
        if (fijar) chip.classList.add('fija');
        const esFP = chip.dataset.fpChip !== undefined, codigo = chip.dataset.fpChip;
        const titulo = esFP ? `FP ${codigo}` : (chip.dataset.notaTitulo || 'Notas');
        flotante.innerHTML = `<div class="cabeza"><span>${esc(titulo)}</span><i class="fas fa-thumbtack"></i></div><div class="cuerpo"></div>`;
        const cuerpo = flotante.querySelector('.cuerpo');
        document.body.append(flotante);
        if (!esFP) cuerpo.textContent = chip.dataset.nota;
        else {
            let c = chip.dataset.fpInfo ? JSON.parse(chip.dataset.fpInfo) : memoria[codigo];
            if (!c) {
                cuerpo.textContent = 'Buscando…'; acomodar();
                try { c = memoria[codigo] = (await get(`/api/fp/${encodeURIComponent(codigo)}`)).fp || { fp: codigo }; } catch (e) { cuerpo.textContent = e.message; }
            }
            if (c && dueno === chip) cuerpo.innerHTML = filasFP(c);
        }
        acomodar();
    }
    const CHIP = '[data-fp-chip],[data-nota]';
    document.addEventListener('pointerover', e => { if (e.pointerType !== 'mouse' || fijada) return; const c = e.target.closest(CHIP); if (c) abrirNota(c, false); });
    document.addEventListener('pointerout', e => { if (fijada || !dueno) return; const c = e.target.closest(CHIP); if (c === dueno && !dueno.contains(e.relatedTarget)) cerrarNota(); });
    document.addEventListener('click', e => {
        const c = e.target.closest(CHIP);
        if (c) { e.preventDefault(); e.stopPropagation(); if (fijada && dueno === c) cerrarNota(); else abrirNota(c, true); return; }
        if (flotante && !flotante.contains(e.target)) cerrarNota();
    }, true);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && flotante) { e.stopPropagation(); cerrarNota(); } }, true);
    document.addEventListener('focusin', e => { const c = e.target.closest(CHIP); if (c && !fijada && c.matches(':focus-visible')) abrirNota(c, false); });
    addEventListener('scroll', () => { if (!flotante) return; if (!fijada) return cerrarNota(); const r = dueno.getBoundingClientRect(); if (!dueno.isConnected || r.bottom < 0 || r.top > innerHeight) cerrarNota(); else acomodar(); }, true);
    addEventListener('resize', cerrarNota);

    return { esc, num, pesos, costo, cant, fecha, hoy, redondear, espera, get, enviar, consulta, ocupado, aviso, ventana, confirmar, pedirMotivo, pill, fp, fps, nota, boton, kpis, vacio, historial, Lista, combo, comboFP };
})();

/* ── Menú lateral y panel de notificaciones ─────────────────────── */
document.addEventListener('DOMContentLoaded', function () {
    'use strict';
    const { esc } = AD;
    const lateral = document.getElementById('sidebar'), contenido = document.getElementById('mainContent'), abrir = document.getElementById('toggleSidebar');
    if (lateral && contenido && abrir) {
        const chica = matchMedia('(max-width: 1023.98px)');
        let extendido = localStorage.getItem('sidebar_expanded') !== 'false';
        const aplicar = () => {
            lateral.classList.toggle('expanded', extendido); contenido.classList.toggle('shrunk', extendido);
            if (!chica.matches) lateral.classList.remove('abierto');
            abrir.setAttribute('aria-expanded', chica.matches ? lateral.classList.contains('abierto') : extendido);
        };
        const cerrar = () => { lateral.classList.remove('abierto'); aplicar(); };
        abrir.addEventListener('click', () => {
            if (chica.matches) lateral.classList.toggle('abierto');
            else { extendido = !extendido; localStorage.setItem('sidebar_expanded', extendido); }
            aplicar();
        });
        document.getElementById('sidebarOverlay').addEventListener('click', cerrar);
        document.addEventListener('keydown', e => { if (e.key === 'Escape' && lateral.classList.contains('abierto')) cerrar(); });
        chica.addEventListener('change', aplicar);
        aplicar();
        const activo = lateral.querySelector('.nav-link.active'); if (activo) activo.scrollIntoView({ block: 'nearest' });
    }

    document.querySelectorAll('.alert.flash').forEach(a => setTimeout(() => { if (a.isConnected) bootstrap.Alert.getOrCreateInstance(a).close(); }, Number(a.dataset.timeout) || 5000));

    const panel = document.getElementById('panelAvisos');
    if (!panel) return;
    const punto = document.getElementById('avisosPunto'), caja = panel.querySelector('[data-avisos]');
    const contar = n => { punto.textContent = n > 99 ? '99+' : n; punto.hidden = !n; panel.querySelector('[data-leer-todas]').disabled = !n; };
    const ICONO = { warning: 'fa-triangle-exclamation', danger: 'fa-circle-xmark', success: 'fa-circle-check', info: 'fa-bell' };
    let avisos = [];
    const pintar = d => {
        avisos = d.items; contar(d.unread);
        caja.innerHTML = avisos.length ? avisos.map((a, i) => `<div class="aviso ${a.read ? '' : 'nuevo'}" data-i="${i}">
            <span class="icono ${esc(a.severity)}"><i class="fas ${ICONO[a.severity] || 'fa-bell'}"></i></span>
            <div class="flex-grow-1" style="min-width:0"><div class="titulo-aviso">${esc(a.title)}</div><div class="texto-aviso">${esc(a.message)}</div>
            <div class="pie-aviso">${AD.fecha(a.date, true)}${a.author ? ' · ' + esc(a.author) : ''}</div>
            ${a.result ? `<div class="mt-1">${AD.pill(a.result === 'aceptada' ? 'entregada' : 'vencido', a.result === 'aceptada' ? 'Aceptada' : a.result === 'rechazada' ? 'Rechazada' : a.result)}</div>` : ''}
            <div class="d-flex flex-wrap gap-2 mt-2">
                ${a.needs_decision ? '<button class="btn btn-sm btn-success" data-decision="aceptar">Aceptar</button><button class="btn btn-sm btn-outline-danger" data-decision="rechazar">Rechazar</button>' : ''}
                ${a.url ? '<button class="btn btn-sm btn-light border" data-ver>Ver</button>' : ''}
                ${a.read ? '' : '<button class="btn btn-sm btn-link text-decoration-none" data-leida>Marcar como leída</button>'}</div></div></div>`).join('')
            : AD.vacio('No tienes notificaciones.', 'fa-bell-slash');
    };
    const cargar = () => AD.get('/api/notificaciones').then(pintar).catch(e => { caja.innerHTML = AD.vacio(e.message, 'fa-triangle-exclamation'); });
    panel.addEventListener('show.bs.offcanvas', cargar);
    panel.querySelector('[data-leer-todas]').addEventListener('click', e => AD.ocupado(e.currentTarget, async () => { await AD.enviar('/api/notificaciones/leer', {}); await cargar(); }));
    caja.addEventListener('click', e => {
        const fila = e.target.closest('.aviso'), b = e.target.closest('button'); if (!fila || !b) return;
        const a = avisos[Number(fila.dataset.i)];
        AD.ocupado(b, async () => {
            if (b.dataset.decision) {
                const d = await AD.enviar(`/api/notificaciones/${a.id}/resolver`, { decision: b.dataset.decision });
                AD.aviso(d.message || 'Listo'); await cargar();
            } else {
                if (!a.read) await AD.enviar('/api/notificaciones/leer', { id: a.id });
                if (b.dataset.ver !== undefined) location.href = a.url; else await cargar();
            }
        });
    });
    // El contador se refresca solo con la pestaña visible.
    setInterval(() => { if (!document.hidden) AD.get('/api/notificaciones/contador').then(d => contar(d.unread)).catch(() => {}); }, 60000);
});
