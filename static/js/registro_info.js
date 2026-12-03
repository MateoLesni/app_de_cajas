// Icono "i" discreto por registro: muestra cuándo y quién lo cargó, y su historial de cambios.
// Uso: RegistroInfo.btn('tarjetas', r.id) devuelve el HTML del icono.
(function () {
  if (window.RegistroInfo) return;

  var LABELS = {
    monto: 'Monto', importe: 'Importe', venta_total_sistema: 'Venta Z', nro_remesa: 'N° remesa',
    precinto: 'Precinto', retirada: 'Retirada', retirada_por: 'Retirada por', fecha_retirada: 'Fecha retiro',
    tarjeta: 'Tarjeta', terminal: 'Terminal', lote: 'Lote', monto_tip: 'Propina', tipo: 'Tipo',
    comprobante: 'Comprobante', transaccion: 'Transacción', nro_factura: 'N° factura', punto_venta: 'Punto de venta',
    cliente_id: 'Cliente', nro_comanda: 'N° comanda', comentario: 'Comentario', observaciones: 'Observaciones',
    divisa: 'Divisa', monto_usd: 'Monto USD', cotizacion_divisa: 'Cotización', total_conversion: 'Total ARS',
    estado: 'Estado', fecha: 'Fecha', caja: 'Caja', turno: 'Turno', local: 'Local', cliente: 'Cliente',
    importe_consumido: 'Importe consumido', medio_pago: 'Medio de pago', fecha_pago: 'Fecha de pago',
    fecha_evento: 'Fecha del evento', numero_transaccion: 'N° transacción', divisa_anticipo: 'Divisa'
  };
  var MONEDA = { monto: 1, importe: 1, venta_total_sistema: 1, monto_tip: 1, monto_usd: 1, total_conversion: 1, importe_consumido: 1 };
  var ACCIONES = { UPDATE: 'Modificado', DELETE: 'Eliminado', REOPEN_BOX: 'Caja reabierta', REOPEN_LOCAL: 'Local reabierto' };

  var css = '' +
    '.ri-btn{display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;margin-left:4px;' +
    'vertical-align:middle;cursor:pointer;color:#b0b7c3;border-radius:50%;line-height:0;user-select:none}' +
    '.ri-btn:hover,.ri-btn:focus{color:#2563eb;outline:none}' +
    '.ri-btn svg{width:14px;height:14px;pointer-events:none}' +
    '.ri-pop{position:absolute;z-index:10050;width:300px;max-width:calc(100vw - 24px);background:#fff;color:#1f2937;' +
    'border:1px solid #e5e7eb;border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.12);padding:10px 12px;font-size:12.5px;' +
    'line-height:1.45;text-align:left;font-weight:400}' +
    '.ri-pop h5{margin:0 0 6px;font-size:12px;font-weight:600;color:#6b7280;text-transform:uppercase;letter-spacing:.03em}' +
    '.ri-pop .ri-row{margin:2px 0}.ri-pop .ri-muted{color:#6b7280}' +
    '.ri-pop .ri-hist{margin:8px 0 0;padding:8px 0 0;border-top:1px solid #f1f5f9;max-height:220px;overflow:auto}' +
    '.ri-pop .ri-item{margin:0 0 6px}.ri-pop .ri-chg{color:#374151;padding-left:8px}' +
    '.ri-pop .ri-close{position:absolute;top:4px;right:8px;cursor:pointer;color:#9ca3af;font-size:16px;line-height:1}';
  var st = document.createElement('style');
  st.textContent = css;
  (document.head || document.documentElement).appendChild(st);

  var ICON = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">' +
    '<circle cx="8" cy="8" r="6.5"/><line x1="8" y1="7.2" x2="8" y2="11.2" stroke-linecap="round"/>' +
    '<circle cx="8" cy="4.9" r=".55" fill="currentColor" stroke="none"/></svg>';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function fmtFH(v) {
    if (!v) return '—';
    var m = String(v).match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/);
    if (m) return m[3] + '/' + m[2] + '/' + m[1] + ' ' + m[4] + ':' + m[5] + (m[6] ? ':' + m[6] : '');
    return esc(v);
  }
  function fmtVal(campo, v) {
    if (v === null || v === undefined || v === '') return '—';
    if (MONEDA[campo] && !isNaN(Number(v))) {
      return '$' + Number(v).toLocaleString('es-AR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (/^\d{4}-\d{2}-\d{2}/.test(String(v))) return fmtFH(v).replace(/ 00:00(:00)?$/, '');
    return esc(v);
  }

  function btn(tabla, id) {
    if (!tabla || id === undefined || id === null || id === '') return '';
    return '<span class="ri-btn" role="button" tabindex="0" title="Ver datos de carga" data-ri-tabla="' +
      esc(tabla) + '" data-ri-id="' + esc(id) + '">' + ICON + '</span>';
  }

  var pop = null;
  function cerrar() {
    if (pop && pop.parentNode) pop.parentNode.removeChild(pop);
    pop = null;
  }
  function ubicar(el) {
    var r = el.getBoundingClientRect();
    var w = pop.offsetWidth;
    var left = window.scrollX + r.right - w;
    if (left < window.scrollX + 12) left = window.scrollX + 12;
    var maxLeft = window.scrollX + document.documentElement.clientWidth - w - 12;
    if (left > maxLeft) left = maxLeft;
    var top = window.scrollY + r.bottom + 6;
    if (r.bottom + pop.offsetHeight + 12 > window.innerHeight && r.top > pop.offsetHeight + 12) {
      top = window.scrollY + r.top - pop.offsetHeight - 6;
    }
    pop.style.left = left + 'px';
    pop.style.top = top + 'px';
  }
  function render(d) {
    var h = '<span class="ri-close" title="Cerrar">&times;</span><h5>Datos de carga</h5>';
    h += '<div class="ri-row"><span class="ri-muted">Cargado:</span> ' + fmtFH(d.cargado_en) + '</div>';
    h += '<div class="ri-row"><span class="ri-muted">Por:</span> ' + esc(d.cargado_por || '—') + '</div>';
    var hist = d.historial || [];
    h += '<div class="ri-hist">';
    if (!hist.length) {
      h += '<div class="ri-muted">Sin modificaciones registradas.</div>';
    } else {
      hist.forEach(function (it) {
        h += '<div class="ri-item"><div><strong>' + esc(ACCIONES[it.accion] || it.accion) + '</strong> ' +
          fmtFH(it.fecha_hora) + ' · ' + esc(it.usuario || '—') + '</div>';
        (it.cambios || []).forEach(function (c) {
          h += '<div class="ri-chg">' + esc(LABELS[c.campo] || c.campo) + ': ' + fmtVal(c.campo, c.anterior) +
            ' → ' + fmtVal(c.campo, c.nuevo) + '</div>';
        });
        if (!(it.cambios || []).length && it.descripcion) h += '<div class="ri-chg">' + esc(it.descripcion) + '</div>';
        h += '</div>';
      });
    }
    h += '</div>';
    return h;
  }
  function abrir(el) {
    var tabla = el.getAttribute('data-ri-tabla'), id = el.getAttribute('data-ri-id');
    if (pop && pop._ri === tabla + ':' + id) { cerrar(); return; }
    cerrar();
    pop = document.createElement('div');
    pop.className = 'ri-pop';
    pop._ri = tabla + ':' + id;
    pop.innerHTML = '<span class="ri-muted">Cargando…</span>';
    document.body.appendChild(pop);
    ubicar(el);
    var actual = pop;
    fetch('/api/registro_info?tabla=' + encodeURIComponent(tabla) + '&id=' + encodeURIComponent(id),
      { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
      .then(function (r) { return r.json().catch(function () { return { success: false }; }); })
      .then(function (d) {
        if (pop !== actual) return;
        pop.innerHTML = d && d.success ? render(d)
          : '<span class="ri-close" title="Cerrar">&times;</span><span class="ri-muted">' + esc((d && d.msg) || 'No se pudo cargar la información.') + '</span>';
        ubicar(el);
      })
      .catch(function () {
        if (pop === actual) pop.innerHTML = '<span class="ri-muted">No se pudo cargar la información.</span>';
      });
  }

  // Captura: el click en el icono no dispara los handlers de la fila (editar, expandir, etc.).
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('.ri-btn');
    if (b) {
      e.preventDefault();
      e.stopPropagation();
      abrir(b);
      return;
    }
    if (pop && (e.target.closest('.ri-close') || !pop.contains(e.target))) cerrar();
  }, true);
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') cerrar();
    var b = e.target.closest && e.target.closest('.ri-btn');
    if (b && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); abrir(b); }
  });
  window.addEventListener('resize', cerrar);

  window.RegistroInfo = { btn: btn, cerrar: cerrar };
})();
