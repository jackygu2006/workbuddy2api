#!/usr/bin/env python3
"""
workbuddy2api — 把 CodeBuddy / WorkBuddy 的订阅暴露成标准 OpenAI 兼容 API。

原理（直连后端，原生 function calling）：
  - 读取本机已登录的 CodeBuddy 桌面端凭据（auth 文件里的 token / uid / enterpriseId）。
  - 直接转发到 CodeBuddy 后端 `https://copilot.tencent.com/v2/chat/completions`。
    该后端本身就是标准 OpenAI chat/completions 协议（含原生 tools / tool_calls / SSE 流式）。
  - 转换器只做两件事：①注入鉴权 header（Authorization / X-User-Id 等）
    ②在本地 /v1/* 与后端 /v2/* 之间做路径映射与透传。
  - token 过期时自动调 `/v2/plugin/auth/token/refresh` 刷新，并回写 auth 文件。

跨平台：自动定位 auth 目录（macOS / Windows / Linux）。
依赖：fastapi + uvicorn + httpx（pip install fastapi "uvicorn[standard]" httpx）。

用法：
  python3 converter.py                       # 默认 127.0.0.1:8787
  python3 converter.py --port 9000
  python3 converter.py --api-key mysecret    # 启用客户端鉴权
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import struct
import sys
import threading
import time
import uuid
from pathlib import Path
import platform
from typing import Optional
import getpass

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # 仅旧版明文 auth 文件时不需要
    AESGCM = None

try:
    from desensitize import desensitize_body
except ImportError:  # 模块缺失时降级为不脱敏
    def desensitize_body(body, roles=("system",)):
        return body

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

BACKEND = "https://copilot.tencent.com"
DEFAULT_DOMAIN = "www.codebuddy.cn"
USER_AGENT = "workbuddy2api/3.0"
DEFAULT_MODEL = "deepseek-v4.1-flash"

# WorkBuddy 5.x 会把 auth 文件里的 accessToken / refreshToken 用 AES-256-GCM
# 加密成 {"$wbEncrypted":1,"envelope":"..."}。这个密钥是客户端构建时内置的
# “at-rest secret”，同一版本的客户端共用；可用 `tools/extract_atrest_key.mjs`
# 从本机客户端重新提取（客户端升级后可能变化）。
ATREST_KNOWN_SECRETS = [
    "Sik9U5aXhCdwTVEwsEySDOmDoB9r9ntFxHF1fst9LQI=",
]
ATREST_KEY_ENV = "WORKBUDDY_AT_REST_SECRET_KEY"
ATREST_KEY_FILES = [
    Path.home() / ".workbuddy2api" / "atrest.key",
    Path.home() / ".codebuddy2openai" / "atrest.key",  # 旧名称，兼容已提取的密钥
    Path(__file__).resolve().parent / "atrest.key",
]

ATREST_FRAMING = {"file": "WBEF1", "field": "WBEV1", "record": "WBER1", "stream": "WBES1"}
ATREST_FRAMING_TAG = {"file": 1, "field": 2, "record": 3, "stream": 4}


def _encode_length_prefixed(value: str) -> bytes:
    data = value.encode("utf-8")
    return struct.pack(">I", len(data)) + data


def _atrest_aad(key_id: str, suite: int, framing: str = "field") -> bytes:
    """与客户端 buildAuthenticatedContextAad(..., 'sym-v1') 完全一致。"""
    return (
        b"WB-AAD\x00"
        + b"\x01"
        + _encode_length_prefixed(ATREST_FRAMING[framing])
        + _encode_length_prefixed("sym-v1")
        + struct.pack(">I", suite)
        + _encode_length_prefixed(key_id)
        + bytes([ATREST_FRAMING_TAG[framing]])
        + b"\x00"  # optional uint64 sequence = absent
        + b"\x00"  # final = false / absent
    )


def _atrest_key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


def _atrest_key_from_secret(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _auth_file_key_id(path: Path) -> str | None:
    """读取 auth 文件里加密字段声明的 keyId，用于校验候选密钥。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        auth = raw.get("auth") or {}
        for field in ("accessToken", "refreshToken"):
            value = auth.get(field)
            if isinstance(value, dict) and value.get("$wbEncrypted"):
                envelope = json.loads(base64.b64decode(value["envelope"]))
                return envelope.get("keyId")
    except Exception:
        return None
    return None


def load_atrest_key(explicit: str | None = None,
                    expected_key_id: str | None = None) -> tuple[bytes | None, str]:
    """按优先级寻找 at-rest secret，返回 (派生后的 32 字节 key, 来源说明)。"""
    candidates: list[tuple[str, str]] = []
    if explicit:
        candidates.append(("命令行 --at-rest-key", explicit.strip()))
    env = os.environ.get(ATREST_KEY_ENV)
    if env:
        candidates.append((f"环境变量 {ATREST_KEY_ENV}", env.strip()))
    for path in ATREST_KEY_FILES:
        try:
            if path.is_file():
                candidates.append((str(path), path.read_text(encoding="utf-8").strip()))
        except OSError:
            pass
    for secret in ATREST_KNOWN_SECRETS:
        candidates.append(("内置已知版本密钥", secret))
    for source, secret in candidates:
        if not secret:
            continue
        try:
            raw = base64.b64decode(secret, validate=True)
        except Exception:
            continue
        if len(raw) == 32:
            key = _atrest_key_from_secret(secret)
            if expected_key_id and _atrest_key_id(key) != expected_key_id:
                continue
            return key, source
    return None, "未找到"


def _decrypt_atrest_field(value, key: bytes | None) -> str:
    if not isinstance(value, dict) or not value.get("$wbEncrypted"):
        return value
    if key is None:
        raise RuntimeError(
            "auth 文件里的 token 已加密，但未找到 at-rest key。"
            "请运行 `node tools/extract_atrest_key.mjs` 提取，或通过 --at-rest-key 指定。"
        )
    if AESGCM is None:
        raise RuntimeError("读取加密 token 需要安装 cryptography：pip install cryptography")
    envelope = json.loads(base64.b64decode(value["envelope"]))
    ciphertext = base64.b64decode(envelope["ciphertext"])
    auth_tag = base64.b64decode(envelope["authTag"])
    nonce = base64.b64decode(envelope["nonce"])
    # 当前客户端用 field framing 加密 auth 字段；也兼容整文件 framing。
    last_error: Exception | None = None
    for framing in ("field", "file"):
        try:
            aad = _atrest_aad(envelope["keyId"], envelope.get("suite", 1), framing)
            return AESGCM(key).decrypt(nonce, ciphertext + auth_tag, aad).decode("utf-8")
        except Exception as e:  # InvalidTag 时换 framing 再试
            last_error = e
    raise RuntimeError(f"解密 auth 字段失败：{last_error}")


def _encrypt_atrest_field(text: str, key: bytes | None) -> dict:
    if key is None:
        raise RuntimeError("回写加密 token 需要 at-rest key")
    if AESGCM is None:
        raise RuntimeError("回写加密 token 需要安装 cryptography：pip install cryptography")
    key_id = _atrest_key_id(key)
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, text.encode("utf-8"), _atrest_aad(key_id, 1, "field"))
    envelope = {
        "suite": 1,
        "keyId": key_id,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "authTag": base64.b64encode(sealed[-16:]).decode("ascii"),
        "ciphertext": base64.b64encode(sealed[:-16]).decode("ascii"),
    }
    return {
        "$wbEncrypted": 1,
        "envelope": base64.b64encode(
            json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        ).decode("ascii"),
    }


def detect_app_version() -> str:
    env = os.environ.get("WORKBUDDY_APP_VERSION")
    if env:
        return env
    for path in (
        Path.home() / ".workbuddy-ai" / "last-launch.json",
        Path.home() / ".workbuddy" / "last-launch.json",
    ):
        try:
            version = json.loads(path.read_text(encoding="utf-8")).get("version")
            if version:
                return str(version)
        except Exception:
            pass
    return "5.12.5"

# ---------------------------------------------------------------------------
# 平台相关：定位 auth 目录
# ---------------------------------------------------------------------------

def is_wsl():
    release = platform.release().lower()
    return "microsoft" in release or "wsl" in release


def get_win_home_fast():
    # 先尝试直接通过当前 Linux 用户名查找对应的 Windows 目录
    possible_username = getpass.getuser()
    candidate = f"/mnt/c/Users/{possible_username}"

    if os.path.exists(candidate):
        return candidate

    # 如果用户名不一致，遍历 /mnt/c/Users 寻找真正的用户目录
    users_dir = "/mnt/c/Users"
    ignore = {"Public", "Default", "Default User", "All Users", "desktop.ini"}

    if os.path.exists(users_dir):
        for entry in os.listdir(users_dir):
            if entry not in ignore and not entry.startswith("."):
                return os.path.join(users_dir, entry)


def auth_dirs(use_windows_auth: bool) -> list[Path]:
    home = Path.home()
    plat = sys.platform

    if is_wsl() and use_windows_auth:
        home = Path(get_win_home_fast())
        plat = "win32"
    
    if plat == "darwin":
        return [home / "Library" / "Application Support" / "CodeBuddyExtension" / "Data" / "Public" / "auth"]
    if plat == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        return [local / "CodeBuddyExtension" / "Data" / "Public" / "auth"]

    xdg = Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share"))
    return [xdg / "CodeBuddyExtension" / "Data" / "Public" / "auth"]


def find_auth_file(wsl: bool) -> Path | None:
    for d in auth_dirs(wsl):
        if d.is_dir():
            files = list(d.glob("*.info"))
            if not files:
                continue
            # 国际版（WorkBuddy AI）的 auth id 是 workbuddy-desktop-ai；
            # 国内版是 workbuddy-desktop。优先国际版，其次取最新修改的。
            for name in ("workbuddy-desktop-ai.info", "workbuddy-desktop.info"):
                preferred = d / name
                if preferred in files:
                    return preferred
            return max(files, key=lambda p: p.stat().st_mtime)
    return None


# ---------------------------------------------------------------------------
# Auth 凭据管理（读 + 自动刷新 + 回写）
# ---------------------------------------------------------------------------

class CredentialManager:
    """从 auth 文件读取凭据；支持 5.x 的 $wbEncrypted 加密字段。"""

    def __init__(self, path: Path, atrest_key: bytes | None = None,
                 atrest_source: str = "", backend_override: str | None = None):
        self.path = path
        self.atrest_key = atrest_key
        self.atrest_source = atrest_source
        self.backend_override = backend_override
        self._lock = threading.Lock()
        self._cached: dict | None = None
        self._raw: dict | None = None
        self._mtime: float = 0.0

    def _read_raw(self) -> dict:
        with open(self.path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _load_if_stale(self):
        """若文件 mtime 变了（外部刷新过），重新加载缓存。"""
        try:
            mt = self.path.stat().st_mtime
        except OSError:
            return
        if self._cached is None or mt != self._mtime:
            self._raw = self._read_raw()
            self._cached = self._decrypt_session(self._raw)
            self._mtime = mt

    def _decrypt_session(self, raw: dict) -> dict:
        s = json.loads(json.dumps(raw))
        auth = s.get("auth") or {}
        for field in ("accessToken", "refreshToken"):
            value = auth.get(field)
            if isinstance(value, dict) and value.get("$wbEncrypted"):
                auth[field] = _decrypt_atrest_field(value, self.atrest_key)
        s["auth"] = auth
        account = s.get("account") or {}
        if isinstance(account.get("nickname"), dict) and account["nickname"].get("$wbEncrypted"):
            try:
                account["nickname"] = _decrypt_atrest_field(account["nickname"], self.atrest_key)
            except Exception:
                pass
        s["account"] = account
        return s

    def _session(self) -> dict:
        self._load_if_stale()
        if self._cached is None:
            raise RuntimeError(f"无法读取 auth 文件：{self.path}")
        return self._cached

    def _is_expired(self) -> bool:
        s = self._session()
        expires_at = (s.get("auth") or {}).get("expiresAt") or 0
        if not expires_at:
            # 老格式可能没有 expiresAt，退回解析 JWT 的 exp。
            try:
                token = (s.get("auth") or {}).get("accessToken", "")
                payload = token.split(".")[1]
                expires_at = json.loads(
                    base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
                ).get("exp", 0) * 1000
            except Exception:
                expires_at = 0
        # 提前 60s 判定过期
        return time.time() * 1000 >= (expires_at - 60_000)

    def _api_base(self, auth: dict) -> str:
        if self.backend_override:
            return self.backend_override.rstrip("/")
        domain = (auth.get("domain") or "").lower()
        # 国际版 WorkBuddy 的网关就是 www.workbuddy.ai；国内版仍走
        # copilot.tencent.com（与旧版本保持一致）。
        if domain.endswith("workbuddy.ai"):
            return f"https://{domain}"
        return BACKEND

    def api_base(self) -> str:
        s = self._session()
        return self._api_base(s.get("auth") or {})

    def chat_url(self) -> str:
        return f"{self.api_base()}/v2/chat/completions"

    def _refresh(self):
        """调后端刷新 token，写回 auth 文件与缓存。"""
        s = self._session()
        auth = s.get("auth") or {}
        headers = self._build_headers_from(auth, s.get("account") or {})
        headers["X-Refresh-Token"] = auth.get("refreshToken", "")
        headers["X-Auth-Refresh-Source"] = "plugin"
        url = f"{self._api_base(auth)}/v2/plugin/auth/token/refresh"
        try:
            with httpx.Client(timeout=15) as c:
                r = c.post(url, headers=headers, json={})
            data = r.json()
        except Exception as e:
            raise RuntimeError(f"刷新 token 网络失败：{e}")
        if data.get("code") != 0 or not data.get("data"):
            raise RuntimeError(f"刷新 token 失败：{data.get('msg', data)}")
        new_auth = dict(data["data"])
        for field in ("accessToken", "refreshToken"):
            if isinstance(new_auth.get(field), dict):
                new_auth[field] = _decrypt_atrest_field(new_auth[field], self.atrest_key)
        # 继承部分字段
        new_auth["domain"] = new_auth.get("domain") or auth.get("domain")
        new_auth["lastRefreshTime"] = int(time.time() * 1000)
        # 计算 expiresAt（若后端没直接给）
        if not new_auth.get("expiresAt") and new_auth.get("expiresIn"):
            new_auth["expiresAt"] = int(time.time() * 1000) + new_auth["expiresIn"] * 1000
        if not new_auth.get("refreshExpiresAt") and new_auth.get("refreshExpiresIn"):
            new_auth["refreshExpiresAt"] = int(time.time() * 1000) + new_auth["refreshExpiresIn"] * 1000
        # 保留后端这次没返回的字段（例如 tokenType / scope / sessionState）。
        for key, value in auth.items():
            if key not in new_auth:
                new_auth[key] = value
        raw = json.loads(json.dumps(self._raw or s))
        raw_auth = dict(raw.get("auth") or {})
        encrypted_fields = {
            f for f in ("accessToken", "refreshToken")
            if isinstance(raw_auth.get(f), dict) and raw_auth[f].get("$wbEncrypted")
        }
        for key, value in new_auth.items():
            if key in encrypted_fields:
                raw_auth[key] = _encrypt_atrest_field(str(value), self.atrest_key)
            else:
                raw_auth[key] = value
        raw["auth"] = raw_auth
        # 原子写回
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        self._raw = raw
        self._cached = self._decrypt_session(raw)
        self._mtime = self.path.stat().st_mtime

    def _build_headers_from(self, auth: dict, account: dict) -> dict:
        domain = auth.get("domain") or DEFAULT_DOMAIN
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Authorization": f"Bearer {auth.get('accessToken','')}",
            "X-User-Id": account.get("uid", ""),
            "X-Domain": domain,
            "User-Agent": f"WorkBuddy/{CONFIG.get('app_version', '5.12.5')}",
        }
        enterprise_id = account.get("enterpriseId") or ""
        if enterprise_id:
            h["X-Enterprise-Id"] = enterprise_id
            h["X-Tenant-Id"] = enterprise_id
        return h

    def get_headers(self) -> dict:
        """返回带最新 token 的后端请求 header；必要时先刷新。"""
        with self._lock:
            if self._is_expired():
                self._refresh()
            s = self._session()
            return self._build_headers_from(s.get("auth") or {}, s.get("account") or {})

    def get_chat_headers(self) -> dict:
        """聊天请求专用：在鉴权 header 基础上补齐网关要求的渠道校验头。"""
        with self._lock:
            if self._is_expired():
                self._refresh()
            s = self._session()
            headers = self._build_headers_from(s.get("auth") or {}, s.get("account") or {})
            headers.update(_gateway_headers(CONFIG.get("app_version", "5.12.5")))
            return headers

    def summary(self) -> dict:
        s = self._session()
        auth = s.get("auth") or {}
        acct = s.get("account") or {}
        exp = auth.get("expiresAt", 0)
        return {
            "uid": acct.get("uid"),
            "nickname": acct.get("nickname"),
            "email": acct.get("email"),
            "enterpriseName": acct.get("enterpriseName"),
            "domain": auth.get("domain"),
            "api_base": self._api_base(auth),
            "token_expires_at": exp,
            "token_expired": self._is_expired(),
            "at_rest_key": self.atrest_source if self.atrest_key else "未找到",
        }


def _gateway_headers(app_version: str) -> dict:
    """WorkBuddy 网关的渠道校验头（与客户端 VlmUpstream 对齐）。"""
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    parent_span_id = secrets.token_hex(8)
    return {
        "X-Product": "SaaS",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": app_version,
        "X-Private-Data": "true",
        "x-requested-with": "XMLHttpRequest",
        "x-codebuddy-request": "1",
        "X-Conversation-ID": str(uuid.uuid4()),
        "X-Conversation-Request-ID": str(uuid.uuid4()),
        "acp-connection-id": str(uuid.uuid4()),
        "X-Conversation-Message-ID": str(uuid.uuid4()),
        "X-Request-ID": str(uuid.uuid4()),
        "X-Agent-Intent": "craft",
        "X-Agent-Purpose": "conversation",
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "b3": f"{trace_id}-{span_id}-1-{parent_span_id}",
        "X-B3-TraceId": trace_id,
        "X-B3-ParentSpanId": parent_span_id,
        "X-B3-SpanId": span_id,
        "X-B3-Sampled": "1",
        "X-Trace-ID": trace_id,
    }


# ---------------------------------------------------------------------------
# 模型列表
# ---------------------------------------------------------------------------

DEFAULT_MODELS = [
    # 2026-12 客户端里 0x 免费的模型
    "deepseek-v4.1-flash", "hy4-flash",
    # 其余 WorkBuddy AI 5.12.5 可选模型
    "hy4",
    "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra",
    "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol",
    "gpt-6.1-terra", "gpt-6-luna",
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "grok-4.7",
    "gemini-3.8-flash", "gemini-4-hydrogen", "gemini-4-argon",
    "glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.2", "glm-5.1", "glm-5v-turbo",
    "kimi-k3.1-pro-highspeed", "kimi-k3", "kimi-k2.7", "kimi-k2.6", "kimi-k2.5",
    "minimax-m4", "minimax-m3.1-flash", "minimax-m3-pay",
    "step-5",
    "deepseek-v4-pro", "deepseek-v4-flash",
    "hy3-preview-agent", "auto",
]

# 后端请求体里出现过的额外字段（透传时若客户端给了就保留）
PASSTHROUGH_BODY_KEYS = {
    "model", "messages", "tools", "tool_choice", "temperature",
    "max_tokens", "max_completion_tokens", "top_p", "stream",
    "stream_options", "stop", "presence_penalty", "frequency_penalty",
    "n", "response_format", "seed", "user", "reasoning_effort",
    "verbosity", "reasoning_summary",
}

# ---------------------------------------------------------------------------
# FastAPI 应用
# ---------------------------------------------------------------------------

app = FastAPI(title="workbuddy2api", version="3.0")
CONFIG: dict = {"api_key": "", "cred": None, "log_path": None,
                "desensitize": False, "app_version": detect_app_version()}  # cred: CredentialManager | None


# ---------------------------------------------------------------------------
# 日志（写文件）
# ---------------------------------------------------------------------------

_LOG_LOCK = threading.Lock()


def _log(msg: str):
    """写一行日志到 CONFIG['log_path'] 指定的文件（追加，带时间戳）。未设置则丢弃。"""
    path = CONFIG.get("log_path")
    if not path:
        return
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with _LOG_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass  # 日志失败不应影响主流程




def _truncate(s: str, n: int = 80) -> str:
    s = str(s).replace("\n", " ").strip()
    return s[:n] + ("…" if len(s) > n else "")


def _check_auth(authorization: Optional[str], x_api_key: Optional[str]):
    key = CONFIG["api_key"]
    if not key:
        return
    token = ""
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:].strip()
    if not token and x_api_key:
        token = x_api_key
    if token != key:
        raise HTTPException(status_code=401, detail={"error": {"message": "invalid api key", "type": "auth_error"}})


def _cred() -> CredentialManager:
    if CONFIG["cred"] is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "未找到登录凭据，请先在桌面端登录 CodeBuddy/WorkBuddy", "type": "auth_error"}})
    return CONFIG["cred"]


@app.get("/health")
def health():
    cred = CONFIG["cred"]
    info: dict = {"status": "ok", "platform": sys.platform, "python": sys.version.split()[0],
                  "auth_file": str(cred.path) if cred is not None else str(find_auth_file(False) or "(未找到)"),
                  "mode": "direct-proxy (native function calling)"}
    if cred is not None:
        try:
            info["credential"] = cred.summary()
        except Exception as e:
            info["credential_error"] = str(e)
    return info


@app.get("/v1/models")
def list_models(authorization: Optional[str] = Header(default=None),
                x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key")):
    _check_auth(authorization, x_api_key)
    data = [{"id": m, "object": "model", "created": 1700000000, "owned_by": "codebuddy"}
            for m in DEFAULT_MODELS]
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request,
                           authorization: Optional[str] = Header(default=None),
                           x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key")):
    _check_auth(authorization, x_api_key)
    cred = _cred()

    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail={"error": {"message": f"bad json: {e}", "type": "invalid_request_error"}})

    messages = payload.get("messages") or []
    if not messages:
        raise HTTPException(status_code=400, detail={"error": {"message": "messages is required", "type": "invalid_request_error"}})
    # WorkBuddy 网关要求第一条消息必须是 system；客户端不带时补一条最小声明。
    messages = _ensure_system_first(messages)

    # 构造后端 body：只透传已知的合法字段
    client_wants_stream = bool(payload.get("stream"))
    body = {k: payload[k] for k in PASSTHROUGH_BODY_KEYS if k in payload}
    body["messages"] = messages
    body.setdefault("model", DEFAULT_MODEL)
    # 后端只支持流式：始终以 stream=True 调后端，非流式由转换器聚合
    body["stream"] = True
    if "stream_options" not in body:
        body["stream_options"] = {"include_usage": True}

    # 可选：脱敏。缓解客户端合规模板（如 ZCode 的 system 声明）被后端误判为敏感词。
    # 只对 system 角色消息里的"合规声明高频词"插入零宽空格，不改用户输入。
    if CONFIG.get("desensitize"):
        body = desensitize_body(body, roles=("system",))

    # 日志：请求摘要
    model_name = payload.get("model", DEFAULT_MODEL)
    tool_names = [t.get("function", {}).get("name") for t in (payload.get("tools") or [])
                  if isinstance(t, dict)]
    last_user = _last_user_text(messages)
    rid = os.urandom(4).hex()
    _log(f"[{rid}] ▶ REQUEST {model_name} | stream={client_wants_stream} | msgs={len(messages)}"
         + (f" | tools={tool_names}" if tool_names else "")
         + (f" | last_user={_truncate(last_user, 60)!r}" if last_user else ""))
    # 完整请求体（发往后端的实际内容；若启用脱敏，这里已是脱敏后）
    _log(f"[{rid}] ── REQUEST BODY (发往后端) ──\n{json.dumps(body, ensure_ascii=False, indent=2)}")

    headers = cred.get_chat_headers()
    url = cred.chat_url()
    t0 = time.time()

    if client_wants_stream:
        return StreamingResponse(
            _stream_upstream(url, headers, body, model_name, t0, rid),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # 非流式：后端只支持流式，这里把后端 SSE 聚合成单个 chat.completion 响应
    try:
        async with httpx.AsyncClient(timeout=300) as c:
            async with c.stream("POST", url, headers=headers, json=body) as r:
                if r.status_code != 200:
                    raw = await r.aread()
                    _log(f"[{rid}] ✗ HTTP {r.status_code} | {model_name} | {_truncate(raw.decode('utf-8','replace'),200)}")
                    _log(f"[{rid}] ── ERROR BODY ──\n{raw.decode('utf-8','replace')}")
                    raise HTTPException(status_code=r.status_code, detail=_safe_err_raw(raw, r.status_code))
                collected = await _collect_stream(r)
    except HTTPException:
        raise
    except httpx.HTTPError as e:
        _log(f"[{rid}] ✗ 网络错误 | {model_name} | {e}")
        raise HTTPException(status_code=502, detail={"error": {"message": f"upstream error: {e}", "type": "upstream_error"}})
    _log_finish(model_name, t0, collected, rid)
    return JSONResponse(content=collected)


def _last_user_text(messages: list) -> str:
    """取最后一条 user 消息的文本，用于日志预览。"""
    for m in reversed(messages):
        if m.get("role") != "user":
            continue
        content = m.get("content", "")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    return str(blk.get("text", ""))
            return ""
        return str(content)
    return ""


def _ensure_system_first(messages: list) -> list:
    """确保第一条消息是 system（WorkBuddy 网关的硬性要求）。"""
    systems = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
    others = [m for m in messages if not (isinstance(m, dict) and m.get("role") == "system")]
    if not systems:
        systems = [{"role": "system", "content": "You are a helpful assistant."}]
    return systems + others


def _log_finish(model_name: str, t0: float, result: dict, rid: str = ""):
    """记录一次完成的请求：耗时 / finish_reason / usage / 工具调用 / 审核拦截 + 完整响应。"""
    elapsed = time.time() - t0
    prefix = f"[{rid}] " if rid else ""
    choice = (result.get("choices") or [{}])[0]
    finish = choice.get("finish_reason")
    msg = choice.get("message") or {}
    tcs = msg.get("tool_calls") or []
    usage = result.get("usage") or {}
    tag = ""
    if finish == "content-filter":
        tag = " ⚠️内容审核拦截"
    tc_names = [t.get("function", {}).get("name") for t in tcs]
    _log(f"{prefix}◀ RESPONSE {model_name} | {elapsed:.1f}s | finish={finish}{tag}"
         + (f" | tool_calls={tc_names}" if tc_names else "")
         + f" | tokens={usage.get('total_tokens', '?')}")
    # 完整响应体
    _log(f"{prefix}── RESPONSE BODY ──\n{json.dumps(result, ensure_ascii=False, indent=2)}")


async def _collect_stream(response: httpx.Response) -> dict:
    """消费后端的 OpenAI SSE 流，聚合成单个非流式 chat.completion 对象。

    合并所有 chunk 的 delta（content / tool_calls），并取 usage / finish_reason。
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    # tool_calls: index -> {id, name, arguments(分片拼接)}
    tool_calls: dict[int, dict] = {}
    model: str | None = None
    finish_reason: str | None = None
    usage: dict | None = None

    async for line in response.aiter_lines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        model = chunk.get("model") or model
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content_parts.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning_parts.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_calls.setdefault(idx, {"id": None, "name": None, "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]

    tcs = None
    if tool_calls:
        tcs = [
            {"id": v["id"], "type": "function",
             "function": {"name": v["name"], "arguments": v["arguments"]}}
            for _, v in sorted(tool_calls.items())
        ]
        finish_reason = finish_reason or "tool_calls"

    message = {"role": "assistant", "content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tcs:
        message["tool_calls"] = tcs
    return {
        "id": "chatcmpl-" + os.urandom(12).hex(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or "unknown",
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason or "stop"}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _safe_err_raw(raw: bytes, status: int) -> dict:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"error": {"message": raw.decode("utf-8", "replace")[:500], "type": "upstream_error", "code": status}}


async def _stream_upstream(url: str, headers: dict, body: dict,
                           model_name: str = "?", t0: float = 0.0, rid: str = ""):
    """把后端 SSE 原样转发给客户端（后端已是标准 OpenAI SSE，含 tool_calls）。

    同时轻量解析流，统计 finish_reason / tool_calls / usage 用于日志，不阻塞转发。
    完整原始 SSE 累积后落盘到日志（调试用）。
    """
    finish_reason = None
    tool_names: list[str] = []
    usage: dict = {}
    saw_filter = False
    buf = b""
    raw_parts: list[bytes] = []   # 累积完整原始 SSE
    prefix = f"[{rid}] " if rid else ""

    def _feed(chunk: bytes):
        nonlocal finish_reason, saw_filter, buf
        # 行缓冲解析：把累计的 chunk 按 data: 行切出来统计
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            if obj.get("usage"):
                usage.update(obj["usage"])
            for ch in obj.get("choices") or []:
                if ch.get("finish_reason"):
                    finish_reason = ch["finish_reason"]
                for tc in (ch.get("delta") or {}).get("tool_calls") or []:
                    nm = (tc.get("function") or {}).get("name")
                    if nm:
                        tool_names.append(nm)
            # 内容审核拦截常以 content-filter 或特殊中文文案返回
            try:
                text_repr = data.decode("utf-8", "replace")
            except Exception:
                text_repr = ""
            if "content-filter" in text_repr or "敏感" in text_repr or "审核" in text_repr:
                saw_filter = True

    try:
        async with httpx.AsyncClient(timeout=None) as c:
            async with c.stream("POST", url, headers=headers, json=body) as r:
                if r.status_code != 200:
                    err = await r.aread()
                    _log(f"{prefix}✗ HTTP {r.status_code} | {model_name} | {_truncate(err.decode('utf-8','replace'),200)}")
                    _log(f"{prefix}── ERROR BODY ──\n{err.decode('utf-8','replace')}")
                    yield _err_event(err, r.status_code)
                    return
                async for chunk in r.aiter_bytes():
                    if chunk:
                        raw_parts.append(chunk)
                        _feed(chunk)
                        yield chunk
    except httpx.HTTPError as e:
        _log(f"{prefix}✗ 网络错误 | {model_name} | {e}")
        yield _err_event(str(e).encode(), 502)

    # 流结束：输出完成日志
    elapsed = time.time() - t0 if t0 else 0
    tag = " ⚠️内容审核拦截" if (saw_filter or finish_reason == "content-filter") else ""
    _log(f"{prefix}◀ RESPONSE {model_name} | {elapsed:.1f}s | stream finish={finish_reason}{tag}"
         + (f" | tool_calls={tool_names}" if tool_names else "")
         + f" | tokens={usage.get('total_tokens', '?')}")
    # 完整原始 SSE（后端返回的全部内容）
    _log(f"{prefix}── RESPONSE RAW SSE ──\n{b''.join(raw_parts).decode('utf-8','replace')}")


def _safe_err(r: httpx.Response) -> dict:
    try:
        return {"error": r.json()}
    except Exception:
        return {"error": {"message": r.text[:500], "type": "upstream_error", "code": r.status_code}}


def _err_event(msg: bytes, status: int) -> bytes:
    # 以 OpenAI SSE 错误 chunk 形式返回
    import json as _json, time as _time
    chunk = {
        "error": {"message": msg.decode("utf-8", "replace")[:500], "type": "upstream_error", "code": status},
    }
    return f"data: {_json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def preflight(wsl: bool, cred: CredentialManager | None = None) -> bool:
    af = cred.path if cred is not None else find_auth_file(wsl)
    sys.stderr.write("==== 预检 ====\n")
    sys.stderr.write(f"平台      : {sys.platform}\n")
    sys.stderr.write(f"Python    : {sys.version.split()[0]}\n")
    sys.stderr.write(f"客户端    : WorkBuddy {CONFIG.get('app_version')}\n")
    sys.stderr.write(f"登录文件  : {af or '(未找到)'}\n")
    if auth_dirs(wsl):
        sys.stderr.write(f"已查目录  : {', '.join(str(d) for d in auth_dirs(wsl))}\n")
    ok = True
    if af is None:
        sys.stderr.write("\n[警告] 未找到登录文件。请在桌面端完成登录（CodeBuddy/WorkBuddy）。\n")
        ok = False
    else:
        try:
            cm = cred or CredentialManager(af)
            info = cm.summary()
            sys.stderr.write(f"账号      : {info.get('nickname') or info.get('email') or info.get('uid')}\n")
            sys.stderr.write(f"域        : {info.get('domain')}\n")
            sys.stderr.write(f"后端      : {info.get('api_base')} (直连，原生 function calling)\n")
            sys.stderr.write(f"at-rest   : {info.get('at_rest_key')}\n")
            sys.stderr.write(f"token过期 : {'是(将自动刷新)' if info['token_expired'] else '否'}\n")
        except Exception as e:
            sys.stderr.write(f"[警告] 读取凭据失败：{e}\n")
            ok = False
    sys.stderr.write("================\n")
    return ok


def main():
    ap = argparse.ArgumentParser(description="WorkBuddy -> OpenAI 兼容转换器（直连后端）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--api-key", default=os.environ.get("WORKBUDDY2API_KEY") or os.environ.get("CODEBUDDY2OPENAI_KEY", ""),
                    help="可选：要求客户端携带的 API key（默认不校验）")
    ap.add_argument("--log", default=None, metavar="PATH",
                    help="开启日志并写到该文件（如 --log converter.log 或 --log /tmp/cb.log）。"
                         "不传则不记日志。")
    ap.add_argument("--desensitize", action="store_true",
                    help="启用脱敏：对 system 消息里的合规模板敏感词（DoS/exploit/credential 等）"
                         "插入零宽空格，缓解被后端内容审核误拦。默认关闭。")
    ap.add_argument("--skip-check", action="store_true", help="跳过启动预检")
    ap.add_argument("--wsl", action="store_true", help="在wsl中读取Windows文件系统中的凭据")
    ap.add_argument("--auth-file", default=None, help="手动指定 auth 文件路径（默认自动查找）")
    ap.add_argument("--at-rest-key", default=None,
                    help="WorkBuddy 5.x 加密 auth 文件用的 at-rest secret（base64，44 字符）。"
                         "也可用环境变量 WORKBUDDY_AT_REST_SECRET_KEY 或 atrest.key 文件。")
    ap.add_argument("--backend", default=None,
                    help="覆盖后端地址（如 https://www.workbuddy.ai）。默认按 auth 的 domain 自动判断。")
    ap.add_argument("--app-version", default=None, help="覆盖上报给网关的客户端版本（默认自动读取）")
    args = ap.parse_args()

    CONFIG["api_key"] = args.api_key
    CONFIG["desensitize"] = args.desensitize
    CONFIG["app_version"] = args.app_version or detect_app_version()
    # --log 直接指定文件路径即开启；不传则不记
    CONFIG["log_path"] = args.log if args.log else (os.environ.get("WORKBUDDY2API_LOG") or os.environ.get("CODEBUDDY2OPENAI_LOG"))
    af = Path(args.auth_file).expanduser() if args.auth_file else find_auth_file(args.wsl)
    expected_key_id = _auth_file_key_id(af) if af else None
    atrest_key, atrest_source = load_atrest_key(args.at_rest_key, expected_key_id)
    CONFIG["cred"] = (
        CredentialManager(af, atrest_key, atrest_source, args.backend) if af else None
    )

    if not args.skip_check:
        preflight(args.wsl, CONFIG["cred"])

    sys.stderr.write(f"\n✅ 监听 http://{args.host}:{args.port}（直连后端，原生 function calling）\n")
    sys.stderr.write("   GET  /v1/models\n")
    sys.stderr.write("   POST /v1/chat/completions   (原生 tools/tool_calls，支持流式)\n")
    sys.stderr.write("   GET  /health\n")
    if args.api_key:
        sys.stderr.write("   鉴权已启用（API key 已设置）\n")
    if CONFIG["log_path"]:
        sys.stderr.write(f"   日志      : {CONFIG['log_path']}\n")
    if args.desensitize:
        sys.stderr.write("   脱敏      : 已启用（system 合规词零宽处理）\n")
    sys.stderr.write(f"   模型      : 默认 {DEFAULT_MODEL}\n")
    sys.stderr.write("按 Ctrl+C 退出。\n\n")

    # 启动时写一条标记
    _log(f"==== converter 启动 ====")

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
