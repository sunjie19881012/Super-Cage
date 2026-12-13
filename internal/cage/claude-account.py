#!/usr/bin/python3
"""Launch the official guest CLI and export only its subscription status fields."""
import runpy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

_controller_context = {**os.environ, **globals().get("_controller_context", {})}
runtime_source = Path(__file__).resolve()
runtime_path = runtime_source.with_name("client_runtime.py")
if not runtime_path.exists():
    runtime_path = runtime_source.parent.parent / "client_runtime.py"
_runtime = runpy.run_path(runtime_path, init_globals={"_controller_context": _controller_context})
PRIVATE_MODE = _runtime.get("PRIVATE_MODE", 0o700)


if os.name == "nt":
    platform_path = Path(__file__).with_name("windows_cli_platform.py")
    if not platform_path.exists():
        platform_path = Path(__file__).parent.parent / "workbench/windows_cli_platform.py"
    _platform = runpy.run_path(platform_path, init_globals={"_controller_context": _controller_context})
    fcntl = _platform["FileLock"]
else:
    import fcntl

SHIM = "/usr/local/lib/cage-claude-bin"
OPEN = "/usr/local/libexec/cage-cli/bin/cage-open" if sys.platform == "darwin" else "/usr/local/bin/cage-open"
HELPER = "/usr/local/libexec/cage-cli/bin/cage-claude-account" if sys.platform == "darwin" and Path("/usr/local/libexec/cage-cli/bin/cage-claude-account").is_file() else "/usr/local/bin/cage-claude-account"
DEFAULT = "default"


def _is_cage_shim_dir(entry):
    if not entry:
        return True
    if entry in (SHIM, "/usr/local/lib/cage-codex-bin"):
        return True
    auto_shims = str(Path.home() / ".local/share/cage/auto-shims")
    agent_shims = str(Path.home() / ".local/share/cage/agent-shims")
    orca_shims = str(Path.home() / ".local/share/cage/orca/shims")
    t3_shims = str(Path.home() / ".local/share/cage/t3code/shims")
    scoped_t3 = str(Path.home() / ".local/share/cage/t3code/scoped-auto")
    if entry in (auto_shims, orca_shims, t3_shims, scoped_t3) or entry == agent_shims or entry.startswith(agent_shims + os.sep):
        return True
    return False
# Settings that choose another provider or carry a credential. A private
# profile never inherits them, and a shell that sets one keeps its own setup.
PROVIDER_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                      "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                      "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_GATEWAY")
# Subcommands that manage the CLI itself or a login run exactly as typed.
UNSCHEDULED = {"auth", "setup-token", "update", "upgrade", "install", "migrate-installer", "doctor",
               "mcp", "plugin", "plugins", "config", "-v", "--version", "-h", "--help"}


def shared_root():
    return Path(_controller_context["CAGE_CLI_SHARED_ROOT"]) if os.name == "nt" else Path.home() / ".local/share/cage/claude-shared"


class SharedResourceConflict(ValueError):
    pass


class SubscriptionStatusError(ValueError):
    pass


class SubscriptionStatusTimeout(SubscriptionStatusError):
    pass


def profile(account_id):
    if account_id != DEFAULT and not re.fullmatch("[0-9a-f]{24}", account_id):
        raise ValueError("invalid account ID")
    root = Path(_controller_context["CAGE_CLI_ACCOUNT_ROOT"]) if os.name == "nt" else Path.home() / ".local/share/cage/claude-accounts"
    return root / account_id


def config_directory(base):
    return Path.home() / ".claude" if base.name == DEFAULT else base / "config"


def cli_environment(base):
    env = os.environ.copy()
    # Executing the real binary must never recurse into any Cage claude shim.
    path = [p for p in env.get("PATH", os.defpath).split(os.pathsep) if not _is_cage_shim_dir(p)]
    env["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"), *path])
    if sys.platform == "darwin" and Path("/usr/local/libexec/cage-cli/bin/claude").is_file():
        env["PATH"] = "/usr/local/libexec/cage-cli/bin:/usr/local/bin:" + env["PATH"]
    if base.name == DEFAULT:
        # Let Claude resolve its normal ~/.claude.json and ~/.claude itself.
        # Preserve provider variables: an API-authenticated shell is not a
        # signed-in default subscription, even if a previous login exists.
        return _runtime["environment"](env)
    env["CLAUDE_CONFIG_DIR"] = str(config_directory(base))
    for name in PROVIDER_VARIABLES:
        env.pop(name, None)
    return _runtime["environment"](env)


def identity(binary, env, cwd, settings=(), timeout=10, pass_fds=()):
    sink = subprocess.PIPE if _controller_context.get("CAGE_REMOTE_APP_CONTAINER") == "1" else subprocess.DEVNULL
    try:
        result = subprocess.run([_runtime["path"](binary), *settings, "auth", "status"], cwd=cwd, env=env, timeout=timeout,
                                stdin=sink, stdout=subprocess.PIPE, stderr=sink, pass_fds=pass_fds)
    except subprocess.TimeoutExpired as error:
        raise SubscriptionStatusTimeout("Subscription status timed out") from error
    # Exit code 1 with JSON is the CLI's documented logged-out response. Any
    # other failure (including missing JSON) must not sign a known user out.
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError) as error:
        raise SubscriptionStatusError("Invalid subscription status") from error
    if not isinstance(data, dict):
        raise SubscriptionStatusError("Invalid subscription status")
    reported_dir = data.get("configDirectory")
    correct_dir = isinstance(reported_dir, str) and Path(reported_dir).resolve() == Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").resolve()
    if result.returncode not in (0, 1) or not correct_dir:
        raise SubscriptionStatusError("Unexpected subscription status")
    ok = (result.returncode == 0 and data.get("loggedIn") is True and data.get("authMethod") == "claude.ai"
          and data.get("apiProvider") == "firstParty")
    if not ok:
        return {"logged_in": False}
    return {"logged_in": True, "email": data.get("email"), "organization": data.get("orgId") or data.get("orgName"),
            "plan": data.get("subscriptionType")}


def subject(summary):
    if not summary.get("logged_in") or not summary.get("email"):
        return None
    email = summary["email"].strip().lower()
    organization = (summary.get("organization") or "").strip()
    return hashlib.sha256(f"{email}\n{organization}".encode()).hexdigest()


def recover_login(binary, target, source_id, expected):
    """Recover a missing file-backed login without moving an account's history."""
    if target.name == DEFAULT or source_id == DEFAULT or source_id == target.name:
        raise ValueError("recovery requires distinct private profiles")
    source = profile(source_id)
    env = cli_environment(target)
    current = identity(binary, env, Path.home())
    if subject(current) == expected:
        return current
    if subject(current) is not None:
        return {"logged_in": False}
    authenticated = identity(binary, cli_environment(source), Path.home())
    if not expected or subject(authenticated) != expected:
        return {"logged_in": False}
    credential = config_directory(source) / ".credentials.json"
    destination = config_directory(target) / ".credentials.json"
    for path in (source, target, config_directory(source), config_directory(target), credential):
        info = path.lstat()
        if path.is_symlink() or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
            raise ValueError("unexpected login file permissions")
    if not credential.is_file():
        raise ValueError("file-backed login required")
    # Publish opaque bytes only inside the guest. The hard link is atomic and
    # refuses to overwrite a credential created by a concurrent original login.
    with tempfile.NamedTemporaryFile(dir=destination.parent) as temporary:
        with credential.open("rb") as stream:
            shutil.copyfileobj(stream, temporary)
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, destination)
    # The CLI can refresh or replace this path independently of the controller.
    # Retain published credentials on failure: checking file identity before an
    # unlink cannot prevent deleting a concurrent login's replacement.
    recovered = identity(binary, env, Path.home())
    return recovered if subject(recovered) == expected else {"logged_in": False}


def json_file(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def valid_window(data, now):
    if not isinstance(data, dict):
        return None
    used, reset = data.get("used_percentage"), data.get("resets_at")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    if type(reset) != int or (reset != 0 and reset <= now):
        return None
    return {"used_percentage": used, "resets_at": reset}


def read_quota(base):
    try:
        stored = json_file(base / "quota.json")
    except (ValueError, OSError):
        return None
    if not isinstance(stored, dict):
        return None
    digest = stored.get("identity", "")
    seen = stored.get("observed_at")
    now = int(time.time())
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest) or type(seen) != int or not 0 < seen <= now:
        return None
    result = {}
    for key in ("five_hour", "seven_day"):
        window = valid_window(stored.get(key), now)
        if window:
            window_seen = stored[key].get("observed_at", seen)
            if type(window_seen) == int and 0 < window_seen <= now:
                result[key] = {**window, "observed_at": window_seen}
    if result:
        return {**result, "identity": digest, "observed_at": seen}
    return None


def save_usage(base, data, expected, confirm_subject, query_started=None, deadline=None):
    rate = data.get("rate_limits")
    if not isinstance(rate, dict):
        return
    now = int(time.time())
    with (base / "quota.lock").open("a") as lock:
        if deadline is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("usage cache busy")
                    time.sleep(.05)
        path = base / "quota.json"
        previous = read_quota(base) or {}
        if previous.get("identity") != expected:
            previous = {}
        windows = {}
        changed = False
        for key in ("five_hour", "seven_day"):
            old = previous.get(key)
            new = valid_window(rate.get(key), now)
            # /usage and the status line can round the same reset one second apart.
            # Keep the existing boundary so redraws cannot drift it or reset usage.
            if old and new and old["resets_at"] and new["resets_at"] and abs(new["resets_at"] - old["resets_at"]) == 1:
                new["resets_at"] = old["resets_at"]
            # A redraw of an older terminal must not roll back the more recent
            # account window observed in another conversation.
            redraw = query_started is None and old and new and all(old[field] == new[field] for field in ("resets_at", "used_percentage"))
            older = old and new and (0 < new["resets_at"] < old["resets_at"] or
                    (query_started is None and old["resets_at"] == new["resets_at"] and new["used_percentage"] < old["used_percentage"]))
            if old and (not new or redraw or older or (query_started is not None and old["observed_at"] > query_started)):
                windows[key] = old
            elif new:
                windows[key] = {**new, "observed_at": now}
                changed = True
        # A user can run /login in an open Claude process. Ask the CLI for
        # its identity on changed readings only; never infer it from a path.
        if changed and expected and confirm_subject() == expected:
            windows["observed_at"] = now
            windows["identity"] = expected
            with tempfile.NamedTemporaryFile(mode="w", dir=base, delete=False) as tmp:
                json.dump(windows, tmp, separators=(",", ":"))
            os.replace(tmp.name, path)


def reported_window(percent, stamp, now):
    reset = 0
    if stamp is not None:
        try:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return None
            reset = int(dt.timestamp())
        except (AttributeError, ValueError, OverflowError):
            return None
    return valid_window({"used_percentage": percent, "resets_at": reset}, now)


def usage_windows(raw, now):
    # SDKControlGetUsageResponse is the structured /usage report. The input
    # contains one control request and no user prompt or generate request.
    report = None
    for line in raw.splitlines():
        message = json.loads(line)
        if message.get("type") in ("user", "assistant"):
            raise ValueError("unexpected conversation during usage query")
        if message.get("type") == "result" and (message.get("is_error") or message.get("num_turns") != 0):
            raise ValueError("unexpected inference result")
        if message.get("type") == "control_response":
            response = message.get("response") or {}
            if response.get("request_id") == "quota":
                if report is not None or response.get("subtype") != "success":
                    raise ValueError("failed usage response")
                report = response.get("response")
    if not isinstance(report, dict) or type(report.get("rate_limits_available")) is not bool:
        raise ValueError("missing structured usage response")
    session = report.get("session")
    if not isinstance(session, dict) or session.get("total_cost_usd") != 0 or session.get("model_usage"):
        raise ValueError("unexpected model use")
    if not report["rate_limits_available"]:
        return False, {}
    rate = report.get("rate_limits") or {}
    windows = {}
    for key in ("five_hour", "seven_day"):
        meter = rate.get(key)
        if isinstance(meter, dict):
            reading = reported_window(meter.get("utilization"), meter.get("resets_at"), now)
            if reading:
                windows[key] = reading
    # Some servers supply the unscoped windows in limits[] instead. A
    # model-specific quota never substitutes for an account's weekly window.
    candidates = {"session": "five_hour", "weekly_all": "seven_day"}
    rows = {}
    ambiguous = set()
    for row in rate.get("limits") or ():
        if not isinstance(row, dict):
            continue
        key = candidates.get(row.get("kind"))
        if not key or key in windows or key in ambiguous:
            continue
        reading = reported_window(row.get("percent"), row.get("resets_at"), now)
        if reading and key in rows and rows[key] != reading:
            ambiguous.add(key)
            del rows[key]
        elif reading:
            rows[key] = reading
    return True, {**rows, **windows}


def changed_identity():
    return {"logged_in": False, "usage_status": "identity_changed", "usage_checked_at": int(time.time())}


def model_catalog(raw):
    models = []
    seen = set()
    for line in raw.splitlines():
        message = json.loads(line)
        if message.get("type") in ("user", "assistant", "result"):
            raise ValueError("unexpected conversation during catalog query")
        if message.get("type") != "control_response":
            continue
        reply = message.get("response") or {}
        if reply.get("request_id") != "catalog" or reply.get("subtype") != "success":
            continue
        for entry in (reply.get("response") or {}).get("models", []):
            key = entry.get("value")
            if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:@/-]{0,127}", key) or key in seen:
                continue
            seen.add(key)
            label = entry.get("displayName")
            levels = entry.get("supportedEffortLevels") or []
            efforts = [v for v in ("low", "medium", "high", "xhigh", "max")
                       if entry.get("supportsEffort") is not False and isinstance(levels, list) and v in levels]
            models.append({"id": key, "label": label[:128] if isinstance(label, str) else key, "efforts": efforts})
    return {"models": models[:64]}


def query_models(binary, env, expected):
    if not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError("missing expected account")
    options = ["--setting-sources", "user", "--settings", '{"disableAllHooks":true}']
    command = [_runtime["path"](binary), *options, "-p", "--input-format", "stream-json", "--verbose",
               "--output-format", "stream-json", "--no-session-persistence", "--strict-mcp-config", "--tools", ""]
    request = {"type": "control_request", "request_id": "catalog", "request": {"subtype": "initialize"}}
    with tempfile.TemporaryDirectory(prefix="cage-claude-models-") as cwd:
        if subject(identity(binary, env, cwd, options, timeout=3)) != expected:
            return {"models": []}
        result = subprocess.run(command, cwd=cwd, env=env, timeout=7, input=(json.dumps(request) + "\n").encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if result.returncode or len(result.stdout) > 2 << 20 or subject(identity(binary, env, cwd, options, timeout=3)) != expected:
            return {"models": []}
        return model_catalog(result.stdout)


def invoke_usage(binary, env, cwd, options, timeout):
    command = [_runtime["path"](binary), *options, "-p", "--input-format", "stream-json", "--verbose", "--output-format", "stream-json",
               "--no-session-persistence", "--strict-mcp-config", "--tools", ""]
    request = {"type": "control_request", "request_id": "quota", "request": {"subtype": "get_usage", "skip_behaviors": True}}
    result = subprocess.run(command, cwd=cwd, env=env, timeout=timeout, input=(json.dumps(request) + "\n").encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if result.returncode != 0 or len(result.stdout) > (2 << 20):
        raise ValueError("usage command failed")
    return usage_windows(result.stdout, int(time.time()))


def query_usage(binary, env, base, expected):
    if not expected or not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError("missing expected account")
    deadline = time.monotonic() + 12
    started = int(time.time())
    status = "error"
    summary = {}
    options = ["--setting-sources", "user", "--settings", '{"disableAllHooks":true}']
    with tempfile.TemporaryDirectory(prefix="cage-claude-usage-") as cwd:
        try:
            summary = identity(binary, env, cwd, options, timeout=4)
            if subject(summary) != expected:
                return changed_identity()
            # Reserve time to recheck the actual identity after the command.
            timeout = min(8, deadline - time.monotonic() - 2)
            try:
                available, windows = invoke_usage(binary, env, cwd, options, max(.1, timeout))
            except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
                windows = None
            after = identity(binary, env, cwd, options, timeout=max(.1, min(4, deadline - time.monotonic())))
            if subject(after) != expected:
                return changed_identity()
            summary = after
            if windows:
                base.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
                save_usage(base, {"rate_limits": windows}, expected, lambda: expected, started, deadline)
            if windows is not None:
                status = {0: "unavailable", 1: "partial", 2: "reported"}[len(windows)] if available else "not_applicable"
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            # The CLI can print project/account data even on failure.
            # The host needs a reason category and only verified window data.
            pass
    if subject(summary) == expected:
        previous = read_quota(base)
        if previous and previous["identity"] == expected:
            summary["quota"] = previous
            if status == "unavailable":
                status = "cached"
    summary.update(usage_status=status, usage_checked_at=int(time.time()))
    return summary


def user_status_line(base):
    if os.name == "nt":
        policy = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ClaudeCode"
    elif sys.platform == "darwin":
        policy = Path("/Library/Application Support/ClaudeCode")
    else:
        policy = Path("/etc/claude-code")
    managed = [policy / "managed-settings.json"]
    if os.name != "nt":
        managed.extend((policy / "managed-settings.d").glob("*.json"))
    try:
        for path in managed:
            settings = json_file(path)
            if not isinstance(settings, dict) or "statusLine" in settings or settings.get("allowManagedHooksOnly"):
                return None
        folders = (Path.cwd(), *Path.cwd().parents)
        personal = [folder / ".claude" / name for name in ("settings.local.json", "settings.json") for folder in folders]
        user = config_directory(base) / "settings.json"
        shared = Path.home() / ".claude/settings.json"
        for path in (*personal, user, *([shared] if user != shared else [])):
            settings = json_file(path)
            if not isinstance(settings, dict):
                return None
            if "statusLine" in settings:
                line = settings["statusLine"]
                return line if isinstance(line, dict) and line.get("type") == "command" and isinstance(line.get("command"), str) else None
    except (OSError, ValueError):
        return None
    return {}


def has_status_line(base):
    # Older controllers use this to decide whether to yield to Claude. Install
    # the Cage wrapper for a personal command too, so it can chain that command.
    return user_status_line(base) is None


def status_line_setting(base, account_id):
    line = user_status_line(base)
    if line is not None:
        return {**line, "type": "command", "command": _runtime["command_text"](__file__, ["statusline", account_id])}
    return None


def render_user_status_line(base, account_id, raw):
    line = user_status_line(base) or {}
    command = line.get("command")
    if not command or command == _runtime["command_text"](__file__, ["statusline", account_id]):
        return None
    try:
        with subprocess.Popen(command, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=os.name != "nt") as process:
            try:
                stdout, _ = process.communicate(raw, timeout=2)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    process.kill()
                    process.stdout.close()
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait()
                return None
            if process.returncode == 0 and stdout.strip():
                return stdout
    except (OSError, ValueError):
        pass
    return None


def settings_flags(args):
    flags = []
    iterator = iter(args)
    for arg in iterator:
        if arg == "--":
            break
        key, equals, _ = arg.partition("=")
        if key in ("--settings", "--setting-sources"):
            flags.append(arg)
            if not equals:
                value = next(iterator, None)
                if value is None:
                    raise ValueError("missing CLI setting")
                flags.append(value)
    return flags


def shared_profile_resources(base):
    """Share local customizations; credentials, synced skills and history stay private."""
    config = config_directory(base)
    common = Path.home() / ".claude"
    common.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    if config == common:
        return
    lock_dir = shared_root()
    lock_dir.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    with (lock_dir / "resources.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        conflict = "账号的技能或指令与共用资料同名冲突，请先核对 ~/.claude 中的对应文件；原文件已保留"
        def check(local, shared):
            if (local.is_symlink() or os.name == "nt" and local.is_junction()):
                if local.resolve() != shared.resolve():
                    raise SharedResourceConflict(conflict)
            elif local.exists() and shared.exists():
                if local.is_dir() and shared.is_dir():
                    for child in local.iterdir():
                        check(child, shared / child.name)
                elif not (local.is_file() and shared.is_file() and local.read_bytes() == shared.read_bytes()):
                    raise SharedResourceConflict(conflict)
        def merge(local, shared):
            if (local.is_symlink() or os.name == "nt" and local.is_junction()):
                if local.resolve() == shared.resolve():
                    return
                raise SharedResourceConflict(conflict)
            if local.exists():
                if local.is_dir() and shared.is_dir():
                    for child in list(local.iterdir()):
                        merge(child, shared / child.name)
                        if child.is_symlink():
                            child.unlink()
                    local.rmdir()
                elif not shared.exists():
                    shared.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
                    local.rename(shared)
                elif local.is_file() and shared.is_file() and local.read_bytes() == shared.read_bytes():
                    # Keep a recoverable copy before replacing a local resource.
                    backup = lock_dir / "backups" / base.name / local.relative_to(config)
                    backup.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
                    if not backup.exists():
                        shutil.copy2(local, backup)
                    local.unlink()
                else:
                    # Never choose which conflicting instruction or skill wins.
                    raise SharedResourceConflict(conflict)
            if not shared.exists():
                if local.name in ("CLAUDE.md", "AGENTS.md"):
                    shared.touch(mode=0o600)
                else:
                    shared.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
            local.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
            if os.name == "nt":
                _platform["resource_link"](local, shared)
            else:
                local.symlink_to(shared, target_is_directory=shared.is_dir())
        # claude.ai downloads skills into skills/synced. Keep that subtree
        # account-specific; link only locally installed skill entries.
        local, shared = config / "skills", common / "skills"
        local.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
        shared.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
        names = {p.name for folder in (local, shared) for p in folder.iterdir()} - {"synced"}
        resources = [(config / name, common / name) for name in
                     ("commands", "agents", "rules", "agent-memory", "CLAUDE.md", "AGENTS.md")]
        resources += [(local / name, shared / name) for name in sorted(names)]
        # Validate every resource before moving any of them. A late conflict
        # must leave the account's existing directory layout usable.
        for source, destination in resources:
            check(source, destination)
        for source, destination in resources:
            if source.exists() and not source.is_symlink():
                backup = lock_dir / "backups" / base.name / source.relative_to(config)
                if backup.exists():
                    backup = backup.with_name(backup.name + "-" + str(time.time_ns()))
                backup.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
                if source.is_dir():
                    shutil.copytree(source, backup, symlinks=True)
                else:
                    shutil.copy2(source, backup)
            merge(source, destination)


def shared_launch_arguments(base, args, settings_fd=None):
    """Apply a stable project memory location without sharing auth/settings files."""
    lock_dir = shared_root()
    lock_dir.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    with (lock_dir / "resources.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return shared_launch_arguments_locked(base, args, settings_fd)


def shared_memory_path(memory):
    """Recover only an owned memory directory; never replace runtime executables."""
    try:
        return _runtime["path"](memory)
    except _runtime["RuntimePathConflict"] as error:
        alias = error.alias
    if alias.is_symlink() or not alias.is_dir() or os.name == "nt" and alias.is_junction():
        raise SharedResourceConflict("项目记忆的运行路径异常，原数据已保留，请同步环境组件后重试")
    if os.name != "nt" and alias.stat().st_uid != os.getuid():
        raise SharedResourceConflict("项目记忆的运行路径归属异常，原数据已保留，请检查目录权限")
    # Inspect the entire tree before copying. A conflicting note must never be
    # overwritten, and links must not redirect recovery outside this directory.
    entries = sorted(alias.rglob("*"))
    for source in entries:
        destination = memory / source.relative_to(alias)
        if source.is_symlink() or os.name == "nt" and source.is_junction() or destination.is_symlink():
            raise SharedResourceConflict("项目记忆包含异常链接，原数据已保留，请先核对记忆目录")
        if source.is_dir():
            conflict = destination.exists() and not destination.is_dir()
        elif source.is_file():
            conflict = destination.exists() and (not destination.is_file() or source.read_bytes() != destination.read_bytes())
        else:
            conflict = True
        if conflict:
            raise SharedResourceConflict("项目记忆存在同名内容冲突，两份记忆均已保留，请先核对后重试")
    backup = shared_root() / "backups/runtime-memory" / (alias.name + "-" + str(time.time_ns()))
    backup.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    shutil.copytree(alias, backup, symlinks=True)
    for source in entries:
        destination = memory / source.relative_to(alias)
        if source.is_dir():
            destination.mkdir(mode=PRIVATE_MODE, exist_ok=True)
        else:
            # Exclusive publication also preserves a note written by an active
            # CLI after preflight. On failure both the source and backup remain.
            try:
                with destination.open("xb") as output, source.open("rb") as input:
                    shutil.copyfileobj(input, output)
            except FileExistsError:
                if not destination.is_file() or destination.read_bytes() != source.read_bytes():
                    raise SharedResourceConflict("项目记忆在恢复期间发生冲突，两份记忆均已保留，请先核对后重试")
    # Retain the original directory too: an older process may still hold it
    # open or write to it. Nothing in recovery recursively deletes user notes.
    alias.rename(alias.with_name(backup.name + ".recovered"))
    return _runtime["path"](memory)


SHARED_ENV_PREFIXES = ("CLAUDE_CODE_", "DISABLE_", "ENABLE_", "MAX_", "BASH_", "MCP_")
PRIVATE_ENV_PREFIXES = ("CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_", "CLAUDE_CODE_CLIENT_", "CLAUDE_CODE_OAUTH", "CLAUDE_CODE_API_")
PRIVATE_ENV_WORDS = {"KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH", "OAUTH", "CREDENTIAL", "CREDENTIALS", "COOKIE",
                     "PROXY", "URL", "HOST", "ENDPOINT", "REGION", "PROJECT", "PROFILE", "ACCOUNT", "ORG",
                     "HELPER", "CERT", "CERTS", "CA"}


def shared_env_variable(name):
    """A shared env variable may toggle CLI behavior but never routing or login."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
        return False
    if not name.startswith(SHARED_ENV_PREFIXES) or name.startswith(PRIVATE_ENV_PREFIXES):
        return False
    return not PRIVATE_ENV_WORDS.intersection(name.split("_"))


def shared_launch_arguments_locked(base, args, settings_fd):
    directory = Path.cwd().resolve()
    try:
        git = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             cwd=directory, capture_output=True, text=True, timeout=2)
        if git.returncode == 0:
            common_git = Path(git.stdout.strip())
            if common_git.name == ".git":
                directory = common_git.parent.resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    key = re.sub(r"[^a-zA-Z0-9]", "-", str(directory))
    if len(key) > 180:
        key = key[:140] + "-" + hashlib.sha256(str(directory).encode()).hexdigest()[:32]
    memory = Path.home() / ".claude/projects" / key / "memory"
    own_memory = config_directory(base) / "projects" / key / "memory"
    memory.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    # Retain pre-existing account notes. Colliding files remain in their
    # original directory and block automatic consolidation until reviewed.
    if own_memory != memory and own_memory.exists() and not (own_memory.is_symlink() or os.name == "nt" and own_memory.is_junction()):
        sources = [source for source in own_memory.rglob("*") if source.is_file()]
        for source in sources:
            destination = memory / source.relative_to(own_memory)
            if destination.exists() and (not destination.is_file() or destination.read_bytes() != source.read_bytes()):
                raise SharedResourceConflict("账号的项目记忆与共用记忆冲突，原记忆已保留，请先核对")
        for source in sources:
            if source.is_file():
                destination = memory / source.relative_to(own_memory)
                if destination.exists() and destination.read_bytes() != source.read_bytes():
                    raise SharedResourceConflict("账号的项目记忆与共用记忆冲突，原记忆已保留，请先核对")
                destination.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
                if not destination.exists():
                    shutil.copy2(source, destination)
        backup = shared_root() / "backups" / base.name / "projects" / key / "memory"
        backup.parent.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
        if backup.exists():
            backup = backup.with_name(backup.name + "-" + str(time.time_ns()))
        own_memory.rename(backup)
        if os.name == "nt":
            _platform["resource_link"](own_memory, memory)
        else:
            own_memory.symlink_to(memory, target_is_directory=True)
    settings = {"autoMemoryDirectory": shared_memory_path(memory)}
    # Only local behavior is shared. Never copy apiKeyHelper, login/org
    # constraints, OAuth metadata, account-synced remote configuration, or an
    # env variable that could select a provider or carry a credential.
    common_settings = json_file(Path.home() / ".claude/settings.json")
    shared_keys = {"model", "permissions", "hooks", "statusLine", "attribution", "language",
                   "effortLevel", "alwaysThinkingEnabled", "includeCoAuthoredBy", "respectGitignore",
                   "spinnerTipsEnabled", "outputStyle", "disableAllHooks", "includeGitInstructions",
                   "theme", "skipDangerousModePermissionPrompt", "tui", "autoMemoryEnabled"}
    if isinstance(common_settings, dict):
        settings.update({key: value for key, value in common_settings.items() if key in shared_keys})
        # Feature flags such as Code Mode are switched on through env.
        if isinstance(common_settings.get("env"), dict):
            shared_env = {name: value for name, value in common_settings["env"].items()
                          if isinstance(value, str) and shared_env_variable(name)}
            if shared_env:
                settings["env"] = shared_env
    # Respect an explicit memory location in existing user/project settings.
    paths = [Path.home() / ".claude/settings.json", config_directory(base) / "settings.json"]
    for parent in reversed((Path.cwd(), *Path.cwd().parents)):
        paths += [parent / ".claude/settings.json", parent / ".claude/settings.local.json"]
    for path in paths:
        stored = json_file(path)
        if path != Path.home() / ".claude/settings.json" and isinstance(stored, dict):
            # Let the CLI's normal profile/project precedence decide these
            # values. A shared default must not turn into a command-line override.
            for key in shared_keys & stored.keys():
                settings.pop(key, None)
            if isinstance(stored.get("env"), dict) and isinstance(settings.get("env"), dict):
                for name in stored["env"]:
                    settings["env"].pop(name, None)
                if not settings["env"]:
                    settings.pop("env")
        if isinstance(stored, dict) and "autoMemoryDirectory" in stored:
            settings["autoMemoryDirectory"] = stored["autoMemoryDirectory"]
    result, iterator = [], iter(args)
    for arg in iterator:
        if arg == "--":
            result += [arg, *iterator]
            break
        if arg == "--settings" or arg.startswith("--settings="):
            value = next(iterator) if arg == "--settings" else arg.split("=", 1)[1]
            supplied = json.loads(value) if value.lstrip().startswith("{") else json.loads(Path(value).read_text())
            if isinstance(supplied, dict) and isinstance(supplied.get("env"), dict) and isinstance(settings.get("env"), dict):
                # Explicit launch settings win variable by variable.
                supplied = {**supplied, "env": {**settings["env"], **supplied["env"]}}
            settings.update(supplied)
        else:
            result.append(arg)
    data = json.dumps(settings, separators=(",", ":")).encode()
    if settings_fd is not None:
        # Mobile launch deliberately keeps settings in an anonymous file.
        # Sharing local defaults must not persist its provider material.
        with os.fdopen(os.dup(settings_fd), "r+b") as snapshot:
            snapshot.seek(0)
            snapshot.truncate()
            snapshot.write(data)
            snapshot.flush()
            snapshot.seek(0)
        return ["--settings", "/dev/fd/" + str(settings_fd), *result]
    folder = base / "launch-settings"
    folder.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    path = folder / (hashlib.sha256(data).hexdigest() + ".json")
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
            stream.write(data)
            temporary = stream.name
        os.replace(temporary, path)
    return ["--settings", _runtime["path"](path), *result]


def main(args, *, mobile_settings_fd=None, verify_mobile=None, quiet=False, before_exec=None):
    mode, account_id, *rest = args
    if mode == "quotas":
        result = {}
        for candidate in [account_id, *rest]:
            base = profile(candidate)
            quota = read_quota(base)
            count = _runtime["plain_launch_count"](base)
            if count:
                quota = {**(quota or {}), "plain_launches": count}
            if quota:
                result[candidate] = quota
        print(json.dumps(result))
        return 0
    base = profile(account_id)
    if account_id == DEFAULT and mode == "login":
        raise ValueError("new logins require a private profile")
    if mode in ("usage", "snapshot") and account_id == DEFAULT and not config_directory(base).is_dir():
        print(json.dumps(changed_identity() if mode == "usage" else {"logged_in": False}))
        return 0
    original_umask = os.umask(0o077)
    if account_id != DEFAULT:
        config_directory(base).mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    elif mode == "statusline":
        base.mkdir(mode=PRIVATE_MODE, parents=True, exist_ok=True)
    env = cli_environment(base)
    if account_id == DEFAULT:
        directory = env.get("CLAUDE_CONFIG_DIR") or str(config_directory(base))
        endpoint = env.get("ANTHROPIC_BASE_URL", "").rstrip("/")
        if Path(directory).resolve() != config_directory(base).resolve() or endpoint not in ("", "https://api.anthropic.com"):
            if mode in ("snapshot", "usage"):
                print(json.dumps(changed_identity() if mode == "usage" else {"logged_in": False}))
                return 0
            raise ValueError("not the default subscription configuration")
    binary = os.environ.get("CAGE_CLI_BINARY") if os.name == "nt" else shutil.which("claude", path=env["PATH"])
    if not binary:
        raise ValueError("Claude is not installed")
    if mode == "models":
        if len(rest) != 1:
            raise ValueError("models requires an expected account")
        print(json.dumps(query_models(binary, env, rest[0])))
        return 0
    if mode == "recover-login":
        if len(rest) != 2:
            raise ValueError("recovery requires source and expected identity")
        print(json.dumps(recover_login(binary, base, *rest)))
        return 0
    if mode == "usage":
        if len(rest) != 1:
            raise ValueError("usage requires an expected account")
        print(json.dumps(query_usage(binary, env, base, rest[0])))
        return 0
    expected = _controller_context.get("CAGE_CLAUDE_SUBJECT")
    if mode == "statusline":
        raw = sys.stdin.buffer.read((1 << 20) + 1)
        if len(raw) <= 1 << 20:
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    save_usage(base, payload, expected, lambda: subject(identity(binary, env, Path.cwd())),
                               deadline=time.monotonic() + 1)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            output = render_user_status_line(base, account_id, raw)
            if output:
                sys.stdout.buffer.write(output)
                return 0
        print("Claude")
        return 0
    if mode == "snapshot":
        summary = identity(binary, env, Path.home())
        quota = read_quota(base)
        if quota and quota["identity"] == subject(summary):
            summary["quota"] = quota
        if account_id == DEFAULT:
            count = _runtime["plain_launch_count"](base)
            if count:
                summary["plain_launches"] = count
        print(json.dumps(summary))
        return 0
    if mode == "login":
        if os.name != "nt":
            env["BROWSER"] = _runtime["launcher"](OPEN, executable=True, arguments=["--login-id", account_id])
        # Set the handler before spawning so SSH/window closure also disposes
        # the ephemeral browser and its cookies.
        def interrupted(_signum, _frame):
            raise KeyboardInterrupt()
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, interrupted)
        signal.signal(signal.SIGTERM, interrupted)
        try:
            with _runtime["launch_guard"](base, login=True):
                (base / "quota.json").unlink(missing_ok=True)
                return subprocess.call([_runtime["path"](binary), "auth", "login", *([] if os.name == "nt" else ["--claudeai"])], cwd=Path.home(), env=env)
        finally:
            if os.name != "nt":
                subprocess.run([OPEN, "--login-id", account_id, "--finish-login"], env=os.environ, timeout=8, check=False,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if mode == "run":
        shared_profile_resources(base)
        if not settings_flags(rest) and (status_line := status_line_setting(base, account_id)):
            rest = ["--settings", json.dumps({"statusLine": status_line}), *rest]
        controlled_bridge = _runtime["controlled_bridge_arguments"]
        if not (controlled_bridge(rest) or (sys.platform == "linux" and controlled_bridge(rest, auto=True))):
            rest = shared_launch_arguments(base, rest, mobile_settings_fd)
            rest = _runtime["personal_claude_arguments"](rest)
        # Profile/project settings can override inherited authentication. Check
        # the actual CLI method in the project before launching the conversation.
        options = settings_flags(rest)
        # A mobile turn verifies and executes with the same anonymous settings
        # snapshot. Keep its descriptor open across the auth-status child.
        pass_fds = () if mobile_settings_fd is None else (mobile_settings_fd,)
        reading = identity(binary, env, Path.cwd(), options, pass_fds=pass_fds) if expected else None
        if not expected or subject(reading) != expected:
            if not quiet:
                print("此项目未使用所选 Claude 订阅。请检查项目配置和账号登录状态。", file=sys.stderr)
            return 1
        if mobile_settings_fd is not None:
            verify_mobile(reading)
            os.lseek(mobile_settings_fd, 0, os.SEEK_SET)
        # The private profile is ready. Claude and its tools must create files
        # in the shared project using the user's usual umask.
        os.umask(original_umask)
        if os.name == "nt":
            return subprocess.call([_runtime["path"](binary), *rest], env=env)
        if before_exec is not None:
            before_exec()
        os.execve(binary, [binary, *rest], env)
    raise ValueError("unknown operation")


def macos_open(args):
    login = _controller_context.get("CAGE_CLAUDE_LOGIN", "")
    if len(args) == 3 and args[0] == "--login-id":
        login, args = args[1], args[2:]
    if len(args) != 1 or not re.fullmatch("[0-9a-f]{24}", login):
        return 2
    finish = args[0] == "--finish-login"
    data = {"action": "login-finish" if finish else "login-open", "login": login}
    if not finish:
        import ipaddress
        from urllib.parse import urlsplit
        url = urlsplit(args[0])
        hostname = (url.hostname or "").lower().strip()
        builtin_hosts = {
            "claude.ai", "claude.com", "console.anthropic.com", "platform.claude.com", "platform.anthropic.com",
            "auth.openai.com", "chatgpt.com", "platform.openai.com",
            "accounts.google.com", "oauth2.googleapis.com", "aistudio.google.com",
            "github.com", "auth.githubcopilot.com",
            "opencode.ai", "openrouter.ai",
            "chat.qwen.ai", "qwen.ai", "account.aliyun.com", "dashscope.console.aliyun.com",
            "ampcode.com", "sourcegraph.com",
            "app.cline.bot", "cline.bot", "auth.cline.bot",
            "cursor.com", "authenticator.cursor.sh",
            "console.mistral.ai", "mistral.ai",
            "code.kimi.com", "kimi.com", "platform.moonshot.cn", "platform.moonshot.ai",
            "app.factory.ai", "auth.factory.ai", "factory.ai",
            "pi.dev",
        }
        host_re = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
        raw_extra = os.environ.get("CAGE_LOGIN_ALLOWED_HOSTS") or _controller_context.get("CAGE_LOGIN_ALLOWED_HOSTS", "")
        extra_hosts = []
        for item in raw_extra.split(","):
            candidate = item.strip().lower()
            if not candidate or len(candidate) > 253 or not host_re.fullmatch(candidate):
                continue
            if candidate == "localhost" or candidate.endswith(".local") or candidate.endswith(".internal"):
                continue
            try:
                ipaddress.ip_address(candidate)
                continue
            except ValueError:
                pass
            if candidate not in extra_hosts:
                extra_hosts.append(candidate)
            if len(extra_hosts) >= 32:
                break
        try:
            port = url.port
        except ValueError:
            return 2
        if len(args[0]) > 8192 or url.scheme != "https" or port is not None or url.username or url.password or (hostname not in builtin_hosts and hostname not in extra_hosts):
            return 2
        data["url"] = args[0]
        if extra_hosts:
            data["allowed_hosts"] = extra_hosts
    address = Path.home() / "Library/Application Support/Cage/Login/open.sock"
    owner = address.lstat()
    if not stat.S_ISSOCK(owner.st_mode) or owner.st_uid != os.getuid() or owner.st_mode & 0o077:
        return 1
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(12)
        client.connect(str(address))
        client.sendall(json.dumps(data).encode())
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as reply:
            return 0 if reply.read(4) == b"OK" else 1


def launch_candidates(schedule, now=None):
    return _runtime["native_launch_candidates"](
        schedule, profile, lambda base, _: read_quota(base), allow_default=True, now=now)


def requested_resume(args):
    """Keep picker searches and explicit arguments in the vendor CLI's argv."""
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if arg in ("--continue", "-c"):
            return ""
        if arg in ("--resume", "-r"):
            value = args[index + 1] if index + 1 < len(args) else ""
        elif arg.startswith(("--resume=", "-r=")):
            value = arg.partition("=")[2]
        else:
            continue
        if _runtime["_THREAD_ID"].fullmatch(value):
            return value.lower()
        if not value.startswith("-") and value.endswith(".jsonl"):
            return value
        return ""
    return None


def auto(args):
    """Start a usable managed account, or preserve an explicit/default invocation."""
    required = os.environ.pop("CAGE_REQUIRE_CLAUDE_SCHEDULE", "") == "1"
    disabled = os.environ.get("CAGE_ACCOUNT_SCHEDULING", "").strip().lower() in ("0", "off", "false", "no")
    pinned = os.environ.get("CAGE_CLAUDE_ACCOUNT_ID", "")
    if not disabled and pinned not in ("", "auto", DEFAULT):
        return entrypoint(["run", pinned, *args])
    explicit = disabled or pinned == DEFAULT or any(os.environ.get(name) for name in ("CLAUDE_CONFIG_DIR", *PROVIDER_VARIABLES))
    if not explicit and not (args and args[0] in UNSCHEDULED):
        launch = profile(DEFAULT).parent / "launch.json"
        def read_schedule():
            try:
                schedule = json.loads(launch.read_text())
            except FileNotFoundError:
                return None if required else {"managed": False, "accounts": []}
            except (OSError, ValueError):
                return None
            return schedule if isinstance(schedule, dict) and isinstance(schedule.get("accounts"), list) else None

        schedule = read_schedule()
        thread = requested_resume(args)
        if thread is None and (schedule or {}).get("mode") != "manual":
            route = _runtime["magpie_launch_route"]("claude", args)
            if route in ("magpie", "native"):
                schedule = {"managed": False, "accounts": []}
            elif route != "cage":
                return 78
        if schedule is None:
            print("无法读取 Super Cage 的 Claude 调度配置。请同步环境组件后重试。", file=sys.stderr)
            return 78
        if _runtime["native_schedule_managed"](schedule):
            mask = os.umask(0)
            os.umask(mask)
            if thread is not None:
                try:
                    roster = schedule.get("history_accounts", schedule["accounts"])
                    selected = _runtime["history_account"](roster, lambda account: config_directory(profile(account)),
                                                           _runtime["claude_history"], thread)
                except KeyboardInterrupt:
                    return 130
                except ValueError as error:
                    print(error, file=sys.stderr)
                    return 78
                if selected is None:
                    return 0
                account, expected = selected
                _controller_context["CAGE_CLAUDE_SUBJECT"] = expected
                try:
                    with _runtime["launch_guard"](profile(account)):
                        return main(["run", account, *args]) or 0
                except KeyboardInterrupt:
                    return 130
                except (OSError, ValueError, subprocess.SubprocessError, TypeError):
                    print("无法打开原账号的 Claude 会话。请检查原账号的登录状态或稍后重试。", file=sys.stderr)
                    return 78
                finally:
                    os.umask(mask)
                    _controller_context.pop("CAGE_CLAUDE_SUBJECT", None)

            def start(_schedule, item, before_exec):
                _controller_context["CAGE_CLAUDE_SUBJECT"] = item["subject"]
                try:
                    main(["run", item["id"], *args], quiet=True, before_exec=before_exec)
                finally:
                    os.umask(mask)
                    _controller_context.pop("CAGE_CLAUDE_SUBJECT", None)

            try:
                mode, pin = _runtime["admit_account_launch"](launch.parent, read_schedule, launch_candidates, profile, start)
            except KeyboardInterrupt:
                return 130
            except (OSError, ValueError):
                print("无法读取 Super Cage 的 Claude 调度配置。请同步环境组件后重试。", file=sys.stderr)
                return 78
            if pin:
                print("此项目绑定的 Claude 账号不可用。请检查项目绑定、登录状态和额度后重试。", file=sys.stderr)
            elif mode == "manual":
                print("手动选择的 Claude 账号不可用。请检查登录状态和额度，或在账号管理中重新选择。", file=sys.stderr)
            else:
                print("暂无可启动的 Super Cage Claude 账号。请检查登录状态、参与状态和额度后重试。", file=sys.stderr)
            return 78
    path = os.pathsep.join([str(Path.home() / ".local/bin"), *(
        p for p in os.environ.get("PATH", os.defpath).split(os.pathsep) if not _is_cage_shim_dir(p))])
    binary = shutil.which("claude", path=path)
    if not binary:
        print("未找到 claude 命令。", file=sys.stderr)
        return 127
    if not args or args[0] not in UNSCHEDULED:
        args = _runtime["personal_claude_arguments"](args)
    os.execv(binary, [binary, *args])


def entrypoint(args):
    if args[:1] == ["auto"] and os.name != "nt":
        return auto(args[1:])
    try:
        if args[:1] == ["run"] and len(args) >= 2 and os.name != "nt":
            try:
                with _runtime["launch_guard"](profile(args[1]), track=False):
                    return main(args)
            except BlockingIOError:
                print("所选 Claude 账号正在登录，请稍后重试。", file=sys.stderr)
                return 78
        return macos_open(args) if sys.platform == "darwin" and Path(sys.argv[0]).name == "cage-open" else main(args)
    except KeyboardInterrupt:
        return 130
    except SharedResourceConflict as error:
        print(str(error), file=sys.stderr)
    except SubscriptionStatusTimeout:
        print("读取 Claude 订阅状态超时，请稍后重试；现有登录信息已保留。", file=sys.stderr)
    except SubscriptionStatusError:
        print("无法读取 Claude 订阅状态，请确认官方 CLI 可正常运行后重试；现有登录信息已保留。", file=sys.stderr)
    except _runtime["RuntimePathConflict"]:
        print("终端运行路径发生冲突，原数据已保留，请同步环境组件后重试。", file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError, TypeError):
        # No raw CLI output, paths, credentials or callback URLs go to logs.
        print("准备终端或启动官方 Claude CLI 失败，请检查目录权限并同步环境组件后重试；现有登录信息已保留。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(entrypoint(sys.argv[1:]))
