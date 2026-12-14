// node --test relay/tests/chat-math.test.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
global.window = { katex: require("../../assets/katex/katex.min.js") };
require("../../cc.js");
const md = window.NyxCC.md;
const count = html => (html.match(/class="katex"/g) || []).length;

test("both Stop Gradient displays survive the chat formatter", () => {
  const text = [
    "现在我们加上一个 Stop Gradient。",
    "\\[", "L=(A-\\operatorname{stopgrad}(B))^2", "\\]",
    "你会发现，前向计算出来的 Loss 仍然是 16。",
    "但是反向传播变成了：",
    "\\[", "\\frac{\\partial L}{\\partial A}=-8,\\qquad", "\\frac{\\partial L}{\\partial B}=0", "\\]"
  ].join("\n");
  const html = md(text);
  assert.equal((html.match(/class="katex-display"/g) || []).length, 2);
  assert.match(html, /<mfrac>/);
  assert.match(html, /<msup>/);
  assert.doesNotMatch(html, /\\\[|\\\]|<br><span class="katex-display"/);
});

test("inline math, multiline alignment, Markdown and table separators", () => {
  const html = md("**对 \\(a < b\\) 求导**，有 $x^2$。\n\n$$\n\\begin{aligned}a&=1\\\\b&=2\\end{aligned}\n$$\n|x|$|x|$|\n|---|---|");
  assert.equal(count(html), 4);
  assert.match(html, /<b>对 .* 求导<\/b>/);
  assert.match(html, /<mtable/);
  assert.equal((html.match(/<th>/g) || []).length, 2);
});

test("code, prices, escaped delimiters and incomplete turns stay literal", () => {
  const html = md("\x60$x$\x60\n\x60\x60\x60tex\n\\[a+b\\]\n$$x$$\n\x60\x60\x60\n$5 或 $10，\\$20，\\\\(a\\\\)\n\\[未完成");
  assert.equal(count(html), 0);
  assert.match(html, /<code>\$x\$<\/code>/);
  assert.match(html, /<pre class="code">\\\[a\+b\\\]\n\$\$x\$\$<\/pre>/);
  assert.match(html, /\$5 或 \$10/);
  assert.match(html, /\\\[未完成/);
});

test("bad TeX and untrusted markup cannot insert HTML or swallow later math", () => {
  const html = md("\\[\\unknown{<img src=x>}\\]\n\\(x\\) [link](https://example.org/$x$) \\(\\href{javascript:alert(1)}{X}\\)");
  assert.match(html, /&lt;img src=x&gt;/);
  assert.match(html, /href="https:\/\/example.org\/\$x\$"/);
  assert.doesNotMatch(html, /<img|href="javascript:|\x00/);
  assert.ok(count(html) >= 1);
});

test("missing renderer leaves the original source readable", () => {
  const katex = window.katex;
  try {
    window.katex = null;
    assert.equal(md("\\[x < y\\]"), "\\[x &lt; y\\]");
  } finally { window.katex = katex; }
});

test("plain chat bubbles keep their own formatting outside formulas", () => {
  const plain = s => s.replace(/</g, "&lt;").replace(/\n/g, "<br>");
  const html = window.NyxCC.plainMath("**原文** <b>\n\\[x^2\\]\n\\(y\\)\n\x60$z$\x60", plain);
  assert.equal(count(html), 2);
  assert.match(html, /^\*\*原文\*\* &lt;b><span class="katex-display"/);
  assert.ok(html.endsWith("<br>\x60$z$\x60"));
});
