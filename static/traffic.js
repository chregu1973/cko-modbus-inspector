// Telegramm-Trace und passives RS-485-Mithören (Reiter «Telegramme»)
(function () {
  const MAX_ROWS = 5000;
  const SHOWN_ROWS = 400;
  const STATUS_CLASS = { ok: 'ok', info: 'info', broadcast: 'info', exception: 'warn', timeout: 'bad', crc: 'bad', noise: 'bad', error: 'bad' };
  const PROBLEMS = new Set(['exception', 'timeout', 'crc', 'noise', 'error']);
  const trafficState = { rows: [], lastId: 0, summary: null, expanded: new Set(), timer: null, loading: false, sniffer: null, sources: [] };

  const pad = (value, length = 2) => String(value).padStart(length, '0');
  function formatTime(ts) {
    const date = new Date(ts * 1000);
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`;
  }
  const value = (v) => (v === null || v === undefined || v === '' ? '–' : v);

  function filters() {
    return {
      unit: $('#trafficUnit').value.trim(),
      fc: $('#trafficFc').value,
      status: $('#trafficStatus').value,
      source: $('#trafficSource').value,
      text: $('#trafficText').value.trim().toLowerCase(),
    };
  }

  function matches(row, f) {
    if (f.unit !== '' && String(row.unit) !== f.unit) return false;
    if (f.fc && String(row.fc) !== f.fc) return false;
    if (f.status === 'problems' && !PROBLEMS.has(row.status)) return false;
    if (f.status && f.status !== 'problems' && row.status !== f.status) return false;
    if (f.source && row.source !== f.source) return false;
    if (f.text) {
      const haystack = [row.detail, row.request_hex, row.response_hex, row.connection, row.address].join(' ').toLowerCase();
      if (!haystack.includes(f.text)) return false;
    }
    return true;
  }

  function hexBlock(label, hex) {
    if (!hex) return `<div><small>${label}</small><code class="hex">–</code></div>`;
    return `<div><small>${label} · ${hex.split(' ').length} Byte</small><code class="hex">${escapeHtml(hex)}</code></div>`;
  }

  function render() {
    const f = filters();
    const filtered = trafficState.rows.filter(row => matches(row, f));
    const shown = filtered.slice(-SHOWN_ROWS).reverse();
    const tbody = $('#trafficRows');
    if (!shown.length) {
      tbody.innerHTML = `<tr class="empty"><td colspan="9">${trafficState.rows.length ? 'Keine Telegramme entsprechen dem Filter.' : 'Noch keine Telegramme aufgezeichnet.'}</td></tr>`;
    } else {
      tbody.innerHTML = shown.map(row => {
        const cls = STATUS_CLASS[row.status] || 'info';
        const address = row.address === null || row.address === undefined ? '–' : `${row.address}${row.count ? ` · ${row.count}` : ''}`;
        const duration = row.duration_ms === null || row.duration_ms === undefined ? '–' : `${String(row.duration_ms).replace('.', ',')} ms`;
        const open = trafficState.expanded.has(row.id);
        const detailRow = open ? `<tr class="traffic-detail"><td colspan="9"><div class="traffic-hex">${hexBlock('Anfrage', row.request_hex)}${hexBlock('Antwort', row.response_hex)}<div><small>Verbindung</small><span>${escapeHtml(row.connection || '–')} · ${escapeHtml(row.transport_label || '')}</span></div></div></td></tr>` : '';
        return `<tr class="traffic-row status-${cls}${open ? ' open' : ''}" data-id="${row.id}"><td>${row.id}</td><td class="mono">${formatTime(row.time)}</td><td>${escapeHtml(row.source || '')}</td><td>${value(row.unit)}</td><td title="${escapeHtml(row.fc_label || '')}">${row.fc === null || row.fc === undefined ? '–' : `FC${pad(row.fc)}`}</td><td>${address}</td><td>${duration}</td><td><span class="traffic-status ${cls}">${escapeHtml(row.status_label || row.status)}</span></td><td class="traffic-text">${escapeHtml(row.detail || '')}</td></tr>${detailRow}`;
      }).join('');
    }
    const hidden = filtered.length - shown.length;
    const filteredOut = trafficState.rows.length - filtered.length;
    const parts = [];
    if (trafficState.rows.length) parts.push(`${trafficState.rows.length} Telegramme`);
    if (filteredOut) parts.push(`${filteredOut} ausgefiltert`);
    if (hidden > 0) parts.push(`neueste ${SHOWN_ROWS} angezeigt – für alle exportieren`);
    $('#trafficInfo').textContent = parts.length ? parts.join(' · ') : 'Noch keine Telegramme. Eine Abfrage im Decoder, Live-Monitor oder Register-Finder starten – oder unten mithören.';
    renderStats();
  }

  function renderStats() {
    const rows = trafficState.rows;
    const count = (status) => rows.filter(row => row.status === status).length;
    const times = rows.map(row => row.duration_ms).filter(v => typeof v === 'number');
    const avg = times.length ? (times.reduce((a, b) => a + b, 0) / times.length) : null;
    const max = times.length ? Math.max(...times) : null;
    const items = [
      ['Gesamt', rows.filter(row => row.status !== 'info').length, ''],
      ['OK', count('ok'), 'ok'],
      ['Exceptions', count('exception'), count('exception') ? 'warn' : ''],
      ['Keine Antwort', count('timeout'), count('timeout') ? 'bad' : ''],
      ['CRC / Störung', count('crc') + count('noise'), count('crc') + count('noise') ? 'bad' : ''],
      ['Antwortzeit Ø / max', avg === null ? '–' : `${avg.toFixed(1).replace('.', ',')} / ${String(max).replace('.', ',')} ms`, ''],
    ];
    $('#trafficStats').innerHTML = items.map(([label, val, cls]) => `<button type="button" class="traffic-stat ${cls}" data-stat="${label}"><small>${label}</small><strong>${val}</strong></button>`).join('');
    const problems = rows.some(row => PROBLEMS.has(row.status));
    $('#trafficCount').textContent = rows.filter(row => row.status !== 'info').length;
    $('#trafficProblemDot').classList.toggle('hidden', !problems);
    const sources = [...new Set(rows.map(row => row.source).filter(Boolean))].sort();
    if (sources.join('|') !== trafficState.sources.join('|')) {
      const select = $('#trafficSource');
      const current = select.value;
      select.innerHTML = '<option value="">Alle</option>' + sources.map(source => `<option>${escapeHtml(source)}</option>`).join('');
      if (sources.includes(current)) select.value = current;
      trafficState.sources = sources;
    }
  }

  async function poll() {
    if (trafficState.loading) return;
    trafficState.loading = true;
    try {
      const response = await fetch(`/api/traffic?after=${trafficState.lastId}&limit=2000`);
      const data = await response.json();
      if (!data.ok) return;
      // Server wurde geleert oder neu gestartet
      if (data.summary.last_id < trafficState.lastId) { trafficState.rows = []; trafficState.lastId = 0; }
      if (data.records.length) {
        trafficState.rows.push(...data.records);
        if (trafficState.rows.length > MAX_ROWS) trafficState.rows.splice(0, trafficState.rows.length - MAX_ROWS);
        trafficState.lastId = data.records[data.records.length - 1].id;
      }
      trafficState.summary = data.summary;
      updateRecordingState(data.summary.enabled);
      const visible = $('#tab-traffic').classList.contains('active');
      if (data.records.length && (visible ? $('#trafficFollow').checked : true)) render();
      else if (data.records.length) renderStats();
    } catch (_) {
      // lokaler Server kurz nicht erreichbar – beim nächsten Durchlauf erneut
    } finally {
      trafficState.loading = false;
    }
  }

  function updateRecordingState(enabled) {
    $('#trafficState').textContent = enabled ? 'Aufzeichnung läuft' : 'Aufzeichnung pausiert';
    $('#trafficPauseBtn').textContent = enabled ? 'Pausieren' : 'Fortsetzen';
    $('#trafficState').classList.toggle('paused', !enabled);
  }

  function exportUrl(kind) {
    const f = filters();
    const params = new URLSearchParams();
    Object.entries(f).forEach(([key, val]) => { if (val !== '') params.set(key, val); });
    return `/api/traffic/export.${kind}?${params.toString()}`;
  }

  function download(kind) {
    const f = filters();
    const count = trafficState.rows.filter(row => matches(row, f) && row.status !== 'info').length;
    if (!count) { toast('Keine Telegramme für den Export vorhanden.', true); return; }
    const link = document.createElement('a');
    link.href = exportUrl(kind);
    link.download = '';
    document.body.appendChild(link);
    link.click();
    link.remove();
    toast(kind === 'pcapng' ? `${count} Telegramme für Wireshark exportiert.` : `${count} Telegramme als CSV exportiert.`);
  }

  // ---------------------------------------------------------------- Mithören

  async function loadPorts() {
    const select = $('#snifferPort');
    const previous = select.value || $('#serialPort')?.value || '';
    try {
      const data = await (await fetch('/api/serial-ports')).json();
      const ports = data.ports || [];
      select.innerHTML = ports.length
        ? ports.map(port => `<option value="${escapeHtml(port.device)}">${escapeHtml(port.device)}${port.chip ? ` · ${escapeHtml(port.chip)}` : port.description ? ` · ${escapeHtml(port.description)}` : ''}</option>`).join('')
        : '<option value="">Kein COM-Port gefunden</option>';
      if (previous && ports.some(port => port.device === previous)) select.value = previous;
      if (!data.available) showSnifferError(data.hint);
    } catch (error) {
      showSnifferError(`Schnittstellen konnten nicht gelesen werden: ${error.message}`);
    }
  }

  function showSnifferError(message) {
    const box = $('#snifferError');
    box.textContent = message || '';
    box.classList.toggle('hidden', !message);
  }

  function renderSniffer(status) {
    trafficState.sniffer = status;
    const running = Boolean(status?.running);
    const button = $('#snifferBtn');
    button.querySelector('span').textContent = running ? 'Mithören stoppen' : 'Mithören starten';
    button.classList.toggle('danger', running);
    ['#snifferPort', '#snifferBaud', '#snifferFormat', '#snifferTimeout', '#snifferRefreshBtn'].forEach(id => { $(id).disabled = running; });
    const chip = $('#snifferChip');
    chip.textContent = running ? `Hört mit · ${status.settings.port}` : 'Gestoppt';
    chip.classList.toggle('live', running);
    if (status?.error) showSnifferError(status.error);
    const stats = status?.stats;
    const hasData = stats && (stats.bytes || running);
    $('#snifferStats').classList.toggle('hidden', !hasData);
    $('#snifferUnitsWrap').classList.toggle('hidden', !(stats && stats.units.length));
    if (!hasData) return;
    const seconds = stats.seconds;
    const runtime = seconds >= 60 ? `${Math.floor(seconds / 60)} min ${seconds % 60} s` : `${seconds} s`;
    const tiles = [
      ['Laufzeit', runtime, ''],
      ['Frames', stats.frames, ''],
      ['Anfragen', stats.requests, ''],
      ['Antworten', stats.responses, ''],
      ['Exceptions', stats.exceptions, stats.exceptions ? 'warn' : ''],
      ['Ohne Antwort', stats.no_response, stats.no_response ? 'bad' : ''],
      ['CRC-Fehler', stats.crc_errors, stats.crc_errors ? 'bad' : ''],
      ['Störbytes', stats.noise_bytes, stats.noise_bytes ? 'bad' : ''],
      ['Buslast', stats.bus_load_percent === null ? '–' : `${String(stats.bus_load_percent).replace('.', ',')} %`, ''],
    ];
    $('#snifferStats').innerHTML = tiles.map(([label, val, cls]) => `<div class="${cls}"><small>${label}</small><strong>${val}</strong></div>`).join('');
    $('#snifferUnits').innerHTML = stats.units.map(unit => {
      const quote = unit.requests ? Math.round(unit.responses / unit.requests * 100) : null;
      const cls = quote === null ? '' : quote >= 98 ? 'good' : quote >= 80 ? 'warn-text' : 'bad-text';
      return `<tr><td><strong>${unit.unit}</strong></td><td>${unit.requests}</td><td>${unit.responses}</td><td>${unit.exceptions}</td><td>${unit.no_response}</td><td class="${cls}">${quote === null ? '–' : `${quote} %`}</td></tr>`;
    }).join('');
  }

  async function refreshSniffer() {
    try {
      const data = await (await fetch('/api/sniffer')).json();
      if (data.ok) renderSniffer(data);
    } catch (_) { /* nächster Durchlauf */ }
  }

  async function toggleSniffer() {
    const button = $('#snifferBtn');
    showSnifferError('');
    try {
      if (trafficState.sniffer?.running) {
        renderSniffer(await api('/api/sniffer/stop', {}, button));
        toast('Mithören gestoppt.');
        return;
      }
      const port = $('#snifferPort').value;
      if (!port) { toast('Bitte zuerst die Schnittstelle des USB-RS485-Adapters wählen.', true); return; }
      const status = await api('/api/sniffer/start', {
        connection: { serial_port: port, baudrate: Number($('#snifferBaud').value), data_format: $('#snifferFormat').value },
        response_timeout_ms: Number($('#snifferTimeout').value),
      }, button);
      renderSniffer(status);
      $('#trafficSource').value = '';
      toast(`Hört an ${port} mit – der Adapter sendet nichts.`);
    } catch (error) {
      showSnifferError(error.message);
    }
  }

  // ---------------------------------------------------------------- Ereignisse

  $('#trafficRows').addEventListener('click', event => {
    const row = event.target.closest('.traffic-row');
    if (!row) return;
    const id = Number(row.dataset.id);
    if (trafficState.expanded.has(id)) trafficState.expanded.delete(id); else trafficState.expanded.add(id);
    render();
  });
  $('#trafficStats').addEventListener('click', event => {
    const tile = event.target.closest('[data-stat]');
    if (!tile) return;
    const map = { OK: 'ok', Exceptions: 'exception', 'Keine Antwort': 'timeout', 'CRC / Störung': 'problems', Gesamt: '' };
    if (tile.dataset.stat in map) { $('#trafficStatus').value = map[tile.dataset.stat]; render(); }
  });
  ['#trafficUnit', '#trafficText'].forEach(id => $(id).addEventListener('input', render));
  ['#trafficFc', '#trafficStatus', '#trafficSource', '#trafficFollow'].forEach(id => $(id).addEventListener('change', render));
  $('#trafficPauseBtn').addEventListener('click', async () => {
    const enabled = !(trafficState.summary?.enabled ?? true);
    const data = await api('/api/traffic/recording', { enabled }, $('#trafficPauseBtn'));
    trafficState.summary = data.summary;
    updateRecordingState(data.summary.enabled);
  });
  $('#trafficClearBtn').addEventListener('click', async () => {
    await api('/api/traffic/clear', {}, $('#trafficClearBtn'));
    trafficState.rows = []; trafficState.lastId = 0; trafficState.expanded.clear();
    render();
  });
  $('#trafficCsvBtn').addEventListener('click', () => download('csv'));
  $('#trafficPcapBtn').addEventListener('click', () => download('pcapng'));
  $('#snifferBtn').addEventListener('click', toggleSniffer);
  $('#snifferRefreshBtn').addEventListener('click', loadPorts);
  // Reiter wird sichtbar – egal ob über die Seitenleiste, die Startübersicht oder die Kurzanleitung
  const onShow = [];
  new MutationObserver(() => {
    if ($('#tab-traffic').classList.contains('active')) onShow.forEach(fn => fn());
  }).observe($('#tab-traffic'), { attributes: true, attributeFilter: ['class'] });
  onShow.push(() => { render(); refreshSniffer(); if (!$('#snifferPort').options.length) loadPorts(); });

  // Baudrate und Format von der Verbindungsseite übernehmen, solange nicht gemithört wird
  function syncFromConnection() {
    if (trafficState.sniffer?.running) return;
    const baud = $('#baudrate')?.value; const format = $('#dataFormat')?.value;
    if (baud) $('#snifferBaud').value = baud;
    if (format) $('#snifferFormat').value = format;
  }
  ['#baudrate', '#dataFormat'].forEach(id => $(id)?.addEventListener('change', syncFromConnection));
  syncFromConnection();

  // Einmaliger Hinweis nach dem Update: «NEU» am Reiter, bis er zum ersten Mal geöffnet wurde
  const NEW_KEY = 'cko-modbus-seen-traffic';
  let seenTraffic = false;
  try { seenTraffic = localStorage.getItem(NEW_KEY) === '1'; } catch (_) {}
  const navTraffic = document.querySelector('.nav-item[data-tab="traffic"]');
  if (!seenTraffic && navTraffic) {
    navTraffic.classList.add('is-new');
    navTraffic.insertAdjacentHTML('beforeend', '<em class="new-badge nav-new">NEU</em>');
    onShow.push(() => {
      navTraffic.classList.remove('is-new');
      navTraffic.querySelector('.nav-new')?.remove();
      try { localStorage.setItem(NEW_KEY, '1'); } catch (_) {}
    });
  }

  trafficState.timer = setInterval(() => {
    poll();
    if ($('#tab-traffic').classList.contains('active') || trafficState.sniffer?.running) refreshSniffer();
  }, 1000);
  poll();
  refreshSniffer();
  window.CKO_TRAFFIC = { render, poll, state: trafficState };
}());
