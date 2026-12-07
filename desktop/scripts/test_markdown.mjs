/** 工作台 Markdown 流式渲染回归：直接导入真实 ESM 模块并核对未完成标记不阻塞。 */

import assert from "node:assert/strict";
import { test } from "node:test";
import { renderMarkdown } from "../web/markdown.js";

function render(input) {
  globalThis.document = {
    createDocumentFragment: () => ({ children: [], append(...nodes) { this.children.push(...nodes); } }),
    createElement: (tag) => ({ tag, children: [], append(...nodes) { this.children.push(...nodes); } }),
    createTextNode: (text) => ({ text }),
  };
  return renderMarkdown(input);
}

test("流式输入停在空列表标记或未完成标题时仍能返回", () => {
  assert.equal(render("- ").children[0].tag, "ul");
  assert.equal(render("1. ").children[0].tag, "ol");
  assert.equal(render("## ").children[0].tag, "p");
});

test("完整标题和列表继续正常渲染", () => {
  const result = render("## 标题\n- 第一项\n- 第二项");
  assert.equal(result.children[0].tag, "h2");
  assert.equal(result.children[1].tag, "ul");
  assert.equal(result.children[1].children.length, 2);
});

test("源码核对表格生成表头和数据行，并保留转义竖线", () => {
  const result = render("| 行号 | 参数 |\n| --- | --- |\n| L124 | `read_stream: A \\| B` |\n| L125 | `write_stream` |");
  const wrapper = result.children[0];
  assert.equal(wrapper.tag, "div");
  assert.equal(wrapper.className, "markdown-table-scroll");
  const table = wrapper.children[0];
  assert.equal(table.tag, "table");
  assert.equal(table.children[0].children[0].children[0].children[0].text, "行号");
  const rows = table.children[1].children;
  assert.equal(rows.length, 2);
  const code = rows[0].children[1].children.find((child) => child.tag === "code");
  assert.equal(code.textContent, "read_stream: A | B");
});

test("未完成的表格分隔行按普通段落渲染", () => {
  const result = render("| 行号 | 参数 |\n| --- | -");
  assert.equal(result.children.length, 1);
  assert.equal(result.children[0].tag, "p");
});
