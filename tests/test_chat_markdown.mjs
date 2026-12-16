import test from "node:test";
import assert from "node:assert/strict";
import { renderMarkdown, splitJobHeader, escapeHtml } from "../chat/markdown.js";

test("raw HTML and script payloads are escaped, never interpreted", () => {
  const html = renderMarkdown('<script>alert(1)</script> <img src=x onerror=alert(1)> **bold**');
  assert.ok(!html.includes("<script"));
  assert.ok(!html.includes("<img"));
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /<strong>bold<\/strong>/);
});

test("only http(s) links become anchors, with noopener", () => {
  const html = renderMarkdown("[ok](https://github.com/a/b) [bad](javascript:alert(1)) [data](data:text/html,x) https://example.com/x");
  assert.match(html, /<a href="https:\/\/github\.com\/a\/b" target="_blank" rel="noopener noreferrer">ok<\/a>/);
  assert.ok(!/href="javascript/i.test(html));
  assert.ok(!/href="data/i.test(html));
  assert.match(html, /<a href="https:\/\/example\.com\/x"/);
});

test("quotes inside a link target cannot break out of the attribute", () => {
  const html = renderMarkdown('[x](https://a.com/"onmouseover="alert(1))');
  // exactly one anchor whose only attributes are href, target and rel
  const tags = html.match(/<a\s[^>]*>/g);
  assert.equal(tags.length, 1);
  assert.match(tags[0], /^<a href="[^"]*" target="_blank" rel="noopener noreferrer">$/);
  assert.ok(!tags[0].slice(8).includes('"onmouseover'));
});

test("fenced code keeps its content verbatim and escaped", () => {
  const html = renderMarkdown("antes\n```python\nif a < b and \"x\":\n    print('<b>')\n```\ndespués");
  assert.match(html, /<div class="code" data-lang="python"><pre><code>if a &lt; b and &quot;x&quot;:\n    print\(&#39;&lt;b&gt;&#39;\)<\/code><\/pre><\/div>/);
  assert.match(html, /<p>antes<\/p>/);
  assert.match(html, /<p>después<\/p>/);
});

test("an unclosed fence does not swallow the page or break escaping", () => {
  const html = renderMarkdown("```js\n<b>never closed");
  assert.match(html, /&lt;b&gt;never closed/);
});

test("inline code is not formatted and known commits or branches link out", () => {
  const html = renderMarkdown("run `a **b** c` then `d74ec09` on `agent-work/x`", {
    links: { d74ec09: "https://github.com/o/r/commit/d74ec09", "agent-work/x": "javascript:alert(1)" } });
  assert.match(html, /<code>a \*\*b\*\* c<\/code>/);
  assert.match(html, /<a href="https:\/\/github\.com\/o\/r\/commit\/d74ec09"[^>]*><code>d74ec09<\/code><\/a>/);
  assert.match(html, /<code>agent-work\/x<\/code>/);          // unsafe url is ignored
  assert.ok(!html.includes("javascript:"));
});

test("lists, headings, quotes, rules and tables", () => {
  const html = renderMarkdown("# T\n\n- a\n- b\n  - c\n\n1. x\n2. y\n\n> q\n\n---\n\n| h1 | h2 |\n| -- | -- |\n| 1 | 2 |");
  assert.match(html, /<h3>T<\/h3>/);
  assert.match(html, /<ul><li>a<\/li><li>b<\/li><ul><li>c<\/li><\/ul><\/ul>/);
  assert.match(html, /<ol><li>x<\/li><li>y<\/li><\/ol>/);
  assert.match(html, /<blockquote><p>q<\/p><\/blockquote>/);
  assert.match(html, /<hr>/);
  assert.match(html, /<table>.*<th>h1<\/th>.*<td>2<\/td>/);
});

test("control characters cannot forge internal placeholders", () => {
  const html = renderMarkdown("\u00000\u0000 and `code`");
  assert.ok(!html.includes("undefined"));
  assert.ok(!html.includes("\u0000"));
});

test("job headers are split into a status and the body", () => {
  assert.deepEqual(splitJobHeader("Job `abc123def456` · failed\nError: boom\n\ndetails"),
    { job: "abc123def456", status: "failed", body: "Error: boom\n\ndetails" });
  assert.deepEqual(splitJobHeader("Plain text"), { job: null, status: null, body: "Plain text" });
});

test("escapeHtml covers all five characters", () => {
  assert.equal(escapeHtml(`&<>"'`), "&amp;&lt;&gt;&quot;&#39;");
});
