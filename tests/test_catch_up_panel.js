const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function fixture() {
  let Panel;
  const elements = new Map();
  class HTMLElement {
    attachShadow() {
      this.shadowRoot = {
        innerHTML: "",
        querySelector(selector) {
          if (selector === ".search") return null;
          if (!elements.has(selector)) elements.set(selector, {addEventListener() {}});
          return elements.get(selector);
        },
        querySelectorAll() { return []; },
      };
    }
  }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,
    "../custom_components/trend_playlist/panel/trendee-panel.js"), "utf8"), {
      HTMLElement, customElements: {get() {}, define(_, value) { Panel = value; }},
  });
  const panel = new Panel();
  const calls = [];
  const review = {ready: true, proposal_id: "proposal", plan_hash: "exact-plan",
    revised_count: 50, decisions: {}, approval_recorded: false,
    revised_additions: [], revised_removals: [],
    safety: {catch_up_required: true, normal_limits_passed: false,
      retained: 32, reason: "Catch-up approval required"}};
  panel._hass = {states: {
    "sensor.trend_playlist_preview": {attributes: {running: false, review}},
    "button.catch_up": {attributes: {friendly_name: "Trend Playlist Approve this catch-up plan"}},
    "button.normal": {attributes: {friendly_name: "Trend Playlist Approve reviewed proposal"}},
  }, async callService(...args) { calls.push(args); }};
  panel.render();
  return {panel, calls, review};
}

test("large proposal shows catch-up warning and disables normal approval", () => {
  const {panel} = fixture();
  assert.match(panel.shadowRoot.innerHTML, /Approve this catch-up plan only/);
  assert.match(panel.shadowRoot.innerHTML, /class="action approve-reviewed" disabled/);
  assert.match(panel.shadowRoot.innerHTML, /separate final publish confirmation/);
});

test("catch-up approval requires typed confirmation for the current plan", async () => {
  const {panel, calls} = fixture();
  await panel._approveCatchUp();
  assert.equal(calls.length, 0);
  panel._catchUpConfirmText = "APPROVE THIS CATCH-UP PLAN";
  panel._catchUpConfirmPlan = "stale-plan";
  await panel._approveCatchUp();
  assert.equal(calls.length, 0);
  panel._catchUpConfirmPlan = "proposal:exact-plan";
  await panel._approveCatchUp();
  assert.deepEqual(calls.map(call => [...call.slice(0, 2), call[2].entity_id]),
    [["button", "press", "button.catch_up"]]);
});

test("a changed plan clears typed catch-up consent", () => {
  const {panel, review} = fixture();
  panel._catchUpConfirmText = "APPROVE THIS CATCH-UP PLAN";
  review.plan_hash = "changed-plan";
  panel.render();
  assert.equal(panel._catchUpConfirmText, "");
});

test("catch-up approval cannot publish or bypass the final confirmation", async () => {
  const {panel, calls, review} = fixture();
  panel._catchUpConfirmText = "APPROVE THIS CATCH-UP PLAN";
  await panel._approveCatchUp();
  review.approval_recorded = true;
  await panel._commitPublish();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][2].entity_id, "button.catch_up");
});
