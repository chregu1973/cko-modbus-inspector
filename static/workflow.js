// Arbeitsablauf sichtbar machen: Überblick, erledigte Schritte in der Seitenleiste und «Weiter» am Seitenende.
(() => {
  const STEPS = [
    {tab: 'products', title: 'Gerät & Profil', optional: 'optional – es geht auch ohne Geräteauswahl',
      what: 'Bekanntes Gerät aus der Bibliothek oder dem Nachschlagewerk wählen, um dessen Register gleich zu nutzen.',
      next: 'Ohne Geräteauswahl einfach weiter: Netzwerk-Scan – oder direkt zu Schritt 03 «Verbindung», wenn die IP-Adresse bekannt ist.'},
    {tab: 'network', title: 'Netzwerk-Scan', optional: 'optional, wenn die IP-Adresse bekannt ist oder bei RTU über USB', what: 'Modbus-Geräte im Netz finden.',
      next: 'In der Trefferliste «Verwenden» klicken – das Gerät wird in Schritt 03 übernommen und verbunden.'},
    {tab: 'connection', title: 'Verbindung', what: 'Gerät im Netz (TCP) oder RS485-Zähler über USB-Adapter verbinden – bei RTU findet die automatische Suche Baudrate, Format und Adresse.',
      next: 'Wenn «erreichbar» bzw. «geöffnet» erscheint: in Schritt 04 die Unit-ID ermitteln. Hat die RTU-Suche den Zähler gefunden, direkt zu Schritt 06 «Decoder» oder das Gerät im Nachschlagewerk wählen.'},
    {tab: 'units', title: 'Unit-IDs', what: 'Herausfinden, unter welcher ID das Gerät antwortet.',
      next: 'Bei der gefundenen ID «Register suchen» klicken. Ist die Registerliste bekannt, direkt zu Schritt 06 «Decoder».'},
    {tab: 'finder', title: 'Register-Finder', optional: 'optional, wenn die Registerliste bekannt ist', what: 'Belegte Register in einem Bereich suchen.',
      next: 'Einen Treffer anklicken – er wird in Schritt 06 «Decoder» gelesen und entschlüsselt.'},
    {tab: 'decoder', title: 'Decoder', what: 'Register lesen und die passende Interpretation (Datentyp, Reihenfolge, Faktor) finden.',
      next: 'Bei der plausiblen Interpretation «+ Monitor» klicken – der Datenpunkt landet in Schritt 07.'},
    {tab: 'monitor', title: 'Live-Monitor & Profil', what: 'Datenpunkte live prüfen, als Profil speichern und für die Visu exportieren.',
      next: 'Fertig: Profil speichern und bei Bedarf als Visu-CSV exportieren.'},
  ];
  const done = new Set();

  function markDone(tab) {
    if (done.has(tab)) return;
    done.add(tab);
    const button = document.querySelector(`.nav-item[data-tab="${tab}"]`);
    if (button) { button.classList.add('done'); button.title = 'Erledigt'; }
    document.querySelectorAll(`[data-step-status="${tab}"]`).forEach((element) => { element.textContent = '✓ erledigt'; element.classList.add('ok'); });
    document.querySelectorAll(`[data-overview-step="${tab}"]`).forEach((element) => element.classList.add('done'));
  }

  // Erfolgreiche Anfragen erkennen, ohne die bestehende Logik anzufassen
  const RULES = [
    [/^\/api\/profile-library\/[^/]+$/, 'products'],
    [/^\/api\/network-scan$/, 'network'],
    [/^\/api\/connect$/, 'connection'],
    [/^\/api\/rtu-probe$/, 'connection', (data) => (data.found || []).length > 0],
    [/^\/api\/unit-scan$/, 'units', (data) => (data.found || []).length > 0],
    [/^\/api\/register-scan$/, 'finder'],
    [/^\/api\/read$/, 'decoder'],
    [/^\/api\/poll$/, 'monitor'],
  ];
  const originalFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const response = await originalFetch(input, init);
    try {
      const path = new URL(typeof input === 'string' ? input : input.url, window.location.href).pathname;
      const rule = RULES.find(([pattern]) => pattern.test(path));
      if (rule && response.ok) {
        response.clone().json().then((data) => {
          if (data && data.ok !== false && (!rule[2] || rule[2](data))) markDone(rule[1]);
        }).catch(() => {});
      }
    } catch (_) { /* Ablaufanzeige darf nie eine Abfrage stören */ }
    return response;
  };

  function goTo(tab) {
    if (typeof selectTab === 'function') selectTab(tab);
    window.scrollTo({top: 0, behavior: 'smooth'});
    document.querySelector('.workspace')?.scrollTo({top: 0, behavior: 'smooth'});
  }

  function renderOverview() {
    const page = document.getElementById('tab-products');
    const heading = page?.querySelector('.page-heading');
    if (!heading) return;
    const box = document.createElement('div');
    box.className = 'workflow-overview';
    box.innerHTML = `<strong>So gehst du vor <button type="button" class="link-button" data-open-help>Bebilderte Anleitung öffnen →</button> <button type="button" class="link-button" data-open-rtu>RS485-Zähler über USB in Betrieb nehmen →</button> <button type="button" class="link-button" data-open-traffic>Fehlersuche: Telegramme &amp; Bus-Mithören <em class="new-badge">NEU</em></button></strong><ol>${STEPS.map((step, index) => `
      <li><button type="button" data-overview-step="${step.tab}"><span>${String(index + 1).padStart(2, '0')}</span>
      <b>${step.title}</b><small>${step.what}${step.optional ? ` <em>(${step.optional})</em>` : ''}</small></button></li>`).join('')}</ol>`;
    box.addEventListener('click', (event) => {
      if (event.target.closest('[data-open-help]')) { window.openHelp?.(0); return; }
      if (event.target.closest('[data-open-rtu]')) { window.openHelp?.(0, 'rtu'); return; }
      if (event.target.closest('[data-open-traffic]')) { goTo('traffic'); return; }
      const button = event.target.closest('[data-overview-step]');
      if (button) goTo(button.dataset.overviewStep);
    });
    heading.after(box);
  }

  function renderFooters() {
    STEPS.forEach((step, index) => {
      const page = document.getElementById(`tab-${step.tab}`);
      if (!page) return;
      const following = STEPS[index + 1];
      const footer = document.createElement('div');
      footer.className = 'step-footer';
      footer.innerHTML = `
        <div class="step-footer-text"><span class="step-status" data-step-status="${step.tab}">○ offen</span>
          <p><b>Nächster Schritt:</b> ${step.next}</p></div>
        <div class="step-footer-actions">
          ${index > 0 ? `<button type="button" class="secondary" data-go="${STEPS[index - 1].tab}">← Schritt ${String(index).padStart(2, '0')}</button>` : ''}
          ${following ? `<button type="button" class="primary" data-go="${following.tab}">Weiter zu Schritt ${String(index + 2).padStart(2, '0')}: ${following.title} →</button>` : ''}
        </div>`;
      footer.addEventListener('click', (event) => {
        const button = event.target.closest('[data-go]');
        if (button) goTo(button.dataset.go);
      });
      page.appendChild(footer);
    });
  }

  function markOptionalHeadings() {
    STEPS.filter((step) => step.optional).forEach((step) => {
      const eyebrow = document.querySelector(`#tab-${step.tab} .page-heading .eyebrow`);
      if (eyebrow && !eyebrow.dataset.optional) {
        eyebrow.dataset.optional = '1';
        eyebrow.insertAdjacentHTML('beforeend', ' <span class="step-optional">· OPTIONAL</span>');
      }
      const nav = document.querySelector(`.nav-item[data-tab="${step.tab}"]`);
      if (nav) nav.title = `Optional: ${step.optional.replace(/^optional[, –-]*\s*/, '')}`;
    });
  }

  // Helles/dunkles Design umschalten; die Wahl bleibt im Browser gespeichert
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const button = document.getElementById('themeToggle');
    if (!button) return;
    const dark = theme === 'dark';
    button.innerHTML = dark ? '<span>☀</span><strong>Helles Design</strong>' : '<span>☾</span><strong>Dunkles Design</strong>';
    button.setAttribute('aria-pressed', String(dark));
    button.title = dark ? 'Zum hellen Design wechseln – besser lesbar bei Sonne oder Spiegelungen' : 'Zum dunklen Design wechseln';
  }
  document.getElementById('themeToggle')?.addEventListener('click', () => {
    const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('cko-modbus-theme', theme); } catch (_) { /* gilt dann bis zum Schliessen */ }
    applyTheme(theme);
  });
  applyTheme(document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light');

  // Update-Prüfung beim Start (abschaltbar)
  const UPDATE_STORE = 'cko-modbus-update-check';
  const updateEnabled = () => { try { return localStorage.getItem(UPDATE_STORE) !== 'off'; } catch (_) { return true; } };
  async function checkForUpdate() {
    const banner = document.getElementById('updateBanner');
    if (!banner) return;
    banner.hidden = true;
    if (!updateEnabled()) return;
    try {
      const result = await (await originalFetch('/api/update-check')).json();
      if (result.update_available) {
        document.getElementById('updateBannerText').textContent = `Version ${result.latest} verfügbar`;
        banner.title = `Installiert: ${result.current} · Neu: ${result.latest} – Setup über die bestehende Installation ausführen, Profile bleiben erhalten.`;
        banner.hidden = false;
      }
    } catch (_) { /* ohne Internet keine Meldung */ }
  }
  const updateToggle = document.getElementById('updateCheckToggle');
  if (updateToggle) {
    updateToggle.checked = updateEnabled();
    updateToggle.addEventListener('change', () => {
      try { localStorage.setItem(UPDATE_STORE, updateToggle.checked ? 'on' : 'off'); } catch (_) { /* gilt bis zum Schliessen */ }
      checkForUpdate();
    });
  }
  checkForUpdate();

  renderOverview();
  renderFooters();
  markOptionalHeadings();
  document.getElementById('newProductBtn')?.addEventListener('click', () => {
    if (document.getElementById('newProductName')?.value.trim()) markDone('products');
  });
})();
