/** 工作台 Markdown 流式渲染回归：未完成的标记不能阻塞事件循环。 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { test } from "node:test";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const html = readFileSync(path.join(desktopRoot, "web/workbench.html"), "utf8");
const start = html.indexOf("    function appendInlineMarkdown(");
const end = html.indexOf("    function setMessageContent(", start);
assert.ok(start >= 0 && end > start, "找不到工作台的 Markdown 渲染函数");
const renderer = html.slice(start, end);

function render(input) {
  // 在独立 VM 中执行真实页面函数，并设置超时；回归时会明确失败，而非挂住测试。
  const document = {
    createDocumentFragment: () => ({ children: [], append(node) { this.children.push(node); } }),
    createElement: (tag) => ({ tag, children: [], append(node) { this.children.push(node); } }),
    createTextNode: (text) => ({ text }),
  };
  return vm.runInNewContext(`${renderer}\nrenderMarkdown(${JSON.stringify(input)})`, { document }, { timeout: 200 });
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
