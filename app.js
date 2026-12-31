(() => {
  'use strict';

  const STATUSES = ['Accessible', 'Inaccessible', 'Not found', 'Error', 'Redirect'];
  // Sort order for the Status column: problems first.
  const STATUS_RANK = { 'Inaccessible': 0, 'Not found': 1, 'Error': 2, 'Redirect': 3, 'Accessible': 4 };
  const PAGE_SIZE = 100;
  const TREND_POINTS = 12;
  const LATEST_PATHS = ['data/latest.json', '../results/latest.json'];
  const HISTORY_PATHS = ['data/history.json', '../results/history/index.json'];

  const slug = (s) => s.toLowerCase().replace(/\s+/g, '-');
  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = v;
      else node.setAttribute(k, v === true ? '' : v);
    }
    for (const child of children) {
      if (child === null || child === undefined) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function svg(tag, attrs = {}) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    return node;
  }

  const fmtInt = (n) => (n ?? 0).toLocaleString();
  const pct = (n, total) => (total ? ((n / total) * 100).toFixed(1) : '0.0') + '%';
  const shortSha = (sha) => (sha || '').slice(0, 10);

  function fmtDate(iso, withTime = true) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return withTime
      ? d.toLocaleString(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' })
      : d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
  }

  async function fetchFirst(paths) {
    for (const path of paths) {
      try {
        const res = await fetch(path, { cache: 'no-store' });
        if (res.ok) return await res.json();
      } catch (_) { /* try next path */ }
    }
    return null;
  }

  const state = {
    meta: null,
    rows: [],
    filtered: [],
    statuses: new Set(STATUSES),
    locale: '',
    partial: '',
    search: '',
    sort: { key: 'status', dir: 1 },
    page: 0,
  };

  const link = (href, label) => (href ? el('a', { href, target: '_blank', rel: 'noopener noreferrer' }, label) : '');

  const COLUMNS = [
    { key: 'status', label: 'Status', cls: '', value: (r) => STATUS_RANK[r.status] ?? 9,
      render: (r) => el('span', { class: 'status' }, el('span', { class: `swatch ${slug(r.status)}`, 'aria-hidden': 'true' }),
        r.status, r.partial_gate ? el('small', {}, ' partial') : null) },
    { key: 'link_url', label: 'Link URL', cls: 'url', value: (r) => r.link_url, render: (r) => link(r.link_url, r.link_url) },
    { key: 'source_file', label: 'Source file', cls: 'path', value: (r) => `${r.source_file}\u0000${String(r.line_number).padStart(8, '0')}`,
      render: (r) => link(r.source_url, `${r.source_file}:${r.line_number}`) },
    { key: 'source_page_count', label: 'Source pages', cls: 'num', value: (r) => r.source_page_count, render: (r) => fmtInt(r.source_page_count) },
    { key: 'final_url', label: 'Final URL', cls: 'url', value: (r) => (r.status === 'Redirect' ? r.final_url || '' : ''),
      render: (r) => (r.status === 'Redirect' && r.final_url ? link(r.final_url, r.final_url) : '') },
    { key: 'http_status', label: 'HTTP', cls: 'num', value: (r) => r.http_status ?? -1, render: (r) => r.http_status ?? '' },
    { key: 'load_ms', label: 'Load ms', cls: 'num', value: (r) => r.load_ms ?? -1, render: (r) => fmtInt(r.load_ms) },
    { key: 'error_message', label: 'Error', cls: 'err', value: (r) => r.error_message || '', render: (r) => r.error_message || '' },
    { key: 'checked_at', label: 'Checked at', cls: 'when', value: (r) => r.checked_at || '', render: (r) => el('time', { datetime: r.checked_at }, fmtDate(r.checked_at)) },
  ];

  function renderHeader(meta) {
    const items = [
      ['Commit', link(meta.commit_url, el('code', {}, shortSha(meta.commit_sha)))],
      ['Branch', meta.default_branch],
      ['Committed', fmtDate(meta.commit_date)],
      ['Scanned', fmtDate(meta.scan_date)],
      ['Unique links', fmtInt(meta.total_unique_links)],
      ['Occurrences', fmtInt(meta.total_occurrences)],
    ];
    $('run-meta').replaceChildren(...items.map(([dt, dd]) => el('div', {}, el('dt', {}, dt), el('dd', {}, dd))));

    const banners = [];
    if (meta.limited) banners.push(`Test run: only the first ${fmtInt(meta.limited)} unique links were checked.`);
    if (!meta.selector_verified) banners.push('The article body selector has not been confirmed against a public article yet, so Accessible and Inaccessible counts may be wrong.');
    $('banners').replaceChildren(...banners.map((text) => el('p', { class: 'banner', role: 'note' }, text)));
  }

  function renderSummary(meta) {
    const total = meta.total_unique_links || 0;
    const counts = meta.counts || {};
    const strip = $('strip');
    strip.replaceChildren(...STATUSES.filter((s) => counts[s] > 0).map((s) =>
      el('span', { class: slug(s), style: `flex-grow:${counts[s]}`, title: `${s}: ${fmtInt(counts[s])} (${pct(counts[s], total)})` })));
    strip.setAttribute('aria-label', STATUSES.map((s) => `${s} ${pct(counts[s] || 0, total)}`).join(', '));

    const cards = STATUSES.map((s) => el('li', { class: slug(s) },
      el('div', { class: 'label' }, s),
      el('div', { class: 'value' }, fmtInt(counts[s] || 0), el('span', { class: 'pct' }, pct(counts[s] || 0, total)))));
    const accessible = counts.Accessible || 0;
    cards.push(el('li', { class: 'partial' },
      el('div', { class: 'label' }, 'Partially gated (of Accessible)'),
      el('div', { class: 'value' }, fmtInt(meta.partial_gate_count || 0), el('span', { class: 'pct' }, pct(meta.partial_gate_count || 0, accessible)))));
    $('cards').replaceChildren(...cards);
  }

  function renderFilterControls() {
    $('status-options').replaceChildren(...STATUSES.map((s) => {
      const box = el('input', { type: 'checkbox', value: s, checked: state.statuses.has(s) });
      box.addEventListener('change', () => {
        if (box.checked) state.statuses.add(s); else state.statuses.delete(s);
        applyFilters();
      });
      return el('label', {}, box, el('span', { class: `swatch ${slug(s)}`, 'aria-hidden': 'true' }), s);
    }));

    const locales = [...new Set(state.rows.map((r) => r.locale_hint || 'default'))].sort();
    $('f-locale').replaceChildren(el('option', { value: '' }, 'All locales'), ...locales.map((l) => el('option', { value: l }, l)));
    $('f-locale').addEventListener('change', (e) => { state.locale = e.target.value; applyFilters(); });
    $('f-partial').addEventListener('change', (e) => { state.partial = e.target.value; applyFilters(); });

    let timer = null;
    $('f-search').addEventListener('input', (e) => {
      clearTimeout(timer);
      timer = setTimeout(() => { state.search = e.target.value.trim().toLowerCase(); applyFilters(); }, 150);
    });

    $('reset').addEventListener('click', () => {
      state.statuses = new Set(STATUSES);
      state.locale = state.partial = state.search = '';
      $('f-locale').value = '';
      $('f-partial').value = '';
      $('f-search').value = '';
      renderFilterControlsChecks();
      applyFilters();
    });
    $('export').addEventListener('click', exportCsv);
  }

  function renderFilterControlsChecks() {
    for (const box of $('status-options').querySelectorAll('input[type=checkbox]')) box.checked = state.statuses.has(box.value);
  }

  function renderTableHead() {
    $('thead-row').replaceChildren(...COLUMNS.map((col) => {
      const sorted = state.sort.key === col.key;
      const btn = el('button', { type: 'button' }, col.label);
      btn.addEventListener('click', () => {
        state.sort = { key: col.key, dir: sorted ? -state.sort.dir : 1 };
        sortRows();
        state.page = 0;
        renderTableHead();
        renderTable();
      });
      return el('th', { scope: 'col', class: col.cls === 'num' ? 'num' : null,
        'aria-sort': sorted ? (state.sort.dir === 1 ? 'ascending' : 'descending') : 'none' }, btn);
    }));
  }

  function sortRows() {
    const col = COLUMNS.find((c) => c.key === state.sort.key) || COLUMNS[0];
    const dir = state.sort.dir;
    state.filtered.sort((a, b) => {
      const va = col.value(a), vb = col.value(b);
      const cmp = typeof va === 'number' && typeof vb === 'number' ? va - vb : String(va).localeCompare(String(vb));
      return cmp * dir || a._order - b._order;
    });
  }

  function applyFilters() {
    const q = state.search;
    state.filtered = state.rows.filter((r) =>
      state.statuses.has(r.status) &&
      (!state.locale || (r.locale_hint || 'default') === state.locale) &&
      (!state.partial || (state.partial === 'yes') === Boolean(r.partial_gate)) &&
      (!q || r._search.includes(q)));
    sortRows();
    state.page = 0;
    renderTable();
  }

  function renderTable() {
    const total = state.filtered.length;
    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    state.page = Math.min(state.page, pages - 1);
    const start = state.page * PAGE_SIZE;
    const slice = state.filtered.slice(start, start + PAGE_SIZE);

    $('tbody').replaceChildren(...slice.map((r) => el('tr', {}, ...COLUMNS.map((col) => el('td', { class: col.cls || null }, col.render(r))))));
    if (!slice.length) {
      $('tbody').replaceChildren(el('tr', {}, el('td', { colspan: COLUMNS.length }, 'No links match these filters. Widen the status or locale filters, or clear the search.')));
    }
    $('count').textContent = `Showing ${fmtInt(total ? start + 1 : 0)}–${fmtInt(start + slice.length)} of ${fmtInt(total)} occurrences (${fmtInt(state.rows.length)} total).`;

    const prev = el('button', { type: 'button', disabled: state.page === 0 }, 'Previous page');
    const next = el('button', { type: 'button', disabled: state.page >= pages - 1 }, 'Next page');
    prev.addEventListener('click', () => { state.page -= 1; renderTable(); });
    next.addEventListener('click', () => { state.page += 1; renderTable(); });
    $('pager').replaceChildren(prev, el('span', {}, `Page ${state.page + 1} of ${pages}`), next);
  }

  function csvCell(value) {
    const s = value === null || value === undefined ? '' : String(value);
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  }

  function exportCsv() {
    const fields = ['status', 'partial_gate', 'link_url', 'normalized_url', 'link_text', 'source_file', 'line_number',
      'source_url', 'source_page_count', 'locale_hint', 'final_url', 'http_status', 'load_ms', 'error_message', 'checked_at'];
    const lines = [fields.join(',')];
    for (const r of state.filtered) lines.push(fields.map((f) => csvCell(r[f])).join(','));
    const blob = new Blob(['\ufeff' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = el('a', { href: url, download: `kb-links-${shortSha(state.meta.commit_sha)}-${(state.meta.scan_date || '').slice(0, 10)}.csv` });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function renderTrend(history) {
    const entries = (history || []).slice().sort((a, b) => a.scan_date.localeCompare(b.scan_date)).slice(-TREND_POINTS);
    const chartBox = $('trend-chart');
    const table = $('trend-table');

    if (!entries.length) {
      chartBox.replaceChildren(el('p', { class: 'note' }, 'The trend appears after the first full scan is saved to history.'));
      table.parentElement.hidden = true;
      return;
    }

    if (entries.length >= 2) {
      const W = 720, H = 220, L = 48, R = 16, T = 12, B = 32;
      const max = Math.max(1, ...entries.flatMap((e) => STATUSES.map((s) => e.counts[s] || 0)));
      const x = (i) => L + (i * (W - L - R)) / (entries.length - 1);
      const y = (v) => T + (H - T - B) * (1 - v / max);
      const chart = svg('svg', { viewBox: `0 0 ${W} ${H}`, class: 'chart', role: 'img', 'aria-label': 'Status counts per scan; values are listed in the table below.' });
      for (let g = 0; g <= 4; g += 1) {
        const v = Math.round((max * g) / 4);
        chart.append(svg('line', { class: 'grid', x1: L, x2: W - R, y1: y(v), y2: y(v) }));
        const label = svg('text', { class: 'axis-label', x: L - 8, y: y(v) + 4, 'text-anchor': 'end' });
        label.textContent = v.toLocaleString();
        chart.append(label);
      }
      entries.forEach((e, i) => {
        if (entries.length > 6 && i % 2 && i !== entries.length - 1) return;
        const label = svg('text', { class: 'axis-label', x: x(i), y: H - 10, 'text-anchor': 'middle' });
        label.textContent = fmtDate(e.scan_date, false);
        chart.append(label);
      });
      for (const s of STATUSES) {
        const pts = entries.map((e, i) => `${x(i).toFixed(1)},${y(e.counts[s] || 0).toFixed(1)}`).join(' ');
        chart.append(svg('polyline', { class: `line ${slug(s)}`, points: pts }));
        entries.forEach((e, i) => {
          const dot = svg('circle', { class: `dot ${slug(s)}`, cx: x(i), cy: y(e.counts[s] || 0), r: 3 });
          const tip = svg('title', {});
          tip.textContent = `${s}: ${fmtInt(e.counts[s] || 0)} (${fmtDate(e.scan_date, false)})`;
          dot.append(tip);
          chart.append(dot);
        });
      }
      chartBox.replaceChildren(chart);
    } else {
      chartBox.replaceChildren(el('p', { class: 'note' }, 'The chart appears after two full scans.'));
    }

    const head = el('tr', {}, el('th', { scope: 'col' }, 'Scan date'), el('th', { scope: 'col' }, 'Commit'),
      ...STATUSES.map((s) => el('th', { scope: 'col', class: 'num' }, el('span', { class: 'status' }, el('span', { class: `swatch ${slug(s)}`, 'aria-hidden': 'true' }), s))),
      el('th', { scope: 'col', class: 'num' }, 'Partial gate'), el('th', { scope: 'col', class: 'num' }, 'Unique links'));
    const body = entries.slice().reverse().map((e) => el('tr', {},
      el('td', {}, fmtDate(e.scan_date, false)),
      el('td', {}, el('code', {}, shortSha(e.commit_sha))),
      ...STATUSES.map((s) => el('td', { class: 'num' }, fmtInt(e.counts[s] || 0))),
      el('td', { class: 'num' }, fmtInt(e.partial_gate_count)),
      el('td', { class: 'num' }, fmtInt(e.total_unique_links))));
    table.replaceChildren(el('thead', {}, head), el('tbody', {}, ...body));
  }

  function showLoadError(message) {
    const box = $('load-error');
    box.textContent = message;
    box.hidden = false;
    $('run-meta').replaceChildren(el('div', {}, el('dt', {}, 'Status'), el('dd', {}, 'No results')));
  }

  async function init() {
    const latest = await fetchFirst(LATEST_PATHS);
    if (!latest || !latest.meta || !Array.isArray(latest.occurrences)) {
      showLoadError('No results file found. Run the scan workflow, or for a local preview serve the repository root and open /docs/.');
      return;
    }
    state.meta = latest.meta;
    state.rows = latest.occurrences.map((r, i) => ({
      ...r,
      _order: i,
      _search: `${r.link_url} ${r.normalized_url} ${r.source_file}`.toLowerCase(),
    }));
    state.filtered = state.rows.slice();

    renderHeader(state.meta);
    renderSummary(state.meta);
    renderFilterControls();
    renderTableHead();
    sortRows();
    renderTable();
    renderTrend(await fetchFirst(HISTORY_PATHS));
    $('main').hidden = false;
  }

  init();
})();
