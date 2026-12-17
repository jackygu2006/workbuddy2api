# workbuddy2api

> 把 **CodeBuddy / WorkBuddy（腾讯代码助手）** 的订阅，转换成 **OpenAI 兼容 API**，让你能在任何支持 OpenAI 协议的客户端（ZCode、Cherry Studio、NextChat、LobeChat 等）里复用它。

> **2026-12 适配 WorkBuddy AI 5.12.5**：新版客户端把 auth 文件里的 token 加密成
> `{"$wbEncrypted":1,"envelope":"..."}`，并且国际版（`www.workbuddy.ai`）的聊天/刷新
> 端点与国内版不同。本版本已支持自动解密、按域名选择后端、补齐网关校验头，
> 并默认使用 `deepseek-v4.1-flash`。升级客户端后若密钥变化，运行
> `node tools/extract_atrest_key.mjs` 重新提取即可。

> ⚠️ **关于 Codex CLI**：新版 Codex CLI 已不再支持 `wire_api = "chat"`，只支持 `completions` 格式，因此**本工具无法直接接入 Codex CLI**，请改用下方「OpenAI 兼容客户端」方案。

[English](#english) · [中文文档](#中文文档)

---

<a name="chinese"></a>
## 中文文档

一个极简的本地协议转换器（proxy / adapter）：读取你本机已登录的 CodeBuddy / WorkBuddy 桌面端凭据，把它的对话能力包装成标准的 OpenAI `/v1/chat/completions`、`/v1/models` 接口。**不碰登录授权、不碰你已有的客户端配置、跨平台、单文件。**

### ✨ 特性

- 🔄 **OpenAI 兼容**：标准 `/v1/chat/completions`（支持流式 SSE 与非流式）、`/v1/models`、`/health`。
- 🛠️ **Function Calling（工具调用）**：支持请求里的 `tools`，返回 OpenAI 格式的 `tool_calls`，可在 ZCode / Cherry Studio 等 agent 客户端里驱动工具、多轮回传结果。
- 🪶 **单文件、极简**：核心就一个 `converter.py`，不复杂。
- 🔐 **零授权改动**：直接读取本机桌面端已登录的 auth 文件，不重新登录、不存密码。
- 🖥️ **跨平台**：自动定位 macOS / Windows / Linux（含 WSL）上的登录文件。
- 🛡️ **安全**：默认只监听 `127.0.0.1`；工具的声明与执行都由客户端负责，转换器只做鉴权与透传。
- ⚡ **流式输出**：实时增量 token，体验与原生 OpenAI 流式一致。

### 🧠 它是怎么工作的

```
ZCode / Cherry Studio / 任意 OpenAI 客户端
        │  POST /v1/chat/completions  (标准 OpenAI 协议，含 tools)
        ▼
┌────────────────────┐
│  converter.py      │  ← 本地 FastAPI 服务 (127.0.0.1:8787)
│  读 token + 注入   │
│  鉴权 header + 透传│
└────────────────────┘
        │  POST /v2/chat/completions  (带 Authorization/X-User-Id/网关校验头)
        ▼
┌────────────────────────────────┐
│  www.workbuddy.ai (国际版)     │  ← 原生标准 OpenAI 协议
│  或 copilot.tencent.com (国内) │     含原生 tools / tool_calls / SSE 流式
└────────────────────────────────┘
```

转换器直连 CodeBuddy 后端：国际版走 `www.workbuddy.ai/v2/chat/completions`，国内版走
`copilot.tencent.com/v2/chat/completions`。该后端本身就是**标准 OpenAI chat/completions 协议**。转换器只做两件事：①读取本机登录凭据并注入鉴权/网关校验 header；②在本地 `/v1/*` 与后端 `/v2/*` 之间透传。因为后端原生支持 `tools` / `tool_calls`，function calling 是模型自带能力，**无需任何 prompt 注入或文本解析**。token 过期时转换器会自动调刷新接口并回写（加密文件会按原格式重新加密）。

> 后端只接受流式请求：转换器始终以 `stream=true` 调用后端。客户端要流式就直接转发 SSE；客户端要非流式时，转换器把后端 SSE 聚合成单个 `chat.completion` 返回。所以两种模式行为一致。

> WorkBuddy 网关要求**第一条消息必须是 `system`**。客户端没带时，转换器会自动补一条
> 最小 system 声明（`You are a helpful assistant.`）；客户端带了 system 但不在第一条时，
> 转换器会把所有 system 消息移到最前面。不会修改用户输入。

> 历史版本曾通过「调 CLI + `<tool_call>` 文本标签解析」实现 function calling，但在嵌套 agent（subagent）场景下，subagent 的输出会夹带标签污染对话。**v2.0 改为直连后端，彻底解决了这个问题。**

### 📦 前置条件

1. 已安装并**登录** CodeBuddy / WorkBuddy 桌面端（[腾讯云 CodeBuddy 官网](https://www.codebuddy.ai/)）。转换器会自动在这些位置找登录态：
   - **macOS**：`~/Library/Application Support/CodeBuddyExtension/Data/Public/auth/*.info`
   - **Windows**：`%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\*.info`
   - **Linux**：`~/.local/share/CodeBuddyExtension/Data/Public/auth/*.info`（遵循 `XDG_DATA_HOME`）
   - 同时存在国际版和国内版时，优先使用 `workbuddy-desktop-ai.info`（国际版），其次 `workbuddy-desktop.info`，否则取最新修改的 `*.info`；也可用 `--auth-file` 手动指定。
2. **Python 3.8+**（无需 Node.js，不再依赖 CLI）。
3. 安装依赖（一次性，依赖见 `requirements.txt`）：
   ```bash
   pip install -r requirements.txt
   # 等价于：pip install fastapi "uvicorn[standard]" httpx cryptography
   ```
4. **WorkBuddy 5.x 的加密 auth 文件**：需要 at-rest secret。转换器会按顺序尝试
   `--at-rest-key`、环境变量 `WORKBUDDY_AT_REST_SECRET_KEY`、`~/.workbuddy2api/atrest.key`、
   `~/.codebuddy2openai/atrest.key`（旧名称兼容）、项目目录下的 `atrest.key`、
   以及内置的已知版本密钥。若客户端升级后密钥变化，运行一次（需要 Node.js 22+）：
   ```bash
   node tools/extract_atrest_key.mjs
   ```
   它会把当前客户端的密钥写到 `~/.workbuddy2api/atrest.key`（权限 600）。

### 🚀 快速开始

```bash
# 1. 克隆
git clone https://github.com/jackygu2006/workbuddy2api.git
cd workbuddy2api

# 2. 装依赖（建议用虚拟环境）
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 3. 启动（确保 CodeBuddy / WorkBuddy 桌面端已登录）
.venv/bin/python converter.py
# 看到「✅ 监听 http://127.0.0.1:8787」即成功
```

启动时会做一次预检，打印平台、客户端版本、登录文件、账号、域名、后端地址、at-rest 密钥来源和 token 状态。

### 🛠️ Function Calling（工具调用）

后端原生支持标准 OpenAI function calling。客户端（如 ZCode / Cherry Studio）在请求里带 `tools`，模型原生返回 `tool_calls`（`finish_reason:"tool_calls"`），客户端执行工具后把 `role:"tool"` 的结果回传即可——和直连 OpenAI 完全一致。流式、非流式、多轮工具调用都支持。

### 🔌 接入客户端

⚠️ **关于 Codex CLI（重要）**：新版本 Codex CLI 已**移除** `wire_api = "chat"` 的支持，目前只认 `completions` 格式，因此**本转换器无法直接接入 Codex CLI**。仓库里的 `codex-codebuddy.example.toml` 仅作历史/参考保留，实测在当前 Codex 上跑不通，请不要照抄。

✅ **可用方式 —— 任何标准 OpenAI 兼容客户端**（走 `/v1/chat/completions`）。常见选择：

- **ZCode**（OpenAI 兼容 Agent）
- **Cherry Studio**
- **NextChat / LobeChat / Open WebUI**
- 任何支持自定义 `base_url` 的 OpenAI SDK 客户端

通用接入步骤（以这类客户端为例）：

1. 保持转换器运行：`python3 converter.py`
2. 在客户端的「自定义模型 / OpenAI 兼容」设置里：
   - **API Base / 接口地址**：`http://127.0.0.1:8787/v1`
   - **API Key**：留空（转换器默认不校验）；若启动时用了 `--api-key`，则填同一个
   - **模型名**：`deepseek-v4.1-flash`（免费；或 `hy4-flash` / `glm-5.4` / `kimi-k3` / `auto` 等，见下方列表）

示例配置（如果你用的客户端读 toml / 自定义 provider 片段）：

```toml
[model_providers.codebuddy]
name = "CodeBuddy (via local converter)"
base_url = "http://127.0.0.1:8787/v1"
env_key = "WORKBUDDY2API_KEY"
# 注意：本接口是 OpenAI chat 协议（/v1/chat/completions）。
# Codex CLI 因不再支持该 wire_api 而无法使用，请用 ZCode / Cherry Studio 等 OpenAI 兼容客户端。
```

### 🧪 curl 验证

```bash
# 列模型
curl http://127.0.0.1:8787/v1/models

# 非流式
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"你好"}]}'

# 流式
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","stream":true,"messages":[{"role":"user","content":"数1到5"}]}'
```

### 🤖 可用模型

默认模型：`deepseek-v4.1-flash`。`/v1/models` 返回的是程序内置的模型列表（不联网查询），包含以下全部模型：

| 模型 | 倍率 | 说明 |
|------|------|------|
| `deepseek-v4.1-flash` | **0.00x（免费）** | 默认模型，客户端里带礼物图标 |
| `hy4-flash` | **0.00x（免费）** | 客户端里带礼物图标 |
| `hy4` | 0.29x | 消耗额度 |
| `gpt-6.3-astra` / `gpt-6.2-astra` / `gpt-6-astra` | 4.34x / 4.34x / 6.67x | 皇冠，高端/付费 |
| `gpt-6.2-sol` / `gpt-6.1-sol` / `gpt-6-sol` | 1.09x / 1.33x / 1.33x | 皇冠 |
| `gpt-6.1-terra` / `gpt-6-luna` | 0.54x / 0.07x | 皇冠 |
| `gpt-5.6-sol` / `gpt-5.6-terra` / `gpt-5.6-luna` | 3.47x / 1.39x / 0.14x | 皇冠 |
| `grok-4.7` | 1.90x | 皇冠 |
| `gemini-3.8-flash` / `gemini-4-hydrogen` / `gemini-4-argon` | 0.95x / 1.38x / 2.04x | 皇冠 |
| `glm-5.4` / `glm-5.3` / `glm-5.3-flash` | 0.69x / 0.69x / 0.08x | 消耗额度 |
| `kimi-k3.1-pro-highspeed` / `kimi-k3` | 1.56x / 1.62x | 皇冠 |
| `minimax-m4` / `minimax-m3.1-flash` | 0.35x / 0.08x | 消耗额度 |
| `step-5` | 0.33x | 消耗额度 |

（倍率与图标来自 2026-12 的 WorkBuddy AI 5.12.5 客户端界面截图，仅作参考。）

**免费 vs 收费**：2026-12 的 WorkBuddy AI 5.12.5 客户端里，只有带礼物图标、倍率 `0.00x` 的两个模型不消耗额度：
`deepseek-v4.1-flash` 和 `hy4-flash`。其余模型都会按倍率消耗订阅额度
（0.07x–6.67x）；带皇冠图标的通常是高端/付费档。客户端顶部的 `Fast 0.15x` / `Max 1.33x`
是速度/推理档位，不是独立模型。具体计费以你的订阅和客户端显示为准。

> 旧模型名（`glm-5.2`、`glm-5.1`、`glm-5v-turbo`、`kimi-k2.7`、`kimi-k2.6`、`kimi-k2.5`、
> `deepseek-v4-pro`、`deepseek-v4-flash`、`minimax-m3-pay`、`hy3-preview-agent`、`auto`）
> 仍保留在 `/v1/models` 列表里，是否可用取决于后端。

### 📁 项目结构

```
workbuddy2api/
├── converter.py                     # 转换器主程序（单文件）
├── desensitize.py                   # 脱敏模块（可选，--desensitize 启用）
├── tools/extract_atrest_key.mjs     # WorkBuddy 5.x 加密 auth 密钥提取脚本
├── requirements.txt                 # Python 依赖
├── codex-codebuddy.example.toml     # provider 配置示例片段（仅供参考；Codex CLI 已不支持，见上方说明）
├── README.md
└── LICENSE
```

### 🔧 命令行参数

```
python3 converter.py [--host HOST] [--port PORT] [--api-key KEY] [--log PATH]
                     [--desensitize] [--skip-check] [--wsl]
                     [--auth-file PATH] [--at-rest-key BASE64] [--backend URL]
                     [--app-version VERSION]
```

| 参数 | 默认 | 说明 |
|------|------|------|
| `--host` | `127.0.0.1` | 监听地址 |
| `--port` | `8787` | 监听端口 |
| `--api-key` | 无 | 启用鉴权；客户端需带同样 key（`Authorization: Bearer KEY` 或 `X-Api-Key`）。也可用环境变量 `WORKBUDDY2API_KEY`（兼容旧名 `CODEBUDDY2OPENAI_KEY`）|
| `--log` | 无 | **开启日志并写到该文件**（如 `--log converter.log`）。不传则不记。也可用环境变量 `WORKBUDDY2API_LOG`（兼容旧名 `CODEBUDDY2OPENAI_LOG`）。|
| `--desensitize` | 关 | 启用脱敏：对 system 消息里的合规声明敏感词（DoS/exploit/credential/C2 等）插入零宽空格，缓解被后端内容审核误拦（见下方 FAQ）。|
| `--skip-check` | 否 | 跳过启动预检 |
| `--wsl` | 否 | 在 WSL 中读取 Windows 文件系统中的凭据 |
| `--auth-file` | 自动 | 手动指定 auth 文件（如国际版 `workbuddy-desktop-ai.info`） |
| `--at-rest-key` | 自动 | WorkBuddy 5.x 加密 auth 用的 at-rest secret（base64，44 字符） |
| `--backend` | 自动 | 覆盖后端地址；默认国际版 `https://www.workbuddy.ai`，国内版 `https://copilot.tencent.com` |
| `--app-version` | 自动 | 上报给网关的客户端版本，默认读取 `~/.workbuddy-ai/last-launch.json`（其次 `~/.workbuddy/last-launch.json`，都没有则用 `5.12.5`） |

示例：
```bash
python3 converter.py --log converter.log          # 记日志到当前目录 converter.log
python3 converter.py --log /tmp/cb.log            # 记到指定路径
python3 converter.py                              # 不记日志
```

每条日志记录：模型、是否流式、消息数、最后一条用户提问、耗时、finish_reason、工具调用、token 数；若后端内容审核拦截会标 `⚠️内容审核拦截`。**每次请求都用唯一 ID 串起来，并完整落盘**：发往后端的完整请求体（REQUEST BODY）、后端返回的完整内容（非流式是聚合后的 RESPONSE BODY，流式是后端原始的 RESPONSE RAW SSE）。排查"内容审核拦截""返回异常"等问题时，直接看日志里对应 ID 的完整报文即可。示例：

```
[2026-12-17 12:01:51] [99aa9277] ▶ REQUEST deepseek-v4.1-flash | stream=False | msgs=2 | last_user='只回复：pong'
[2026-12-17 12:01:51] [99aa9277] ── REQUEST BODY (发往后端) ──
{
  "model": "deepseek-v4.1-flash",
  "messages": [
    { "role": "system", "content": "You are a helpful assistant." },
    { "role": "user", "content": "只回复：pong" }
  ],
  "stream": true,
  "stream_options": { "include_usage": true }
}
[2026-12-17 12:01:52] [99aa9277] ◀ RESPONSE deepseek-v4.1-flash | 0.8s | finish=stop | tokens=18
[2026-12-17 12:01:52] [99aa9277] ── RESPONSE BODY ──
{ "id": "chatcmpl-…", "object": "chat.completion", "choices": [{ "message": { "role": "assistant", "content": "pong" }, "finish_reason": "stop" }], "usage": { … } }
```

请求体是转换器**实际发往后端**的内容，所以 `stream` 永远是 `true`、消息数包含自动补上的 system
消息（上面客户端只发了 1 条 user 消息，日志里是 `msgs=2`）。

### ❓ 常见问题

- **找不到登录文件**：在桌面端完成登录（不是只装、要登进去）。路径见上方「前置条件」。
- **auth 文件里是 `$wbEncrypted`，读不出 token**：WorkBuddy 5.x 加密了
  `accessToken` / `refreshToken`。先运行 `node tools/extract_atrest_key.mjs` 提取
  at-rest secret；或手动把 44 字符密钥写进 `~/.workbuddy2api/atrest.key`，
  或启动时加 `--at-rest-key`。
- **返回 400 `first message is not system prompt`**：WorkBuddy 网关要求第一条消息是
  `system`。本转换器会自动补一条；如果客户端自己带了 system 但不在第一条，转换器也会
  把它移到最前面。
- **返回 400 `request illegal` / “渠道校验失败”**：网关校验客户端头。本转换器会生成
  `X-Product`、`X-IDE-*`、`X-Conversation-*`、`X-Agent-*`、trace 等头；若仍失败，
  确认 `--app-version` 与已安装客户端一致（默认自动读取）。
- **客户端报 401**：转换器若用了 `--api-key`，客户端那边要带同样的 key；若是后端 401，可能是 token 失效（转换器会自动刷新，若仍失败需在桌面端重新登录）。
- **8787 端口被占用**：本机 Docker 等服务常占用 8787。换一个端口即可：
  `python3 converter.py --port 8788`，客户端 base_url 相应改成
  `http://127.0.0.1:8788/v1`。
- **响应慢**：可换 `deepseek-v4.1-flash` / `deepseek-v4-flash` 等更快的模型。
- **默认模型**：`deepseek-v4.1-flash`（国际版 5.12.5 里 0x 免费）。
- **"敏感内容"被拦截**：这是 CodeBuddy 后端的**内容审核**（腾讯合规策略），在模型推理之前就拦了。常见触发原因是客户端注入的 system prompt 里含安全相关英文术语（如 DoS / exploit / credential / C2 等——这些往往是客户端**合规声明模板**里的"拒绝作恶"措辞，属误伤）。两种应对：①用 `--log xxx.log` 在日志里看 `⚠️内容审核拦截` 标记定位是哪条请求；②加 `--desensitize` 启用脱敏模块（`desensitize.py`），它对 system 消息里的这类合规词插入零宽空格（人/模型读无差别，但后端关键词匹配失效），可显著降低被误拦概率。注意：脱敏只针对客户端固定模板，不能也不应绕过对用户真实有害输入的审核。

### ⚠️ 免责声明

本项目为个人学习与研究用途，非官方产品，与腾讯 / CodeBuddy / OpenAI 无任何关联。使用本工具即表示你已阅读并同意：仅在你拥有合法订阅的前提下使用，遵守相关服务条款，自负风险。

### 📄 开源协议

[MIT](./LICENSE)

---

<a name="english"></a>
# English

A minimal local **protocol converter / proxy** that exposes your already-logged-in **CodeBuddy / WorkBuddy (Tencent coding assistant)** subscription as a standard **OpenAI-compatible API**, so you can use it from any OpenAI-protocol client (ZCode, Cherry Studio, NextChat, LobeChat, Open WebUI, etc.). **No auth changes, no edits to your client config, cross-platform, single file.**

> **WorkBuddy AI 5.12.5 (2026-12)**: auth tokens are now stored as encrypted
> `$wbEncrypted` envelopes, and the international edition uses
> `https://www.workbuddy.ai` instead of `copilot.tencent.com`. This version decrypts
> the auth fields, picks the backend from the auth domain, adds the gateway
> headers required by WorkBuddy, and defaults to `deepseek-v4.1-flash`. If the client
> key changes after an update, run `node tools/extract_atrest_key.mjs` once. Install
> dependencies with `pip install -r requirements.txt`
> (or `pip install fastapi "uvicorn[standard]" httpx cryptography`).

> ⚠️ **Codex CLI note:** newer Codex CLI dropped `wire_api = "chat"` and only supports the `completions` format, so **this tool cannot be used with Codex CLI**. Use any OpenAI-compatible client instead.

### ✨ Features

- 🔄 **OpenAI-compatible**: standard `/v1/chat/completions` (streaming SSE and non-streaming), `/v1/models`, `/health`.
- 🛠️ **Function Calling**: forwards `tools` and returns standard OpenAI `tool_calls`, so agent clients can run tools and send results back over multiple turns.
- 🪶 **Single-file & minimal**: core is one `converter.py`.
- 🔐 **Zero-auth hassle**: reads the auth file already written by the logged-in desktop app; no extra login, no stored passwords.
- 🖥️ **Cross-platform**: auto-locates the auth file on macOS / Windows / Linux (including WSL).
- 🛡️ **Safe**: listens on `127.0.0.1` only; tools are declared and executed by the client, the converter only authenticates and forwards.
- ⚡ **Streaming**: incremental tokens, matching native OpenAI streaming.

### 🧠 How it works

```
Any OpenAI-compatible client
        │  POST /v1/chat/completions  (standard OpenAI, including tools)
        ▼
┌────────────────────┐
│  converter.py      │  ← local FastAPI service (127.0.0.1:8787)
│  read token + add  │
│  auth headers      │
└────────────────────┘
        │  POST /v2/chat/completions  (Authorization / X-User-Id / gateway headers)
        ▼
┌────────────────────────────────┐
│  www.workbuddy.ai (international) │  ← native OpenAI protocol
│  or copilot.tencent.com (China)   │     native tools / tool_calls / SSE
└────────────────────────────────┘
```

The converter talks directly to the CodeBuddy backend: `www.workbuddy.ai/v2/chat/completions`
for the international edition and `copilot.tencent.com/v2/chat/completions` for the China
edition. That backend already speaks **standard OpenAI chat/completions**, so the converter
only ① reads local credentials and adds the auth + gateway headers, and ② forwards between
local `/v1/*` and backend `/v2/*`. Because `tools` / `tool_calls` are native, function
calling needs no prompt injection or text parsing. Expired tokens are refreshed automatically
and written back (encrypted auth files are re-encrypted in the same format).

> The backend only accepts streaming requests, so the converter always calls it with
> `stream=true`. Streaming clients get the SSE passed through; non-streaming clients get a
> single `chat.completion` aggregated from the upstream SSE.

> The WorkBuddy gateway requires the **first message to be `system`**. If the client sends
> none, the converter prepends a minimal system message (`You are a helpful assistant.`).
> If the client sends system messages later in the list, the converter moves them to the
> front. User input is never modified.

### 📦 Prerequisites

1. CodeBuddy / WorkBuddy desktop app installed and **logged in**. The converter looks for the auth file at:
   - **macOS**: `~/Library/Application Support/CodeBuddyExtension/Data/Public/auth/*.info`
   - **Windows**: `%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\*.info`
   - **Linux**: `~/.local/share/CodeBuddyExtension/Data/Public/auth/*.info` (honours `XDG_DATA_HOME`)
   - When both editions are present, `workbuddy-desktop-ai.info` (international) is preferred,
     then `workbuddy-desktop.info`, otherwise the most recently modified `*.info` is used.
     You can also pass `--auth-file`.
2. **Python 3.8+** (Node.js is not required at runtime; the CLI is no longer used).
3. Install dependencies (once; see `requirements.txt`):
   ```bash
   pip install -r requirements.txt
   # same as: pip install fastapi "uvicorn[standard]" httpx cryptography
   ```
4. **Encrypted auth files (WorkBuddy 5.x)** need the at-rest secret. The converter tries, in order:
   `--at-rest-key`, the `WORKBUDDY_AT_REST_SECRET_KEY` environment variable,
   `~/.workbuddy2api/atrest.key`, `~/.codebuddy2openai/atrest.key` (legacy name),
   `atrest.key` in the project directory, and built-in known-version keys. If the client
   update changes the key, run (Node.js 22+ required):
   ```bash
   node tools/extract_atrest_key.mjs
   ```
   It writes the current key to `~/.workbuddy2api/atrest.key` (mode 600).

### 🚀 Quick Start

```bash
# 1. Clone
git clone https://github.com/jackygu2006/workbuddy2api.git
cd workbuddy2api

# 2. Install dependencies (a virtualenv is recommended)
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# 3. Start (make sure CodeBuddy / WorkBuddy is logged in)
.venv/bin/python converter.py
# You should see "✅ 监听 http://127.0.0.1:8787"
```

On startup the converter runs a preflight check and prints the platform, client version,
auth file, account, domain, backend URL, at-rest key source and token status.

Then point your OpenAI-compatible client at `http://127.0.0.1:8787/v1` (API base), leave
the API key blank unless you started the converter with `--api-key`, and use a model such as
`deepseek-v4.1-flash` (free) — see the model list in the Chinese section. Note: Codex CLI
is **not** supported (it dropped `wire_api = "chat"`); use ZCode, Cherry Studio, or any
other OpenAI-compatible client instead.

### 🧪 Verify with curl

```bash
# List models
curl http://127.0.0.1:8787/v1/models

# Non-streaming
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"Hello"}]}'

# Streaming
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","stream":true,"messages":[{"role":"user","content":"Count from 1 to 5"}]}'
```

### 🔧 Command-line options

```
python3 converter.py [--host HOST] [--port PORT] [--api-key KEY] [--log PATH]
                     [--desensitize] [--skip-check] [--wsl]
                     [--auth-file PATH] [--at-rest-key BASE64] [--backend URL]
                     [--app-version VERSION]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8787` | Listen port |
| `--api-key` | none | Require clients to send this key (`Authorization: Bearer KEY` or `X-Api-Key`). Also `WORKBUDDY2API_KEY` (legacy: `CODEBUDDY2OPENAI_KEY`) |
| `--log` | none | Enable logging to this file (e.g. `--log converter.log`). Also `WORKBUDDY2API_LOG` (legacy: `CODEBUDDY2OPENAI_LOG`) |
| `--desensitize` | off | Insert zero-width spaces into compliance keywords (DoS/exploit/credential/C2 …) in system messages to reduce false positives from backend moderation (see FAQ) |
| `--skip-check` | off | Skip the startup preflight check |
| `--wsl` | off | Read credentials from the Windows filesystem when running under WSL |
| `--auth-file` | auto | Explicit auth file path (e.g. the international `workbuddy-desktop-ai.info`) |
| `--at-rest-key` | auto | At-rest secret for WorkBuddy 5.x encrypted auth (base64, 44 chars) |
| `--backend` | auto | Override the backend URL; default `https://www.workbuddy.ai` (international) or `https://copilot.tencent.com` (China) |
| `--app-version` | auto | Client version reported to the gateway; read from `~/.workbuddy-ai/last-launch.json` (then `~/.workbuddy/last-launch.json`, else `5.12.5`) |

Each log entry records the model, streaming mode, message count, last user message,
elapsed time, `finish_reason`, tool calls and token usage; backend moderation blocks are
marked `⚠️内容审核拦截`. Each request gets a unique ID and its full request body plus full
response (aggregated for non-streaming, raw SSE for streaming) are written to the log.

### 📁 Project layout

```
workbuddy2api/
├── converter.py                     # main converter (single file)
├── desensitize.py                   # optional desensitizer (--desensitize)
├── tools/extract_atrest_key.mjs     # extracts the WorkBuddy 5.x at-rest key
├── requirements.txt                 # Python dependencies
├── codex-codebuddy.example.toml     # reference provider snippet only (Codex CLI unsupported)
├── README.md
└── LICENSE
```

### ❓ FAQ

- **Auth file not found**: log in to the desktop app (installing is not enough). Paths are listed under Prerequisites.
- **Auth file contains `$wbEncrypted` and the token cannot be read**: WorkBuddy 5.x encrypts
  `accessToken` / `refreshToken`. Run `node tools/extract_atrest_key.mjs`, write the 44-char
  key to `~/.workbuddy2api/atrest.key`, or pass `--at-rest-key`.
- **400 `first message is not system prompt`**: the gateway requires the first message to be
  `system`. The converter adds one automatically and moves client system messages to the front.
- **400 `request illegal` / "渠道校验失败"**: the gateway checks client headers. The converter
  generates `X-Product`, `X-IDE-*`, `X-Conversation-*`, `X-Agent-*` and trace headers. If it
  still fails, make sure `--app-version` matches the installed client (it is auto-detected).
- **Client gets 401**: if `--api-key` was used, the client must send the same key. A backend
  401 usually means the token is invalid; the converter refreshes it automatically, otherwise
  log in again in the desktop app.
- **Port 8787 is in use**: Docker and other services often use it. Start with
  `python3 converter.py --port 8788` and set the client base URL to
  `http://127.0.0.1:8788/v1`.
- **Slow responses**: try a faster model such as `deepseek-v4.1-flash` or `deepseek-v4-flash`.
- **Content blocked as "sensitive"**: this is the backend's content moderation, which runs
  before the model. Common triggers are security terms (DoS / exploit / credential / C2 …)
  in a client's fixed compliance system prompt. Use `--log xxx.log` to find the
  `⚠️内容审核拦截` entry, and/or enable `--desensitize` to insert zero-width spaces into those
  terms in system messages. This only mitigates false positives on fixed client templates; it
  does not and should not bypass moderation of genuinely harmful user input.

### ⚠️ Disclaimer

For personal learning and research only. Not affiliated with Tencent / CodeBuddy / OpenAI. Use only with a subscription you legally hold, in compliance with the relevant terms of service, at your own risk.

License: [MIT](./LICENSE)

---

<!-- SEO keywords -->
<sub>
**Keywords / 关键词:** workbuddy to openai · workbuddy2api · codebuddy to openai · codebuddy openai compatible api · codebuddy api proxy · codebuddy workbuddy openai adapter · tencent codebuddy openai · codebuddy glm-5.4 api · codebuddy kimi deepseek openai · openai compatible proxy local llm gateway · codebuddy function calling · codebuddy tool use tool_calls · codebuddy zcode cherry studio · 腾讯代码助手 openai · codebuddy 转 openai · codebuddy 接入 zcode cherry studio · 本地大模型代理 openai 协议 · codebuddy 订阅 复用 · workbuddy api 转换 · codebuddy 工具调用
</sub>
