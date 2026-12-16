// Small, safe Markdown renderer for agent messages. All text is escaped first; only the
// constructs below ever produce HTML, and links are limited to http(s).

const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
export const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => ESC[c]);

const SAFE_URL = /^https?:\/\/[^\s<>"']+$/i;

function inline(text, links) {
  const stash = [];
  const keep = (html) => `\u0000${stash.push(html) - 1}\u0000`;
  let s = String(text).replace(/\u0000/g, "");
  // inline code first so nothing inside it is interpreted; known commits/branches become links
  s = s.replace(/`([^`\n]+)`/g, (_, code) => {
    const url = links && links[code];
    const body = `<code>${escapeHtml(code)}</code>`;
    return keep(url && SAFE_URL.test(url) ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${body}</a>` : body);
  });
  s = escapeHtml(s);
  s = s.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
    const raw = url.replace(/&amp;/g, "&");
    return SAFE_URL.test(raw) ? keep(`<a href="${escapeHtml(raw)}" target="_blank" rel="noopener noreferrer">${label}</a>`) : `[${label}](${url})`;
  });
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<)]+[^\s<).,;:!?])/g, (_, lead, url) => {
    const raw = url.replace(/&amp;/g, "&");
    return `${lead}${keep(`<a href="${escapeHtml(raw)}" target="_blank" rel="noopener noreferrer">${url}</a>`)}`;
  });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^*\w])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  s = s.replace(/(^|[^\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => stash[Number(i)]);
}

const isTableRow = (l) => /^\s*\|.*\|\s*$/.test(l);
const isTableRule = (l) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(l);
const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());

export function renderMarkdown(source, options = {}) {
  const links = options.links || {};
  const lines = String(source).replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^\s*```\s*([\w+-]*)\s*$/);
    if (fence) {
      const code = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) code.push(lines[i++]);
      i += 1; // closing fence (or end of text)
      const lang = fence[1] ? ` data-lang="${escapeHtml(fence[1])}"` : "";
      out.push(`<div class="code"${lang}><pre><code>${escapeHtml(code.join("\n"))}</code></pre></div>`);
      continue;
    }
    if (!line.trim()) { i += 1; continue; }
    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      const level = Math.min(heading[1].length + 2, 6); // chat headings stay small
      out.push(`<h${level}>${inline(heading[2], links)}</h${level}>`);
      i += 1; continue;
    }
    if (/^\s*([-*_])\1\1+\s*$/.test(line)) { out.push("<hr>"); i += 1; continue; }
    if (/^\s*>/.test(line)) {
      const quote = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) quote.push(lines[i++].replace(/^\s*>\s?/, ""));
      out.push(`<blockquote>${renderMarkdown(quote.join("\n"), options)}</blockquote>`);
      continue;
    }
    if (isTableRow(line) && i + 1 < lines.length && isTableRule(lines[i + 1])) {
      const head = cells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && isTableRow(lines[i])) rows.push(cells(lines[i++]));
      out.push(`<div class="table"><table><thead><tr>${head.map((c) => `<th>${inline(c, links)}</th>`).join("")}</tr></thead><tbody>${
        rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c, links)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    const list = line.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (list) {
      const ordered = /\d/.test(list[2]);
      const items = [];
      while (i < lines.length) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if (m) { items.push({ depth: m[1].length >= 2 ? 1 : 0, text: m[3] }); i += 1; }
        else if (/^\s{2,}\S/.test(lines[i]) && items.length) { items[items.length - 1].text += " " + lines[i].trim(); i += 1; }
        else break;
      }
      const tag = ordered ? "ol" : "ul";
      let html = `<${tag}>`;
      let nested = false;
      for (const item of items) {
        if (item.depth && !nested) { html += `<${tag}>`; nested = true; }
        if (!item.depth && nested) { html += `</${tag}>`; nested = false; }
        html += `<li>${inline(item.text, links)}</li>`;
      }
      if (nested) html += `</${tag}>`;
      out.push(html + `</${tag}>`);
      continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,4}\s|>|([-*+]|\d+[.)])\s)/.test(lines[i]) && !(isTableRow(lines[i]) && lines[i + 1] && isTableRule(lines[i + 1]))) para.push(lines[i++]);
    if (!para.length) { para.push(lines[i++]); }
    out.push(`<p>${para.map((l) => inline(l, links)).join("<br>")}</p>`);
  }
  return out.join("");
}

// The first line of a published result is "Job `id` · status": show it as a status, not as text.
export function splitJobHeader(text) {
  const m = String(text).match(/^Job `([0-9a-f]{6,64})` · (succeeded|failed|cancelled|interrupted)\n?([\s\S]*)$/);
  return m ? { job: m[1], status: m[2], body: m[3].replace(/^\n+/, "") } : { job: null, status: null, body: String(text) };
}
