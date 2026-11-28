#!/usr/bin/python3
"""Universal guest runtime for mainstream and custom Agent CLIs.

Design principles:
- Zero third-party dependencies (Python 3 standard library only).
- Blazing-fast batched probing: single process, package.json version inspection
  (0.2 ms vs 600 ms Node startup), fingerprint-keyed cache for CLIs and
  prerequisites, thread-safe parallel fallback.
- Ultra-low-latency pure-shell shims (<0.5 ms overhead) sourcing 0600 POSIX
  profile.env files with zero Python startup on CLI invocation.
- Strict account isolation: per-agent, per-account config/XDG/home roots,
  0700 directories, 0600 credentials, never passing API keys on CLI argv,
  and never exporting raw OAuth tokens or API keys back to the host UI.
- Conflict-safe shared resources (AGENTS.md, GEMINI.md, skills, prompts, etc.)
  with backups before any symlink consolidation.
- Managed T3 Code guest lifecycle with one-time pairing URL bootstrap.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:  # Python before 3.11; Super Cage's guests ship 3.13
    tomllib = None
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlparse
import uuid

HOME = Path.home()
ACCOUNTS_ROOT = HOME / ".local/share/cage/agent-accounts"
SHIMS_ROOT = HOME / ".local/share/cage/agent-shims"
AUTO_SHIMS_DIR = HOME / ".local/share/cage/auto-shims"
SHARED_ROOT = HOME / ".local/share/cage/agent-shared"
AGENT_LAUNCH_FILE = ACCOUNTS_ROOT / "launch.json"
CLAUDE_LAUNCH_FILE = HOME / ".local/share/cage/claude-accounts/launch.json"
CODEX_LAUNCH_FILE = HOME / ".local/share/cage/codex-accounts/launch.json"
T3CODE_DIR = HOME / ".local/share/cage/t3code"
T3CODE_ROOT = T3CODE_DIR
T3CODE_STATE_DIR = T3CODE_ROOT / "state"
T3CODE_STATE_FILE = T3CODE_ROOT / "runtime.json"
T3CODE_LOG_FILE = T3CODE_ROOT / "server.log"
T3CODE_LOCK_FILE = T3CODE_ROOT / "lifecycle.lock"
T3CODE_PAIR_FILE = T3CODE_ROOT / "pair.once"
T3CODE_LOG_MAX_BYTES = 65536
MAGPIE_ROOT = HOME / ".local/share/cage/magpie"
MAGPIE_STATE_FILE = MAGPIE_ROOT / "runtime.json"
MAGPIE_LOG_FILE = MAGPIE_ROOT / "server.log"
MAGPIE_LOCK_FILE = MAGPIE_ROOT / "lifecycle.lock"
MAGPIE_KEY_FILE = MAGPIE_ROOT / "web.key"
MAGPIE_TAKEOVER_FILE = MAGPIE_ROOT / "takeover"
MAGPIE_DEFAULT_PORT = 3430
MAGPIE_DEFAULT_GATEWAY_PORT = 3425
MAGPIE_LOG_MAX_BYTES = 65536
MAGPIE_KEY_RE = re.compile(r"^[A-Za-z0-9._~-]{16,}$")
HERDR_ROOT = HOME / ".local/share/cage/herdr"
HERDR_LOCK_FILE = HERDR_ROOT / "lifecycle.lock"
ORCA_ROOT = HOME / ".local/share/cage/orca"
ORCA_RELEASES_DIR = ORCA_ROOT / "releases"
ORCA_CURRENT_LINK = ORCA_ROOT / "current"
ORCA_PREVIOUS_LINK = ORCA_ROOT / "previous"
ORCA_DATA_DIR = ORCA_ROOT / "data"
ORCA_SHIMS_DIR = ORCA_ROOT / "shims"
ORCA_STATE_FILE = ORCA_ROOT / "runtime.json"
ORCA_LOG_FILE = ORCA_ROOT / "server.log"
ORCA_LOCK_FILE = ORCA_ROOT / "lifecycle.lock"
ORCA_INSTANCE_ID_FILE = ORCA_ROOT / "instance-id"
ORCA_BROWSER_WRAPPER = ORCA_ROOT / "open-browser.sh"
ORCA_DEFAULT_PORT = 16768
ORCA_LOG_MAX_BYTES = 65536
ORCA_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
ORCA_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ORCA_MEM_LIMIT_RE = re.compile(r"^\d+[KMGT]$")
ORCA_RELEASES_API = "https://api.github.com/repos/stablyai/orca/releases/latest"
ORCA_RELEASE_DL_BASE = "https://github.com/stablyai/orca/releases/download"
AUTO_UNSCHEDULED_ARGS = frozenset({
    "auth", "login", "logout", "setup-token", "update", "upgrade", "install",
    "uninstall", "migrate-installer", "doctor", "mcp", "plugin", "plugins",
    "config", "completion", "features", "debug", "cloud", "version", "help",
    "-v", "-V", "--version", "-h", "--help",
})
SHELL_SHIMS_MARKER_START = "# >>> super-cage-auto-shims >>>"
SHELL_SHIMS_MARKER_END = "# <<< super-cage-auto-shims <<<"
CACHE_DIR = HOME / ".cache/cage"
PROBE_CACHE_FILE = CACHE_DIR / "agent-probe-cache.json"
# npm pack files chosen in 安装来源: one per agent, pinned (pinned.json) until 恢复官方源.
PACKAGES_ROOT = HOME / ".local/share/cage/agent-packages"
PACKAGE_MAX_BYTES = 64 << 20
# stage-package's exit for a file it refused (agent_manager.go
# agentPackageRejectedExitCode): the workbench answers 400, not 502.
PACKAGE_REJECTED_EXIT = 3
PACKAGE_JSON_MAX_BYTES = 1 << 20
PACKAGE_FILES_MAX = 20000
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PROVIDER_PROBE_TIMEOUT = 6
OPEN_BIN = "/usr/local/libexec/cage-cli/bin/cage-open" if sys.platform == "darwin" else "/usr/local/bin/cage-open"

CLI_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{24}$")
PREP_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
FLAG_RE = re.compile(r"^--?[a-zA-Z0-9][a-zA-Z0-9._=-]{0,63}$")
VERSION_RE = re.compile(r"v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")
NPM_PKG_RE = re.compile(r"^(@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*$")
PY_PKG_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9._-]{0,126}[a-zA-Z0-9])?$")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
T3_QR_GLYPHS = frozenset("█▀▄▌▐░▒▓")
T3_SENSITIVE_LINE_RE = re.compile(
    r"(?i)(?:token="
    r"|['\"]?(?:access_?token|refresh_?token|id_?token|auth_?token|session_?token"
    r"|device_?token|invite_?token|relay_?token|public_?key_?b64|pairing_?url"
    r"|token|api[_-]?key|secret|client_?secret|authorization|cookie|set-cookie)['\"]?\s*[:=]\s*\S+"
    r"|pair#|/pair[/?#]|t3://|t3code://|orca://pair[^\s\"'<>]*|bearer\s+\S+"
    r"|[?&]k=[A-Za-z0-9._~-]{8,}|MAGPIE_WEB_KEY\s*[:=]\s*\S+|magpie_web_[A-Za-z0-9_]+\s*=\s*\S+)"
    r"|sk-|eyJ|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[0-9A-Za-z_]{20,}"
    r"|github_pat_[0-9A-Za-z_]{20,}|gsk_[0-9A-Za-z]{20,}|xai-[0-9A-Za-z]{20,}"
    r"|ak_[0-9A-Za-z]{20,}|r8_[0-9A-Za-z]{20,}|hf_[0-9A-Za-z]{20,}"
)


def _is_qr_line(clean_line):
    count = 0
    for ch in clean_line:
        if ch in T3_QR_GLYPHS:
            count += 1
            if count >= 2:
                return True
    return False

FORBIDDEN_ENV = {
    "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
    "BASH_ENV", "ENV", "PROMPT_COMMAND", "IFS", "HOME", "USER", "LOGNAME",
    "SHELL", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "PYTHONPATH", "PYTHONSTARTUP",
    "NODE_OPTIONS", "NODE_PATH", "RUBYOPT", "PERL5OPT", "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH", "BROWSER", "TERM",
}
FORBIDDEN_SHARED = {
    ".credentials.json", "credentials.json", "auth.json", "oauth_creds.json",
    "secrets.json", ".env", "token.json", "tokens.json", "hosts.json",
    "apps.json", "google_accounts.json",
}
AUTH_FIELD_KEYWORDS = (
    "token", "key", "secret", "auth", "session",
    "credential", "cookie", "oauth", "refresh", "email", "user",
)
SAFE_USER_BIN_DIRS = (
    HOME / ".local/bin",
    HOME / ".cursor/bin",
    HOME / ".opencode/bin",
    HOME / ".amp/bin",
    HOME / ".kimi/bin",
    HOME / ".factory/bin",
)


def is_safe_env_name(name):
    return (
        isinstance(name, str)
        and bool(ENV_NAME_RE.match(name))
        and name not in FORBIDDEN_ENV
        and not name.startswith("CAGE_")
    )


def enriched_path(exclude_dir=None):
    """Build a reliable search PATH covering user-local, mise, uv, cargo and brew bins."""
    candidates = [
        str(HOME / ".local/bin"),
        str(HOME / ".local/share/mise/shims"),
        str(HOME / ".cargo/bin"),
        str(HOME / ".cursor/bin"),
        str(HOME / ".opencode/bin"),
        str(HOME / ".amp/bin"),
        str(HOME / ".kimi/bin"),
        str(HOME / ".factory/bin"),
        str(HOME / ".npm-global/bin"),
    ]
    if sys.platform == "darwin":
        candidates.extend([
            "/usr/local/libexec/cage-cli/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ])
    existing = os.environ.get("PATH", os.defpath).split(os.pathsep)
    seen = set()
    out = []
    exclude_resolved = str(Path(exclude_dir).resolve()) if exclude_dir else None
    for item in [*candidates, *existing]:
        if not item:
            continue
        if exclude_resolved:
            try:
                if str(Path(item).resolve()) == exclude_resolved:
                    continue
            except OSError:
                if item == str(exclude_dir):
                    continue
        # Never pick our own agent/auto/tool shims when resolving real binaries.
        if (
            item.startswith(str(SHIMS_ROOT))
            or item == str(AUTO_SHIMS_DIR)
            or item == str(ORCA_SHIMS_DIR)
            or item == str(T3CODE_ROOT / "shims")
            or item in ("/usr/local/lib/cage-claude-bin", "/usr/local/lib/cage-codex-bin")
        ):
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return os.pathsep.join(out)


def find_binary(spec, path_str=None):
    path_str = path_str or enriched_path()
    names = [spec.get("binary", "")] + list(spec.get("fallback_binaries") or [])
    for name in names:
        if not name:
            continue
        found = shutil.which(name, path=path_str)
        if found:
            return found
    return ""


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def atomic_write_text(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        tmp_name = tmp.name
    os.chmod(tmp_name, mode)
    os.replace(tmp_name, path)


def atomic_write_json(path, value, mode=0o600):
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, separators=(",", ":")), mode=mode)


def fast_npm_package_version(binary_path):
    """Read version from nearest package.json in 0.2 ms without spawning Node.js."""
    try:
        resolved = Path(binary_path).resolve()
    except OSError:
        return ""
    if "node_modules" not in resolved.parts:
        return ""
    cur = resolved.parent
    for _ in range(5):
        pkg = cur / "package.json"
        if pkg.is_file():
            data = read_json(pkg)
            if isinstance(data, dict) and isinstance(data.get("version"), str):
                ver = data["version"].strip()
                if ver and len(ver) <= 64:
                    return ver
        if cur.name == "node_modules" or cur == cur.parent:
            break
        cur = cur.parent
    return ""


def binary_fingerprint(binary_path):
    try:
        p = Path(binary_path)
        resolved = p.resolve()
        st = resolved.stat()
        return f"{resolved}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def _cache_get(cache, key, lock=None):
    if lock is not None:
        with lock:
            return cache.get(key)
    return cache.get(key)


def _cache_set(cache, key, value, lock=None):
    if lock is not None:
        with lock:
            cache[key] = value
    else:
        cache[key] = value


def executable_version(binary_path, version_args, path_str, timeout=4):
    env = dict(os.environ, PATH=path_str, DISABLE_AUTOUPDATER="1", NO_COLOR="1")
    args = [binary_path, *(version_args or ["--version"])]
    res = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", timeout=timeout)
    output = (res.stdout or "").strip()
    if res.returncode:
        missing = re.search(r"Missing optional dependency (@openai/codex-[\w-]+)", output)
        reason = f"缺少平台包 {missing[1]}" if missing else f"退出码 {res.returncode}"
        raise ValueError(f"{Path(binary_path).name} 版本验证失败（{reason}）")
    for line in output.splitlines()[:5]:
        match = VERSION_RE.search(line)
        if match:
            return match[1]
    return output.splitlines()[0][:64] if output else ""


def read_cli_version(binary_path, version_args, path_str, cache, cache_lock=None):
    fp = binary_fingerprint(binary_path)
    if fp:
        cached = _cache_get(cache, fp, cache_lock)
        if isinstance(cached, str) and cached:
            return cached, False
    ver = fast_npm_package_version(binary_path)
    if not ver:
        try:
            ver = executable_version(binary_path, version_args, path_str)
        except (OSError, ValueError, subprocess.SubprocessError):
            ver = ""
    if fp and ver:
        _cache_set(cache, fp, ver, cache_lock)
        return ver, True
    return ver, False


def check_prerequisites(path_str, cache=None, cache_lock=None):
    out = {}
    dirty = False
    env = os.environ.copy()
    env["PATH"] = path_str
    tools = {
        "node": ["node", "--version"],
        "npm": ["npm", "--version"],
        "python3": ["python3", "--version"],
        "uv": ["uv", "--version"],
        "git": ["git", "--version"],
        "curl": ["curl", "--version"],
    }

    def check_one(item):
        name, cmd = item
        binary = shutil.which(cmd[0], path=path_str)
        if not binary:
            return name, {"available": False, "version": ""}, False
        fp = binary_fingerprint(binary)
        cache_key = f"prereq:{name}:{fp}" if fp else ""
        if cache is not None and cache_key:
            cached = _cache_get(cache, cache_key, cache_lock)
            if isinstance(cached, dict) and cached.get("available") is True:
                return name, {"available": True, "version": str(cached.get("version") or "")}, False
        try:
            res = subprocess.run([binary, *cmd[1:]], env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, timeout=3)
            line = (res.stdout or "").strip().splitlines()[0] if res.stdout else ""
            m = VERSION_RE.search(line)
            info = {"available": res.returncode == 0, "version": m.group(1) if m else line[:40]}
            if info["available"] and cache is not None and cache_key:
                _cache_set(cache, cache_key, info, cache_lock)
                return name, info, True
            return name, info, False
        except (OSError, subprocess.SubprocessError):
            return name, {"available": False, "version": ""}, False

    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, info, updated in pool.map(check_one, tools.items()):
            out[name] = info
            dirty = dirty or updated
    return out, dirty


def profile_root(agent_id, account_id):
    if not CLI_ID_RE.match(agent_id):
        raise ValueError("invalid agent_id")
    if account_id != "default" and not ACCOUNT_ID_RE.match(account_id):
        raise ValueError("invalid account_id")
    return ACCOUNTS_ROOT / agent_id / account_id


def resolve_dirs(spec, base):
    iso = spec.get("isolation") or {}
    mode = iso.get("mode", "xdg")
    if base.name == "default":
        defaults = iso.get("default_config_paths") or []
        cfg = Path(os.path.expanduser(defaults[0])) if defaults else (HOME / f".{spec['id']}")
        data = Path(os.path.expanduser(defaults[1])) if len(defaults) > 1 else cfg
        return {"profile": base, "config": cfg, "data": data, "state": data}
    if mode == "env_home":
        subdir = iso.get("config_subdir") or f".{spec['id']}"
        cfg = base / subdir
        return {"profile": base, "config": cfg, "data": base / "data", "state": base / "state"}
    return {
        "profile": base,
        "config": base / "config",
        "data": base / "data",
        "state": base / "state",
    }


def decode_jwt_claims(token):
    """Decode ONLY public payload claims of a JWT without returning or validating the secret."""
    if not isinstance(token, str) or token.count(".") < 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        raw = base64.urlsafe_b64decode(payload.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ensure_codex_file_credentials_store(cfg_dir):
    """Idempotently ensure top-level `cli_auth_credentials_store = \"file\"` in Codex config.toml."""
    cfg_dir = Path(cfg_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg_path = cfg_dir / "config.toml"
    setting_line = 'cli_auth_credentials_store = "file"\n'
    if not cfg_path.exists():
        atomic_write_text(cfg_path, setting_line, mode=0o600)
        return
    try:
        existing_mode = cfg_path.stat().st_mode & 0o777
        text = cfg_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    lines = text.splitlines(keepends=True)
    before = None
    if tomllib is not None:
        try:
            before = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return  # a file the user broke is left as it is
        if "cli_auth_credentials_store" in before:
            return
    # the first real table: a [ line inside a multi-line value is none
    first_table_idx = _toml_first_table(lines)
    if any(re.match(r"^\s*cli_auth_credentials_store\s*=", line) for line in lines[:first_table_idx]):
        return
    if first_table_idx < len(lines):
        prefix = "".join(lines[:first_table_idx])
        suffix = "".join(lines[first_table_idx:])
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        updated = prefix + setting_line + ("\n" if not prefix else "") + suffix
    else:
        body = text
        if body and not body.endswith("\n"):
            body += "\n"
        updated = body + setting_line
    if before is not None:
        try:
            after = tomllib.loads(updated)
        except tomllib.TOMLDecodeError:
            return
        if after.pop("cli_auth_credentials_store", None) != "file" or after != before:
            return
    atomic_write_text(cfg_path, updated, mode=existing_mode or 0o600)


def _parse_timestamp_seconds(val):
    if val is None:
        return 0
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        if val < 0:
            return None
        if val > 1e12:
            return int(val / 1000)
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0
        if s.isdigit():
            n = int(s)
            return int(n / 1000) if n > 1e12 else n
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except (ValueError, OverflowError):
            return None
    return None


def _parse_codex_window(window, observed_at, now):
    if not isinstance(window, dict):
        return None
    used = window.get("used_percent")
    if used is None:
        used = window.get("used_percentage")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not (0 <= used <= 100):
        return None
    resets_at = _parse_timestamp_seconds(window.get("resets_at"))
    if resets_at is None:
        return None
    if resets_at > 0 and resets_at <= now:
        return None
    return {
        "used_percentage": round(float(used), 2),
        "resets_at": int(resets_at),
        "observed_at": int(observed_at),
    }


def _find_newest_codex_rollouts(sessions_dir, limit=3):
    sessions_dir = Path(sessions_dir)
    if sessions_dir.is_symlink() or not sessions_dir.is_dir():
        return []
    found = []

    def collect(directory, depth):
        if len(found) >= limit or depth > 4:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name, reverse=True)
        except OSError:
            return
        for entry in entries:
            if not entry.is_symlink() and entry.is_file() and entry.name.startswith("rollout-") and entry.name.endswith(".jsonl"):
                found.append(entry)
                if len(found) >= limit:
                    return
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink():
                collect(entry, depth + 1)
                if len(found) >= limit:
                    return

    collect(sessions_dir, 0)
    return found


def read_codex_quota(cfg_dir, *, observed_after=None):
    """Fast O(1) bounded reader for Codex 5h/7d rate_limits from newest rollout-*.jsonl files."""
    rollouts = _find_newest_codex_rollouts(Path(cfg_dir) / "sessions", limit=3)
    if not rollouts:
        return None
    now = int(time.time())
    five_hour = None
    seven_day = None
    for path in rollouts:
        try:
            st = path.stat()
            size = st.st_size
            if size <= 0:
                continue
            offset = max(0, size - 65536)
            with path.open("rb") as fp:
                if offset > 0:
                    fp.seek(offset)
                raw = fp.read()
        except OSError:
            continue
        if offset > 0:
            nl = raw.find(b"\n")
            if nl >= 0:
                raw = raw[nl + 1:]
        file_mtime = int(st.st_mtime) if st.st_mtime > 0 else now
        for raw_line in reversed(raw.splitlines()):
            if b"rate_limits" not in raw_line:
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8", errors="ignore"))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            rl = obj.get("rate_limits")
            if not isinstance(rl, dict) and isinstance(obj.get("payload"), dict):
                rl = obj["payload"].get("rate_limits")
            if not isinstance(rl, dict) and isinstance(obj.get("msg"), dict):
                rl = obj["msg"].get("rate_limits")
            if not isinstance(rl, dict) or rl.get("limit_id") not in (None, "codex"):
                continue
            obs = _parse_timestamp_seconds(obj.get("timestamp")) or _parse_timestamp_seconds(rl.get("observed_at"))
            if observed_after is not None:
                event = obj.get("payload")
                if (obj.get("type") != "event_msg" or not isinstance(event, dict) or event.get("type") != "token_count"
                        or event.get("rate_limits") is not rl or not obs or not observed_after < obs <= now):
                    continue
            obs = obs or file_mtime
            if not obs or obs > now + 300:
                obs = min(file_mtime, now)
            if five_hour is None:
                five_hour = _parse_codex_window(rl.get("primary") or rl.get("five_hour"), obs, now)
            if seven_day is None:
                seven_day = _parse_codex_window(rl.get("secondary") or rl.get("seven_day"), obs, now)
            if five_hour is not None and seven_day is not None:
                break
        if five_hour is not None and seven_day is not None:
            break
    result = {}
    if five_hour is not None:
        result["five_hour"] = five_hour
    if seven_day is not None:
        result["seven_day"] = seven_day
    if not result:
        return None
    result["observed_at"] = max(w["observed_at"] for w in result.values())
    return result


def _json_has_nonempty_scalar(obj, depth=0):
    if depth > 6:
        return False
    if isinstance(obj, str):
        return bool(obj.strip())
    if isinstance(obj, dict):
        return any(_json_has_nonempty_scalar(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_json_has_nonempty_scalar(v, depth + 1) for v in obj[:32])
    return False


def _json_has_auth_field(obj, depth=0):
    if depth > 6:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if any(kw in kl for kw in AUTH_FIELD_KEYWORDS):
                if isinstance(v, str) and v.strip():
                    return True
                if isinstance(v, dict) and v and _json_has_nonempty_scalar(v, depth + 1):
                    return True
                if isinstance(v, list) and any(
                    (isinstance(x, str) and x.strip()) or (isinstance(x, dict) and _json_has_nonempty_scalar(x, depth + 1))
                    for x in v[:32]
                ):
                    return True
            if isinstance(v, (dict, list)) and _json_has_auth_field(v, depth + 1):
                return True
    elif isinstance(obj, list):
        for item in obj[:32]:
            if isinstance(item, (dict, list)) and _json_has_auth_field(item, depth + 1):
                return True
    return False


def _env_file_has_value(path):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if "=" not in s:
            continue
        key, val = s.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1].strip()
        if key and val and ENV_NAME_RE.match(key):
            return True
    return False


def _candidate_oauth_roots(spec, dirs):
    """Return deduplicated candidate directories for OAuth credential inspection."""
    roots = []
    seen = set()

    def add(p):
        if p is None:
            return
        key = str(p)
        if key not in seen:
            seen.add(key)
            roots.append(p)

    cfg = dirs.get("config")
    data_dir = dirs.get("data")
    state_dir = dirs.get("state")
    add(cfg)
    add(data_dir)
    add(state_dir)

    iso = spec.get("isolation") or {}
    if iso.get("mode", "xdg") == "xdg":
        subdirs = []
        if iso.get("config_subdir"):
            subdirs.append(iso["config_subdir"])
        for raw in iso.get("default_config_paths") or []:
            name = Path(os.path.expanduser(raw)).name
            if name:
                subdirs.append(name)
        agent_id = spec.get("id", "")
        binary = spec.get("binary", "")
        if agent_id:
            subdirs.append(agent_id)
        if binary:
            subdirs.append(binary)
        if agent_id == "antigravity":
            subdirs.extend([
                "antigravity-cli",
                "antigravity",
                "gemini/antigravity-cli",
                "gemini",
            ])
        for sub in subdirs:
            if not isinstance(sub, str) or not sub or sub.startswith("/") or ".." in Path(sub).parts:
                continue
            for base_dir in (cfg, data_dir, state_dir):
                if base_dir is not None:
                    add(base_dir / sub)
    return roots


def inspect_oauth_files(spec, dirs, *, include_quota=True):
    """Extract ONLY non-secret public identity from an agent's config/data directory."""
    agent_id = spec.get("id", "")
    cfg = dirs["config"]
    data_dir = dirs["data"]
    auth_spec = spec.get("auth") or {}

    if agent_id == "codex":
        auth = read_json(cfg / "auth.json")
        if isinstance(auth, dict):
            mode = auth.get("auth_mode") or ""
            tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else auth
            id_claims = decode_jwt_claims(tokens.get("id_token") or "")
            acc_claims = decode_jwt_claims(tokens.get("access_token") or "")
            auth_ns = acc_claims.get("https://api.openai.com/auth") or id_claims.get("https://api.openai.com/auth") or {}
            profile_ns = acc_claims.get("https://api.openai.com/profile") or {}
            email = id_claims.get("email") or profile_ns.get("email") or acc_claims.get("email") or ""
            plan = auth_ns.get("chatgpt_plan_type") or ""
            org = auth_ns.get("chatgpt_account_id") or auth_ns.get("organization_id") or ""
            exp = acc_claims.get("exp") or id_claims.get("exp") or 0
            if tokens.get("access_token") or tokens.get("refresh_token") or auth.get("OPENAI_API_KEY"):
                is_key = mode == "apiKey" or (bool(auth.get("OPENAI_API_KEY")) and not tokens.get("access_token"))
                out = {
                    "logged_in": True,
                    "auth_mode": "api_key" if is_key else "oauth",
                    "email": str(email),
                    "organization": str(org),
                    "plan": str(plan),
                    "expires_at": int(exp) if isinstance(exp, (int, float)) else 0,
                }
                quota = read_codex_quota(cfg) if include_quota else None
                if quota:
                    out["quota"] = quota
                return out
        return {"logged_in": False}

    if agent_id in ("gemini", "antigravity"):
        roots = _candidate_oauth_roots(spec, dirs)
        email = ""
        for root in roots:
            accounts = read_json(root / "google_accounts.json")
            if isinstance(accounts, dict):
                active = accounts.get("active")
                if isinstance(active, str) and active.strip():
                    email = active.strip()
                    break
                if isinstance(active, dict) and isinstance(active.get("email"), str) and active["email"].strip():
                    email = active["email"].strip()
                    break
        for root in roots:
            oauth = read_json(root / "oauth_creds.json")
            has_token = isinstance(oauth, dict) and any(
                isinstance(oauth.get(k), str) and oauth.get(k).strip()
                for k in ("access_token", "refresh_token", "id_token")
            )
            if has_token:
                claims = decode_jwt_claims(oauth.get("id_token") or "")
                found_email = email or claims.get("email") or ""
                exp_ms = oauth.get("expiry_date") or 0
                exp = int(exp_ms / 1000) if isinstance(exp_ms, (int, float)) and exp_ms > 1e12 else int(exp_ms or 0)
                return {
                    "logged_in": True,
                    "auth_mode": "oauth",
                    "email": str(found_email),
                    "plan": "Google OAuth",
                    "expires_at": exp,
                }
        if agent_id == "antigravity":
            for root in roots:
                pbtxt = root / "jetski_state.pbtxt"
                if pbtxt.is_file():
                    try:
                        if pbtxt.stat().st_size > 2:
                            text = pbtxt.read_text(encoding="utf-8", errors="ignore").strip()
                            if text:
                                found_email = email
                                if not found_email:
                                    m = re.search(r'(?i)\b(?:user_)?email\s*:\s*"([^"\s@]+@[^"\s@]+)"', text)
                                    if m:
                                        found_email = m.group(1)
                                return {
                                    "logged_in": True,
                                    "auth_mode": "oauth",
                                    "email": str(found_email),
                                    "plan": "Google OAuth",
                                }
                    except OSError:
                        pass
                creds = read_json(root / "credentials.json")
                if isinstance(creds, dict) and _json_has_auth_field(creds):
                    claims = decode_jwt_claims(creds.get("id_token") or "")
                    found_email = email or claims.get("email") or creds.get("email") or ""
                    return {
                        "logged_in": True,
                        "auth_mode": "oauth",
                        "email": str(found_email),
                        "plan": "Google OAuth",
                    }
        return {"logged_in": False}

    if agent_id == "opencode":
        for candidate in (data_dir / "opencode/auth.json", data_dir / "auth.json", cfg / "opencode/auth.json", cfg / "auth.json"):
            auth = read_json(candidate)
            if isinstance(auth, dict) and len(auth) > 0:
                providers = sorted(k for k, v in auth.items() if isinstance(k, str) and v)
                if providers:
                    return {
                        "logged_in": True,
                        "auth_mode": "oauth",
                        "provider": ", ".join(providers[:4]),
                        "plan": f"{len(providers)} 个供应商",
                    }
        return {"logged_in": False}

    if agent_id == "copilot":
        for candidate in (
            cfg / "github-copilot/hosts.json",
            cfg / "github-copilot/apps.json",
            cfg / "hosts.json",
            cfg / "apps.json",
            cfg / "config.json",
        ):
            data = read_json(candidate)
            if isinstance(data, dict):
                user = data.get("user") or data.get("login") or data.get("logged_in_users")
                if isinstance(user, list) and user:
                    first = user[0]
                    user = first.get("login") if isinstance(first, dict) else str(first)
                nested_token = False
                for val in data.values():
                    if isinstance(val, dict):
                        if not user and isinstance(val.get("user"), str) and val["user"].strip():
                            user = val["user"].strip()
                        if (isinstance(val.get("oauth_token"), str) and val["oauth_token"].strip()) or (
                            isinstance(val.get("token"), str) and val["token"].strip()
                        ):
                            nested_token = True
                top_token = (
                    (isinstance(data.get("oauth_token"), str) and bool(data["oauth_token"].strip()))
                    or (isinstance(data.get("token"), str) and bool(data["token"].strip()))
                )
                if user or top_token or nested_token:
                    return {"logged_in": True, "auth_mode": "oauth", "username": str(user or ""), "plan": "GitHub Copilot"}
        return {"logged_in": False}

    if agent_id == "qwen":
        oauth = read_json(cfg / "oauth_creds.json")
        if isinstance(oauth, dict) and (oauth.get("access_token") or oauth.get("refresh_token")):
            claims = decode_jwt_claims(oauth.get("id_token") or oauth.get("access_token") or "")
            return {
                "logged_in": True,
                "auth_mode": "oauth",
                "email": str(claims.get("email") or ""),
                "username": str(claims.get("name") or claims.get("sub") or ""),
                "plan": "Qwen OAuth",
            }
        return {"logged_in": False}

    if agent_id == "pi":
        # pi's auth.json maps each provider id to its credential; only the ids
        # and their sign-in leave the guest, never a token.
        auth = read_json(cfg / "auth.json")
        if isinstance(auth, dict):
            signed = sorted(
                k for k, v in auth.items()
                if isinstance(k, str) and CLI_ID_RE.match(k) and isinstance(v, dict) and v.get("type") == "oauth"
                and any(isinstance(v.get(f), str) and v[f].strip() for f in ("access", "refresh"))
            )
            if signed:
                out = {"logged_in": True, "auth_mode": "oauth", "provider": ", ".join(signed[:4])}
                for login in auth_spec.get("provider_logins") or []:
                    if isinstance(login, dict) and login.get("id") in signed:
                        out["provider_login"] = login["id"]
                        if isinstance(login.get("plan"), str) and login["plan"].strip():
                            out["plan"] = login["plan"].strip()[:64]
                        break
                return out

    # Generic fallback for amp, cline, cursor, vibe, kimi, droid, pi, custom agents.
    candidate_roots = _candidate_oauth_roots(spec, dirs)
    for rel in auth_spec.get("credential_files") or []:
        for root in candidate_roots:
            target = root / rel
            if not target.is_file():
                continue
            try:
                if target.stat().st_size <= 2:
                    continue
            except OSError:
                continue
            if target.suffix == ".json":
                data = read_json(target)
                if not _json_has_auth_field(data):
                    continue
                info = {"logged_in": True, "auth_mode": "oauth"}
                if isinstance(data, dict):
                    for k in ("email", "user_email", "account_email"):
                        if isinstance(data.get(k), str) and "@" in data[k]:
                            info["email"] = data[k]
                            break
                    for k in ("username", "user", "login"):
                        if isinstance(data.get(k), str) and data[k].strip():
                            info["username"] = data[k].strip()
                            break
                return info
            if target.name == ".env" or target.suffix == ".env":
                if not _env_file_has_value(target):
                    continue
                return {"logged_in": True, "auth_mode": "oauth"}
            try:
                content = target.read_text(encoding="utf-8", errors="ignore").strip()
                if content:
                    return {"logged_in": True, "auth_mode": "oauth"}
            except OSError:
                continue
    return {"logged_in": False}


def read_api_key_meta(base):
    cred = read_json(base / "credentials.json")
    if not isinstance(cred, dict) or not cred.get("api_key"):
        return None
    return _api_key_snapshot(cred)


def snapshot_account(spec, account_id):
    base = profile_root(spec["id"], account_id)
    if account_id != "default":
        api_meta = read_api_key_meta(base)
        if api_meta:
            return api_meta
    dirs = resolve_dirs(spec, base)
    return inspect_oauth_files(spec, dirs)


def probe_all(payload):
    specs = payload.get("specs") or []
    force = bool(payload.get("force"))
    path_str = enriched_path()
    cache = {} if force else (read_json(PROBE_CACHE_FILE, {}) or {})
    if not isinstance(cache, dict):
        cache = {}
    cache_lock = threading.Lock()
    prereqs, prereq_dirty = check_prerequisites(path_str, cache=cache, cache_lock=cache_lock)
    cache_dirty = prereq_dirty

    def probe_one(spec):
        agent_id = spec.get("id", "")
        binary = find_binary(spec, path_str)
        # A pin outlives its program (npm rm -g by hand): the page then
        # offers what the guest takes, 恢复官方源 or the pinned file again.
        pin = read_pin(agent_id)
        pinned = {"pinned_sha256": pin["sha256"], "pinned_version": str(pin.get("version") or "")[:64]} if pin else {}
        if not binary:
            return agent_id, {"installed": False, "binary_path": "", "version": "", "default_logged_in": False, **pinned}, False
        version, updated = read_cli_version(binary, spec.get("version_args"), path_str, cache, cache_lock=cache_lock)
        logins, probed = probe_provider_logins(spec, binary, path_str, cache, cache_lock)
        default_logged = False
        if spec.get("isolation", {}).get("mode") != "claude_native":
            try:
                snap = snapshot_account(spec, "default")
                default_logged = bool(snap.get("logged_in"))
            except Exception:
                default_logged = False
        state = {
            "installed": True,
            "binary_path": binary,
            "version": version,
            "default_logged_in": default_logged,
        }
        if logins:
            state["logins"] = logins
        state.update(pinned)
        return agent_id, state, updated or probed

    agents = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for agent_id, state, updated in pool.map(probe_one, specs):
            if agent_id:
                agents[agent_id] = state
                cache_dirty = cache_dirty or updated

    if cache_dirty:
        with cache_lock:
            if len(cache) > 256:
                snapshot_cache = dict(list(cache.items())[-128:])
            else:
                snapshot_cache = dict(cache)
        try:
            atomic_write_json(PROBE_CACHE_FILE, snapshot_cache, mode=0o600)
        except OSError:
            pass
    return {"prerequisites": prereqs, "agents": agents}


def ensure_npm_user_prefix(env):
    prefix = str(HOME / ".local")
    (HOME / ".local/bin").mkdir(parents=True, exist_ok=True)
    try:
        cur = subprocess.run(["npm", "prefix", "--global"], env=env, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=10)
        if cur.returncode == 0 and cur.stdout.strip() != prefix:
            subprocess.run(["npm", "config", "set", "--location=user", f"prefix={prefix}"],
                           env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def install_codex_npm(npm, env):
    """Verify the platform payload before publishing a normal user-global npm installation."""
    import ctypes

    prefix = HOME / ".local"
    package = prefix / "lib/node_modules/@openai/codex"
    launcher = prefix / "bin/codex"
    package.parent.mkdir(parents=True, exist_ok=True)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    with (package.parent / ".cage-codex.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if package.is_symlink() or (package.exists() and
                read_json(package / "package.json", {}).get("name") != "@openai/codex"):
            raise ValueError(f"现有目录不属于 npm 的 Codex 安装：{package}")
        if os.path.lexists(launcher) and (not launcher.is_symlink() or
                launcher.resolve() != (package / "bin/codex.js").resolve()):
            raise ValueError(f"现有 {launcher} 来自其他安装渠道，请使用原渠道升级")
        with tempfile.TemporaryDirectory(prefix=".cage-install-", dir=package.parent) as tmp:
            stage = Path(tmp)
            subprocess.run([npm, "install", "--include=optional", "--registry=https://registry.npmjs.org",
                            "--prefix", tmp, "--global", "@openai/codex@latest"],
                           env=env, stdin=subprocess.DEVNULL, check=True)
            new = stage / "lib/node_modules/@openai/codex"
            try:
                version = executable_version(str(stage / "bin/codex"), ["--version"], env["PATH"], timeout=12)
            except ValueError as exc:
                free_mib = shutil.disk_usage(prefix).free // (1024 * 1024)
                raise ValueError(f"{exc}。安装盘可用 {free_mib} MiB，请检查 npm 的下载和解包日志。") from exc
            if not version or version != read_json(new / "package.json", {}).get("version"):
                raise ValueError("下载的 Codex 平台程序与 npm 包版本不符，已保留原安装")
            # npm's standard relative launcher remains valid across manual npm updates.
            created_link = not os.path.lexists(launcher)
            if created_link:
                launcher.symlink_to(os.path.relpath(package / "bin/codex.js", launcher.parent))
            try:
                if package.exists():
                    # Both supported guest OSes can swap non-empty directories atomically.
                    libc = ctypes.CDLL(None, use_errno=True)
                    src, dst = os.fsencode(new), os.fsencode(package)
                    if sys.platform == "darwin":
                        status = libc.renamex_np(src, dst, 2)  # RENAME_SWAP
                    else:
                        status = libc.renameat2(-100, src, -100, dst, 2)  # RENAME_EXCHANGE
                    if status != 0:
                        raise OSError(ctypes.get_errno(), "无法切换 Codex 安装目录")
                else:
                    new.rename(package)
            except BaseException:
                if created_link:
                    launcher.unlink(missing_ok=True)
                raise


# ---------------------------------------------------------------------------
# Local npm pack files (安装来源 → 本地包). The host streams the file over the
# control channel into stage-package; install verifies it again, installs it
# with npm (dependencies from the registry) and pins it. Every Cage install
# path (the window, cage agent upgrade, cage-agent upgrade in the guest) reads
# the pin here, so none of them quietly goes back to npm latest.
# ---------------------------------------------------------------------------

def _package_dir(agent_id):
    if not CLI_ID_RE.match(agent_id or ""):
        raise ValueError("invalid agent_id")
    return PACKAGES_ROOT / agent_id


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_or_empty(path):
    try:
        return _file_sha256(path)
    except OSError:
        return ""


def _package_entry(manifest, binary):
    """The file npm links as the CLI: package.json bin, a path or a map of names."""
    bins = manifest.get("bin")
    rel = bins if isinstance(bins, str) else bins.get(binary) if isinstance(bins, dict) else ""
    rel = rel.strip() if isinstance(rel, str) else ""
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or len(rel) > 256 or rel.startswith("/") or "\\" in rel or ".." in Path(rel).parts:
        return ""
    return rel


def read_package_file(path, package, binary):
    """Name, version, CLI entry and file digests of an npm pack file, read without unpacking it.

    files maps each regular file under package/ except package.json to its
    sha256: a build of the same version (pi's gray builds share even the CLI
    entry with the registry's) differs from the registry's in some file."""
    files = {}
    try:
        with tarfile.open(path, "r:gz") as archive:
            info = archive.getmember("package/package.json")
            if not info.isfile() or info.size > PACKAGE_JSON_MAX_BYTES:
                raise ValueError
            manifest = json.loads(archive.extractfile(info).read().decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError
            for member in archive:
                rel = member.name[len("package/"):] if member.name.startswith("package/") else ""
                if not member.isfile() or not rel or rel == "package.json" or rel.startswith("/") or ".." in Path(rel).parts:
                    continue
                if len(files) >= PACKAGE_FILES_MAX:
                    raise ValueError
                digest = hashlib.sha256()
                stream = archive.extractfile(member)
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(chunk)
                files[rel] = digest.hexdigest()
    except (OSError, KeyError, ValueError, EOFError, tarfile.TarError, UnicodeDecodeError):
        raise ValueError("所选文件不是 npm pack 生成的安装包（.tgz 中没有 package/package.json）") from None
    name, version = manifest.get("name"), manifest.get("version")
    if name != package:
        raise ValueError(f"安装包是 {str(name)[:80]}，不是 {package}")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version.strip()) or len(version) > 64:
        raise ValueError("安装包的 package.json 没有有效的版本号")
    rel = _package_entry(manifest, binary)
    if not rel or rel not in files:
        raise ValueError(f"安装包里没有 {binary} 的入口文件")
    content = hashlib.sha256(json.dumps(sorted(files.items())).encode()).hexdigest()
    return {"name": name, "version": version.strip(), "entry": rel, "files": files, "content_sha256": content}


def _installed_matches(package, files):
    """Whether the global npm install of package holds every file of a pack file unchanged."""
    root = HOME / ".local/lib/node_modules" / package
    return bool(files) and all(_sha256_or_empty(root / rel) == sha for rel, sha in files.items())


def stage_package(agent_id, package, binary, source):
    """Receive one npm pack file on stdin into the agent's private folder, named by its sha256."""
    if not NPM_PKG_RE.match(package or "") or not binary or "/" in binary or len(binary) > 64:
        raise ValueError("invalid package")
    folder = _package_dir(agent_id)
    os.umask(0o077)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256()
    size = 0
    fd, tmp = tempfile.mkstemp(prefix=".incoming-", suffix=".tgz", dir=folder)
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in iter(lambda: source.read(1 << 20), b""):
                size += len(chunk)
                if size > PACKAGE_MAX_BYTES:
                    raise ValueError("安装包不能超过 64 MB")
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if size == 0:
            raise ValueError("安装包是空文件")
        info = read_package_file(tmp, package, binary)
        sha = digest.hexdigest()
        os.replace(tmp, folder / f"{sha}.tgz")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # At most the pinned file and this one stay.
    pin = read_pin(agent_id) or {}
    for old in _package_files(folder):
        if old.name not in (f"{sha}.tgz", f"{pin.get('sha256', '')}.tgz"):
            old.unlink(missing_ok=True)
    return {"sha256": sha, "size": size, "name": info["name"], "version": info["version"]}


def read_pin(agent_id):
    try:
        pin = read_json(_package_dir(agent_id) / "pinned.json")
    except ValueError:
        return None
    if isinstance(pin, dict) and SHA256_RE.match(str(pin.get("sha256", ""))):
        return pin
    return None


def _package_files(folder):
    """The pack files kept in an agent's folder, each named <sha256>.tgz; a
    file still coming in (.incoming-*.tgz, stage_package) is none of them."""
    if not folder.is_dir():
        return []
    return [p for p in folder.glob("*.tgz") if SHA256_RE.match(p.name[: -len(".tgz")])]


def clear_pin(agent_id):
    folder = _package_dir(agent_id)
    (folder / "pinned.json").unlink(missing_ok=True)
    for old in _package_files(folder):
        old.unlink(missing_ok=True)


def local_channel(spec, pin):
    """The reinstall channel of a pinned agent: the pinned file, with the npm channel's package name."""
    npm = next((c for c in spec.get("channels") or [] if c.get("kind") == "npm"), None)
    if not npm:
        raise ValueError(f"{spec.get('name', '')} 没有 npm 渠道，不能从本地包安装")
    return {"id": "local-package", "kind": "npm-local", "label": f"本地包 · {pin['sha256'][:8]}", "package": npm.get("package", "")}


@contextmanager
def _replacing_install(spec, package):
    """Let npm install package afresh with the program in place kept aside:
    npm keeps an installed copy of an equal version, so a swap between a
    pack file and the registry needs a clean slate. The package folder is
    moved, not removed; if the body fails (npm, or the program not found
    after it), the folder and its bin links go back as they were, so a
    failed reinstall never leaves the CLI gone. Checked against npm 11:
    with the folder moved away it installs anew, and a failed install
    leaves the bin link in place."""
    lib = HOME / ".local/lib"
    root = lib / "node_modules" / package
    keep = lib / (".cage-keep-" + hashlib.sha256(package.encode("utf-8")).hexdigest()[:16])
    bin_dir = HOME / ".local/bin"
    shutil.rmtree(keep, ignore_errors=True)
    links = {}
    moved = root.is_dir()
    if moved:
        inside = os.path.realpath(root) + os.sep
        for link in bin_dir.iterdir() if bin_dir.is_dir() else ():
            if link.is_symlink() and os.path.realpath(link).startswith(inside):
                links[link] = os.readlink(link)
        os.rename(root, keep)
    try:
        yield
    except BaseException:
        if moved:
            shutil.rmtree(root, ignore_errors=True)
            os.rename(keep, root)
            for link, target in links.items():
                if not (link.is_symlink() and os.readlink(link) == target):
                    link.unlink(missing_ok=True)
                    link.symlink_to(target)
            print(f"Put the previous {package} back in place.", flush=True)
        raise
    if moved:
        shutil.rmtree(keep, ignore_errors=True)


def _npm_bin_present(spec):
    """Whether npm linked the CLI into ~/.local/bin, where a global install
    under that prefix puts it (another copy elsewhere on PATH is not it)."""
    names = [spec.get("binary", ""), *(spec.get("fallback_binaries") or [])]
    return any(name and "/" not in name and (HOME / ".local/bin" / name).exists() for name in names)


def _npm_global_install(npm, spec_arg, env, prefer_offline=False):
    """npm install --global of one spec into ~/.local; prefer_offline for a
    second run right after a first one fetched everything it needs."""
    command = [npm, "install", "--include=optional", "--registry=https://registry.npmjs.org"]
    if prefer_offline:
        command.append("--prefer-offline")
    command += ["--prefix", str(HOME / ".local"), "--global", spec_arg]
    return subprocess.run(command, env=env, stdin=subprocess.DEVNULL).returncode


def install_pinned_package(spec, package, sha, npm, env):
    folder = _package_dir(spec["id"])
    path = folder / f"{sha}.tgz"
    if not SHA256_RE.match(sha or "") or not path.is_file():
        raise ValueError("本地安装包已不在环境中，请重新选择安装包或恢复官方源")
    if _file_sha256(path) != sha:
        raise ValueError("本地安装包校验失败（sha256 不符），请重新选择安装包")
    info = read_package_file(path, package, spec["binary"])
    print(f"Installing {package}@{info['version']} from local package {sha[:8]} (dependencies from the npm registry)...", flush=True)
    code = _npm_global_install(npm, str(path), env)
    if code != 0:
        raise ValueError(f"npm 安装本地包失败（退出码 {code}）")
    if not _installed_matches(package, info["files"]):
        # A copy of the same version can stay in place: install once more on
        # a clean slate, the program in place kept until that has worked.
        print("The installed files differ from the package; reinstalling...", flush=True)
        with _replacing_install(spec, package):
            code = _npm_global_install(npm, str(path), env, prefer_offline=True)
            if code != 0:
                raise ValueError(f"npm 安装本地包失败（退出码 {code}），已恢复原来的程序")
            if not _installed_matches(package, info["files"]):
                raise ValueError("安装后的程序与本地包内容不符，已停止并恢复原来的程序")
            if not _npm_bin_present(spec):
                raise ValueError(f"安装后未找到 {spec['binary']}，已恢复原来的程序")
    pin = {"sha256": sha, "name": package, "version": info["version"], "entry": info["entry"],
           "files": len(info["files"]), "content_sha256": info["content_sha256"], "installed_at": int(time.time())}
    atomic_write_json(folder / "pinned.json", pin, mode=0o600)
    for old in _package_files(folder):
        if old.name != path.name:
            old.unlink(missing_ok=True)
    return pin


def probe_provider_logins(spec, binary, path_str, cache, cache_lock=None):
    """Provider sign-ins the installed CLI reports, once per binary (fingerprint-keyed cache).

    Each probe runs in an empty scratch directory given through the agent's own
    isolation variable, so no account is read and nothing is written."""
    logins = [entry for entry in ((spec.get("auth") or {}).get("provider_logins") or [])
              if isinstance(entry, dict) and CLI_ID_RE.match(str(entry.get("id", "")))
              and isinstance(entry.get("probe"), list) and entry["probe"]
              and all(isinstance(arg, str) and arg and "\x00" not in arg and "\n" not in arg for arg in entry["probe"])]
    iso = spec.get("isolation") or {}
    env_var = iso.get("env_var", "") if iso.get("mode") in ("env_dir", "env_home") else ""
    if not logins or not is_safe_env_name(env_var):
        return "", False
    fp = binary_fingerprint(binary)
    key = "logins|" + fp if fp else ""
    if key:
        cached = _cache_get(cache, key, cache_lock)
        if isinstance(cached, str):
            return cached, False
    found = []
    with tempfile.TemporaryDirectory(prefix="cage-login-probe-") as scratch:
        env = dict(os.environ, PATH=path_str, NO_COLOR="1")
        env[env_var] = scratch
        for entry in logins:
            try:
                res = subprocess.run([binary, *entry["probe"]], env=env, cwd=scratch, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, errors="replace", timeout=PROVIDER_PROBE_TIMEOUT)
            except (OSError, subprocess.SubprocessError):
                return "", False
            reply = None
            for line in (res.stdout or "").splitlines()[:20]:
                line = line.strip()
                if line.startswith("{"):
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        reply = None
                    if isinstance(reply, dict):
                        break
            if isinstance(reply, dict) and (reply.get("reason") == "credentials_not_configured" or reply.get("status") == "ready"):
                found.append(entry["id"])
    value = ",".join(found)
    if key:
        _cache_set(cache, key, value, cache_lock)
        return value, True
    return value, False


def install_agent(payload):
    spec = payload["spec"]
    channel = payload["channel"]
    kind = channel.get("kind")
    restore = bool(payload.get("restore"))
    pin = read_pin(spec.get("id", "")) if CLI_ID_RE.match(spec.get("id", "")) else None
    if restore and kind != "npm":
        # The pin is an npm install: only the npm channel replaces it.
        raise ValueError("恢复官方源只能从 npm 官方源安装")
    if pin and kind not in ("npm-local", "existing") and not restore:
        raise ValueError(f"{spec.get('name', '')} 已钉住本地安装包 {pin['sha256'][:8]}，不会自动换回官方源。"
                         "要换回，请点「恢复官方源」。")
    path_str = enriched_path()
    env = os.environ.copy()
    env["PATH"] = path_str
    env["npm_config_fetch_retries"] = "3"
    env["npm_config_fetch_timeout"] = "120000"
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"

    if kind == "builtin" and spec["id"] == "claude":
        subprocess.run(["/bin/bash", "/usr/local/share/cage/upgrade-claude.sh"], env=env,
                       stdin=subprocess.DEVNULL, check=True)
    elif kind == "existing":
        binary = find_binary(spec, path_str)
        if not binary:
            raise ValueError(f"未在环境 PATH 中找到 {spec['binary']}，请先确认已安装")
    elif kind == "npm-local":
        pkg = channel.get("package", "")
        if not NPM_PKG_RE.match(pkg):
            raise ValueError("invalid npm package")
        npm = shutil.which("npm", path=path_str)
        if not npm:
            raise ValueError("环境中未找到 npm，请先安装 Node.js 或同步环境工具")
        ensure_npm_user_prefix(env)
        sha = str((payload.get("local") or {}).get("sha256") or (pin or {}).get("sha256") or "")
        install_pinned_package(spec, pkg, sha, npm, env)
    elif kind == "npm":
        pkg = channel.get("package", "")
        if not NPM_PKG_RE.match(pkg):
            raise ValueError("invalid npm package")
        npm = shutil.which("npm", path=path_str)
        if not npm:
            raise ValueError("环境中未找到 npm，请先安装 Node.js 或同步环境工具")
        ensure_npm_user_prefix(env)
        print(f"Installing {pkg}@latest via npm official registry...", flush=True)
        if pkg == "@openai/codex" and spec["id"] == "codex":
            install_codex_npm(npm, env)
        else:
            local_files = {}
            if restore and pin and pin.get("name") == pkg:
                try:
                    local_files = read_package_file(_package_dir(spec["id"]) / f"{pin['sha256']}.tgz", pkg, spec["binary"])["files"]
                except ValueError:
                    local_files = {}
            code = _npm_global_install(npm, f"{pkg}@latest", env)
            if code != 0:
                raise ValueError(f"npm 安装 {pkg} 失败（退出码 {code}）")
            if _installed_matches(pkg, local_files):
                # The pinned file and the registry can carry the same version
                # number, and npm then keeps what is installed: install the
                # registry's copy on a clean slate, the pinned program kept
                # (and the pin with it) until that has worked.
                print("The local package is still in place; reinstalling from the registry...", flush=True)
                with _replacing_install(spec, pkg):
                    code = _npm_global_install(npm, f"{pkg}@latest", env, prefer_offline=True)
                    if code != 0:
                        raise ValueError(f"npm 安装 {pkg} 失败（退出码 {code}），本地包已放回原处，仍保持钉住")
                    if not _npm_bin_present(spec):
                        raise ValueError(f"安装后未找到 {spec['binary']}，本地包已放回原处，仍保持钉住")
    elif kind == "uv":
        pkg = channel.get("package", "")
        if not PY_PKG_RE.match(pkg):
            raise ValueError("invalid python package")
        uv = shutil.which("uv", path=path_str)
        if uv:
            print(f"Installing {pkg} via uv tool...", flush=True)
            res = subprocess.run([uv, "tool", "install", "--upgrade", pkg], env=env, stdin=subprocess.DEVNULL)
        else:
            pipx = shutil.which("pipx", path=path_str)
            if pipx:
                print(f"Installing {pkg} via pipx...", flush=True)
                res = subprocess.run([pipx, "install", "--force", pkg], env=env, stdin=subprocess.DEVNULL)
            else:
                py = shutil.which("python3", path=path_str) or sys.executable
                print(f"Installing {pkg} via python3 -m pip --user...", flush=True)
                res = subprocess.run([py, "-m", "pip", "install", "--user", "--upgrade", pkg], env=env, stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            raise ValueError(f"安装 Python 工具 {pkg} 失败（退出码 {res.returncode}）")
    elif kind == "pip":
        pkg = channel.get("package", "")
        if not PY_PKG_RE.match(pkg):
            raise ValueError("invalid python package")
        py = shutil.which("python3", path=path_str) or sys.executable
        print(f"Installing {pkg} via pip...", flush=True)
        res = subprocess.run([py, "-m", "pip", "install", "--user", "--upgrade", pkg], env=env, stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            raise ValueError(f"pip 安装 {pkg} 失败（退出码 {res.returncode}）")
    elif kind == "script":
        script_url = channel.get("script_url", "")
        parsed = urlparse(script_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("invalid installer URL")
        curl = shutil.which("curl", path=path_str)
        if not curl:
            raise ValueError("环境中未找到 curl")
        print(f"Downloading official installer from {parsed.hostname}...", flush=True)
        with tempfile.NamedTemporaryFile(prefix="cage-cli-install-", suffix=".sh", delete=False) as tmp:
            script_path = tmp.name
        try:
            dl = subprocess.run(
                [curl, "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2", "-fsSL", "--connect-timeout", "20", "-o", script_path, script_url],
                env=env, stdin=subprocess.DEVNULL,
            )
            if dl.returncode != 0:
                raise ValueError(f"下载官方安装脚本失败（curl 退出码 {dl.returncode}）")
            print(f"Running official installer for {spec['name']}...", flush=True)
            res = subprocess.run(["/bin/bash", script_path], env=env, stdin=subprocess.DEVNULL)
            if res.returncode != 0:
                raise ValueError(f"官方安装脚本执行失败（退出码 {res.returncode}）")
        finally:
            try:
                os.unlink(script_path)
            except OSError:
                pass
    else:
        raise ValueError(f"unsupported install channel kind: {kind}")

    if pin and restore and kind != "npm-local":
        clear_pin(spec["id"])
        print(f"Unpinned the local package {pin['sha256'][:8]}; {spec.get('name', '')} follows {channel.get('label') or kind} again.", flush=True)

    # Invalidate probe cache and verify installation immediately.
    try:
        PROBE_CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    refreshed_path = enriched_path()
    binary = find_binary(spec, refreshed_path)
    if not binary:
        raise ValueError(f"安装完成但未在 PATH 中找到可执行文件 {spec['binary']}，请检查安装日志")
    # npm may exit zero even when a platform-specific optional binary was omitted.
    version = executable_version(binary, spec.get("version_args"), refreshed_path)
    print(f"Installed {spec['name']} ({version or 'ready'}) at {binary}", flush=True)
    return {"installed": True, "binary_path": binary, "version": version}


def upgrade_agent(argv, catalog):
    if argv in (["-h"], ["--help"]):
        print("Usage: cage-agent upgrade [agent-id]")
        return 0
    if len(argv) > 1:
        raise ValueError("用法：cage-agent upgrade [agent-id]")
    if not isinstance(catalog, list) or not catalog:
        raise ValueError("找不到 Cage 的 Agent 目录，请先同步客机组件")
    path_str = enriched_path()
    installed = {}
    for spec in catalog:
        channels = [c for c in spec["channels"] if c["kind"] != "existing"]
        if channels and find_binary(spec, path_str):
            pin = read_pin(spec["id"]) if CLI_ID_RE.match(spec.get("id", "")) else None
            # A pinned agent reinstalls its local package: never npm latest.
            channel = local_channel(spec, pin) if pin else next((c for c in channels if c.get("recommended")), channels[0])
            installed[spec["id"]] = (spec, channel)
    if not installed:
        raise ValueError("没有检测到可升级的 Agent CLI")
    if argv:
        choice = argv[0]
    else:
        ids = list(installed)
        for i, (spec, channel) in enumerate(installed.values(), start=1):
            print(f"{i}. {spec['name']} ({spec['id']}) · {channel['label']}")
        try:
            choice = input("选择要升级的 Agent（编号或 ID，回车取消）：").strip()
        except EOFError:
            choice = ""
        if not choice:
            return 0
        if choice.isascii() and choice.isdecimal() and 1 <= int(choice) <= len(ids):
            choice = ids[int(choice) - 1]
    if choice not in installed:
        raise ValueError("选择的 Agent 未安装或没有可用的升级渠道")
    spec, channel = installed[choice]
    local = {"sha256": read_pin(spec["id"])["sha256"]} if channel["kind"] == "npm-local" else None
    install_agent({"spec": spec, "channel": channel, **({"local": local} if local else {})})
    return 0


def _is_in_safe_user_bin_dir(path):
    p = Path(path)
    try:
        parent = p.parent.resolve()
    except OSError:
        return False
    for allowed in SAFE_USER_BIN_DIRS:
        try:
            allowed_resolved = allowed.resolve()
        except OSError:
            continue
        if parent == allowed_resolved:
            try:
                st = p.lstat()
                if st.st_uid == os.getuid():
                    return True
            except OSError:
                return False
    return False


def uninstall_agent(payload):
    spec = payload["spec"]
    channel = payload.get("channel") or {}
    kind = channel.get("kind") or ""
    path_str = enriched_path()
    env = os.environ.copy()
    env["PATH"] = path_str

    if kind in ("npm", "npm-local"):
        pkg = channel.get("package", "")
        if not NPM_PKG_RE.match(pkg):
            raise ValueError("invalid npm package")
        npm = shutil.which("npm", path=path_str)
        if not npm:
            raise ValueError("环境中未找到 npm，无法卸载")
        res = subprocess.run(
            [npm, "uninstall", "--prefix", str(HOME / ".local"), "--global", pkg],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        if res.returncode != 0:
            raise ValueError(f"npm 卸载 {pkg} 失败（退出码 {res.returncode}）")
    elif kind == "uv":
        pkg = channel.get("package", "")
        if not PY_PKG_RE.match(pkg):
            raise ValueError("invalid python package")
        succeeded = False
        errors = []
        uv = shutil.which("uv", path=path_str)
        if uv:
            res = subprocess.run([uv, "tool", "uninstall", pkg], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if res.returncode == 0:
                succeeded = True
            else:
                errors.append(f"uv({res.returncode})")
        if not succeeded:
            pipx = shutil.which("pipx", path=path_str)
            if pipx:
                res = subprocess.run([pipx, "uninstall", pkg], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
                if res.returncode == 0:
                    succeeded = True
                else:
                    errors.append(f"pipx({res.returncode})")
        if not succeeded:
            py = shutil.which("python3", path=path_str) or sys.executable
            res = subprocess.run([py, "-m", "pip", "uninstall", "-y", pkg], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if res.returncode == 0:
                succeeded = True
            else:
                errors.append(f"pip({res.returncode})")
        if not succeeded and find_binary(spec, enriched_path()):
            detail = ", ".join(errors) if errors else "未找到可用的 Python 卸载工具"
            raise ValueError(f"卸载 Python 工具 {pkg} 失败：{detail}")
    elif kind == "pip":
        pkg = channel.get("package", "")
        if not PY_PKG_RE.match(pkg):
            raise ValueError("invalid python package")
        py = shutil.which("python3", path=path_str) or sys.executable
        res = subprocess.run(
            [py, "-m", "pip", "uninstall", "-y", pkg],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        if res.returncode != 0:
            raise ValueError(f"pip 卸载 {pkg} 失败（退出码 {res.returncode}）")
    elif kind == "script":
        names = [n for n in [spec.get("binary", ""), *(spec.get("fallback_binaries") or [])] if n]
        removed = []
        for bin_dir in SAFE_USER_BIN_DIRS:
            for name in names:
                candidate = bin_dir / name
                if (candidate.exists() or candidate.is_symlink()) and _is_in_safe_user_bin_dir(candidate):
                    try:
                        candidate.unlink()
                        removed.append(str(candidate))
                    except OSError as exc:
                        raise ValueError(f"移除 {candidate} 失败：{exc}") from exc
        remaining = find_binary(spec, enriched_path())
        if remaining and not _is_in_safe_user_bin_dir(remaining):
            raise ValueError(f"检测到系统目录中的可执行文件 {remaining}，为保护系统安全不会自动删除，请手动卸载")
    elif kind not in ("", "existing"):
        raise ValueError(f"unsupported uninstall channel kind: {kind}")

    pin = read_pin(spec["id"]) if kind in ("npm", "npm-local") and CLI_ID_RE.match(spec.get("id", "")) else None
    if pin and pin.get("name") == channel.get("package"):
        clear_pin(spec["id"])
    # Remove only the Cage-managed PATH shim; never delete user accounts or credentials.
    shim_dir = SHIMS_ROOT / spec["id"]
    if shim_dir.exists():
        shutil.rmtree(shim_dir, ignore_errors=True)
    try:
        PROBE_CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True}


# The hosts a gateway may be reached at over plain HTTP: this guest itself.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _validate_base_url(base_url):
    base_url = (base_url or "").strip()
    if base_url:
        parsed = urlparse(base_url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("自定义网关地址无效")
        if parsed.scheme == "http" and parsed.hostname not in LOOPBACK_HOSTS:
            raise ValueError("非本机网关必须使用 HTTPS 地址")
    return base_url


def _model_text_ok(text):
    """A model id or name as the workbench, this runtime and the page all
    take it (agent_models.go validAgentModelText): at most 128 bytes of
    UTF-8 and no control character, C0, DEL and C1 alike."""
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return size <= 128 and not any(unicodedata.category(ch) == "Cc" for ch in text)


def _model_label(model_id):
    """A model id for an error line: quoted, controls escaped, clipped."""
    shown = "".join(f"\\x{ord(ch):02x}" if unicodedata.category(ch) == "Cc"
                    else f"\\u{ord(ch):04x}" if unicodedata.category(ch) == "Cs" else ch for ch in str(model_id))
    return '"' + _clip_bytes(shown, 60) + '"'


def _validate_model(model):
    model = (model or "").strip()
    if not _model_text_ok(model):
        raise ValueError(f"模型 {_model_label(model)} 无效：最多 128 字节，不能含控制字符")
    return model


@contextmanager
def _profile_lock(base):
    """Serialize profile mutations (prepare/credentials/profile.env) per account."""
    os.umask(0o077)
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = base / ".profile.lock"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(lock_path, 0o600)
    with os.fdopen(fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _quoted_literal(val):
    sv = str(val)
    if any(ch in sv for ch in ("\x00", "\r", "\n")):
        return None
    return shlex.quote(sv)


def _default_prep_hash(spec, account_id):
    canonical = json.dumps(
        {
            "spec": spec,
            "runtime": str(Path(__file__).resolve()),
            "account_id": account_id,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def set_api_key(payload):
    spec = payload["spec"]
    account_id = payload["account_id"]
    if account_id == "default":
        raise ValueError("API key must use an isolated profile")
    base = profile_root(spec["id"], account_id)
    api_key = (payload.get("api_key") or "").strip()
    if not api_key or len(api_key) > 4096 or any(ch in api_key for ch in ("\x00", "\r", "\n")):
        raise ValueError("API Key 格式无效")
    env_var = (payload.get("env_var") or "").strip()
    if not env_var:
        candidates = (spec.get("auth") or {}).get("api_key_env_vars") or []
        env_var = candidates[0] if candidates else ""
    if not is_safe_env_name(env_var):
        raise ValueError("API Key 环境变量名无效")
    base_url = _validate_base_url(payload.get("base_url"))
    model = _validate_model(payload.get("model"))
    provider = (payload.get("provider") or "").strip()[:64]
    prefix = api_key[:4] if len(api_key) >= 8 else ""
    suffix = api_key[-4:] if len(api_key) >= 4 else "****"
    hint = f"{prefix}...{suffix}" if prefix else f"***{suffix}"
    fingerprint = hashlib.sha256(f"{spec['id']}\n{env_var}\n{base_url}\n{api_key}".encode("utf-8")).hexdigest()[:24]

    picks = _model_picks(payload["models"]) if payload.get("models") is not None else None
    requested = str(payload.get("protocol") or "")

    with _profile_lock(base):
        previous = read_json(base / "credentials.json")
        previous = previous if isinstance(previous, dict) else {}
        record = {
            "api_key": api_key,
            "env_var": env_var,
            "base_url": base_url,
            "model": model,
            "provider": provider,
            "key_hint": hint,
            "key_fingerprint": fingerprint,
            "updated_at": int(time.time()),
        }
        # a new key keeps the models picked for the old one
        record["models"] = picks if picks is not None else (previous.get("models") or [])
        ids = [m["id"] for m in record["models"] if isinstance(m, dict)]
        if ids and record["model"] not in ids:
            kept = str(previous.get("model") or "")
            record["model"] = kept if kept in ids else ids[0]
        protocol = requested if requested in MODEL_PROTOCOLS else str(previous.get("protocol") or "")
        if protocol:
            record["protocol"] = protocol
        record["native_default"] = str(previous.get("native_default") or "")
        # an account with no models picked, now or before, leaves the CLI's
        # own config files alone: not read, not rewritten
        had_picks = any(isinstance(m, dict) for m in previous.get("models") or [])
        files = native_model_files(spec, account_id, record) if ids or had_picks else []
        record["native_default"] = record["model"] if ids else ""
        atomic_write_json(base / "credentials.json", record, mode=0o600)
        _commit_model_files(files)
        write_profile_env(spec, account_id)
    return _api_key_snapshot(record)


def update_api_key_meta(payload):
    spec = payload["spec"]
    account_id = payload["account_id"]
    if account_id == "default":
        raise ValueError("API key must use an isolated profile")
    base = profile_root(spec["id"], account_id)
    with _profile_lock(base):
        cred_path = base / "credentials.json"
        cred = read_json(cred_path)
        if not isinstance(cred, dict) or not cred.get("api_key"):
            raise ValueError("未找到已保存的 API Key 凭据")

        if "env_var" in payload and payload["env_var"] is not None:
            env_var = str(payload["env_var"]).strip()
            if not env_var:
                candidates = (spec.get("auth") or {}).get("api_key_env_vars") or []
                env_var = cred.get("env_var") or (candidates[0] if candidates else "")
            if not is_safe_env_name(env_var):
                raise ValueError("API Key 环境变量名无效")
        else:
            env_var = str(cred.get("env_var") or "")

        base_url = _validate_base_url(payload["base_url"]) if ("base_url" in payload and payload["base_url"] is not None) else str(cred.get("base_url") or "")
        model = _validate_model(payload["model"]) if ("model" in payload and payload["model"] is not None) else str(cred.get("model") or "")
        provider = str(payload["provider"]).strip()[:64] if ("provider" in payload and payload["provider"] is not None) else str(cred.get("provider") or "")

        api_key = str(cred["api_key"])
        fingerprint = hashlib.sha256(f"{spec['id']}\n{env_var}\n{base_url}\n{api_key}".encode("utf-8")).hexdigest()[:24]

        picked = [m["id"] for m in cred.get("models") or [] if isinstance(m, dict)]
        if picked and model and model not in picked:
            raise ValueError("默认模型必须是已选的模型之一")
        if picked and not model:
            # the default is the picker's: a form that leaves it out keeps it
            kept = str(cred.get("model") or "")
            model = kept if kept in picked else picked[0]
        cred.update({
            "env_var": env_var,
            "base_url": base_url,
            "model": model,
            "provider": provider,
            "key_fingerprint": fingerprint,
            "updated_at": int(time.time()),
        })
        # a new gateway or variable is written into the CLI's config too;
        # with no models picked there is nothing of Super Cage's in it
        files = native_model_files(spec, account_id, cred) if picked else []
        cred["native_default"] = cred["model"] if picked else ""
        atomic_write_json(cred_path, cred, mode=0o600)
        _commit_model_files(files)
        write_profile_env(spec, account_id)
    return _api_key_snapshot(cred, fingerprint)


def clear_credentials(payload):
    spec = payload["spec"]
    account_id = payload["account_id"]
    if account_id == "default":
        raise ValueError("refusing to delete default directory")
    base = profile_root(spec["id"], account_id)
    with _profile_lock(base):
        cred = base / "credentials.json"
        saved = read_json(cred)
        if isinstance(saved, dict) and saved.get("models"):
            # take the account's models out of its CLI's config; a config the
            # user broke by hand is left as it is
            try:
                _commit_model_files(native_model_files(spec, account_id, {**saved, "models": []}))
            except (ValueError, OSError):
                pass
        cred.unlink(missing_ok=True)
        (base / MODELS_CACHE_NAME).unlink(missing_ok=True)
        write_profile_env(spec, account_id)
    return {"ok": True}


# ---------------------------------------------------------------------------
# API key model lists and the models an account offers its CLI
#
# A list is fetched only when the user asks (the accounts page), the way
# magpie 0.1.4823 fetches a provider's (internal/catalog/live.go,
# gemini_list.go): the same URLs in the same order, the same headers, pages
# followed to the end. The key never leaves this guest: a saved account's is
# read from its 0600 credentials.json, a draft's is used in memory only. The
# rows carry what the vendor said and nothing else; the host fills the rest
# in. The models the user picks are kept in credentials.json and written into
# the CLI's own config in the account's isolated directory.
# ---------------------------------------------------------------------------

MODEL_LIST_TIMEOUT = 8.0
# Every URL tried, name lookups included, within this; the workbench gives
# the whole call 25 s (agent_models.go agentModelsTimeout).
MODEL_LIST_DEADLINE = 18.0
MODEL_LIST_MAX_BYTES = 8 << 20
MODEL_LIST_PAGES = 20
MODEL_LIST_PAGE_LIMIT = 1000
MODEL_LIST_MAX_ROWS = 4000
MODEL_PICKS_MAX = 256
MODEL_FACT_MAX = 10_000_000
MODELS_CACHE_NAME = "models-cache.json"
NATIVE_PROVIDER_ID = "cage"
NATIVE_PROVIDER_NAME = "Super Cage"
MODEL_PROTOCOLS = ("openai", "anthropic", "gemini")
MODEL_PROTOCOL_BY_ENV = {
    "ANTHROPIC_API_KEY": "anthropic",
    "ANTHROPIC_AUTH_TOKEN": "anthropic",
    "GEMINI_API_KEY": "gemini",
    "GOOGLE_API_KEY": "gemini",
}
MODEL_BASE_BY_ENV = {
    "OPENAI_API_KEY": "https://api.openai.com/v1",
    "OPENROUTER_API_KEY": "https://openrouter.ai/api/v1",
    "ANTHROPIC_API_KEY": "https://api.anthropic.com",
    "ANTHROPIC_AUTH_TOKEN": "https://api.anthropic.com",
    "GEMINI_API_KEY": "https://generativelanguage.googleapis.com/v1beta",
    "GOOGLE_API_KEY": "https://generativelanguage.googleapis.com/v1beta",
    "DEEPSEEK_API_KEY": "https://api.deepseek.com",
    "MISTRAL_API_KEY": "https://api.mistral.ai/v1",
    "MOONSHOT_API_KEY": "https://api.moonshot.ai/v1",
    "DASHSCOPE_API_KEY": "https://dashscope.aliyuncs.com/compatible-mode/v1",
}
# What magpie strips off a base to find the root it also asks (listURLs).
MODEL_ROOT_SUFFIXES = ("/anthropic", "/apps/anthropic", "/api/anthropic", "/v1", "/api", "/api/v1")
# Not chat models: magpie's ServesOf, DrawsID, FilmsID and textModel words.
MODEL_NOT_CHAT_WORDS = ("embed", "-tts", "image", "audio", "-live", "robotics", "computer-use", "deep-research",
                        "transcribe", "realtime", "moderation", "whisper", "dall-e", "sora", "rerank", "imagen",
                        "imagine", "flux", "seedream", "cogview", "stable-diffusion", "sdxl", "wanx", "kolors", "hidream")
MODEL_NOT_CHAT_TYPES = ("embedding", "embeddings", "rerank", "reranking", "image", "video", "speech", "audio",
                        "transcription", "transcribe", "moderation", "realtime", "evaluation")


def _clip_bytes(text, limit):
    data = str(text).encode("utf-8")
    if len(data) <= limit:
        return str(text)
    return data[: limit - 3].decode("utf-8", "ignore") + "..."


class _ModelListError(ValueError):
    """Why a list wasn't had, short enough for the host's one error line
    (it shows at most 240 bytes of a helper's stderr)."""

    def __init__(self, reason, url=""):
        self.reason, self.url = reason, url
        super().__init__(_clip_bytes(reason, 110) + (f"（{_clip_bytes(url, 80)}）" if url else ""))


def _url_origin(url):
    """(scheme, host, port) of a URL, the host lowercased and the port the
    scheme's default when none is written; None for a port that isn't one."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    return scheme, (parsed.hostname or "").lower(), port or {"https": 443, "http": 80}.get(scheme)


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a list's redirect on its own host and port only, and to plain
    HTTP only on this guest (as _validate_base_url): the key goes in headers,
    and a redirect elsewhere or to HTTP would carry it there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = _url_origin(req.full_url), _url_origin(newurl)
        if old is None or new is None or new[1:] != old[1:]:
            raise _ModelListError("重定向到其他主机，已停止", req.full_url)
        if new[0] != "https" and not (new[0] == "http" and new[1] in LOOPBACK_HOSTS):
            raise _ModelListError("重定向到非 HTTPS 地址，已停止", req.full_url)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _model_protocol(env_var, base_url, requested=""):
    """The list format: as the user chose; else what the gateway's address
    says (Anthropic-compatible gateways serve under .../anthropic, the paths
    magpie strips; Gemini's under /v1beta), a gateway being OpenAI-compatible
    otherwise; with no gateway, the vendor the key's variable names."""
    if requested in MODEL_PROTOCOLS:
        return requested
    if base_url:
        parsed = urlparse(base_url)
        host, path = (parsed.hostname or "").lower(), parsed.path.rstrip("/").lower()
        if path.endswith("/openai"):
            # an OpenAI-compatible endpoint, Google's .../v1beta/openai included
            return "openai"
        if host == "api.anthropic.com" or host.endswith(".anthropic.com") or path.endswith("/anthropic") or "/anthropic/" in path + "/":
            return "anthropic"
        if host == "generativelanguage.googleapis.com" or path.endswith("/v1beta"):
            return "gemini"
        return "openai"
    return MODEL_PROTOCOL_BY_ENV.get(env_var, "openai")


def _model_base(protocol, env_var, base_url):
    base = (base_url or "").strip().rstrip("/")
    if base:
        return base
    base = MODEL_BASE_BY_ENV.get(env_var, "")
    if not base:
        raise _ModelListError("这个密钥没有默认的模型列表地址，请先填写 Base URL")
    if protocol != _model_protocol(env_var, base):
        return {"anthropic": "https://api.anthropic.com",
                "gemini": "https://generativelanguage.googleapis.com/v1beta"}.get(protocol, base)
    return base


def _base_versioned(base):
    rest = base.split("://", 1)[-1]
    path = rest.split("/", 1)[1] if "/" in rest else ""
    path = re.split(r"[?#]", path, maxsplit=1)[0]
    return any(len(seg) >= 2 and seg[0] in "vV" and seg[1].isdigit() for seg in path.split("/"))


def _model_list_urls(base, anthropic):
    """magpie's listURLs: base/models, and around a base with no version in
    its path (or any Anthropic base) the /v1 that may have been left out.
    The suffixes come off the path only, and every URL is on the base's own
    scheme, host and port: the key goes to no other."""
    parsed = urlparse(base)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = base[len(origin):] if base.startswith(origin) else ""
    urls = []

    def add(url):
        if url not in urls and _url_origin(url) == _url_origin(base):
            urls.append(url)

    add(base + "/models")
    if anthropic or not _base_versioned(base):
        add(base + "/v1/models")
        root = path
        for suffix in MODEL_ROOT_SUFFIXES:
            if root.endswith(suffix):
                root = root[: -len(suffix)]
        add(origin + root + "/v1/models")
        add(origin + root + "/models")
        if path.endswith("/openai") and not _base_versioned(base):
            add(origin + path[: -len("/openai")] + "/api/v1/models")
    return urls


def _model_list_reason(error):
    """Why a request got no answer, worded for the accounts page. The guest
    cannot tell a closed egress gate from a dead address: both fail fast
    (the gate answers name lookups with SERVFAIL and connections with a
    reset), so the words say either."""
    reason = getattr(error, "reason", None) or error
    if isinstance(reason, socket.gaierror):
        return "无法解析主机名：外网可能未放行，或地址有误"
    if isinstance(reason, (ConnectionRefusedError, ConnectionResetError)):
        return "连接被拒绝：外网可能未放行，或服务未在该端口监听"
    if isinstance(reason, TimeoutError):
        return "连接超时"
    return str(reason)


def _model_list_get(url, headers, deadline, counter):
    left = deadline - time.monotonic()
    if left <= 0:
        raise _ModelListError("获取模型列表超时", url)
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_SameHostRedirects)
    counter["url"] = url
    status = 0
    try:
        with opener.open(request, timeout=min(MODEL_LIST_TIMEOUT, left)) as response:
            status = response.status
            body = response.read(MODEL_LIST_MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        status = error.code
        try:
            body = error.read(65536)
        except (OSError, http.client.HTTPException):
            body = b""
    except _ModelListError:
        raise
    except http.client.HTTPException:
        # something that isn't HTTP on that port, or an answer cut short
        raise _ModelListError("返回的不是有效的 HTTP 响应", url) from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise _ModelListError(_model_list_reason(error), url) from None
    counter["bytes"] += len(body)
    if len(body) > MODEL_LIST_MAX_BYTES:
        raise _ModelListError("模型列表超过 8 MiB", url)
    if status != 200:
        message = ""
        try:
            data = json.loads(body.decode("utf-8", "replace"))
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict):
                message = str(error.get("message") or "")
            elif isinstance(error, str):
                message = error
            elif isinstance(data, dict):
                message = str(data.get("message") or "")
        except (ValueError, AttributeError):
            pass
        message = " ".join(message.split())
        raise _ModelListError(f"HTTP {status}" + (f" {message}" if message else ""), url)
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError:
        raise _ModelListError("返回的不是模型列表", url) from None


def _positive_int(*values):
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value > 0:
            return min(int(value), MODEL_FACT_MAX)
        if isinstance(value, str) and value.strip().isdigit():
            return min(int(value.strip()), MODEL_FACT_MAX)
    return 0


def _row_field(row, *keys):
    value = row
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _string_list(value):
    return [str(item).lower() for item in value] if isinstance(value, list) else None


def _chat_model(model_id, row):
    kind = str(row.get("kind") or "").lower()
    kind_type = str(row.get("type") or "").lower()
    if kind in ("image", "video", "decision") or kind_type in MODEL_NOT_CHAT_TYPES:
        return False
    outputs = (_string_list(_row_field(row, "modalities", "output"))
               or _string_list(_row_field(row, "modalities", "output_modalities"))
               or _string_list(_row_field(row, "architecture", "output_modalities")))
    if outputs and "text" not in outputs:
        return False
    lowered = model_id.lower()
    bare = lowered.rsplit("/", 1)[-1]
    if bare.startswith(("bge-", "voyage-", "tts-")):
        return False
    return not any(word in lowered for word in MODEL_NOT_CHAT_WORDS)


def _model_row(model_id, row):
    """One chat model as the vendor's list says it, nothing filled in.
    magpie reads context_length, max_output_tokens, supported_reasoning_levels
    and modalities.input; the other fields are Super Cage's additions for
    lists that say the same thing under another name (OpenRouter's
    top_provider and architecture, Anthropic's max_input_tokens)."""
    name = row.get("display_name") or row.get("label") or ""
    if not name:
        listed = row.get("name")
        if isinstance(listed, str) and ": " not in listed:
            name = listed
    context = _positive_int(row.get("context_length"), row.get("context_window"), row.get("max_context_length"),
                            row.get("max_input_tokens"), _row_field(row, "top_provider", "context_length"))
    output = _positive_int(row.get("max_output_tokens"), row.get("max_completion_tokens"), row.get("max_tokens"),
                           _row_field(row, "top_provider", "max_completion_tokens"))
    inputs = (_string_list(_row_field(row, "modalities", "input"))
              or _string_list(_row_field(row, "modalities", "input_modalities"))
              or _string_list(_row_field(row, "architecture", "input_modalities"))
              or _string_list(row.get("input_modalities")))
    images = None if inputs is None else "image" in inputs
    capabilities = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
    if images is None and isinstance(capabilities.get("vision"), bool):
        images = capabilities["vision"]
    reasoning = None
    levels = row.get("supported_reasoning_levels")
    if isinstance(levels, list) and levels:
        reasoning = True
    elif isinstance(row.get("reasoning"), bool):
        reasoning = row["reasoning"]
    elif isinstance(row.get("thinking"), bool):
        reasoning = row["thinking"]
    elif isinstance(capabilities.get("reasoning"), bool) or isinstance(capabilities.get("thinking"), bool):
        reasoning = bool(capabilities.get("reasoning") or capabilities.get("thinking"))
    elif isinstance(row.get("supported_parameters"), list):
        reasoning = "reasoning" in row["supported_parameters"] or "include_reasoning" in row["supported_parameters"]
    return {"id": model_id, "name": _model_name(name) or model_id, "context": context, "output": output,
            "reasoning": reasoning, "images": images}


def _listed_model_id(raw):
    """A list row's model id, or "" for one the picker could not save
    (_model_text_ok): such rows are left out of the list."""
    model_id = str(raw or "").strip()
    return model_id if model_id and _model_text_ok(model_id) else ""


def _model_name(raw):
    """A vendor's display name as a model's name: one line with no control
    characters, at most 128 bytes, cut at a character."""
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Cs") else ch for ch in str(raw or ""))
    return " ".join(text.split()).encode("utf-8")[:128].decode("utf-8", "ignore").strip()


def _openai_list_rows(data):
    if isinstance(data, list):
        return data, False, ""
    if not isinstance(data, dict):
        return None, False, ""
    rows = data.get("data")
    if not isinstance(rows, list) or not rows:
        rows = data.get("models") if isinstance(data.get("models"), list) else rows
    if not isinstance(rows, list):
        return None, False, ""
    return rows, data.get("has_more") is True, str(data.get("last_id") or "")


def _fetch_openai_list(url, headers, deadline, counter):
    """One list asked to its end: has_more pages followed with after_id and
    limit, as magpie's Paged does. Half a list is no answer."""
    rows, after, pages = [], "", 0
    while True:
        at = url
        if after:
            joiner = "&" if "?" in url else "?"
            at = f"{url}{joiner}after_id={urllib.parse.quote(after, safe='')}&limit={MODEL_LIST_PAGE_LIMIT}"
        page_rows, more, last = _openai_list_rows(_model_list_get(at, headers, deadline, counter))
        if page_rows is None:
            raise _ModelListError("返回的不是模型列表", url)
        rows.extend(page_rows)
        pages += 1
        if not more:
            return rows
        if not last or last == after:
            raise _ModelListError("列表说还有下一页，却没给出 last_id", url)
        if pages >= MODEL_LIST_PAGES:
            raise _ModelListError(f"翻了 {MODEL_LIST_PAGES} 页仍未结束", url)
        after = last


def _fetch_gemini_list(base, key, deadline, counter):
    url = base + "/models"
    headers = {"Accept": "application/json", "User-Agent": "super-cage", "x-goog-api-key": key}
    rows, token = [], ""
    for _ in range(MODEL_LIST_PAGES):
        at = f"{url}?pageSize={MODEL_LIST_PAGE_LIMIT}"
        if token:
            at += "&pageToken=" + urllib.parse.quote(token, safe="")
        data = _model_list_get(at, headers, deadline, counter)
        if not isinstance(data, dict) or not isinstance(data.get("models", []), list):
            raise _ModelListError("返回的不是模型列表", url)
        for row in data.get("models", []):
            if not isinstance(row, dict):
                continue
            model_id = _listed_model_id(str(row.get("name") or "").removeprefix("models/"))
            methods = row.get("supportedGenerationMethods")
            if not model_id or (isinstance(methods, list) and methods and "generateContent" not in methods):
                continue
            entry = _model_row(model_id, {"display_name": row.get("displayName"), "thinking": row.get("thinking")})
            entry["context"] = _positive_int(row.get("inputTokenLimit"))
            entry["output"] = _positive_int(row.get("outputTokenLimit"))
            rows.append(entry)
        token = str(data.get("nextPageToken") or "")
        if not token:
            return url, rows
    raise _ModelListError(f"翻了 {MODEL_LIST_PAGES} 页仍未结束", url)


def fetch_model_rows(protocol, base, key):
    """Ask the vendor for its models. Returns (list_url, rows, bytes).

    The requests run on a worker held to MODEL_LIST_DEADLINE: a request's
    own timeout leaves out the name lookup, which a slow resolver can hold
    past the workbench's limit, and the workbench would then say only that
    the helper did not answer."""
    counter = {"bytes": 0, "url": ""}
    box = {}

    def work():
        try:
            box["value"] = _fetch_model_rows(protocol, base, key, counter)
        except BaseException as error:  # handed to the caller as it is
            box["error"] = error

    worker = threading.Thread(target=work, name="model-list", daemon=True)
    worker.start()
    worker.join(MODEL_LIST_DEADLINE + 0.5)
    if worker.is_alive():
        raise _ModelListError(f"获取模型列表超时（{int(MODEL_LIST_DEADLINE)} 秒）", counter.get("url") or base)
    if "error" in box:
        raise box["error"]
    return box["value"]


def _fetch_model_rows(protocol, base, key, counter):
    deadline = time.monotonic() + MODEL_LIST_DEADLINE
    if protocol == "gemini":
        url, rows = _fetch_gemini_list(base, key, deadline, counter)
        if not rows:
            raise _ModelListError("没有可对话的模型", url)
        return url, rows[:MODEL_LIST_MAX_ROWS], counter["bytes"]
    anthropic = protocol == "anthropic"
    headers = {"Accept": "application/json", "User-Agent": "super-cage", "Authorization": f"Bearer {key}", "x-api-key": key}
    if anthropic:
        headers["anthropic-version"] = "2023-06-01"
    errors = []
    for url in _model_list_urls(base, anthropic):
        try:
            listed = _fetch_openai_list(url, headers, deadline, counter)
        except _ModelListError as error:
            errors.append(error)
            if time.monotonic() >= deadline:
                break
            continue
        rows, seen = [], set()
        for row in listed:
            if not isinstance(row, dict):
                continue
            model_id = _listed_model_id(row.get("id") or row.get("name"))
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            if _chat_model(model_id, row):
                rows.append(_model_row(model_id, row))
        if rows:
            return url, rows[:MODEL_LIST_MAX_ROWS], counter["bytes"]
        errors.append(_ModelListError("没有可对话的模型", url))
    # the telling one of the URLs tried: a refused key, else any answer but 404
    best = (next((e for e in errors if e.reason.startswith(("HTTP 401", "HTTP 403"))), None)
            or next((e for e in errors if not e.reason.startswith("HTTP 404")), None) or errors[0])
    raise _ModelListError("无法获取模型列表：" + best.reason, best.url)


def _models_cache_key(protocol, base, key):
    return hashlib.sha256(f"{protocol}\n{base}\n{key}".encode("utf-8")).hexdigest()[:32]


def list_models(payload):
    spec = payload["spec"]
    account_id = payload.get("account_id") or ""
    # "auto" (or "") infers the format from the address; left out, a saved
    # account's own choice stands
    requested = payload.get("protocol")
    # the workbench knows the egress gate is closed: nothing is asked
    offline = bool(payload.get("network_paused"))
    picks, default_model, cache_path, cred = [], "", None, None
    if account_id:
        if account_id == "default":
            raise ValueError("只有 API Key 账号可以获取模型列表")
        base_dir = profile_root(spec["id"], account_id)
        cred = read_json(base_dir / "credentials.json")
        if not isinstance(cred, dict) or not cred.get("api_key"):
            raise ValueError("未找到已保存的 API Key 凭据")
        key, env_var, base_url = str(cred["api_key"]), str(cred.get("env_var") or ""), str(cred.get("base_url") or "")
        if requested is None:
            requested = str(cred.get("protocol") or "")
        picks = [m for m in cred.get("models") or [] if isinstance(m, dict) and m.get("id")]
        default_model = str(cred.get("model") or "")
        cache_path = base_dir / MODELS_CACHE_NAME
    else:
        key = str(payload.get("api_key") or "").strip()
        if not key or len(key) > 4096 or any(ch in key for ch in ("\x00", "\r", "\n")):
            raise ValueError("API Key 格式无效")
        env_var = str(payload.get("env_var") or "").strip()
        if not env_var:
            candidates = (spec.get("auth") or {}).get("api_key_env_vars") or []
            env_var = candidates[0] if candidates else ""
        base_url = _validate_base_url(payload.get("base_url"))
    requested = str(requested or "")
    protocol = _model_protocol(env_var, base_url, requested)
    try:
        base = _model_base(protocol, env_var, base_url)
    except _ModelListError as error:
        if cache_path is None:
            raise
        return _saved_picks_without_list(picks, default_model, protocol, error)
    _validate_base_url(base)
    offline = offline and (urlparse(base).hostname or "") not in LOOPBACK_HOSTS
    fingerprint = _models_cache_key(protocol, base, key)

    def reply(record, cached, **extra):
        out = {**{k: record.get(k) for k in ("rows", "list_url", "fetched_at", "fetch_ms", "bytes")},
               "protocol": protocol, "cached": cached, "picks": picks, "model": default_model, **extra}
        effective = _effective_model_base(protocol, base_url, base, str(record.get("list_url") or ""))
        if effective:
            out["base_url"] = effective
        return out

    if cache_path is not None and (offline or not payload.get("refresh")):
        cached = read_json(cache_path)
        if isinstance(cached, dict) and cached.get("key") == fingerprint and isinstance(cached.get("rows"), list):
            return reply(cached, True, **({"error": "外网未放行，列表未刷新"} if offline and payload.get("refresh") else {}))
    if offline:
        error = _ModelListError("外网未放行，无法获取模型列表")
        if cache_path is None:
            raise error
        return _saved_picks_without_list(picks, default_model, protocol, error)
    started = time.monotonic()
    try:
        list_url, rows, size = fetch_model_rows(protocol, base, key)
    except _ModelListError as error:
        if cache_path is None:
            raise
        # a gateway with no list of its own: the models picked by hand stay
        return _saved_picks_without_list(picks, default_model, protocol, error)
    record = {"key": fingerprint, "rows": rows, "list_url": list_url, "fetched_at": int(time.time()),
              "fetch_ms": int((time.monotonic() - started) * 1000), "bytes": size}
    if cache_path is not None and cache_path.parent.is_dir():
        with _profile_lock(cache_path.parent):
            # an account removed meanwhile keeps no cache
            if (cache_path.parent / "credentials.json").is_file():
                atomic_write_json(cache_path, record, mode=0o600)
    return reply(record, False)


def _effective_model_base(protocol, base_url, base, list_url):
    """The base an OpenAI-compatible CLI should call: a typed base with no
    version in its path whose list answered only at base/v1/models is that
    base with /v1 (the CLIs add /chat/completions to it as written)."""
    if protocol == "openai" and base_url and not _base_versioned(base) and list_url == base + "/v1/models":
        return base + "/v1"
    return ""


def _saved_picks_without_list(picks, default_model, protocol, error):
    return {"rows": [], "list_url": "", "fetched_at": 0, "fetch_ms": 0, "bytes": 0, "protocol": protocol,
            "cached": False, "picks": picks, "model": default_model, "error": str(error)}


def _model_picks(raw):
    """The models a user picked, as the host sends them: bounded, one each."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MODEL_PICKS_MAX:
        raise ValueError(f"最多选择 {MODEL_PICKS_MAX} 个模型")
    picks, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("模型选择格式无效")
        model_id = _validate_model(item.get("id"))
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        name = " ".join(str(item.get("name") or "").split())[:128] or model_id

        def size(field):
            value = item.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MODEL_FACT_MAX:
                return 0
            return value

        picks.append({"id": model_id, "name": name, "context_window": size("context_window"),
                      "max_tokens": size("max_tokens"), "reasoning": item.get("reasoning") is True,
                      "images": item.get("images") is True})
    return picks


def _jsonc_loads(text):
    """JSON the way the CLIs read their own configs: a leading BOM, // and
    /* */ comments outside strings and trailing commas are let through. pi
    1.7.0 strips the BOM of both its files and the // comments and trailing
    commas of models.json (model-config.js, utils/json.js stripJsonComments);
    OpenCode reads opencode.json as JSONC."""
    text = text.lstrip("\ufeff")
    out, i, n = [], 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise ValueError("unterminated comment")
            out.append(" ")
            i = j + 2
        else:
            out.append(ch)
            i += 1
    bare = re.sub(r'"(?:\\.|[^"\\])*"|,(\s*[}\]])', lambda m: m.group(1) if m.group(1) is not None else m.group(0),
                  "".join(out))
    return json.loads(bare)


def _read_config_object(path, label):
    """A CLI's JSON config as a dict: {} when missing; never one written over
    when it doesn't parse."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise ValueError(f"无法读取 {label}：{error.strerror or error}") from None
    if not text.strip():
        return {}
    try:
        value = _jsonc_loads(text)
    except ValueError:
        raise ValueError(f"{label} 不是有效的 JSON，未覆盖：{path}") from None
    if not isinstance(value, dict):
        raise ValueError(f"{label} 格式不是对象，未覆盖：{path}")
    return value


def _json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _json_same(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# pi's thinking levels (cli/args.js VALID_THINKING_LEVELS): an enabledModels
# pattern may end in :level.
PI_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def _pi_scope_names(pattern, ref):
    """Whether a pi enabledModels pattern names ref, as written or with a
    thinking level after it (pi's splitThinkingSuffix: the last colon, when
    what follows is a level; model ids such as qwen3:32b keep theirs)."""
    pattern = pattern.strip().lower()
    head, sep, level = pattern.rpartition(":")
    return pattern == ref.lower() or bool(sep) and level in PI_THINKING_LEVELS and head == ref.lower()


def _picked_default(cred, picks):
    model = str(cred.get("model") or "")
    ids = [m["id"] for m in picks]
    return model if model in ids else (ids[0] if ids else "")


def _pi_model_files(dirs, cred, protocol, base, env_var):
    """pi's models.json (providers.cage, magpie's piModelOn fields) and
    settings.json (defaultProvider/defaultModel; enabledModels only extended
    when the user keeps such a list)."""
    picks = cred.get("models") or []
    models_path, settings_path = dirs["config"] / "models.json", dirs["config"] / "settings.json"
    doc = _read_config_object(models_path, "pi 的 models.json")
    settings = _read_config_object(settings_path, "pi 的 settings.json")
    doc_was, settings_was = _json_same(doc), _json_same(settings)
    providers = doc.get("providers")
    if providers is None:
        providers = {}
    if not isinstance(providers, dict):
        raise ValueError(f"pi 的 models.json 中 providers 格式无效，未覆盖：{models_path}")
    default = _picked_default(cred, picks)
    if picks:
        if protocol == "anthropic":
            api, url = "anthropic-messages", re.sub(r"/v1$", "", base)
        elif protocol == "gemini":
            api, url = "google-generative-ai", base
        elif (urlparse(base).hostname or "") == "api.openai.com":
            api, url = "openai-responses", base
        else:
            api, url = "openai-completions", base
        entries = []
        for m in picks:
            entry = {"id": m["id"], "name": m["name"], "reasoning": m["reasoning"]}
            if m["images"]:
                entry["input"] = ["text", "image"]
            if m["context_window"] > 0:
                entry["contextWindow"] = m["context_window"]
            if m["max_tokens"] > 0:
                entry["maxTokens"] = min(m["max_tokens"], m["context_window"]) if m["context_window"] > 0 else m["max_tokens"]
            entries.append(entry)
        providers[NATIVE_PROVIDER_ID] = {"name": NATIVE_PROVIDER_NAME, "baseUrl": url, "api": api,
                                         "apiKey": "$" + env_var, "models": entries}
        settings["defaultProvider"] = NATIVE_PROVIDER_ID
        settings["defaultModel"] = default
        scope = settings.get("enabledModels")
        ref = f"{NATIVE_PROVIDER_ID}/{default}"
        if isinstance(scope, list) and scope and all(isinstance(p, str) for p in scope):
            if not any(_pi_scope_names(p, ref) for p in scope):
                settings["enabledModels"] = scope + [ref]
    else:
        providers.pop(NATIVE_PROVIDER_ID, None)
        if settings.get("defaultProvider") == NATIVE_PROVIDER_ID:
            settings.pop("defaultProvider", None)
            settings.pop("defaultModel", None)
        scope = settings.get("enabledModels")
        if isinstance(scope, list):
            kept = [p for p in scope if not (isinstance(p, str) and p.lower().startswith(NATIVE_PROVIDER_ID + "/"))]
            if not kept:
                settings.pop("enabledModels", None)
            elif len(kept) != len(scope):
                settings["enabledModels"] = kept
    if providers:
        doc["providers"] = providers
    else:
        doc.pop("providers", None)
    # a file whose content stays the same is not rewritten: its comments,
    # layout and mode stay as the user left them
    files = []
    if _json_same(doc) != doc_was:
        files.append((models_path, _json_text(doc) if doc else None))
    if _json_same(settings) != settings_was:
        files.append((settings_path, _json_text(settings) if settings else None))
    return files


def _toml_first_table(lines):
    """The index of the line that opens a TOML document's first table: the
    first line starting with [ whose lines before it parse on their own, so
    a [ line inside a multi-line array or string is not taken for one.
    Without tomllib, the first line starting with [."""
    for index, line in enumerate(lines):
        if not line.strip().startswith("["):
            continue
        if tomllib is None:
            return index
        try:
            tomllib.loads("".join(lines[:index]))
        except tomllib.TOMLDecodeError:
            continue
        return index
    return len(lines)


def _toml_top_set(text, values):
    """Set (or, for None, take out) top-level single-line keys of a TOML
    document, before its first table; the rest is left as written."""
    lines = text.splitlines(keepends=True)
    first_table = _toml_first_table(lines)
    head = [line for line in lines[:first_table]
            if not any(re.match(rf"^\s*{re.escape(k)}\s*=", line) for k in values)]
    if head and not head[-1].endswith("\n"):
        head[-1] += "\n"
    while head and not head[-1].strip():
        head.pop()
    added = [f"{k} = {v}\n" for k, v in values.items() if v is not None]
    rest = lines[first_table:]
    out = head + added
    if rest:
        out += ["\n"] if out else []
        out += rest
    return "".join(out)


def _toml_top_string(text, key):
    if tomllib is not None:
        try:
            value = tomllib.loads(text).get(key)
        except tomllib.TOMLDecodeError:
            return None
        return value if isinstance(value, str) else None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            return None
        match = re.match(rf'^{re.escape(key)}\s*=\s*"((?:[^"\\]|\\.)*)"\s*(?:#.*)?$', stripped)
        if match:
            try:
                return json.loads(f'"{match.group(1)}"')
            except ValueError:
                return match.group(1)
    return None


def _codex_model_files(dirs, cred, protocol, base, env_var):
    """Codex's config.toml: the default model and its window. 0.172 reads
    model_context_window (an i64); model_max_output_tokens is not a key of
    its; base URL and key stay in the environment as before."""
    picks = cred.get("models") or []
    path = dirs["config"] / "config.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    default = _picked_default(cred, picks)
    window = next((m["context_window"] for m in picks if m["id"] == default), 0)
    if picks:
        values = {"model": json.dumps(default, ensure_ascii=False),
                  "model_context_window": str(window) if window > 0 else None}
    else:
        # only what Super Cage wrote goes: a model the user set by hand stays
        previous = str(cred.get("native_default") or "")
        if not previous:
            return []
        values = {"model_context_window": None}
        if _toml_top_string(text, "model") == previous:
            values["model"] = None
    updated = _toml_top_set(text, values)
    if updated == text:
        return []
    _check_toml_top_set(path, text, updated, values)
    return [(path, updated)]


def _check_toml_top_set(path, before, after, values):
    """Refuse a config.toml that did not come out as meant: each key set to
    its value or gone, everything else as it was. The file then stays as it
    is. Without tomllib only a file that held nothing is written."""
    if tomllib is None:
        if before.strip():
            raise ValueError(f"环境中的 Python 无法核对 Codex 的 config.toml，未覆盖：{path}")
        return
    try:
        old = tomllib.loads(before)
    except tomllib.TOMLDecodeError:
        raise ValueError(f"Codex 的 config.toml 不是有效的 TOML，未覆盖：{path}") from None
    try:
        new = tomllib.loads(after)
    except tomllib.TOMLDecodeError:
        new = None
    meant = new is not None and all(new.get(key) == (None if raw is None else tomllib.loads(f"v = {raw}")["v"])
                                    for key, raw in values.items())
    rest = lambda doc: {k: v for k, v in doc.items() if k not in values}
    if not meant or rest(new) != rest(old):
        raise ValueError(f"无法在 Codex 的 config.toml 顶层写入默认模型，未覆盖：{path}")


def _opencode_model_files(dirs, cred, protocol, base, env_var):
    """OpenCode's opencode.json in OPENCODE_CONFIG_DIR: provider.cage and the
    model, with limit/modalities/reasoning as magpie writes them."""
    picks = cred.get("models") or []
    path = dirs["config"] / "opencode.json"
    doc = _read_config_object(path, "OpenCode 的 opencode.json")
    doc_was = _json_same(doc)
    providers = doc.get("provider")
    if providers is None:
        providers = {}
    if not isinstance(providers, dict):
        raise ValueError(f"OpenCode 的 opencode.json 中 provider 格式无效，未覆盖：{path}")
    default = _picked_default(cred, picks)
    if picks:
        npm = {"anthropic": "@ai-sdk/anthropic", "gemini": "@ai-sdk/google"}.get(protocol, "@ai-sdk/openai-compatible")
        url = base + "/v1" if protocol == "anthropic" and not base.endswith("/v1") else base
        models = {}
        for m in picks:
            entry = {"name": m["name"]}
            if m["images"]:
                entry["modalities"] = {"input": ["text", "image"], "output": ["text"]}
            if m["context_window"] > 0:
                entry["limit"] = {"context": m["context_window"], "output": min(m["max_tokens"], m["context_window"])}
            if m["reasoning"]:
                entry["reasoning"] = True
            models[m["id"]] = entry
        providers[NATIVE_PROVIDER_ID] = {"npm": npm, "name": NATIVE_PROVIDER_NAME,
                                         "options": {"baseURL": url, "apiKey": "{env:" + env_var + "}"}, "models": models}
        doc["model"] = f"{NATIVE_PROVIDER_ID}/{default}"
    else:
        providers.pop(NATIVE_PROVIDER_ID, None)
        if str(doc.get("model") or "").startswith(NATIVE_PROVIDER_ID + "/"):
            doc.pop("model", None)
    if providers:
        doc["provider"] = providers
    else:
        doc.pop("provider", None)
    if _json_same(doc) == doc_was:
        return []
    return [(path, _json_text(doc) if doc else None)]


NATIVE_MODEL_WRITERS = {"pi": _pi_model_files, "codex": _codex_model_files, "opencode": _opencode_model_files}


def native_model_files(spec, account_id, cred):
    """The files an API key account's CLI reads its models from, as they
    should be: [(path, text or None to remove)]. Nothing for a CLI whose
    model only travels in its environment variable."""
    writer = NATIVE_MODEL_WRITERS.get(spec.get("id"))
    if writer is None or account_id == "default" or not isinstance(cred, dict):
        return []
    env_var = str(cred.get("env_var") or "")
    if not is_safe_env_name(env_var):
        return []
    picks = cred.get("models") or []
    protocol = _model_protocol(env_var, str(cred.get("base_url") or ""), str(cred.get("protocol") or ""))
    try:
        base = _model_base(protocol, env_var, str(cred.get("base_url") or ""))
    except _ModelListError:
        if picks:
            raise ValueError("请先填写 Base URL，再选择模型") from None
        base = ""
    dirs = resolve_dirs(spec, profile_root(spec["id"], account_id))
    return writer(dirs, cred, protocol, base, env_var)


def _commit_model_files(files):
    """Write each file whole (0600), or remove it for None. A symlink stays
    one: the file it points at is written, keeping its mode, and holds {}
    where the document empties out."""
    written = []
    for path, text in files:
        target, mode = path, 0o600
        if path.is_symlink():
            target = Path(os.path.realpath(path))
            try:
                mode = stat.S_IMODE(target.stat().st_mode)
            except OSError:
                pass
            if text is None:
                text = "{}\n"
        if text is None:
            try:
                path.unlink()
                written.append(str(path))
            except FileNotFoundError:
                pass
            continue
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_text(target, text, mode=mode)
        written.append(str(path))
    return written


def _api_key_snapshot(cred, fingerprint=None):
    picks = cred.get("models") or []
    return {
        "logged_in": True,
        "auth_mode": "api_key",
        "provider": str(cred.get("provider") or ""),
        "base_url": str(cred.get("base_url") or ""),
        "model": str(cred.get("model") or ""),
        "key_hint": str(cred.get("key_hint") or ""),
        "key_fingerprint": fingerprint if fingerprint is not None else str(cred.get("key_fingerprint") or ""),
        "env_var": str(cred.get("env_var") or ""),
        "protocol": str(cred.get("protocol") or ""),
        "model_count": len(picks) if isinstance(picks, list) else 0,
    }


def apply_models(payload):
    spec = payload["spec"]
    account_id = payload["account_id"]
    if account_id == "default":
        raise ValueError("API key must use an isolated profile")
    picks = _model_picks(payload.get("models"))
    default = _validate_model(payload.get("model"))
    if picks and default not in [m["id"] for m in picks]:
        raise ValueError("默认模型必须是已选的模型之一")
    requested = payload.get("protocol")
    wanted_base = str(payload.get("base_url") or "").strip().rstrip("/")
    base = profile_root(spec["id"], account_id)
    with _profile_lock(base):
        cred_path = base / "credentials.json"
        cred = read_json(cred_path)
        if not isinstance(cred, dict) or not cred.get("api_key"):
            raise ValueError("未找到已保存的 API Key 凭据")
        updated = dict(cred)
        saved_base = str(cred.get("base_url") or "").rstrip("/")
        if wanted_base and wanted_base != saved_base:
            # the list answered under the typed base's /v1 (list-models
            # base_url): that is the base the CLI is given; nothing else
            # changes the gateway here
            if not saved_base or wanted_base != saved_base + "/v1":
                raise ValueError("选择模型时 Base URL 只能补上 /v1，其他修改请在账号设置中进行")
            _validate_base_url(wanted_base)
            updated["base_url"] = wanted_base
            updated["key_fingerprint"] = hashlib.sha256(
                f"{spec['id']}\n{cred.get('env_var') or ''}\n{wanted_base}\n{cred['api_key']}".encode("utf-8")).hexdigest()[:24]
        updated["models"] = picks
        had_picks = any(isinstance(m, dict) for m in cred.get("models") or [])
        # none picked where some were: the default goes with them; a default
        # typed by hand with no picks at all stays unless another is named
        if picks or had_picks or default:
            updated["model"] = default
        if requested in MODEL_PROTOCOLS:
            updated["protocol"] = requested
        elif requested is not None:
            updated.pop("protocol", None)  # 自动: infer it again
        files = native_model_files(spec, account_id, updated)
        updated["native_default"] = default if picks else ""
        updated["updated_at"] = int(time.time())
        atomic_write_json(cred_path, updated, mode=0o600)
        written = _commit_model_files(files)
        write_profile_env(spec, account_id)
    return {**_api_key_snapshot(updated), "written": written}


def sync_shared_resources(spec, base, dirs):
    """Safely share non-secret instructions/skills across an agent's accounts."""
    iso = spec.get("isolation") or {}
    resources = iso.get("shared_resources") or []
    if not resources or base.name == "default":
        return
    defaults = iso.get("default_config_paths") or []
    if not defaults:
        return
    common = Path(os.path.expanduser(defaults[0]))
    if iso.get("mode", "xdg") == "xdg":
        app_name = iso.get("config_subdir") or common.name
        if app_name and not app_name.startswith("/") and ".." not in Path(app_name).parts:
            config = dirs["config"] / app_name
        else:
            config = dirs["config"]
    else:
        config = dirs["config"]
    if config.resolve() == common.resolve():
        return
    common.mkdir(parents=True, exist_ok=True, mode=0o700)
    config.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_dir = SHARED_ROOT / spec["id"]
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (lock_dir / "resources.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for rel in resources:
            if rel.startswith("/") or ".." in Path(rel).parts or Path(rel).name.lower() in FORBIDDEN_SHARED:
                continue
            shared = common / rel
            local = config / rel
            if not shared.exists():
                continue
            if local.is_symlink():
                if local.resolve() == shared.resolve():
                    continue
                # Preserve existing custom symlink rather than overwriting.
                continue
            if local.exists():
                # Never overwrite a conflicting user-authored instruction/skill.
                if local.is_file() and shared.is_file() and local.read_bytes() == shared.read_bytes():
                    backup = lock_dir / "backups" / base.name / rel
                    backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    if not backup.exists():
                        shutil.copy2(local, backup)
                    local.unlink()
                else:
                    continue
            local.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            local.symlink_to(shared, target_is_directory=shared.is_dir())


def isolation_env_exports(spec, account_id, dirs):
    """Return strictly non-secret isolation directory env vars for an account."""
    if account_id == "default":
        return {}
    iso = spec.get("isolation") or {}
    mode = iso.get("mode", "xdg")
    exports = {}
    if mode == "env_dir" and is_safe_env_name(iso.get("env_var", "")):
        exports[iso["env_var"]] = str(dirs["config"])
    elif mode == "env_home" and is_safe_env_name(iso.get("env_var", "")):
        exports[iso["env_var"]] = str(dirs["profile"])
    elif mode == "xdg":
        exports["XDG_CONFIG_HOME"] = str(dirs["config"])
        exports["XDG_DATA_HOME"] = str(dirs["data"])
        exports["XDG_STATE_HOME"] = str(dirs["state"])
    for k, template in (iso.get("extra_env") or {}).items():
        if is_safe_env_name(k) and isinstance(template, str) and not any(ch in template for ch in ("\x00", "\r", "\n")):
            exports[k] = (
                template.replace("{profile}", str(dirs["profile"]))
                .replace("{config}", str(dirs["config"]))
                .replace("{data}", str(dirs["data"]))
                .replace("{state}", str(dirs["state"]))
            )
    return exports


def write_profile_env(spec, account_id):
    """Write a 0600 POSIX shell profile.env for ultra-low-latency shim sourcing."""
    base = profile_root(spec["id"], account_id)
    dirs = resolve_dirs(spec, base)
    os.umask(0o077)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    if account_id != "default":
        for d in (dirs["config"], dirs["data"], dirs["state"]):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        if spec.get("id") == "codex":
            ensure_codex_file_credentials_store(dirs["config"])

    lines = ["# Generated by Cage agent-runtime (mode 0600)"]
    for k, v in isolation_env_exports(spec, account_id, dirs).items():
        q = _quoted_literal(v)
        if is_safe_env_name(k) and q is not None:
            lines.append(f"export {k}={q}")

    for k, v in ((spec.get("terminal") or {}).get("env_defaults") or {}).items():
        q = _quoted_literal(v)
        if is_safe_env_name(k) and q is not None:
            lines.append(f'if [ -z "${{{k}+x}}" ]; then export {k}={q}; fi')

    auth = spec.get("auth") or {}
    cred = read_json(base / "credentials.json") if account_id != "default" else None
    if isinstance(cred, dict) and cred.get("api_key"):
        env_var = cred.get("env_var", "")
        q_key = _quoted_literal(cred["api_key"])
        if is_safe_env_name(env_var) and q_key is not None:
            lines.append(f"export {env_var}={q_key}")
        base_url_var = auth.get("base_url_env_var") or ""
        if cred.get("base_url") and is_safe_env_name(base_url_var):
            q_url = _quoted_literal(cred["base_url"])
            if q_url is not None:
                lines.append(f"export {base_url_var}={q_url}")
        model_var = auth.get("model_env_var") or ""
        if cred.get("model") and is_safe_env_name(model_var):
            q_model = _quoted_literal(cred["model"])
            if q_model is not None:
                lines.append(f"export {model_var}={q_model}")
    elif account_id != "default":
        for var in auth.get("strip_env_on_oauth") or []:
            if is_safe_env_name(var):
                lines.append(f"unset {var}")

    env_path = base / "profile.env"
    atomic_write_text(env_path, "\n".join(lines) + "\n", mode=0o600)
    return env_path


def build_agent_env(spec, account_id, for_login=False):
    base = profile_root(spec["id"], account_id)
    dirs = resolve_dirs(spec, base)
    if account_id != "default":
        for d in (dirs["profile"], dirs["config"], dirs["data"], dirs["state"]):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        if spec.get("id") == "codex":
            ensure_codex_file_credentials_store(dirs["config"])

    env = os.environ.copy()
    env["PATH"] = enriched_path()
    auth = spec.get("auth") or {}

    for k, v in isolation_env_exports(spec, account_id, dirs).items():
        env[k] = v

    for k, v in ((spec.get("terminal") or {}).get("env_defaults") or {}).items():
        if is_safe_env_name(k):
            env.setdefault(k, str(v))

    cred = read_json(base / "credentials.json") if account_id != "default" else None
    if not for_login and isinstance(cred, dict) and cred.get("api_key"):
        env_var = cred.get("env_var", "")
        if is_safe_env_name(env_var):
            env[env_var] = cred["api_key"]
        base_url_var = auth.get("base_url_env_var") or ""
        if cred.get("base_url") and is_safe_env_name(base_url_var):
            env[base_url_var] = cred["base_url"]
        model_var = auth.get("model_env_var") or ""
        if cred.get("model") and is_safe_env_name(model_var):
            env[model_var] = cred["model"]
    elif account_id != "default":
        for var in auth.get("strip_env_on_oauth") or []:
            env.pop(var, None)

    return base, dirs, env


def _agent_account_env_var(agent_id):
    return "CAGE_CLI_ACCOUNT_" + re.sub(r"[^A-Z0-9]", "_", agent_id.upper())


def ensure_shim(spec):
    """Create an ultra-low-latency pure-POSIX-shell PATH shim (<0.5ms overhead)."""
    agent_id = spec["id"]
    if not CLI_ID_RE.match(agent_id):
        raise ValueError("invalid agent_id")
    shim_dir = SHIMS_ROOT / agent_id
    shim_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    spec_file = shim_dir / "spec.json"
    atomic_write_json(spec_file, spec, mode=0o600)
    runtime_path = str(Path(__file__).resolve())
    accounts_agent_dir = str(ACCOUNTS_ROOT / agent_id)
    shims_root_str = str(SHIMS_ROOT)
    per_agent_var = _agent_account_env_var(agent_id)

    iso = spec.get("isolation") or {}
    config_flag = iso.get("config_flag") or ""
    use_flag_dir = iso.get("mode") == "flag_dir" and bool(FLAG_RE.match(config_flag))

    search_prefixes = [
        "$HOME/.local/bin",
        "$HOME/.local/share/mise/shims",
        "$HOME/.cargo/bin",
        "$HOME/.cursor/bin",
        "$HOME/.opencode/bin",
        "$HOME/.amp/bin",
        "$HOME/.kimi/bin",
        "$HOME/.factory/bin",
        "$HOME/.npm-global/bin",
    ]
    if sys.platform == "darwin":
        search_prefixes.extend([
            "/usr/local/libexec/cage-cli/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ])
    search_expr = ":".join(search_prefixes) + ":${PATH:-/usr/bin:/bin}"

    for name in [spec["binary"], *(spec.get("fallback_binaries") or [])]:
        if not name or "/" in name or any(ch in name for ch in ("\x00", "\r", "\n")):
            continue
        shim = shim_dir / name
        q_py = shlex.quote(sys.executable)
        q_rt = shlex.quote(runtime_path)
        q_spec = shlex.quote(str(spec_file))
        q_accts = shlex.quote(accounts_agent_dir)
        q_shims = shlex.quote(shims_root_str)
        q_auto = shlex.quote(str(AUTO_SHIMS_DIR))
        q_orca_shims = shlex.quote(str(ORCA_SHIMS_DIR))
        q_name = shlex.quote(name)

        exec_lines = []
        if use_flag_dir:
            q_flag = shlex.quote(config_flag)
            exec_lines.append(
                'if [ "$_acct" != "default" ]; then\n'
                f'  exec "$_bin" {q_flag} "$_profile/config" "$@"\n'
                'fi\n'
            )
        exec_lines.append('exec "$_bin" "$@"\n')

        content = (
            "#!/bin/sh\n"
            f'_acct="${{{per_agent_var}:-${{CAGE_CLI_ACCOUNT_ID:-default}}}}"\n'
            'case "$_acct" in\n'
            '  default) ;;\n'
            '  *)\n'
            '    case "$_acct" in\n'
            '      *[!0-9a-f]*) _acct="" ;;\n'
            '      *) [ "${#_acct}" = 24 ] || _acct="" ;;\n'
            '    esac\n'
            '    ;;\n'
            'esac\n'
            '_env_file=""\n'
            'if [ -n "$_acct" ]; then\n'
            f'  _profile={q_accts}/"$_acct"\n'
            '  if [ -r "$_profile/profile.env" ]; then\n'
            '    _env_file="$_profile/profile.env"\n'
            '  fi\n'
            'fi\n'
            'if [ -z "$_env_file" ]; then\n'
            f'  exec {q_py} -I {q_rt} exec-shim {q_spec} "${{{per_agent_var}:-${{CAGE_CLI_ACCOUNT_ID:-default}}}}" "$@"\n'
            'fi\n'
            '_bin=""\n'
            f'_search="{search_expr}"\n'
            '_old_ifs="$IFS"\n'
            'IFS=:\n'
            'set -f\n'
            'for _d in $_search; do\n'
            '  [ -n "$_d" ] || continue\n'
            '  case "$_d" in\n'
            f'    {q_shims}|{q_shims}/*|{q_auto}|{q_orca_shims}|/usr/local/lib/cage-claude-bin|/usr/local/lib/cage-codex-bin) continue ;;\n'
            '  esac\n'
            f'  if [ -f "$_d"/{q_name} ] && [ -x "$_d"/{q_name} ]; then\n'
            f'    _bin="$_d"/{q_name}\n'
            '    break\n'
            '  fi\n'
            'done\n'
            'set +f\n'
            'IFS="$_old_ifs"\n'
            'if [ -z "$_bin" ]; then\n'
            f'  exec {q_py} -I {q_rt} exec-shim {q_spec} "$_acct" "$@"\n'
            'fi\n'
            '. "$_env_file"\n'
            + "".join(exec_lines)
        )
        if not shim.exists() or shim.read_text(encoding="utf-8", errors="ignore") != content:
            atomic_write_text(shim, content, mode=0o755)
    return shim_dir


def exec_agent(spec, account_id, extra_args, *, codex_subject="", require_api_key=False, before_exec=None, quiet=False):
    original_umask = os.umask(0o077)
    base = profile_root(spec["id"], account_id)
    with _profile_lock(base):
        if require_api_key and not read_api_key_meta(base):
            raise ValueError("Account API key is unavailable")
        base, dirs, env = build_agent_env(spec, account_id, for_login=False)
        sync_shared_resources(spec, base, dirs)
        write_profile_env(spec, account_id)
    binary = find_binary(spec, env["PATH"])
    if not binary:
        if not quiet:
            print(f"未找到 {spec['name']} ({spec['binary']})，请先在「设置 → Agent CLI」中安装。", file=sys.stderr)
        return 1
    if codex_subject:
        found = inspect_oauth_files(spec, dirs, include_quota=False)
        email = found.get("email", "").strip().lower()
        org = found.get("organization", "").strip()
        digest = hashlib.sha256(f"{email}\n{org}".encode()).hexdigest()
        if not email or digest != codex_subject or found.get("auth_mode") != "oauth":
            raise ValueError("Codex account identity changed")
        status = subprocess.run([binary, "login", "status"], env=env, timeout=10,
                                stdin=subprocess.DEVNULL, capture_output=True)
        if status.returncode != 0 or b"Logged in using ChatGPT" not in (status.stdout + status.stderr).splitlines():
            raise ValueError("Codex account login unavailable")
    args = [binary]
    iso = spec.get("isolation") or {}
    if account_id != "default" and iso.get("mode") == "flag_dir" and iso.get("config_flag"):
        args.extend([iso["config_flag"], str(dirs["config"])])
    args.extend(extra_args)
    os.umask(original_umask)
    if before_exec is not None:
        before_exec()
    os.execve(binary, args, env)


def run_login(payload):
    spec = payload["spec"]
    account_id = payload["account_id"]
    login_mode = payload.get("login_mode") or "oauth"
    if account_id == "default":
        raise ValueError("new logins require an isolated profile")
    original_umask = os.umask(0o077)
    base, _, env = build_agent_env(spec, account_id, for_login=True)
    binary = find_binary(spec, env["PATH"])
    if not binary:
        print(f"未找到 {spec['name']} ({spec['binary']})，请先在「设置 → Agent CLI」中安装。", file=sys.stderr)
        return 1
    auth = spec.get("auth") or {}
    allowed_hosts = ",".join(
        str(h).strip().lower()
        for h in (auth.get("oauth_domains") or [])
        if isinstance(h, str) and h.strip()
    )
    env["CAGE_CLAUDE_LOGIN"] = account_id
    env["CAGE_LOGIN_ALLOWED_HOSTS"] = allowed_hosts
    if os.path.isfile(OPEN_BIN):
        wrapper = base / "browser-open.sh"
        wrapper_content = (
            "#!/bin/sh\n"
            f"export CAGE_CLAUDE_LOGIN={shlex.quote(account_id)}\n"
            f"export CAGE_LOGIN_ALLOWED_HOSTS={shlex.quote(allowed_hosts)}\n"
            f'exec {shlex.quote(OPEN_BIN)} --login-id {shlex.quote(account_id)} "$@"\n'
        )
        atomic_write_text(wrapper, wrapper_content, mode=0o700)
        env["BROWSER"] = str(wrapper)
    provider = next((p for p in auth.get("provider_logins") or [] if isinstance(p, dict) and p.get("id") == login_mode), None)
    if provider is not None:
        # The CLI's own provider sign-in (pi auth login google-ai-plan): its
        # client, its loopback redirect and its credential file in this
        # account's directory. The browser opens through cage-open below.
        login_args = provider.get("args") or []
        if not isinstance(login_args, list) or not login_args or len(login_args) > 16 or not all(
                isinstance(a, str) and a and len(a) <= 128 and "\x00" not in a and "\n" not in a and "\r" not in a for a in login_args):
            raise ValueError("invalid provider login")
    elif login_mode == "device" and auth.get("device_login_args"):
        login_args = auth.get("device_login_args")
    else:
        login_args = auth.get("login_args") or []
    iso = spec.get("isolation") or {}
    cmd = [binary]
    if iso.get("mode") == "flag_dir" and iso.get("config_flag"):
        cmd.extend([iso["config_flag"], str(base / "config")])
    cmd.extend(login_args)

    def interrupted(_sig, _frame):
        raise KeyboardInterrupt()

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    os.umask(original_umask)
    try:
        guard = _auto_client_runtime()["launch_guard"](base, login=True) if os.name != "nt" else nullcontext()
        with guard:
            return subprocess.call(cmd, cwd=HOME, env=env)
    finally:
        if os.path.isfile(OPEN_BIN):
            subprocess.run([OPEN_BIN, "--login-id", account_id, "--finish-login"],
                           env=os.environ, timeout=8, check=False,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def prepare_session(payload):
    """Prepare isolated dirs, shared resources, profile.env, hashed stamp and pure-shell shim."""
    spec = payload["spec"]
    account_id = payload.get("account_id") or "default"
    raw_hash = payload.get("prep_hash")
    if raw_hash is not None and str(raw_hash).strip():
        prep_hash = str(raw_hash).strip()
        if not PREP_HASH_RE.match(prep_hash):
            raise ValueError("invalid prep_hash")
    else:
        prep_hash = _default_prep_hash(spec, account_id)
    base = profile_root(spec["id"], account_id)
    with _profile_lock(base):
        base, dirs, _ = build_agent_env(spec, account_id, for_login=False)
        sync_shared_resources(spec, base, dirs)
        write_profile_env(spec, account_id)
        shim_dir = ensure_shim(spec)
        stamp_path = base / f".prepared-{prep_hash}"
        atomic_write_text(stamp_path, f"{int(time.time())}\n", mode=0o600)
        for old in base.iterdir():
            if old.name == stamp_path.name:
                continue
            if (old.name == ".prepared" or old.name.startswith(".prepared-")) and (old.is_file() or old.is_symlink()):
                try:
                    old.unlink()
                except OSError:
                    pass
    return {
        "shim_dir": str(shim_dir),
        "account_id": account_id,
        "config_dir": str(dirs["config"]),
        "env_exports": isolation_env_exports(spec, account_id, dirs),
        "prepared_stamp": str(stamp_path),
        "prep_hash": prep_hash,
    }


# ---------------------------------------------------------------------------
# Universal CLI Auto-Scheduling Shims (shells, Herdr, SSH, T3 Code, Orca)
# ---------------------------------------------------------------------------

def _claude_account_helper():
    if sys.platform == "darwin" and Path("/usr/local/libexec/cage-cli/bin/cage-claude-account").is_file():
        return "/usr/local/libexec/cage-cli/bin/cage-claude-account"
    return "/usr/local/bin/cage-claude-account"


def _codex_account_helper():
    return "/usr/local/bin/cage-codex-account"


def _ensure_shell_shims_hook():
    """Idempotently add a zero-fork POSIX PATH guard to user shell rc files so
    universal auto-shims and Orca explicit override shims survive login-shell
    PATH resets (including Orca's `$SHELL -ilc 'env -0'`)."""
    block = (
        f"{SHELL_SHIMS_MARKER_START}\n"
        'if [ -d "$HOME/.local/share/cage/auto-shims" ]; then\n'
        '  case "$PATH" in\n'
        '    "$HOME/.local/share/cage/auto-shims"|"$HOME/.local/share/cage/auto-shims:"*) ;;\n'
        '    *) export PATH="$HOME/.local/share/cage/auto-shims:$PATH" ;;\n'
        '  esac\n'
        'fi\n'
        'if [ -n "${CAGE_ORCA_SHIM_DIR:-}" ] && [ -d "$CAGE_ORCA_SHIM_DIR" ]; then\n'
        '  export PATH="$CAGE_ORCA_SHIM_DIR:$PATH"\n'
        'fi\n'
        f"{SHELL_SHIMS_MARKER_END}\n"
    )
    # sshd's noninteractive Bash reads .bashrc but common distro versions
    # return immediately, so place PATH setup before that guard.
    targets = [HOME / ".bashrc", HOME / ".profile", HOME / ".zshenv", HOME / ".zprofile", HOME / ".zshrc"]
    targets.extend(rc for rc in (HOME / ".bash_profile", HOME / ".bash_login") if rc.is_file())
    has_zsh = bool(shutil.which("zsh"))
    for rc in targets:
        try:
            exists = rc.exists()
            if rc.is_symlink():
                continue
            if not exists and rc.name.startswith(".z") and not has_zsh:
                continue
            existing = rc.read_text(encoding="utf-8", errors="ignore") if exists else ""
            if SHELL_SHIMS_MARKER_START in existing and SHELL_SHIMS_MARKER_END in existing:
                start_idx = existing.index(SHELL_SHIMS_MARKER_START)
                end_idx = existing.index(SHELL_SHIMS_MARKER_END) + len(SHELL_SHIMS_MARKER_END)
                if end_idx < len(existing) and existing[end_idx] == "\n":
                    end_idx += 1
                existing_without_block = existing[:start_idx] + existing[end_idx:]
            else:
                existing_without_block = existing
            if rc.name == ".bashrc":
                updated = block + existing_without_block
            else:
                sep = "" if (not existing_without_block or existing_without_block.endswith("\n")) else "\n"
                updated = existing_without_block + sep + block
            if updated == existing:
                continue
            mode = (rc.stat().st_mode & 0o777) if exists else 0o644
            atomic_write_text(rc, updated, mode=mode)
        except OSError:
            continue


def _posix_strip_and_exec(binary_name):
    """Return a POSIX sh snippet that strips all Cage shim dirs from PATH and execs real binary."""
    q_shims = shlex.quote(str(SHIMS_ROOT))
    q_auto = shlex.quote(str(AUTO_SHIMS_DIR))
    q_orca = shlex.quote(str(ORCA_SHIMS_DIR))
    q_t3 = shlex.quote(str(T3CODE_ROOT / "shims"))
    q_name = shlex.quote(binary_name)
    search_prefixes = [
        "$HOME/.local/bin",
        "$HOME/.local/share/mise/shims",
        "$HOME/.cargo/bin",
        "$HOME/.cursor/bin",
        "$HOME/.opencode/bin",
        "$HOME/.amp/bin",
        "$HOME/.kimi/bin",
        "$HOME/.factory/bin",
        "$HOME/.npm-global/bin",
    ]
    if sys.platform == "darwin":
        search_prefixes.extend([
            "/usr/local/libexec/cage-cli/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ])
    search_expr = ":".join(search_prefixes) + ":${PATH:-/usr/bin:/bin}"
    return (
        '_clean_path=""\n'
        '_old_ifs="$IFS"\n'
        'IFS=:\n'
        'set -f\n'
        'for _d in ${PATH:-/usr/bin:/bin}; do\n'
        '  [ -n "$_d" ] || continue\n'
        '  case "$_d" in\n'
        f'    {q_shims}|{q_shims}/*|{q_auto}|{q_orca}|{q_t3}|/usr/local/lib/cage-claude-bin|/usr/local/lib/cage-codex-bin) continue ;;\n'
        '  esac\n'
        '  _clean_path="${_clean_path:+$_clean_path:}$_d"\n'
        'done\n'
        'export PATH="${_clean_path:-/usr/bin:/bin}"\n'
        '_bin=""\n'
        f'_search="{search_expr}"\n'
        'for _d in $_search; do\n'
        '  [ -n "$_d" ] || continue\n'
        '  case "$_d" in\n'
        f'    {q_shims}|{q_shims}/*|{q_auto}|{q_orca}|{q_t3}|/usr/local/lib/cage-claude-bin|/usr/local/lib/cage-codex-bin) continue ;;\n'
        '  esac\n'
        f'  if [ -f "$_d"/{q_name} ] && [ -x "$_d"/{q_name} ]; then\n'
        f'    _bin="$_d"/{q_name}\n'
        '    break\n'
        '  fi\n'
        'done\n'
        'set +f\n'
        'IFS="$_old_ifs"\n'
        'if [ -n "$_bin" ]; then\n'
        '  exec "$_bin" "$@"\n'
        'fi\n'
        f'echo "未找到 {binary_name} 命令。" >&2\n'
        'exit 127\n'
    )


def _write_claude_auto_shim():
    helper = _claude_account_helper()
    q_helper = shlex.quote(helper)
    content = (
        "#!/bin/sh\n"
        f'if [ "${{CAGE_CLAUDE_ACCOUNT_ID:-}}" = "default" ] || [ "${{CAGE_ACCOUNT_SCHEDULING:-}}" = "off" ] || [ "${{CAGE_ACCOUNT_SCHEDULING:-}}" = "0" ]; then\n'
        + _posix_strip_and_exec("claude")
        + 'fi\n'
        f'if [ -n "${{CAGE_CLAUDE_ACCOUNT_ID:-}}" ] && [ "$CAGE_CLAUDE_ACCOUNT_ID" != "auto" ] && [ -x {q_helper} ]; then\n'
        f'  exec {q_helper} run "$CAGE_CLAUDE_ACCOUNT_ID" "$@"\n'
        'fi\n'
        f'if [ -x {q_helper} ]; then\n'
        f'  CAGE_REQUIRE_CLAUDE_SCHEDULE=1 exec {q_helper} auto "$@"\n'
        'fi\n'
        'echo "Super Cage Claude 调度组件尚未就绪。" >&2\n'
        'exit 78\n'
    )
    shim = AUTO_SHIMS_DIR / "claude"
    if not shim.exists() or shim.read_text(encoding="utf-8", errors="ignore") != content:
        atomic_write_text(shim, content, mode=0o755)


def _write_codex_auto_shim(has_native_codex, has_agent_codex):
    helper = _codex_account_helper()
    q_helper = shlex.quote(helper)
    q_py = shlex.quote(sys.executable)
    q_rt = shlex.quote(str(Path(__file__).resolve()))
    parts = [
        "#!/bin/sh\n",
        f'if [ "${{CAGE_CODEX_ACCOUNT_ID:-}}" = "default" ] || [ "${{CAGE_CLI_ACCOUNT_CODEX:-}}" = "default" ] || [ "${{CAGE_ACCOUNT_SCHEDULING:-}}" = "off" ] || [ "${{CAGE_ACCOUNT_SCHEDULING:-}}" = "0" ]; then\n',
        _posix_strip_and_exec("codex"),
        'fi\n',
        'if [ -n "${CAGE_CODEX_ACCOUNT_ID:-}" ] && [ "$CAGE_CODEX_ACCOUNT_ID" != "auto" ]; then\n',
        f'  [ -x {q_helper} ] || {{ echo "Super Cage Codex 调度组件尚未就绪。" >&2; exit 78; }}\n',
        f'  exec {q_helper} run "$CAGE_CODEX_ACCOUNT_ID" "$@"\n',
        'fi\n',
        'if [ -n "${CAGE_CLI_ACCOUNT_CODEX:-}" ] && [ "${CAGE_CLI_ACCOUNT_CODEX}" != "auto" ]; then\n',
        f'  exec {q_py} -I {q_rt} auto-exec codex codex "$@"\n',
        'fi\n',
    ]
    if has_native_codex:
        parts.extend([
            f'if [ -x {q_helper} ] && {{\n',
            '  [ -z "${CODEX_HOME:-}" ] || {\n',
            '    [ "${TERM_PROGRAM:-}" = "Orca" ] && [ -n "${ORCA_USER_DATA_PATH:-}" ]\n',
            '  }\n',
            '}; then\n',
            f'  CAGE_REQUIRE_CODEX_SCHEDULE=1 exec {q_helper} auto "$@"\n',
            'fi\n',
            'if [ -z "${CODEX_HOME:-}" ] && [ -z "${OPENAI_API_KEY:-}" ] && [ -z "${CODEX_API_KEY:-}" ]; then\n',
            '  echo "Super Cage Codex 调度组件尚未就绪。" >&2\n',
            '  exit 78\n',
            'fi\n',
        ])
    if has_agent_codex:
        parts.extend([
            'if [ -z "${CODEX_HOME:-}" ]; then\n',
            f'  exec {q_py} -I {q_rt} auto-exec codex codex "$@"\n',
            'fi\n',
        ])
    parts.append(_posix_strip_and_exec("codex"))
    content = "".join(parts)
    shim = AUTO_SHIMS_DIR / "codex"
    if not shim.exists() or shim.read_text(encoding="utf-8", errors="ignore") != content:
        atomic_write_text(shim, content, mode=0o755)


def _write_generic_auto_shim(agent_id, binary_name):
    per_agent_var = _agent_account_env_var(agent_id)
    q_py = shlex.quote(sys.executable)
    q_rt = shlex.quote(str(Path(__file__).resolve()))
    q_agent = shlex.quote(agent_id)
    q_bin_name = shlex.quote(binary_name)

    content = (
        "#!/bin/sh\n"
        f'_pin="${{{per_agent_var}:-${{CAGE_CLI_ACCOUNT_ID:-}}}}"\n'
        f'if [ "$_pin" = "default" ] || [ "${{CAGE_ACCOUNT_SCHEDULING:-}}" = "off" ] || [ "${{CAGE_ACCOUNT_SCHEDULING:-}}" = "0" ]; then\n'
        + _posix_strip_and_exec(binary_name)
        + 'fi\n'
        f'  exec {q_py} -I {q_rt} auto-exec {q_agent} {q_bin_name} "$@"\n'
    )
    shim = AUTO_SHIMS_DIR / binary_name
    if not shim.exists() or shim.read_text(encoding="utf-8", errors="ignore") != content:
        atomic_write_text(shim, content, mode=0o755)


def _launch_is_managed(path):
    data = read_json(path)
    if not isinstance(data, dict):
        return path.exists()
    accts = data.get("accounts")
    return not isinstance(accts, list) or _auto_client_runtime()["native_schedule_managed"](data)


def sync_auto_shims(payload=None):
    """Publish optional agent launch schedule and synchronize universal auto-shims
    in ~/.local/share/cage/auto-shims for Claude, Codex, and all Agent CLIs."""
    payload = payload if isinstance(payload, dict) else {}
    os.umask(0o077)
    ACCOUNTS_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)

    # Preserve the old marker as migration evidence; never use it as an
    # ownership decision or clear launch manifests because of it.
    if MAGPIE_TAKEOVER_FILE.is_file():
        try:
            # Leave an archive with a unique name if an older writer left
            # another marker after a previous migration.
            archive = MAGPIE_ROOT / "takeover.legacy"
            if archive.exists():
                archive = archive.with_name(f"takeover.legacy.{time.time_ns()}")
            MAGPIE_TAKEOVER_FILE.replace(archive)
        except FileNotFoundError:  # another publisher already migrated it
            pass

    if "schedule" in payload and isinstance(payload["schedule"], dict):
        atomic_write_json(AGENT_LAUNCH_FILE, payload["schedule"], mode=0o600)

    schedule = read_json(AGENT_LAUNCH_FILE)
    agents_map = schedule.get("agents") if isinstance(schedule, dict) and isinstance(schedule.get("agents"), dict) else {}
    if AGENT_LAUNCH_FILE.exists() and not (isinstance(schedule, dict) and isinstance(schedule.get("agents"), dict)):
        raise ValueError("Agent CLI 调度配置无法读取")

    has_claude = _launch_is_managed(CLAUDE_LAUNCH_FILE)
    has_native_codex = _launch_is_managed(CODEX_LAUNCH_FILE)
    codex_entry = agents_map.get("codex") if isinstance(agents_map.get("codex"), dict) else None
    has_agent_codex = bool(codex_entry and isinstance(codex_entry.get("candidates"), list))

    AUTO_SHIMS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    desired = set()

    if has_claude:
        _write_claude_auto_shim()
        desired.add("claude")

    if has_native_codex or has_agent_codex:
        if has_agent_codex and isinstance(codex_entry.get("spec"), dict):
            spec = codex_entry["spec"]
            for cand in codex_entry.get("candidates") or []:
                gid = str((cand or {}).get("guest_id") or "")
                if gid and gid != "default" and ACCOUNT_ID_RE.match(gid):
                    base = profile_root("codex", gid)
                    if not (base / "profile.env").is_file():
                        with _profile_lock(base):
                            base, dirs, _ = build_agent_env(spec, gid, for_login=False)
                            sync_shared_resources(spec, base, dirs)
                            write_profile_env(spec, gid)
        _write_codex_auto_shim(has_native_codex, has_agent_codex)
        desired.add("codex")

    for agent_id, entry in agents_map.items():
        if agent_id in ("claude", "codex") or not CLI_ID_RE.match(str(agent_id)):
            continue
        if not isinstance(entry, dict):
            continue
        candidates = entry.get("candidates")
        spec = entry.get("spec")
        if not isinstance(candidates, list) or not isinstance(spec, dict):
            continue
        for cand in candidates:
            gid = str((cand or {}).get("guest_id") or "")
            if gid and gid != "default" and ACCOUNT_ID_RE.match(gid):
                base = profile_root(agent_id, gid)
                if not (base / "profile.env").is_file():
                    with _profile_lock(base):
                        base, dirs, _ = build_agent_env(spec, gid, for_login=False)
                        sync_shared_resources(spec, base, dirs)
                        write_profile_env(spec, gid)
        names = [spec.get("binary", ""), *(spec.get("fallback_binaries") or [])]
        for bin_name in names:
            if not bin_name or "/" in bin_name or bin_name in ("claude", "codex") or any(ch in bin_name for ch in ("\x00", "\r", "\n")):
                continue
            _write_generic_auto_shim(agent_id, bin_name)
            desired.add(bin_name)

    # Remove stale shims for agents whose pools are now empty.
    try:
        for child in list(AUTO_SHIMS_DIR.iterdir()):
            if child.name not in desired and (child.is_file() or child.is_symlink()):
                try:
                    child.unlink()
                except OSError:
                    pass
    except OSError:
        pass

    if desired or payload.get("ensure_shell_hook"):
        _ensure_shell_shims_hook()

    return {"ok": True, "shims": sorted(desired), "dir": str(AUTO_SHIMS_DIR), "magpie_takeover": False}


def _auto_client_runtime():
    candidates = [Path(__file__).resolve().with_name("client_runtime.py")]
    if sys.platform == "darwin":
        candidates.append(Path("/usr/local/libexec/cage-cli/client_runtime.py"))
    else:
        candidates.append(Path("/usr/local/bin/client_runtime.py"))
    for path in candidates:
        if path.is_file():
            return runpy.run_path(path)
    raise FileNotFoundError("Cage guest client runtime")


def _auto_candidates(agent_id, entry, runtime):
    candidates = []
    now = int(time.time())
    for item in entry["candidates"]:
        if not isinstance(item, dict):
            continue
        cid, gid = item.get("id"), item.get("guest_id")
        if not isinstance(cid, str) or not cid or not isinstance(gid, str) or not (gid == "default" or ACCOUNT_ID_RE.fullmatch(gid)):
            continue
        cooldown = item.get("cooldown_until")
        if type(cooldown) is int and cooldown > now:
            continue
        base = profile_root(agent_id, gid)
        quota = item.get("quota")
        expected = item.get("subject")
        if agent_id == "codex" and isinstance(expected, str) and re.fullmatch("[a-f0-9]{64}", expected):
            config = resolve_dirs(entry["spec"], base)["config"]
            try:
                # Ignore previous logins' rollouts. The account subject is
                # verified again under its launch guard before exec.
                credential_write = int((config / "auth.json").stat().st_mtime)
                live = read_codex_quota(config, observed_after=credential_write)
                quota = runtime["merge_scheduling_quota"](quota, live)
            except OSError:
                pass
        headroom = runtime["scheduling_headroom"](quota, now)
        if headroom is None:
            continue
        load = runtime["launch_load"](base, item.get("active"), item.get("max_concurrency"))
        if load is not None:
            candidates.append({**item, "headroom": headroom, "load": load})
    return candidates


def _auto_schedule_entry(agent_id):
    schedule = read_json(AGENT_LAUNCH_FILE)
    agents_map = schedule.get("agents") if isinstance(schedule, dict) else None
    if not isinstance(agents_map, dict):
        return None
    if agent_id not in agents_map:
        return False
    entry = agents_map[agent_id]
    if (isinstance(entry, dict) and isinstance(entry.get("spec"), dict) and entry["spec"].get("id") == agent_id
            and isinstance(entry.get("candidates"), list)):
        return entry
    return None


def _schedule_cursor(payload):
    agent_id = payload.get("agent_id")
    if not isinstance(agent_id, str) or not CLI_ID_RE.fullmatch(agent_id):
        raise ValueError("invalid agent_id")
    if agent_id == "claude" or (agent_id == "codex" and payload.get("codex_native") is True):
        launch = CLAUDE_LAUNCH_FILE if agent_id == "claude" else CODEX_LAUNCH_FILE
        schedule = read_json(launch)
        directory = launch.parent
    else:
        schedule = _auto_schedule_entry(agent_id)
        directory = ACCOUNTS_ROOT / agent_id
    if not isinstance(schedule, dict):
        return {}
    return _auto_client_runtime()["exhaust_cursor"](directory, schedule)


def _exec_real_binary(binary_name, extra_args, *, before_exec=None):
    path_str = enriched_path()
    binary = shutil.which(binary_name, path=path_str)
    if not binary:
        print(f"未找到 {binary_name} 命令。", file=sys.stderr)
        return 127
    env = os.environ.copy()
    env["PATH"] = path_str
    if before_exec is not None:
        before_exec()
    os.execve(binary, [binary, *extra_args], env)


def _exec_pinned_agent(agent_id, binary_name, account, extra_args):
    if ACCOUNT_ID_RE.fullmatch(account):
        base = profile_root(agent_id, account)
        entry = _auto_schedule_entry(agent_id)
        spec = entry["spec"] if entry else read_json(SHIMS_ROOT / agent_id / "spec.json")
        if isinstance(spec, dict) and spec.get("id") == agent_id and (base / "profile.env").is_file():
            try:
                with _auto_client_runtime()["launch_guard"](base):
                    return exec_agent({**spec, "binary": binary_name, "fallback_binaries": []}, account, extra_args)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    print("绑定账号的配置无效、尚未就绪或正在登录。", file=sys.stderr)
    return 78


def auto_exec_agent(agent_id, binary_name, extra_args):
    """Dynamically schedule a non-Claude Agent CLI invocation from launch.json.
    Anything explicit or administrative bypasses scheduling and runs the real CLI."""
    required = os.environ.pop("CAGE_REQUIRE_AGENT_SCHEDULE", "") == "1"
    if not CLI_ID_RE.fullmatch(agent_id):
        print("Agent CLI 调度配置中的类型无效。", file=sys.stderr)
        return 78

    disabled = os.environ.get("CAGE_ACCOUNT_SCHEDULING", "").strip().lower() in ("0", "off", "false", "no")
    account_var = _agent_account_env_var(agent_id)
    pinned = os.environ.get(account_var) or os.environ.get("CAGE_CLI_ACCOUNT_ID", "")
    if disabled or pinned == "default":
        return _exec_real_binary(binary_name, extra_args)
    if pinned not in ("", "auto"):
        return _exec_pinned_agent(agent_id, binary_name, pinned, extra_args)
    if extra_args and extra_args[0] in AUTO_UNSCHEDULED_ARGS:
        return _exec_real_binary(binary_name, extra_args)
    runtime = _auto_client_runtime() if agent_id == "codex" else None
    if runtime is not None:
        command = runtime["codex_subcommand"](extra_args)
        if runtime["codex_explicit_remote"](extra_args) or (command and command[0] in AUTO_UNSCHEDULED_ARGS):
            return _exec_real_binary(binary_name, extra_args)

    entry = _auto_schedule_entry(agent_id)
    if entry is False and not required:
        return _exec_real_binary(binary_name, extra_args)
    if not entry:
        print("无法读取 Super Cage 的 Agent CLI 调度配置。请同步环境组件后重试。", file=sys.stderr)
        return 78

    spec = entry["spec"]
    iso = spec.get("isolation") or {}
    auth = spec.get("auth") or {}
    # Respect caller's explicit isolation directory or API key overrides.
    explicit_vars = set()
    iso_var = iso.get("env_var") or ""
    if is_safe_env_name(iso_var):
        explicit_vars.add(iso_var)
    for v in (auth.get("api_key_env_vars") or []):
        if is_safe_env_name(v):
            explicit_vars.add(v)
    for v in (auth.get("strip_env_on_oauth") or []):
        if is_safe_env_name(v):
            explicit_vars.add(v)
    if any(os.environ.get(v) for v in explicit_vars):
        return _exec_real_binary(binary_name, extra_args)

    runtime = runtime or _auto_client_runtime()
    thread = runtime["codex_history_request"](extra_args) if agent_id == "codex" and iso_var == "CODEX_HOME" else None
    if thread is None and entry.get("mode") != "manual" and not runtime["_project_pin"](entry.get("project_pins"), Path.cwd().resolve()):
        route = runtime["magpie_launch_route"](agent_id, extra_args)
        if route in ("magpie", "native"):
            return _exec_real_binary(binary_name, extra_args)
        if route != "cage":
            return 78
    if agent_id == "codex" and iso_var == "CODEX_HOME":
        if thread is not None:
            def history_home(guest):
                return resolve_dirs(spec, profile_root(agent_id, guest))["config"]

            try:
                selected = runtime["history_account"](entry.get("history_accounts", []),
                                                      history_home, runtime["codex_history"], thread)
            except KeyboardInterrupt:
                return 130
            except ValueError as error:
                print(error, file=sys.stderr)
                return 78
            if selected is None:
                return 0
            guest_id, expected = selected
            try:
                with runtime["launch_guard"](profile_root(agent_id, guest_id)):
                    os.environ[_agent_account_env_var(agent_id)] = guest_id
                    return exec_agent(spec, guest_id, extra_args, codex_subject=expected)
            except (OSError, ValueError, subprocess.SubprocessError):
                print("无法打开原账号的 Codex 会话。请检查登录状态或稍后重试。", file=sys.stderr)
                return 78
    mask = os.umask(0)
    os.umask(mask)

    def start(schedule, item, before_exec):
        guest_id = item["guest_id"]
        subject = item.get("subject") if agent_id == "codex" and item.get("auth_mode") == "oauth" else ""
        if subject is not None and subject != "" and (not isinstance(subject, str) or not re.fullmatch("[a-f0-9]{64}", subject)):
            return
        if guest_id == "default" and not subject:
            return _exec_real_binary(binary_name, extra_args, before_exec=before_exec)
        previous = os.environ.get(account_var)
        os.environ[account_var] = guest_id
        try:
            exec_agent(schedule["spec"], guest_id, extra_args, codex_subject=subject,
                       require_api_key=item.get("auth_mode") == "api_key",
                       before_exec=before_exec, quiet=True)
        finally:
            os.umask(mask)
            if previous is None:
                os.environ.pop(account_var, None)
            else:
                os.environ[account_var] = previous

    try:
        mode, pin = runtime["admit_account_launch"](
            ACCOUNTS_ROOT / agent_id, lambda: _auto_schedule_entry(agent_id),
            lambda entry: _auto_candidates(agent_id, entry, runtime),
            lambda guest_id: profile_root(agent_id, guest_id), start,
            default_mode="smart", legacy_rr=True)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError):
        print("无法读取 Super Cage 的 Agent CLI 调度配置。请同步环境组件后重试。", file=sys.stderr)
        return 78
    if pin:
        print("此项目绑定的 Super Cage Agent CLI 账号不可用。请检查项目绑定、登录状态和额度后重试。", file=sys.stderr)
    elif mode == "manual":
        print("手动选择的 Super Cage Agent CLI 账号不可用。请检查登录状态和额度，或在账号管理中重新选择。", file=sys.stderr)
    else:
        print("暂无可启动的 Super Cage Agent CLI 账号。请检查参与状态、额度和项目绑定后重试。", file=sys.stderr)
    return 78


# ---------------------------------------------------------------------------
# Managed T3 Code Guest Lifecycle
# ---------------------------------------------------------------------------

@contextmanager
def _t3code_lifecycle_lock():
    """Serialize all T3 Code lifecycle and pairing mint operations."""
    os.umask(0o077)
    T3CODE_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(T3CODE_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(T3CODE_LOCK_FILE, 0o600)
    with os.fdopen(fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _validate_port(port):
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ValueError("T3 Code 端口须在 1024-65535 之间")
    return port


def _requested_port(payload, default=13773):
    raw = payload.get("port") if isinstance(payload, dict) else None
    if raw is None or raw == "" or raw == 0:
        return _validate_port(default)
    if isinstance(raw, bool):
        raise ValueError("T3 Code 端口须在 1024-65535 之间")
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("T3 Code 端口须在 1024-65535 之间") from exc
    return _validate_port(port)


def _pid_alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # Guard against zombie processes on Linux.
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            text = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = text.rfind(")")
            if rparen >= 0:
                fields = text[rparen + 2:].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            pass
    return True


def _http_responsive(host, port, timeout=0.45):
    """Verify an HTTP server actually replies to GET / on host:port within <500ms."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(
                f"GET / HTTP/1.0\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            head = sock.recv(64)
            return head.startswith(b"HTTP/")
    except OSError:
        return False


def _t3_pair_url_regex(port):
    return re.compile(
        rf"http://(?:127\.0\.0\.1|localhost):{int(port)}/(?:[^\s\"'<>]*token=[^\s\"'<>]+|(?:[^\s\"'<>]*/)?pair[#/?][^\s\"'<>]+)",
        re.IGNORECASE,
    )


def _extract_t3_pair_url(text, port):
    if not text:
        return ""
    clean = ANSI_ESCAPE_RE.sub("", text)
    matches = _t3_pair_url_regex(port).findall(clean)
    if not matches:
        return ""
    return matches[-1].rstrip(".,;)]}")


def _read_pair_once(port):
    try:
        text = T3CODE_PAIR_FILE.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    return _extract_t3_pair_url(text, port)


def _pid_identity(pid):
    """Return a stable process identity token (start time) to prevent signaling a reused PID."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return ""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            text = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = text.rfind(")")
            if rparen >= 0:
                fields = text[rparen + 2:].split()
                # Field 20 (0-indexed 19 after comm) is starttime in clock ticks since boot.
                if len(fields) > 19:
                    return f"linux:{fields[19]}"
        except OSError:
            return ""
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["/bin/ps", "-o", "lstart=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            )
            val = (res.stdout or "").strip()
            if res.returncode == 0 and val:
                return f"darwin:{val}"
        except (OSError, subprocess.SubprocessError):
            return ""
    return ""


def _pid_state(pid, expected_identity="", require_identity=True):
    """Classify a PID relative to its persisted identity: gone | matched | mismatch | unknown."""
    if not _pid_alive(pid):
        return "gone"
    if expected_identity:
        current = _pid_identity(pid)
        if not current:
            return "unknown"
        return "matched" if current == expected_identity else "mismatch"
    if require_identity:
        # Persisted records missing process identity must NEVER match on PID liveness alone.
        return "mismatch"
    return "matched"


def _pid_matches(pid, expected_identity="", require_identity=True):
    return _pid_state(pid, expected_identity, require_identity=require_identity) == "matched"


_ORIGIN_HANDLE = re.compile(r"term_[A-Za-z0-9_-]{4,128}")
_ORIGIN_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_ORIGIN_ROLLOUT = re.compile(r"rollout-.+-(" + _ORIGIN_UUID.pattern + r")(?:_[0-9a-z-]{1,64})?\.jsonl", re.IGNORECASE)
_ORIGIN_ENV = (b"ORCA_TERMINAL_HANDLE", b"ORCA_TAB_ID", b"ORCA_WORKTREE_ID", b"CODEX_HOME")
_ORIGIN_AUTH_OVERRIDES = {
    b"OPENAI_API_KEY", b"CODEX_API_KEY", b"OPENAI_BASE_URL", b"OPENAI_API_BASE",
    b"OPENAI_ORG_ID", b"OPENAI_ORGANIZATION", b"OPENAI_PROJECT_ID", b"OPENAI_PROJECT",
    b"CODEX_ACCESS_TOKEN", b"CODEX_SQLITE_HOME",
}
_ORIGIN_ENV_LIMIT = 256 * 1024
_ORIGIN_META_LIMIT = 128 * 1024
_ORIGIN_MAX_PROCESSES = 32768
_ORIGIN_MAX_FDS = 4096


class _OriginUnverified(ValueError):
    pass


def _origin_text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and all(char.isprintable() for char in value))


def _origin_workspace(value):
    if not _origin_text(value, 4096) or not value.startswith("/"):
        raise _OriginUnverified()
    path = Path(value).resolve(strict=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise _OriginUnverified()
    return path, (info.st_dev, info.st_ino)


@contextmanager
def _origin_directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _origin_file(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _OriginUnverified()
        yield stream


def _origin_read(path, limit, parent=None, *, private=False):
    with _origin_file(path, parent) as stream:
        if private:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > limit:
                raise _OriginUnverified()
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise _OriginUnverified()
    return data


def _origin_start_time(process):
    raw = _origin_read("stat", 4096, process)
    marker = raw.rfind(b") ")
    fields = raw[marker + 2:].split()
    if marker < 0 or len(fields) < 20 or fields[0] in (b"Z", b"X", b"x") or not fields[19].isdigit():
        raise _OriginUnverified()
    return fields[19]


def _origin_binding(process, expected):
    selected = {}
    duplicates = False
    overrides = False
    for entry in _origin_read("environ", _ORIGIN_ENV_LIMIT, process).split(b"\0"):
        key, _, value = entry.partition(b"=")
        if key in _ORIGIN_AUTH_OVERRIDES and value:
            overrides = True
        if key in _ORIGIN_ENV:
            if key in selected:
                duplicates = True
            selected.setdefault(key, value)
    if any(selected.get(key) != value for key, value in expected.items()):
        return None
    if overrides or duplicates:
        raise _OriginUnverified()
    return os.fsdecode(selected.get(b"CODEX_HOME", b""))


def _origin_account(raw, home):
    if not _origin_text(raw, 4096) or not raw.startswith("/"):
        raise _OriginUnverified()
    accounts = home / ".local/share/cage/codex-accounts"
    profile = Path(raw)
    try:
        account, leaf = profile.relative_to(accounts).parts
    except ValueError as exc:
        raise _OriginUnverified() from exc
    if not ACCOUNT_ID_RE.fullmatch(account) or leaf != "home" or profile.resolve(strict=True) != profile:
        raise _OriginUnverified()
    for directory in (accounts, profile.parent, profile):
        info = directory.lstat()
        mask = 0o077 if directory == profile else 0o022
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & mask:
            raise _OriginUnverified()
    return accounts, account, profile


def _origin_executable(process):
    # The Linux exe link still refers to the live inode after a CLI upgrade.
    path = os.readlink("exe", dir_fd=process).removesuffix(" (deleted)")
    info = os.stat("exe", dir_fd=process)
    if not path.startswith("/") or Path(path).name != "codex" or not stat.S_ISREG(info.st_mode):
        raise _OriginUnverified()
    if info.st_uid not in (0, os.getuid()) or not info.st_mode & 0o111:
        raise _OriginUnverified()
    return info.st_dev, info.st_ino


def _origin_check_cwd(process, workspace, directory_id, *, allow_launcher_root):
    observed = os.readlink("cwd", dir_fd=process)
    if Path(observed) == workspace:
        info = os.stat("cwd", dir_fd=process)
        identity = info.st_dev, info.st_ino
        if identity != directory_id:
            raise _OriginUnverified()
        return observed, identity
    if observed != "/" or not allow_launcher_root:
        raise _OriginUnverified()

    # Older Orca Codex processes can report / after their old shared mount
    # disconnects. The caller requires the exact tab and worktree binding and
    # still verifies the root rollout's cwd against the current workspace.
    try:
        info = os.stat("cwd", dir_fd=process)
    except OSError as exc:
        if exc.errno != errno.ENOTCONN:
            raise
        identity = None
    else:
        if not os.path.samestat(info, os.stat("/")):
            raise _OriginUnverified()
        identity = info.st_dev, info.st_ino
    if _origin_workspace(str(workspace))[1] != directory_id:
        raise _OriginUnverified()
    return observed, identity


def _origin_metadata(rollout, descriptor, name, thread, workspace):
    with _origin_file(rollout) as stream:
        info = os.fstat(stream.fileno())
        opened = os.stat(name, dir_fd=descriptor)
        if info.st_uid != os.getuid() or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            raise _OriginUnverified()
        first = stream.readline(_ORIGIN_META_LIMIT + 1)
        if len(first) > _ORIGIN_META_LIMIT or not first.endswith(b"\n"):
            raise _OriginUnverified()
    row = json.loads(first)
    payload = row.get("payload") if isinstance(row, dict) and row.get("type") == "session_meta" else None
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or payload["id"].lower() != thread:
        raise _OriginUnverified()
    source = payload.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
        if isinstance(parent, str) and _ORIGIN_UUID.fullmatch(parent) and parent.lower() != thread:
            return None
    if source != "cli" or payload.get("thread_source") == "subagent" or any(
            payload.get(key) for key in ("parent", "parent_thread_id", "parent_session_id", "parent_id", "forked_from_id")):
        raise _OriginUnverified()
    if payload.get("model_provider") not in (None, "", "openai") or _origin_workspace(payload.get("cwd"))[0] != workspace:
        raise _OriginUnverified()
    return thread


def _origin_rollouts(process, profile, workspace, deadline):
    roots = set()
    visited = set()
    sessions = profile / "sessions"
    with _origin_directory("fd", process) as directory, os.scandir(directory) as opened:
        for index, entry in enumerate(opened):
            if index >= _ORIGIN_MAX_FDS or time.monotonic() >= deadline:
                raise _OriginUnverified()
            try:
                target = Path(os.readlink(entry.name, dir_fd=directory))
            except FileNotFoundError:
                # An unrelated FD may close while the process continues.
                continue
            match = _ORIGIN_ROLLOUT.fullmatch(target.name)
            if not match:
                continue
            try:
                target.relative_to(sessions)
            except ValueError as exc:
                raise _OriginUnverified() from exc
            if target.resolve(strict=True) != target:
                raise _OriginUnverified()
            if target in visited:
                continue
            visited.add(target)
            thread = _origin_metadata(target, directory, entry.name, match[1].lower(), workspace)
            if thread:
                roots.add((thread, target))
                if len(roots) > 1:
                    break
    return roots


def _origin_subject(accounts, account, profile):
    launch = json.loads(_origin_read(accounts / "launch.json", 512 * 1024, private=True))
    roster = launch.get("history_accounts") if isinstance(launch, dict) else None
    if not isinstance(roster, list):
        raise _OriginUnverified()
    entries = [item for item in roster if isinstance(item, dict)]
    selected = [item.get("subject") for item in entries if item.get("id") == account]
    if len(selected) != 1 or not isinstance(selected[0], str) or not ORCA_SHA256_RE.fullmatch(selected[0]):
        raise _OriginUnverified()
    expected = selected[0]
    if sum(item.get("subject") == expected for item in entries) != 1:
        raise _OriginUnverified()
    auth = json.loads(_origin_read(profile / "auth.json", 256 * 1024, private=True))
    if not isinstance(auth, dict) or auth.get("auth_mode") not in (None, "chatgpt") or auth.get("OPENAI_API_KEY"):
        raise _OriginUnverified()
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
        raise _OriginUnverified()
    claims = decode_jwt_claims(tokens.get("id_token"))
    auth_claims = claims.get("https://api.openai.com/auth")
    profile_claims = claims.get("https://api.openai.com/profile")
    email = claims.get("email") or (profile_claims.get("email") if isinstance(profile_claims, dict) else None)
    organization = (auth_claims.get("chatgpt_account_id") if isinstance(auth_claims, dict) else None) or tokens.get("account_id")
    if not _origin_text(email, 320) or not _origin_text(organization, 256):
        raise _OriginUnverified()
    email, organization = email.strip().lower(), organization.strip()
    if not email or not organization:
        raise _OriginUnverified()
    digest = hashlib.sha256(f"{email}\n{organization}".encode()).hexdigest()
    if digest != expected:
        raise _OriginUnverified()
    return expected


def _origin_process(process, expected, workspace, directory_id, home, deadline):
    try:
        if os.fstat(process).st_uid != os.getuid() or _origin_read("comm", 64, process) != b"codex\n":
            return None
        start = _origin_start_time(process)
    except (OSError, _OriginUnverified):
        return None
    try:
        config = _origin_binding(process, expected)
    except OSError:
        return None
    if config is None:
        return None
    executable = _origin_executable(process)
    allow_launcher_root = b"ORCA_TAB_ID" in expected and b"ORCA_WORKTREE_ID" in expected
    cwd = _origin_check_cwd(process, workspace, directory_id, allow_launcher_root=allow_launcher_root)
    accounts, account, profile = _origin_account(config, home)
    roots = _origin_rollouts(process, profile, workspace, deadline)
    if len(roots) > 1:
        return {"state": "ambiguous"}
    if not roots:
        return None
    subject = _origin_subject(accounts, account, profile)
    # Recheck the same proc directory so an exited or re-execed PID cannot
    # transfer an observation to the replacement process.
    if (_origin_start_time(process) != start or _origin_executable(process) != executable
            or _origin_binding(process, expected) != config
            or _origin_check_cwd(process, workspace, directory_id, allow_launcher_root=allow_launcher_root) != cwd
            or _origin_rollouts(process, profile, workspace, deadline) != roots):
        raise _OriginUnverified()
    (thread, _), = roots
    return {"state": "found", "thread_id": thread, "account_id": account, "subject": subject}


def external_session_origin(payload, *, proc_root=Path("/proc"), home=None):
    """Find a native continuation using only live Orca binding and rollout metadata."""
    unavailable = {"state": "unavailable"}
    if not isinstance(payload, dict):
        return unavailable
    boot_only = payload.get("boot_only") is True
    allowed = {"provider", "working_directory"}
    allowed.update({"boot_only"} if boot_only else {"terminal_handle", "tab_id", "worktree_id"})
    if payload.keys() - allowed:
        return unavailable
    handle, provider = payload.get("terminal_handle"), payload.get("provider")
    if provider not in ("codex", "claude"):
        return unavailable
    if not boot_only and (not isinstance(handle, str) or not _ORIGIN_HANDLE.fullmatch(handle)):
        return unavailable
    expected = {} if boot_only else {b"ORCA_TERMINAL_HANDLE": handle.encode("ascii")}
    for key, variable, limit in (("tab_id", b"ORCA_TAB_ID", 256), ("worktree_id", b"ORCA_WORKTREE_ID", 1200)):
        if key in payload and payload[key] != "":
            if not _origin_text(payload[key], limit):
                return unavailable
            expected[variable] = os.fsencode(payload[key])
    if provider == "claude" or (home is None and sys.platform != "linux"):
        return {"state": "unsupported"}
    found = None
    deadline = time.monotonic() + 2
    try:
        workspace, directory_id = _origin_workspace(payload.get("working_directory"))
        with _origin_directory(proc_root) as proc:
            boot_id = _origin_read("sys/kernel/random/boot_id", 64, proc).decode("ascii").strip().lower()
            if not _ORIGIN_UUID.fullmatch(boot_id):
                return unavailable
            if boot_only:
                return {"state": "boot", "boot_id": boot_id}
            home = (home or HOME).resolve(strict=True)
            with os.scandir(proc) as processes:
                for index, entry in enumerate(processes):
                    if index >= _ORIGIN_MAX_PROCESSES or time.monotonic() >= deadline:
                        return unavailable
                    if not entry.name.isascii() or not entry.name.isdigit():
                        continue
                    opened = False
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode):
                            continue
                        with _origin_directory(entry.name, proc) as process:
                            opened = True
                            observed = _origin_process(process, expected, workspace, directory_id, home, deadline)
                    except (FileNotFoundError, PermissionError):
                        if opened:
                            return unavailable
                        continue
                    if observed is None:
                        continue
                    if observed["state"] == "ambiguous" or found is not None:
                        return {"state": "ambiguous"}
                    found = observed
    except (OSError, ValueError, RuntimeError, UnicodeError):
        return unavailable
    return {**found, "boot_id": boot_id} if found is not None else unavailable


def _redact_t3_log_tail(log_path, max_lines=6, max_chars=400):
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    kept = []
    for raw_line in text.splitlines():
        clean = ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not clean:
            continue
        if _is_qr_line(clean):
            continue
        if T3_SENSITIVE_LINE_RE.search(clean):
            kept.append("[REDACTED]")
            continue
        kept.append(clean)
    joined = " | ".join(kept[-max_lines:])
    return joined[:max_chars]


class _BoundedRedactedLog:
    """Append-only 0600 log writer that redacts secrets/QR lines and caps disk size at 64 KiB."""

    def __init__(self, path, max_bytes=T3CODE_LOG_MAX_BYTES):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.buf = bytearray()
        self.in_qr = False
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.chmod(self.path, 0o600)

    def write_raw_line(self, raw_line):
        clean = ANSI_ESCAPE_RE.sub("", raw_line).rstrip("\r\n")
        if _is_qr_line(clean):
            if self.in_qr:
                return
            self.in_qr = True
            out = b"[REDACTED QR]\n"
        else:
            self.in_qr = False
            if T3_SENSITIVE_LINE_RE.search(clean):
                out = b"[REDACTED]\n"
            elif clean:
                out = (clean + "\n").encode("utf-8", errors="replace")
            else:
                return
        self._append_bytes(out)

    def _append_bytes(self, data):
        if len(data) > self.max_bytes:
            data = data[-self.max_bytes:]
        if len(self.buf) + len(data) <= self.max_bytes:
            self.buf.extend(data)
            try:
                os.write(self._fd, data)
            except OSError:
                pass
            return
        keep_target = max(0, (self.max_bytes * 3) // 4 - len(data))
        if keep_target == 0:
            new_buf = bytearray(data[-self.max_bytes:])
        else:
            tail = bytes(self.buf[-keep_target:])
            nl = tail.find(b"\n")
            if 0 <= nl < len(tail) - 1:
                tail = tail[nl + 1:]
            new_buf = bytearray(tail)
            new_buf.extend(data)
        self.buf = new_buf
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._rewrite_atomic()

    def _rewrite_atomic(self):
        with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent, delete=False) as tmp:
            tmp.write(self.buf)
            tmp_name = tmp.name
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, self.path)
        self._fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.chmod(self.path, 0o600)

    def close(self):
        try:
            os.close(self._fd)
        except OSError:
            pass


def t3code_supervise(cfg):
    """Detached supervisor for `t3 serve` with live redaction, 64 KiB log cap, and pair.once capture."""
    os.umask(0o077)
    cmd = cfg["cmd"]
    port = _validate_port(int(cfg["port"]))
    cwd = cfg.get("cwd") or str(HOME)
    log_file = Path(cfg.get("log_file") or T3CODE_LOG_FILE)
    pair_file = Path(cfg.get("pair_file") or T3CODE_PAIR_FILE)
    handshake_file = Path(cfg["handshake_file"])

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    logger = _BoundedRedactedLog(log_file, max_bytes=T3CODE_LOG_MAX_BYTES)
    child = None
    term_state = {"requested": False, "sent": False}

    def forward_term(_signum, _frame):
        term_state["requested"] = True
        if child is not None and not term_state["sent"]:
            term_state["sent"] = True
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except OSError:
                try:
                    child.terminate()
                except OSError:
                    pass

    signal.signal(signal.SIGTERM, forward_term)
    signal.signal(signal.SIGINT, forward_term)

    try:
        child = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        logger.write_raw_line(f"Failed to start t3: {exc}")
        logger.close()
        try:
            atomic_write_json(handshake_file, {"error": str(exc), "supervisor_pid": os.getpid()}, mode=0o600)
        except OSError:
            pass
        return 1

    if term_state["requested"] and not term_state["sent"]:
        forward_term(signal.SIGTERM, None)

    try:
        atomic_write_json(
            handshake_file,
            {"child_pid": child.pid, "supervisor_pid": os.getpid()},
            mode=0o600,
        )
    except OSError:
        pass

    pair_captured = False
    try:
        assert child.stdout is not None
        while True:
            raw = child.stdout.readline(65536)
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace")
            if not pair_captured:
                pair_url = _extract_t3_pair_url(line, port)
                if pair_url:
                    try:
                        atomic_write_text(pair_file, pair_url + "\n", mode=0o600)
                        pair_captured = True
                    except OSError:
                        pass
            logger.write_raw_line(line)
    finally:
        if child.stdout is not None:
            try:
                child.stdout.close()
            except OSError:
                pass
        rc = child.wait()
        logger.close()
    return rc if isinstance(rc, int) else 0


def _read_t3_version(binary, path_str):
    if not binary:
        return ""
    cache = read_json(PROBE_CACHE_FILE, {}) or {}
    if not isinstance(cache, dict):
        cache = {}
    ver, dirty = read_cli_version(binary, ["--version"], path_str, cache)
    if dirty:
        try:
            atomic_write_json(PROBE_CACHE_FILE, cache, mode=0o600)
        except OSError:
            pass
    return ver


def t3code_status(payload):
    requested_port = _requested_port(payload, default=13773)
    path_str = enriched_path()
    binary = shutil.which("t3", path=path_str) or ""
    version = _read_t3_version(binary, path_str) if binary else ""
    state = read_json(T3CODE_STATE_FILE)
    running = False
    pid = 0
    has_pair_url = False
    accounts = {}
    if isinstance(state, dict):
        cand_pid = state.get("pid")
        cand_port = state.get("port")
        cand_ident = str(state.get("pid_identity") or "")
        if (
            not isinstance(cand_pid, bool)
            and isinstance(cand_pid, int)
            and cand_pid > 0
            and not isinstance(cand_port, bool)
            and isinstance(cand_port, int)
            and cand_port == requested_port
            and _pid_matches(cand_pid, cand_ident)
        ):
            pid = cand_pid
            accounts = state.get("accounts", {})
            running = _http_responsive("127.0.0.1", requested_port, timeout=0.45)
            has_pair_url = running and bool(_read_pair_once(requested_port))
    return {
        "installed": bool(binary),
        "binary_path": binary,
        "version": version,
        "running": running,
        "pid": pid,
        "port": requested_port,
        "has_pair_url": has_pair_url,
        "accounts": accounts,
    }


def t3code_install(payload):
    channel = payload.get("channel") or "npm"
    if isinstance(channel, dict):
        channel = channel.get("kind") or channel.get("id") or "npm"
    channel = str(channel).strip().lower()
    path_str = enriched_path()
    env = os.environ.copy()
    env["PATH"] = path_str
    env["npm_config_fetch_retries"] = "3"
    env["npm_config_fetch_timeout"] = "120000"
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"

    if channel == "npm":
        npm = shutil.which("npm", path=path_str)
        if not npm:
            raise ValueError("环境中未找到 npm，请先安装 Node.js 或同步环境工具")
        ensure_npm_user_prefix(env)
        print("Installing t3@latest via npm official registry...", flush=True)
        res = subprocess.run(
            [npm, "install", "--registry=https://registry.npmjs.org", "--prefix", str(HOME / ".local"), "--global", "t3@latest"],
            env=env, stdin=subprocess.DEVNULL,
        )
        if res.returncode != 0:
            raise ValueError(f"npm 安装 T3 Code (t3) 失败（退出码 {res.returncode}）")
    elif channel == "script":
        curl = shutil.which("curl", path=path_str)
        if not curl:
            raise ValueError("环境中未找到 curl")
        script_url = "https://t3.codes/install.sh"
        print("Downloading official T3 Code installer from t3.codes...", flush=True)
        with tempfile.NamedTemporaryFile(prefix="cage-t3code-install-", suffix=".sh", delete=False) as tmp:
            script_path = tmp.name
        try:
            dl = subprocess.run(
                [curl, "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2", "-fsSL", "--connect-timeout", "20", "-o", script_path, script_url],
                env=env, stdin=subprocess.DEVNULL,
            )
            if dl.returncode != 0:
                raise ValueError(f"下载 T3 Code 安装脚本失败（curl 退出码 {dl.returncode}）")
            res = subprocess.run(["/bin/bash", script_path], env=env, stdin=subprocess.DEVNULL)
            if res.returncode != 0:
                raise ValueError(f"T3 Code 安装脚本执行失败（退出码 {res.returncode}）")
        finally:
            try:
                os.unlink(script_path)
            except OSError:
                pass
    else:
        raise ValueError(f"unsupported t3code install channel: {channel}")

    try:
        PROBE_CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    refreshed_path = enriched_path()
    binary = shutil.which("t3", path=refreshed_path)
    if not binary:
        raise ValueError("安装完成但未在 PATH 中找到 t3 命令，请检查安装日志")
    version, _ = read_cli_version(binary, ["--version"], refreshed_path, {})
    return {"installed": True, "binary_path": binary, "version": version}


def _stop_managed_pid(pid, expected_identity="", wait_secs=3.0, require_identity=True):
    st = _pid_state(pid, expected_identity, require_identity=require_identity)
    if st in ("gone", "mismatch"):
        return True
    if st == "unknown":
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return _pid_state(pid, expected_identity, require_identity=require_identity) in ("gone", "mismatch")
    deadline = time.monotonic() + wait_secs
    while time.monotonic() < deadline:
        st = _pid_state(pid, expected_identity, require_identity=require_identity)
        if st in ("gone", "mismatch"):
            return True
        time.sleep(0.08)
    st = _pid_state(pid, expected_identity, require_identity=require_identity)
    if st in ("gone", "mismatch"):
        return True
    if st == "unknown":
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            return _pid_state(pid, expected_identity, require_identity=require_identity) in ("gone", "mismatch")
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        st = _pid_state(pid, expected_identity, require_identity=require_identity)
        if st in ("gone", "mismatch"):
            return True
        time.sleep(0.05)
    return _pid_state(pid, expected_identity, require_identity=require_identity) in ("gone", "mismatch")


def _t3code_stop_locked(requested_port=None):
    state = read_json(T3CODE_STATE_FILE)
    if isinstance(state, dict):
        state_port = state.get("port")
        if (
            requested_port is not None
            and not isinstance(state_port, bool)
            and isinstance(state_port, int)
            and state_port != requested_port
        ):
            # Refuse to kill a managed instance bound to a different port.
            return {"running": False, "skipped_port_mismatch": True}
        sup_pid = state.get("supervisor_pid")
        sup_ident = str(state.get("supervisor_identity") or "")
        pid = state.get("pid")
        pid_ident = str(state.get("pid_identity") or "")
        has_sup = not isinstance(sup_pid, bool) and isinstance(sup_pid, int) and sup_pid > 0
        has_pid = not isinstance(pid, bool) and isinstance(pid, int) and pid > 0
        if has_sup:
            sup_st = _pid_state(sup_pid, sup_ident)
            if sup_st == "unknown":
                raise ValueError(f"无法验证 T3 Code 守护进程 ({sup_pid}) 身份，已保留运行状态文件")
            if sup_st == "matched":
                # Signal supervisor first so it cleanly forwards SIGTERM to child's process group.
                try:
                    os.kill(sup_pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    s_done = _pid_state(sup_pid, sup_ident) in ("gone", "mismatch")
                    p_done = (not has_pid) or (_pid_state(pid, pid_ident) in ("gone", "mismatch"))
                    if s_done and p_done:
                        break
                    time.sleep(0.08)
        if has_pid:
            pid_st = _pid_state(pid, pid_ident)
            if pid_st == "unknown":
                raise ValueError(f"无法验证 T3 Code 进程 ({pid}) 身份，已保留运行状态文件")
            if pid_st == "matched":
                if not _stop_managed_pid(pid, expected_identity=pid_ident, wait_secs=1.5):
                    raise ValueError(f"T3 Code 进程 ({pid}) 未能终止，已保留运行状态文件")
        if has_sup:
            sup_st = _pid_state(sup_pid, sup_ident)
            if sup_st == "unknown":
                raise ValueError(f"无法验证 T3 Code 守护进程 ({sup_pid}) 身份，已保留运行状态文件")
            if sup_st == "matched":
                if not _stop_managed_pid(sup_pid, expected_identity=sup_ident, wait_secs=1.0):
                    raise ValueError(f"T3 Code 守护进程 ({sup_pid}) 未能终止，已保留运行状态文件")
    T3CODE_STATE_FILE.unlink(missing_ok=True)
    T3CODE_PAIR_FILE.unlink(missing_ok=True)
    return {"running": False}


def t3code_stop(payload=None):
    req_port = None
    if isinstance(payload, dict) and payload.get("port") not in (None, "", 0):
        req_port = _requested_port(payload)
    with _t3code_lifecycle_lock():
        return _t3code_stop_locked(requested_port=req_port)


def _t3_help_has_subcommand(help_text, subcmd):
    if not help_text:
        return False
    return bool(re.search(
        rf"(?m)^\s*{re.escape(subcmd)}\b|\bcommands:\s*[\s\S]*\b{re.escape(subcmd)}\b|\bt3\s+{re.escape(subcmd)}\b",
        help_text,
        re.IGNORECASE,
    ))


def _build_t3code_command(binary, port, env):
    help_text = ""
    try:
        res = subprocess.run(
            [binary, "--help"],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=4,
        )
        help_text = res.stdout or ""
    except (OSError, subprocess.SubprocessError):
        help_text = ""

    use_serve = _t3_help_has_subcommand(help_text, "serve")
    flag_help = help_text
    cmd = [binary]
    if use_serve:
        cmd.append("serve")
        try:
            sres = subprocess.run(
                [binary, "serve", "--help"],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=4,
            )
            if sres.stdout:
                flag_help = sres.stdout
        except (OSError, subprocess.SubprocessError):
            pass

    if "--host" in flag_help:
        cmd.extend(["--host", "127.0.0.1"])
    if "--port" in flag_help:
        cmd.extend(["--port", str(port)])
    if "--no-browser" in flag_help:
        cmd.append("--no-browser")
    if "--base-dir" in flag_help:
        T3CODE_STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        cmd.extend(["--base-dir", str(T3CODE_STATE_DIR)])
    return cmd


def _mint_t3_pair_url(binary, port, path_str, budget_secs=2.5):
    """Attempt to mint a fresh per-browser pairing URL via `t3 pair` within a tight budget."""
    if not binary:
        return ""
    deadline = time.monotonic() + budget_secs
    env = os.environ.copy()
    env["PATH"] = path_str
    env["T3CODE_HOST"] = "127.0.0.1"
    env["T3CODE_PORT"] = str(port)
    env["T3CODE_NO_BROWSER"] = "1"

    pair_help = ""
    rem = max(0.3, min(0.9, deadline - time.monotonic()))
    try:
        phres = subprocess.run(
            [binary, "pair", "--help"],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=rem,
        )
        if phres.returncode != 0:
            return ""
        pair_help = phres.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""
    if not pair_help or ("unknown command" in pair_help.lower()) or ("unrecognized" in pair_help.lower()):
        return ""

    cmd = [binary, "pair"]
    if "--host" in pair_help:
        cmd.extend(["--host", "127.0.0.1"])
    if "--port" in pair_help:
        cmd.extend(["--port", str(port)])
    if "--base-dir" in pair_help:
        T3CODE_STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        cmd.extend(["--base-dir", str(T3CODE_STATE_DIR)])

    rem = deadline - time.monotonic()
    if rem <= 0.2:
        return ""
    try:
        res = subprocess.run(
            cmd,
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=rem,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode != 0:
        return ""
    return _extract_t3_pair_url(res.stdout or "", port)


def _ensure_macos_claude_shim():
    """Create a self-stripping /bin/sh shim on macOS that routes `claude` through cage-claude-account."""
    shim_dir = T3CODE_ROOT / "shims"
    shim_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    helper = "/usr/local/libexec/cage-cli/bin/cage-claude-account"
    if not os.path.isfile(helper):
        helper = "/usr/local/bin/cage-claude-account"
    shim_path = shim_dir / "claude"
    q_dir = shlex.quote(str(shim_dir))
    q_helper = shlex.quote(helper)
    script = (
        "#!/bin/sh\n"
        f"SHIM_DIR={q_dir}\n"
        'CLEAN_PATH=""\n'
        'OLD_IFS="$IFS"\n'
        "IFS=:\n"
        'for dir in $PATH; do\n'
        '  case "$dir" in\n'
        '    ""|"$SHIM_DIR") continue ;;\n'
        "  esac\n"
        '  CLEAN_PATH="${CLEAN_PATH:+$CLEAN_PATH:}$dir"\n'
        "done\n"
        'IFS="$OLD_IFS"\n'
        'export PATH="$CLEAN_PATH"\n'
        f'exec {q_helper} run "$CAGE_CLAUDE_ACCOUNT_ID" "$@"\n'
    )
    atomic_write_text(shim_path, script, mode=0o700)
    return str(shim_dir)


def t3code_start(payload, restart=False):
    port = _requested_port(payload, default=13773)
    bindings = payload.get("bindings") or {}
    if not isinstance(bindings, dict):
        raise ValueError("invalid t3code bindings")
    accounts = {}
    for agent_id, binding in bindings.items():
        if not isinstance(binding, dict):
            continue
        account_id = binding.get("account_id")
        if account_id:
            if not CLI_ID_RE.fullmatch(agent_id) or not isinstance(account_id, str) or not ACCOUNT_ID_RE.fullmatch(account_id):
                raise ValueError("invalid t3code account binding")
            accounts[agent_id] = account_id
        elif str(binding.get("mode") or "").strip().lower() == "default" and CLI_ID_RE.fullmatch(agent_id):
            accounts[agent_id] = "default"
    bindings_hash = hashlib.sha256(
        json.dumps(bindings, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

    with _t3code_lifecycle_lock():
        path_str = enriched_path()
        binary = shutil.which("t3", path=path_str)
        if not binary:
            raise ValueError("未找到 t3 命令，请先安装 T3 Code")
        version = _read_t3_version(binary, path_str)

        existing = read_json(T3CODE_STATE_FILE)
        stop_existing = restart
        if not restart and isinstance(existing, dict):
            old_pid = existing.get("pid")
            old_pid_ident = str(existing.get("pid_identity") or "")
            old_sup = existing.get("supervisor_pid")
            old_sup_ident = str(existing.get("supervisor_identity") or "")
            old_port = existing.get("port")
            if (
                not isinstance(old_pid, bool)
                and isinstance(old_pid, int)
                and old_port == port
                and existing.get("bindings_hash") == bindings_hash
                and _pid_matches(old_pid, old_pid_ident)
                and _http_responsive("127.0.0.1", port, timeout=0.45)
            ):
                return {
                    "installed": bool(binary),
                    "binary_path": binary,
                    "version": version,
                    "running": True,
                    "pid": old_pid,
                    "port": port,
                    "has_pair_url": bool(_read_pair_once(port)),
                    "accounts": existing.get("accounts", {}),
                }
            if (
                (not isinstance(old_pid, bool) and isinstance(old_pid, int) and _pid_matches(old_pid, old_pid_ident))
                or (not isinstance(old_sup, bool) and isinstance(old_sup, int) and _pid_matches(old_sup, old_sup_ident))
            ):
                stop_existing = True

        os.umask(0o077)
        T3CODE_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)

        # Build isolated provider routing for `t3 serve` WITHOUT polluting global
        # XDG_CONFIG_HOME / XDG_DATA_HOME / XDG_STATE_HOME or CODEX_HOME on the parent process.
        # "auto" remains accepted from older controllers. Current controllers
        # choose a concrete account before starting the service.
        if any(isinstance(b, dict) and b.get("mode") in ("auto", "magpie", "scoped-auto") for b in bindings.values()):
            sync_auto_shims()
        env = os.environ.copy()
        env.pop("CAGE_CLI_ACCOUNT_ID", None)
        for k in list(env):
            if k.startswith("CAGE_CLI_ACCOUNT_"):
                env.pop(k, None)
        env.pop("CAGE_CLAUDE_ACCOUNT_ID", None)
        env.pop("CAGE_CLAUDE_SUBJECT", None)
        env.pop("CAGE_CODEX_ACCOUNT_ID", None)
        env.pop("CAGE_CODEX_SUBJECT", None)
        shim_prefixes = []
        scoped_shim = T3CODE_ROOT / "scoped-auto"
        include_auto_shims = False
        for agent_id, binding in bindings.items():
            if not isinstance(binding, dict):
                continue
            mode = str(binding.get("mode") or "").strip().lower()
            guest_id = str(binding.get("guest_id") or "default").strip() or "default"
            if mode in ("auto", "magpie", "scoped-auto"):
                include_auto_shims = True
                if mode == "scoped-auto" and agent_id in ("claude", "codex"):
                    scoped_shim.mkdir(parents=True, mode=0o700, exist_ok=True)
                    helper = _claude_account_helper() if agent_id == "claude" else _codex_account_helper()
                    atomic_write_text(scoped_shim / agent_id, "#!/bin/sh\nexec " + shlex.quote(helper) + ' auto "$@"\n', mode=0o700)
                    if str(scoped_shim) not in shim_prefixes:
                        shim_prefixes.insert(0, str(scoped_shim))
                if agent_id == "claude":
                    env.pop("CAGE_CLAUDE_ACCOUNT_ID", None)
                    env.pop("CAGE_CLAUDE_SUBJECT", None)
                elif agent_id == "codex":
                    env.pop("CAGE_CODEX_ACCOUNT_ID", None)
                    env.pop("CAGE_CODEX_SUBJECT", None)
                    env.pop(_agent_account_env_var("codex"), None)
                elif CLI_ID_RE.match(str(agent_id)):
                    env.pop(_agent_account_env_var(str(agent_id)), None)
                continue
            if mode == "default":
                if agent_id == "claude":
                    env["CAGE_CLAUDE_ACCOUNT_ID"] = "default"
                    env.pop("CAGE_CLAUDE_SUBJECT", None)
                elif agent_id == "codex":
                    env["CAGE_CODEX_ACCOUNT_ID"] = "default"
                    env.pop("CAGE_CODEX_SUBJECT", None)
                    env[_agent_account_env_var("codex")] = "default"
                elif CLI_ID_RE.match(str(agent_id)):
                    env[_agent_account_env_var(str(agent_id))] = "default"
                continue
            if agent_id == "claude":
                if guest_id != "default" and not ACCOUNT_ID_RE.match(guest_id):
                    raise ValueError("invalid claude guest_id")
                if agent_id in accounts and not os.access(_claude_account_helper(), os.X_OK):
                    raise ValueError("Claude 账号辅助程序不可用，请更新客机组件")
                if sys.platform == "darwin":
                    shim_prefixes.append(_ensure_macos_claude_shim())
                    if Path("/usr/local/libexec/cage-cli/bin").is_dir():
                        shim_prefixes.append("/usr/local/libexec/cage-cli/bin")
                else:
                    if agent_id in accounts and not os.access("/usr/local/lib/cage-claude-bin/claude", os.X_OK):
                        raise ValueError("Claude 账号启动程序不可用，请更新客机组件")
                    shim_prefixes.append("/usr/local/lib/cage-claude-bin")
                env["CAGE_CLAUDE_ACCOUNT_ID"] = guest_id
                subject = str(binding.get("subject") or "").strip()
                if subject:
                    if len(subject) > 128 or any(ch in subject for ch in ("\x00", "\r", "\n")):
                        raise ValueError("invalid claude subject")
                    env["CAGE_CLAUDE_SUBJECT"] = subject
                else:
                    env.pop("CAGE_CLAUDE_SUBJECT", None)
                if guest_id != "default":
                    claude_cfg = HOME / ".local/share/cage/claude-accounts" / guest_id / "config"
                    claude_cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
            elif agent_id == "codex" and binding.get("codex_native"):
                if guest_id != "default" and not ACCOUNT_ID_RE.match(guest_id):
                    raise ValueError("invalid codex guest_id")
                if agent_id in accounts and (not os.access(_codex_account_helper(), os.X_OK)
                                             or not os.access("/usr/local/lib/cage-codex-bin/codex", os.X_OK)):
                    raise ValueError("Codex 账号启动程序不可用，请更新客机组件")
                shim_prefixes.append("/usr/local/lib/cage-codex-bin")
                env["CAGE_CODEX_ACCOUNT_ID"] = guest_id
                subject = str(binding.get("subject") or "").strip()
                if subject:
                    if len(subject) > 128 or any(ch in subject for ch in ("\x00", "\r", "\n")):
                        raise ValueError("invalid codex subject")
                    env["CAGE_CODEX_SUBJECT"] = subject
                else:
                    env.pop("CAGE_CODEX_SUBJECT", None)
                if guest_id != "default":
                    codex_home_dir = HOME / ".local/share/cage/codex-accounts" / guest_id / "home"
                    codex_home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            else:
                spec = binding.get("spec")
                if isinstance(spec, dict) and spec.get("id"):
                    prep = prepare_session({"spec": spec, "account_id": guest_id})
                    shim_prefixes.append(prep["shim_dir"])
                    env[_agent_account_env_var(spec["id"])] = guest_id

        if include_auto_shims and AUTO_SHIMS_DIR.is_dir():
            shim_prefixes.append(str(AUTO_SHIMS_DIR))

        dedup_prefixes = []
        for p in shim_prefixes:
            if p and p not in dedup_prefixes:
                dedup_prefixes.append(p)
        env["PATH"] = os.pathsep.join([*dedup_prefixes, path_str]) if dedup_prefixes else path_str
        env["T3CODE_HOST"] = "127.0.0.1"
        env["T3CODE_PORT"] = str(port)
        env["T3CODE_NO_BROWSER"] = "1"

        cmd = _build_t3code_command(binary, port, env)
        workspace = str(payload.get("workspace") or "").strip()
        cwd = workspace if workspace and Path(workspace).is_dir() else str(HOME)
        if stop_existing:
            _t3code_stop_locked()
        if _http_responsive("127.0.0.1", port, timeout=0.45):
            raise ValueError(f"T3 Code 端口 {port} 正在被其他服务使用")
        T3CODE_PAIR_FILE.unlink(missing_ok=True)

        handshake_file = T3CODE_ROOT / f".sup-{os.getpid()}-{time.time_ns()}.json"
        sup_cfg = {
            "cmd": cmd,
            "port": port,
            "cwd": cwd,
            "log_file": str(T3CODE_LOG_FILE),
            "pair_file": str(T3CODE_PAIR_FILE),
            "handshake_file": str(handshake_file),
        }
        sup_proc = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), "t3code-supervise"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
        try:
            assert sup_proc.stdin is not None
            sup_proc.stdin.write(json.dumps(sup_cfg, ensure_ascii=False).encode("utf-8"))
            sup_proc.stdin.close()
        except OSError:
            pass

        child_pid = 0
        deadline = time.monotonic() + 12.0
        ready = False
        try:
            while time.monotonic() < deadline:
                if not child_pid and handshake_file.is_file():
                    hs = read_json(handshake_file)
                    if isinstance(hs, dict):
                        if hs.get("error"):
                            raise ValueError(f"T3 Code 启动失败：{hs['error']}")
                        cpid = hs.get("child_pid")
                        if not isinstance(cpid, bool) and isinstance(cpid, int) and cpid > 0:
                            child_pid = cpid
                rc = sup_proc.poll()
                if rc is not None:
                    tail = _redact_t3_log_tail(T3CODE_LOG_FILE)
                    suffix = f"：{tail}" if tail else ""
                    raise ValueError(f"T3 Code 启动失败（退出码 {rc}）{suffix}")
                if child_pid and not _pid_alive(child_pid):
                    try:
                        rc = sup_proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        rc = 1
                    tail = _redact_t3_log_tail(T3CODE_LOG_FILE)
                    suffix = f"：{tail}" if tail else ""
                    raise ValueError(f"T3 Code 启动失败（退出码 {rc}）{suffix}")
                if child_pid and _http_responsive("127.0.0.1", port, timeout=0.45):
                    ready = True
                    break
                time.sleep(0.1)

            if not ready:
                tail = _redact_t3_log_tail(T3CODE_LOG_FILE)
                suffix = f"：{tail}" if tail else ""
                raise ValueError(f"T3 Code 启动超时（端口 {port} 未就绪）{suffix}")

            # Allow supervisor pipe reader a brief window to capture initial pairing URL into pair.once.
            pair_deadline = time.monotonic() + 0.35
            while not _read_pair_once(port) and time.monotonic() < pair_deadline:
                time.sleep(0.05)

            state = {
                "pid": child_pid,
                "pid_identity": _pid_identity(child_pid),
                "supervisor_pid": sup_proc.pid,
                "supervisor_identity": _pid_identity(sup_proc.pid),
                "port": port,
                "version": version,
                "binary": binary,
                "started_at": int(time.time()),
                "bindings_hash": bindings_hash,
                "accounts": accounts,
            }
            atomic_write_json(T3CODE_STATE_FILE, state, mode=0o600)
            return {
                "installed": bool(binary),
                "binary_path": binary,
                "version": version,
                "running": True,
                "pid": child_pid,
                "port": port,
                "has_pair_url": bool(_read_pair_once(port)),
                "accounts": accounts,
            }
        except Exception:
            if child_pid:
                _stop_managed_pid(child_pid, expected_identity=_pid_identity(child_pid), wait_secs=1.5, require_identity=False)
            _stop_managed_pid(sup_proc.pid, expected_identity=_pid_identity(sup_proc.pid), wait_secs=1.0, require_identity=False)
            T3CODE_PAIR_FILE.unlink(missing_ok=True)
            raise
        finally:
            handshake_file.unlink(missing_ok=True)


def _t3code_open_url_locked(payload):
    state = read_json(T3CODE_STATE_FILE)
    default_port = 13773
    if isinstance(state, dict):
        sp = state.get("port")
        if not isinstance(sp, bool) and isinstance(sp, int) and 1024 <= sp <= 65535:
            default_port = sp
    requested_port = _requested_port(payload, default=default_port)

    path_str = enriched_path()
    binary = ""
    if isinstance(state, dict) and isinstance(state.get("binary"), str) and os.path.isfile(state["binary"]):
        binary = state["binary"]
    if not binary:
        binary = shutil.which("t3", path=path_str) or ""

    # 1. Prefer minting a brand-new short-lived pairing URL via `t3 pair` for this browser.
    minted = _mint_t3_pair_url(binary, requested_port, path_str)
    if minted:
        return {"url": minted, "paired_bootstrap": True}

    # 2. Fallback to ephemeral one-time startup pair.once file.
    consume = payload.get("consume", True) if isinstance(payload, dict) else True
    pair_url = _read_pair_once(requested_port)
    if pair_url:
        if consume:
            T3CODE_PAIR_FILE.unlink(missing_ok=True)
        return {"url": pair_url, "paired_bootstrap": True}

    return {"url": f"http://127.0.0.1:{requested_port}/", "paired_bootstrap": False}


def t3code_open_url(payload):
    with _t3code_lifecycle_lock():
        return _t3code_open_url_locked(payload)


def t3code_mint_pair(payload):
    with _t3code_lifecycle_lock():
        return _t3code_open_url_locked(payload)


# ---------------------------------------------------------------------------
# Managed Magpie (yetone/magpie) Guest Lifecycle
# ---------------------------------------------------------------------------

@contextmanager
def _magpie_lifecycle_lock():
    """Serialize all Magpie lifecycle and web key operations."""
    os.umask(0o077)
    MAGPIE_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(MAGPIE_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(MAGPIE_LOCK_FILE, 0o600)
    with os.fdopen(fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _validate_magpie_port(port, label="Magpie 端口"):
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ValueError(f"{label}须在 1024-65535 之间")
    return port


def _requested_magpie_port(payload, key="port", default=MAGPIE_DEFAULT_PORT, label="Magpie 端口"):
    raw = payload.get(key) if isinstance(payload, dict) else None
    if raw is None or raw == "" or raw == 0:
        return _validate_magpie_port(default, label=label)
    if isinstance(raw, bool):
        raise ValueError(f"{label}须在 1024-65535 之间")
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}须在 1024-65535 之间") from exc
    return _validate_magpie_port(port, label=label)


def _read_magpie_web_key():
    try:
        key = MAGPIE_KEY_FILE.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    if MAGPIE_KEY_RE.match(key):
        return key
    return ""


def _ensure_magpie_web_key():
    """Load validated Magpie web auth key or generate a fresh 32-char hex key (0600)."""
    existing = _read_magpie_web_key()
    if existing:
        try:
            os.chmod(MAGPIE_KEY_FILE, 0o600)
        except OSError:
            pass
        return existing
    key = secrets.token_hex(16)
    atomic_write_text(MAGPIE_KEY_FILE, key + "\n", mode=0o600)
    return key


def _read_cached_cli_version(binary, path_str):
    if not binary:
        return ""
    cache = read_json(PROBE_CACHE_FILE, {}) or {}
    if not isinstance(cache, dict):
        cache = {}
    ver, dirty = read_cli_version(binary, ["--version"], path_str, cache)
    if dirty:
        try:
            atomic_write_json(PROBE_CACHE_FILE, cache, mode=0o600)
        except OSError:
            pass
    return ver


def magpie_supervise(cfg):
    """Detached supervisor for `magpie web` with live redaction and 64 KiB log cap."""
    os.umask(0o077)
    cmd = cfg["cmd"]
    cwd = cfg.get("cwd") or str(HOME)
    log_file = Path(cfg.get("log_file") or MAGPIE_LOG_FILE)
    handshake_file = Path(cfg["handshake_file"])

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    logger = _BoundedRedactedLog(log_file, max_bytes=MAGPIE_LOG_MAX_BYTES)
    child = None
    term_state = {"requested": False, "sent": False}

    def forward_term(_signum, _frame):
        term_state["requested"] = True
        if child is not None and not term_state["sent"]:
            term_state["sent"] = True
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except OSError:
                try:
                    child.terminate()
                except OSError:
                    pass

    signal.signal(signal.SIGTERM, forward_term)
    signal.signal(signal.SIGINT, forward_term)

    try:
        child = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        logger.write_raw_line(f"Failed to start magpie: {exc}")
        logger.close()
        try:
            atomic_write_json(handshake_file, {"error": str(exc), "supervisor_pid": os.getpid()}, mode=0o600)
        except OSError:
            pass
        return 1

    if term_state["requested"] and not term_state["sent"]:
        forward_term(signal.SIGTERM, None)

    try:
        atomic_write_json(
            handshake_file,
            {"child_pid": child.pid, "supervisor_pid": os.getpid()},
            mode=0o600,
        )
    except OSError:
        pass

    try:
        assert child.stdout is not None
        secret_key = os.environ.get("MAGPIE_WEB_KEY", "")
        while True:
            raw = child.stdout.readline(65536)
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace")
            if secret_key and secret_key in line:
                logger.write_raw_line("[REDACTED]\n")
                continue
            logger.write_raw_line(line)
    finally:
        if child.stdout is not None:
            try:
                child.stdout.close()
            except OSError:
                pass
        rc = child.wait()
        logger.close()
    return rc if isinstance(rc, int) else 0


def magpie_status(payload):
    requested_port = _requested_magpie_port(payload, key="port", default=MAGPIE_DEFAULT_PORT)
    gateway_port = _requested_magpie_port(
        payload, key="gateway_port", default=MAGPIE_DEFAULT_GATEWAY_PORT, label="Magpie Gateway 端口"
    )
    path_str = enriched_path()
    binary = shutil.which("magpie", path=path_str) or ""
    version = _read_cached_cli_version(binary, path_str) if binary else ""
    state = read_json(MAGPIE_STATE_FILE)
    running = False
    pid = 0
    if isinstance(state, dict):
        cand_pid = state.get("pid")
        cand_port = state.get("port")
        cand_ident = str(state.get("pid_identity") or "")
        if (
            not isinstance(cand_pid, bool)
            and isinstance(cand_pid, int)
            and cand_pid > 0
            and not isinstance(cand_port, bool)
            and isinstance(cand_port, int)
            and cand_port == requested_port
            and _pid_matches(cand_pid, cand_ident)
            and _http_responsive("127.0.0.1", requested_port, timeout=0.45)
        ):
            running = True
            pid = cand_pid
    gateway_running = _http_responsive("127.0.0.1", gateway_port, timeout=0.35)
    return {
        "installed": bool(binary),
        "binary_path": binary,
        "version": version,
        "running": running,
        "pid": pid if running else 0,
        "port": requested_port,
        "gateway_port": gateway_port,
        "gateway_running": gateway_running,
        "gateway_only": bool(state.get("gateway_only")) if running and isinstance(state, dict) else False,
    }


def magpie_install(payload):
    path_str = enriched_path()
    curl = shutil.which("curl", path=path_str)
    if not curl:
        raise ValueError("环境中未找到 curl")
    (HOME / ".local/bin").mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["MAGPIE_BIN"] = str(HOME / ".local/bin")
    env["PATH"] = path_str
    script_url = "https://usemagpie.ai/install.sh"
    print("Downloading official Magpie installer from usemagpie.ai...", flush=True)
    with tempfile.NamedTemporaryFile(prefix="cage-magpie-install-", suffix=".sh", delete=False) as tmp:
        script_path = tmp.name
    try:
        dl = subprocess.run(
            [curl, "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2", "-fsSL", "--connect-timeout", "20", "-o", script_path, script_url],
            env=env, stdin=subprocess.DEVNULL,
        )
        if dl.returncode != 0:
            raise ValueError(f"下载 Magpie 安装脚本失败（curl 退出码 {dl.returncode}）")
        install_cmd = ["/bin/sh", script_path] if sys.platform == "darwin" else ["/bin/sh", script_path, "--tui"]
        res = subprocess.run(install_cmd, env=env, stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            raise ValueError(f"Magpie 安装脚本执行失败（退出码 {res.returncode}）")
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass

    try:
        PROBE_CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    refreshed_path = enriched_path()
    binary = shutil.which("magpie", path=refreshed_path)
    if not binary:
        raise ValueError("安装完成但未在 PATH 中找到 magpie 命令，请检查安装日志")
    version, _ = read_cli_version(binary, ["--version"], refreshed_path, {})
    return {"installed": True, "binary_path": binary, "version": version}


def _magpie_stop_locked(requested_port=None):
    state = read_json(MAGPIE_STATE_FILE)
    if isinstance(state, dict):
        state_port = state.get("port")
        if (
            requested_port is not None
            and not isinstance(state_port, bool)
            and isinstance(state_port, int)
            and state_port != requested_port
        ):
            return {"running": False, "skipped_port_mismatch": True}
        sup_pid = state.get("supervisor_pid")
        sup_ident = str(state.get("supervisor_identity") or "")
        pid = state.get("pid")
        pid_ident = str(state.get("pid_identity") or "")
        has_sup = not isinstance(sup_pid, bool) and isinstance(sup_pid, int) and sup_pid > 0
        has_pid = not isinstance(pid, bool) and isinstance(pid, int) and pid > 0
        if has_sup:
            sup_st = _pid_state(sup_pid, sup_ident)
            if sup_st == "unknown":
                raise ValueError(f"无法验证 Magpie 守护进程 ({sup_pid}) 身份，已保留运行状态文件")
            if sup_st == "matched":
                try:
                    os.kill(sup_pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    s_done = _pid_state(sup_pid, sup_ident) in ("gone", "mismatch")
                    p_done = (not has_pid) or (_pid_state(pid, pid_ident) in ("gone", "mismatch"))
                    if s_done and p_done:
                        break
                    time.sleep(0.08)
        if has_pid:
            pid_st = _pid_state(pid, pid_ident)
            if pid_st == "unknown":
                raise ValueError(f"无法验证 Magpie 进程 ({pid}) 身份，已保留运行状态文件")
            if pid_st == "matched":
                if not _stop_managed_pid(pid, expected_identity=pid_ident, wait_secs=1.5):
                    raise ValueError(f"Magpie 进程 ({pid}) 未能终止，已保留运行状态文件")
        if has_sup:
            sup_st = _pid_state(sup_pid, sup_ident)
            if sup_st == "unknown":
                raise ValueError(f"无法验证 Magpie 守护进程 ({sup_pid}) 身份，已保留运行状态文件")
            if sup_st == "matched":
                if not _stop_managed_pid(sup_pid, expected_identity=sup_ident, wait_secs=1.0):
                    raise ValueError(f"Magpie 守护进程 ({sup_pid}) 未能终止，已保留运行状态文件")
    MAGPIE_STATE_FILE.unlink(missing_ok=True)
    return {"running": False}


def magpie_stop(payload=None):
    req_port = None
    if isinstance(payload, dict) and payload.get("port") not in (None, "", 0):
        req_port = _requested_magpie_port(payload, key="port", default=MAGPIE_DEFAULT_PORT)
    with _magpie_lifecycle_lock():
        return _magpie_stop_locked(requested_port=req_port)


def magpie_uninstall(payload=None):
    with _magpie_lifecycle_lock():
        _magpie_stop_locked()
        path_str = enriched_path()
        binary = shutil.which("magpie", path=path_str) or ""
        if binary:
            env = os.environ.copy()
            env["PATH"] = path_str
            try:
                res = subprocess.run(
                    [binary, "uninstall", "--yes", "--keep-data"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if res.stdout:
                    print(res.stdout, end="", flush=True)
                if res.stderr:
                    print(res.stderr, end="", file=sys.stderr, flush=True)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"magpie uninstall helper exited with error: {exc}", file=sys.stderr, flush=True)
        local_bin = HOME / ".local/bin/magpie"
        if local_bin.is_file() or local_bin.is_symlink():
            try:
                local_bin.unlink(missing_ok=True)
            except OSError:
                pass
        if sys.platform == "darwin":
            for app_name in ("Magpie.app", "magpie.app"):
                user_app = HOME / "Applications" / app_name
                try:
                    if user_app.is_symlink():
                        user_app.unlink(missing_ok=True)
                    elif user_app.is_dir():
                        shutil.rmtree(user_app, ignore_errors=True)
                except OSError:
                    pass
        MAGPIE_STATE_FILE.unlink(missing_ok=True)
        try:
            PROBE_CACHE_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        remaining = shutil.which("magpie", path=enriched_path()) or ""
        if remaining:
            raise ValueError(f"检测到系统路径仍存在 magpie（{remaining}），未能完全卸载，请手动移除")
    return {"installed": False, "running": False}


def magpie_start(payload, restart=False):
    port = _requested_magpie_port(payload, key="port", default=MAGPIE_DEFAULT_PORT)
    gateway_port = _requested_magpie_port(
        payload, key="gateway_port", default=MAGPIE_DEFAULT_GATEWAY_PORT, label="Magpie Gateway 端口"
    )
    if port == gateway_port:
        raise ValueError(f"Magpie Web 端口 ({port}) 不能与 Gateway 端口 ({gateway_port}) 冲突")
    gateway_only = bool(payload.get("gateway_only")) if isinstance(payload, dict) else False

    with _magpie_lifecycle_lock():
        path_str = enriched_path()
        binary = shutil.which("magpie", path=path_str)
        if not binary:
            raise ValueError("未找到 magpie 命令，请先安装 Magpie")
        version = _read_cached_cli_version(binary, path_str)

        existing = read_json(MAGPIE_STATE_FILE)
        if restart:
            _magpie_stop_locked()
        elif isinstance(existing, dict):
            old_pid = existing.get("pid")
            old_pid_ident = str(existing.get("pid_identity") or "")
            old_sup = existing.get("supervisor_pid")
            old_sup_ident = str(existing.get("supervisor_identity") or "")
            old_port = existing.get("port")
            old_gw_only = bool(existing.get("gateway_only"))
            if (
                not isinstance(old_pid, bool)
                and isinstance(old_pid, int)
                and old_port == port
                and old_gw_only == gateway_only
                and _pid_matches(old_pid, old_pid_ident)
                and _http_responsive("127.0.0.1", port, timeout=0.45)
            ):
                return {
                    "installed": bool(binary),
                    "binary_path": binary,
                    "version": version,
                    "running": True,
                    "pid": old_pid,
                    "port": port,
                    "gateway_port": gateway_port,
                    "gateway_running": _http_responsive("127.0.0.1", gateway_port, timeout=0.35),
                    "gateway_only": gateway_only,
                }
            if (
                (not isinstance(old_pid, bool) and isinstance(old_pid, int) and _pid_matches(old_pid, old_pid_ident))
                or (not isinstance(old_sup, bool) and isinstance(old_sup, int) and _pid_matches(old_sup, old_sup_ident))
            ):
                _magpie_stop_locked()

        os.umask(0o077)
        MAGPIE_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        web_key = _ensure_magpie_web_key()

        env = os.environ.copy()
        for k in list(env):
            if k.startswith("CAGE_CLI_ACCOUNT_"):
                env.pop(k, None)
        for k in (
            "CAGE_CLAUDE_ACCOUNT_ID", "CAGE_CLAUDE_SUBJECT",
            "CAGE_CODEX_ACCOUNT_ID", "CAGE_CODEX_SUBJECT",
            "CAGE_CLI_ACCOUNT_ID", "CAGE_CLI_ID", "CAGE_ORCA_SHIM_DIR",
            "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_CLI_HOME",
        ):
            env.pop(k, None)
        env["PATH"] = path_str
        env["MAGPIE_WEB_KEY"] = web_key

        cmd = [binary, "web", "--addr", f"127.0.0.1:{port}", "--no-open"]
        if gateway_only:
            cmd.append("--gateway")
        workspace = str(payload.get("workspace") or "").strip() if isinstance(payload, dict) else ""
        cwd = workspace if workspace and Path(workspace).is_dir() else str(HOME)

        handshake_file = MAGPIE_ROOT / f".sup-{os.getpid()}-{time.time_ns()}.json"
        sup_cfg = {
            "cmd": cmd,
            "cwd": cwd,
            "log_file": str(MAGPIE_LOG_FILE),
            "handshake_file": str(handshake_file),
        }
        sup_proc = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), "magpie-supervise"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
        try:
            assert sup_proc.stdin is not None
            sup_proc.stdin.write(json.dumps(sup_cfg, ensure_ascii=False).encode("utf-8"))
            sup_proc.stdin.close()
        except OSError:
            pass

        child_pid = 0
        deadline = time.monotonic() + 12.0
        ready = False
        try:
            while time.monotonic() < deadline:
                if not child_pid and handshake_file.is_file():
                    hs = read_json(handshake_file)
                    if isinstance(hs, dict):
                        if hs.get("error"):
                            raise ValueError(f"Magpie 启动失败：{hs['error']}")
                        cpid = hs.get("child_pid")
                        if not isinstance(cpid, bool) and isinstance(cpid, int) and cpid > 0:
                            child_pid = cpid
                rc = sup_proc.poll()
                if rc is not None:
                    tail = _redact_t3_log_tail(MAGPIE_LOG_FILE)
                    suffix = f"：{tail}" if tail else ""
                    raise ValueError(f"Magpie 启动失败（退出码 {rc}）{suffix}")
                if child_pid and not _pid_alive(child_pid):
                    try:
                        rc = sup_proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        rc = 1
                    tail = _redact_t3_log_tail(MAGPIE_LOG_FILE)
                    suffix = f"：{tail}" if tail else ""
                    raise ValueError(f"Magpie 启动失败（退出码 {rc}）{suffix}")
                if child_pid and _http_responsive("127.0.0.1", port, timeout=0.45):
                    ready = True
                    break
                time.sleep(0.1)

            if not ready:
                if child_pid:
                    _stop_managed_pid(child_pid, expected_identity=_pid_identity(child_pid), wait_secs=1.5, require_identity=False)
                _stop_managed_pid(sup_proc.pid, expected_identity=_pid_identity(sup_proc.pid), wait_secs=1.0, require_identity=False)
                tail = _redact_t3_log_tail(MAGPIE_LOG_FILE)
                suffix = f"：{tail}" if tail else ""
                raise ValueError(f"Magpie 启动超时（端口 {port} 未就绪）{suffix}")

            state = {
                "pid": child_pid,
                "pid_identity": _pid_identity(child_pid),
                "supervisor_pid": sup_proc.pid,
                "supervisor_identity": _pid_identity(sup_proc.pid),
                "port": port,
                "gateway_port": gateway_port,
                "gateway_only": gateway_only,
                "version": version,
                "binary": binary,
                "started_at": int(time.time()),
            }
            atomic_write_json(MAGPIE_STATE_FILE, state, mode=0o600)
            return {
                "installed": bool(binary),
                "binary_path": binary,
                "version": version,
                "running": True,
                "pid": child_pid,
                "port": port,
                "gateway_port": gateway_port,
                "gateway_running": _http_responsive("127.0.0.1", gateway_port, timeout=0.35),
                "gateway_only": gateway_only,
            }
        finally:
            handshake_file.unlink(missing_ok=True)


def magpie_open_url(payload):
    with _magpie_lifecycle_lock():
        state = read_json(MAGPIE_STATE_FILE)
        default_port = MAGPIE_DEFAULT_PORT
        if isinstance(state, dict):
            sp = state.get("port")
            if not isinstance(sp, bool) and isinstance(sp, int) and 1024 <= sp <= 65535:
                default_port = sp
        requested_port = _requested_magpie_port(payload, key="port", default=default_port)
        key = _read_magpie_web_key()
        if key:
            return {"url": f"http://127.0.0.1:{requested_port}/?k={key}", "authenticated": True}
        return {"url": f"http://127.0.0.1:{requested_port}/", "authenticated": False}


# ---------------------------------------------------------------------------
# Herdr: herdr-core (hc), the environment's one terminal store
# ---------------------------------------------------------------------------
#
# Cage's terminals are hc terminals, so every hc client in the environment
# (the Herdr app through hc connect, hc in a shell) sees them, and Cage lists
# the others. Every hc command starts the core when it is down; whatever only
# looks (status, list, close, the attach loop) first checks the core's socket
# and never starts it. Only opening a terminal does.

HERDR_RELEASES = "https://releases.herdr.dev"
HC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
HC_ADDRESS_RE = re.compile(r"^t[0-9a-z]{1,15}$")
HC_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HC_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
HC_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
HERDR_LIST_MAX = 64
HERDR_HISTORY_LINES = 1000
HERDR_LABEL_KEYS = ("cage", "cage.project", "cage.kind", "cage.title")


@contextmanager
def _herdr_lifecycle_lock():
    """Serialize core start, terminal creation and install."""
    os.umask(0o077)
    HERDR_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(HERDR_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(HERDR_LOCK_FILE, 0o600)
    with os.fdopen(fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _hc_binary(path_str=None):
    """herdr-core itself. A bare hc on PATH may be another program
    (herbstluftwm ships one), so Cage never runs hc by that name."""
    local = HOME / ".local/bin/herdr-core"
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which("herdr-core", path=path_str or enriched_path()) or ""


def _hc_env(path_str):
    env = os.environ.copy()
    env["PATH"] = path_str
    # Cage's terminals have no parent, never the hc terminal this runs in.
    env.pop("HC_TERMINAL_ID", None)
    return env


def _hc_version(binary, env=None):
    """The version a working herdr-core reports ("hc 0.1.22"), or ""."""
    if not binary:
        return ""
    try:
        res = subprocess.run([binary, "--version"], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = (res.stdout or "").strip()
    if res.returncode != 0 or not out.startswith("hc "):
        return ""
    version = out[3:].split()[0] if out[3:].split() else ""
    return version if HC_VERSION_RE.match(version) else ""


def _hc_text(value, limit=120):
    """A guest-written string made safe to show: no control or format
    characters, at most limit characters."""
    if not isinstance(value, str):
        return ""
    clean = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co"))
    return clean.strip()[:limit]


def _hc_core_socket():
    """Where the running core listens, read from its lock file; "" when
    unknown. Unknown counts as not running: nothing here starts a core."""
    explicit = os.environ.get("HC_SOCKET", "")
    if explicit.startswith("/"):
        return explicit
    session = os.environ.get("HC_SESSION") or "default"
    if not HC_SESSION_RE.match(session):
        return ""
    roots = []
    xdg = os.environ.get("XDG_STATE_HOME", "")
    if xdg.startswith("/"):
        roots.append(Path(xdg))
    roots.append(HOME / ".local/state")
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime_dir.startswith("/"):
        roots.append(Path(runtime_dir))  # in case a Linux core keeps its lock there
    for root in roots:
        try:
            with open(root / "herdr-core" / session / "core.lock", "rb") as f:
                text = f.read(4096).decode("utf-8", "replace").strip()
        except OSError:
            continue
        line = text.splitlines()[0].strip() if text else ""
        if line.startswith("/"):
            return line
    return ""


def _hc_core_running(timeout=0.3):
    path = _hc_core_socket()
    if not path:
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(timeout)
    try:
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _hc_json(binary, args, env, timeout=3.0):
    """Runs herdr-core; (exit code, its JSON object or None)."""
    try:
        res = subprocess.run([binary, *args], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return -1, None
    text = (res.stdout or "").strip() or (res.stderr or "").strip()
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    return res.returncode, data if isinstance(data, dict) else None


def _hc_error(data, fallback):
    err = data.get("error") if isinstance(data, dict) else None
    message = _hc_text(err.get("message"), 200) if isinstance(err, dict) else ""
    return f"{fallback}：{message}" if message else fallback


def _hc_rpc(binary, env, requests, timeout=3.0):
    """Sends JSON-RPC requests through hc connect, one line each; results by id."""
    lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i + 1, "method": m, "params": p}) + "\n"
                    for i, (m, p) in enumerate(requests))
    try:
        res = subprocess.run([binary, "connect"], env=env, input=lines, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    results = {}
    for line in (res.stdout or "").splitlines()[:16]:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and isinstance(msg.get("id"), int) and isinstance(msg.get("result"), dict):
            results[msg["id"]] = msg["result"]
    return results


def _hc_live_count(binary, env):
    rc, st = _hc_json(binary, ["server", "status", "--json"], env, timeout=3.0)
    live = st.get("live") if rc == 0 and st else None
    return live if isinstance(live, int) and live > 0 else 0


def _herdr_legacy_binary():
    """The Herdr TUI (herdr) Cage 0.1.21 installed into ~/.local/bin."""
    local = HOME / ".local/bin/herdr"
    return str(local) if local.is_file() and os.access(local, os.X_OK) else ""


def herdr_status(payload=None):
    path_str = enriched_path()
    binary = _hc_binary(path_str)
    version = _read_cached_cli_version(binary, path_str) if binary else ""
    running = bool(binary) and _hc_core_running()
    live, linger = 0, None
    if running:
        rc, st = _hc_json(binary, ["server", "status", "--json"], _hc_env(path_str), timeout=2.0)
        if rc == 0 and st:
            if isinstance(st.get("live"), int):
                live = max(0, st["live"])
            if isinstance(st.get("version"), str) and HC_VERSION_RE.match(st["version"]):
                version = st["version"]
            if isinstance(st.get("keeps_running_after_logout"), bool):
                linger = st["keeps_running_after_logout"]
    return {
        "installed": bool(binary and version),
        "binary_path": binary,
        "version": version,
        "server_running": running,
        "terminals_count": live,
        "keeps_running_after_logout": linger,
        "legacy_installed": bool(_herdr_legacy_binary()),
    }


def _herdr_fetch(curl, url, dest, env, max_time=300):
    res = subprocess.run(
        [curl, "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2", "-fsSL",
         "--connect-timeout", "20", "--max-time", str(max_time), "-o", str(dest), url],
        env=env, stdin=subprocess.DEVNULL,
    )
    if res.returncode != 0:
        raise ValueError(f"下载失败（curl 退出码 {res.returncode}）：{url}")


def _hc_newer(candidate, current):
    def parts(version):
        try:
            return tuple(int(x) for x in re.split(r"[-+]", version, maxsplit=1)[0].split("."))
        except ValueError:
            return ()
    return parts(candidate) > parts(current)


def _hc_link_hc(path_str):
    """hc beside herdr-core, only when no hc exists (the official rule)."""
    link = HOME / ".local/bin/hc"
    if not (HOME / ".local/bin/herdr-core").exists() or link.exists() or link.is_symlink():
        return
    if shutil.which("hc", path=path_str):
        return
    try:
        link.symlink_to("herdr-core")
    except OSError:
        pass


def _herdr_install_linux(existing, current, path_str, env):
    """The release build for this machine, checked against the SHA-256 the
    release manifest publishes, as the official install.sh does."""
    machine = os.uname().machine.lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine)
    if not arch:
        raise ValueError(f"herdr-core 没有适用于 {machine} 的版本")
    target = f"linux-{arch}"
    curl = shutil.which("curl", path=path_str)
    if not curl:
        raise ValueError("环境中未找到 curl")
    bin_dir = HOME / ".local/bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cage-herdr-core-") as tmp:
        manifest_file = Path(tmp) / "manifest.json"
        print(f"Reading the herdr-core release manifest from {HERDR_RELEASES}...", flush=True)
        _herdr_fetch(curl, HERDR_RELEASES + "/core/latest.json", manifest_file, env, max_time=60)
        try:
            if manifest_file.stat().st_size > 1 << 20:
                raise ValueError("manifest too large")
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            entry = manifest["targets"][target]
            url, want, version = entry["url"], entry["sha256"], manifest["version"]
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError(f"herdr-core 发布清单里没有 {target} 的版本") from None
        if not (isinstance(url, str) and url.startswith(HERDR_RELEASES + "/core/") and url.endswith(".tar.gz")
                and not any(ch in url for ch in "?#") and isinstance(want, str) and HC_SHA256_RE.match(want)
                and isinstance(version, str) and HC_VERSION_RE.match(version)):
            raise ValueError("herdr-core 发布清单格式不正确")
        if existing and current and not _hc_newer(version, current):
            print(f"herdr-core {current} is current.", flush=True)
            return
        archive = Path(tmp) / "herdr-core.tar.gz"
        print(f"Downloading herdr-core {version} ({target})...", flush=True)
        _herdr_fetch(curl, url, archive, env)
        digest = hashlib.sha256()
        with open(archive, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() != want:
            raise ValueError("下载的 herdr-core 校验失败（SHA-256 与官方发布清单不一致），请重试")
        print("SHA-256 matches the release manifest.", flush=True)
        staged = bin_dir / "herdr-core.staged"
        try:
            with tarfile.open(archive, "r:gz") as tar:
                member = tar.getmember("herdr-core")
                if not member.isfile() or member.size > 256 << 20:
                    raise ValueError("bad member")
                src = tar.extractfile(member)
                with open(staged, "wb") as out:
                    shutil.copyfileobj(src, out)
            os.chmod(staged, 0o755)
            if not _hc_version(str(staged), env):
                raise ValueError("下载的 herdr-core 无法在此环境运行")
            local = bin_dir / "herdr-core"
            if existing and Path(existing) == local:
                # The planned swap keeps running terminals alive.
                res = subprocess.run([existing, "update", "--from", str(staged)], env=env,
                                     stdin=subprocess.DEVNULL, timeout=120)
                if res.returncode != 0:
                    raise ValueError("herdr-core 更新失败，请查看操作详情")
            else:
                os.replace(staged, local)
        except (KeyError, OSError) as exc:
            raise ValueError(f"herdr-core 安装包无法解开：{exc}") from None
        finally:
            staged.unlink(missing_ok=True)
        print(f"herdr-core {version} installed into {bin_dir}.", flush=True)


def _herdr_install_official(path_str, env):
    """macOS: the official installer, which checks the SHA-256 and the
    release's code signature and installs Herdr Core.app."""
    curl = shutil.which("curl", path=path_str)
    if not curl:
        raise ValueError("环境中未找到 curl")
    with tempfile.TemporaryDirectory(prefix="cage-herdr-core-") as tmp:
        script = Path(tmp) / "install.sh"
        print("Downloading the official herdr-core installer from releases.herdr.dev...", flush=True)
        _herdr_fetch(curl, HERDR_RELEASES + "/core/install.sh", script, env, max_time=60)
        res = subprocess.run(["/bin/sh", str(script)], env={**env, "HC_INSTALL_DIR": str(HOME / ".local/bin")},
                             stdin=subprocess.DEVNULL, timeout=600)
        if res.returncode != 0:
            raise ValueError(f"herdr-core 官方安装脚本执行失败（退出码 {res.returncode}）")


def herdr_install(payload=None):
    """Installs herdr-core, or keeps the working one already here (the
    Herdr app may have put it there). update asks for a newer release."""
    update = isinstance(payload, dict) and payload.get("update") is True
    with _herdr_lifecycle_lock():
        path_str = enriched_path()
        env = _hc_env(path_str)
        existing = _hc_binary(path_str)
        current = _hc_version(existing, env)
        if existing and current and not update:
            print(f"herdr-core {current} is already installed at {existing}; using it.", flush=True)
            _hc_link_hc(path_str)
            return {"installed": True, "binary_path": existing, "version": current, "reused": True}
        if sys.platform == "darwin":
            _herdr_install_official(path_str, env)
        elif sys.platform.startswith("linux"):
            _herdr_install_linux(existing if current else "", current, path_str, env)
        else:
            raise ValueError("herdr-core 目前只支持 Linux 与 macOS 环境")
        try:
            PROBE_CACHE_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        refreshed = enriched_path()
        _hc_link_hc(refreshed)
        binary = _hc_binary(refreshed)
        version = _hc_version(binary, env)
        if not version:
            raise ValueError("安装完成但 herdr-core 无法运行，请查看安装日志")
        return {"installed": True, "binary_path": binary, "version": version, "reused": False}


def herdr_uninstall(payload=None):
    """Removes the herdr-core in ~/.local/bin (one a package manager owns
    stays). Its state and config stay. Refuses while terminals run, unless
    forced: stopping the core ends them."""
    force = isinstance(payload, dict) and payload.get("force") is True
    with _herdr_lifecycle_lock():
        path_str = enriched_path()
        env = _hc_env(path_str)
        binary = _hc_binary(path_str)
        if binary and _hc_core_running():
            live = _hc_live_count(binary, env)
            if live and not force:
                raise ValueError(f"Herdr 里还有 {live} 个终端在运行，卸载会结束它们")
            _hc_json(binary, ["server", "stop", "--json"], env, timeout=10)
        local = HOME / ".local/bin/herdr-core"
        link = HOME / ".local/bin/hc"
        try:
            if link.is_symlink() and (os.readlink(link) == "herdr-core" or link.resolve() == local.resolve()):
                link.unlink()
        except OSError:
            pass
        try:
            if local.is_file() or local.is_symlink():
                local.unlink()
        except OSError:
            pass
        try:
            PROBE_CACHE_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return {"installed": bool(_hc_binary(enriched_path())), "server_running": False}


def herdr_start(payload=None):
    with _herdr_lifecycle_lock():
        path_str = enriched_path()
        binary = _hc_binary(path_str)
        if not binary:
            raise ValueError("未找到 herdr-core，请先安装 Herdr")
        if not _hc_core_running():
            rc, data = _hc_json(binary, ["server", "start", "--json"], _hc_env(path_str), timeout=10)
            if rc != 0:
                raise ValueError(_hc_error(data, "Herdr 服务没有启动"))
    return herdr_status({})


def herdr_stop(payload=None):
    """Stopping the core ends every program in it, so it refuses while
    terminals run unless forced."""
    force = isinstance(payload, dict) and payload.get("force") is True
    with _herdr_lifecycle_lock():
        path_str = enriched_path()
        binary = _hc_binary(path_str)
        if binary and _hc_core_running():
            env = _hc_env(path_str)
            live = _hc_live_count(binary, env)
            if live and not force:
                raise ValueError(f"Herdr 里还有 {live} 个终端在运行，停止服务会结束它们")
            _hc_json(binary, ["server", "stop", "--json"], env, timeout=10)
    return herdr_status({})


def herdr_restart(payload=None):
    """hc server restart keeps programs running; viewers re-attach."""
    with _herdr_lifecycle_lock():
        path_str = enriched_path()
        binary = _hc_binary(path_str)
        if not binary:
            raise ValueError("未找到 herdr-core，请先安装 Herdr")
        action = "restart" if _hc_core_running() else "start"
        rc, data = _hc_json(binary, ["server", action, "--json"], _hc_env(path_str), timeout=20)
        if rc != 0:
            raise ValueError(_hc_error(data, "Herdr 服务没有重启"))
    return herdr_status({})


def herdr_list(payload=None):
    """This machine's live hc terminals, for Cage's terminal list. Never
    starts the core; at most HERDR_LIST_MAX entries; strings cleaned."""
    path_str = enriched_path()
    binary = _hc_binary(path_str)
    if not binary or not _hc_core_running():
        return {"running": False, "terminals": []}
    results = _hc_rpc(binary, _hc_env(path_str), [("terminal.list", {})])
    listed = results.get(1)
    if not isinstance(listed, dict) or not isinstance(listed.get("terminals"), list):
        raise ValueError("无法读取 Herdr 终端列表")
    out = []
    for item in listed["terminals"]:
        if not isinstance(item, dict) or item.get("state") != "live":
            continue
        address = item.get("address")
        # Another machine's terminal (machine/t7) is never listed or opened.
        if not isinstance(address, str) or not HC_ADDRESS_RE.match(address):
            continue
        name = item.get("name")
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        argv = item.get("argv") if isinstance(item.get("argv"), list) else []
        program = argv[0] if argv and isinstance(argv[0], str) else ""
        created = item.get("created_ms")
        out.append({
            "address": address,
            "name": name if isinstance(name, str) and HC_NAME_RE.match(name) else "",
            "title": _hc_text(item.get("title")),
            "program": _hc_text(program.rsplit("/", 1)[-1], 64),
            "cwd": _hc_text(item.get("cwd"), 1024),
            "created_ms": created if isinstance(created, int) and created > 0 else 0,
            "labels": {k: _hc_text(labels[k]) for k in HERDR_LABEL_KEYS if isinstance(labels.get(k), str)},
        })
        if len(out) >= HERDR_LIST_MAX:
            break
    return {"running": True, "terminals": out}


def _hc_target(value):
    target = str(value or "").strip()
    return target if HC_NAME_RE.match(target) or HC_ADDRESS_RE.match(target) else ""


def herdr_close(payload=None):
    """Ends a terminal Cage closed: kill, then rm. A core that is down is
    left down; its terminals ended with it."""
    target = _hc_target(payload.get("terminal") if isinstance(payload, dict) else "")
    if not target:
        raise ValueError("Herdr 终端名称无效")
    path_str = enriched_path()
    binary = _hc_binary(path_str)
    if not binary or not _hc_core_running():
        return {"closed": False, "running": False}
    env = _hc_env(path_str)
    rc_kill, _ = _hc_json(binary, ["kill", "--json", "--", target], env, timeout=10)
    rc_rm, _ = _hc_json(binary, ["rm", "--json", "--", target], env, timeout=5)
    return {"closed": rc_kill == 0 and rc_rm == 0, "running": True}


def herdr_legacy_status(payload=None):
    """The Herdr TUI from Cage 0.1.21: whether it runs and how many panes it
    holds. Every pane holds at least a shell, so any pane is a running
    program; a count it cannot read counts as running programs."""
    binary = _herdr_legacy_binary()
    if not binary:
        return {"installed": False, "server_running": False, "panes": 0, "busy": False}
    path_str = enriched_path()
    env = os.environ.copy()
    env["PATH"] = path_str
    running = _herdr_server_running(binary, env, timeout=2.0)
    panes = 0
    busy = False
    if running:
        resp = _herdr_run_json(binary, ["pane", "list"], env, timeout=2.0)
        result = resp.get("result") if isinstance(resp, dict) else None
        items = result.get("panes") if isinstance(result, dict) else None
        if isinstance(items, list):
            panes = len(items)
            busy = panes > 0
        else:
            busy = True
    return {
        "installed": True,
        "binary_path": binary,
        "version": _read_cached_cli_version(binary, path_str),
        "server_running": running,
        "panes": panes,
        "busy": busy,
    }


def herdr_legacy_uninstall(payload=None):
    """Stops the Herdr TUI server when it holds no panes (or when forced) and
    removes ~/.local/bin/herdr; ~/.config/herdr stays."""
    force = isinstance(payload, dict) and payload.get("force") is True
    status = herdr_legacy_status({})
    if not status["installed"]:
        return status
    if status["busy"] and not force:
        raise ValueError(f"旧版 Herdr 里还有 {status['panes'] or '一些'} 个终端在运行，卸载会结束它们")
    binary = status["binary_path"]
    if status["server_running"]:
        env = os.environ.copy()
        env["PATH"] = enriched_path()
        try:
            subprocess.run([binary, "server", "stop"], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        Path(binary).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        PROBE_CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return herdr_legacy_status({})


def _herdr_run_json(binary, args, env, timeout=2.0):
    try:
        res = subprocess.run(
            [binary, *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    out = (res.stdout or "").strip()
    if not out:
        return None
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else None
    except ValueError:
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        return data
                except ValueError:
                    continue
        return None


def _herdr_server_running(binary, env, timeout=2.0):
    data = _herdr_run_json(binary, ["status", "server", "--json"], env, timeout=timeout)
    if not isinstance(data, dict):
        return False
    if data.get("running") is True or str(data.get("status") or "").lower() == "running":
        return True
    result = data.get("result")
    if isinstance(result, dict):
        if result.get("running") is True or str(result.get("status") or "").lower() == "running":
            return True
    return False


def _herdr_fallback_exec(shell, workspace, inner_cmd):
    target = workspace if workspace and Path(workspace).is_dir() else str(HOME)
    try:
        os.chdir(target)
    except OSError:
        pass
    if not (shell and os.path.isfile(shell) and os.access(shell, os.X_OK)):
        if sys.platform == "darwin" and os.path.isfile("/bin/zsh"):
            shell = "/bin/zsh"
        elif os.path.isfile("/bin/bash"):
            shell = "/bin/bash"
        else:
            shell = "/bin/sh"
    if inner_cmd:
        os.execv(shell, [shell, "-c", inner_cmd])
    os.execv(shell, [shell, "-l"])


# The viewer: hc attach, again whenever it returns while the terminal still
# lives (ctrl+\ detaches hc attach; a core restart ends its streams), so a
# Cage tab never turns into a dead or detached screen. It stops when the core
# is gone (no attach restarts it), the terminal finished, or attach keeps
# failing at once.
HERDR_ATTACH_LOOP = r'''hc=$1 t=$2 h=$3 sock=$4 n=0 since=$(date +%s)
while :; do
  "$hc" attach --history "$h" -- "$t"
  if [ -n "$sock" ] && [ ! -S "$sock" ]; then exit 0; fi
  case $("$hc" get --json -- "$t" 2>/dev/null) in
    *'"state":"live"'* | *'"state": "live"'*) ;;
    *) exit 0 ;;
  esac
  now=$(date +%s)
  if [ $((now - since)) -ge 10 ]; then since=$now n=0; fi
  n=$((n + 1))
  if [ "$n" -gt 5 ]; then exit 0; fi
done
'''


def _herdr_exec_viewer(binary, target, env, workspace, history):
    try:
        os.chdir(workspace)
    except OSError:
        pass
    os.execve("/bin/sh", ["/bin/sh", "-c", HERDR_ATTACH_LOOP, "cage-herdr-attach",
                          binary, target, str(history), _hc_core_socket()], env)


def _herdr_label(value, limit=64):
    return _hc_text(value, limit).replace("\n", " ")


# What hc runs first in a Cage terminal (herdr_attach). hc starts programs
# in the core's environment, which another hc client or a user service may
# have started with a different one: this takes the environment, folder and
# command herdr-attach saw from their private file, deletes it, keeps only
# hc's own HC_* variables for this terminal, and becomes the command the
# plain path would run. Small on purpose: python -I -S runs it before the
# terminal's first byte (about 10 ms, against about 50 ms for this file).
HERDR_EXEC_CODE = r"""
import json, os, stat, sys
path = sys.argv[1]
name = os.path.basename(path)
ours = name.startswith("run-") and name.endswith(".json")
spec = None
try:
    info = os.lstat(path)
    if ours and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
        with open(path, encoding="utf-8") as f:
            spec = json.load(f)
except (OSError, ValueError):
    pass
finally:
    if ours:
        try:
            os.unlink(path)
        except OSError:
            pass
if not isinstance(spec, dict):
    sys.exit("Super Cage: 读不到这个终端的启动信息。")
env = {str(k): str(v) for k, v in (spec.get("env") or {}).items() if not str(k).startswith("HC_")}
env.update((k, v) for k, v in os.environ.items() if k.startswith("HC_"))
try:
    os.chdir(spec.get("cwd") or env.get("HOME") or "/")
except OSError:
    pass
shell = spec.get("shell") or "/bin/sh"
command = spec.get("command") or ""
argv = [shell, "-c", command] if command else [shell, "-l"]
try:
    os.execve(shell, argv, env)
except OSError:
    os.execve("/bin/sh", ["/bin/sh"] + argv[1:], env)
"""


def herdr_attach():
    """The interactive entry of a Cage terminal backed by herdr-core.

    CAGE_HERDR_MODE create (default): start the terminal CAGE_HERDR_NAME
    (unless it already lives) with the inner command, then view it. attach:
    view the live terminal CAGE_HERDR_TARGET (a name or tN), never starting a
    core. picker: hc's own picker. A create that fails runs the inner command
    in a plain shell instead, never a dead terminal."""
    workspace_raw = os.environ.pop("CAGE_HERDR_WORKSPACE", "").strip()
    workspace = workspace_raw if workspace_raw and Path(workspace_raw).is_dir() else str(HOME)
    project_label = os.environ.pop("CAGE_HERDR_PROJECT_LABEL", "").strip() or Path(workspace).name or "workspace"
    tab_label = os.environ.pop("CAGE_HERDR_TAB_LABEL", "").strip()
    kind = os.environ.pop("CAGE_HERDR_KIND", "").strip().lower() or "shell"
    inner_cmd = os.environ.pop("CAGE_HERDR_INNER_CMD", "").strip()
    default_shell = "/bin/zsh" if sys.platform == "darwin" else "/bin/bash"
    shell = os.environ.pop("CAGE_HERDR_SHELL", "").strip() or default_shell
    mode = os.environ.pop("CAGE_HERDR_MODE", "").strip().lower() or ("picker" if kind == "herdr" else "create")
    name = os.environ.pop("CAGE_HERDR_NAME", "").strip()
    target = _hc_target(os.environ.pop("CAGE_HERDR_TARGET", ""))
    try:
        history = max(0, min(int(os.environ.pop("CAGE_HERDR_HISTORY", "") or HERDR_HISTORY_LINES), 100000))
    except ValueError:
        history = HERDR_HISTORY_LINES

    path_str = enriched_path()
    binary = _hc_binary(path_str)
    env = _hc_env(path_str)
    if mode == "attach":
        if not binary or not target or not _hc_core_running():
            print("这个 Herdr 终端已经结束。", flush=True)
            return 0
        _herdr_exec_viewer(binary, target, env, workspace, history)
    nested = os.environ.get("HERDR_ENV") == "1" or bool(os.environ.get("HC_TERMINAL_ID"))
    if nested or not binary:
        _herdr_fallback_exec(shell, workspace, inner_cmd)
    if mode == "picker":
        try:
            os.chdir(workspace)
        except OSError:
            pass
        os.execve(binary, [binary], env)
    if not HC_NAME_RE.match(name):
        _herdr_fallback_exec(shell, workspace, inner_cmd)

    original_umask = os.umask(0o077)
    HERDR_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time()
    try:
        for entry in HERDR_ROOT.iterdir():
            if entry.name.startswith("run-") and entry.name.endswith((".sh", ".json")) and entry.is_file():
                try:
                    if now - entry.stat().st_mtime > 300:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass

    ok = False
    run_script = None
    # One lock around starting the core and the terminal: concurrent opens
    # never race the core's start or create the same name twice.
    with _herdr_lifecycle_lock():
        if not _hc_core_running():
            _hc_json(binary, ["server", "start", "--json"], env, timeout=10)
        rc, existing = _hc_json(binary, ["get", "--json", "--", name], env, timeout=3)
        if rc == 0 and existing and existing.get("state") == "live":
            ok = True  # the same Cage terminal, seen again: view it
        else:
            if rc == 0 and existing:
                _hc_json(binary, ["rm", "--json", "--", name], env, timeout=3)
            # The program runs in the core's environment, which another hc
            # client or a user service may have started: HERDR_EXEC_CODE gives
            # it Cage's instead, from a private file it deletes (never argv).
            run_script = HERDR_ROOT / f"run-{os.getpid()}-{secrets.token_hex(6)}.json"
            body = json.dumps({"env": {k: v for k, v in os.environ.items() if not k.startswith("HC_")},
                               "cwd": workspace, "shell": shell, "command": inner_cmd})
            args = ["run", "--bg", "--json", "--name", name, "--no-parent", "--no-notify", "--cwd", workspace,
                    "--label", "cage=1", "--label", f"cage.project={_herdr_label(project_label)}",
                    "--label", f"cage.kind={_herdr_label(kind, 32)}"]
            if tab_label:
                args += ["--label", f"cage.title={_herdr_label(tab_label)}"]
            try:
                atomic_write_text(run_script, body, mode=0o600)
                runner = [sys.executable or "python3", "-I", "-S", "-c", HERDR_EXEC_CODE, str(run_script)]
                rc, created = _hc_json(binary, [*args, "--", *runner], env, timeout=15)
                ok = rc == 0 and bool(created) and created.get("state") == "live"
            except OSError:
                ok = False
            if not ok:
                # It may have started after all (a slow core): never leave a
                # second copy running beside the fallback.
                _hc_json(binary, ["kill", "--json", "--", name], env, timeout=5)
                _hc_json(binary, ["rm", "--json", "--", name], env, timeout=5)
    os.umask(original_umask)
    if not ok:
        if run_script is not None:
            run_script.unlink(missing_ok=True)
        _herdr_fallback_exec(shell, workspace, inner_cmd)
    _herdr_exec_viewer(binary, name, env, workspace, history)


# ---------------------------------------------------------------------------
# Managed Orca Server (stablyai/orca orcad server-only) Guest Lifecycle
# ---------------------------------------------------------------------------

@contextmanager
def _orca_lifecycle_lock():
    """Serialize Orca Server install, uninstall, start, stop, pair and identity operations."""
    os.umask(0o077)
    ORCA_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(ORCA_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(ORCA_LOCK_FILE, 0o600)
    with os.fdopen(fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _validate_orca_port(port):
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ValueError("Orca Server 端口须在 1024-65535 之间")
    return port


def _requested_orca_port(payload, default=ORCA_DEFAULT_PORT):
    raw = payload.get("port") if isinstance(payload, dict) else None
    if raw is None or raw == "" or raw == 0:
        return _validate_orca_port(default)
    if isinstance(raw, bool):
        raise ValueError("Orca Server 端口须在 1024-65535 之间")
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Orca Server 端口须在 1024-65535 之间") from exc
    return _validate_orca_port(port)


def _orca_find_binary(path_str=None):
    """Locate Orca Server binary without ever colliding with Linux /usr/bin/orca (GNOME screen reader)."""
    current_bin = ORCA_CURRENT_LINK / "bin/orca-ide"
    if current_bin.is_file() and os.access(current_bin, os.X_OK):
        return str(current_bin)
    local_bin = HOME / ".local/bin/orca-ide"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    found = shutil.which("orca-ide", path=path_str or enriched_path())
    if found:
        return found
    if sys.platform == "darwin":
        for app in (Path("/Applications/Orca.app"), HOME / "Applications/Orca.app"):
            cand = app / "Contents/Resources/bin/orca"
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return ""


def _orca_read_version(binary, path_str=None):
    if not binary:
        return ""
    # Fast path (<0.1ms): read VERSION file bundled in official orca-server tarball.
    try:
        resolved = Path(binary).resolve()
        for parent in (resolved.parent.parent, ORCA_CURRENT_LINK):
            vf = parent / "VERSION"
            if vf.is_file():
                text = vf.read_text(encoding="utf-8", errors="ignore").strip().lstrip("v")
                if ORCA_VERSION_RE.match(text):
                    return text
            build_json = parent / "orca-local-build.json"
            if build_json.is_file():
                data = read_json(build_json)
                if isinstance(data, dict) and isinstance(data.get("version"), str):
                    v = data["version"].strip().lstrip("v")
                    if ORCA_VERSION_RE.match(v):
                        return v
    except OSError:
        pass
    return _read_cached_cli_version(binary, path_str or enriched_path())


def _orca_instance_id():
    """Persisted per-profile UUID so VM clones never share pairing identity."""
    try:
        val = ORCA_INSTANCE_ID_FILE.read_text(encoding="utf-8", errors="ignore").strip()
        if val and len(val) <= 64 and re.fullmatch(r"[A-Za-z0-9._-]+", val):
            return val
    except OSError:
        pass
    val = str(uuid.uuid4())
    atomic_write_text(ORCA_INSTANCE_ID_FILE, val + "\n", mode=0o600)
    return val


def _orca_ensure_guest_browser_wrapper():
    """Return an executable guest browser launcher for BROWSER so Orca's assembly.ts
    never routes OAuth URLs back to the host Desktop (anti-ban IP isolation)."""
    if os.path.isfile(OPEN_BIN) and os.access(OPEN_BIN, os.X_OK):
        return OPEN_BIN
    # Fallback wrapper invoking xdg-open / guest chromium, or safe no-op if headless.
    script = (
        "#!/bin/sh\n"
        "if command -v xdg-open >/dev/null 2>&1; then\n"
        '  exec xdg-open "$@"\n'
        "fi\n"
        "exit 0\n"
    )
    if not ORCA_BROWSER_WRAPPER.exists() or ORCA_BROWSER_WRAPPER.read_text(encoding="utf-8", errors="ignore") != script:
        atomic_write_text(ORCA_BROWSER_WRAPPER, script, mode=0o700)
    return str(ORCA_BROWSER_WRAPPER)


def _orca_tailscale_ip(path_str=None):
    ts = shutil.which("tailscale", path=path_str or enriched_path())
    if not ts:
        return ""
    try:
        res = subprocess.run(
            [ts, "ip", "-4"],
            env={**os.environ, "PATH": path_str or enriched_path()},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        if res.returncode != 0:
            return ""
        cgnat = ipaddress.IPv4Network("100.64.0.0/10")
        for line in (res.stdout or "").splitlines():
            cand = line.strip()
            if not cand:
                continue
            try:
                addr = ipaddress.IPv4Address(cand)
                if addr in cgnat:
                    return str(addr)
            except ValueError:
                continue
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _orca_resolve_bind_ip(bind_mode, path_str=None):
    mode = str(bind_mode or "loopback").strip().lower()
    if mode == "loopback":
        return "127.0.0.1"
    if mode == "tailscale":
        ts_ip = _orca_tailscale_ip(path_str)
        if not ts_ip:
            raise ValueError("未检测到已连接的 Tailscale 100.x IPv4 地址，请先在「设置 → Tailscale」中连接私有网络，或切回仅本机回环模式")
        return ts_ip
    raise ValueError("Orca Server 绑定模式无效，仅支持 loopback 或 tailscale")


def _orca_prepare_bindings(bindings, path_str):
    """Prepare universal auto-shims and any explicit per-agent override shims for Orca.
    Returns (extra_env, shim_prefixes, orca_override_dir)."""
    try:
        sync_auto_shims({"ensure_shell_hook": True})
    except Exception:
        pass

    extra_env = {}
    shim_prefixes = []
    override_written = False

    # Rebuild ORCA_SHIMS_DIR cleanly on each start so stale explicit pins never linger.
    if ORCA_SHIMS_DIR.exists():
        shutil.rmtree(ORCA_SHIMS_DIR, ignore_errors=True)

    def write_override_shim(name, content):
        nonlocal override_written
        ORCA_SHIMS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_text(ORCA_SHIMS_DIR / name, content, mode=0o755)
        override_written = True

    if isinstance(bindings, dict):
        for agent_id, binding in bindings.items():
            if not isinstance(binding, dict):
                continue
            mode = str(binding.get("mode") or "").strip().lower()
            guest_id = str(binding.get("guest_id") or "default").strip() or "default"
            if mode in ("auto", "magpie"):
                # Keep account dispatch present before the first manifest write
                # and when Orca starts a child directly, without a login shell.
                if agent_id == "claude":
                    write_override_shim("claude", "#!/bin/sh\nCAGE_REQUIRE_CLAUDE_SCHEDULE=1 exec " +
                                        shlex.quote(_claude_account_helper()) + ' auto "$@"\n')
                elif agent_id == "codex" and binding.get("codex_native"):
                    write_override_shim("codex", "#!/bin/sh\nCAGE_REQUIRE_CODEX_SCHEDULE=1 exec " +
                                        shlex.quote(_codex_account_helper()) + ' orca-auto "$@"\n')
                elif CLI_ID_RE.fullmatch(str(agent_id)):
                    for name in [binding.get("binary"), *(binding.get("fallback_binaries") or [])]:
                        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", name):
                            argv = [sys.executable, "-I", str(Path(__file__).resolve()), "auto-exec", agent_id, name]
                            write_override_shim(name, "#!/bin/sh\nCAGE_REQUIRE_AGENT_SCHEDULE=1 exec " +
                                                shlex.join(argv) + ' "$@"\n')
                continue
            if mode == "default":
                if agent_id == "claude":
                    extra_env["CAGE_CLAUDE_ACCOUNT_ID"] = "default"
                elif agent_id == "codex":
                    extra_env["CAGE_CODEX_ACCOUNT_ID"] = "default"
                    extra_env[_agent_account_env_var("codex")] = "default"
                elif CLI_ID_RE.match(str(agent_id)):
                    extra_env[_agent_account_env_var(str(agent_id))] = "default"
                continue
            if agent_id == "claude":
                if guest_id != "default" and not ACCOUNT_ID_RE.match(guest_id):
                    raise ValueError("invalid claude guest_id")
                helper = _claude_account_helper()
                subject = str(binding.get("subject") or "").strip()
                if subject and (len(subject) > 128 or any(ch in subject for ch in ("\x00", "\r", "\n"))):
                    raise ValueError("invalid claude subject")
                extra_env["CAGE_CLAUDE_ACCOUNT_ID"] = guest_id
                if subject:
                    extra_env["CAGE_CLAUDE_SUBJECT"] = subject
                if guest_id != "default":
                    (HOME / ".local/share/cage/claude-accounts" / guest_id / "config").mkdir(parents=True, exist_ok=True, mode=0o700)
                    write_override_shim(
                        "claude",
                        "#!/bin/sh\n"
                        + f"export CAGE_CLAUDE_ACCOUNT_ID={shlex.quote(guest_id)}\n"
                        + (f"export CAGE_CLAUDE_SUBJECT={shlex.quote(subject)}\n" if subject else "")
                        + f'exec {shlex.quote(helper)} run {shlex.quote(guest_id)} "$@"\n',
                    )
            elif agent_id == "codex" and binding.get("codex_native"):
                if guest_id != "default" and not ACCOUNT_ID_RE.match(guest_id):
                    raise ValueError("invalid codex guest_id")
                helper = _codex_account_helper()
                subject = str(binding.get("subject") or "").strip()
                if subject and (len(subject) > 128 or any(ch in subject for ch in ("\x00", "\r", "\n"))):
                    raise ValueError("invalid codex subject")
                extra_env["CAGE_CODEX_ACCOUNT_ID"] = guest_id
                if subject:
                    extra_env["CAGE_CODEX_SUBJECT"] = subject
                if guest_id != "default":
                    (HOME / ".local/share/cage/codex-accounts" / guest_id / "home").mkdir(parents=True, exist_ok=True, mode=0o700)
                    write_override_shim(
                        "codex",
                        "#!/bin/sh\n"
                        + f"export CAGE_CODEX_ACCOUNT_ID={shlex.quote(guest_id)}\n"
                        + (f"export CAGE_CODEX_SUBJECT={shlex.quote(subject)}\n" if subject else "")
                        + f'exec {shlex.quote(helper)} run {shlex.quote(guest_id)} "$@"\n',
                    )
            else:
                spec = binding.get("spec")
                if isinstance(spec, dict) and spec.get("id"):
                    prep = prepare_session({"spec": spec, "account_id": guest_id})
                    shim_prefixes.append(prep["shim_dir"])
                    extra_env[_agent_account_env_var(spec["id"])] = guest_id
                    if guest_id != "default":
                        for bin_name in [spec.get("binary", ""), *(spec.get("fallback_binaries") or [])]:
                            if not bin_name or "/" in bin_name:
                                continue
                            target_shim = Path(prep["shim_dir"]) / bin_name
                            if target_shim.is_file():
                                write_override_shim(
                                    bin_name,
                                    "#!/bin/sh\n"
                                    + f"export {_agent_account_env_var(spec['id'])}={shlex.quote(guest_id)}\n"
                                    f'exec {shlex.quote(str(target_shim))} "$@"\n',
                                )

    if override_written:
        shim_prefixes.insert(0, str(ORCA_SHIMS_DIR))
        extra_env["CAGE_ORCA_SHIM_DIR"] = str(ORCA_SHIMS_DIR)
    if AUTO_SHIMS_DIR.is_dir():
        shim_prefixes.append(str(AUTO_SHIMS_DIR))
    return extra_env, shim_prefixes, (str(ORCA_SHIMS_DIR) if override_written else "")


def _orca_base_env(path_str, extra_env=None, shim_prefixes=None, terminal_memory_max=""):
    ORCA_DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = os.environ.copy()
    for k in list(env):
        if k.startswith("CAGE_CLI_ACCOUNT_"):
            env.pop(k, None)
    env.pop("CAGE_CLI_ACCOUNT_ID", None)
    env.pop("CAGE_CLAUDE_ACCOUNT_ID", None)
    env.pop("CAGE_CLAUDE_SUBJECT", None)
    env.pop("CAGE_CODEX_ACCOUNT_ID", None)
    env.pop("CAGE_CODEX_SUBJECT", None)
    env.pop("CAGE_ORCA_SHIM_DIR", None)
    prefixes = []
    for p in (shim_prefixes or []):
        if p and p not in prefixes:
            prefixes.append(p)
    if str(AUTO_SHIMS_DIR) not in prefixes and AUTO_SHIMS_DIR.is_dir():
        prefixes.append(str(AUTO_SHIMS_DIR))
    env["PATH"] = os.pathsep.join([*prefixes, path_str]) if prefixes else path_str
    env["ORCA_USER_DATA"] = str(ORCA_DATA_DIR)
    env["ORCA_USER_DATA_PATH"] = str(ORCA_DATA_DIR)
    env["ORCA_INSTANCE_ID"] = _orca_instance_id()
    env["DO_NOT_TRACK"] = "1"
    env["ORCA_TELEMETRY_DISABLED"] = "1"
    env["ORCA_BACKGROUND_LAUNCH"] = "1"
    env["BROWSER"] = _orca_ensure_guest_browser_wrapper()
    if sys.platform == "darwin":
        env["ORCA_SERVE_RUNTIME"] = "orcad"
    mem = str(terminal_memory_max or "").strip().upper()
    if mem and ORCA_MEM_LIMIT_RE.match(mem):
        env["ORCA_TERMINAL_MEMORY_MAX"] = mem
    if extra_env:
        env.update(extra_env)
    return env


def orca_supervise(cfg):
    """Detached supervisor for `orca-ide serve` with live redaction and 64 KiB log cap."""
    os.umask(0o077)
    cmd = cfg["cmd"]
    cwd = cfg.get("cwd") or str(HOME)
    log_file = Path(cfg.get("log_file") or ORCA_LOG_FILE)
    handshake_file = Path(cfg["handshake_file"])

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    logger = _BoundedRedactedLog(log_file, max_bytes=ORCA_LOG_MAX_BYTES)
    child = None
    term_state = {"requested": False, "sent": False}

    def forward_term(_signum, _frame):
        term_state["requested"] = True
        if child is not None and not term_state["sent"]:
            term_state["sent"] = True
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except OSError:
                try:
                    child.terminate()
                except OSError:
                    pass

    signal.signal(signal.SIGTERM, forward_term)
    signal.signal(signal.SIGINT, forward_term)

    try:
        child = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        logger.write_raw_line(f"Failed to start orca-ide: {exc}")
        logger.close()
        try:
            atomic_write_json(handshake_file, {"error": str(exc), "supervisor_pid": os.getpid()}, mode=0o600)
        except OSError:
            pass
        return 1

    if term_state["requested"] and not term_state["sent"]:
        forward_term(signal.SIGTERM, None)

    try:
        atomic_write_json(
            handshake_file,
            {"child_pid": child.pid, "supervisor_pid": os.getpid()},
            mode=0o600,
        )
    except OSError:
        pass

    try:
        assert child.stdout is not None
        while True:
            raw = child.stdout.readline(65536)
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace")
            logger.write_raw_line(line)
    finally:
        if child.stdout is not None:
            try:
                child.stdout.close()
            except OSError:
                pass
        rc = child.wait()
        logger.close()
    return rc if isinstance(rc, int) else 0


def _orca_fixed_accounts(bindings):
    """One reservation per fixed provider, independent of dynamic child launches."""
    accounts = {}
    for agent_id, binding in bindings.items():
        if not isinstance(agent_id, str) or not CLI_ID_RE.fullmatch(agent_id) or not isinstance(binding, dict):
            continue
        mode = str(binding.get("mode") or "").strip().lower()
        if mode in ("auto", "magpie"):
            continue
        account_id = binding.get("account_id")
        if isinstance(account_id, str) and (ACCOUNT_ID_RE.fullmatch(account_id) or account_id == "" and mode == "default"):
            accounts[agent_id] = account_id
    return accounts


def orca_status(payload=None):
    payload = payload if isinstance(payload, dict) else {}
    requested_port = _requested_orca_port(payload, default=ORCA_DEFAULT_PORT)
    path_str = enriched_path()
    binary = _orca_find_binary(path_str)
    version = _orca_read_version(binary, path_str) if binary else ""
    state = read_json(ORCA_STATE_FILE)
    running = False
    pid = 0
    bind_ip = "127.0.0.1"
    bind_mode = "loopback"
    accounts = {}
    config_key = ""
    if isinstance(state, dict):
        cand_pid = state.get("pid")
        cand_port = state.get("port")
        cand_ident = str(state.get("pid_identity") or "")
        cand_bind_ip = str(state.get("bind_ip") or "127.0.0.1")
        cand_bind_mode = str(state.get("bind_mode") or "loopback")
        if (
            not isinstance(cand_pid, bool)
            and isinstance(cand_pid, int)
            and cand_pid > 0
            and not isinstance(cand_port, bool)
            and isinstance(cand_port, int)
            and cand_port == requested_port
        ):
            state_accounts = state.get("accounts")
            pid_state = _pid_state(cand_pid, cand_ident)
            if pid_state == "unknown" and state_accounts:
                raise ValueError("无法验证 Orca Server 进程身份，已保留账号占用")
            if pid_state == "matched":
                pid = cand_pid
                bind_ip = cand_bind_ip
                bind_mode = cand_bind_mode
                running = _http_responsive(cand_bind_ip, requested_port, timeout=0.45)
                if isinstance(state_accounts, dict):
                    accounts = state_accounts
                config_key = str(state.get("config_key") or "")
    has_rollback = False
    try:
        if ORCA_PREVIOUS_LINK.is_symlink() and (ORCA_PREVIOUS_LINK / "bin/orca-ide").is_file():
            has_rollback = True
    except OSError:
        pass
    return {
        "installed": bool(binary),
        "binary_path": binary,
        "version": version,
        "running": running,
        "pid": pid,
        "port": requested_port,
        "bind_ip": bind_ip,
        "bind_mode": bind_mode,
        "has_rollback": has_rollback,
        "tailscale_ip": _orca_tailscale_ip(path_str),
        "platform": sys.platform,
        "accounts": accounts,
        "config_key": config_key,
    }


def orca_codex_accounts(payload):
    # Only discover the Cage-managed service and this OS user's default Orca
    # profile. The payload cannot choose an endpoint or data directory.
    path = enriched_path()
    source = Path(__file__).resolve()
    bridge = source.with_name(source.stem + ".orca-codex-bridge.py")
    if not bridge.is_file():
        bridge = source.with_name("orca-codex-bridge.py")
    adapter = runpy.run_path(str(bridge))
    managed_port = payload.get("managed_port")
    candidates = []
    if managed_port:
        _validate_orca_port(managed_port)
        state = read_json(ORCA_STATE_FILE)
        if (isinstance(state, dict) and state.get("port") == managed_port
                and _pid_matches(state.get("pid"), state.get("pid_identity") or "")):
            candidates.append(ORCA_DATA_DIR)
    standard = HOME / ("Library/Application Support/orca" if sys.platform == "darwin" else ".config/orca")
    candidates.append(standard)
    for data in candidates:
        try:
            adapter["runtime_transport"](data)
        except (OSError, ValueError):
            continue
        journal = hashlib.sha256(str(data).encode()).hexdigest()[:16]
        record_path = ORCA_ROOT / f"codex-registration-{journal}.json"
        return adapter["bridge"](
            payload, data=data, home=HOME, path=path, helper=_codex_account_helper(),
            registration_record=read_json(record_path) if payload.get("register") else None,
            write_record=lambda value: atomic_write_json(record_path, value, mode=0o600),
        )
    return {"available": False}


def _orca_fetch(curl, url, dest, env, max_time=300, headers=()):
    cmd = [
        curl, "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2",
        "-fsSL", "--connect-timeout", "20", "--max-time", str(max_time),
    ]
    for h in headers:
        cmd.extend(["-H", h])
    cmd.extend(["-o", str(dest), url])
    res = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if res.returncode != 0:
        err_tail = (res.stderr or "").strip().splitlines()[-1:] or [""]
        raise ValueError(f"下载失败（curl 退出码 {res.returncode}）：{url} {err_tail[0]}".strip())


def _orca_resolve_latest_version(curl, env, tmp_dir):
    meta_file = Path(tmp_dir) / "latest.json"
    _orca_fetch(
        curl, ORCA_RELEASES_API, meta_file, env, max_time=30,
        headers=("Accept: application/vnd.github+json", "User-Agent: super-cage"),
    )
    data = read_json(meta_file)
    tag = str(data.get("tag_name") or "").strip() if isinstance(data, dict) else ""
    ver = tag.lstrip("v")
    if not ORCA_VERSION_RE.match(ver):
        raise ValueError("无法解析 Orca Server 最新官方版本号")
    return ver


def _orca_safe_extract_tar(archive_path, dest_dir):
    """Safely extract an official orca-server tarball, blocking path traversal,
    escaping symlinks, device nodes, and setuid/setgid bits."""
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    total_size = 0
    max_total = 1024 << 20  # 1 GiB upper bound
    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > 50000:
            raise ValueError("安装包内文件数量超出安全上限")
        for m in members:
            name = m.name
            if not name or name.startswith("/") or "\x00" in name:
                raise ValueError(f"安装包包含非法绝对路径：{name}")
            parts = Path(name).parts
            if ".." in parts:
                raise ValueError(f"安装包包含路径穿越：{name}")
            target = (dest / name).resolve()
            if target != dest and dest not in target.parents:
                raise ValueError(f"安装包目标路径逃逸：{name}")
            if m.isdev() or m.isfifo():
                raise ValueError(f"安装包包含非法设备文件：{name}")
            if m.issym():
                if not m.linkname or m.linkname.startswith("/"):
                    raise ValueError(f"安装包包含非法绝对符号链接：{name} -> {m.linkname}")
                link_target = (target.parent / m.linkname).resolve()
                if link_target != dest and dest not in link_target.parents:
                    raise ValueError(f"安装包包含越界符号链接：{name} -> {m.linkname}")
            if m.islnk():
                if not m.linkname or m.linkname.startswith("/"):
                    raise ValueError(f"安装包包含非法硬链接：{name}")
                link_target = (dest / m.linkname).resolve()
                if link_target != dest and dest not in link_target.parents:
                    raise ValueError(f"安装包包含越界硬链接：{name}")
            if m.isfile():
                total_size += max(0, m.size)
                if total_size > max_total:
                    raise ValueError("安装包解压体积超出安全上限")
        for m in members:
            m.mode = m.mode & ~0o7000
            if m.isdir():
                m.mode = (m.mode & 0o777) or 0o755
            target_path = dest / m.name
            if m.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
                os.chmod(target_path, m.mode)
            elif m.isfile():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                if src is not None:
                    with src, open(target_path, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.chmod(target_path, m.mode & 0o777)
            elif m.issym():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                target_path.symlink_to(m.linkname)
            elif m.islnk():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.exists() or target_path.is_symlink():
                    target_path.unlink()
                os.link(dest / m.linkname, target_path)


def _atomic_symlink(link_path, target):
    link_path = Path(link_path)
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    try:
        tmp_link.symlink_to(target)
        os.replace(tmp_link, link_path)
    finally:
        if tmp_link.is_symlink() or tmp_link.exists():
            try:
                tmp_link.unlink()
            except OSError:
                pass


def orca_install(payload=None):
    """Atomically install the official Orca Server (orcad server-only) release."""
    payload = payload if isinstance(payload, dict) else {}
    requested_version = str(payload.get("version") or "").strip().lstrip("v")
    if requested_version.lower() == "latest":
        requested_version = ""
    if requested_version and not ORCA_VERSION_RE.match(requested_version):
        raise ValueError("指定的 Orca Server 版本号格式无效")

    with _orca_lifecycle_lock():
        path_str = enriched_path()
        if sys.platform == "darwin":
            existing = _orca_find_binary(path_str)
            if existing:
                ver = _orca_read_version(existing, path_str)
                print(f"Detected Orca CLI ({ver or 'ready'}) at {existing}; reusing it.", flush=True)
                return {"installed": True, "binary_path": existing, "version": ver, "reused": True}
            raise ValueError("macOS 客机请先在客机内安装官方 Orca.app（/Applications/Orca.app），安装后 Super Cage 将自动托管其服务端运行时")

        if not sys.platform.startswith("linux"):
            raise ValueError("Orca Server 托管安装目前仅支持 Linux 与 macOS 环境")

        machine = os.uname().machine.lower()
        arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
        if not arch:
            raise ValueError(f"Orca Server 官方服务端暂无适用于 {machine} 架构的构建")

        curl = shutil.which("curl", path=path_str)
        if not curl:
            raise ValueError("环境中未找到 curl，请先同步环境工具")

        env = os.environ.copy()
        env["PATH"] = path_str
        ORCA_RELEASES_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        (HOME / ".local/bin").mkdir(parents=True, exist_ok=True)

        archive_name = f"orca-server-linux-{arch}.tar.gz"
        with tempfile.TemporaryDirectory(prefix="cage-orca-install-") as tmp:
            version = requested_version
            if not version:
                print("Resolving latest official Orca Server release...", flush=True)
                version = _orca_resolve_latest_version(curl, env, tmp)

            sums_file = Path(tmp) / "orca-server-sha256sums.txt"
            sums_url = f"{ORCA_RELEASE_DL_BASE}/v{version}/orca-server-sha256sums.txt"
            print(f"Downloading Orca Server v{version} checksums...", flush=True)
            try:
                _orca_fetch(curl, sums_url, sums_file, env, max_time=60)
            except ValueError:
                if requested_version:
                    print(f"Release v{version} not found on GitHub; falling back to latest release...", flush=True)
                    version = _orca_resolve_latest_version(curl, env, tmp)
                    sums_url = f"{ORCA_RELEASE_DL_BASE}/v{version}/orca-server-sha256sums.txt"
                    _orca_fetch(curl, sums_url, sums_file, env, max_time=60)
                else:
                    raise

            want_sha = ""
            for line in sums_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and ORCA_SHA256_RE.match(parts[0].lower()):
                    fname = os.path.basename(parts[1].lstrip("*"))
                    if fname == archive_name:
                        want_sha = parts[0].lower()
                        break
            if not want_sha:
                raise ValueError(f"官方校验清单中未找到 {archive_name} 的 SHA-256 记录")

            archive_file = Path(tmp) / archive_name
            archive_url = f"{ORCA_RELEASE_DL_BASE}/v{version}/{archive_name}"
            print(f"Downloading official Orca Server v{version} ({arch})...", flush=True)
            _orca_fetch(curl, archive_url, archive_file, env, max_time=600)

            digest = hashlib.sha256()
            with open(archive_file, "rb") as fp:
                for chunk in iter(lambda: fp.read(1 << 20), b""):
                    digest.update(chunk)
            if digest.hexdigest().lower() != want_sha:
                raise ValueError("Orca Server 安装包 SHA-256 校验失败，已中止安装")
            print("SHA-256 verified against official release checksums.", flush=True)

            extract_root = Path(tmp) / "extracted"
            _orca_safe_extract_tar(archive_file, extract_root)

            # Locate unpacked server root containing bin/orca-ide (depth 0 or 1).
            server_src = None
            if (extract_root / "bin/orca-ide").is_file():
                server_src = extract_root
            else:
                for child in sorted(extract_root.iterdir()):
                    if child.is_dir() and (child / "bin/orca-ide").is_file():
                        server_src = child
                        break
            if server_src is None:
                raise ValueError("解压后的 Orca Server 目录缺少 bin/orca-ide 可执行入口")

            staged_dir = ORCA_RELEASES_DIR / f"{version}-{int(time.time())}"
            if staged_dir.exists():
                shutil.rmtree(staged_dir, ignore_errors=True)
            shutil.move(str(server_src), str(staged_dir))
            staged_bin = staged_dir / "bin/orca-ide"
            os.chmod(staged_bin, 0o755)

            # Smoke test under clean environment before flipping current symlink.
            clean_env = {"PATH": "/usr/bin:/bin", "HOME": str(HOME), "DO_NOT_TRACK": "1", "ORCA_TELEMETRY_DISABLED": "1"}
            try:
                smoke = subprocess.run(
                    [str(staged_bin), "--version"],
                    env=clean_env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                shutil.rmtree(staged_dir, ignore_errors=True)
                raise ValueError(f"Orca Server 自检失败：{exc}") from exc
            if smoke.returncode != 0:
                shutil.rmtree(staged_dir, ignore_errors=True)
                raise ValueError(f"Orca Server 无法在此环境运行（退出码 {smoke.returncode}）")

            prev_target = None
            try:
                if ORCA_CURRENT_LINK.is_symlink():
                    prev_target = ORCA_CURRENT_LINK.resolve()
            except OSError:
                prev_target = None

            if prev_target and prev_target.is_dir() and prev_target != staged_dir.resolve():
                _atomic_symlink(ORCA_PREVIOUS_LINK, str(prev_target))
            _atomic_symlink(ORCA_CURRENT_LINK, str(staged_dir))
            _atomic_symlink(HOME / ".local/bin/orca-ide", str(ORCA_CURRENT_LINK / "bin/orca-ide"))

            # Prune old releases beyond current and previous.
            keep = {staged_dir.resolve()}
            if prev_target and prev_target.is_dir():
                keep.add(prev_target.resolve())
            for entry in list(ORCA_RELEASES_DIR.iterdir()):
                try:
                    if entry.is_dir() and entry.resolve() not in keep:
                        shutil.rmtree(entry, ignore_errors=True)
                except OSError:
                    pass

        try:
            PROBE_CACHE_FILE.unlink(missing_ok=True)
        except OSError:
            pass

        final_bin = _orca_find_binary(enriched_path())
        final_ver = _orca_read_version(final_bin, enriched_path()) or version
        print(f"Orca Server v{final_ver} installed atomically at {final_bin}.", flush=True)
        return {"installed": True, "binary_path": final_bin, "version": final_ver, "reused": False}


def _orca_stop_locked(requested_port=None):
    state = read_json(ORCA_STATE_FILE)
    if isinstance(state, dict):
        state_port = state.get("port")
        if (
            requested_port is not None
            and not isinstance(state_port, bool)
            and isinstance(state_port, int)
            and state_port != requested_port
        ):
            return {"running": False, "skipped_port_mismatch": True}
        sup_pid = state.get("supervisor_pid")
        sup_ident = str(state.get("supervisor_identity") or "")
        pid = state.get("pid")
        pid_ident = str(state.get("pid_identity") or "")
        has_sup = not isinstance(sup_pid, bool) and isinstance(sup_pid, int) and sup_pid > 0
        has_pid = not isinstance(pid, bool) and isinstance(pid, int) and pid > 0
        if has_sup:
            sup_st = _pid_state(sup_pid, sup_ident)
            if sup_st == "unknown":
                raise ValueError(f"无法验证 Orca 守护进程 ({sup_pid}) 身份，已保留运行状态文件")
            if sup_st == "matched":
                try:
                    os.kill(sup_pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    s_done = _pid_state(sup_pid, sup_ident) in ("gone", "mismatch")
                    p_done = (not has_pid) or (_pid_state(pid, pid_ident) in ("gone", "mismatch"))
                    if s_done and p_done:
                        break
                    time.sleep(0.08)
        if has_pid:
            pid_st = _pid_state(pid, pid_ident)
            if pid_st == "unknown":
                raise ValueError(f"无法验证 Orca Server 进程 ({pid}) 身份，已保留运行状态文件")
            if pid_st == "matched":
                if not _stop_managed_pid(pid, expected_identity=pid_ident, wait_secs=2.0):
                    raise ValueError(f"Orca Server 进程 ({pid}) 未能终止，已保留运行状态文件")
        if has_sup:
            sup_st = _pid_state(sup_pid, sup_ident)
            if sup_st == "unknown":
                raise ValueError(f"无法验证 Orca 守护进程 ({sup_pid}) 身份，已保留运行状态文件")
            if sup_st == "matched":
                if not _stop_managed_pid(sup_pid, expected_identity=sup_ident, wait_secs=1.0):
                    raise ValueError(f"Orca 守护进程 ({sup_pid}) 未能终止，已保留运行状态文件")
    ORCA_STATE_FILE.unlink(missing_ok=True)
    return {"running": False}


def orca_stop(payload=None):
    req_port = None
    if isinstance(payload, dict) and payload.get("port") not in (None, "", 0):
        req_port = _requested_orca_port(payload)
    with _orca_lifecycle_lock():
        return _orca_stop_locked(requested_port=req_port)


def orca_uninstall(payload=None):
    payload = payload if isinstance(payload, dict) else {}
    purge_data = bool(payload.get("purge_data"))
    with _orca_lifecycle_lock():
        _orca_stop_locked()
        link = HOME / ".local/bin/orca-ide"
        try:
            if link.is_symlink():
                target = link.resolve()
                if ORCA_ROOT.resolve() in target.parents or target == ORCA_ROOT.resolve():
                    link.unlink()
        except OSError:
            pass
        for p in (ORCA_CURRENT_LINK, ORCA_PREVIOUS_LINK, ORCA_STATE_FILE, ORCA_BROWSER_WRAPPER):
            try:
                if p.is_symlink() or p.is_file():
                    p.unlink()
            except OSError:
                pass
        for d in (ORCA_RELEASES_DIR, ORCA_SHIMS_DIR):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        if purge_data:
            if ORCA_DATA_DIR.exists():
                shutil.rmtree(ORCA_DATA_DIR, ignore_errors=True)
            ORCA_INSTANCE_ID_FILE.unlink(missing_ok=True)
        try:
            PROBE_CACHE_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return {"installed": bool(_orca_find_binary(enriched_path())), "running": False}


def _orca_parse_json_output(stdout_text):
    text = (stdout_text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    data = json.loads(s)
                    if isinstance(data, dict):
                        return data
                except ValueError:
                    continue
    return None


def _orca_sync_repos_inner(binary, env, projects):
    if not isinstance(projects, list) or not projects:
        return {"added": [], "existing": 0}
    valid_paths = []
    seen = set()
    for raw in projects[:64]:
        p = str(raw or "").strip()
        if not p or not p.startswith("/") or "\x00" in p:
            continue
        path_obj = Path(p)
        if not path_obj.is_dir():
            continue
        rp = str(path_obj.resolve())
        if rp not in seen:
            seen.add(rp)
            valid_paths.append(rp)
    if not valid_paths:
        return {"added": [], "existing": 0}

    existing_paths = set()
    try:
        res = subprocess.run(
            [binary, "repo", "list", "--json"],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8,
        )
        data = _orca_parse_json_output(res.stdout)
        if isinstance(data, dict):
            result = data.get("result") if isinstance(data.get("result"), dict) else data
            repos = result.get("repos") or result.get("items") or []
            if isinstance(repos, list):
                for item in repos:
                    if isinstance(item, dict):
                        rp = item.get("path") or item.get("rootPath") or item.get("repoPath") or ""
                        if isinstance(rp, str) and rp:
                            try:
                                existing_paths.add(str(Path(rp).resolve()))
                            except OSError:
                                existing_paths.add(rp)
    except (OSError, subprocess.SubprocessError):
        pass

    added = []
    for rp in valid_paths:
        if rp in existing_paths:
            continue
        kind = "git" if (Path(rp) / ".git").exists() else "folder"
        try:
            res = subprocess.run(
                [binary, "repo", "add", "--path", rp, "--kind", kind, "--json"],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8,
            )
            if res.returncode == 0:
                added.append(rp)
        except (OSError, subprocess.SubprocessError):
            continue
    return {"added": added, "existing": len(existing_paths)}


def orca_sync_repos(payload=None):
    payload = payload if isinstance(payload, dict) else {}
    projects = payload.get("projects") or []
    path_str = enriched_path()
    binary = _orca_find_binary(path_str)
    if not binary:
        raise ValueError("未找到 Orca Server，请先安装")
    env = _orca_base_env(path_str)
    return _orca_sync_repos_inner(binary, env, projects)


def orca_start(payload=None, restart=False):
    payload = payload if isinstance(payload, dict) else {}
    port = _requested_orca_port(payload, default=ORCA_DEFAULT_PORT)
    bind_mode = str(payload.get("bind_mode") or "loopback").strip().lower()
    bindings = payload.get("bindings") or {}
    if not isinstance(bindings, dict):
        raise ValueError("invalid orca bindings")
    accounts = _orca_fixed_accounts(bindings)
    config_key = str(payload.get("config_key") or "")
    if config_key and not re.fullmatch(r"[0-9a-f]{64}", config_key):
        raise ValueError("invalid Orca config key")
    terminal_memory_max = str(payload.get("terminal_memory_max") or "").strip().upper()
    if terminal_memory_max and not ORCA_MEM_LIMIT_RE.match(terminal_memory_max):
        raise ValueError("终端内存上限格式无效（例如 2G、512M）")
    projects = payload.get("projects") or []

    bindings_hash = hashlib.sha256(
        json.dumps(
            {"bindings": bindings, "bind_mode": bind_mode, "mem": terminal_memory_max},
            sort_keys=True, ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()[:16]

    with _orca_lifecycle_lock():
        path_str = enriched_path()
        binary = _orca_find_binary(path_str)
        if not binary:
            raise ValueError("未找到 Orca Server，请先安装")
        version = _orca_read_version(binary, path_str)
        bind_ip = _orca_resolve_bind_ip(bind_mode, path_str)

        existing = read_json(ORCA_STATE_FILE)
        if restart:
            _orca_stop_locked()
        elif isinstance(existing, dict):
            old_pid = existing.get("pid")
            old_pid_ident = str(existing.get("pid_identity") or "")
            old_sup = existing.get("supervisor_pid")
            old_sup_ident = str(existing.get("supervisor_identity") or "")
            old_port = existing.get("port")
            old_bind_ip = str(existing.get("bind_ip") or "127.0.0.1")
            pid_state = _pid_state(old_pid, old_pid_ident)
            supervisor_state = _pid_state(old_sup, old_sup_ident)
            if (
                not isinstance(old_pid, bool)
                and isinstance(old_pid, int)
                and old_port == port
                and old_bind_ip == bind_ip
                and existing.get("bindings_hash") == bindings_hash
                and pid_state == "matched"
                and _http_responsive(bind_ip, port, timeout=0.45)
            ):
                if config_key and existing.get("config_key") != config_key:
                    existing["config_key"] = config_key
                    atomic_write_json(ORCA_STATE_FILE, existing, mode=0o600)
                if projects:
                    _orca_sync_repos_inner(binary, _orca_base_env(path_str), projects)
                return {
                    "installed": True,
                    "binary_path": binary,
                    "version": version,
                    "running": True,
                    "pid": old_pid,
                    "port": port,
                    "bind_ip": bind_ip,
                    "bind_mode": bind_mode,
                    "tailscale_ip": _orca_tailscale_ip(path_str),
                    "accounts": existing.get("accounts") or {},
                    "config_key": existing.get("config_key") or "",
                }
            if pid_state in ("matched", "unknown") or supervisor_state in ("matched", "unknown"):
                _orca_stop_locked()

        os.umask(0o077)
        ORCA_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        extra_env, shim_prefixes, _ = _orca_prepare_bindings(bindings, path_str)
        env = _orca_base_env(path_str, extra_env=extra_env, shim_prefixes=shim_prefixes, terminal_memory_max=terminal_memory_max)

        cmd = [binary, "serve", "--bind", bind_ip, "--port", str(port), "--no-pairing", "--refuse-public"]
        workspace = str(payload.get("workspace") or "").strip()
        cwd = workspace if workspace and Path(workspace).is_dir() else str(HOME)

        supervisor_process = None

        def launch_once():
            nonlocal supervisor_process
            handshake_file = ORCA_ROOT / f".sup-{os.getpid()}-{time.time_ns()}.json"
            sup_cfg = {
                "cmd": cmd,
                "cwd": cwd,
                "log_file": str(ORCA_LOG_FILE),
                "handshake_file": str(handshake_file),
            }
            sup_proc = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), "orca-supervise"],
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            supervisor_process = sup_proc
            try:
                assert sup_proc.stdin is not None
                sup_proc.stdin.write(json.dumps(sup_cfg, ensure_ascii=False).encode("utf-8"))
                sup_proc.stdin.close()
            except OSError:
                pass

            child_pid = 0
            deadline = time.monotonic() + 18.0
            try:
                while time.monotonic() < deadline:
                    if not child_pid and handshake_file.is_file():
                        hs = read_json(handshake_file)
                        if isinstance(hs, dict):
                            if hs.get("error"):
                                return False, 1, 0, sup_proc.pid, f"Orca Server 启动失败：{hs['error']}"
                            cpid = hs.get("child_pid")
                            if not isinstance(cpid, bool) and isinstance(cpid, int) and cpid > 0:
                                child_pid = cpid
                    rc = sup_proc.poll()
                    if rc is not None:
                        tail = _redact_t3_log_tail(ORCA_LOG_FILE)
                        suffix = f"：{tail}" if tail else ""
                        return False, rc, child_pid, sup_proc.pid, f"Orca Server 启动失败（退出码 {rc}）{suffix}"
                    if child_pid and not _pid_alive(child_pid):
                        try:
                            rc = sup_proc.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            rc = 1
                        tail = _redact_t3_log_tail(ORCA_LOG_FILE)
                        suffix = f"：{tail}" if tail else ""
                        return False, rc, child_pid, sup_proc.pid, f"Orca Server 启动失败（退出码 {rc}）{suffix}"
                    if child_pid and _http_responsive(bind_ip, port, timeout=0.45):
                        return True, 0, child_pid, sup_proc.pid, ""
                    time.sleep(0.12)

                if child_pid:
                    _stop_managed_pid(child_pid, expected_identity=_pid_identity(child_pid), wait_secs=1.5, require_identity=False)
                _stop_managed_pid(sup_proc.pid, expected_identity=_pid_identity(sup_proc.pid), wait_secs=1.0, require_identity=False)
                tail = _redact_t3_log_tail(ORCA_LOG_FILE)
                suffix = f"：{tail}" if tail else ""
                return False, -1, 0, 0, f"Orca Server 启动超时（{bind_ip}:{port} 未就绪）{suffix}"
            finally:
                handshake_file.unlink(missing_ok=True)

        ok, rc, child_pid, sup_pid, err_msg = launch_once()
        # Self-heal stale lock (Orca documented exit code 3) once automatically.
        if not ok and rc == 3:
            try:
                subprocess.run(
                    [binary, "serve", "--reclaim-stale-lock", "--data-root", str(ORCA_DATA_DIR), "--yes", "--json"],
                    env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            ok, rc, child_pid, sup_pid, err_msg = launch_once()

        if not ok:
            raise ValueError(err_msg)

        state = {
            "pid": child_pid,
            "pid_identity": _pid_identity(child_pid),
            "supervisor_pid": sup_pid,
            "supervisor_identity": _pid_identity(sup_pid),
            "port": port,
            "bind_ip": bind_ip,
            "bind_mode": bind_mode,
            "version": version,
            "binary": binary,
            "started_at": int(time.time()),
            "bindings_hash": bindings_hash,
            "accounts": accounts,
            "config_key": config_key,
        }
        try:
            if not state["pid_identity"] or not state["supervisor_identity"]:
                raise ValueError("无法确认新 Orca Server 进程身份")
            atomic_write_json(ORCA_STATE_FILE, state, mode=0o600)
        except (OSError, ValueError):
            # A service without a committed process record cannot own an account.
            if state["supervisor_identity"]:
                _stop_managed_pid(sup_pid, expected_identity=state["supervisor_identity"], wait_secs=1.5)
            if state["pid_identity"]:
                _stop_managed_pid(child_pid, expected_identity=state["pid_identity"], wait_secs=1.5)
            try:
                supervisor_process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            raise

        if projects:
            _orca_sync_repos_inner(binary, env, projects)

        return {
            "installed": True,
            "binary_path": binary,
            "version": version,
            "running": True,
            "pid": child_pid,
            "port": port,
            "bind_ip": bind_ip,
            "bind_mode": bind_mode,
            "tailscale_ip": _orca_tailscale_ip(path_str),
            "accounts": accounts,
            "config_key": config_key,
        }


def orca_pair(payload=None):
    """Mint an on-demand pairing offer via `orca-ide pair` without restarting Orca Server."""
    payload = payload if isinstance(payload, dict) else {}
    mobile = bool(payload.get("mobile"))
    rotate = bool(payload.get("rotate"))
    address = str(payload.get("address") or "").strip()
    if address and (len(address) > 255 or any(ch in address for ch in ("\x00", "\r", "\n", " ", "\t"))):
        raise ValueError("配对地址格式无效")

    with _orca_lifecycle_lock():
        path_str = enriched_path()
        binary = _orca_find_binary(path_str)
        if not binary:
            raise ValueError("未找到 Orca Server，请先安装")
        env = _orca_base_env(path_str)
        cmd = [binary, "pair", "--json"]
        if mobile:
            cmd.append("--mobile")
        if rotate:
            cmd.append("--rotate")
        if address:
            cmd.extend(["--address", address])
        try:
            res = subprocess.run(
                cmd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"生成 Orca 配对码失败：{exc}") from exc
        data = _orca_parse_json_output(res.stdout) or _orca_parse_json_output(res.stderr)
        result = data.get("result") if isinstance(data, dict) and isinstance(data.get("result"), dict) else data
        if not isinstance(result, dict):
            raise ValueError(f"Orca 配对命令返回无效结果（退出码 {res.returncode}）")
        if result.get("available") is False or not result.get("pairingUrl"):
            reason = str(result.get("guidance") or result.get("reason") or "Orca Server 未就绪，请先启动服务")
            raise ValueError(reason)
        return {
            "available": True,
            "scope": str(result.get("scope") or ("mobile" if mobile else "desktop")),
            "pairing_url": str(result.get("pairingUrl") or ""),
            "endpoint": str(result.get("endpoint") or ""),
            "device_id": str(result.get("deviceId") or ""),
            "web_client_url": str(result.get("webClientUrl") or ""),
            "qr": str(result.get("qr") or ""),
        }


def orca_reset_identity(payload=None):
    """Stop Orca Server, rotate ORCA_INSTANCE_ID, and reset server pairing identity."""
    with _orca_lifecycle_lock():
        _orca_stop_locked()
        path_str = enriched_path()
        binary = _orca_find_binary(path_str)
        new_id = str(uuid.uuid4())
        atomic_write_text(ORCA_INSTANCE_ID_FILE, new_id + "\n", mode=0o600)
        if binary:
            env = _orca_base_env(path_str)
            try:
                subprocess.run(
                    [binary, "serve", "reset-identity", "--yes", "--json"],
                    env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
    return {"ok": True, "instance_id": new_id}



def main(argv):
    if not argv:
        raise ValueError("missing subcommand")
    cmd = argv[0]
    if cmd == "upgrade":
        return upgrade_agent(argv[1:], read_json("/usr/local/share/cage/cli-upgrades.json"))
    if cmd == "route":
        if len(argv) < 3 or argv[1] not in ("status", "magpie", "cage", "revoke"):
            raise ValueError("用法: cage-agent route {status|magpie|cage|revoke} <agent> [-- <启动配置参数>]")
        args = argv[3:]
        if args[:1] == ["--"]:
            args = args[1:]
        result = _auto_client_runtime()["magpie_route"](argv[2], args, action=argv[1])
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if cmd == "exec-shim":
        if len(argv) < 3:
            raise ValueError("exec-shim requires spec_file and account_id")
        spec = read_json(argv[1])
        if not isinstance(spec, dict):
            raise ValueError("invalid shim spec")
        account_id = argv[2] or "default"
        return exec_agent(spec, account_id, argv[3:])

    if cmd == "auto-exec":
        if len(argv) < 3:
            raise ValueError("auto-exec requires agent_id and binary_name")
        return auto_exec_agent(argv[1], argv[2], argv[3:])

    if cmd == "t3code-supervise":
        raw_cfg = sys.stdin.read(65536)
        try:
            sys.stdin.close()
        except OSError:
            pass
        cfg = json.loads(raw_cfg) if raw_cfg.strip() else {}
        return t3code_supervise(cfg)

    if cmd == "magpie-supervise":
        raw_cfg = sys.stdin.read(65536)
        try:
            sys.stdin.close()
        except OSError:
            pass
        cfg = json.loads(raw_cfg) if raw_cfg.strip() else {}
        return magpie_supervise(cfg)

    if cmd == "orca-supervise":
        raw_cfg = sys.stdin.read(65536)
        try:
            sys.stdin.close()
        except OSError:
            pass
        cfg = json.loads(raw_cfg) if raw_cfg.strip() else {}
        return orca_supervise(cfg)

    if cmd == "herdr-attach":
        return herdr_attach()

    if cmd == "stage-package":
        if len(argv) != 4:
            raise ValueError("用法: stage-package <agent> <npm 包名> <命令名>")
        try:
            staged = stage_package(argv[1], argv[2], argv[3], sys.stdin.buffer)
        except ValueError as exc:
            # the file itself was refused; any other failure exits 1
            print(str(exc), file=sys.stderr)
            return PACKAGE_REJECTED_EXIT
        print(json.dumps(staged, ensure_ascii=False))
        return 0

    if cmd == "login":
        raw_env = os.environ.pop("CAGE_CLI_LOGIN_JSON", "")
        payload = json.loads(raw_env) if raw_env.strip() else json.loads(sys.stdin.read(2 << 20) or "{}")
        return run_login(payload)

    raw = sys.stdin.read(2 << 20)
    payload = json.loads(raw) if raw.strip() else {}
    if cmd == "probe-all":
        print(json.dumps(probe_all(payload), ensure_ascii=False))
        return 0
    if cmd == "install":
        res = install_agent(payload)
        print(json.dumps({"ok": True, **res}, ensure_ascii=False))
        return 0
    if cmd == "uninstall":
        print(json.dumps(uninstall_agent(payload), ensure_ascii=False))
        return 0
    if cmd == "snapshot":
        print(json.dumps(snapshot_account(payload["spec"], payload.get("account_id") or "default"), ensure_ascii=False))
        return 0
    if cmd == "set-api-key":
        print(json.dumps(set_api_key(payload), ensure_ascii=False))
        return 0
    if cmd == "update-api-key-meta":
        print(json.dumps(update_api_key_meta(payload), ensure_ascii=False))
        return 0
    if cmd == "clear-credentials":
        print(json.dumps(clear_credentials(payload), ensure_ascii=False))
        return 0
    if cmd == "list-models":
        print(json.dumps(list_models(payload), ensure_ascii=False))
        return 0
    if cmd == "apply-models":
        print(json.dumps(apply_models(payload), ensure_ascii=False))
        return 0
    if cmd == "prepare-session":
        print(json.dumps(prepare_session(payload), ensure_ascii=False))
        return 0
    if cmd == "magpie-route":
        runtime = _auto_client_runtime()
        out = {}
        for agent, args in payload["agents"].items():
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                raise ValueError("invalid route scope")
            workspace = payload.get("workspace")
            if workspace is None or workspace == "":
                workspace = HOME
            elif not isinstance(workspace, str) or not Path(workspace).is_absolute():
                raise ValueError("invalid route workspace")
            action = payload.get("action", "status")
            review = payload.get("review", "")
            if action != "status" and (not isinstance(review, str) or not re.fullmatch(r"[a-f0-9]{64}", review)):
                raise ValueError("请重新读取路由状态后确认")
            out[agent] = runtime["magpie_route"](agent, args, cwd=workspace, action=action, review=review)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if cmd == "sync-auto-shims":
        print(json.dumps(sync_auto_shims(payload), ensure_ascii=False))
        return 0
    if cmd == "schedule-cursor":
        print(json.dumps(_schedule_cursor(payload)))
        return 0
    if cmd == "plain-launches":
        agent_id = payload["agent_id"]
        count = _auto_client_runtime()["plain_launch_count"]
        print(json.dumps({gid: count(profile_root(agent_id, gid)) for gid in payload["guest_ids"]}))
        return 0
    if cmd == "external-session-origin":
        print(json.dumps(external_session_origin(payload)))
        return 0
    if cmd == "orca-guest-restore":
        source = Path(__file__).resolve()

        def bundle_module(name):
            bundled = source.with_name(source.stem + "." + name)
            return runpy.run_path(str(bundled if bundled.is_file() else source.with_name(name)))

        response = {"runtime_id": ""}
        if sys.platform == "linux":
            path = enriched_path()
            response = bundle_module("guest-orca-restore.py")["execute"](
                payload, home=HOME, managed_data=ORCA_DATA_DIR, managed_binary=_orca_find_binary(path),
                search_path=path, transport=bundle_module("orca-codex-bridge.py")["runtime_transport"],
            )
        print(json.dumps(response))
        return 0
    if cmd == "orca-status":
        print(json.dumps(orca_status(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-codex-accounts":
        writing = payload.get("target") or payload.get("register")
        with _orca_lifecycle_lock() if writing else nullcontext():
            print(json.dumps(orca_codex_accounts(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-install":
        print(json.dumps(orca_install(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-uninstall":
        print(json.dumps(orca_uninstall(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-start":
        print(json.dumps(orca_start(payload, restart=False), ensure_ascii=False))
        return 0
    if cmd == "orca-restart":
        print(json.dumps(orca_start(payload, restart=True), ensure_ascii=False))
        return 0
    if cmd == "orca-stop":
        print(json.dumps(orca_stop(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-pair":
        print(json.dumps(orca_pair(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-sync-repos":
        print(json.dumps(orca_sync_repos(payload), ensure_ascii=False))
        return 0
    if cmd == "orca-reset-identity":
        print(json.dumps(orca_reset_identity(payload), ensure_ascii=False))
        return 0
    if cmd == "t3code-status":
        print(json.dumps(t3code_status(payload), ensure_ascii=False))
        return 0
    if cmd == "t3code-install":
        print(json.dumps(t3code_install(payload), ensure_ascii=False))
        return 0
    if cmd == "t3code-start":
        print(json.dumps(t3code_start(payload, restart=False), ensure_ascii=False))
        return 0
    if cmd == "t3code-restart":
        print(json.dumps(t3code_start(payload, restart=True), ensure_ascii=False))
        return 0
    if cmd == "t3code-stop":
        print(json.dumps(t3code_stop(payload), ensure_ascii=False))
        return 0
    if cmd == "t3code-open-url":
        print(json.dumps(t3code_open_url(payload), ensure_ascii=False))
        return 0
    if cmd == "t3code-mint-pair":
        print(json.dumps(t3code_mint_pair(payload), ensure_ascii=False))
        return 0
    if cmd == "magpie-status":
        print(json.dumps(magpie_status(payload), ensure_ascii=False))
        return 0
    if cmd == "magpie-install":
        print(json.dumps(magpie_install(payload), ensure_ascii=False))
        return 0
    if cmd == "magpie-uninstall":
        print(json.dumps(magpie_uninstall(payload), ensure_ascii=False))
        return 0
    if cmd == "magpie-start":
        print(json.dumps(magpie_start(payload, restart=False), ensure_ascii=False))
        return 0
    if cmd == "magpie-restart":
        print(json.dumps(magpie_start(payload, restart=True), ensure_ascii=False))
        return 0
    if cmd == "magpie-stop":
        print(json.dumps(magpie_stop(payload), ensure_ascii=False))
        return 0
    if cmd == "magpie-open-url":
        print(json.dumps(magpie_open_url(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-status":
        print(json.dumps(herdr_status(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-install":
        print(json.dumps(herdr_install(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-uninstall":
        print(json.dumps(herdr_uninstall(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-start":
        print(json.dumps(herdr_start(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-stop":
        print(json.dumps(herdr_stop(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-restart":
        print(json.dumps(herdr_restart(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-list":
        print(json.dumps(herdr_list(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-close":
        print(json.dumps(herdr_close(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-legacy-status":
        print(json.dumps(herdr_legacy_status(payload), ensure_ascii=False))
        return 0
    if cmd == "herdr-legacy-uninstall":
        print(json.dumps(herdr_legacy_uninstall(payload), ensure_ascii=False))
        return 0
    raise ValueError(f"unknown subcommand: {cmd}")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
