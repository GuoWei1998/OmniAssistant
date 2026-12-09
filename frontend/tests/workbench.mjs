// Run with an isolated backend, Worker and model fixture (deploy/test_stack.py).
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
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.goto(url);
  await page.getByRole("button", { name: "创建账号" }).click();
  await page.getByLabel("用户名").fill("ui-" + randomUUID());
  await page.getByLabel("密码", { exact: true }).fill("fixture-password-only");
  await page.getByRole("button", { name: "注册并登录" }).click();
  await page.getByRole("button", { name: "创建第一个工作区" }).click();
  await page.getByPlaceholder("工作区名称").fill("示例仓库");
  await page.getByRole("button", { name: "创建工作区", exact: true }).click();
  await page
    .getByLabel("代码文件")
    .setInputFiles({ name: "sample.txt", mimeType: "text/plain", buffer: Buffer.from("original") });
  await page.getByRole("button", { name: "保存快照" }).click();
  await page.getByText("已保存快照", { exact: false }).waitFor();
  await page.getByRole("button", { name: "新建会话", exact: true }).click();
  await page.getByLabel("会话名称").fill("浏览器修复测试");
  await page.getByRole("button", { name: "创建会话", exact: true }).click();
  await page.getByRole("textbox", { name: "任务", exact: true }).fill("Fix the sample");
  await page.getByText("快照与导出文件", { exact: true }).click();
  await page.getByLabel("导出相对路径，每行一个").fill("sample.txt");
  await page.getByRole("button", { name: "提交任务" }).click();
  await page.getByRole("button", { name: "批准一次" }).waitFor();
  await page.reload();
  await page.getByRole("button", { name: "批准一次" }).click();
  await page.getByRole("button", { name: "下载 sample.txt", exact: false }).waitFor();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 sample.txt", exact: false }).click();
  if ((await download).suggestedFilename() !== "sample.txt") throw Error("Unexpected artifact");
  await page.getByRole("button", { name: "用量", exact: true }).click();
  await page.getByRole("cell", { name: "300", exact: true }).waitFor();
  if (errors.length) throw Error(errors.join("\n"));
  console.log("Workbench browser acceptance passed.");
} finally {
  await browser?.close();
  preview.kill();
}
