"use strict";

// 先转义整段输入；以下转换只生成固定标签，不解析 HTML、图片或链接。
function renderMarkdown(text) {
  const escaped = text.replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[char]));
  const bold = line => line.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  const output = [];
  let code = null;
  let list = null;
  let paragraph = [];
  function flushParagraph() {
    if (paragraph.length) output.push(`<p>${paragraph.join("<br>")}</p>`);
    paragraph = [];
  }
  function closeList() {
    if (list) output.push(`</${list}>`);
    list = null;
  }
  for (const line of escaped.split(/\r?\n/)) {
    if (/^\s*```/.test(line)) {
      flushParagraph();
      closeList();
      if (code === null) code = [];
      else {
        output.push(`<pre><code>${code.join("\n")}</code></pre>`);
        code = null;
      }
      continue;
    }
    if (code !== null) { code.push(line); continue; }
    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    const bullet = /^\s*(?:[-*+]\s+|\d+[.)]\s+)(.+)$/.exec(line);
    if (heading) {
      flushParagraph();
      closeList();
      const level = heading[1].length;
      output.push(`<h${level}>${bold(heading[2])}</h${level}>`);
    } else if (bullet) {
      flushParagraph();
      const type = /^\s*\d/.test(line) ? "ol" : "ul";
      if (list !== type) { closeList(); output.push(`<${type}>`); list = type; }
      output.push(`<li>${bold(bullet[1])}</li>`);
    } else {
      closeList();
      if (!line.trim()) flushParagraph();
      else paragraph.push(bold(line));
    }
  }
  flushParagraph();
  closeList();
  if (code !== null) output.push(`<pre><code>${code.join("\n")}</code></pre>`);
  return output.join("\n");
}

async function initializeTool() {
  const app = document.getElementById("tool-app");
  if (!app) return;
  const form = document.getElementById("tool-form");
  const container = document.getElementById("form-fields");
  const submit = document.getElementById("submit-button");
  const example = document.getElementById("example-button");
  const copy = document.getElementById("copy-button");
  const error = document.getElementById("form-error");
  const result = document.getElementById("result");
  const status = document.getElementById("result-status");
  const controls = new Map();
  const endpoint = `/api/tools/${encodeURIComponent(app.dataset.toolId)}`;
  let tool;
  let outputText = "";
  let busy = false;

  try {
    const response = await fetch(endpoint);
    if (!response.ok) throw new Error("工具加载失败，请刷新页面重试。");
    tool = await response.json();
    container.replaceChildren();
    for (const spec of tool.inputs) {
      const wrapper = document.createElement("div");
      wrapper.className = "form-field";
      const label = document.createElement("label");
      label.htmlFor = `field-${spec.name}`;
      label.textContent = spec.label + (spec.required ? " *" : "（选填）");
      const tag = spec.type === "textarea" ? "textarea" : spec.type === "select" ? "select" : "input";
      const control = document.createElement(tag);
      control.id = label.htmlFor;
      control.name = spec.name;
      control.required = spec.required;
      if (tag === "select") {
        const blank = document.createElement("option");
        blank.value = "";
        blank.textContent = "请选择";
        control.append(blank);
        for (const value of spec.options) {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = value;
          control.append(option);
        }
      } else {
        control.placeholder = spec.placeholder;
        if (tag === "textarea") control.rows = 5;
        else control.type = spec.type === "number" ? "number" : "text";
        if (spec.type === "number") control.step = "any";
        else control.maxLength = spec.max_length;
      }
      if (spec.default !== null) control.value = String(spec.default);
      controls.set(spec.name, control);
      wrapper.append(label, control);
      container.append(wrapper);
    }
    form.setAttribute("aria-busy", "false");
    submit.disabled = false;
    example.hidden = !tool.examples.length;
  } catch (failure) {
    container.replaceChildren();
    form.setAttribute("aria-busy", "false");
    error.textContent = failure.message;
    return;
  }

  example.addEventListener("click", () => {
    const values = tool.examples[0].inputs || {};
    for (const [name, control] of controls) {
      if (Object.hasOwn(values, name)) control.value = String(values[name] ?? "");
    }
    error.textContent = "";
  });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy || !form.reportValidity()) return;
    busy = true;
    submit.disabled = true;
    example.disabled = true;
    copy.disabled = true;
    form.setAttribute("aria-busy", "true");
    submit.textContent = "正在生成…";
    status.textContent = "正在整理你的想法，请稍候…";
    error.textContent = "";
    result.replaceChildren();
    outputText = "";
    for (const control of controls.values()) control.removeAttribute("aria-invalid");
    try {
      const inputs = Object.fromEntries([...controls].map(([name, control]) => [name, control.value]));
      const response = await fetch(`${endpoint}/run`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({inputs})
      });
      const data = await response.json();
      if (!response.ok) {
        if (data.field && controls.has(data.field)) {
          const control = controls.get(data.field);
          control.setAttribute("aria-invalid", "true");
          control.focus();
        }
        throw new Error(data.message || data.detail || "生成失败，请稍后重试。");
      }
      if (typeof data.output !== "string") throw new Error("生成结果格式异常，请稍后重试。");
      outputText = data.output;
      result.classList.toggle("plain-text", tool.output !== "markdown");
      if (tool.output === "markdown") result.innerHTML = renderMarkdown(outputText);
      else result.textContent = outputText;
      copy.disabled = false;
      status.textContent = "已生成 · 请核实事实并按需修改后使用。";
    } catch (failure) {
      error.textContent = failure instanceof TypeError ? "网络连接失败，请稍后重试。" : failure.message;
      status.textContent = "暂未生成内容。";
    } finally {
      busy = false;
      submit.disabled = false;
      example.disabled = false;
      form.setAttribute("aria-busy", "false");
      submit.textContent = "重新生成 ↗";
    }
  });

  copy.addEventListener("click", async () => {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(outputText);
      } else {
        const scratch = document.createElement("textarea");
        scratch.value = outputText;
        scratch.style.position = "fixed";
        scratch.style.opacity = "0";
        document.body.append(scratch);
        try {
          scratch.select();
          if (!document.execCommand("copy")) throw new Error("copy unavailable");
        } finally { scratch.remove(); }
      }
      copy.textContent = "已复制";
      window.setTimeout(() => { copy.textContent = "复制内容"; }, 1800);
    } catch {
      error.textContent = "复制未成功，请选中结果手动复制。";
    }
  });
}

initializeTool();
