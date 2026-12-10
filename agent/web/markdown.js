"use strict";
// Veyra's Markdown: turns a reply into page elements. It builds every node itself and never
// parses HTML, so nothing a model writes can run or style the page. Links open only http(s)
// and mailto addresses. Code blocks get a copy button and light syntax colours.
//
//   VeyraMarkdown.render(text) -> DocumentFragment
//   VeyraMarkdown.copy(text)   -> Promise (the clipboard, also on plain-http addresses)

window.VeyraMarkdown = (() => {
  const LIST = /^( {0,3})([-*+]|\d{1,9}[.)])(?:[ \t]+|$)(.*)$/;
  const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([\w#+.-]*)[^`]*$/;
  const HEADING = /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/;
  const RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
  const QUOTE = /^ {0,3}> ?(.*)$/;
  const TABLE_LINE = /^ {0,3}\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$|^ {0,3}\|?\s*:?-+:?\s*\|\s*$/;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  // Blocks ------------------------------------------------------------------------------

  function render(text) {
    const fragment = document.createDocumentFragment();
    fragment.append(...blocks(String(text || "").replace(/\r\n?/g, "\n").split("\n")));
    return fragment;
  }

  function blocks(lines) {
    const out = [];
    let index = 0;
    const blank = line => !line.trim();
    while (index < lines.length) {
      const line = lines[index];
      if (blank(line)) { index += 1; continue; }
      let match;
      if ((match = FENCE.exec(line))) {
        const fence = match[1];
        const body = [];
        index += 1;
        while (index < lines.length && !new RegExp("^ {0,3}" + fence[0] + "{" + fence.length + ",}\\s*$").test(lines[index])) {
          body.push(lines[index]);
          index += 1;
        }
        index += 1;  // the closing fence, or past the end while the reply is still being written
        out.push(codeBlock(body.join("\n"), match[2]));
        continue;
      }
      if ((match = HEADING.exec(line))) {
        const level = Math.min(match[1].length + 1, 6);  // A reply's "#" sits under the chat title.
        const heading = node("h" + level);
        heading.append(...inline(match[2]));
        out.push(heading);
        index += 1;
        continue;
      }
      if (RULE.test(line)) { out.push(node("hr")); index += 1; continue; }
      if (QUOTE.test(line)) {
        const inner = [];
        while (index < lines.length && !blank(lines[index]) && QUOTE.test(lines[index])) {
          inner.push(QUOTE.exec(lines[index])[1]);
          index += 1;
        }
        const quote = node("blockquote");
        quote.append(...blocks(inner));
        out.push(quote);
        continue;
      }
      if (LIST.test(line)) {
        const [list, next] = listBlock(lines, index);
        out.push(list);
        index = next;
        continue;
      }
      if (line.includes("|") && index + 1 < lines.length && TABLE_LINE.test(lines[index + 1])) {
        const [table, next] = tableBlock(lines, index);
        out.push(table);
        index = next;
        continue;
      }
      const paragraph = [];
      while (index < lines.length && !blank(lines[index]) && !startsBlock(lines, index)) {
        paragraph.push(lines[index]);
        index += 1;
      }
      if (!paragraph.length) { paragraph.push(line); index += 1; }
      const p = node("p");
      paragraph.forEach((part, position) => {
        if (position) p.append(document.createElement("br"));  // Replies use single newlines as line breaks.
        p.append(...inline(part.trim()));
      });
      out.push(p);
    }
    return out;
  }

  function startsBlock(lines, index) {
    const line = lines[index];
    return FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || LIST.test(line)
      || (line.includes("|") && index + 1 < lines.length && TABLE_LINE.test(lines[index + 1]));
  }

  function listBlock(lines, start) {
    const first = LIST.exec(lines[start]);
    const ordered = /\d/.test(first[2]);
    const list = node(ordered ? "ol" : "ul");
    if (ordered && parseInt(first[2], 10) !== 1) list.start = parseInt(first[2], 10);
    const base = first[1].length;
    let index = start;
    let loose = false;
    while (index < lines.length) {
      const match = LIST.exec(lines[index]);
      if (!match || match[1].length !== base || /\d/.test(match[2]) !== ordered) break;
      const indent = match[0].length - match[3].length;
      const content = [match[3]];
      index += 1;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          // A blank line continues the item only if indented content follows.
          const next = lines[index + 1];
          if (next !== undefined && next.trim() && leading(next) >= indent) {
            content.push("");
            loose = true;
            index += 1;
            continue;
          }
          break;
        }
        const sibling = LIST.exec(line);
        if (sibling && sibling[1].length <= base) break;
        if (leading(line) >= indent) content.push(line.slice(Math.min(indent, leading(line))));
        else if (sibling || startsBlock(lines, index)) break;
        else content.push(line.trim());  // a lazy continuation of the item's text
        index += 1;
      }
      const item = node("li");
      item.append(...blocks(content));
      list.append(item);
      if (index < lines.length && !lines[index].trim() && LIST.test(lines[index + 1] || "")) {
        loose = true;
        index += 1;
      }
    }
    if (!loose) list.classList.add("tight");
    return [list, index];
  }

  function leading(line) {
    return line.length - line.trimStart().length;
  }

  function cells(line) {
    let row = line.trim();
    if (row.startsWith("|")) row = row.slice(1);
    if (row.endsWith("|") && !row.endsWith("\\|")) row = row.slice(0, -1);
    return row.split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, "|"));
  }

  function tableBlock(lines, start) {
    const head = cells(lines[start]);
    const aligns = cells(lines[start + 1]).map(cell =>
      cell.startsWith(":") && cell.endsWith(":") ? "center" : cell.endsWith(":") ? "right" : "");
    const wrap = node("div", "table");
    const table = node("table");
    const row = node("tr");
    head.forEach((cell, column) => {
      const th = node("th");
      th.append(...inline(cell));
      if (aligns[column]) th.style.textAlign = aligns[column];
      row.append(th);
    });
    const thead = node("thead");
    thead.append(row);
    const tbody = node("tbody");
    let index = start + 2;
    while (index < lines.length && lines[index].trim() && lines[index].includes("|")) {
      const tr = node("tr");
      head.forEach((_, column) => {
        const td = node("td");
        td.append(...inline(cells(lines[index])[column] || ""));
        if (aligns[column]) td.style.textAlign = aligns[column];
        tr.append(td);
      });
      tbody.append(tr);
      index += 1;
    }
    table.append(thead, tbody);
    wrap.append(table);
    return [wrap, index];
  }

  // Inline ------------------------------------------------------------------------------

  const URL_START = /https?:\/\/[^\s<>"']+/y;

  function inline(text) {
    const out = [];
    let plain = "";
    const flush = () => { if (plain) { out.push(document.createTextNode(plain)); plain = ""; } };
    let index = 0;
    while (index < text.length) {
      const char = text[index];
      const rest = text.slice(index);
      if (char === "\\" && /[\\`*_{}\[\]()#+\-.!|~>]/.test(text[index + 1] || "")) {
        plain += text[index + 1];
        index += 2;
        continue;
      }
      if (char === "`") {
        const run = /^`+/.exec(rest)[0];
        const end = text.indexOf(run, index + run.length);
        if (end > 0) {
          flush();
          out.push(node("code", "", text.slice(index + run.length, end).replace(/^ (.+) $/, "$1")));
          index = end + run.length;
          continue;
        }
      }
      if (char === "[") {
        const link = /^\[((?:[^\[\]\\]|\\.)+)\]\(\s*<?([^\s<>()]+(?:\([^\s()]*\))?[^\s<>()]*)>?(?:\s+"[^"]*")?\s*\)/.exec(rest);
        if (link) {
          const href = safeUrl(link[2]);
          flush();
          if (href) {
            const anchor = node("a");
            anchor.href = href;
            anchor.target = "_blank";
            anchor.rel = "noopener noreferrer";
            anchor.append(...inline(link[1]));
            out.push(anchor);
          } else {
            out.push(...inline(link[1]));
          }
          index += link[0].length;
          continue;
        }
      }
      if (char === "<") {
        const auto = /^<(https?:\/\/[^\s<>]+|mailto:[^\s<>]+)>/.exec(rest);
        if (auto) {
          flush();
          out.push(anchorFor(auto[1]));
          index += auto[0].length;
          continue;
        }
      }
      if (char === "h" && /^https?:\/\//.test(rest) && !/[\w/]/.test(text[index - 1] || "")) {
        URL_START.lastIndex = index;
        let url = URL_START.exec(text)[0];
        // Trailing punctuation ends the sentence, not the address (keep a closing bracket that has its pair).
        while (/[.,;:!?'"]$/.test(url) || (url.endsWith(")") && (url.match(/\(/g) || []).length < (url.match(/\)/g) || []).length)) {
          url = url.slice(0, -1);
        }
        flush();
        out.push(anchorFor(url));
        index += url.length;
        continue;
      }
      const emphasis = /^(\*\*|__|~~|\*|_)/.exec(rest);
      if (emphasis) {
        const mark = emphasis[1];
        const wordy = mark[0] === "_";
        const opens = !/\s/.test(text[index + mark.length] || " ") && !(wordy && /\w/.test(text[index - 1] || ""));
        const close = opens ? closing(text, index + mark.length, mark) : -1;
        if (close > 0) {
          flush();
          const tag = mark === "~~" ? "del" : mark.length === 2 ? "strong" : "em";
          const element = node(tag);
          element.append(...inline(text.slice(index + mark.length, close)));
          out.push(element);
          index = close + mark.length;
          continue;
        }
      }
      plain += char;
      index += 1;
    }
    flush();
    return out;
  }

  function closing(text, from, mark) {
    let index = from;
    while ((index = text.indexOf(mark, index)) !== -1) {
      const before = text[index - 1];
      const after = text[index + mark.length] || "";
      const single = mark.length === 1;
      if (before && !/\s/.test(before) && index > from
          && !(single && text[index + 1] === mark)  // "*" inside "**" belongs to the bold
          && !(mark[0] === "_" && /\w/.test(after))) return index;
      index += mark.length;
    }
    return -1;
  }

  function anchorFor(href) {
    const anchor = node("a", "", href.replace(/^mailto:/, ""));
    anchor.href = href;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    return anchor;
  }

  function safeUrl(value) {
    try {
      const url = new URL(value, window.location.origin);
      return ["https:", "http:", "mailto:"].includes(url.protocol) && /^(https?:|mailto:)/i.test(value) ? url.href : null;
    } catch {
      return null;
    }
  }

  // Code --------------------------------------------------------------------------------

  const NAMES = {js: "JavaScript", javascript: "JavaScript", jsx: "JavaScript", ts: "TypeScript", typescript: "TypeScript",
    tsx: "TypeScript", py: "Python", python: "Python", sh: "Shell", bash: "Shell", zsh: "Shell", shell: "Shell",
    console: "Shell", json: "JSON", html: "HTML", xml: "XML", css: "CSS", go: "Go", rust: "Rust", rs: "Rust",
    java: "Java", c: "C", cpp: "C++", "c++": "C++", cs: "C#", csharp: "C#", rb: "Ruby", ruby: "Ruby", sql: "SQL",
    yaml: "YAML", yml: "YAML", toml: "TOML", md: "Markdown", markdown: "Markdown", diff: "Diff", swift: "Swift",
    kotlin: "Kotlin", kt: "Kotlin", php: "PHP", lua: "Lua", ini: "INI", dockerfile: "Dockerfile", text: "Text"};
  const FAMILY = {JavaScript: "c", TypeScript: "c", Go: "c", Rust: "c", Java: "c", C: "c", "C++": "c", "C#": "c",
    Swift: "c", Kotlin: "c", PHP: "c", CSS: "css", Python: "hash", Shell: "hash", Ruby: "hash", YAML: "hash",
    TOML: "hash", INI: "hash", Dockerfile: "hash", SQL: "dash", Lua: "dash", JSON: "json", HTML: "markup",
    XML: "markup", Diff: "diff"};
  const KEYWORDS = new Set(("as async await break case catch class const continue def default del delete do elif else "
    + "enum except export extends false final finally fn for from func function go if impl import in interface is let "
    + "match mod mut new nil none not null of or and package pass private protected pub public raise return self "
    + "static struct super switch this throw true try type typeof use var void while with yield lambda None True False "
    + "then fi done esac local echo exit sudo select insert update where join on create table values into").split(" "));

  function codeBlock(source, language) {
    const name = NAMES[String(language || "").toLowerCase()] || (language ? language : "");
    const box = node("div", "code");
    const head = node("div", "code-head");
    head.append(node("span", "", name || "Code"));
    const copy = node("button", "copy", "Copy");
    copy.type = "button";
    copy.addEventListener("click", () => copyText(source).then(() => flash(copy, "Copied"), () => flash(copy, "Couldn’t copy")));
    head.append(copy);
    const pre = node("pre");
    const code = node("code");
    code.append(...highlight(source, FAMILY[name]));
    pre.append(code);
    box.append(head, pre);
    return box;
  }

  function highlight(source, family) {
    if (!family) return [document.createTextNode(source)];
    const comment = {c: "//[^\\n]*|/\\*[\\s\\S]*?(?:\\*/|$)", css: "/\\*[\\s\\S]*?(?:\\*/|$)", hash: "#[^\\n]*",
      dash: "--[^\\n]*", json: "(?!)", markup: "<!--[\\s\\S]*?(?:-->|$)", diff: "(?!)"}[family];
    if (family === "diff") {
      return source.split(/(?<=\n)/).map(line => {
        const kind = line.startsWith("+") ? "add" : line.startsWith("-") ? "remove" : line.startsWith("@@") ? "keyword" : "";
        return kind ? node("span", "tok-" + kind, line) : document.createTextNode(line);
      });
    }
    const pattern = new RegExp(
      "(" + comment + ")"
      + "|(\"\"\"[\\s\\S]*?(?:\"\"\"|$)|'''[\\s\\S]*?(?:'''|$)|\"(?:[^\"\\\\\\n]|\\\\.)*\"?|'(?:[^'\\\\\\n]|\\\\.)*'?|`(?:[^`\\\\]|\\\\.)*`?)"
      + "|(\\b(?:0x[\\da-fA-F]+|\\d[\\d_]*(?:\\.\\d+)?(?:[eE][+-]?\\d+)?)\\b)"
      + "|(" + (family === "markup" ? "</?[\\w-]+|/?>" : "\\$\\{?[\\w]+\\}?|\\b[A-Za-z_][\\w]*\\b") + ")", "g");
    const out = [];
    let end = 0;
    for (const match of source.matchAll(pattern)) {
      const [whole, isComment, isString, isNumber, word] = match;
      let kind = isComment ? "comment" : isString ? "string" : isNumber ? "number" : "";
      if (word) {
        if (family === "markup" || word.startsWith("$")) kind = "keyword";
        else if (KEYWORDS.has(word)) kind = "keyword";
        else if (source[match.index + whole.length] === "(") kind = "function";
      }
      if (!kind) continue;
      if (match.index > end) out.push(document.createTextNode(source.slice(end, match.index)));
      out.push(node("span", "tok-" + kind, whole));
      end = match.index + whole.length;
    }
    if (end < source.length) out.push(document.createTextNode(source.slice(end)));
    return out;
  }

  // The clipboard -----------------------------------------------------------------------

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    // Plain-http addresses (another device on the network) have no clipboard API.
    return new Promise((resolve, reject) => {
      const area = node("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.append(area);
      area.select();
      const done = document.execCommand("copy");
      area.remove();
      if (done) resolve(); else reject(new Error("copy"));
    });
  }

  function flash(button, text) {
    const label = button.dataset.label || button.textContent;
    button.dataset.label = label;
    button.textContent = text;
    button.classList.add("done");
    window.clearTimeout(button.flashTimer);
    button.flashTimer = window.setTimeout(() => { button.textContent = label; button.classList.remove("done"); }, 1600);
  }

  return {render, copy: copyText, flash};
})();
