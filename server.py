#!/usr/bin/env python3
"""WorkBuddy 模型管家 —— 本地自定义模型配置与生效服务（仅依赖 Python 标准库）。

功能：
- 读写 WorkBuddy 官方自定义模型配置 ~/.workbuddy/models.json（原子写入 + 自动备份）
- 代理请求 OpenAI 兼容接口的 /models 获取模型列表
- 测试模型连通性
- 设置默认模型（isDefault）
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
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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
