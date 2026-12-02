/* MaxxiCharge tariff planner panel.
   Renders the server-generated dashboard HTML into a shadow root and
   bridges the existing review forms and a collapsible settings editor
   to the admin-only maxxi_tariff_planner/panel websocket command. */

const WS_TYPE = 'maxxi_tariff_planner/panel';
const CSS_URL = '/maxxi-tariff-planner-assets/dashboard.css?v=1.0.0-rc2';

class MaxxiTariffPlannerPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._hass = null;
    this._state = null;
    this._busy = false;
    this._dirty = new Set();
  }

  set hass(value) {
    this._hass = value;
    if (this.isConnected && !this._state && !this._busy) {
      this.refresh();
    }
  }

  connectedCallback() {
    if (this._hass) {
      this.refresh();
    }
  }

  async _call(payload) {
    return this._hass.callWS({ type: WS_TYPE, ...payload });
  }

  _confirmDiscard() {
    return window.confirm(
      'Unsaved configuration edits will be discarded. Continue?'
    );
  }

  async refresh() {
    if (this._busy || !this._hass) return;
    if (this._dirty.size && !this._confirmDiscard()) return;
    this._busy = true;
    try {
      const state = await this._call({ action: 'read' });
      this._state = state;
      this._dirty.clear();
      this._render(state);
    } catch (error) {
      this._showError('The planner panel data is unavailable.');
    } finally {
      this._busy = false;
    }
  }

  _showError(message) {
    const root = this.shadowRoot;
    if (root.querySelector('.panel-error')) return;
    const alert = document.createElement('div');
    alert.className = 'panel-error';
    alert.style.cssText = 'padding:1rem;color:var(--error-color,var(--primary-text-color,#212121));font-family:var(--ha-font-family-body,sans-serif)';
    alert.textContent = message;
    root.appendChild(alert);
  }

  _render(state) {
    const root = this.shadowRoot;
    const attemptsOpen = root.querySelector('.mtp-attempts')?.open ?? false;
    root.innerHTML = '';
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = CSS_URL;
    root.appendChild(link);
    const style = document.createElement('style');
    style.textContent = `
      :host {
        display: block;
        --ink: var(--primary-text-color, #212121);
        --paper: var(--primary-background-color, #f5f5f5);
        --mtp-card: var(--ha-card-background, var(--card-background-color, var(--paper)));
        --mtp-accent: var(--primary-color, #00768f);
        --green: var(--secondary-text-color, var(--ink));
        --line: var(--divider-color, color-mix(in srgb, var(--ink) 22%, transparent));
        --amber: color-mix(in srgb, var(--ink) 75%, #d98a24);
        --lime: var(--mtp-accent);
        --mtp-action: color-mix(in srgb, var(--mtp-accent) 18%, var(--mtp-card));
        --mtp-pv: var(--amber);
        --mtp-stored: color-mix(in srgb, var(--ink) 65%, #1995b0);
        --mtp-charge: color-mix(in srgb, var(--mtp-accent) 20%, var(--mtp-card));
        --mtp-hold: color-mix(in srgb, #d98a24 19%, var(--mtp-card));
        --ui: var(--ha-font-family-body, 'Trebuchet MS', sans-serif);
        --display: var(--ui);
        color: var(--ink);
        font-family: var(--ui);
        font-variant-numeric: tabular-nums;
        line-height: 1.5;
      }
      .panel, .metric, .notice { background: var(--mtp-card); color: var(--ink); }
      .panel, .metric { box-shadow: var(--ha-card-box-shadow, none); }
      .notice { border-left-color: var(--mtp-accent); }
      .panel :is(h2, h3, summary) { color: var(--ink); }
      button { background: var(--mtp-card); color: var(--ink); border-color: var(--line); }
      button.primary, .badge.auto { background: var(--mtp-action); color: var(--ink); }
      button:disabled { background: var(--paper); color: var(--disabled-text-color, var(--green)); }
      :is(textarea, input[type='number']), details.editor textarea {
        background: var(--paper);
        color: var(--ink);
        border: 1px solid var(--line);
        border-radius: 6px;
        padding: .5rem;
      }
      input[type='checkbox'] { accent-color: var(--mtp-accent); }
      .mode.charge { background: var(--mtp-charge); color: var(--ink); }
      .mode.hold { background: var(--mtp-hold); color: var(--ink); border-color: var(--line); }
      .chart-step { stroke: var(--mtp-accent); }
      .chart-band.charge { fill: var(--mtp-charge); }
      .chart-band.hold { fill: var(--mtp-hold); }
      .chart-solar.pv-forecast { stroke: var(--mtp-pv); }
      .chart-solar.pv-stored { stroke: var(--mtp-stored); }
      .chart-solar-tick { fill: var(--mtp-stored); }
      .swatch.price { background: var(--mtp-accent); }
      .swatch.charge { background: var(--mtp-charge); border-color: var(--mtp-accent); }
      .swatch.hold { background: var(--mtp-hold); border-color: var(--amber); }
      .swatch.pv-forecast { border-top-color: var(--mtp-pv); }
      .swatch.pv-stored { border-top-color: var(--mtp-stored); }
      .mtp-bar { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin: 0 0 8px; }
      .mtp-bar button { font: inherit; padding: 6px 14px; }
      .mtp-meta { font-size: .85rem; color: var(--green); }
      .mtp-settings, .mtp-attempts { margin: 0 0 16px; padding: 12px 16px; }
      .mtp-settings summary, .mtp-attempts summary { font-weight: 600; }
      .mtp-field { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 10px 0; }
      .mtp-field label { min-width: min(220px, 100%); }
      .mtp-field input[type='number'] { width: 6rem; font: inherit; }
      textarea.mtp-json { width: 100%; min-height: 14rem; font: .85rem var(--ha-font-family-code, monospace); }
      .mtp-json-title { margin: 14px 0 4px; font-weight: 600; }
      .mtp-error { color: var(--error-color, var(--ink)); margin: 8px 0; }
    `;
    root.appendChild(style);

    const bar = document.createElement('div');
    bar.className = 'mtp-bar';
    const refresh = document.createElement('button');
    refresh.type = 'button';
    refresh.textContent = 'Refresh';
    refresh.addEventListener('click', () => this.refresh());
    bar.appendChild(refresh);
    const meta = document.createElement('span');
    meta.className = 'mtp-meta';
    meta.textContent =
      `Target ${state.target} — draft: ${state.status} — ` +
      `recorder: ${state.record_status} — worker: ${state.worker_status}`;
    bar.appendChild(meta);

    const doc = new DOMParser().parseFromString(state.html, 'text/html');
    const main = doc.querySelector('main');
    const host = main
      ? root.appendChild(document.importNode(main, true))
      : root;
    host.insertBefore(bar, host.firstChild);
    host.querySelectorAll('form').forEach((form) => {
      form.addEventListener('submit', (event) => this._submit(event));
    });
    host.appendChild(this._recentAttempts(state.recent_attempts ?? [], attemptsOpen));
    host.appendChild(this._settings(state));
  }

  _recentAttempts(attempts, open) {
    const details = document.createElement('details');
    details.className = 'panel mtp-attempts';
    details.open = open;
    const summary = document.createElement('summary');
    summary.textContent = 'Recent draft attempts';
    details.appendChild(summary);
    if (!attempts.length) {
      const note = document.createElement('p');
      note.textContent = 'No draft attempts recorded yet.';
      details.appendChild(note);
      return details;
    }
    const list = document.createElement('ol');
    for (const attempt of attempts) {
      const item = document.createElement('li');
      item.textContent = `${attempt.attempted_at} · Target ${attempt.target} · ${attempt.outcome}`;
      if (attempt.reason) item.append(` — ${attempt.reason}`);
      list.appendChild(item);
    }
    details.appendChild(list);
    return details;
  }

  _field(id, label, input) {
    const row = document.createElement('div');
    row.className = 'mtp-field';
    const lab = document.createElement('label');
    lab.htmlFor = id;
    lab.textContent = label;
    input.id = id;
    row.appendChild(lab);
    row.appendChild(input);
    return row;
  }

  _settings(state) {
    const details = document.createElement('details');
    details.className = 'panel mtp-settings';
    const summary = document.createElement('summary');
    summary.textContent = 'Planner configuration';
    details.appendChild(summary);
    const note = document.createElement('p');
    note.textContent =
      'All version-3 planner fields can be edited. Transport fields ' +
      '(ha_url, allow_http) are retained on the server. See the ' +
      'integration README for the legal keys and bounds.';
    details.appendChild(note);

    const settings = state.settings;
    const battery = settings.battery || {};
    const pv = settings.pv || {};

    const soc = document.createElement('input');
    soc.type = 'number';
    soc.min = '0';
    soc.max = '100';
    soc.step = '1';
    soc.value = battery.end_soc_target_percent ?? '';
    details.appendChild(
      this._field('mtp-soc', 'End-of-day SOC target (%)', soc)
    );

    const bias = document.createElement('input');
    bias.type = 'number';
    bias.min = '0.01';
    bias.max = '2';
    bias.step = '0.01';
    bias.value = pv.forecast_bias_factor ?? '';
    details.appendChild(
      this._field(
        'mtp-bias',
        'Solar forecast bias factor (>0–2, empty = 1.0)',
        bias,
      )
    );

    const manual = document.createElement('input');
    manual.type = 'checkbox';
    manual.checked = state.manual_apply;
    details.appendChild(
      this._field('mtp-manual', 'Enable manual Apply to the CCU', manual)
    );

    const pending = document.createElement('input');
    pending.type = 'checkbox';
    pending.checked = state.pending_reboot;
    details.appendChild(
      this._field(
        'mtp-pending', 'Enable pending-setting CCU reboot', pending
      )
    );

    const jsonTitle = document.createElement('p');
    jsonTitle.className = 'mtp-json-title';
    jsonTitle.textContent = 'Advanced settings (full JSON)';
    details.appendChild(jsonTitle);
    const json = document.createElement('textarea');
    json.id = 'mtp-json';
    json.className = 'mtp-json';
    json.spellcheck = false;
    json.value = JSON.stringify(settings, null, 2);
    jsonTitle.id = 'mtp-json-title';
    json.setAttribute('aria-labelledby', 'mtp-json-title');
    details.appendChild(json);

    const feedback = document.createElement('p');
    details.appendChild(feedback);

    const save = document.createElement('button');
    save.type = 'button';
    save.textContent = 'Save configuration';
    save.addEventListener('click', () =>
      this._saveSettings(state, { soc, bias, manual, pending, json }, feedback)
    );
    details.appendChild(save);
    for (const [key, el] of Object.entries({ soc, bias, manual, pending, json })) {
      el.addEventListener('input', () => this._dirty.add(key));
    }
    return details;
  }

  async _saveSettings(state, controls, feedback) {
    if (this._busy) return;
    let config;
    try {
      config = JSON.parse(controls.json.value);
    } catch (error) {
      feedback.className = 'mtp-error';
      feedback.textContent = 'The configuration JSON is malformed.';
      return;
    }
    if (typeof config !== 'object' || config === null || Array.isArray(config)) {
      feedback.className = 'mtp-error';
      feedback.textContent = 'The configuration must be a JSON object.';
      return;
    }
    if (this._dirty.has('soc')) {
      const value = controls.soc.value.trim();
      config.battery = { ...(config.battery || {}) };
      if (value === '') delete config.battery.end_soc_target_percent;
      else config.battery.end_soc_target_percent = Number(value);
    }
    if (this._dirty.has('bias')) {
      const value = controls.bias.value.trim();
      config.pv = { ...(config.pv || {}) };
      if (value === '') delete config.pv.forecast_bias_factor;
      else config.pv.forecast_bias_factor = Number(value);
    }
    const manual = controls.manual.checked;
    const pending = controls.pending.checked;
    let confirm = true;
    if (
      (manual && !state.manual_apply) ||
      (pending && !state.pending_reboot)
    ) {
      confirm = window.confirm(
        'Enabling CCU control lets the worker write the reviewed ' +
          'schedule or reboot the CCU for pending settings. Continue?'
      );
      if (!confirm) return;
    }
    this._busy = true;
    try {
      const next = await this._call({
        action: 'settings',
        config,
        manual_apply: manual,
        pending_reboot: pending,
        confirm,
        revision: state.revision,
      });
      this._state = next;
      this._dirty.clear();
      this._render(next);
    } catch (error) {
      feedback.className = 'mtp-error';
      feedback.textContent =
        'Configuration rejected; check values or refresh for changes.';
    } finally {
      this._busy = false;
    }
  }

  async _submit(event) {
    event.preventDefault();
    const form = event.target;
    const submitter = event.submitter;
    const action = submitter && submitter.name === 'action'
      ? submitter.value
      : '';
    const token = form.elements.token ? form.elements.token.value : '';
    if (action === 'auto') {
      await this._send({
        action: 'auto',
        token,
        enable: Boolean(form.elements.auto && form.elements.auto.checked),
      });
      return;
    }
    if (['edit', 'skip', 'apply'].includes(action)) {
      await this._send({
        action,
        token,
        windows: form.elements.windows ? form.elements.windows.value : '',
        target: this._state && this._state.target,
      });
    }
  }

  async _send(payload) {
    if (this._busy) return;
    if (this._dirty.size && !this._confirmDiscard()) return;
    this._busy = true;
    try {
      const next = await this._call(payload);
      this._state = next;
      this._dirty.clear();
      this._render(next);
    } catch (error) {
      this._showError('The panel action was rejected; refresh and retry.');
    } finally {
      this._busy = false;
    }
  }
}

customElements.define('maxxi-tariff-planner-panel', MaxxiTariffPlannerPanel);
