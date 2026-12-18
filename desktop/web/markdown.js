/** 工作台 Markdown 流式安全渲染模块。 */

const CODE_TOKEN_RE = /(#.*$|\/\/.*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b(?:def|class|return|import|from|as|if|elif|else|for|while|try|except|finally|with|async|await|yield|lambda|pass|break|continue|True|False|None|const|let|var|function|export|default|fn|pub|struct|impl|use|mod|match|true|false|null|undefined)\b|\b\d+(?:\.\d+)?\b)/gm;

function appendHighlightedCode(parent, source) {
  let offset = 0;
  for (const match of source.matchAll(CODE_TOKEN_RE)) {
    if (match.index > offset) {
      parent.append(document.createTextNode(source.slice(offset, match.index)));
    }
    const token = match[0];
    const span = document.createElement("span");
    if (token.startsWith("#") || token.startsWith("//")) span.className = "tok-comment";
    else if (token.startsWith('"') || token.startsWith("'")) span.className = "tok-string";
    else if (/^\d/.test(token)) span.className = "tok-number";
    else span.className = "tok-keyword";
    span.textContent = token;
    parent.append(span);
    offset = match.index + token.length;
  }
  if (offset < source.length) {
    parent.append(document.createTextNode(source.slice(offset)));
  }
}

function renderMathInto(element, tex, displayMode) {
  if (typeof globalThis.katex?.render === "function") {
    globalThis.katex.render(tex, element, { displayMode, throwOnError: false });
  } else {
    element.textContent = tex;
  }
}

function createSafeLinkElement(href, label, isCode = false) {
  const link = document.createElement("a");
  link.className = isCode ? "md-link md-link-code" : "md-link";
  link.href = href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = label;
  return link;
}

export function appendInlineMarkdown(parent, text) {
  const pattern = /(\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|\*\*[^*]+\*\*|(?<![\p{L}\p{N}_])__[^_\n]+__(?![\p{L}\p{N}_]|\.[A-Za-z0-9_])|`[^`]+`|\$[^$\n]+\$|\*[^*\n]+\*|(?<![\p{L}\p{N}_])_[^_\n]+_(?![\p{L}\p{N}_]|\.[A-Za-z0-9_])|https?:\/\/[^\s<>()]+)/gu;
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(document.createTextNode(text.slice(offset, match.index)));
    const token = match[0];
    if (token.startsWith("[")) {
      const sep = token.indexOf("](");
      const label = token.slice(1, sep);
      const href = token.slice(sep + 2, -1);
      parent.append(createSafeLinkElement(href, label, false));
      offset = match.index + token.length;
      continue;
    }
    if (token.startsWith("http://") || token.startsWith("https://")) {
      parent.append(createSafeLinkElement(token, token, false));
      offset = match.index + token.length;
      continue;
    }
    if (token.startsWith("`")) {
      const inner = token.slice(1, -1);
      if (/^https?:\/\/\S+$/i.test(inner.trim())) {
        const cleanUrl = inner.trim();
        parent.append(createSafeLinkElement(cleanUrl, cleanUrl, true));
        offset = match.index + token.length;
        continue;
      }
    }
    const content = token.slice(
      token.startsWith("**") || token.startsWith("__") ? 2 : 1,
      token.startsWith("**") || token.startsWith("__") ? -2 : -1,
    );
    const element = document.createElement(
      token.startsWith("**") || token.startsWith("__")
        ? "strong"
        : token.startsWith("`")
          ? "code"
          : token.startsWith("$")
            ? "span"
            : "em",
    );
    if (token.startsWith("$")) {
      element.className = "math-inline";
      renderMathInto(element, content, false);
    } else {
      element.textContent = content;
    }
    parent.append(element);
    offset = match.index + token.length;
  }
  parent.append(document.createTextNode(text.slice(offset)));
}

export function splitMarkdownTableRow(line) {
  const cells = [];
  let cell = "";
  // 表格单元格可能包含转义竖线；只在未转义的竖线处分列。
  const row = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  for (let index = 0; index < row.length; index++) {
    if (row[index] === "\\" && row[index + 1] === "|") {
      cell += "|";
      index++;
    } else if (row[index] === "|") {
      cells.push(cell.trim());
      cell = "";
    } else {
      cell += row[index];
    }
  }
  cells.push(cell.trim());
  return cells;
}

export function renderMarkdown(text) {
  const fragment = document.createDocumentFragment();
  const lines = String(text).replace(/\r\n?/g, "\n").split("\n");
  let index = 0;
  while (index < lines.length) {
    if (!lines[index].trim()) {
      index++;
      continue;
    }
    const fenceMatch = lines[index].match(/^\s*```([A-Za-z0-9_+-]*)/);
    if (fenceMatch) {
      const lang = fenceMatch[1] || "";
      index++;
      const codeLines = [];
      while (index < lines.length && !/^\s*```/.test(lines[index])) codeLines.push(lines[index++]);
      if (index < lines.length) index++;
      const rawCode = codeLines.join("\n");
      const wrap = document.createElement("div");
      wrap.className = "code-block";
      const head = document.createElement("div");
      head.className = "code-block-head";
      const langLabel = document.createElement("span");
      langLabel.textContent = lang || "code";
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "code-copy-btn";
      copyBtn.textContent = "复制";
      copyBtn.addEventListener("click", () => {
        navigator.clipboard?.writeText(rawCode).then(() => {
          copyBtn.textContent = "已复制";
          setTimeout(() => { copyBtn.textContent = "复制"; }, 1200);
        }).catch(() => {});
      });
      head.append(langLabel, copyBtn);
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      appendHighlightedCode(code, rawCode);
      pre.append(code);
      wrap.append(head, pre);
      fragment.append(wrap);
      continue;
    }
    if (/^\s*\$\$/.test(lines[index])) {
      const firstLine = lines[index].trim();
      const mathLines = [];
      if (firstLine.length > 2 && firstLine.endsWith("$$")) {
        mathLines.push(firstLine.slice(2, -2).trim());
        index++;
      } else {
        index++;
        while (index < lines.length && !/^\s*\$\$/.test(lines[index])) mathLines.push(lines[index++]);
        if (index < lines.length) index++;
      }
      const block = document.createElement("div");
      block.className = "math-block";
      renderMathInto(block, mathLines.join("\n"), true);
      fragment.append(block);
      continue;
    }
    const heading = lines[index].match(/^\s{0,3}(#{1,3})\s+(.+)$/);
    if (heading) {
      const element = document.createElement(`h${heading[1].length}`);
      appendInlineMarkdown(element, heading[2].replace(/\s+#+\s*$/, ""));
      fragment.append(element);
      index++;
      continue;
    }
    if (index + 1 < lines.length && lines[index].includes("|")) {
      // 同时匹配表头和分隔行，避免流式输入中的半张表格被误认成完整表格。
      const headers = splitMarkdownTableRow(lines[index]);
      const separators = splitMarkdownTableRow(lines[index + 1]);
      if (
        headers.length >= 2
        && headers.length === separators.length
        && separators.every((cell) => /^:?-{3,}:?$/.test(cell))
      ) {
        const wrapper = document.createElement("div");
        wrapper.className = "markdown-table-scroll";
        const table = document.createElement("table");
        const head = document.createElement("thead");
        const headerRow = document.createElement("tr");
        for (const header of headers) {
          const cell = document.createElement("th");
          appendInlineMarkdown(cell, header);
          headerRow.append(cell);
        }
        head.append(headerRow);
        table.append(head);
        const body = document.createElement("tbody");
        index += 2;
        while (index < lines.length && lines[index].trim() && lines[index].includes("|")) {
          const values = splitMarkdownTableRow(lines[index]);
          if (values.length !== headers.length) break;
          const row = document.createElement("tr");
          for (const value of values) {
            const cell = document.createElement("td");
            appendInlineMarkdown(cell, value);
            row.append(cell);
          }
          body.append(row);
          index++;
        }
        table.append(body);
        wrapper.append(table);
        fragment.append(wrapper);
        continue;
      }
    }
    const firstListItem = lines[index].match(/^\s*([-*+]\s+|\d+[.)]\s+)/);
    if (firstListItem) {
      const ordered = /^\s*\d/.test(lines[index]);
      const list = document.createElement(ordered ? "ol" : "ul");
      while (index < lines.length) {
        const item = lines[index].match(/^\s*(?:[-*+]\s+|\d+[.)]\s+)(.*)$/);
        if (!item || /^\s*\d/.test(lines[index]) !== ordered) break;
        const listItem = document.createElement("li");
        appendInlineMarkdown(listItem, item[1]);
        list.append(listItem);
        index++;
      }
      fragment.append(list);
      continue;
    }
    if (/^\s*>\s?/.test(lines[index])) {
      const quote = document.createElement("blockquote");
      while (index < lines.length && /^\s*>\s?/.test(lines[index])) {
        const paragraph = document.createElement("p");
        appendInlineMarkdown(paragraph, lines[index++].replace(/^\s*>\s?/, ""));
        quote.append(paragraph);
      }
      fragment.append(quote);
      continue;
    }
    const paragraphLines = [];
    while (
      index < lines.length
      && lines[index].trim()
      && !/^\s*```/.test(lines[index])
      && !/^\s{0,3}#{1,3}\s+/.test(lines[index])
      && !/^\s*([-*+]\s+|\d+[.)]\s+)/.test(lines[index])
      && !/^\s*>\s?/.test(lines[index])
    ) {
      paragraphLines.push(lines[index++].trim());
    }
    // 流式文本可能暂时停在「## 」等未完成标记；每轮至少消费一行。
    if (!paragraphLines.length) paragraphLines.push(lines[index++].trim());
    const paragraph = document.createElement("p");
    appendInlineMarkdown(paragraph, paragraphLines.join(" "));
    fragment.append(paragraph);
  }
  return fragment;
}
