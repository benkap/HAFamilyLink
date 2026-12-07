/* The usage layout and Recorder charts are adapted from noiwid/HAFamilyLink
 * (ee943493ec9a09154c10b40eeb9ef057afa5f8c0). See the bundled UPSTREAM_LICENSE.
 */
(() => {
  const DAY = 86400000;
  const HISTORY_REFRESH = 300000;
  const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);

  function minutes(value) {
    if (value == null || value === "") return null;
    const number = Number(value);
    return Number.isFinite(number) && number >= 0 ? number : null;
  }

  function duration(value) {
    if (value === null) return "—";
    const rounded = Math.round(value);
    const hours = Math.floor(rounded / 60);
    const remainder = rounded % 60;
    return hours ? `${hours} h ${remainder.toString().padStart(2, "0")} min` : `${remainder} min`;
  }

  function calendarDay(key, offset) {
    return new Date(Date.parse(`${key}T00:00:00Z`) + offset * DAY).toISOString().slice(0, 10);
  }

  function timestamp(value) {
    if (typeof value === "number") return value < 1e12 ? value * 1000 : value;
    return Date.parse(value);
  }

  function dailyUsage(rows, ids, days, dateKey) {
    const bySource = ids.map((id) => {
      const totals = new Map();
      for (const row of rows[id] || []) {
        const at = timestamp(row.start);
        const value = minutes(row.max ?? row.state);
        if (!Number.isFinite(at) || value === null) continue;
        const day = dateKey(at);
        totals.set(day, Math.max(totals.get(day) ?? 0, value));
      }
      return totals;
    });
    return days.map((day) => {
      const values = bySource.map((totals) => totals.get(day)).filter((value) => value !== undefined);
      return { day, count: values.length, value: values.length ? values.reduce((sum, v) => sum + v, 0) : null };
    });
  }

  function hourlyUsage(rows, ids, day, dateKey, hourKey) {
    const hours = Array.from({ length: 24 }, () => ({ value: null, count: 0 }));
    for (const id of ids) {
      const points = (rows[id] || []).map((row) => ({ at: timestamp(row.start), value: minutes(row.max ?? row.state) }))
        .filter(({ at, value }) => Number.isFinite(at) && value !== null && dateKey(at) === day)
        .sort((a, b) => a.at - b.at);
      let high = 0;
      const seen = new Set();
      for (const { at, value } of points) {
        const hour = hourKey(at);
        hours[hour].value = (hours[hour].value ?? 0) + Math.max(0, value - high);
        high = Math.max(high, value);
        seen.add(hour);
      }
      for (const hour of seen) hours[hour].count++;
    }
    return hours;
  }

  class FamilyLinkUsageCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this.shadowRoot.addEventListener("click", (event) => {
        const button = event.target.closest("button[data-day]");
        if (button) this._showDay(button.dataset.day);
      });
    }

    static getStubConfig(hass) {
      const sources = Object.values(hass?.states || {})
        .filter((state) => state.entity_id.startsWith("sensor.") && state.entity_id.endsWith("_daily_screen_time") && state.attributes.device_id)
        .map((state) => ({ used: state.entity_id }));
      return { sources: sources.length ? sources : [{ used: "sensor.phone_daily_screen_time" }] };
    }

    setConfig(config) {
      if (!Array.isArray(config.sources) || !config.sources.length || config.sources.some((source) =>
        !source || typeof source.used !== "string" || !/^sensor\.[a-z0-9_]+$/.test(source.used))) {
        throw new Error("Add at least one screen-time sensor under sources.");
      }
      const ids = config.sources.map((source) => source.used);
      if (new Set(ids).size !== ids.length) throw new Error("Use each screen-time sensor once.");
      const days = config.days ?? 14;
      if (!Number.isInteger(days) || days < 3 || days > 31) throw new Error("Choose 3–31 days of history.");
      this._config = { ...config, days };
      this._ids = ids;
      this._states = null;
      this._historyKey = null;
      this._history = null;
      this._historyError = false;
      this._selected = null;
      this._hours = null;
      this._hourError = false;
      if (this._hass) this.hass = this._hass;
    }

    set hass(hass) {
      this._hass = hass;
      if (!this._config) return;
      const timezone = hass.config.time_zone;
      if (this._timezone !== timezone || !this._date) {
        this._timezone = timezone;
        this._date = new Intl.DateTimeFormat("en-CA", { timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit" });
        this._hour = new Intl.DateTimeFormat("en-GB", { timeZone: timezone, hour: "2-digit", hourCycle: "h23" });
      }
      if (this._config.history !== false) {
        const now = Date.now();
        const today = this._dateKey(now);
        const key = `${timezone}:${today}:${Math.floor(now / HISTORY_REFRESH)}`;
        if (key !== this._historyKey) {
          this._historyKey = key;
          this._loadHistory(today, key);
        }
      }
      const states = this._config.sources.flatMap(({ used, remaining, limit, lock, restriction }) =>
        [used, remaining, limit, lock, restriction].map((id) => hass.states[id]));
      if (!this._states || states.some((state, i) => state !== this._states[i]) || states.length !== this._states.length) {
        this._states = states;
        this._render();
      }
    }

    _dateKey(at) {
      const parts = this._date.formatToParts(at);
      const value = (type) => parts.find((part) => part.type === type).value;
      return `${value("year")}-${value("month")}-${value("day")}`;
    }

    _stats(period, start, end) {
      return this._hass.callWS({
        type: "recorder/statistics_during_period", period, statistic_ids: this._ids,
        start_time: start, ...(end ? { end_time: end } : {}), types: ["max", "state"],
      });
    }

    async _loadHistory(today, key) {
      const config = this._config;
      const days = Array.from({ length: config.days }, (_, i) => calendarDay(today, i + 1 - config.days));
      try {
        const rows = await this._stats("day", `${calendarDay(days[0], -1)}T00:00:00Z`);
        if (config !== this._config || key !== this._historyKey) return;
        this._history = dailyUsage(rows, this._ids, days, (at) => this._dateKey(at));
        this._historyError = false;
      } catch {
        if (config !== this._config || key !== this._historyKey) return;
        this._historyError = true;
      }
      this._render();
    }

    async _showDay(day) {
      const request = {};
      this._hourRequest = request;
      this._selected = day;
      this._hours = null;
      this._hourError = false;
      this._render();
      const config = this._config;
      try {
        const rows = await this._stats("hour", `${calendarDay(day, -1)}T00:00:00Z`, `${calendarDay(day, 2)}T00:00:00Z`);
        if (config !== this._config || request !== this._hourRequest) return;
        this._hours = hourlyUsage(rows, this._ids, day, (at) => this._dateKey(at), (at) => Number(this._hour.format(at)));
      } catch {
        if (config !== this._config || request !== this._hourRequest) return;
        this._hourError = true;
      }
      this._render();
    }

    _current() {
      const states = this._hass.states;
      return this._config.sources.map((source) => {
        const usage = states[source.used];
        const lock = states[source.lock]?.state;
        const restriction = states[source.restriction]?.state;
        return {
          name: source.name || usage?.attributes.friendly_name || source.used,
          used: minutes(usage?.state), remaining: minutes(states[source.remaining]?.state),
          limit: minutes(states[source.limit]?.state),
          lock: lock === "on" ? "Unlocked" : lock === "off" ? "Locked" : null,
          restriction: [undefined, "unknown", "unavailable", "none"].includes(restriction) ? null : restriction,
        };
      });
    }

    _chart(values, label, selectable = false, liveTotal = null, liveCount = 0) {
      const today = this._dateKey(Date.now());
      const bars = values.map((point) => point.day === today && liveCount ? { ...point, value: liveTotal, count: liveCount } : point);
      const scale = Math.max(1, ...bars.map((bar) => bar.value ?? 0));
      return `<div class="chart" role="group" aria-label="${selectable ? "Daily screen time" : "Hourly screen time"}">${bars.map((bar, i) => {
        const key = label(bar, i);
        const missing = bar.value === null;
        const partial = bar.count < this._ids.length;
        const title = `${key}: ${missing ? "No recording" : `${duration(bar.value)}${partial ? " (partial)" : ""}`}`;
        const fill = `<span class="column ${missing ? "missing" : partial ? "partial" : ""}" style="height:${missing ? 100 : Math.max(2, 100 * bar.value / scale)}%"></span>`;
        const body = `<span class="track">${fill}</span><small>${escapeHtml((selectable ? i % Math.ceil(bars.length / 7) === 0 : i % 4 === 0) ? key : "")}</small>`;
        return selectable ? `<button type="button" data-day="${bar.day}" ${missing ? "disabled" : ""} aria-pressed="${bar.day === this._selected}" aria-label="${escapeHtml(title)}" title="${escapeHtml(title)}">${body}</button>` : `<div title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}">${body}</div>`;
      }).join("")}</div>`;
    }

    _render() {
      const rows = this._current();
      const valid = rows.filter(({ used }) => used !== null);
      const total = valid.length ? valid.reduce((sum, { used }) => sum + used, 0) : null;
      const label = (day) => new Date(`${day}T00:00:00Z`).toLocaleDateString(this._hass.language, { timeZone: "UTC", day: "numeric", month: "short" });
      const buttons = this._config.history === false ? "" : `<h3>Recent screen time</h3>${this._historyError ? `<p>History is unavailable.</p>` : this._history ? this._chart(this._history, (bar) => label(bar.day), true, total, valid.length) : `<p>Loading history…</p>`}`;
      const hourly = this._selected ? `<h3>${escapeHtml(label(this._selected))} · Hourly estimate</h3>${this._hourError ? `<p>Hourly history is unavailable.</p>` : this._hours ? this._chart(this._hours, (_, i) => `${i}:00`) : `<p>Loading hourly history…</p>`}` : "";
      this.shadowRoot.innerHTML = `<style>${CSS}</style><ha-card>
        <div class="body"><h2>${escapeHtml(this._config.title || "Screen time today")}</h2>
        <div class="total">${duration(total)}${valid.length !== rows.length ? `<small>${valid.length ? "Partial total" : "No current data"}</small>` : ""}</div>
        <div class="devices">${rows.map((row) => `<div class="device"><strong>${escapeHtml(row.name)}</strong><div class="value">${duration(row.used)}${row.limit === null ? "" : `<span> / ${duration(row.limit)}</span>`}</div>
          ${row.used !== null && row.limit > 0 ? `<progress max="${row.limit}" value="${Math.min(row.limit, row.used)}" aria-label="Screen time against limit"></progress>` : ""}
          <div class="details">${[row.lock, row.remaining === null ? null : `${duration(row.remaining)} left`, row.restriction].filter(Boolean).map(escapeHtml).join(" · ")}</div></div>`).join("")}</div>${buttons}${hourly}</div></ha-card>`;
    }
  }

  const CSS = `
    :host{--accent:var(--primary-color,#3396ad);--muted:var(--secondary-text-color,#696969)}
    .body{padding:20px} h2,h3{margin:0;color:var(--primary-text-color)} h2{font-size:17px} h3{font-size:14px;margin:22px 0 10px}
    .total{font-size:32px;font-weight:650;letter-spacing:-.04em;margin:8px 0 15px}.total small{margin-inline-start:10px;font-size:12px;letter-spacing:0;color:var(--muted)}
    .devices{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(135px,100%),1fr));gap:8px}.device{border-radius:12px;background:var(--secondary-background-color,#f2f4f5);padding:12px;min-width:0}.device strong{display:block;overflow-wrap:anywhere}
    .value{margin:6px 0;font-variant-numeric:tabular-nums}.value span,.details,small,p{color:var(--muted)}.details{font-size:12px}
    progress{width:100%;height:8px;accent-color:var(--accent);margin:0 0 6px}
    .chart{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);gap:3px}.chart>div,.chart>button{display:flex;flex-direction:column;gap:4px;min-width:0;padding:0;border:0;background:none;font:inherit;text-align:center}.chart button:enabled{cursor:pointer}
    .track{display:flex;align-items:flex-end;height:82px;width:100%;border-bottom:1px solid var(--divider-color,#aaa)}.column{width:100%;border-radius:4px 4px 0 0;background:var(--accent)}
    .column.partial{background:repeating-linear-gradient(135deg,var(--accent) 0 3px,transparent 3px 5px)}.column.missing{opacity:.28;background:repeating-linear-gradient(135deg,var(--muted) 0 1px,transparent 1px 5px)}
    .chart small{display:block;min-height:30px;font-size:9px;overflow-wrap:normal;line-height:1.15}.chart button[aria-pressed=true] .column{outline:2px solid var(--primary-text-color);outline-offset:-2px}
  `;

  if (!customElements.get("familylink-usage-card")) {
    customElements.define("familylink-usage-card", FamilyLinkUsageCard);
    window.customCards ??= [];
    window.customCards.push({ type: "familylink-usage-card", name: "Family Link usage", description: "Read-only screen time and history for several devices." });
  }
})();
