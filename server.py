#!/usr/bin/env python3
"""WorkBuddy 模型管家 —— 本地自定义模型配置与生效服务（仅依赖 Python 标准库）。

功能：
- 读写 WorkBuddy 官方自定义模型配置 ~/.workbuddy/models.json（原子写入 + 自动备份）
- 代理请求 OpenAI 兼容接口的 /models 获取模型列表
- 测试模型连通性
- 设置默认模型（isDefault）
- 查看 / 删除 WorkBuddy 本地对话与项目（分组），同步清理本地磁盘文件，删除前自动备份数据库
- 查询 / 重启用户级 systemd 服务 workbuddy.service，并校验模型配置加载日志
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import socket
import sqlite3
import stat as stat_mod
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
HOME = Path.home()
UID = os.getuid()

WORKBUDDY_SERVICE = "workbuddy.service"
SYSTEMD_ENV = os.environ.copy()
SYSTEMD_ENV.setdefault("XDG_RUNTIME_DIR", f"/run/user/{UID}")
SYSTEMD_ENV.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{UID}/bus")

REASONING_EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"]
ALLOWED_KEYS_RE = re.compile(r"^[\x21-\x7E]+$")
MANAGED_KEYS = {
    "id", "name", "vendor", "url", "apiKey",
    "supportsToolCall", "supportsImages", "supportsReasoning",
    "onlyReasoning", "reasoning", "useCustomProtocol",
    "maxInputTokens", "maxOutputTokens", "isDefault",
}
HTTP_UA = "WorkBuddy-Model-Manager/1.0"


def config_dir() -> Path:
    override = os.environ.get("WORKBUDDY_CONFIG_DIR") or os.environ.get("CODEBUDDY_CONFIG_DIR")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return HOME / ".workbuddy"


CONFIG_DIR = config_dir()
MODELS_FILE = Path(os.environ.get("WORKBUDDY_MODELS_FILE", str(CONFIG_DIR / "models.json")))
BACKUP_FILE = MODELS_FILE.with_name(MODELS_FILE.name + ".bak")
LOG_FILE = CONFIG_DIR / "logs" / "main.log"
LAUNCH_FILE = CONFIG_DIR / "last-launch.json"

FILE_LOCK = threading.RLock()
RESTART_LOCK = threading.Lock()

# WorkBuddy 本地数据库（对话 / 项目）与删除前自动备份
DB_FILE = Path(os.environ.get("WORKBUDDY_DB_FILE", str(CONFIG_DIR / "workbuddy.db"))).expanduser()
DB_BACKUP_DIR = Path(
    os.environ.get("WORKBUDDY_DB_BACKUP_DIR", str(CONFIG_DIR / "db-backups"))
).expanduser()
DB_LOCK = threading.RLock()
MAX_DB_BACKUPS = 10
WORKSPACE_ROOT = Path(
    os.environ.get("WORKBUDDY_WORKSPACE_ROOT", str(HOME / "WorkBuddy"))
).expanduser()
RUNNING_STATUSES = {
    "pending", "waiting_permission", "waiting_question", "paused",
    "working", "streaming", "planning", "running", "queued",
}
REQUIRED_DB_COLUMNS = {
    "sessions": (
        "id", "user_id", "title", "custom_title", "status", "transport",
        "conversation_origin", "space_id", "project_id", "cwd", "unread",
        "deleted_at", "created_at", "updated_at", "last_activity_at",
    ),
    "spaces": (
        "id", "user_id", "name", "primary_folder_path", "create_folder_path",
        "pinned", "sort_order", "status", "transport", "deleted_at",
        "created_at", "updated_at",
    ),
}


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# models.json 读写
# --------------------------------------------------------------------------- #

def _load_raw() -> tuple[object, list[dict]]:
    """返回 (原始根对象, 模型列表)。兼容数组格式与 {models:[...]} 格式。"""
    if not MODELS_FILE.exists():
        return [], []
    try:
        text = MODELS_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        raise ApiError(500, f"无法读取配置文件 {MODELS_FILE}: {exc}") from exc
    if not text.strip():
        return [], []
    try:
        root = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ApiError(500, f"models.json 不是合法的 JSON（第 {exc.lineno} 行）：{exc.msg}") from exc
    if isinstance(root, list):
        models = root
    elif isinstance(root, dict) and isinstance(root.get("models"), list):
        models = root["models"]
    else:
        raise ApiError(500, "models.json 结构无法识别：应为模型数组，或包含 models 数组的对象。")
    clean = [m for m in models if isinstance(m, dict)]
    return root, clean


def _read_models() -> list[dict]:
    with FILE_LOCK:
        _, models = _load_raw()
        return models


def _atomic_write(root: object, models: list[dict]) -> None:
    if isinstance(root, dict) and isinstance(root.get("models"), list):
        new_root: object = {**root, "models": models}
    else:
        new_root = models
    data = (json.dumps(new_root, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    MODELS_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = None
    if MODELS_FILE.exists():
        try:
            existing_mode = MODELS_FILE.stat().st_mode & 0o777
        except OSError:
            existing_mode = None
    mode = existing_mode or 0o600

    # 备份旧文件（保留一份 .bak，权限收紧为 600，因为其中可能包含 API Key）
    if MODELS_FILE.exists():
        try:
            shutil.copy2(MODELS_FILE, BACKUP_FILE)
            os.chmod(BACKUP_FILE, 0o600)
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(prefix=".models-", suffix=".tmp", dir=str(MODELS_FILE.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, MODELS_FILE)
        try:
            dir_fd = os.open(str(MODELS_FILE.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# 模型字段校验
# --------------------------------------------------------------------------- #

def _as_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _parse_token_limit(value, label: str):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ApiError(400, f"{label} 必须是正整数")
    try:
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError
            num = int(value)
        else:
            num = int(str(value).strip())
    except (ValueError, TypeError):
        raise ApiError(400, f"{label} 必须是正整数")
    if num <= 0:
        raise ApiError(400, f"{label} 必须大于 0")
    if num > 10_000_000:
        raise ApiError(400, f"{label} 数值过大（上限 10,000,000）")
    return num


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ApiError(400, "接口地址格式不合法，仅支持 http:// 或 https:// 开头的完整 URL")
    return url


def normalize_payload(payload: dict, existing: dict | None = None, *, require_key: bool = True) -> dict:
    """校验并构造最终写入 models.json 的模型条目，保留已有条目中的未知字段。"""
    if not isinstance(payload, dict):
        raise ApiError(400, "请求内容格式错误")

    raw_id = payload.get("id", "")
    model_id = raw_id.strip() if isinstance(raw_id, str) else ""
    if not model_id:
        raise ApiError(400, "请填写模型 ID（调用接口时发送的 model 名称）")
    if len(model_id) > 200:
        raise ApiError(400, "模型 ID 过长（最多 200 个字符）")
    if any(ord(c) < 32 or ord(c) == 127 for c in model_id):
        raise ApiError(400, "模型 ID 不能包含换行或控制字符")

    raw_name = payload.get("name", "")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    if not name:
        name = model_id
    if any(ord(c) < 32 and c not in "\t" for c in name):
        raise ApiError(400, "显示名称不能包含换行或控制字符")

    raw_vendor = payload.get("vendor", "")
    vendor = raw_vendor.strip() if isinstance(raw_vendor, str) else ""
    if not vendor:
        vendor = (existing or {}).get("vendor") or "Custom"

    raw_url = payload.get("url", "")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        raise ApiError(400, "请填写接口地址（Endpoint）")
    _validate_url(url)

    auth_mode = payload.get("authMode")
    if auth_mode is None:
        auth_mode = "none" if payload.get("noAuth") else "apiKey"
    raw_key = payload.get("apiKey", "")
    api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    if auth_mode == "none":
        api_key = ""
    elif require_key:
        if not api_key:
            raise ApiError(400, "请填写 API Key（如接口无需鉴权，请勾选“该接口无需 API Key”）")
        if not ALLOWED_KEYS_RE.match(api_key):
            raise ApiError(400, "API Key 只能包含可见 ASCII 字符，不能包含空格或中文")

    entry: dict = copy.deepcopy(existing) if existing else {}
    entry["id"] = model_id
    entry["name"] = name
    entry["vendor"] = vendor
    entry["url"] = url
    if api_key:
        entry["apiKey"] = api_key
    elif auth_mode == "none" or require_key:
        entry.pop("apiKey", None)

    entry["supportsToolCall"] = _as_bool(payload.get("supportsToolCall"), False)
    entry["supportsImages"] = _as_bool(payload.get("supportsImages"), False)
    supports_reasoning = _as_bool(payload.get("supportsReasoning"), False)
    entry["supportsReasoning"] = supports_reasoning
    entry["useCustomProtocol"] = _as_bool(payload.get("useCustomProtocol"), False)

    if supports_reasoning:
        if _as_bool(payload.get("onlyReasoning"), False):
            entry["onlyReasoning"] = True
        else:
            entry.pop("onlyReasoning", None)

        reasoning_in = payload.get("reasoning")
        reasoning: dict = {}
        if isinstance(reasoning_in, dict):
            effort = reasoning_in.get("defaultEffort")
            if isinstance(effort, str) and effort.strip():
                effort = effort.strip()
                if effort not in REASONING_EFFORTS:
                    raise ApiError(400, f"不支持的默认推理强度：{effort}")
                reasoning["defaultEffort"] = effort
            supported = reasoning_in.get("supportedEfforts")
            if isinstance(supported, list):
                clean_supported = [e for e in REASONING_EFFORTS if e in supported]
                if clean_supported:
                    reasoning["supportedEfforts"] = clean_supported
            if reasoning_in.get("canDisableThinking") is False or _as_bool(
                reasoning_in.get("canDisableThinking"), True
            ) is False:
                reasoning["canDisableThinking"] = False
        if reasoning:
            entry["reasoning"] = reasoning
        else:
            entry.pop("reasoning", None)
    else:
        entry.pop("onlyReasoning", None)
        entry.pop("reasoning", None)

    max_in = _parse_token_limit(payload.get("maxInputTokens"), "最大输入 Tokens")
    max_out = _parse_token_limit(payload.get("maxOutputTokens"), "最大输出 Tokens")
    if max_in is None:
        entry.pop("maxInputTokens", None)
    else:
        entry["maxInputTokens"] = max_in
    if max_out is None:
        entry.pop("maxOutputTokens", None)
    else:
        entry["maxOutputTokens"] = max_out

    return entry


def _save_models_list(root: object, models: list[dict]) -> None:
    _atomic_write(root, models)


# --------------------------------------------------------------------------- #
# 模型管理操作
# --------------------------------------------------------------------------- #

def save_model(payload: dict, previous_id: str | None = None) -> dict:
    with FILE_LOCK:
        root, models = _load_raw()
        existing = None
        existing_index = -1
        if previous_id:
            for i, m in enumerate(models):
                if m.get("id") == previous_id:
                    existing_index = i
                    existing = m
                    break
            if existing_index < 0:
                raise ApiError(404, f"要编辑的模型不存在：{previous_id}")
        else:
            for m in models:
                if m.get("id") == (payload.get("id") or "").strip():
                    raise ApiError(409, f"模型 ID 已存在：{(payload.get('id') or '').strip()}，请直接编辑该模型或更换 ID")

        entry = normalize_payload(payload, existing)

        # 重命名时检查新 ID 冲突
        if previous_id and previous_id != entry["id"]:
            if any(m.get("id") == entry["id"] and i != existing_index for i, m in enumerate(models)):
                raise ApiError(409, f"模型 ID 已存在：{entry['id']}，请更换模型 ID")

        if "isDefault" in payload:
            want_default = _as_bool(payload.get("isDefault"), False)
        else:
            want_default = bool((existing or {}).get("isDefault")) if existing else False
        if want_default:
            entry["isDefault"] = True
        else:
            entry.pop("isDefault", None)

        if existing_index >= 0:
            models[existing_index] = entry
        else:
            models.append(entry)

        if entry.get("isDefault"):
            for i, m in enumerate(models):
                if i != (existing_index if existing_index >= 0 else len(models) - 1):
                    m.pop("isDefault", None)

        _save_models_list(root, models)
        return entry


def delete_model(model_id: str) -> None:
    if not model_id:
        raise ApiError(400, "缺少要删除的模型 ID")
    with FILE_LOCK:
        root, models = _load_raw()
        new_models = [m for m in models if m.get("id") != model_id]
        if len(new_models) == len(models):
            raise ApiError(404, f"模型不存在：{model_id}")
        # 删除默认模型后，不自动指定新默认，避免意外切换
        _save_models_list(root, new_models)


def set_default_model(model_id: str | None) -> None:
    with FILE_LOCK:
        root, models = _load_raw()
        if not model_id:
            for m in models:
                m.pop("isDefault", None)
        else:
            found = False
            for m in models:
                if m.get("id") == model_id:
                    if m.get("disabled"):
                        raise ApiError(400, "该模型已停用（disabled），无法设为默认模型")
                    m["isDefault"] = True
                    found = True
                else:
                    m.pop("isDefault", None)
            if not found:
                raise ApiError(404, f"模型不存在：{model_id}")
        _save_models_list(root, models)


# --------------------------------------------------------------------------- #
# 远端模型列表 / 连通性测试
# --------------------------------------------------------------------------- #

def _candidate_model_urls(endpoint: str) -> list[str]:
    endpoint = endpoint.strip()
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ApiError(400, "接口地址格式不合法，仅支持 http:// 或 https://")
    path = parsed.path.rstrip("/")
    candidates: list[str] = []

    def add(p: str) -> None:
        u = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, p, "", ""))
        if u not in candidates:
            candidates.append(u)

    lower = path.lower()
    if lower.endswith("/chat/completions"):
        add(path[: -len("/chat/completions")] + "/models")
    elif lower.endswith("/completions"):
        add(path[: -len("/completions")] + "/models")
    elif lower.endswith("/models"):
        add(path)
    elif lower.endswith("/v1"):
        add(path + "/models")
    else:
        add(path + "/v1/models")
        add(path + "/models")
    return candidates


def _extract_models(obj: object) -> list[str]:
    items = None
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        for key in ("data", "models", "result", "items"):
            if isinstance(obj.get(key), list):
                items = obj[key]
                break
    result: list[str] = []
    seen: set[str] = set()
    for item in items or []:
        mid = None
        if isinstance(item, str):
            mid = item
        elif isinstance(item, dict):
            for key in ("id", "name", "model", "modelId", "value"):
                v = item.get(key)
                if isinstance(v, str) and v.strip():
                    mid = v
                    break
        if mid and mid.strip():
            mid = mid.strip()
            if mid not in seen:
                seen.add(mid)
                result.append(mid)
    return sorted(result, key=lambda s: s.lower())


def fetch_remote_models(payload: dict) -> dict:
    endpoint = payload.get("url")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ApiError(400, "请先填写接口地址")
    endpoint = endpoint.strip()
    candidates = _candidate_model_urls(endpoint)

    api_key = payload.get("apiKey")
    if isinstance(api_key, str):
        api_key = api_key.strip()
    else:
        api_key = ""

    errors: list[str] = []
    for candidate in candidates:
        headers = {"Accept": "application/json", "User-Agent": HTTP_UA}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(candidate, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read(2 * 1024 * 1024)
                charset = resp.headers.get_content_charset() or "utf-8"
                try:
                    data = json.loads(raw.decode(charset, errors="replace"))
                except json.JSONDecodeError:
                    errors.append(f"{candidate} 返回的不是 JSON")
                    continue
                ids = _extract_models(data)
                if ids:
                    return {"models": ids, "source": candidate}
                errors.append(f"{candidate} 响应中未找到模型列表")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                body = exc.read(512).decode("utf-8", errors="replace").strip()
                detail = body[:180]
            except Exception:
                pass
            if exc.code in (401, 403):
                raise ApiError(502, f"API Key 无效或没有权限访问模型列表（HTTP {exc.code}）", tried=candidates) from exc
            if exc.code == 404:
                errors.append(f"{candidate} → HTTP 404")
                continue
            errors.append(f"{candidate} → HTTP {exc.code}" + (f"：{detail}" if detail else ""))
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            errors.append(f"{candidate} → 无法连接（{reason}）")
        except TimeoutError:
            errors.append(f"{candidate} → 请求超时")
        except OSError as exc:
            errors.append(f"{candidate} → {exc}")

    raise ApiError(502, "获取模型列表失败：" + "；".join(errors[-2:]), tried=candidates)


def test_remote_model(payload: dict) -> dict:
    try:
        draft = normalize_payload(payload, None, require_key=True)
    except ApiError as exc:
        return {"ok": False, "errorCode": "INVALID_CONFIG", "error": exc.message}

    model_id = draft["id"]
    url = draft["url"]
    api_key = draft.get("apiKey")
    body = {
        "model": model_id,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 8,
        "stream": False,
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": HTTP_UA}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            raw = resp.read(1024 * 1024)
            latency = int((time.time() - started) * 1000)
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                return {"ok": False, "errorCode": "INVALID_RESPONSE", "error": "模型服务返回了空响应", "latencyMs": latency, "httpStatus": status}
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                # 某些自定义协议返回非 JSON，但 HTTP 200 视为服务可达
                return {"ok": True, "latencyMs": latency, "httpStatus": status, "preview": text[:120]}
            if isinstance(data, dict) and data.get("error"):
                err = data["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                return {"ok": False, "errorCode": "REMOTE_ERROR", "error": msg or "模型服务返回错误", "latencyMs": latency, "httpStatus": status}
            reply = ""
            try:
                choices = data.get("choices") or []
                if choices:
                    msg = choices[0].get("message") or choices[0].get("delta") or {}
                    reply = msg.get("content") or ""
                    if isinstance(reply, list):
                        reply = " ".join(str(p.get("text", "")) for p in reply if isinstance(p, dict))
            except Exception:
                reply = ""
            return {"ok": True, "latencyMs": latency, "httpStatus": status, "preview": str(reply)[:120]}
    except urllib.error.HTTPError as exc:
        latency = int((time.time() - started) * 1000)
        detail = ""
        code = ""
        try:
            raw = exc.read(4096).decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw)
                err = err_obj.get("error") if isinstance(err_obj, dict) else None
                if isinstance(err, dict):
                    detail = str(err.get("message") or "")
                    code = str(err.get("code") or err.get("type") or "")
                elif isinstance(err, str):
                    detail = err
                elif isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj.get("message"))
            except json.JSONDecodeError:
                detail = raw.strip()[:300]
        except Exception:
            pass
        if exc.code in (401, 403):
            friendly = "API Key 无效或没有权限访问该模型"
            error_code = "UNAUTHORIZED"
        elif exc.code == 404:
            friendly = "接口地址不存在（HTTP 404），请检查 Endpoint 是否以 /chat/completions 结尾"
            error_code = "NOT_FOUND"
        elif exc.code == 429:
            friendly = "请求频率过高或账户额度不足（HTTP 429）"
            error_code = "RATE_LIMITED"
        elif exc.code == 400:
            friendly = "请求被拒绝（HTTP 400）" + (f"：{detail}" if detail else "，请检查模型 ID 与接口地址")
            error_code = "BAD_REQUEST"
        else:
            friendly = f"模型服务返回错误（HTTP {exc.code}）" + (f"：{detail}" if detail else "")
            error_code = "HTTP_ERROR"
        return {"ok": False, "errorCode": error_code, "error": friendly, "detail": detail, "remoteCode": code, "latencyMs": latency, "httpStatus": exc.code}
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        msg = str(reason)
        if "timed out" in msg.lower():
            friendly = "请求超时（30 秒），请检查接口地址或网络"
            error_code = "TIMEOUT"
        elif "connection refused" in msg.lower() or "errno 111" in msg.lower():
            friendly = f"无法连接到模型服务（连接被拒绝）：{url}"
            error_code = "UNREACHABLE"
        else:
            friendly = f"无法连接到模型服务：{msg}"
            error_code = "UNREACHABLE"
        return {"ok": False, "errorCode": error_code, "error": friendly, "latencyMs": int((time.time() - started) * 1000)}
    except TimeoutError:
        return {"ok": False, "errorCode": "TIMEOUT", "error": "请求超时（30 秒），请检查接口地址或网络", "latencyMs": int((time.time() - started) * 1000)}


# --------------------------------------------------------------------------- #
# WorkBuddy 服务状态 / 重启 / 日志
# --------------------------------------------------------------------------- #

def _run(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        env=SYSTEMD_ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )


def service_status() -> dict:
    props = "LoadState,ActiveState,SubState,MainPID,ActiveEnterTimestamp,NRestarts"
    try:
        res = _run(["systemctl", "--user", "show", WORKBUDDY_SERVICE, f"--property={props}", "--timestamp=unix"], timeout=8)
    except FileNotFoundError:
        return {"ok": False, "active": False, "loadState": "missing", "error": "未找到 systemctl 命令", "mainPid": 0, "raw": {}}
    except subprocess.TimeoutExpired:
        return {"ok": False, "active": False, "loadState": "timeout", "error": "查询 systemctl 超时", "mainPid": 0, "raw": {}}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        return {"ok": False, "active": False, "loadState": "error", "error": err or f"systemctl 退出码 {res.returncode}", "mainPid": 0, "raw": {}}
    raw: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            raw[k.strip()] = v.strip()
    active_state = raw.get("ActiveState", "unknown")
    sub_state = raw.get("SubState", "")
    try:
        main_pid = int(raw.get("MainPID", "0") or 0)
    except ValueError:
        main_pid = 0
    since_epoch = None
    ts = raw.get("ActiveEnterTimestamp", "")
    if ts.startswith("@"):
        try:
            since_epoch = int(ts[1:])
        except ValueError:
            since_epoch = None
    try:
        n_restarts = int(raw.get("NRestarts", "0") or 0)
    except ValueError:
        n_restarts = 0
    return {
        "ok": True,
        "unit": WORKBUDDY_SERVICE,
        "loadState": raw.get("LoadState", "unknown"),
        "activeState": active_state,
        "subState": sub_state,
        "active": active_state == "active",
        "mainPid": main_pid,
        "activeSinceEpoch": since_epoch,
        "nRestarts": n_restarts,
    }


def _read_log_from(offset: int) -> str:
    if not LOG_FILE.exists():
        return ""
    try:
        size = LOG_FILE.stat().st_size
        start = offset if 0 <= offset <= size else max(0, size - 512 * 1024)
        with LOG_FILE.open("rb") as fh:
            fh.seek(start)
            data = fh.read(1024 * 1024)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _parse_log_line(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return {"timestamp": "", "level": "info", "message": line[:400]}
    if not isinstance(obj, dict):
        return None
    msg = obj.get("message")
    if isinstance(msg, list):
        parts = []
        for part in msg:
            if isinstance(part, str):
                parts.append(part)
            else:
                try:
                    parts.append(json.dumps(part, ensure_ascii=False))
                except Exception:
                    parts.append(str(part))
        text = " ".join(parts)
    elif isinstance(msg, str):
        text = msg
    else:
        text = str(msg) if msg is not None else ""
    return {
        "timestamp": str(obj.get("timestamp") or ""),
        "level": str(obj.get("level") or "info"),
        "scope": str(obj.get("scope") or ""),
        "message": text,
    }


LOG_RELEVANT_RE = re.compile(
    r"Loaded custom models config|CustomModelsProductProvider|Failed to load user-level custom models|"
    r"models\.json changed|custom-local|CustomModelsProvider",
    re.IGNORECASE,
)


def recent_logs(limit: int = 40) -> list[dict]:
    limit = max(1, min(int(limit or 40), 200))
    if not LOG_FILE.exists():
        return []
    try:
        size = LOG_FILE.stat().st_size
        with LOG_FILE.open("rb") as fh:
            fh.seek(max(0, size - 768 * 1024))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    entries: list[dict] = []
    for line in data.splitlines():
        if not LOG_RELEVANT_RE.search(line):
            continue
        parsed = _parse_log_line(line)
        if parsed and parsed.get("message"):
            entries.append(parsed)
    return entries[-limit:]


def restart_service() -> dict:
    if not RESTART_LOCK.acquire(blocking=False):
        raise ApiError(409, "已有重启操作正在进行，请稍候")
    try:
        before = service_status()
        log_offset = LOG_FILE.stat().st_size if LOG_FILE.exists() else 0
        started_wall = time.time()
        started_iso = iso_now()

        try:
            res = _run(["systemctl", "--user", "restart", WORKBUDDY_SERVICE], timeout=40)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "执行 systemctl restart 超时（40 秒）", "before": before, "startedAt": started_iso}
        except FileNotFoundError:
            return {"ok": False, "error": "未找到 systemctl 命令", "before": before, "startedAt": started_iso}
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return {"ok": False, "error": f"重启命令执行失败：{err or ('退出码 ' + str(res.returncode))}", "before": before, "startedAt": started_iso}

        deadline = time.time() + 45
        after = service_status()
        pid_changed = False
        while time.time() < deadline:
            after = service_status()
            if after.get("active"):
                if before.get("active"):
                    pid_changed = after.get("mainPid", 0) > 0 and after.get("mainPid") != before.get("mainPid")
                else:
                    pid_changed = after.get("mainPid", 0) > 0
                if pid_changed:
                    break
            time.sleep(0.5)

        if not after.get("active"):
            return {
                "ok": False,
                "error": "服务在 45 秒内未进入 active 状态",
                "before": before,
                "after": after,
                "startedAt": started_iso,
                "durationMs": int((time.time() - started_wall) * 1000),
            }

        # 等待新进程输出“Loaded custom models config”日志（最多 25 秒）
        log_found = None
        log_error = None
        log_deadline = time.time() + 25
        while time.time() < log_deadline:
            chunk = _read_log_from(log_offset)
            for line in chunk.splitlines():
                if "Failed to load user-level custom models" in line:
                    parsed = _parse_log_line(line)
                    log_error = parsed["message"] if parsed else line[:300]
                if "Loaded custom models config from user" in line or "Loaded custom models config from" in line:
                    parsed = _parse_log_line(line)
                    if parsed:
                        try:
                            ts = datetime.fromisoformat(parsed["timestamp"].replace("Z", "+00:00")).timestamp()
                        except Exception:
                            ts = time.time()
                        if ts >= started_wall - 2:
                            log_found = parsed
            if log_found or log_error:
                break
            if time.time() > deadline + 10:
                break
            time.sleep(0.4)

        duration = int((time.time() - started_wall) * 1000)
        ok = bool(after.get("active") and pid_changed and not log_error)
        message = "WorkBuddy 已重启，模型配置加载成功" if (ok and log_found) else (
            "WorkBuddy 已重启，但暂未在日志中确认模型配置加载" if ok else "WorkBuddy 重启后状态异常"
        )
        return {
            "ok": ok,
            "message": message,
            "before": before,
            "after": after,
            "pidChanged": pid_changed,
            "startedAt": started_iso,
            "durationMs": duration,
            "log": log_found,
            "logFound": bool(log_found),
            "logError": log_error,
            "warning": None if log_found else "未在启动日志中看到“Loaded custom models config”记录，请查看下方日志确认。",
            "error": log_error or (None if ok else "服务状态未恢复"),
        }
    finally:
        RESTART_LOCK.release()


# --------------------------------------------------------------------------- #
# WorkBuddy 本地对话 / 项目管理
# --------------------------------------------------------------------------- #

def _db_text(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _db_ms(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return None
    return None


def _is_active_marker(deleted_at) -> bool:
    ms = _db_ms(deleted_at)
    return ms is None or ms < 0


def _workbuddy_connect() -> sqlite3.Connection:
    if not DB_FILE.is_file():
        raise ApiError(404, f"未找到 WorkBuddy 数据库：{DB_FILE}")
    try:
        con = sqlite3.connect(str(DB_FILE), timeout=5.0, isolation_level=None)
    except sqlite3.Error as exc:
        raise ApiError(503, f"无法打开 WorkBuddy 数据库：{exc}") from exc
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error:
        pass
    return con


def _workbuddy_assert_schema(con: sqlite3.Connection) -> None:
    for table, columns in REQUIRED_DB_COLUMNS.items():
        try:
            rows = con.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ApiError(500, f"无法读取 WorkBuddy 数据库结构：{exc}") from exc
        if not rows:
            raise ApiError(500, f"WorkBuddy 数据库结构不兼容：缺少 {table} 表")
        have = {row["name"] for row in rows}
        missing = [c for c in columns if c not in have]
        if missing:
            raise ApiError(500, f"WorkBuddy 数据库结构不兼容：{table} 缺少列 {', '.join(missing)}")


def _workbuddy_backup_info(path: Path) -> dict:
    try:
        stat = path.stat()
        size = stat.st_size
        created = int(stat.st_mtime * 1000)
    except OSError:
        size = 0
        created = None
    return {
        "name": path.name,
        "path": str(path),
        "size": size,
        "createdAt": created,
    }


def _list_db_backups() -> list[Path]:
    try:
        if not DB_BACKUP_DIR.is_dir():
            return []
        files = [p for p in DB_BACKUP_DIR.glob("workbuddy-db-*.db") if p.is_file()]
    except OSError:
        return []

    def sort_key(p: Path):
        try:
            return (p.stat().st_mtime_ns, p.name)
        except OSError:
            return (0, p.name)

    files.sort(key=sort_key, reverse=True)
    return files


def _prune_db_backups() -> None:
    for old in _list_db_backups()[MAX_DB_BACKUPS:]:
        try:
            old.unlink()
        except OSError:
            pass


def _create_db_backup() -> dict:
    """删除前用 SQLite 在线备份 API 生成一致性备份，权限 600，保留最近 MAX_DB_BACKUPS 份。"""
    try:
        os.makedirs(DB_BACKUP_DIR, mode=0o700, exist_ok=True)
        try:
            os.chmod(DB_BACKUP_DIR, 0o700)
        except OSError:
            pass
    except OSError as exc:
        raise ApiError(500, f"无法创建数据库备份目录 {DB_BACKUP_DIR}：{exc}") from exc

    now = time.time()
    stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S") + f"-{int(now * 1000) % 1000:03d}"
    final_path = DB_BACKUP_DIR / f"workbuddy-db-{stamp}.db"
    seq = 1
    while final_path.exists():
        seq += 1
        final_path = DB_BACKUP_DIR / f"workbuddy-db-{stamp}-{seq}.db"

    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".workbuddy-db-", suffix=".tmp", dir=str(DB_BACKUP_DIR))
        os.close(fd)
        tmp_path = Path(tmp_name)
        os.chmod(tmp_path, 0o600)
        src = _workbuddy_connect()
        try:
            dst = sqlite3.connect(str(tmp_path), timeout=5.0)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, final_path)
        tmp_path = None
        try:
            os.chmod(final_path, 0o600)
        except OSError:
            pass
    except ApiError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise ApiError(500, f"删除前自动备份数据库失败，已取消删除：{exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    _prune_db_backups()
    return _workbuddy_backup_info(final_path)


def _validate_wb_id(value, label: str) -> str:
    if not isinstance(value, str):
        raise ApiError(400, f"缺少{label}")
    cleaned = value.strip()
    if not cleaned:
        raise ApiError(400, f"缺少{label}")
    if len(cleaned) > 200:
        raise ApiError(400, f"{label}过长")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ApiError(400, f"{label}包含非法字符")
    return cleaned


# --------------------------------------------------------------------------- #
# 本地磁盘文件清理（对话记录、附加索引、产出文件与项目目录）
# --------------------------------------------------------------------------- #

SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
URI_COMPONENT_SAFE = "-_.!~*'()"
MAX_ARTIFACT_INDEX_BYTES = 16 * 1024 * 1024
RUNNING_STATUSES_ORDERED = tuple(sorted(RUNNING_STATUSES))


def _is_safe_session_id(value: str) -> bool:
    """与 WorkBuddy 官方 isSafeId 一致：仅允许字母、数字、下划线与连字符。"""
    return bool(value) and SAFE_SESSION_ID_RE.match(value) is not None


def _djb2_base36(text: str) -> str:
    value = 5381
    for byte in text.encode("utf-8"):
        value = ((value * 33) ^ byte) & 0xFFFFFFFF
    if value == 0:
        return "0"
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = []
    while value:
        out.append(chars[value % 36])
        value //= 36
    return "".join(reversed(out))


def _compress_workspace_path_name(cwd: str) -> str:
    """与 WorkBuddy 官方 compressWorkspacePathName 保持一致。"""
    base = re.sub(r"[/\\:]", "-", cwd)
    base = re.sub(r"^-+", "", base)
    base = re.sub(r"-+$", "", base)
    base = re.sub(r"-+", "-", base)
    if not base:
        return ""
    if len(base.encode("utf-8")) <= 255:
        return base
    parts = []
    used = 0
    for ch in base:
        size = len(ch.encode("utf-8"))
        if used + size > 180:
            break
        parts.append(ch)
        used += size
    return f"{''.join(parts)}-{_djb2_base36(base)}"


def _is_safe_slug(slug: str) -> bool:
    return (
        bool(slug)
        and slug not in (".", "..")
        and "/" not in slug
        and "\\" not in slug
        and "\x00" not in slug
        and len(slug.encode("utf-8")) <= 255
    )


def _config_dir_target(rel_parts: tuple[str, ...], warnings: list[dict]) -> Path | None:
    """返回 CONFIG_DIR 下存在且安全的本地文件/目录路径；符号链接逃逸时记录警告。"""
    try:
        if not CONFIG_DIR.is_dir():
            return None
        root_abs = Path(os.path.abspath(str(CONFIG_DIR)))
        root_real = root_abs.resolve(strict=True)
    except OSError:
        return None
    target = root_abs.joinpath(*rel_parts)
    target_abs = Path(os.path.abspath(str(target)))
    try:
        target_abs.relative_to(root_abs)
    except ValueError:
        warnings.append({"path": str(target_abs), "reason": "路径不在 WorkBuddy 配置目录内，已跳过"})
        return None
    if target_abs == root_abs:
        return None
    try:
        target_real = target_abs.resolve(strict=False)
    except OSError:
        target_real = target_abs
    if target_real == root_real or root_real not in target_real.parents:
        if os.path.lexists(target_abs):
            warnings.append({"path": str(target_abs), "reason": "目标指向配置目录之外，已跳过"})
        return None
    if not os.path.lexists(target_abs):
        return None
    return target_abs


def _session_file_plan(cid: str, cwd: str) -> tuple[list[Path], set[str], list[dict]]:
    """列出某个对话在 WorkBuddy 配置目录下对应的聊天记录与附加文件。"""
    targets: list[Path] = []
    slugs: set[str] = set()
    warnings: list[dict] = []
    if not CONFIG_DIR.is_dir():
        return targets, slugs, warnings

    project_slugs: set[str] = set()
    if cwd:
        slug = _compress_workspace_path_name(cwd)
        if _is_safe_slug(slug):
            project_slugs.add(slug)
    projects_dir = CONFIG_DIR / "projects"
    try:
        if projects_dir.is_dir() and not projects_dir.is_symlink():
            for child in projects_dir.iterdir():
                try:
                    if child.is_symlink() or not child.is_dir():
                        continue
                    if (child / f"{cid}.jsonl").exists() or (child / cid).exists():
                        if _is_safe_slug(child.name):
                            project_slugs.add(child.name)
                except OSError:
                    continue
    except OSError:
        pass

    for slug in sorted(project_slugs):
        slugs.add(slug)
        for name in (
            f"{cid}.jsonl",
            cid,
            f"{cid}.meta.json",
            f"{cid}.quickask",
            f"{cid}.file-rollback.ndjson",
        ):
            target = _config_dir_target(("projects", slug, name), warnings)
            if target is not None:
                targets.append(target)

    encoded = urllib.parse.quote(cid, safe=URI_COMPONENT_SAFE)
    rels = (
        ("artifact-index", f"{cid}.json"),
        ("changes-index", f"{encoded}.json"),
        ("changes-detail", encoded),
        ("plans", cid),
        ("workspace", "sessions", cid),
        ("space-history", "conversations", f"{cid}.json"),
        ("file-history", cid),
        ("tasks", cid),
        ("todos", f"{cid}.json"),
    )
    for parts in rels:
        target = _config_dir_target(parts, warnings)
        if target is not None:
            targets.append(target)
    return targets, slugs, warnings


def _space_file_plan(sid: str) -> tuple[list[Path], list[dict]]:
    warnings: list[dict] = []
    target = _config_dir_target(("space-history", "spaces", f"{sid}.json"), warnings)
    return ([target] if target is not None else []), warnings


def _evaluate_project_folder(folder_path: str, other_folders: list[str]) -> dict:
    """校验项目目录是否可安全删除；返回存在性、可删除性与跳过原因。"""
    raw = (folder_path or "").strip()
    result = {
        "folderExists": False,
        "folderDeletable": False,
        "folderDeleteReason": None,
    }
    if not raw:
        result["folderDeleteReason"] = "未设置项目目录"
        return result
    path_obj = Path(raw)
    if not path_obj.is_absolute():
        result["folderDeleteReason"] = "项目目录不是绝对路径，已跳过磁盘清理"
        return result
    path_obj = Path(os.path.abspath(str(path_obj)))
    if not os.path.lexists(path_obj):
        result["folderDeleteReason"] = "项目目录不存在"
        return result
    result["folderExists"] = True
    try:
        st = os.lstat(path_obj)
    except OSError as exc:
        result["folderDeleteReason"] = f"无法读取项目目录：{exc}"
        return result
    if stat_mod.S_ISLNK(st.st_mode):
        result["folderDeleteReason"] = "项目目录是符号链接，已跳过磁盘清理"
        return result
    if not stat_mod.S_ISDIR(st.st_mode):
        result["folderDeleteReason"] = "项目路径不是目录，已跳过磁盘清理"
        return result

    try:
        root_real = WORKSPACE_ROOT.resolve(strict=True) if WORKSPACE_ROOT.is_dir() else None
    except OSError:
        root_real = None
    if root_real is None:
        result["folderDeleteReason"] = f"工作区根目录不存在：{WORKSPACE_ROOT}"
        return result
    try:
        real = path_obj.resolve(strict=True)
    except OSError as exc:
        result["folderDeleteReason"] = f"无法解析项目目录：{exc}"
        return result
    if real == root_real or root_real not in real.parents:
        result["folderDeleteReason"] = f"不在可清理的工作区根目录内（{WORKSPACE_ROOT}）"
        return result
    if os.path.ismount(str(path_obj)):
        result["folderDeleteReason"] = "项目目录是挂载点，已跳过磁盘清理"
        return result

    home_real = HOME.resolve(strict=False)
    if real == home_real or real in home_real.parents:
        result["folderDeleteReason"] = "不能删除用户主目录或其上级目录，已跳过磁盘清理"
        return result
    for item in (CONFIG_DIR, DB_FILE, DB_BACKUP_DIR, MODELS_FILE, APP_DIR):
        try:
            protected = item.resolve(strict=False)
        except OSError:
            continue
        if real == protected or real in protected.parents or protected in real.parents:
            result["folderDeleteReason"] = "项目目录与 WorkBuddy 配置或服务目录重叠，已跳过磁盘清理"
            return result

    for other in other_folders:
        if not other or not other.strip():
            continue
        other_path = Path(other.strip())
        if not other_path.is_absolute():
            continue
        try:
            other_real = Path(os.path.abspath(str(other_path))).resolve(strict=False)
        except OSError:
            continue
        if other_real == real or real in other_real.parents or other_real in real.parents:
            result["folderDeleteReason"] = "项目目录与其他活跃项目目录重叠，已跳过磁盘清理"
            return result

    result["folderDeletable"] = True
    return result


def _read_artifact_paths(index_path: Path) -> set[Path]:
    try:
        st = os.lstat(index_path)
        if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
            return set()
        if st.st_size > MAX_ARTIFACT_INDEX_BYTES:
            return set()
        with open(index_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, UnicodeError):
        return set()
    if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
        return set()
    paths: set[Path] = set()
    for item in data["artifacts"]:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri")
        if not isinstance(uri, str):
            continue
        try:
            parsed = urllib.parse.urlparse(uri)
        except ValueError:
            continue
        if parsed.scheme.lower() != "file":
            continue
        if parsed.netloc not in ("", "localhost"):
            continue
        raw_path = urllib.parse.unquote(parsed.path)
        if not raw_path.startswith("/"):
            continue
        paths.add(Path(os.path.abspath(raw_path)))
    return paths


def _artifact_file_references() -> dict[str, set[Path]]:
    mapping: dict[str, set[Path]] = {}
    base = CONFIG_DIR / "artifact-index"
    try:
        if not base.is_dir() or base.is_symlink():
            return mapping
        entries = list(base.iterdir())
    except OSError:
        return mapping
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        cid = entry.name[:-5]
        if not cid:
            continue
        # 即使文件名不符合安全 ID 规则，也保留其引用路径，避免把被引用的文件误判为独占。
        mapping[cid] = _read_artifact_paths(entry)
    return mapping


def _safe_output_cwd_root(cwd: str) -> Path | None:
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    path_obj = Path(cwd.strip())
    if not path_obj.is_absolute():
        return None
    try:
        real = path_obj.resolve(strict=True)
    except OSError:
        return None
    if not real.is_dir() or len(real.parts) <= 2:
        return None
    home_real = HOME.resolve(strict=False)
    if real == home_real or real in home_real.parents:
        return None
    config_real = CONFIG_DIR.resolve(strict=False)
    if real == config_real or real in config_real.parents or config_real in real.parents:
        return None
    for item in (DB_FILE, DB_BACKUP_DIR, MODELS_FILE, APP_DIR):
        try:
            protected = item.resolve(strict=False)
        except OSError:
            continue
        if real == protected or real in protected.parents or protected in real.parents:
            return None
    return real


def _plan_output_file_targets(
    target_ids: set[str],
    cwd_by_id: dict[str, str],
    refs: dict[str, set[Path]] | None = None,
    covered_folder: Path | None = None,
) -> dict:
    """筛选对话独占、位于允许工作区内的普通产出文件。"""
    if refs is None:
        refs = _artifact_file_references()
    target_paths: set[Path] = set()
    for cid in target_ids:
        target_paths.update(refs.get(cid, set()))
    other_paths: set[Path] = set()
    for cid, paths in refs.items():
        if cid not in target_ids:
            other_paths.update(paths)
    other_real = {os.path.realpath(str(p)) for p in other_paths}

    roots: list[Path] = []
    try:
        if WORKSPACE_ROOT.is_dir():
            roots.append(WORKSPACE_ROOT.resolve(strict=True))
    except OSError:
        pass
    for cid in target_ids:
        root = _safe_output_cwd_root(cwd_by_id.get(cid, ""))
        if root is not None:
            roots.append(root)
    dedup_roots: list[Path] = []
    seen_roots: set[str] = set()
    for root in roots:
        key = str(root)
        if key not in seen_roots:
            seen_roots.add(key)
            dedup_roots.append(root)
    roots = dedup_roots

    config_real = CONFIG_DIR.resolve(strict=False)
    covered_real: Path | None = None
    if covered_folder is not None:
        try:
            covered_real = covered_folder.resolve(strict=True)
        except OSError:
            covered_real = None

    result = {
        "targets": [],
        "totalFiles": len(target_paths),
        "sharedKept": 0,
        "outsideKept": 0,
        "hiddenKept": 0,
        "coveredByFolder": 0,
        "otherKept": 0,
        "warnings": [],
    }
    seen_real: set[str] = set()
    for path_obj in sorted(target_paths, key=lambda item: str(item)):
        real_str = os.path.realpath(str(path_obj))
        real_path = Path(real_str)
        if real_str in seen_real:
            continue
        try:
            st = os.lstat(path_obj)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result["otherKept"] += 1
            result["warnings"].append({"path": str(path_obj), "reason": f"无法读取，已跳过：{exc}"})
            continue
        if covered_real is not None and (real_path == covered_real or covered_real in real_path.parents):
            result["coveredByFolder"] += 1
            seen_real.add(real_str)
            continue
        if real_str in other_real:
            result["sharedKept"] += 1
            continue
        if stat_mod.S_ISLNK(st.st_mode):
            result["otherKept"] += 1
            result["warnings"].append({"path": str(path_obj), "reason": "是符号链接，已跳过"})
            continue
        if not stat_mod.S_ISREG(st.st_mode):
            result["otherKept"] += 1
            continue
        if real_path == config_real or config_real in real_path.parents:
            result["otherKept"] += 1
            result["warnings"].append({"path": str(path_obj), "reason": "位于 WorkBuddy 配置目录内，已跳过"})
            continue
        matched_root = next(
            (root for root in roots if real_path != root and root in real_path.parents),
            None,
        )
        if matched_root is None:
            result["outsideKept"] += 1
            result["warnings"].append({"path": str(path_obj), "reason": "不在可清理的工作区目录内，已跳过"})
            continue
        rel_parts = real_path.relative_to(matched_root).parts
        if any(part.startswith(".") for part in rel_parts):
            result["hiddenKept"] += 1
            result["warnings"].append({"path": str(path_obj), "reason": "位于隐藏目录或隐藏文件中，已跳过"})
            continue
        result["targets"].append(path_obj)
        seen_real.add(real_str)
    return result


def _dedupe_delete_targets(targets: list[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[str] = set()
    for target in targets:
        abs_str = os.path.abspath(str(target))
        if abs_str in seen:
            continue
        seen.add(abs_str)
        unique.append(Path(abs_str))
    unique.sort(key=lambda item: len(item.parts))
    kept: list[Path] = []
    for target in unique:
        if any(parent == target or parent in target.parents for parent in kept):
            continue
        kept.append(target)
    return kept


def _remove_path(path: Path) -> None:
    st = os.lstat(path)
    if stat_mod.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


class _StagedDeletion:
    """先把文件/目录重命名到同目录隐藏暂存夹，数据库提交成功后再彻底删除。"""

    def __init__(self) -> None:
        self.token = uuid.uuid4().hex[:12]
        self.moves: list[tuple[Path, Path]] = []
        self.staging_dirs: list[Path] = []
        self._by_parent: dict[str, Path] = {}

    def stage(self, target: Path) -> None:
        parent = target.parent
        key = str(parent)
        staging_dir = self._by_parent.get(key)
        if staging_dir is None:
            staging_dir = parent / f".wbmm-delete-{self.token}"
            os.mkdir(staging_dir, 0o700)
            self.staging_dirs.append(staging_dir)
            self._by_parent[key] = staging_dir
        dest = staging_dir / target.name
        os.rename(target, dest)
        self.moves.append((target, dest))

    def rollback(self) -> list[str]:
        errors: list[str] = []
        for target, dest in reversed(self.moves):
            try:
                if os.path.lexists(dest):
                    os.makedirs(target.parent, exist_ok=True)
                    os.rename(dest, target)
            except OSError as exc:
                errors.append(f"恢复 {target} 失败：{exc}")
        for staging_dir in reversed(self.staging_dirs):
            try:
                os.rmdir(staging_dir)
            except OSError:
                pass
        self.moves.clear()
        return errors

    def purge(self) -> list[dict]:
        errors: list[dict] = []
        for staging_dir in self.staging_dirs:
            try:
                _remove_path(staging_dir)
            except OSError as exc:
                errors.append({"path": str(staging_dir), "error": str(exc)})
        return errors


def _stage_delete_targets(targets: list[Path]) -> _StagedDeletion:
    stage = _StagedDeletion()
    try:
        for target in targets:
            if not os.path.lexists(target):
                continue
            stage.stage(target)
    except OSError as exc:
        restore_errors = stage.rollback()
        message = f"清理本地文件失败，已取消删除：{exc}"
        if restore_errors:
            message += "；恢复文件时出现问题：" + "；".join(restore_errors)
        raise ApiError(500, message) from exc
    return stage


def _prune_empty_project_dirs(slugs: set[str]) -> tuple[list[str], list[dict]]:
    pruned: list[str] = []
    errors: list[dict] = []
    if not slugs:
        return pruned, errors
    projects_dir = CONFIG_DIR / "projects"
    try:
        if not projects_dir.is_dir() or projects_dir.is_symlink():
            return pruned, errors
        root_abs = Path(os.path.abspath(str(projects_dir)))
        root_real = root_abs.resolve(strict=True)
    except OSError:
        return pruned, errors
    for slug in sorted(slugs):
        if not _is_safe_slug(slug):
            continue
        target = root_abs / slug
        try:
            st = os.lstat(target)
            if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISDIR(st.st_mode):
                continue
            real = target.resolve(strict=True)
            if real == root_real or root_real not in real.parents:
                continue
            names = [name for name in os.listdir(target) if name != ".DS_Store"]
            if names:
                continue
            ds_store = target / ".DS_Store"
            if os.path.lexists(ds_store):
                st_ds = os.lstat(ds_store)
                if stat_mod.S_ISDIR(st_ds.st_mode):
                    continue
                os.unlink(ds_store)
            os.rmdir(target)
            pruned.append(slug)
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append({"path": str(target), "error": str(exc)})
    return pruned, errors


def _delete_session_aux_rows(con: sqlite3.Connection, session_ids: list[str]) -> None:
    if not session_ids:
        return
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.DatabaseError:
        return
    placeholders = ",".join("?" for _ in session_ids)
    for table in ("session_usage", "session_turn_interruptions"):
        if table not in tables:
            continue
        try:
            cols = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            if "session_id" in cols:
                con.execute(
                    f"DELETE FROM {table} WHERE session_id IN ({placeholders})",
                    session_ids,
                )
        except sqlite3.DatabaseError:
            continue


def _cleanup_summary(
    plan_warnings: list[dict],
    output_plan: dict | None,
    staged_count: int,
    staged_output_count: int,
    pruned: list[str],
    cleanup_errors: list[dict],
) -> dict:
    summary = {
        "filesRemoved": staged_count,
        "sessionFilesRemoved": max(0, staged_count - staged_output_count),
        "outputFilesRemoved": staged_output_count,
        "prunedProjectDirs": len(pruned),
        "errors": cleanup_errors,
        "warnings": plan_warnings,
    }
    if output_plan is not None:
        summary.update({
            "outputFilesSharedKept": output_plan["sharedKept"],
            "outputFilesOutsideKept": output_plan["outsideKept"],
            "outputFilesHiddenKept": output_plan["hiddenKept"],
            "outputFilesCoveredByFolder": output_plan["coveredByFolder"],
            "outputFilesOtherKept": output_plan["otherKept"],
        })
    return summary

def workbuddy_state() -> dict:
    backups = _list_db_backups()
    state = {
        "ok": True,
        "available": False,
        "dbPath": str(DB_FILE),
        "backupDir": str(DB_BACKUP_DIR),
        "workspaceRoot": str(WORKSPACE_ROOT),
        "maxBackups": MAX_DB_BACKUPS,
        "backupCount": len(backups),
        "latestBackup": _workbuddy_backup_info(backups[0]) if backups else None,
        "conversations": [],
        "spaces": [],
        "counts": {
            "conversations": 0,
            "localConversations": 0,
            "cloudConversations": 0,
            "spaces": 0,
        },
        "now": iso_now(),
    }
    if not DB_FILE.is_file():
        state["error"] = f"未找到 WorkBuddy 数据库：{DB_FILE}"
        return state

    con = _workbuddy_connect()
    try:
        _workbuddy_assert_schema(con)
        try:
            space_rows = con.execute(
                """
                SELECT s.id, s.user_id, s.name, s.primary_folder_path, s.create_folder_path,
                       s.pinned, s.sort_order, s.status, s.transport, s.source_kind,
                       s.deleted_at, s.created_at, s.updated_at,
                       (SELECT COUNT(*) FROM sessions x
                         WHERE x.space_id = s.id
                           AND x.user_id = s.user_id
                           AND x.transport = 'local'
                           AND (x.deleted_at IS NULL OR x.deleted_at < 0)) AS conversation_count
                FROM spaces s
                WHERE s.transport = 'local'
                  AND s.status = 'active'
                  AND (s.deleted_at IS NULL OR s.deleted_at < 0)
                ORDER BY CASE WHEN s.sort_order IS NULL THEN 1 ELSE 0 END, s.sort_order ASC, s.id ASC
                """
            ).fetchall()
            session_rows = con.execute(
                """
                SELECT id, title, custom_title, status, transport, conversation_origin,
                       visibility, space_id, project_id, cwd, unread, deleted_at,
                       created_at, updated_at, last_activity_at
                FROM sessions
                WHERE deleted_at IS NULL OR deleted_at < 0
                ORDER BY COALESCE(last_activity_at, updated_at, created_at) DESC, id ASC
                """
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise ApiError(500, f"读取 WorkBuddy 数据库失败：{exc}") from exc
    finally:
        con.close()

    spaces = []
    space_names: dict[str, str] = {}
    space_folders: dict[str, str] = {}
    for row in space_rows:
        space_id = _db_text(row["id"])
        space_folders[space_id] = _db_text(row["create_folder_path"]) or _db_text(row["primary_folder_path"])
    for row in space_rows:
        space_id = _db_text(row["id"])
        name = _db_text(row["name"])
        folder = _db_text(row["create_folder_path"]) or _db_text(row["primary_folder_path"])
        other_folders = [f for oid, f in space_folders.items() if oid != space_id and f]
        folder_eval = _evaluate_project_folder(folder, other_folders)
        space = {
            "id": space_id,
            "name": name,
            "folderPath": folder,
            "createFolderPath": _db_text(row["create_folder_path"]),
            "primaryFolderPath": _db_text(row["primary_folder_path"]),
            "folderExists": folder_eval["folderExists"],
            "folderDeletable": folder_eval["folderDeletable"],
            "folderDeleteReason": folder_eval["folderDeleteReason"],
            "pinned": bool(row["pinned"]),
            "sortOrder": _db_ms(row["sort_order"]),
            "status": _db_text(row["status"]),
            "sourceKind": _db_text(row["source_kind"]),
            "conversationCount": int(row["conversation_count"] or 0),
            "createdAt": _db_ms(row["created_at"]),
            "updatedAt": _db_ms(row["updated_at"]),
            "deletable": True,
        }
        spaces.append(space)
        if space_id and space_id not in space_names:
            space_names[space_id] = name

    conversations = []
    for row in session_rows:
        transport = (_db_text(row["transport"]).strip().lower() or "local")
        is_local = transport == "local"
        status = _db_text(row["status"]).strip()
        running = is_local and status.lower() in RUNNING_STATUSES
        title = _db_text(row["custom_title"]).strip() or _db_text(row["title"]).strip()
        space_id = _db_text(row["space_id"]) or None
        read_only_reason = None
        if not is_local:
            read_only_reason = "cloud"
        elif running:
            read_only_reason = "running"
        conversations.append({
            "id": _db_text(row["id"]),
            "title": title,
            "transport": transport,
            "origin": _db_text(row["conversation_origin"]),
            "visibility": _db_text(row["visibility"]),
            "status": status,
            "running": running,
            "deletable": is_local and not running,
            "readOnlyReason": read_only_reason,
            "spaceId": space_id,
            "spaceName": space_names.get(space_id) if space_id else None,
            "projectId": _db_text(row["project_id"]) or None,
            "cwd": _db_text(row["cwd"]),
            "unread": bool(row["unread"]) if _db_ms(row["unread"]) is not None else False,
            "createdAt": _db_ms(row["created_at"]),
            "updatedAt": _db_ms(row["updated_at"]),
            "lastActivityAt": _db_ms(row["last_activity_at"]),
        })

    # 预览每个本地对话可选的产出文件（独占且位于允许工作区内）
    artifact_refs = _artifact_file_references()
    for conv in conversations:
        conv["outputFileCount"] = 0
        conv["outputFiles"] = []
        conv["outputFilesTruncated"] = False
        if conv["transport"] != "local":
            continue
        try:
            plan = _plan_output_file_targets(
                {conv["id"]},
                {conv["id"]: conv["cwd"]},
                refs=artifact_refs,
            )
        except Exception:  # noqa: BLE001
            continue
        files = [str(p) for p in plan["targets"]]
        conv["outputFileCount"] = len(files)
        conv["outputFiles"] = files[:30]
        conv["outputFilesTruncated"] = len(files) > 30

    # 预览每个项目下全部可见本地对话的独占产出文件（勾选删除对话时可一并删除）
    for space in spaces:
        space_id = space["id"]
        members = [
            c for c in conversations
            if c["transport"] == "local" and c.get("spaceId") == space_id
        ]
        space["outputFileCount"] = 0
        space["outputFiles"] = []
        space["outputFilesTruncated"] = False
        if not members:
            continue
        try:
            plan = _plan_output_file_targets(
                {c["id"] for c in members},
                {c["id"]: c["cwd"] for c in members},
                refs=artifact_refs,
            )
        except Exception:  # noqa: BLE001
            continue
        files = [str(p) for p in plan["targets"]]
        space["outputFileCount"] = len(files)
        space["outputFiles"] = files[:30]
        space["outputFilesTruncated"] = len(files) > 30

    local_count = sum(1 for c in conversations if c["transport"] == "local")
    state.update({
        "available": True,
        "conversations": conversations,
        "spaces": spaces,
        "counts": {
            "conversations": len(conversations),
            "localConversations": local_count,
            "cloudConversations": len(conversations) - local_count,
            "spaces": len(spaces),
        },
    })
    return state


def delete_workbuddy_conversation(conversation_id: str, delete_output_files: bool = False) -> dict:
    cid = _validate_wb_id(conversation_id, "对话 ID")
    if not _is_safe_session_id(cid):
        raise ApiError(400, "对话 ID 含不支持的字符，无法安全清理本地文件")
    if not isinstance(delete_output_files, bool):
        raise ApiError(400, "deleteOutputFiles 必须为布尔值")

    with DB_LOCK:
        con = _workbuddy_connect()
        stage: _StagedDeletion | None = None
        try:
            _workbuddy_assert_schema(con)
            try:
                row = con.execute(
                    """
                    SELECT id, title, custom_title, transport, status, deleted_at, cwd
                    FROM sessions WHERE id = ?
                    """,
                    (cid,),
                ).fetchone()
            except sqlite3.DatabaseError as exc:
                raise ApiError(500, f"读取对话失败：{exc}") from exc
            if not row:
                raise ApiError(404, "对话不存在或已被删除")
            if (_db_text(row["transport"]).strip().lower() or "local") != "local":
                raise ApiError(400, "云端对话保存在云端，本工具仅支持删除 WorkBuddy 本地对话")
            if not _is_active_marker(row["deleted_at"]):
                raise ApiError(404, "对话不存在或已被删除")
            status = _db_text(row["status"]).strip().lower()
            if status in RUNNING_STATUSES:
                raise ApiError(409, "该对话当前处于运行中状态，请先在 WorkBuddy 中停止后再删除")
            title = _db_text(row["custom_title"]).strip() or _db_text(row["title"]).strip()
            cwd = _db_text(row["cwd"])

            file_targets, slugs, plan_warnings = _session_file_plan(cid, cwd)
            output_targets: list[Path] = []
            output_plan = None
            if delete_output_files:
                output_plan = _plan_output_file_targets({cid}, {cid: cwd})
                output_targets = output_plan["targets"]
                plan_warnings = plan_warnings + output_plan["warnings"]

            all_targets = _dedupe_delete_targets(file_targets + output_targets)
            backup = _create_db_backup()
            stage = _stage_delete_targets(all_targets)
            staged_originals = {target for target, _ in stage.moves}
            staged_count = len(stage.moves)
            staged_output_count = sum(
                1 for target in output_targets if target in staged_originals
            )

            now = int(time.time() * 1000)
            status_placeholders = ",".join("?" for _ in RUNNING_STATUSES_ORDERED)
            try:
                con.execute("BEGIN IMMEDIATE")
                cur = con.execute(
                    f"""
                    UPDATE sessions
                    SET deleted_at = ?, updated_at = ?, unread = 0
                    WHERE id = ? AND transport = 'local'
                      AND (deleted_at IS NULL OR deleted_at < 0)
                      AND lower(trim(COALESCE(status, ''))) NOT IN ({status_placeholders})
                    """,
                    (now, now, cid, *RUNNING_STATUSES_ORDERED),
                )
                if cur.rowcount != 1:
                    con.execute("ROLLBACK")
                    raise ApiError(409, "对话状态已变化，删除未完成，请刷新后重试")
                _delete_session_aux_rows(con, [cid])
                con.execute("COMMIT")
            except ApiError:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.OperationalError as exc:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise ApiError(503, f"写入 WorkBuddy 数据库失败（可能正被占用，请稍后重试）：{exc}") from exc
            except sqlite3.DatabaseError as exc:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise ApiError(500, f"写入 WorkBuddy 数据库失败：{exc}") from exc

            purge_errors = stage.purge()
            stage = None
            pruned, prune_errors = _prune_empty_project_dirs(slugs)
            cleanup = _cleanup_summary(
                plan_warnings,
                output_plan,
                staged_count,
                staged_output_count,
                pruned,
                purge_errors + prune_errors,
            )
        except Exception:
            if stage is not None:
                stage.rollback()
            raise
        finally:
            con.close()

    state = workbuddy_state()
    state["deleted"] = {
        "id": cid,
        "title": title,
        "deleteOutputFiles": delete_output_files,
        "cleanup": cleanup,
    }
    state["backup"] = backup
    return state


def delete_workbuddy_space(
    space_id: str,
    delete_conversations: bool,
    delete_output_files: bool = False,
    delete_project_folder: bool = True,
) -> dict:
    sid = _validate_wb_id(space_id, "项目 ID")
    if not _is_safe_session_id(sid):
        raise ApiError(400, "项目 ID 含不支持的字符，无法安全清理本地文件")
    if not isinstance(delete_conversations, bool):
        raise ApiError(400, "deleteConversations 必须为布尔值")
    if not isinstance(delete_output_files, bool):
        raise ApiError(400, "deleteOutputFiles 必须为布尔值")
    if not isinstance(delete_project_folder, bool):
        raise ApiError(400, "deleteProjectFolder 必须为布尔值")
    if delete_output_files and not delete_conversations:
        raise ApiError(400, "只有同时删除项目下的对话时，才能删除对话产出文件")

    with DB_LOCK:
        con = _workbuddy_connect()
        stage: _StagedDeletion | None = None
        try:
            _workbuddy_assert_schema(con)
            try:
                space = con.execute(
                    """
                    SELECT id, user_id, name, transport, status, deleted_at,
                           create_folder_path, primary_folder_path
                    FROM spaces WHERE id = ?
                    """,
                    (sid,),
                ).fetchone()
            except sqlite3.DatabaseError as exc:
                raise ApiError(500, f"读取项目失败：{exc}") from exc
            if not space:
                raise ApiError(404, "项目不存在或已被删除")
            if (_db_text(space["transport"]).strip().lower() or "local") != "local":
                raise ApiError(400, "本工具仅支持删除 WorkBuddy 本地项目")
            if not _is_active_marker(space["deleted_at"]) or _db_text(space["status"]) != "active":
                raise ApiError(404, "项目不存在或已被删除")
            user_id = _db_text(space["user_id"])
            try:
                session_rows = con.execute(
                    """
                    SELECT id, title, status, cwd FROM sessions
                    WHERE space_id = ? AND user_id = ? AND transport = 'local'
                      AND (deleted_at IS NULL OR deleted_at < 0)
                    """,
                    (sid, user_id),
                ).fetchall()
            except sqlite3.DatabaseError as exc:
                raise ApiError(500, f"读取项目下的对话失败：{exc}") from exc
            running_rows = [
                row for row in session_rows
                if _db_text(row["status"]).strip().lower() in RUNNING_STATUSES
            ]
            if delete_conversations and running_rows:
                raise ApiError(
                    409,
                    f"该项目下有 {len(running_rows)} 条对话正在运行，请先在 WorkBuddy 中停止后再删除",
                )
            selected_rows = list(session_rows) if delete_conversations else []
            selected_ids = [_db_text(row["id"]) for row in selected_rows]
            for cid in selected_ids:
                if not _is_safe_session_id(cid):
                    raise ApiError(500, f"项目下的对话 ID 含不支持的字符，无法安全清理本地文件：{cid}")

            folder_path = _db_text(space["create_folder_path"]) or _db_text(space["primary_folder_path"])
            other_folders: list[str] = []
            try:
                other_rows = con.execute(
                    """
                    SELECT create_folder_path, primary_folder_path FROM spaces
                    WHERE id != ? AND transport = 'local' AND status = 'active'
                      AND (deleted_at IS NULL OR deleted_at < 0)
                    """,
                    (sid,),
                ).fetchall()
                for other_row in other_rows:
                    other_folder = (
                        _db_text(other_row["create_folder_path"])
                        or _db_text(other_row["primary_folder_path"])
                    )
                    if other_folder:
                        other_folders.append(other_folder)
            except sqlite3.DatabaseError:
                other_folders = []

            folder_eval = _evaluate_project_folder(folder_path, other_folders)
            folder_target: Path | None = None
            folder_delete_reason: str | None = folder_eval["folderDeleteReason"]
            if delete_project_folder:
                if folder_eval["folderDeletable"]:
                    if running_rows:
                        folder_delete_reason = "项目下有对话正在运行，已保留项目文件夹"
                    else:
                        folder_target = Path(os.path.abspath(folder_path))
                        folder_delete_reason = None
            elif folder_eval["folderDeletable"]:
                folder_delete_reason = "未勾选删除项目文件夹"

            targets: list[Path] = []
            slugs: set[str] = set()
            plan_warnings: list[dict] = []
            space_targets, space_warnings = _space_file_plan(sid)
            targets.extend(space_targets)
            plan_warnings.extend(space_warnings)
            for row in selected_rows:
                cid = _db_text(row["id"])
                cwd = _db_text(row["cwd"])
                file_targets, file_slugs, file_warnings = _session_file_plan(cid, cwd)
                targets.extend(file_targets)
                slugs.update(file_slugs)
                plan_warnings.extend(file_warnings)

            output_targets: list[Path] = []
            output_plan = None
            if delete_output_files and selected_ids:
                cwd_by_id = {_db_text(row["id"]): _db_text(row["cwd"]) for row in selected_rows}
                output_plan = _plan_output_file_targets(
                    set(selected_ids),
                    cwd_by_id,
                    covered_folder=folder_target,
                )
                output_targets = output_plan["targets"]
                targets.extend(output_targets)
                plan_warnings.extend(output_plan["warnings"])

            if folder_target is not None:
                targets.append(folder_target)
            all_targets = _dedupe_delete_targets(targets)
            backup = _create_db_backup()
            stage = _stage_delete_targets(all_targets)
            staged_originals = {target for target, _ in stage.moves}
            staged_count = len(stage.moves)
            staged_output_count = sum(
                1 for target in output_targets if target in staged_originals
            )
            folder_was_staged = folder_target is not None and folder_target in staged_originals

            now = int(time.time() * 1000)
            deleted_count = 0
            unbound_count = 0
            try:
                con.execute("BEGIN IMMEDIATE")
                cur = con.execute(
                    """
                    UPDATE spaces SET deleted_at = ?, updated_at = ?
                    WHERE id = ? AND user_id = ? AND transport = 'local'
                      AND status = 'active'
                      AND (deleted_at IS NULL OR deleted_at < 0)
                    """,
                    (now, now, sid, user_id),
                )
                if cur.rowcount != 1:
                    con.execute("ROLLBACK")
                    raise ApiError(409, "项目状态已变化，删除未完成，请刷新后重试")
                if delete_conversations:
                    if selected_ids:
                        id_placeholders = ",".join("?" for _ in selected_ids)
                        status_placeholders = ",".join("?" for _ in RUNNING_STATUSES_ORDERED)
                        cur2 = con.execute(
                            f"""
                            UPDATE sessions
                            SET deleted_at = ?, updated_at = ?, unread = 0
                            WHERE id IN ({id_placeholders})
                              AND transport = 'local'
                              AND (deleted_at IS NULL OR deleted_at < 0)
                              AND lower(trim(COALESCE(status, ''))) NOT IN ({status_placeholders})
                            """,
                            (now, now, *selected_ids, *RUNNING_STATUSES_ORDERED),
                        )
                        if cur2.rowcount != len(selected_ids):
                            con.execute("ROLLBACK")
                            raise ApiError(409, "项目下对话状态已变化，删除未完成，请刷新后重试")
                        _delete_session_aux_rows(con, selected_ids)
                        deleted_count = len(selected_ids)
                else:
                    cur2 = con.execute(
                        """
                        UPDATE sessions
                        SET space_id = NULL, updated_at = ?
                        WHERE space_id = ? AND user_id = ? AND transport = 'local'
                          AND (deleted_at IS NULL OR deleted_at < 0)
                        """,
                        (now, sid, user_id),
                    )
                    unbound_count = max(0, int(cur2.rowcount))
                con.execute("COMMIT")
            except ApiError:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except sqlite3.OperationalError as exc:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise ApiError(503, f"写入 WorkBuddy 数据库失败（可能正被占用，请稍后重试）：{exc}") from exc
            except sqlite3.DatabaseError as exc:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise ApiError(500, f"写入 WorkBuddy 数据库失败：{exc}") from exc

            purge_errors = stage.purge()
            stage = None
            pruned, prune_errors = _prune_empty_project_dirs(slugs)
            cleanup = _cleanup_summary(
                plan_warnings,
                output_plan,
                staged_count,
                staged_output_count,
                pruned,
                purge_errors + prune_errors,
            )
            folder_deleted = folder_was_staged and not purge_errors
            if folder_deleted:
                folder_delete_reason = None
            elif folder_target is not None and folder_delete_reason is None:
                folder_delete_reason = "项目文件夹清理失败，请检查服务日志"
            space_name = _db_text(space["name"])
        except Exception:
            if stage is not None:
                stage.rollback()
            raise
        finally:
            con.close()

    state = workbuddy_state()
    state["deleted"] = {
        "id": sid,
        "name": space_name,
        "deleteConversations": delete_conversations,
        "deleteOutputFiles": delete_output_files,
        "deleteProjectFolder": delete_project_folder,
        "deletedConversationIds": selected_ids if delete_conversations else [],
        "deletedConversationCount": deleted_count,
        "unboundConversationCount": unbound_count,
        "folderPath": folder_path,
        "folderDeleted": folder_deleted,
        "folderKept": not folder_deleted,
        "folderDeleteReason": folder_delete_reason,
        "cleanup": cleanup,
    }
    state["backup"] = backup
    return state


# --------------------------------------------------------------------------- #
# 状态汇总
# --------------------------------------------------------------------------- #

def workbuddy_version() -> str | None:
    try:
        data = json.loads(LAUNCH_FILE.read_text(encoding="utf-8"))
        v = data.get("version")
        return str(v) if v else None
    except Exception:
        return None


def build_state() -> dict:
    try:
        _, models = _load_raw()
        load_error = None
    except ApiError as exc:
        models = []
        load_error = exc.message
    default_id = None
    for m in models:
        if m.get("isDefault") and isinstance(m.get("id"), str):
            default_id = m["id"]
            break
    state = {
        "ok": True,
        "configPath": str(MODELS_FILE),
        "configDir": str(CONFIG_DIR),
        "configExists": MODELS_FILE.exists(),
        "backupPath": str(BACKUP_FILE) if BACKUP_FILE.exists() else None,
        "models": models,
        "defaultModelId": default_id,
        "service": service_status(),
        "workbuddyVersion": workbuddy_version(),
        "logPath": str(LOG_FILE),
        "now": iso_now(),
    }
    if load_error:
        state["loadError"] = load_error
    return state


# --------------------------------------------------------------------------- #
# HTTP 服务
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "WorkBuddyModelManager/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 保持控制台安静，仅输出错误
        pass

    def _send_json(self, status: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_file(self, path: Path) -> None:
        if not path.is_file():
            self._send_json(404, {"ok": False, "error": "Not Found"})
            return
        import mimetypes
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if path.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        elif path.suffix in (".js",):
            ctype = "application/javascript; charset=utf-8"
        elif path.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif path.suffix == ".svg":
            ctype = "image/svg+xml"
        try:
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            raise ApiError(400, "无效的 Content-Length")
        if length < 0 or length > 1024 * 1024:
            raise ApiError(413, "请求内容过大")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "请求内容不是合法的 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "请求内容应为 JSON 对象")
        return data

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if method == "POST":
                # 局域网暴露时的基础防护：仅接受同源 JSON 请求，拒绝跨站表单/脚本写入
                origin = self.headers.get("Origin")
                if origin:
                    origin_netloc = urllib.parse.urlsplit(origin).netloc.lower()
                    if origin_netloc != (self.headers.get("Host") or "").lower():
                        self.close_connection = True
                        raise ApiError(403, "拒绝跨站请求")
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self.close_connection = True
                    raise ApiError(415, "请求必须使用 Content-Type: application/json")
            if method == "GET":
                if path in ("/", "/index.html"):
                    self._send_file(STATIC_DIR / "index.html")
                elif path.startswith("/static/"):
                    rel = path[len("/static/"):]
                    target = (STATIC_DIR / rel).resolve()
                    try:
                        target.relative_to(STATIC_DIR.resolve())
                    except ValueError:
                        raise ApiError(403, "Forbidden")
                    self._send_file(target)
                elif path == "/api/state":
                    self._send_json(200, build_state())
                elif path == "/api/service/status":
                    self._send_json(200, {"ok": True, "service": service_status(), "now": iso_now()})
                elif path == "/api/logs":
                    limit = 40
                    try:
                        limit = int((query.get("limit") or ["40"])[0])
                    except ValueError:
                        pass
                    self._send_json(200, {"ok": True, "logs": recent_logs(limit), "logPath": str(LOG_FILE)})
                elif path == "/api/workbuddy":
                    self._send_json(200, workbuddy_state())
                elif path == "/api/health":
                    self._send_json(200, {"ok": True, "now": iso_now()})
                elif path == "/favicon.ico":
                    self._send_file(STATIC_DIR / "favicon.svg")
                else:
                    self._send_json(404, {"ok": False, "error": "Not Found"})
                return

            if method == "POST":
                body = self._read_json()
                if path == "/api/models":
                    prev = body.get("previousId")
                    if prev is not None and not isinstance(prev, str):
                        raise ApiError(400, "previousId 格式错误")
                    payload = body.get("model")
                    if not isinstance(payload, dict):
                        raise ApiError(400, "缺少 model 字段")
                    entry = save_model(payload, prev or None)
                    state = build_state()
                    state["saved"] = entry
                    self._send_json(200, state)
                elif path == "/api/models/delete":
                    model_id = body.get("id")
                    if not isinstance(model_id, str):
                        raise ApiError(400, "缺少 id")
                    delete_model(model_id.strip())
                    self._send_json(200, build_state())
                elif path == "/api/models/default":
                    model_id = body.get("id")
                    if model_id is not None and not isinstance(model_id, str):
                        raise ApiError(400, "id 格式错误")
                    set_default_model(model_id.strip() if isinstance(model_id, str) and model_id.strip() else None)
                    self._send_json(200, build_state())
                elif path == "/api/fetch-models":
                    result = fetch_remote_models(body)
                    self._send_json(200, {"ok": True, **result})
                elif path == "/api/test-model":
                    payload = body.get("model")
                    if not isinstance(payload, dict):
                        raise ApiError(400, "缺少 model 字段")
                    result = test_remote_model(payload)
                    self._send_json(200, result)
                elif path == "/api/workbuddy/conversations/delete":
                    conv_id = body.get("id")
                    if not isinstance(conv_id, str) or not conv_id.strip():
                        raise ApiError(400, "缺少要删除的对话 ID")
                    delete_outputs = body.get("deleteOutputFiles", False)
                    if not isinstance(delete_outputs, bool):
                        raise ApiError(400, "deleteOutputFiles 必须为布尔值")
                    self._send_json(
                        200,
                        delete_workbuddy_conversation(conv_id, delete_outputs),
                    )
                elif path == "/api/workbuddy/spaces/delete":
                    space_id = body.get("id")
                    if not isinstance(space_id, str) or not space_id.strip():
                        raise ApiError(400, "缺少要删除的项目 ID")
                    delete_convs = body.get("deleteConversations", False)
                    if not isinstance(delete_convs, bool):
                        raise ApiError(400, "deleteConversations 必须为布尔值")
                    delete_outputs = body.get("deleteOutputFiles", False)
                    if not isinstance(delete_outputs, bool):
                        raise ApiError(400, "deleteOutputFiles 必须为布尔值")
                    delete_folder = body.get("deleteProjectFolder", True)
                    if not isinstance(delete_folder, bool):
                        raise ApiError(400, "deleteProjectFolder 必须为布尔值")
                    self._send_json(
                        200,
                        delete_workbuddy_space(
                            space_id,
                            delete_convs,
                            delete_outputs,
                            delete_folder,
                        ),
                    )
                elif path == "/api/service/restart":
                    result = restart_service()
                    self._send_json(200, result)
                else:
                    self._send_json(404, {"ok": False, "error": "Not Found"})
                return

            self._send_json(405, {"ok": False, "error": "Method Not Allowed"})
        except ApiError as exc:
            payload = {"ok": False, "error": exc.message}
            payload.update(exc.extra)
            self._send_json(exc.status, payload)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[error] {method} {self.path}: {exc!r}\n")
            sys.stderr.flush()
            self._send_json(500, {"ok": False, "error": f"服务器内部错误：{exc}"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _lan_ip() -> str | None:
    """探测本机默认路由网卡的 IPv4 地址，仅用于启动日志展示。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            addr = sock.getsockname()[0]
            return addr if addr and not addr.startswith("127.") else None
        finally:
            sock.close()
    except OSError:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="WorkBuddy 模型管家本地服务")
    parser.add_argument("--host", default=os.environ.get("WBMM_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WBMM_PORT", "8787")))
    args = parser.parse_args()
    httpd = Server((args.host, args.port), Handler)
    if args.host in ("0.0.0.0", "::", ""):
        lan = _lan_ip()
        lan_note = f"，局域网：http://{lan}:{args.port}" if lan else ""
        print(f"WorkBuddy 模型管家已启动：本机 http://127.0.0.1:{args.port}{lan_note}  (配置: {MODELS_FILE})", flush=True)
    else:
        print(f"WorkBuddy 模型管家已启动：http://{args.host}:{args.port}  (配置: {MODELS_FILE})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
