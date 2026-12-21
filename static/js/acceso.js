// Entrada y registro.
(() => {
    const $ = id => document.getElementById(id);

    document.querySelectorAll('[data-ver]').forEach(b => b.addEventListener('click', () => {
        const campo = $(b.dataset.ver), ver = campo.type === 'password';
        campo.type = ver ? 'text' : 'password';
        b.textContent = ver ? 'Ocultar' : 'Mostrar';
        b.setAttribute('aria-label', `${b.textContent} contraseña`);
    }));

    // Un solo envío. Al volver con el botón Atrás la página puede venir de la memoria.
    const boton = document.querySelector('[data-espera]'), texto = boton.textContent;
    boton.form.addEventListener('submit', () => { boton.disabled = true; boton.textContent = boton.dataset.espera; });
    window.addEventListener('pageshow', () => { boton.disabled = false; boton.textContent = texto; });

    if (!$('registro')) return;

    // ── Perfil según el código ──
    const codigo = $('codigo'), nota = $('perfil'), inicial = nota.textContent;
    const mostrarPerfil = () => {
        const perfil = window.PERFILES[codigo.value.trim().slice(0, 3).toUpperCase()];
        nota.textContent = perfil ? '' : inicial;
        if (perfil) nota.append(Object.assign(document.createElement('b'), { textContent: perfil[0] + '. ' }), perfil[1]);
    };
    codigo.addEventListener('input', mostrarPerfil);
    mostrarPerfil();

    // ── Lista de empleados ──
    const campo = $('empleado'), lista = $('empleados'), id = $('empleadoId');
    const plano = t => t.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    let empleados = [], visibles = [], activa = -1;

    const validar = () => campo.setCustomValidity(!campo.value || id.value ? '' : 'Elige tu nombre de la lista.');
    const cerrar = () => { lista.hidden = true; campo.setAttribute('aria-expanded', 'false'); campo.removeAttribute('aria-activedescendant'); };
    const marcar = i => {
        activa = i;
        [...lista.children].forEach((li, n) => li.classList.toggle('activa', n === i));
        const li = lista.children[i];
        if (li) { li.scrollIntoView({ block: 'nearest' }); campo.setAttribute('aria-activedescendant', li.id); }
    };
    const elegir = e => {
        if (!e || e.linked) return;
        id.value = e.id; campo.value = e.nombre;
        validar(); cerrar();
    };
    const abrir = () => {
        const q = plano(campo.value.trim());
        visibles = empleados.filter(e => plano(e.nombre).includes(q)).slice(0, 60);
        lista.replaceChildren(...visibles.map((e, i) => {
            const li = Object.assign(document.createElement('li'), { id: `empleado-${i}`, textContent: e.nombre });
            li.setAttribute('role', 'option');
            if (e.linked) {
                li.setAttribute('aria-disabled', 'true');
                li.append(Object.assign(document.createElement('small'), { textContent: 'Ya tiene cuenta' }));
            }
            li.addEventListener('mousedown', ev => { ev.preventDefault(); elegir(e); });
            return li;
        }));
        if (!visibles.length) {
            const li = Object.assign(document.createElement('li'), { textContent: 'No hay nadie con ese nombre' });
            li.setAttribute('aria-disabled', 'true');
            lista.append(li);
        }
        lista.hidden = false;
        campo.setAttribute('aria-expanded', 'true');
        marcar(visibles.findIndex(e => !e.linked));
    };

    campo.addEventListener('input', () => { id.value = ''; validar(); abrir(); });
    campo.addEventListener('focus', () => { if (empleados.length && !id.value) abrir(); });
    campo.addEventListener('blur', cerrar);
    campo.addEventListener('keydown', ev => {
        if (ev.key === 'Escape') return cerrar();
        if (lista.hidden) return;
        if (ev.key === 'Enter') { ev.preventDefault(); elegir(visibles[activa]); }
        const paso = { ArrowDown: 1, ArrowUp: -1 }[ev.key];
        if (!paso) return;
        ev.preventDefault();
        let i = activa;
        do { i += paso; } while (visibles[i] && visibles[i].linked);
        if (visibles[i]) marcar(i);
    });

    fetch('/api/employees').then(r => r.json()).then(r => {
        if (!r.success || !r.employees.length) throw new Error('sin empleados');
        empleados = r.employees;
        const previo = empleados.find(e => String(e.id) === id.value);
        if (previo) campo.value = previo.nombre; else id.value = '';
        if (document.activeElement === campo && !id.value) abrir();
    }).catch(() => { $('empleadoError').hidden = false; });
})();
