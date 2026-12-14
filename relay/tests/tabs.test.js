// node --test relay/tests/tabs.test.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
global.window = {};
global.document = {
  documentElement: {classList: {toggle() {}}},
  createElement() { return {setAttribute() {}, addEventListener(type, cb) { this[type] = cb; }, querySelector() {}}; }
};
require("../../tabs.js");

for (const engine of ["codex", "claude"]) {
  test(engine + " main tab has a working close button, including when alone", () => {
    const closed = [];
    const t = window.NyxTabs({host: {parentNode: {insertBefore() {}}}, close: sid => closed.push(sid)});
    const main = {sid: "first", main: true, engine};
    for (const wins of [[main], [main, {sid: "second"}]]) {
      t.paint({on: true, wins, view: "first", state: {}, unread: {}, max: 5});
      const html = t.el.innerHTML;
      assert.match(html.split("</div>")[0], /data-a="close"/);
      assert.equal(html.match(/data-a="close"/g).length, wins.length);
    }
    t.el.click({target: {closest: () => ({dataset: {a: "close"}, closest: () => ({dataset: {sid: "first"}})})}});
    assert.deepEqual(closed, ["first"]);
  });
}
