(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const S = {
    divisa: 'ARS', fecha: hoy(), informe: null, resumen: null, rezagadas: [], locales: [],
    filas: [], porKey: {}, vis: [], sel: null, edit: null, marcadas: new Set(), pendientes: new Set(),
    fLocal: '', q: '', soloCorr: false, verVacios: false,
    panel: { on: false, alcance: 'caja', ctxKey: '', cache: {}, imgs: [] }, visor: { i: 0, zoom: 1, giro: 0 },
  };

  function hoy() {
    const d = new Date();
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
  }
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmt = (n) => (n == null || n === '' ? '' : Number(n).toLocaleString('es-AR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
  const fmtF = (iso) => (iso ? iso.slice(8, 10) + '/' + iso.slice(5, 7) + '/' + iso.slice(0, 4) : '');
  const usd = () => S.divisa === 'USD';
  const bloqueado = () => !!S.informe && S.informe.estado === 'enviado';

  function parseMonto(txt) {
    let t = String(txt == null ? '' : txt).trim().replace(/\$|\s|USD|U\$S/gi, '');
    if (t === '') return null;
    if (t.indexOf(',') >= 0) t = t.replace(/\./g, '').replace(',', '.');
    else if (/^-?\d{1,3}(\.\d{3})+$/.test(t)) t = t.replace(/\./g, '');
    const n = Number(t);
    return isFinite(n) ? Math.round(n * 100) / 100 : NaN;
  }

  let toastT = null;
  function toast(msg, err) {
    const t = $('apefToast');
    t.textContent = msg;
    t.className = err ? 'err' : '';
    t.style.display = 'block';
    clearTimeout(toastT);
    toastT = setTimeout(() => { t.style.display = 'none'; }, err ? 5000 : 2200);
  }

  async function api(ruta, cuerpo) {
    const op = cuerpo
      ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ divisa: S.divisa, fecha: S.fecha }, cuerpo)) }
      : {};
    let r, j;
    try {
      r = await fetch('/api/apertura-ef/' + ruta, op);
      j = await r.json();
    } catch (e) {
      throw new Error('No se pudo conectar con el servidor');
    }
    if (!r.ok || !j.success) throw new Error(j.msg || 'Error');
    return j;
  }
  const qs = () => 'divisa=' + S.divisa + '&fecha=' + S.fecha;

  // ------------------------------------------------------------------ columnas
  function cols() {
    const c = [
      { k: 'fecha', t: 'Fecha caja', tipo: 'fecha' },
      { k: 'local', t: 'Local', tipo: 'local' },
      { k: 'caja', t: 'Caja', soloManual: true },
      { k: 'turno', t: 'Turno', soloManual: true },
      { k: 'nro_remesa', t: 'N° remesa' },
      { k: 'precinto', t: 'Precinto' },
      { k: 'monto', t: usd() ? 'Monto USD' : 'Monto', tipo: 'num' },
    ];
    if (usd()) c.push({ k: 'conversion', t: 'Equiv. pesos', tipo: 'num' });
    c.push({ k: 'queda', t: 'Queda en el local', tipo: 'bool' }, { k: 'observacion', t: 'Observación' });
    return c;
  }
  const editable = (f, c) => !bloqueado() && !(c.soloManual && !f.manual);

  // ------------------------------------------------------------------ carga
  async function cargar(silencioso) {
    try {
      const j = await api('datos?' + qs());
      S.marcadas.clear();
      aplicar(j);
      if (!silencioso) toast('Informe actualizado');
    } catch (e) { toast(e.message, true); }
  }

  function aplicar(j) {
    S.informe = j.informe; S.resumen = j.resumen || { dias: [], datos: {}, segmentos: [] };
    S.rezagadas = j.rezagadas || []; S.locales = j.locales || [];
    let completo = false;
    if (j.filas) {
      S.filas = j.filas; completo = true;
    } else {
      (j.filas_cambiadas || []).forEach((f) => {
        const i = S.filas.findIndex((x) => x.key === f.key);
        if (i >= 0) S.filas[i] = f; else { S.filas.push(f); completo = true; }
      });
      if ((j.keys_fuera || []).length) {
        S.filas = S.filas.filter((f) => j.keys_fuera.indexOf(f.key) < 0);
        completo = true;
      }
    }
    S.porKey = {};
    S.filas.forEach((f) => { S.porKey[f.key] = f; });
    pintarCabecera(); pintarResumen(); pintarRezagadas();
    if (completo) pintarGrilla(); else (j.filas_cambiadas || []).forEach((f) => repintarFila(f.key));
    if (S.panel.on) pintarPanel();
  }

  function pintarCabecera() {
    const inf = S.informe, est = inf.estado;
    const e = $('apefEstado');
    e.className = 'apef-estado ' + est;
    e.textContent = est === 'enviado' ? 'Enviado ' + (inf.enviado_en || '') + (inf.enviado_por ? ' · ' + inf.enviado_por : '')
      : (est === 'abierto' ? 'Borrador' : 'Sin empezar');
    $('apefFecha').value = S.fecha;
    $('apefDesde').value = inf.desde; $('apefHasta').value = inf.hasta;
    const b = bloqueado();
    ['apefDesde', 'apefHasta', 'apefPeriodo', 'apefAgregar'].forEach((id) => { $(id).disabled = b; });
    $('apefEnviar').style.display = b ? 'none' : '';
    $('apefReabrir').style.display = b ? '' : 'none';
    $('apefTituloResumen').textContent = '00 - Saldos EFT' + (usd() ? ' Dólares' : '') + ' · sello ' + fmtF(S.fecha);
    document.querySelectorAll('.soloUsd').forEach((x) => { x.style.display = usd() ? '' : 'none'; });
    $('nvMontoLbl').textContent = usd() ? 'Monto USD' : 'Monto';

    let h = '';
    if (b) h += '<div class="apef-aviso">Este informe ya se envió y quedó congelado: no cambia aunque cambie BOX. Para corregirlo hay que reabrirlo.</div>';
    else if (inf.anterior) h += '<div class="apef-aviso">El saldo anterior viene del informe enviado el <b>' + fmtF(inf.anterior.fecha) + '</b>' +
      (inf.anterior.enviado_por ? ' por ' + esc(inf.anterior.enviado_por) : '') + '. Se puede pisar a mano haciendo clic en la celda.</div>';
    else h += '<div class="apef-aviso alerta">No hay un informe anterior enviado: cargá el <b>saldo anterior</b> de cada local a mano (clic en la celda). Desde el próximo informe se arrastra solo.</div>';
    if (inf.sin_enviar && inf.sin_enviar.length) {
      h += '<div class="apef-aviso alerta">Hay informes anteriores sin enviar: ' +
        inf.sin_enviar.map((f) => '<a data-ir="' + f + '">' + fmtF(f) + '</a>').join(', ') + '. Mientras no se envíen, no se arrastra su saldo.</div>';
    }
    $('apefAvisos').innerHTML = h;
  }

  // ------------------------------------------------------------------ resumen
  function columnasResumen() {
    const dias = S.resumen.dias;
    const c = [{ t: 'Saldo Anterior', v: (d) => d.saldo_anterior, sa: true }];
    dias.forEach((k) => c.push({ t: fmtF(k), v: (d) => d.efectivo[k] || 0 }));
    if (dias.length > 1) c.push({ t: 'Total FDS', v: (d) => d.total });
    c.push({ t: 'Ap Proyectada', v: (d) => d.ap_proyectada });
    if (usd()) c.push({ t: 'Tipo de Cambio', v: (d) => d.conversion });
    c.push({ t: 'Saldo a retirar', v: (d) => d.saldo_a_retirar });
    return c;
  }
  const localesDe = (seg) => seg.locales.filter((l) => S.verVacios || !S.resumen.datos[l].vacio);

  function pintarResumen() {
    const R = S.resumen, C = columnasResumen();
    let h = '';
    R.segmentos.forEach((seg, n) => {
      const ls = localesDe(seg);
      if (!ls.length) return;
      if (n) h += '<tr class="segsep"><td colspan="' + (C.length + 1) + '"></td></tr>';
      h += '<tr><th>Locales</th>' + C.map((c) => '<th class="num">' + c.t + '</th>').join('') + '</tr>';
      const tot = C.map(() => 0);
      ls.forEach((l) => {
        const d = R.datos[l];
        h += '<tr class="' + (S.fLocal === l ? 'filtrado' : '') + '"><td class="loc" data-l="' + esc(l) + '" title="Ver las remesas de este local">' + esc(l) + '</td>';
        C.forEach((c, i) => {
          const v = c.v(d); tot[i] += v;
          let cls = 'num' + (v ? '' : ' cero'), extra = '';
          if (c.sa) {
            cls += ' sa' + (d.manual != null ? ' manual' : '');
            const partes = [];
            if (d.manual != null) partes.push('Cargado a mano (arrastre: ' + fmt(d.arrastre) + ')');
            if (d.ajuste) partes.push('Incluye ' + fmt(d.ajuste) + ' de cambios posteriores al envío');
            extra = ' data-l="' + esc(l) + '" title="' + esc(partes.join(' · ') || 'Clic para cargarlo a mano') + '"';
          }
          h += '<td class="' + cls + '"' + extra + '>' + fmt(v) + '</td>';
        });
        h += '</tr>';
      });
      h += '<tr class="tot"><td>Total</td>' + tot.map((v) => '<td class="num">' + fmt(v) + '</td>').join('') + '</tr>';
    });
    $('apefResumen').innerHTML = h || '<tr><td class="apef-vacio">No hay locales con movimiento en este período.</td></tr>';
  }

  function editarSaldo(td) {
    if (bloqueado() || td.querySelector('input')) return;
    const local = td.dataset.l, d = S.resumen.datos[local];
    const inp = document.createElement('input');
    inp.className = 'editor'; inp.style.textAlign = 'right';
    inp.value = d.manual != null ? String(d.manual).replace('.', ',') : '';
    inp.placeholder = fmt(d.arrastre) + ' (arrastre)';
    td.textContent = ''; td.appendChild(inp); inp.focus(); inp.select();
    let listo = false;
    const fin = async (guardar) => {
      if (listo) return; listo = true;
      if (!guardar) return pintarResumen();
      const n = parseMonto(inp.value);
      if (n !== null && isNaN(n)) { toast('El saldo anterior tiene que ser un número', true); return pintarResumen(); }
      if (n === d.manual || (n === null && d.manual == null)) return pintarResumen();
      try { aplicar(await api('saldo', { local: local, valor: n === null ? '' : n })); } catch (e) { toast(e.message, true); pintarResumen(); }
    };
    inp.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') fin(true); else if (ev.key === 'Escape') fin(false); ev.stopPropagation(); });
    inp.addEventListener('blur', () => fin(true));
  }

  function pintarRezagadas() {
    const R = S.rezagadas;
    $('apefRezBloque').style.display = R.length ? '' : 'none';
    if (!R.length) return;
    let h = '<tr><th class="cen">Sumar</th><th>Local</th><th>Fecha caja</th><th>N° remesa</th><th>Qué pasó</th><th class="num">Enviado</th><th class="num">Ahora</th><th class="num">Diferencia</th></tr>';
    R.forEach((r) => {
      h += '<tr><td class="cen"><input type="checkbox" data-rz="' + esc(r.key) + '"' + (r.incluida ? ' checked' : '') + (bloqueado() ? ' disabled' : '') + '></td>' +
        '<td>' + esc(r.local) + '</td><td>' + fmtF(r.fecha) + '</td><td>' + esc(r.nro_remesa) + '</td><td>' + esc(r.motivo) + '</td>' +
        '<td class="num">' + fmt(r.antes) + '</td><td class="num">' + fmt(r.ahora) + '</td><td class="num"><b>' + fmt(r.diferencia) + '</b></td></tr>';
    });
    $('apefRez').innerHTML = h;
  }

  // ------------------------------------------------------------------ grilla
  function visibles() {
    const q = S.q.trim().toLowerCase();
    return S.filas.filter((f) => {
      if (S.fLocal && f.local !== S.fLocal) return false;
      if (S.soloCorr && !(f.manual || f.excluida || Object.keys(f.orig).length || f.queda_manual || f.observacion)) return false;
      if (q) {
        const texto = [f.local, f.caja, f.turno, f.nro_remesa, f.precinto, f.observacion, fmt(f.monto), String(f.monto), fmtF(f.fecha)].join(' ').toLowerCase();
        if (texto.indexOf(q) < 0) return false;
      }
      return true;
    });
  }

  function celda(f, c) {
    let cls = (c.tipo === 'num' ? 'num' : (c.tipo === 'bool' ? 'cen' : '')) + (editable(f, c) ? ' ed' : '');
    if (c.k === 'monto') cls += ' monto';
    let v = f[c.k], title = '';
    if (c.k in f.orig) { cls += ' corr'; title = 'En BOX: ' + (c.tipo === 'num' ? fmt(f.orig[c.k]) : (c.tipo === 'fecha' ? fmtF(f.orig[c.k]) : f.orig[c.k])); }
    if (c.k === 'queda' && f.queda_manual) cls += ' corr';
    if (S.sel && S.sel.key === f.key && S.sel.col === c.k) cls += ' sel';
    let txt;
    if (c.tipo === 'num') txt = fmt(v);
    else if (c.tipo === 'fecha') txt = fmtF(v);
    else if (c.tipo === 'bool') txt = '<input type="checkbox" tabindex="-1"' + (v ? ' checked' : '') + (bloqueado() ? ' disabled' : '') + '>';
    else txt = esc(v);
    if (c.k === 'local') txt += (f.manual ? '<span class="apef-tag">a mano</span>' : '') + (f.anticipo ? '<span class="apef-tag ant">anticipo</span>' : '');
    if (c.k === 'monto') title = (title ? title + ' · ' : '') + 'Clic: ver imágenes · doble clic o Enter: editar';
    return '<td class="' + cls + '" data-c="' + c.k + '"' + (title ? ' title="' + esc(title) + '"' : '') + '>' + txt + '</td>';
  }

  function htmlFila(f) {
    const corregida = Object.keys(f.orig).length || f.excluida || f.observacion;
    const cls = (f.excluida ? 'excl ' : '') + (f.manual ? 'manual ' : '') + (S.panel.on && S.sel && S.sel.key === f.key ? 'enpanel' : '');
    return '<tr data-k="' + f.key + '" class="' + cls + '">' +
      '<td class="cen"><input type="checkbox" class="marca" tabindex="-1"' + (S.marcadas.has(f.key) ? ' checked' : '') + (bloqueado() ? ' disabled' : '') + '></td>' +
      cols().map((c) => celda(f, c)).join('') +
      '<td class="acc">' +
      '<button data-a="img" title="Imágenes"><i class="fas fa-image"></i></button>' +
      (f.fila_id ? '<button data-a="hist" title="Historial de cambios"><i class="fas fa-clock-rotate-left"></i></button>' : '') +
      (!bloqueado() && !f.manual && corregida ? '<button data-a="revertir" title="Volver a los valores de BOX"><i class="fas fa-rotate-left"></i></button>' : '') +
      (!bloqueado() ? '<button data-a="' + (f.excluida ? 'incluir' : 'excluir') + '" title="' + (f.excluida ? 'Volver a incluir' : 'Excluir del informe') + '"><i class="fas ' + (f.excluida ? 'fa-eye' : 'fa-ban') + '"></i></button>' : '') +
      '</td></tr>';
  }

  function pintarGrilla() {
    const vis = visibles();
    S.vis = vis.map((f) => f.key);
    const sel = $('apefFLocal'), locs = Array.from(new Set(S.filas.map((f) => f.local))).sort((a, b) => a.localeCompare(b));
    sel.innerHTML = '<option value="">Todos los locales</option>' + locs.map((l) => '<option' + (l === S.fLocal ? ' selected' : '') + '>' + esc(l) + '</option>').join('');
    if (S.fLocal && locs.indexOf(S.fLocal) < 0) sel.insertAdjacentHTML('beforeend', '<option selected>' + esc(S.fLocal) + '</option>');
    let h = '<thead><tr><th class="cen"><input type="checkbox" id="apefTodas"' + (bloqueado() ? ' disabled' : '') + '></th>' +
      cols().map((c) => '<th class="' + (c.tipo === 'num' ? 'num' : (c.tipo === 'bool' ? 'cen' : '')) + '">' + c.t + '</th>').join('') + '<th></th></tr></thead><tbody>';
    h += vis.map(htmlFila).join('');
    if (!vis.length) h += '<tr><td class="apef-vacio" colspan="' + (cols().length + 2) + '">' + (S.filas.length ? 'Ninguna remesa coincide con el filtro.' : 'No hay remesas cargadas en BOX para este período.') + '</td></tr>';
    $('apefGrilla').innerHTML = h + '</tbody>';
    let total = 0;
    vis.forEach((f) => { if (!f.excluida) total += f.monto; });
    $('apefCuenta').textContent = vis.length + ' remesas · ' + fmt(total);
    if (S.sel && S.vis.indexOf(S.sel.key) < 0) S.sel = null;
    pintarMasivo();
  }

  const trDe = (key) => $('apefGrilla').querySelector('tr[data-k="' + key + '"]');
  const tdDe = (key, col) => { const tr = trDe(key); return tr ? tr.querySelector('td[data-c="' + col + '"]') : null; };

  function repintarFila(key) {
    if (S.edit && S.edit.key === key) { S.pendientes.add(key); return; }
    const tr = trDe(key), f = S.porKey[key];
    if (!tr || !f) return;
    const tmp = document.createElement('tbody');
    tmp.innerHTML = htmlFila(f);
    tr.replaceWith(tmp.firstChild);
  }

  function pintarMasivo() {
    const n = S.marcadas.size;
    $('apefMasivo').classList.toggle('on', n > 0 && !bloqueado());
    $('apefMasivoN').textContent = n + (n === 1 ? ' fila' : ' filas');
  }

  // ------------------------------------------------------------------ seleccion y edicion
  function seleccionar(key, col, enfocar) {
    const ant = S.sel;
    S.sel = { key: key, col: col };
    if (ant) {
      const a = tdDe(ant.key, ant.col); if (a) a.classList.remove('sel');
      if (ant.key !== key) { const tr = trDe(ant.key); if (tr) tr.classList.remove('enpanel'); }
    }
    const td = tdDe(key, col);
    if (td) { td.classList.add('sel'); td.scrollIntoView({ block: 'nearest', inline: 'nearest' }); }
    if (S.panel.on) { const tr = trDe(key); if (tr) tr.classList.add('enpanel'); if (!ant || ant.key !== key) pintarPanel(); }
    if (enfocar) $('apefGrillaWrap').focus({ preventScroll: true });
  }

  function mover(df, dc) {
    if (!S.sel) return;
    const C = cols().map((c) => c.k);
    let i = S.vis.indexOf(S.sel.key) + df, j = C.indexOf(S.sel.col) + dc;
    if (j >= C.length) { j = 0; i++; } else if (j < 0) { j = C.length - 1; i--; }
    i = Math.max(0, Math.min(S.vis.length - 1, i));
    seleccionar(S.vis[i], C[j], true);
  }

  function editar(key, col, inicial) {
    const f = S.porKey[key], c = cols().find((x) => x.k === col);
    if (!f || !c || !editable(f, c)) return;
    if (c.tipo === 'bool') return guardar(key, col, !f.queda);
    cerrarEditor(true);
    const td = tdDe(key, col);
    if (!td) return;
    let ed;
    if (c.tipo === 'local') {
      ed = document.createElement('select');
      ed.innerHTML = S.locales.map((l) => '<option' + (l === f.local ? ' selected' : '') + '>' + esc(l) + '</option>').join('');
    } else {
      ed = document.createElement('input');
      ed.type = c.tipo === 'fecha' ? 'date' : 'text';
      if (c.tipo === 'num') ed.style.textAlign = 'right';
      ed.value = inicial != null ? inicial : (c.tipo === 'num' ? String(f[col] == null ? '' : f[col]).replace('.', ',') : (f[col] || ''));
    }
    ed.className = 'editor';
    td.textContent = ''; td.appendChild(ed);
    S.edit = { key: key, col: col, ed: ed, tipo: c.tipo };
    ed.focus();
    if (inicial == null && ed.select) ed.select();
    ed.addEventListener('keydown', (ev) => {
      ev.stopPropagation();
      if (ev.key === 'Enter') { ev.preventDefault(); cerrarEditor(true); mover(1, 0); }
      else if (ev.key === 'Tab') { ev.preventDefault(); cerrarEditor(true); mover(0, ev.shiftKey ? -1 : 1); }
      else if (ev.key === 'Escape') { ev.preventDefault(); cerrarEditor(false); $('apefGrillaWrap').focus({ preventScroll: true }); }
    });
    ed.addEventListener('blur', () => { if (S.edit && S.edit.ed === ed) cerrarEditor(true); });
  }

  function cerrarEditor(confirmar) {
    const e = S.edit;
    if (!e) return;
    S.edit = null;
    const crudo = e.ed.value;
    S.pendientes.delete(e.key);
    repintarFila(e.key);
    S.pendientes.forEach((k) => repintarFila(k));
    S.pendientes.clear();
    if (confirmar) guardar(e.key, e.col, crudo, e.tipo);
  }

  async function guardar(key, col, crudo, tipo) {
    const f = S.porKey[key];
    if (!f) return;
    let valor = crudo;
    if (tipo === 'num') {
      valor = parseMonto(crudo);
      if (valor === null || isNaN(valor)) { if (valor !== null || col === 'monto') toast('Tiene que ser un número', true); return; }
      if (valor === f[col]) return;
    } else if (col !== 'queda') {
      valor = String(crudo).trim();
      if (valor === String(f[col] == null ? '' : f[col])) return;
      if (tipo === 'fecha' && !valor) return;
    }
    const previo = f[col];
    f[col] = valor;
    repintarFila(key);
    try {
      aplicar(await api('celda', { key: key, campo: col, valor: valor }));
    } catch (e) {
      f[col] = previo; repintarFila(key); toast(e.message, true);
    }
  }

  async function accion(nombre, keys) {
    if (!keys.length) return;
    if (keys.length > 1 && !confirm('Aplicar a ' + keys.length + ' filas?')) return;
    try {
      const j = await api('accion', { accion: nombre, keys: keys });
      S.marcadas.clear();
      aplicar(j);
      toast(j.cambiadas + (j.cambiadas === 1 ? ' fila modificada' : ' filas modificadas'));
    } catch (e) { toast(e.message, true); }
  }

  // ------------------------------------------------------------------ panel de imagenes
  function ctxDe(f) {
    const c = f.ctx || { local: f.local, fecha: f.fecha, caja: f.caja, turno: f.turno };
    const porCaja = S.panel.alcance === 'caja' && c.caja && c.turno;
    return { local: c.local, fecha: c.fecha, caja: c.caja, turno: c.turno, porCaja: porCaja };
  }

  function abrirPanel() {
    S.panel.on = true;
    $('apefPanel').classList.add('on'); $('apef').classList.add('con-panel');
    if (S.sel) { const tr = trDe(S.sel.key); if (tr) tr.classList.add('enpanel'); }
    pintarPanel();
  }
  function cerrarPanel() {
    S.panel.on = false;
    $('apefPanel').classList.remove('on'); $('apef').classList.remove('con-panel');
    document.querySelectorAll('#apefGrilla tr.enpanel').forEach((tr) => tr.classList.remove('enpanel'));
  }

  async function pintarPanel() {
    const f = S.sel && S.porKey[S.sel.key], cuerpo = $('apefPanelCuerpo');
    if (!f) { $('apefPanelTitulo').textContent = 'Imágenes'; cuerpo.innerHTML = '<div class="apef-vacio">Elegí una remesa de la grilla.</div>'; return; }
    const c = ctxDe(f);
    $('apefPanelTitulo').innerHTML = esc(c.local) + ' · ' + fmtF(c.fecha) +
      '<small>' + (c.porCaja ? esc(c.caja) + ' · ' + esc(c.turno) : 'Todas las cajas del local') + '</small>';
    const clave = [c.local, c.fecha, c.porCaja ? c.caja : '', c.porCaja ? c.turno : ''].join('|');
    S.panel.ctxKey = clave;
    let d = S.panel.cache[clave];
    if (!d) {
      cuerpo.innerHTML = '<div class="apef-vacio"><i class="fas fa-spinner fa-spin"></i> Cargando…</div>';
      try {
        d = await api('imagenes?local=' + encodeURIComponent(c.local) + '&fecha=' + c.fecha + '&caja=' + encodeURIComponent(c.caja || '') +
          '&turno=' + encodeURIComponent(c.turno || '') + '&alcance=' + (c.porCaja ? 'caja' : 'local'));
        S.panel.cache[clave] = d;
      } catch (e) { cuerpo.innerHTML = '<div class="apef-vacio">' + esc(e.message) + '</div>'; return; }
      if (S.panel.ctxKey !== clave) return;
    }
    const rem = d.remesas.filter((r) => r.divisa === S.divisa);
    let h = '<table><tr><th>Caja</th><th>Turno</th><th>N° remesa</th><th class="num">Monto en BOX</th></tr>';
    let tot = 0;
    rem.forEach((r) => {
      tot += r.monto;
      h += '<tr class="' + (r.key === f.key ? 'esta' : '') + '"><td>' + esc(r.caja) + '</td><td>' + esc(r.turno) + '</td><td>' + esc(r.nro_remesa) +
        (r.anticipo ? ' <span class="apef-tag ant">anticipo</span>' : '') + '</td><td class="num">' + fmt(r.monto) + '</td></tr>';
    });
    h += '<tr><td colspan="3"><b>Total</b></td><td class="num"><b>' + fmt(tot) + '</b></td></tr></table>';
    S.panel.imgs = d.imagenes;
    if (!d.imagenes.length) h += '<div class="apef-vacio">No hay imágenes de remesas cargadas' + (c.porCaja ? ' para esta caja. Probá con "Local".' : ' para este local y día.') + '</div>';
    d.imagenes.forEach((im, i) => {
      const esPdf = (im.mime || '').indexOf('pdf') >= 0;
      h += '<div class="img" data-i="' + i + '">' + (esPdf ? '<div class="apef-vacio"><i class="fas fa-file-pdf"></i> PDF (clic para abrir)</div>' : '<img loading="lazy" src="' + esc(im.url) + '" alt="">') +
        '<div class="pie">' + esc(im.caja) + ' · ' + esc(im.turno) + ' · ' + esc(im.nombre) + (im.subido_por ? ' · ' + esc(im.subido_por) : '') + '</div></div>';
    });
    cuerpo.innerHTML = h;
  }

  function abrirVisor(i) {
    const im = S.panel.imgs[i];
    if (!im) return;
    if ((im.mime || '').indexOf('pdf') >= 0) { window.open(im.url, '_blank'); return; }
    S.visor = { i: i, zoom: 1, giro: 0 };
    $('apefVisorImg').src = im.url;
    $('apefVisorTitulo').textContent = (i + 1) + ' / ' + S.panel.imgs.length + ' · ' + im.nombre;
    $('apefVisorImg').style.transform = '';
    $('apefVisor').classList.add('on');
  }
  function visorAccion(a) {
    const v = S.visor, n = S.panel.imgs.length;
    if (a === 'cerrar') return $('apefVisor').classList.remove('on');
    if (a === 'ant') return abrirVisor((v.i - 1 + n) % n);
    if (a === 'sig') return abrirVisor((v.i + 1) % n);
    if (a === 'mas') v.zoom = Math.min(5, v.zoom * 1.3);
    if (a === 'menos') v.zoom = Math.max(0.4, v.zoom / 1.3);
    if (a === 'girar') v.giro = (v.giro + 90) % 360;
    $('apefVisorImg').style.transform = 'scale(' + v.zoom + ') rotate(' + v.giro + 'deg)';
  }

  // ------------------------------------------------------------------ historial
  const ACCIONES = { editar: 'Editó', queda: 'Queda en el local', excluir: 'Excluyó', incluir: 'Incluyó', revertir: 'Volvió a BOX', agregar: 'Agregó fila',
    saldo_anterior: 'Saldo anterior', periodo: 'Período', rezagada: 'Cambio posterior', enviar: 'Envió', reabrir: 'Reabrió' };

  async function abrirHistorial(key) {
    $('apefHistTitulo').textContent = key ? 'Historial de la remesa' : 'Cambios del informe del ' + fmtF(S.fecha);
    $('apefHistCuerpo').innerHTML = '<div class="apef-vacio">Cargando…</div>';
    $('apefHist').classList.add('on');
    try {
      const j = await api('historial?' + qs() + (key ? '&key=' + key : ''));
      if (!j.items.length) { $('apefHistCuerpo').innerHTML = '<div class="apef-vacio">Todavía no hay cambios registrados.</div>'; return; }
      let h = '<table class="apef-t"><tr><th>Cuándo</th><th>Usuario</th><th>Local</th><th>Fecha caja</th><th>N° remesa</th><th>Acción</th><th>Campo</th><th>Antes</th><th>Después</th></tr>';
      j.items.forEach((r) => {
        h += '<tr><td>' + esc(r.fecha_hora) + '</td><td>' + esc(r.usuario) + '</td><td>' + esc(r.local) + '</td><td>' + fmtF(r.fecha) + '</td><td>' + esc(r.nro_remesa) +
          '</td><td>' + esc(ACCIONES[r.accion] || r.accion) + '</td><td>' + esc(r.campo) + '</td><td>' + esc(r.valor_anterior) + '</td><td>' + esc(r.valor_nuevo) + '</td></tr>';
      });
      $('apefHistCuerpo').innerHTML = h + '</table>';
    } catch (e) { $('apefHistCuerpo').innerHTML = '<div class="apef-vacio">' + esc(e.message) + '</div>'; }
  }

  // ------------------------------------------------------------------ PDF
  function descargarPdf() {
    const doc = new window.jspdf.jsPDF({ orientation: 'landscape', unit: 'mm', format: 'a4' });
    const R = S.resumen, C = columnasResumen(), borrador = !bloqueado();
    doc.setFontSize(14); doc.setFont(undefined, 'bold');
    doc.text('00 - Saldos EFT' + (usd() ? ' Dólares' : ''), 14, 14);
    doc.setFontSize(10); doc.setFont(undefined, 'normal');
    doc.text('Período: ' + S.fecha.slice(5, 7) + '-' + S.fecha.slice(0, 4), 14, 20);
    if (borrador) { doc.setTextColor(185, 28, 28); doc.text('BORRADOR (sin enviar)', 283, 14, { align: 'right' }); doc.setTextColor(0); }
    let y = 25;
    R.segmentos.forEach((seg) => {
      const ls = localesDe(seg);
      if (!ls.length) return;
      const tot = C.map(() => 0);
      const body = ls.map((l) => {
        const d = R.datos[l];
        return [fmtF(S.fecha), l].concat(C.map((c, i) => { const v = c.v(d); tot[i] += v; return fmt(v); }));
      });
      doc.autoTable({
        startY: y, margin: { left: 14, right: 14 },
        head: [['Fecha Sello', 'Locales'].concat(C.map((c) => c.t))],
        body: body, foot: [['Total', ''].concat(tot.map(fmt))],
        styles: { fontSize: 8.5, cellPadding: 1.6, lineColor: [203, 213, 225], lineWidth: 0.1 },
        headStyles: { fillColor: [191, 191, 191], textColor: 20, halign: 'center' },
        footStyles: { fillColor: [217, 217, 217], textColor: 20, fontStyle: 'bold', halign: 'right' },
        columnStyles: C.reduce((o, c, i) => { o[i + 2] = { halign: 'right' }; return o; }, {}),
        theme: 'grid',
      });
      y = doc.lastAutoTable.finalY + 6;
    });
    doc.save('Saldos_EFT_' + S.divisa + '_' + S.fecha + (borrador ? '_borrador' : '') + '.pdf');
  }

  async function enviar() {
    if (!confirm('Enviar el informe del ' + fmtF(S.fecha) + '?\n\nQueda congelado tal como está y se descarga el PDF para mandarlo. El próximo informe va a arrastrar estos saldos.')) return;
    try {
      aplicar(await api('enviar', {}));
      descargarPdf();
      toast('Informe enviado. Se descargó el PDF.');
    } catch (e) { toast(e.message, true); }
  }

  async function reabrir() {
    if (!confirm('Reabrir el informe del ' + fmtF(S.fecha) + '? Vuelve a armarse con lo que haya hoy en BOX y hay que enviarlo de nuevo.')) return;
    try { aplicar(await api('reabrir', {})); toast('Informe reabierto'); } catch (e) { toast(e.message, true); }
  }

  // ------------------------------------------------------------------ fila nueva
  function abrirNueva() {
    $('nvLocal').innerHTML = S.locales.map((l) => '<option' + (l === S.fLocal ? ' selected' : '') + '>' + esc(l) + '</option>').join('');
    $('nvFecha').value = S.informe.hasta;
    ['nvCaja', 'nvTurno', 'nvNro', 'nvPrecinto', 'nvMonto', 'nvConv', 'nvObs'].forEach((id) => { $(id).value = ''; });
    $('nvQueda').checked = false;
    $('apefNueva').classList.add('on');
    $('nvMonto').focus();
  }
  async function guardarNueva() {
    const monto = parseMonto($('nvMonto').value), conv = parseMonto($('nvConv').value);
    if (monto === null || isNaN(monto)) return toast('Cargá el monto', true);
    if (usd() && conv !== null && isNaN(conv)) return toast('El equivalente en pesos tiene que ser un número', true);
    try {
      const j = await api('fila', { local: $('nvLocal').value, fecha_caja: $('nvFecha').value, caja: $('nvCaja').value, turno: $('nvTurno').value,
        nro_remesa: $('nvNro').value, precinto: $('nvPrecinto').value, monto: monto, conversion: conv || 0, observacion: $('nvObs').value, queda: $('nvQueda').checked });
      $('apefNueva').classList.remove('on');
      aplicar(j);
      if (S.porKey[j.key_nueva] && S.vis.indexOf(j.key_nueva) >= 0) seleccionar(j.key_nueva, 'monto', true);
      else toast('Fila agregada (quedó fuera del período o del filtro)');
    } catch (e) { toast(e.message, true); }
  }

  // ------------------------------------------------------------------ eventos
  function iniciar() {
    $('apefFecha').value = S.fecha;
    $('apefDivisa').addEventListener('click', (ev) => {
      const b = ev.target.closest('button'); if (!b || b.dataset.d === S.divisa) return;
      S.divisa = b.dataset.d; S.sel = null; S.fLocal = '';
      $('apefDivisa').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
      cargar(true);
    });
    $('apefFecha').addEventListener('change', (ev) => { if (ev.target.value) { S.fecha = ev.target.value; S.sel = null; cargar(true); } });
    $('apefAvisos').addEventListener('click', (ev) => { const a = ev.target.closest('a[data-ir]'); if (a) { S.fecha = a.dataset.ir; S.sel = null; cargar(true); } });
    $('apefActualizar').addEventListener('click', () => { S.panel.cache = {}; cargar(false); });
    $('apefPeriodo').addEventListener('click', async () => {
      try { aplicar(await api('periodo', { desde: $('apefDesde').value, hasta: $('apefHasta').value })); toast('Período actualizado'); }
      catch (e) { toast(e.message, true); pintarCabecera(); }
    });
    $('apefCambios').addEventListener('click', () => abrirHistorial(''));
    $('apefExcel').addEventListener('click', () => { window.location = '/api/apertura-ef/excel?' + qs() + (S.verVacios ? '&todos=1' : ''); });
    $('apefPdf').addEventListener('click', descargarPdf);
    $('apefEnviar').addEventListener('click', enviar);
    $('apefReabrir').addEventListener('click', reabrir);
    $('apefVacios').addEventListener('change', (ev) => { S.verVacios = ev.target.checked; pintarResumen(); });

    $('apefResumen').addEventListener('click', (ev) => {
      const sa = ev.target.closest('td.sa'); if (sa) return editarSaldo(sa);
      const loc = ev.target.closest('td.loc');
      if (loc) { S.fLocal = S.fLocal === loc.dataset.l ? '' : loc.dataset.l; pintarResumen(); pintarGrilla(); }
    });
    $('apefRez').addEventListener('change', async (ev) => {
      const c = ev.target.closest('input[data-rz]'); if (!c) return;
      try { aplicar(await api('rezagada', { key: c.dataset.rz, incluir: c.checked })); } catch (e) { toast(e.message, true); pintarRezagadas(); }
    });

    $('apefFLocal').addEventListener('change', (ev) => { S.fLocal = ev.target.value; pintarResumen(); pintarGrilla(); });
    $('apefBuscar').addEventListener('input', (ev) => { S.q = ev.target.value; pintarGrilla(); });
    $('apefSoloCorr').addEventListener('change', (ev) => { S.soloCorr = ev.target.checked; pintarGrilla(); });
    $('apefMasivo').addEventListener('click', (ev) => { const b = ev.target.closest('button[data-a]'); if (b) accion(b.dataset.a, Array.from(S.marcadas)); });
    $('apefAgregar').addEventListener('click', abrirNueva);
    $('nvGuardar').addEventListener('click', guardarNueva);

    const g = $('apefGrilla');
    g.addEventListener('click', (ev) => {
      if (ev.target.classList.contains('editor')) return;
      if (ev.target.id === 'apefTodas') {
        S.marcadas = new Set(ev.target.checked ? S.vis : []);
        g.querySelectorAll('input.marca').forEach((c) => { c.checked = ev.target.checked; });
        return pintarMasivo();
      }
      const tr = ev.target.closest('tr[data-k]'); if (!tr) return;
      const key = tr.dataset.k;
      if (ev.target.classList.contains('marca')) {
        if (ev.target.checked) S.marcadas.add(key); else S.marcadas.delete(key);
        return pintarMasivo();
      }
      const b = ev.target.closest('td.acc button');
      if (b) {
        const a = b.dataset.a;
        if (a === 'img') { seleccionar(key, 'monto', true); return abrirPanel(); }
        if (a === 'hist') return abrirHistorial(key);
        return accion(a, [key]);
      }
      const td = ev.target.closest('td[data-c]'); if (!td) return;
      const col = td.dataset.c;
      seleccionar(key, col, true);
      if (col === 'queda') { ev.preventDefault(); editar(key, col); }
      else if (col === 'monto' && !S.panel.on) abrirPanel();
    });
    g.addEventListener('dblclick', (ev) => {
      const tr = ev.target.closest('tr[data-k]'), td = ev.target.closest('td[data-c]');
      if (tr && td && td.dataset.c !== 'queda' && !ev.target.classList.contains('editor')) editar(tr.dataset.k, td.dataset.c);
    });

    $('apefGrillaWrap').addEventListener('keydown', (ev) => {
      if (S.edit || !S.sel) return;
      const k = ev.key;
      if (k === 'ArrowDown') { ev.preventDefault(); mover(1, 0); }
      else if (k === 'ArrowUp') { ev.preventDefault(); mover(-1, 0); }
      else if (k === 'ArrowRight') { ev.preventDefault(); mover(0, 1); }
      else if (k === 'ArrowLeft') { ev.preventDefault(); mover(0, -1); }
      else if (k === 'Tab') { ev.preventDefault(); mover(0, ev.shiftKey ? -1 : 1); }
      else if (k === 'Enter' || k === 'F2') { ev.preventDefault(); editar(S.sel.key, S.sel.col); }
      else if (k === ' ') { ev.preventDefault(); if (S.sel.col === 'queda') editar(S.sel.key, 'queda'); }
      else if (k === 'Delete' || k === 'Backspace') {
        const c = cols().find((x) => x.k === S.sel.col), f = S.porKey[S.sel.key];
        if (c && f && !c.tipo && editable(f, c)) { ev.preventDefault(); guardar(S.sel.key, S.sel.col, ''); }
      } else if ((ev.ctrlKey || ev.metaKey) && k.toLowerCase() === 'c') {
        const f = S.porKey[S.sel.key], c = cols().find((x) => x.k === S.sel.col);
        if (f && c && navigator.clipboard) navigator.clipboard.writeText(c.tipo === 'num' ? fmt(f[c.k]) : (c.tipo === 'bool' ? (f.queda ? 'Sí' : 'No') : String(f[c.k] || '')));
      } else if (k.length === 1 && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
        const c = cols().find((x) => x.k === S.sel.col);
        if (c && (!c.tipo || c.tipo === 'num')) { ev.preventDefault(); editar(S.sel.key, S.sel.col, k); }
      }
    });
    $('apefGrillaWrap').addEventListener('paste', (ev) => {
      if (S.edit || !S.sel) return;
      const c = cols().find((x) => x.k === S.sel.col), f = S.porKey[S.sel.key];
      if (!c || !f || !editable(f, c) || (c.tipo && c.tipo !== 'num')) return;
      ev.preventDefault();
      const t = (ev.clipboardData.getData('text') || '').split(/\r?\n/)[0].split('\t')[0];
      guardar(S.sel.key, S.sel.col, t, c.tipo);
    });

    $('apefPanelCerrar').addEventListener('click', cerrarPanel);
    $('apefAlcance').addEventListener('click', (ev) => {
      const b = ev.target.closest('button'); if (!b) return;
      S.panel.alcance = b.dataset.a;
      $('apefAlcance').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
      pintarPanel();
    });
    $('apefPanelCuerpo').addEventListener('click', (ev) => { const d = ev.target.closest('.img'); if (d) abrirVisor(Number(d.dataset.i)); });
    $('apefVisor').addEventListener('click', (ev) => {
      const b = ev.target.closest('button[data-v]');
      if (b) visorAccion(b.dataset.v); else if (ev.target.classList.contains('lienzo')) visorAccion('cerrar');
    });
    document.querySelectorAll('.apef-modal').forEach((m) => m.addEventListener('click', (ev) => {
      if (ev.target === m || ev.target.closest('[data-cerrar]')) m.classList.remove('on');
    }));
    document.addEventListener('keydown', (ev) => {
      if ($('apefVisor').classList.contains('on')) {
        if (ev.key === 'Escape') visorAccion('cerrar');
        else if (ev.key === 'ArrowLeft') visorAccion('ant');
        else if (ev.key === 'ArrowRight') visorAccion('sig');
        return;
      }
      if (ev.key !== 'Escape') return;
      const m = document.querySelector('.apef-modal.on');
      if (m) m.classList.remove('on'); else if (S.panel.on && !S.edit) cerrarPanel();
    });

    cargar(true);
  }

  document.addEventListener('DOMContentLoaded', iniciar);
})();
