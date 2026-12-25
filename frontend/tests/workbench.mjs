// Run with an isolated backend, Worker and model fixture (deploy/test_stack.py).
import { readFile } from "node:fs/promises";
import { chromium } from "playwright-core";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:net";
import { randomUUID } from "node:crypto";

const probe = createServer();
probe.listen(0, "127.0.0.1");
await once(probe, "listening");
const port = probe.address().port;
await new Promise((resolve) => probe.close(resolve));
const url = "http://127.0.0.1:" + port;
const preview = spawn(
  process.execPath,
  [
    "node_modules/vite/bin/vite.js",
    "preview",
    "--host",
    "127.0.0.1",
    "--port",
    String(port),
    "--strictPort",
  ],
  { env: { ...process.env, BACKEND_URL: process.env.OMNI_TEST_BACKEND }, stdio: "inherit" },
);
let browser;
try {
  for (let attempt = 0; attempt < 60; attempt++) {
    if (
      await fetch(url)
        .then((r) => r.ok)
        .catch(() => false)
    )
      break;
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  browser = await chromium.launch({ executablePath: process.env.OMNI_TEST_BROWSER });
  const page = await browser.newPage();
  // Simulate browsers that omit randomUUID on a non-secure origin.
  await page.addInitScript(() => Object.defineProperty(crypto, "randomUUID", {value: undefined}));
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.goto(url);
  await page.getByRole("button", { name: "创建账号" }).click();
  const username = "ui-" + randomUUID();
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码", { exact: true }).fill("fixture-password-only");
  await page.getByRole("button", { name: "注册并登录" }).click();
  await page.getByRole("button", {name:"退出", exact:true}).click();
  await page.getByLabel("用户名").fill(username);
  await page.getByLabel("密码", {exact:true}).fill("incorrect-password");
  await page.getByRole("button", {name:"登录", exact:true}).click();
  await page.getByRole("alert").filter({hasText:"用户名或密码不正确"}).waitFor();
  await page.getByLabel("密码", {exact:true}).fill("fixture-password-only");
  await page.getByRole("button", {name:"登录", exact:true}).click();
  const task = page.getByRole("textbox", { name: "任务", exact: true });
  await task.waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", {name: "会话菜单"}).click();
  await page.getByRole("button", {name: "新建会话"}).click();
  if (await page.locator("aside").isVisible()) throw Error("Mobile sidebar remained open");
  if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth))
    throw Error("Chat overflows narrow viewport");
  if (await page.getByText("文件选项", {exact:true}).count()) throw Error("Obsolete file options visible");
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.getByRole("button", {name: /上下文用量/}).hover();
  await page.getByText("暂无用量，任务完成后更新。").waitFor();
  const projects = page.locator(".history-section > summary", {hasText: "项目"});
  await projects.click();
  if (await page.getByRole("button", {name:"新建项目"}).isVisible()) throw Error("Projects still expanded");
  await projects.click();
  await page.getByRole("button", {name:"新建项目"}).waitFor();
  await task.fill("Reply hello");
  await task.dispatchEvent("keydown", {key: "Enter", isComposing: true});
  await task.press("Shift+Enter");
  if (await task.inputValue() !== "Reply hello\n") throw Error("IME or multiline input submitted");
  await task.fill("Reply hello");
  // Lose the first response after commit, then retry with the same request key.
  await page.route("**/api/v1/sessions/start", async route => {
    const result = await route.fetch();
    if (!result.ok()) throw Error("First send failed: " + result.status());
    await route.abort();
  }, {times: 1});
  await task.press("Enter");
  await page.getByRole("alert").waitFor();
  await page.reload();
  if (await task.inputValue() !== "Reply hello") throw Error("Draft lost after first send failure");
  await task.press("Enter");
  await page.getByText("Hello from the fixture", {exact: true}).waitFor();
  if (await page.locator(".sessions button").count() !== 1) throw Error("Duplicate first session");
  await page.getByRole("button", {name: /上下文用量，已用/}).hover();
  await page.locator(".meter-panel").getByText(/tokens/).waitFor();
  const chats = page.locator(".history-section > summary", {hasText: "对话"});
  await chats.click();
  if (await page.locator(".sessions button").first().isVisible()) throw Error("Chats still expanded");
  await chats.click();
  await task.fill("Draft to restore");
  await page.getByRole("button", {name: "新建会话"}).click();
  await page.locator(".sessions button").first().click();
  if (await task.inputValue() !== "Draft to restore") throw Error("Missing session draft");
  await page.getByRole("button", {name: "新建会话"}).click();
  await page.route("**/api/v1/workspaces/*/snapshots", route => route.fulfill({status: 503, body: "test failure"}), {times: 1});
  await page.locator(".composer").evaluate(el => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(["original"], "sample.txt", {type: "text/plain"}));
    el.dispatchEvent(new DragEvent("drop", {bubbles: true, dataTransfer}));
  });
  await page.getByRole("button", { name: "重试" }).click();
  await page.getByText("已上传", {exact: true}).waitFor();
  await page.getByLabel("添加附件").setInputFiles({name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("notes")});
  await page.getByLabel("移除 notes.txt").click();
  await page.getByLabel("添加附件").setInputFiles({name: "more.txt", mimeType: "text/plain", buffer: Buffer.from("more")});
  await task.fill("Fix the sample");
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByRole("button", { name: "批准一次" }).waitFor();
  await page.reload();
  await page.locator("article.approval .added").filter({hasText: "+fixed"}).waitFor();
  await page.locator("article.approval .removed").filter({hasText: "-original"}).waitFor();
  await page.getByRole("button", { name: "批准一次" }).click();
  await page.getByRole("button", { name: "下载 sample.txt", exact: false }).waitFor();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 sample.txt", exact: false }).click();
  if ((await download).suggestedFilename() !== "sample.txt") throw Error("Unexpected artifact");
  await task.fill("Revise by command");
  await task.press("Enter");
  const approval = page.locator("article.approval");
  await approval.getByText("工作目录：'.'", {exact: true}).waitFor();
  await approval.getByText(/命令参数：.*fixture-append/).waitFor();
  const autoApprove = page.getByRole("switch", {name:"自动审批"});
  if (await autoApprove.isChecked()) throw Error("Auto-approval unexpectedly enabled");
  await autoApprove.click();
  await page.getByText("execute_command · 自动批准", {exact:true}).waitFor();
  const previews = page.getByRole("button", {name:"预览 sample.txt"});
  await previews.nth(1).waitFor();
  await page.reload();
  if (!await autoApprove.isChecked()) throw Error("Auto-approval setting lost on reload");
  await autoApprove.click();
  await previews.nth(1).click();
  await page.getByText("fixed again", {exact:true}).waitFor();
  const downloads = page.getByRole("button", {name:"下载 sample.txt"});
  for (const [index, expected] of ["fixed", "fixed again"].entries()) {
    const incoming = page.waitForEvent("download");
    await downloads.nth(index).click();
    const file = await incoming;
    if (await readFile(await file.path(), "utf8") !== expected) throw Error("Incorrect artifact version");
  }
  if (await page.getByRole("button", {name:"下载 more.txt"}).count()) throw Error("Unchanged input was exported");
  await page.getByRole("button", { name: "用量", exact: true }).click();
  await page.getByRole("cell", { name: "501", exact: true }).waitFor();
  await page.getByRole("button", {name:"新建项目"}).click();
  await page.getByLabel("项目名称").fill("阅读笔记");
  await page.getByRole("button", {name:"创建", exact:true}).click();
  for (let i = 0; i < 2; i++) {
    await page.getByRole("button", {name:"在项目中新建对话"}).click();
    await page.reload();
    await task.fill("Reply hello");
    await task.press("Enter");
    await page.getByText("Hello from the fixture", {exact:true}).waitFor();
    await page.getByRole("button", {name:"阅读笔记", exact:true}).click();
  }
  await page.reload();
  const threads = page.locator(".project-home .sessions button");
  await threads.nth(1).waitFor();
  if (await threads.count() !== 2) throw Error("Wrong project conversations");
  await threads.first().click();
  await page.getByText("Hello from the fixture", {exact:true}).waitFor();
  await page.getByRole("button", {name:"新建会话"}).click();
  await page.getByRole("heading", {name:"新对话",exact:true}).waitFor();
  if (await page.locator(".project-threads").count()) throw Error("Ordinary chat retained project");
  // Plan mode is read-only, survives reload and never follows the automatic tool switch.
  await autoApprove.click();
  async function beginPlan() {
    await page.getByRole("button", {name:"新建会话"}).click();
    await page.getByLabel("运行模式").selectOption("plan");
    await page.getByLabel("添加附件").setInputFiles({name:"sample.txt",mimeType:"text/plain",buffer:Buffer.from("original")});
    await page.getByText("已上传", {exact:true}).waitFor();
    await task.fill("Plan sample change");
    await page.getByRole("button",{name:"发送",exact:true}).click();
    await page.locator(".plan-card").getByRole("status").filter({hasText:"待确认"}).waitFor();
  }
  await beginPlan();
  await page.locator(".run-settings summary").click();
  await page.locator(".run-settings dt").filter({hasText:"最大步数"}).waitFor();
  if (await page.getByRole("button",{name:"批准一次"}).count()) throw Error("Read-only Plan requested a write approval");
  await page.reload();
  await page.getByRole("button",{name:"确认 v1 并执行"}).waitFor();
  if (await page.getByLabel("运行模式").inputValue() !== "plan") throw Error("Plan mode lost after reload");
  await autoApprove.click();
  // The server accepts confirmation but the response is lost. Reload must show the one execution.
  await page.route("**/plans/*/*/confirm",async route => {
    const result = await route.fetch();
    if (!result.ok()) throw Error("Plan confirmation failed: " + await result.text());
    await route.abort();
  }, {times:1});
  await page.getByRole("button",{name:"确认 v1 并执行"}).click();
  await page.getByRole("button",{name:"批准一次"}).waitFor();
  await page.route("**/runs/*/events",route => route.abort(),{times:1});
  await page.reload();
  await page.getByRole("button",{name:"批准一次"}).waitFor();
  await page.locator(".plan-card").getByRole("status").filter({hasText:"已确认"}).waitFor();
  if (await page.getByRole("button",{name:"确认 v1 并执行"}).count()) throw Error("Consumed plan could be confirmed again");
  await page.getByRole("button",{name:"批准一次"}).click();
  await page.getByRole("button",{name:"下载 sample.txt",exact:false}).waitFor();
  await beginPlan();
  await page.getByRole("button",{name:"拒绝此计划"}).click();
  await page.locator(".plan-card").getByRole("status").filter({hasText:"已拒绝"}).waitFor();
  await page.reload();
  await page.locator(".plan-card").getByRole("status").filter({hasText:"已拒绝"}).waitFor();
  await page.getByRole("button",{name:"补充要求，重新规划"}).click();
  await task.fill("Improve this plan");
  await page.getByRole("button",{name:"发送",exact:true}).click();
  await page.getByRole("button",{name:"确认 v2 并执行"}).waitFor();
  await page.getByRole("button",{name:"确认 v2 并执行"}).click();
  await page.getByRole("button",{name:"批准一次"}).waitFor();
  await page.getByRole("button",{name:"停止任务"}).click();
  await page.locator(".chat header .status").filter({hasText:"已取消"}).waitFor();
  await page.reload();
  await page.locator(".plan-card").getByRole("status").filter({hasText:"已失效"}).waitFor();
  if (await page.getByRole("button",{name:"确认 v2 并执行"}).count()) throw Error("Cancelled plan became reusable");
  if (errors.length) throw Error(errors.join("\n"));
  console.log("Workbench browser acceptance passed.");
} finally {
  await browser?.close();
  preview.kill();
}
