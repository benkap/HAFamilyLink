const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const cardSource = readFileSync(
  join(__dirname, "../custom_components/familylink/frontend/familylink-usage-card.js"), "utf8",
);

function createCard(sources, options = {}) {
  class FixedDate extends Date {
    static now() {
      return Date.parse("2026-07-08T15:00:00Z");
    }
  }
  class HTMLElement {
    attachShadow() {
      this.shadowRoot = { addEventListener() {}, innerHTML: "" };
    }
  }
  let Card;
  runInNewContext(cardSource, {
    Date: FixedDate,
    HTMLElement,
    window: {},
    customElements: { get: () => Card, define: (_name, implementation) => { Card = implementation; } },
  });
  const card = new Card();
  card.setConfig({ sources, days: 3, ...options });
  return card;
}

const phone = "sensor.phone_daily_screen_time";
const tablet = "sensor.tablet_daily_screen_time";
const sources = [{ used: phone, name: "<Phone>" }, { used: tablet }];
const states = {
  [phone]: { state: "70", attributes: {} },
  [tablet]: { state: "unavailable", attributes: { friendly_name: "Tablet" } },
};

test("current totals remain read-only and distinguish missing readings", () => {
  const card = createCard(sources, { history: false });
  card.hass = {
    config: { time_zone: "Asia/Jerusalem" }, language: "en", states,
    callWS: () => assert.fail("Current-only display should make no WebSocket calls"),
  };
  assert.match(card.shadowRoot.innerHTML, /1 h 10 min<small>Partial total/);
  assert.match(card.shadowRoot.innerHTML, /&lt;Phone&gt;/);
  assert.match(card.shadowRoot.innerHTML, /Tablet<\/strong><div class="value">—/);
  assert.doesNotMatch(card.shadowRoot.innerHTML, /Recent screen time/);
});

test("daily and hourly charts read Recorder and display partial coverage", async () => {
  const card = createCard(sources);
  const calls = [];
  card.hass = {
    config: { time_zone: "Asia/Jerusalem" }, language: "en", states,
    async callWS(message) {
      calls.push(message);
      if (message.period === "day") {
        return { [phone]: [{ start: Date.parse("2026-07-06T21:00:00Z"), max: 33 }] };
      }
      return { [phone]: [
        { start: "2026-07-06T22:00:00Z", max: 12 },
        { start: Date.parse("2026-07-06T23:00:00Z") / 1000, max: 18 },
      ] };
    },
  };
  await new Promise(setImmediate);
  assert.match(card.shadowRoot.innerHTML, /data-day="2026-07-06" disabled/);
  assert.match(card.shadowRoot.innerHTML, /33 min \(partial\)/);
  assert.match(card.shadowRoot.innerHTML, /1 h 10 min \(partial\)/);

  await card._showDay("2026-07-07");
  assert.match(card.shadowRoot.innerHTML, /1:00: 12 min \(partial\)/);
  assert.match(card.shadowRoot.innerHTML, /2:00: 6 min \(partial\)/);
  assert.match(card.shadowRoot.innerHTML, /3:00: No recording/);

  assert.deepEqual(calls.map(({ type, period }) => [type, period]), [
    ["recorder/statistics_during_period", "day"], ["recorder/statistics_during_period", "hour"],
  ]);
});
