#!/usr/bin/env node
/**
 * 从本机 WorkBuddy / CodeBuddy 客户端提取 auth 文件加密用的 at-rest secret。
 *
 * 原理：客户端主进程暴露了 electron.workbuddyStorage.loggerGet()，它返回
 * {"version":1,"atRestSecretKey":"..."}。脚本用 --inspect-brk 启动一个
 * 临时主进程，连上 Node inspector 调用该函数，然后把密钥写入
 * ~/.workbuddy2api/atrest.key（converter.py 会自动读取）。
 *
 * 用法：
 *   node tools/extract_atrest_key.mjs
 *   WORKBUDDY_APP_BINARY=/path/to/Electron node tools/extract_atrest_key.mjs
 *
 * 需要 Node.js 22+（内置 WebSocket）。脚本会短暂启动一个 WorkBuddy 进程；
 * 如果桌面端已在运行，新进程通常会在单实例检查后自行退出，不会影响现有窗口。
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const candidates = [
  process.env.WORKBUDDY_APP_BINARY,
  "/Applications/WorkBuddy AI.app/Contents/MacOS/Electron",
  "/Applications/WorkBuddy.app/Contents/MacOS/WorkBuddy",
  "/Applications/CodeBuddy.app/Contents/MacOS/CodeBuddy",
  path.join(process.env.LOCALAPPDATA || "", "Programs", "WorkBuddy AI", "WorkBuddy AI.exe"),
  path.join(process.env.LOCALAPPDATA || "", "Programs", "WorkBuddy", "WorkBuddy.exe"),
  "/opt/WorkBuddy/workbuddy",
  "/usr/bin/workbuddy",
].filter(Boolean);

const binary = candidates.find((candidate) => fs.existsSync(candidate));
if (!binary) {
  console.error("找不到 WorkBuddy / CodeBuddy 客户端可执行文件。");
  console.error("请用 WORKBUDDY_APP_BINARY 指定，例如：");
  console.error("  WORKBUDDY_APP_BINARY='/Applications/WorkBuddy AI.app/Contents/MacOS/Electron' node tools/extract_atrest_key.mjs");
  process.exit(1);
}

if (typeof WebSocket === "undefined") {
  console.error("当前 Node.js 没有内置 WebSocket，请使用 Node.js 22 或更高版本。");
  process.exit(1);
}

const port = 9300 + Math.floor(Math.random() * 500);
const child = spawn(binary, [`--inspect-brk=${port}`], {
  stdio: ["ignore", "ignore", "ignore"],
  env: process.env,
});

let exited = false;
child.once("exit", () => {
  exited = true;
});

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForInspector() {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    if (exited) throw new Error("客户端进程在 inspector 就绪前已退出");
    try {
      const response = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (response.ok) {
        const targets = await response.json();
        if (targets.length > 0) return targets[0].webSocketDebuggerUrl;
      }
    } catch {
      // inspector 还没起来
    }
    await sleep(150);
  }
  throw new Error("等待 inspector 超时");
}

async function extractKey() {
  const webSocketUrl = await waitForInspector();
  const ws = new WebSocket(webSocketUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = () => reject(new Error("连接 inspector 失败"));
  });

  let nextId = 0;
  const pending = new Map();
  let paused = null;
  ws.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.id && pending.has(message.id)) {
      pending.get(message.id)(message);
      pending.delete(message.id);
    } else if (message.method === "Debugger.paused") {
      paused = message.params;
    }
  };
  const send = (method, params = {}) =>
    new Promise((resolve) => {
      const id = ++nextId;
      pending.set(id, resolve);
      ws.send(JSON.stringify({ id, method, params }));
    });

  await send("Runtime.enable");
  await send("Debugger.enable");
  await send("Runtime.runIfWaitingForDebugger");

  const deadline = Date.now() + 15_000;
  while (!paused && Date.now() < deadline) await sleep(100);
  if (!paused) throw new Error("没有等到主进程暂停事件");

  const result = await send("Debugger.evaluateOnCallFrame", {
    callFrameId: paused.callFrames[0].callFrameId,
    expression:
      "process._linkedBinding('electron_browser_workbuddy_storage').loggerGet()",
    awaitPromise: true,
    returnByValue: true,
  });
  ws.close();

  const value = result?.result?.result?.value;
  if (typeof value !== "string") {
    throw new Error(`loggerGet() 没有返回字符串：${JSON.stringify(result)}`);
  }
  const payload = JSON.parse(value);
  if (!payload.atRestSecretKey) {
    throw new Error("loggerGet() 返回里没有 atRestSecretKey");
  }
  return payload.atRestSecretKey;
}

let key;
try {
  key = await extractKey();
} catch (error) {
  console.error(`提取失败：${error instanceof Error ? error.message : String(error)}`);
  console.error("如果客户端版本较新，可能不再暴露 loggerGet，或密钥已改为按机器生成。");
  process.exitCode = 1;
} finally {
  if (!exited) child.kill("SIGTERM");
}

if (key) {
  const target = path.join(os.homedir(), ".workbuddy2api", "atrest.key");
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, key + "\n", { mode: 0o600 });
  console.log(`已写入 ${target}`);
  console.log("现在可以直接运行 python3 converter.py（无需 --at-rest-key）。");
}
