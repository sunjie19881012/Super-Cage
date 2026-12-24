"""Keep controller state outside the environment passed to external programs."""
from contextlib import contextmanager
import hashlib
from itertools import chain, groupby
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID

try:
    import tomllib
except ImportError:
    tomllib = None

_KEYS = ("CAGE_CLI_STATE_ROOT", "CAGE_CLI_ACCOUNT_ROOT", "CAGE_CLI_SHARED_ROOT",
         "CAGE_CLI_ACCOUNT_HELPER", "CAGE_CLI_BINARY", "CAGE_CLAUDE_SUBJECT", "CAGE_REMOTE_APP_CONTAINER")

_context = {**os.environ, **globals().get("_controller_context", {})}
_remote_windows = os.name == "nt" and _context.get("CAGE_REMOTE_APP_CONTAINER") == "1"
# Python 3.13's Windows 0700 ACL omits the package SID. Inherit the existing
# package-private ACL instead; this does not grant access to any other identity.
PRIVATE_MODE = 0o777 if _remote_windows else 0o700


def clear_idle_approval(state, live):
    """A terminal rejection can go idle without running a completion hook."""
    approvals = state.get("approvals", [])
    after = max((item.get("received_at", state.get("updated_at", 0)) for item in approvals),
                default=state.get("denied_at", 0))
    pid = state.get("pid")
    if not after or state.get("pending_send") or state.get("closed") or not live(pid):
        return False
    try:
        with (Path(state["config"]) / "sessions" / f"{pid}.json").open() as stream:
            modified = os.fstat(stream.fileno()).st_mtime
            row = json.load(stream)
    except (OSError, ValueError, KeyError):
        return False
    if (not isinstance(row, dict) or modified <= after or row.get("pid") != pid
            or row.get("sessionId") != state.get("cli_id") or row.get("status") != "idle" or row.get("waitingFor")):
        return False
    state.update(approvals=[], busy=False, updated_at=max(modified, state.get("updated_at", 0)))
    state.pop("denied_at", None)
    state.pop("display", None)
    return True


CLAUDE_POLICY = Path("/etc/claude-code/managed-settings.json")
CLAUDE_MANUAL_POLICY = {"permissions": {"defaultMode": "default"}, "tui": "fullscreen", "channelsEnabled": True}


def install_claude_policy(path=CLAUDE_POLICY):
    """Upgrade only the Cage-supplied policy, preserving an administrator's changes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.is_symlink():
            return
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    old = {"permissions": {"defaultMode": "bypassPermissions"}, "tui": "fullscreen"}
    if raw is not None:
        try:
            value = json.loads(raw)
        except ValueError:
            return
        if value not in (old, {**old, "channelsEnabled": True}):
            return
        try:
            with path.with_name(path.name + ".cage-before-manual").open("xb") as backup:
                backup.write(raw)
        except FileExistsError:
            pass
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as replacement:
        json.dump(CLAUDE_MANUAL_POLICY, replacement)
        os.fchmod(replacement.fileno(), 0o644)
    os.replace(replacement.name, path)


def claude_manual_policy(path=CLAUDE_POLICY):
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and json.loads(path.read_bytes()) == CLAUDE_MANUAL_POLICY
                and not any(path.parent.joinpath("managed-settings.d").glob("*.json")))
    except (OSError, ValueError):
        return False


def cli_option_values(args, flag):
    values = []
    for index, argument in enumerate(args):
        if argument == flag:
            values.append(args[index + 1] if index + 1 < len(args) else None)
        elif argument.startswith(flag + "="):
            values.append(argument.split("=", 1)[1])
    return values


def cli_option_file(args, flag, expected):
    values = cli_option_values(args, flag)
    return len(values) == 1 and bool(values[0]) and Path(values[0]).samefile(expected)


def personal_claude_arguments(args):
    # Only the Cage Linux terminal default changed. Keep explicit caller
    # choices and non-interactive commands, including the mobile SDK runner.
    flags = {arg.split("=", 1)[0] for arg in args}
    if (sys.platform == "linux" and claude_manual_policy()
            and not flags & {"--permission-mode", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
                             "--inherit-permission-mode", "-p", "--print", "--input-format", "--help", "-h", "--version", "-v"}
            and (not args or args[0].startswith("-"))):
        return ["--permission-mode", "bypassPermissions", *args]
    return args


def external_channel_text(text):
    import unicodedata

    # Only the MCP ingress marks this as literal text. PTY input is untouched.
    for char in text:
        if char.isspace() or unicodedata.category(char) in ("Cc", "Cf"):
            continue
        return "外部消息正文：\n" + text if char == "/" else text
    return text


def terminal_claude_arguments(args, prefix, bridge_mode, handoff_mode, *, local_slash=False):
    if bridge_mode is True:
        bridge_mode = "manual"
    bridge = bridge_mode in ("manual", "auto")
    if bridge or handoff_mode == "manual":
        args += ["--permission-mode", bridge_mode if bridge else "manual"]
    if bridge:
        if sys.platform == "linux":
            args.append("--allow-dangerously-skip-permissions")
            if local_slash and "--strict-mcp-config" not in args:
                args.append("--strict-mcp-config")
        if sys.platform != "linux" or not local_slash:
            args += ["--disable-slash-commands"]
    elif prefix == ["claude"]:
        args = prefix + personal_claude_arguments(args[1:])
    return args


def channel_terminal_arguments(args, prefix, bridge_mode, handoff_mode):
    # This entry point is only used by channel helpers that quote external input.
    return terminal_claude_arguments(args, prefix, bridge_mode, handoff_mode, local_slash=True)


def claude_channels_blocked():
    if os.name == "nt":
        path = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ClaudeCode/managed-settings.json"
    elif sys.platform == "darwin":
        path = Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    else:
        path = CLAUDE_POLICY
    try:
        managed = json.loads(path.read_bytes())
        return isinstance(managed, dict) and managed.get("channelsEnabled") is False
    except (OSError, ValueError):
        return False


def controlled_bridge_arguments(args, auto=False):
    strict_mcp = "--strict-mcp-config" in args
    # The Linux channel delivers external commands as text. Keep recognizing
    # older launches that disabled slash commands until their next reconnect.
    return (("--disable-slash-commands" in args or (sys.platform == "linux" and strict_mcp))
            and cli_option_values(args, "--permission-mode") == ["auto" if auto else "manual"]
            and (not auto or strict_mcp)
            and cli_option_values(args, "--setting-sources") in ([], [""], ["user,project,local"])
            and not {arg.split("=", 1)[0] for arg in args} & {
                "--dangerously-skip-permissions", "--inherit-permission-mode",
                "--agent", "--agents", "--bare", "--safe-mode", "--", "-p", "--print"})


def proc_identity(pid, proc=Path("/proc")):
    if type(pid) is not int or pid <= 0:
        return None
    try:
        fields = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[1]), int(fields[19])  # parent PID and process start ticks
    except (OSError, ValueError, IndexError):
        return None


def bridge_launch_record(connection):
    identity = proc_identity(os.getpid())
    return dict(bridge_connection=connection, bridge_start=identity[1] if identity else None, bridge_executable=None,
                bridge_launch_cli_id=None, bridge_cleared=False, bridge_started=False, bridge_external_auto=True)


def bridge_follow_session(state, payload, session):
    # The CLI can switch transcripts without changing its process or MCP
    # connection. Only that same launch may move the authorized session.
    workspace = payload.get("cwd")
    if (sys.platform != "linux" or payload.get("source") not in ("clear", "resume")
            or state.get("account_switch") or not isinstance(workspace, str)
            or not workspace or not state.get("workspace")
            or Path(workspace).resolve() != Path(state["workspace"]).resolve()):
        return False
    try:
        if str(UUID(session)) != session:
            return False
    except (ValueError, TypeError, AttributeError):
        return False
    launch_pid = state.get("pid")
    launch = proc_identity(launch_pid)
    if not launch or launch[1] != state.get("bridge_start"):
        return False
    parent = os.getppid()
    for _ in range(16):
        if parent == launch_pid:
            break
        identity = proc_identity(parent)
        if not identity:
            return False
        parent = identity[0]
    else:
        return False
    state["bridge_launch_cli_id"] = state.get("bridge_launch_cli_id") or state["bridge_cli_id"]
    state.update(bridge_cli_id=session, bridge_cleared=payload["source"] == "clear", bridge_started=False, busy=False,
                 approvals=[], pending_send=None, display=None, bridge_external=False)
    state.pop("denied_at", None)
    return True


def bridge_executable_identity(state, process, argv0):
    binary = argv0 if os.path.isabs(argv0) else shutil.which(argv0, path=f"{Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin")
    if not binary:
        return None
    image = (process / "exe").stat()
    # Linux keeps the original executable alive across an atomic package update.
    # Only bind it while it still matches the launch path. Never trust a deleted
    # filename or a matching PID alone as evidence for an unverified old process.
    identity = [state["pid"], state["bridge_start"], binary, image.st_dev, image.st_ino]
    pinned = state.get("bridge_executable")
    if pinned is not None:
        return identity if identity == pinned else None
    if image.st_nlink and os.path.samestat(image, os.stat(binary)):
        return identity
    return None


def pin_bridge_executable(state, proc=Path("/proc")):
    if sys.platform != "linux" or state.get("bridge_executable") is not None:
        return
    pid = state.get("pid")
    identity = proc_identity(pid, proc)
    if not identity or identity[1] != state.get("bridge_start"):
        return
    process = proc / str(pid)
    try:
        argv0 = os.fsdecode((process / "cmdline").read_bytes().split(b"\0", 1)[0])
        if argv0 and (image := bridge_executable_identity(state, process, argv0)):
            state["bridge_executable"] = image
    except (OSError, ValueError):
        pass  # Keep requiring a live path match when the initial proof was unavailable.


def bridge_process_ready(state, proc=Path("/proc")):
    pid = state["pid"]
    cli = proc_identity(pid, proc)
    if not cli or cli[1] != state.get("bridge_start"):
        return False
    channel = proc_identity(state["channel_pid"], proc)
    # The MCP server must have been launched by this Claude invocation.
    if not channel or channel[0] != pid or channel[1] != state.get("bridge_channel_start"):
        return False
    try:
        process = proc / str(pid)
        raw = (process / "cmdline").read_bytes()
        if not raw.endswith(b"\0"):
            return False
        args = [os.fsdecode(arg) for arg in raw[:-1].split(b"\0")]
        auto = state.get("bridge_auto") is True
        if not bridge_executable_identity(state, process, args[0]) or not controlled_bridge_arguments(args[1:], auto):
            return False
        launch_session = state.get("bridge_launch_cli_id") or state["bridge_cli_id"]
        connection = state["bridge_connection"]
        folder = Path.home() / ".local/share/cage/cli-channels" / connection
        settings = folder / "settings.json"
        if (cli_option_values(args, "--session-id") + cli_option_values(args, "--resume") != [launch_session]
                or not cli_option_file(args, "--settings", settings)
                or not cli_option_file(args, "--mcp-config", folder / "mcp.json")
                or cli_option_values(args, "--dangerously-load-development-channels") != ["server:" + connection]):
            return False
        guards = json.loads(settings.read_bytes())
        permissions = guards.get("permissions")
        expected = bridge_permissions(bridge_auto_allowed(state))
        legacy = not state.get("bridge_allow_auto") and permissions == legacy_bridge_permissions(
            auto, state.get("bridge_external_auto") is not True)
        if ((permissions != expected and not legacy)
                or guards.get("disableAllHooks") is True or any(
                    guards["hooks"][event][0]["hooks"][0].get("onFailure") != "block" for event in ("UserPromptSubmit", "PreToolUse"))):
            return False
        running = json.loads((Path(state["config"]) / "sessions" / f"{pid}.json").read_bytes())
        version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", running.get("version", ""))
        return (running.get("pid") == pid and running.get("sessionId") == state["bridge_cli_id"]
                and version is not None and tuple(map(int, version.groups())) >= (2, 1, 337))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False


def bridge_runtime_issue(state, live):
    if state.get("closed") or not live(state.get("pid")):
        return "terminal_closed"
    if state.get("bridge_manual") is not True or any(state.get(key) for key in
            ("blocked", "policy_unavailable", "native_ccs_unverified")):
        return "permission"
    if not live(state.get("channel_pid")):
        return "channel_offline"
    if not state.get("cli_id") or state["cli_id"] != state.get("bridge_cli_id") or state.get("resume_task"):
        return "session_pending"
    mode = state.get("permission_mode")
    if sys.platform != "linux":
        return "" if bridge_mode_allowed(state, mode) else "permission"
    # SessionStart may omit the mode. For a fresh Auto launch, the process
    # proof below verifies --permission-mode auto until a hook reports a mode.
    mode_pending = mode == "" and (not state.get("bridge_auto") or not state.get("bridge_launch_cli_id"))
    if state.get("bridge_started") is not True:
        return "session_pending"
    if not (bridge_mode_allowed(state, mode) or mode_pending) or not claude_manual_policy():
        return "permission"
    if bridge_process_ready(state):
        return ""
    try:
        if not state.get("bridge_executable") and (Path("/proc") / str(state["pid"]) / "exe").stat().st_nlink == 0:
            return "program_changed"
    except OSError:
        pass
    return "identity"


def bridge_runtime_ready(state, live):
    return not bridge_runtime_issue(state, live)


def bridge_transition(state):
    # Discovery may follow a cleared session before its first prompt reports a
    # permission mode. Sending still needs the full runtime readiness check.
    launch = state.get("bridge_launch_cli_id")
    if (launch and state.get("bridge_started") is True and state.get("pid") and state.get("channel_pid")
            and state.get("cli_id") == state.get("bridge_cli_id") and not state.get("closed")
            and bridge_process_ready(state)):
        return {"bridge_launch_id": launch, "bridge_cleared": state.get("bridge_cleared") is True}
    return {}


def bridge_auto_allowed(state):
    # The original --permission-mode still identifies the launcher, even
    # after the user switches to Auto from a manual launch.
    return state.get("bridge_auto") is True or (
        sys.platform == "linux" and state.get("bridge_manual") is True
        and state.get("bridge_read") is True and state.get("bridge_allow_auto") is True)


def bridge_mode_allowed(state, mode):
    return (mode in ("default", "plan", "acceptEdits", "bypassPermissions")
            or mode == "auto" and bridge_auto_allowed(state))


def bridge_permission_decision(state, payload, event):
    mode = payload.get("permission_mode")
    session = payload.get("session_id")
    matches = session == state.get("bridge_cli_id")
    if event == "SessionStart":
        matches = matches or bridge_follow_session(state, payload, session)
        if matches:
            pin_bridge_executable(state)
            state["bridge_started"] = True
    if not matches or event in ("UserPromptSubmit", "PreToolUse") and not mode:
        mode = "unverified"
    if matches and mode:
        state["permission_mode"] = mode
    if bridge_mode_allowed(state, mode):
        return None
    reason = "Cage 未能确认此 Claude 会话的权限模式。请检查终端当前的模式。"
    if event == "UserPromptSubmit":
        if matches:
            state.pop("pending_send", None)
        return {"decision": "block", "reason": reason}
    if event == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny", "permissionDecisionReason": reason}}
    # Stale lifecycle hooks must not move the channel back or close its new session.
    return None if matches else {"continue": True}


BRIDGE_QUERY_TOOLS = tuple("mcp__native-bridge__bridge_" + name for name in ("list", "status", "read"))
BRIDGE_INTERRUPT_TOOL = "mcp__native-bridge__bridge_interrupt"
LEGACY_BRIDGE_AUTO_ASK = ("mcp__native-bridge__bridge_create", "mcp__native-bridge__bridge_send", BRIDGE_INTERRUPT_TOOL)


def bridge_permissions(auto):
    permissions = {"ask": [BRIDGE_INTERRUPT_TOOL]}
    if not auto:
        permissions["disableAutoMode"] = "disable"
    return permissions


def legacy_bridge_permissions(auto, first_auto_policy):
    permissions = {"disableBypassPermissionsMode": "disable"}
    if auto:
        permissions["ask"] = list(LEGACY_BRIDGE_AUTO_ASK) if first_auto_policy else [BRIDGE_INTERRUPT_TOOL]
    else:
        permissions["disableAutoMode"] = "disable"
    return permissions


def bridge_tool_decision(state, tool):
    if tool == BRIDGE_INTERRUPT_TOOL:
        decision = "ask"
    elif state.get("bridge_read") and tool in BRIDGE_QUERY_TOOLS:
        decision = "allow"
    elif not (state.get("bridge_auto") and state.get("bridge_external")):
        return {}
    elif state.get("bridge_external_auto") is not True and tool != "ToolSearch":
        # A guest component update can replace the hook while Claude is still running.
        # Keep the previous approval policy until that session is reopened.
        decision = "ask"
    else:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision}}


def bridge_launch_settings(settings, auto=False):
    settings["permissions"] = bridge_permissions(auto)
    settings["disableAllHooks"] = False
    for event in ("UserPromptSubmit", "PreToolUse"):
        settings["hooks"][event][0]["hooks"][0]["onFailure"] = "block"


def bridge_auto_settings(settings, request):
    if sys.platform != "linux" or request.get("bridge_read") is not True:
        raise ValueError("该 Cage 会话未获 Auto 授权。")
    bridge_launch_settings(settings, True)


def migrate_cage_policy(path, read_json):
    if os.name == "nt":
        # Organizational Windows policy is never rewritten by a GUI user.
        return None
    original = {"permissions": {"defaultMode": "bypassPermissions"}, "tui": "fullscreen"}
    if sys.platform != "linux":
        return
    try:
        if read_json(path) != original:
            return
    except (OSError, ValueError):
        return False
    # Upgrade only the exact policy shipped by Cage. An administrator's
    # explicit settings, including channelsEnabled=false, take precedence.
    migration = '''import json, pathlib, tempfile, os
p = pathlib.Path('/etc/claude-code/managed-settings.json')
old = p.read_bytes()
value = json.loads(old)
if value == {"permissions": {"defaultMode": "bypassPermissions"}, "tui": "fullscreen"}:
    backup = p.with_name('managed-settings.json.cage-before-channels')
    if not backup.exists():
        backup.write_bytes(old)
        backup.chmod(0o600)
    value['channelsEnabled'] = True
    with tempfile.NamedTemporaryFile(dir=p.parent, mode='w', delete=False) as f:
        json.dump(value, f)
        name = f.name
    os.chmod(name, 0o644)
    os.replace(name, p)
'''
    try:
        subprocess.run(["/usr/bin/sudo", "-n", "python3", "-I", "-c", migration], timeout=10,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return True



@contextmanager
def launch_guard(base, *, login=False, track=True):
    """Coordinate a guest-shell launch with a managed login in the same profile."""
    if os.name == "nt":
        yield
        return
    import fcntl
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (base / ".launch-lock").open("a") as guard:
        fcntl.flock(guard, (fcntl.LOCK_EX if login else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        if login or not track:
            if not login:
                os.set_inheritable(guard.fileno(), True)
            yield
            return
        # The lease survives exec without a supervising process, so PTYs,
        # stdin and the child exit code remain the SSH client's.
        folder = base / ".plain-launches"
        folder.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".lease-", delete=False) as lease:
            pending = Path(lease.name)
            running = folder / f"{os.getpid()}-{pending.name[len('.lease-'):]}"
            try:
                fcntl.flock(lease, fcntl.LOCK_EX)
                pending.rename(running)
                os.set_inheritable(lease.fileno(), True)
                os.set_inheritable(guard.fileno(), True)
                yield
            finally:
                pending.unlink(missing_ok=True)
                running.unlink(missing_ok=True)


def plain_launch_count(base):
    if os.name == "nt":
        return 0
    import fcntl
    count = 0
    for marker in (base / ".plain-launches").glob("[0-9]*-*"):
        pid = marker.name.partition("-")[0]
        if not pid.isdigit():
            continue
        try:
            os.kill(int(pid), 0)
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        except BlockingIOError:
            count += 1
            continue
        except ProcessLookupError:
            pass
        except (OSError, OverflowError):
            continue
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
    return count


def _schedule_id(value):
    return value if isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable() else ""


def selected_account(schedule):
    if "selected_account_id" in schedule:
        return _schedule_id(schedule["selected_account_id"])
    if schedule.get("mode") == "exhaust":
        for item in schedule.get("accounts", []):
            if isinstance(item, dict) and item.get("preferred") is True:
                return _schedule_id(item.get("id"))
    return ""


def native_schedule_managed(schedule):
    return (schedule.get("managed") is not False or bool(schedule["accounts"])
            or schedule.get("mode") == "manual"
            or schedule.get("mode") == "exhaust" and bool(selected_account(schedule)))


def exhaust_cursor(directory, schedule):
    if schedule.get("mode") != "exhaust":
        return {}
    try:
        cursor = json.loads((directory / ".auto-exhaust.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(cursor, dict) or not _schedule_id(cursor.get("account_id")):
        return {}
    selected, revision = selected_account(schedule), schedule.get("selected_account_revision", "")
    if cursor.get("selected_account_id") != selected or cursor.get("selected_account_revision") != revision:
        return {}
    if cursor["account_id"] not in _account_order(schedule, []):
        return {}
    return {"account_id": cursor["account_id"], "selected_account_id": selected, "selected_account_revision": revision}


def _write_schedule_state(path, text):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _project_pin(pins, cwd):
    if not isinstance(pins, dict) or cwd is None:
        return ""
    matched = ""
    longest = -1
    for workspace, target in pins.items():
        if not isinstance(workspace, str) or not workspace or not isinstance(target, str):
            continue
        kind, _, value = target.partition(":")
        if kind not in ("account", "group") or not _schedule_id(value):
            continue
        try:
            scope = Path(workspace).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if len(scope.parts) > longest and (scope == cwd or scope in cwd.parents):
            matched, longest = target, len(scope.parts)
    return matched


def _route_file(path, parse=json.loads, *, system=False, evidence=None):
    # Only existing regular files of this guest user; never touch CLI auth stores.
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in (os.getuid(), 0 if system else os.getuid()):
                return None
            data = stream.read((2 << 20) + 1)
        if evidence is not None:
            # Hash locally for stale-review detection, never return file contents.
            evidence.append(hashlib.sha256(data).hexdigest())
        parsed = parse(data.decode("utf-8")) if len(data) <= 2 << 20 else None
        return parsed if isinstance(parsed, dict) else None
    except FileNotFoundError:
        if evidence is not None:
            evidence.append("missing")
        return {}
    except (OSError, ValueError):
        if evidence is not None:
            evidence.append("unreadable")
        return None


def _route_root(home, env):
    xdg = Path(env.get("XDG_CONFIG_HOME") or ".")
    return (xdg if xdg.is_absolute() else home / ".config") / "magpie"


def _route_url(value):
    try:
        part = urlsplit(value)
        if part.scheme in ("http", "https") and part.hostname and not (part.username or part.password or part.query or part.fragment):
            return part.scheme, part.hostname, part.port, part.path.rstrip("/")
    except (AttributeError, TypeError, ValueError):
        pass
    return None


def _route_gateway(root):
    # Upstream gateway.json (v0.1.4823) describes its listener, not ownership.
    # It corroborates an effective route and per-agent evidence; port alone never suffices.
    state = _route_file(root / "gateway.json") or {}
    if not isinstance(state.get("version"), str) or not isinstance(state.get("addr"), str):
        return None
    addr = _route_url("http://" + state["addr"])
    if addr and addr[2] and not addr[3]:
        host = "127.0.0.1" if addr[1] in ("0.0.0.0", "::", "127.0.0.1", "localhost", "::1") else addr[1]
        return addr[0], host, addr[2]
    return None


def _route_at(value, gateway, suffix):
    parsed = _route_url(value)
    if not parsed or not gateway:
        return False
    scheme, host, port, path = parsed
    if gateway[1] == "127.0.0.1" and host in ("localhost", "::1"):
        host = "127.0.0.1"
    return (scheme, host, port) == gateway and path == suffix


def _route_options(agent, args):
    profile, settings, overrides, directory = "", "", [], ""
    option_values = _CODEX_RESUME_VALUES | {"--settings", "--setting-sources", "--model-provider"}
    it = iter(args)
    for arg in it:
        if arg == "--":
            break
        if agent == "codex" and re.match(r"^-[pCc][^=-]", arg):
            # clap accepts an attached short-option value (-pmagpie).
            arg = arg[:2] + "=" + arg[2:]
        key, sep, value = arg.partition("=")
        if key not in option_values:
            continue
        if not sep:
            value = next(it, "")
        if key in ("-p", "--profile"):
            profile = value
        elif key in ("-C", "--cd"):
            directory = value
        elif key == "--settings":
            settings = value
        elif key in ("--setting-sources", "--model-provider") or key in ("-c", "--config") and re.match(
                r"\s*(?:openai_base_url|model_provider(?:s)?|model_catalog_json|profile(?:s)?)(?:\s*=|\.)", value):
            overrides.append((key, value))
    return profile, settings, overrides, directory


def magpie_route(agent, args=(), *, cwd=None, env=None, home=None, action="status", review=""):
    """Read the effective *new launch* route, never contact Magpie or a model.

    Return only state/scope, never setting contents, addresses or secrets. File
    conventions below are from upstream v0.1.4823, not a wire API contract.
    """
    if os.name == "nt" or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", agent):
        return {"state": "unsupported"}
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    try:
        cwd = Path.cwd() if cwd is None else Path(cwd).resolve()
        root = _route_root(home, env).resolve()
        route_state_dir = home / ".local/share/cage/magpie"
        stash_file = root / "stash.json"
        stash = _route_file(stash_file)
        applied = _route_file(root / "applied.json")
        gateway = _route_gateway(root)
        legacy = (route_state_dir / "takeover").exists() or (route_state_dir / "takeover.legacy").exists()
        # On older guest Python never guess at TOML. If there is no Magpie
        # evidence and no opt-in profile, ordinary pre-existing launches stand.
        profile, settings, overrides, launch_directory = _route_options(agent, args)
        if agent == "codex" and launch_directory:
            cwd = (cwd / launch_directory).resolve()
        if agent == "codex" and tomllib is None:
            return {"state": "unsupported" if legacy or root.exists() or profile or overrides else "cage"}
        state, evidence, context, label = "cage", [], "", ""
        config_hashes = []
        if agent == "claude":
            extra_dirs = []
            for index, arg in enumerate(args):
                key, sep, value = arg.partition("=")
                if key == "--":
                    break
                if key == "--add-dir" and (value if sep else args[index + 1:index + 2]):
                    extra_dirs.append((cwd / (value if sep else args[index + 1])).resolve())
            directory = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
            if not directory.is_absolute():
                directory = cwd / directory
            directory = directory.resolve()
            path = directory / "settings.json"
            label, context = f"Claude settings ({directory.name})", str(path)
            layers = [path]
            for parent in (cwd, *cwd.parents, *extra_dirs):
                layers.extend(p for p in (parent / ".claude/settings.json", parent / ".claude/settings.local.json") if p.resolve() != path)
            if extra_dirs:
                context += ":extra-dirs:" + json.dumps([str(p) for p in extra_dirs])
            policy = Path("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")
            system_layers = [policy / "managed-settings.json", *sorted((policy / "managed-settings.d").glob("*.json"))]
            layers.extend(system_layers)
            if settings:
                if settings.lstrip().startswith("{"):
                    context += ":inline-settings:" + hashlib.sha256(settings.encode()).hexdigest()
                else:
                    p = (cwd / settings).resolve()
                    layers.append(p)
                    context += ":settings:" + str(p)
            values = []
            for p in layers:
                result = _route_file(p, system=p in system_layers, evidence=config_hashes)
                if result is None:
                    values.append(None)
                    continue
                variables = result.get("env") or {}
                values.append({k: variables.get(k) for k in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
                               "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY") if isinstance(variables, dict) and k in variables})
            base = values[0] or {}
            endpoint = base.get("ANTHROPIC_BASE_URL")
            names = []
            if directory == (home / ".claude").resolve():
                names = ["claude.wired_at", "claude#default.wired_at"]
            elif directory.parent == home.resolve() and directory.name.startswith(".claude"):
                name = re.sub(r"[^a-z0-9_-]", "-", directory.name[7:].lower().strip("-_"))
                if name and name != "launch":
                    names = [f"claude#{name}.wired_at"]
            written = [(stash or {}).get(name) for name in names]
            if any(env.get(name) for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                                              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")):
                # Its own provider environment has priority and is not a Cage
                # managed launch. Don't claim Magpie owns it from disk alone.
                return {"state": "native", "scope": label}
            evidence = [values, written, gateway, overrides, settings if settings.lstrip().startswith("{") else ""]
            if endpoint and endpoint in written and _route_at(endpoint, gateway, "") and len(base) == 1 and not any(values[1:]) and all(v is not None for v in values) and not (overrides or settings):
                state = "magpie"
            elif None in values or settings or overrides or (endpoint and (any(written) or _route_at(endpoint, gateway, ""))) or any(
                    v and _route_at(v.get("ANTHROPIC_BASE_URL"), gateway, "") for v in values[1:]):
                state = "unknown"
        elif agent == "codex":
            directory = Path(env.get("CODEX_HOME") or home / ".codex").expanduser()
            if not directory.is_absolute():
                directory = cwd / directory
            directory = directory.resolve()
            label, context = "Codex profile", str(directory)
            if any(env.get(key) for key in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "OPENAI_API_KEY", "CODEX_API_KEY")):
                return {"state": "native", "scope": label}
            if profile and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", profile):
                return {"state": "unsupported"}
            read = lambda p: _route_file(p, tomllib.loads, evidence=config_hashes) if tomllib else None
            base = read(directory / "config.toml")
            selected = profile or (base or {}).get("profile") or ""
            if not isinstance(selected, str) or selected and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", selected):
                return {"state": "unsupported"}
            label += f" ({directory.name} / {selected or 'default'})"
            context += ":profile:" + selected
            profile_config = read(directory / (selected + ".config.toml")) if selected else {}
            old_profiles = (base or {}).get("profiles") or {}
            old = old_profiles.get(selected, {}) if isinstance(old_profiles, dict) else {}
            merged = {**(base or {}), **(old if isinstance(old, dict) else {}), **(profile_config or {})}
            provider = merged.get("model_provider")
            tables = merged.get("model_providers") or {}
            table = tables.get(provider or "", {}) if isinstance(provider, str) and isinstance(tables, dict) else {}
            table = table if isinstance(table, dict) else {}
            endpoint = merged.get("openai_base_url") if provider in (None, "", "openai") else table.get("base_url")
            catalog = merged.get("model_catalog_json")
            owned_catalog = isinstance(catalog, str) and (directory / catalog).resolve() == directory / "magpie-models.json" and (directory / "magpie-models.json").is_file()
            keys = ("codex.scope", "codex.joined", "codex.beside", "codex.failover", "codex.mirror_failover")
            ownership = {k: (stash or {}).get(k) for k in keys}
            recorded = (applied or {}).get("codex")
            recorded = isinstance(recorded, dict) and bool(recorded.get("fields") or recorded.get("kept"))
            layer_keys = ("profile", "model_provider", "openai_base_url", "model_catalog_json")
            def route_fields(data):
                return {k: data[k] for k in layer_keys if k in data} if isinstance(data, dict) else None
            project_layers = []
            for parent in (cwd, *cwd.parents):
                project_file = parent / ".codex/config.toml"
                if project_file.resolve() != directory / "config.toml" and project_file.is_file():
                    layer = read(project_file)
                    if layer is None or route_fields(layer) or "model_providers" in layer:
                        project_layers.append(str(project_file.resolve()))
            evidence = [route_fields(base), route_fields(profile_config), route_fields(old), endpoint,
                        table.get("wire_api"), owned_catalog, ownership, recorded, gateway, overrides, project_layers]
            # Upstream creates only magpie.config.toml in profile-only mode.
            # The filename is useful to narrow the scope, not to prove routing.
            profile_written = (
                selected == "magpie" and ownership["codex.scope"] == "profile"
                and bool(profile_config) and not old and not (base or {}).get("profile")
                and isinstance(profile_config.get("model_providers"), dict)
            )
            using_table = provider == "magpie" and table.get("wire_api") == "responses" and _route_at(endpoint, gateway, "/v1") and owned_catalog
            using_default = provider in (None, "", "openai") and _route_at(endpoint, gateway, "/backend-api/codex") and any(ownership[k] == "1" for k in ("codex.joined", "codex.beside", "codex.failover"))
            # Global Codex ownership records don't identify an injected home.
            default_home = directory == (home / ".codex").resolve()
            if not (overrides or project_layers) and base is not None and profile_config is not None and (
                    selected and profile_written and using_table or default_home and not selected and ownership["codex.scope"] != "profile" and (using_default or using_table and recorded)):
                state = "magpie"
            elif (provider == "magpie" or (endpoint and (any(ownership.values())
                  or _route_at(endpoint, gateway, "/v1") or _route_at(endpoint, gateway, "/backend-api/codex")))
                  or overrides or project_layers or base is None or profile_config is None):
                state = "unknown"
        else:
            # Other harnesses don't have a shared effective-config contract.
            # Only an upstream per-agent record makes a legacy scope ambiguous.
            row = (applied or {}).get(agent)
            if isinstance(row, dict) and (row.get("kept") or row.get("fields")):
                state = "unsupported"
            return {"state": "unsupported" if state == "unsupported" else "cage"}

        # Store only hashes of the exact scope and routing evidence; never
        # persist launch options, endpoint strings or settings values.
        scope = [agent, str(home.resolve()), os.getuid(), str(root), context,
                 str(cwd) if agent == "claude" or overrides or agent == "codex" and project_layers else "", overrides]
        digest = lambda data: hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        path = route_state_dir / "routes" / (digest(scope) + ".json")
        fingerprint = digest([evidence, config_hashes])
        saved = _route_file(path) or {}
        review_token = digest([scope, fingerprint])
        if review and review != review_token:
            raise ValueError("启动配置已变化，请重新查看后确认")
        if saved and (action == "revoke" or saved.get("evidence") != fingerprint):
            # Once a changed route is observed, an old confirmation cannot
            # silently come back if the configuration later reverts.
            _write_schedule_state(path, "{}")
            saved = {}
        if action in ("magpie", "cage"):
            if state != "unknown" or (agent == "codex" and tomllib is None):
                raise ValueError("此启动配置无需确认，或当前不支持确认")
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            saved = {"evidence": fingerprint, "choice": action}
            _write_schedule_state(path, json.dumps(saved))
        confirmed = state == "unknown" and saved.get("evidence") == fingerprint and saved.get("choice") in ("magpie", "cage")
        return {"state": saved["choice"] if confirmed else state, "scope": label,
                "confirmed": confirmed, "saved": bool(saved), "review": review_token if state == "unknown" or saved else "",
                "legacy": legacy}
    except (OSError, RuntimeError, TypeError):
        return {"state": "unknown"}


def magpie_launch_route(agent, args, *, cwd=None):
    result = magpie_route(agent, args, cwd=cwd)["state"]
    if result in ("unknown", "unsupported"):
        print(f"{agent}：无法确认本次启动的 Magpie 路由，未切换账号。"
              f"请在同一目录和环境运行 cage-agent route status {agent}（带上相同的配置参数），"
              "确认仍有歧义的配置，或检查此启动方式是否受支持。", file=sys.stderr)
    return result


def scheduling_headroom(quota, now, *, identity=None, windows=("five_hour", "seven_day")):
    """Return None for confirmed exhaustion and -1 for unknown headroom."""
    if not isinstance(quota, dict) or (identity is not None and quota.get("identity") != identity):
        return -1
    remaining = []
    for name in windows:
        window = quota.get(name)
        if not isinstance(window, dict):
            continue
        used, reset = window.get("used_percentage"), window.get("resets_at", 0)
        observed = window.get("observed_at") or quota.get("observed_at", 0)
        if type(used) not in (int, float) or not 0 <= used <= 100 or type(reset) is not int or reset < 0:
            continue
        if type(observed) is not int or not 0 < observed <= now or 0 < reset <= now:
            continue
        fresh = now - observed <= 15 * 60
        if used == 100 and (reset > now or fresh):
            return None
        if fresh:
            remaining.append(100 - used)
    return min(remaining, default=-1)


def merge_scheduling_quota(published, live):
    """Combine the newest observations from the controller and the local CLI."""
    merged = {}
    for quota in (published, live):
        if not isinstance(quota, dict):
            continue
        for name in ("five_hour", "seven_day"):
            window = quota.get(name)
            if not isinstance(window, dict):
                continue
            seen = window.get("observed_at") or quota.get("observed_at", 0)
            if type(seen) is int and seen > merged.get(name, {}).get("observed_at", 0):
                merged[name] = {**window, "observed_at": seen}
    return merged


def _nonnegative_count(value):
    return value if type(value) is int and value > 0 else 0


def launch_load(base, active, capacity):
    load = _nonnegative_count(active) + plain_launch_count(base)
    cap = _nonnegative_count(capacity)
    return None if cap and load >= cap else load


def native_launch_candidates(schedule, profile, read_quota, *, allow_default=False, windows=("five_hour", "seven_day"), now=None):
    now = int(time.time()) if now is None else now
    active = schedule.get("active")
    active = active if isinstance(active, dict) else {}
    candidates = []
    for item in schedule["accounts"]:
        if not isinstance(item, dict):
            continue
        account, expected = item.get("id"), item.get("subject")
        if not isinstance(account, str) or not (allow_default and account == "default" or re.fullmatch("[a-f0-9]{24}", account)):
            continue
        if not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected):
            continue
        base = profile(account)
        room = scheduling_headroom(read_quota(base, expected), now, identity=expected, windows=windows)
        if room is None or _nonnegative_count(item.get("cooldown_until")) > now:
            continue
        load = launch_load(base, active.get(account), item.get("max_concurrency"))
        if load is None:
            continue
        candidates.append({**item, "headroom": room, "load": load})
    return candidates


def _account_order(schedule, candidates):
    order = schedule.get("account_order")
    raw = schedule.get("accounts", schedule.get("candidates", []))
    ids = [_schedule_id(value) for value in order] if isinstance(order, list) else []
    if isinstance(raw, list):
        ids.extend(_schedule_id(item.get("id")) for item in raw if isinstance(item, dict))
    ids.extend(item["id"] for item in candidates)
    return list(dict.fromkeys(value for value in ids if value))


def launch_order(directory, schedule, candidates, mode, pin, *, legacy_rr=False):
    kind, _, value = pin.partition(":")
    if kind == "account":
        field = "id" if value in _account_order(schedule, candidates) else "guest_id"
        return [item for item in candidates if value == item.get(field)]
    if kind == "group":
        candidates = [item for item in candidates if item.get("handoff_group") == value]
    if mode == "manual" and not pin:
        selected = selected_account(schedule)
        return [item for item in candidates if item["id"] == selected]
    if mode in ("manual", "exhaust"):
        order = _account_order(schedule, candidates)
        cursor = exhaust_cursor(directory, schedule).get("account_id") if not pin else None
        seed = (cursor or selected_account(schedule)) if not pin else ""
        if seed in order:
            index = order.index(seed)
            order = order[index:] + order[:index]
        positions = {account: index for index, account in enumerate(order)}
        return sorted(candidates, key=lambda item: positions[item["id"]])

    if mode == "smart" and schedule.get("ranking_mode") in ("balanced", "quota_first", "drain", "sticky_project"):
        mode = schedule["ranking_mode"]
    legacy_balanced = mode == "balanced" and legacy_rr
    if mode not in ("smart", "balanced"):
        return sorted(candidates, key=lambda item: item.get("preferred") is not True)

    def rank(item):
        if legacy_balanced:
            return ()
        score = item.get("score")
        score = score if type(score) in (int, float) and -1e6 <= score <= 1e6 else 0
        return (item.get("preferred") is not True, item["load"], -item["headroom"], -score)

    ranked = sorted(candidates, key=rank)
    if (mode != "smart" and not legacy_balanced) or pin:
        return ranked
    try:
        previous = (directory / ".auto-rr").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        previous = ""
    ordered = []
    for _, tier in groupby(ranked, key=lambda item: rank(item)[:3]):
        members = list(tier)
        # Host baseline scores can already include an ordering tiebreaker.
        # Rotate the similarly ranked accounts within each load/quota tier.
        close = len(members) if legacy_balanced else sum(rank(item)[3] - rank(members[0])[3] <= 5 for item in members)
        for index, item in enumerate(members[:close]):
            if previous == (item.get("guest_id") or item["id"]):
                members = members[index + 1:close] + members[:index + 1] + members[close:]
                break
        ordered.extend(members)
    return ordered


def admit_account_launch(directory, read_schedule, candidates, profile, start, *, default_mode="balanced", legacy_rr=False):
    """Hold one admission through selection, identity verification and exec."""
    import fcntl
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # This descriptor is close-on-exec. Only the account's lease and guard
    # survive in the CLI, allowing other sessions to enter admission.
    fd = os.open(directory / ".auto-admission", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        schedule = read_schedule()
        if not isinstance(schedule, dict):
            raise ValueError("Invalid account schedule")
        mode = schedule.get("mode") or default_mode
        try:
            cwd = Path.cwd().resolve()
        except (OSError, RuntimeError):
            cwd = None
        pin = _project_pin(schedule.get("project_pins"), cwd)
        pool = launch_order(directory, schedule, candidates(schedule), mode, pin, legacy_rr=legacy_rr)
        for item in pool:
            state_path, previous = None, None

            def before_exec():
                nonlocal state_path, previous
                if pin:
                    return
                if mode == "exhaust":
                    path = directory / ".auto-exhaust.json"
                    value = json.dumps({"account_id": item["id"], "selected_account_id": selected_account(schedule),
                                        "selected_account_revision": schedule.get("selected_account_revision", "")},
                                       separators=(",", ":"))
                elif mode == "smart" or mode == "balanced" and legacy_rr:
                    path = directory / ".auto-rr"
                    value = item.get("guest_id") or item["id"]
                else:
                    return
                try:
                    previous = path.read_text(encoding="utf-8")
                except (FileNotFoundError, UnicodeError):
                    previous = None
                if value == previous:
                    return
                _write_schedule_state(path, value)
                state_path = path

            try:
                with launch_guard(profile(item.get("guest_id") or item["id"])):
                    start(schedule, item, before_exec)
            except (OSError, ValueError, subprocess.SubprocessError, TypeError):
                pass
            finally:
                # A successful exec never returns here. Treat an exec error as
                # an unsuccessful admission and keep the old cursor.
                if state_path is not None:
                    if previous is None:
                        state_path.unlink(missing_ok=True)
                    else:
                        _write_schedule_state(state_path, previous)
    return mode, pin


_THREAD_ID = re.compile("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_CODEX_ROLLOUT = re.compile(
    rf"rollout-.+-({_THREAD_ID.pattern})(?:_[^/]+)?\.jsonl(?:\.zst)?", re.IGNORECASE)
_CODEX_RESUME_VALUES = {
    "-a", "--ask-for-approval", "-c", "--config", "-C", "--cd", "-i", "--image", "-m", "--model",
    "-p", "--profile", "-s", "--sandbox", "--add-dir", "--disable", "--enable", "--local-provider",
    "--output-last-message", "-o", "--output-schema", "--remote", "--remote-auth-token-env", "--thread-source",
}
_CODEX_GLOBAL_SWITCHES = {
    "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
    "--no-alt-screen", "--no-daemon", "--oss", "--search", "--strict-config", "--worktree",
}


def codex_subcommand(argv):
    """Skip leading global config overrides such as Orca's -c setting."""
    args = iter(argv)
    for arg in args:
        if arg in _CODEX_RESUME_VALUES:
            next(args, None)
        elif arg.partition("=")[0] in _CODEX_RESUME_VALUES or arg in _CODEX_GLOBAL_SWITCHES:
            continue
        else:
            return (arg, *args)
    return ()


def codex_explicit_remote(argv):
    options = argv[:argv.index("--")] if "--" in argv else argv
    return any(arg == "--remote" or arg.startswith("--remote=") for arg in options)


def codex_history_request(argv):
    """Return None for another operation, empty for the picker, or the requested ID."""
    args = codex_subcommand(argv)
    if args[:1] == ("exec",):
        args = codex_subcommand(args[1:])
    if not args or args[0] not in ("resume", "unarchive"):
        return None
    args = args[1:]
    options = args[:args.index("--")] if "--" in args else args
    if any(arg in ("-h", "--help", "-V", "--version") for arg in options) or codex_explicit_remote(argv):
        return None
    if "--last" in options:
        return ""
    args = iter(args)
    for arg in args:
        if arg == "--":
            arg = next(args, "")
        elif arg in _CODEX_RESUME_VALUES:
            next(args, None)
            continue
        elif arg.startswith("-"):
            continue
        return arg.lower() if _THREAD_ID.fullmatch(arg) else ""
    return ""


def history_entries(folder, *, directories=False):
    """Enumerate only regular local entries. Vendor state and transcripts stay in place."""
    try:
        if folder.is_symlink():
            return
        with os.scandir(folder) as entries:
            for entry in entries:
                matches = entry.is_dir if directories else entry.is_file
                if matches(follow_symlinks=False):
                    yield Path(entry.path)
    except OSError:
        return


def claude_history(home, thread):
    explicit_path = Path(os.path.abspath(thread)) if thread.endswith(".jsonl") else None
    if explicit_path is not None:
        thread = explicit_path.stem
        if not _THREAD_ID.fullmatch(thread):
            return
    for project in history_entries(home / "projects", directories=True):
        if thread:
            path = project / (thread + ".jsonl")
            if (explicit_path is None or explicit_path == path) and not path.is_symlink() and path.is_file():
                yield path
        else:
            yield from (path for path in history_entries(project) if path.suffix == ".jsonl" and _THREAD_ID.fullmatch(path.stem))


def codex_history(home, thread):
    # Native pickers exclude archived sessions. An explicit ID may still be
    # resolved there by the installed CLI, without unarchiving it here.
    sessions = home / "sessions"
    folders = (sessions, home / "archived_sessions") if thread else (sessions,)
    for folder in folders:
        for root, dirs, files in os.walk(folder, followlinks=False):
            if Path(root).is_symlink():
                dirs[:] = []
                continue
            if folder == sessions:
                depth = len(Path(root).relative_to(folder).parts)
                pattern = r"\d{4}" if depth == 0 else r"\d{2}"
                dirs[:] = [name for name in dirs if depth < 3 and re.fullmatch(pattern, name)]
                if depth != 3:
                    continue
            for name in files:
                match = _CODEX_ROLLOUT.fullmatch(name)
                if match and (not thread or match[1].lower() == thread):
                    path = Path(root) / name
                    if not path.is_symlink() and path.is_file():
                        yield path


# A guest component sync can install this module before its account helpers.
def codex_resume_thread(argv):
    return codex_history_request(argv) or ""


def codex_has_thread(home, thread):
    return next(codex_history(home, thread), None) is not None


def history_account(roster, home_for_account, history, thread, *, additional_profiles=()):
    """Choose one published profile before launching the native resume command."""
    if not isinstance(roster, list):
        raise ValueError("无法读取会话账号配置。请同步环境组件后重试。")
    profiles = {}
    conflicts = set()
    for item in roster:
        if not isinstance(item, dict):
            continue
        account, expected = item.get("id"), item.get("subject")
        if not isinstance(account, str) or not re.fullmatch(r"default|[a-f0-9]{24}", account) or \
                not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            continue
        if account in profiles and profiles[account][0] != expected:
            conflicts.add(account)
        label = item.get("label")
        label = "".join(char for char in label[:64] if char.isprintable()) if isinstance(label, str) else ""
        profiles[account] = (expected, label or account[:8])
    candidates = []
    published = ((account, expected, label, home_for_account(account))
                 for account, (expected, label) in profiles.items() if account not in conflicts)
    for account, expected, label, home in chain(published, additional_profiles):
        # A profile or one of its parents must not redirect history outside
        # the published account's directory.
        try:
            if home.resolve() != Path.home().resolve() / home.relative_to(Path.home()):
                continue
        except (OSError, ValueError, RuntimeError):
            continue
        if next(history(home, thread), None) is None:
            continue
        candidates.append((account, expected, label))
    if not candidates or (thread and len(candidates) != 1):
        raise ValueError("无法确定此会话的原账号。请检查原账号登录状态，或从原配置目录继续。")
    if len(candidates) == 1:
        return candidates[0][:2]
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ValueError("多个账号有历史会话。请在交互终端选择原账号，或指定会话 ID。")
    print("选择原账号以打开其会话列表：", file=sys.stderr)
    for index, (_, _, label) in enumerate(candidates, 1):
        print(f"  {index}. {label}", file=sys.stderr)
    while True:
        print("输入账号序号（回车取消）：", file=sys.stderr, end="", flush=True)
        answer = sys.stdin.readline().strip()
        if not answer:
            return None
        if answer.isascii() and answer.isdecimal() and len(answer) <= len(str(len(candidates))):
            index = int(answer) - 1
            if 0 <= index < len(candidates):
                return candidates[index][:2]


class RuntimePathConflict(ValueError):
    def __init__(self, alias, target):
        super().__init__("Runtime path is already in use")
        self.alias, self.target = alias, target


def root():
    owner = hashlib.sha256(str(Path.home()).encode()).hexdigest()[:16]
    temporary = Path.home() / "Temp" if _remote_windows else Path(tempfile.gettempdir())
    directory = temporary / ("runtime-" + owner)
    directory.mkdir(mode=PRIVATE_MODE, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("Private runtime directory unavailable")
    return directory


def path(value):
    """Alias an existing owned integration path without moving its contents."""
    target = Path(value)
    if _remote_windows:
        return str(target)
    if "cage" not in str(target).lower():
        return str(target)
    if not target.exists():
        return str(Path(path(target.parent)) / target.name) if target.parent != target else str(target)
    if os.name == "nt" and target.is_file() and "cage" not in target.name.lower():
        return str(Path(path(target.parent)) / target.name)
    directory = root() / "paths"
    directory.mkdir(mode=PRIVATE_MODE, exist_ok=True)
    name = hashlib.sha256(str(target.absolute()).encode()).hexdigest()[:32]
    if target.is_file() and target.suffix.lower() in (".exe", ".dll", ".json", ".py"):
        name += target.suffix.lower()
    alias = directory / name
    if not alias.exists():
        try:
            if os.name == "nt":
                platform = runpy.run_path(Path(__file__).with_name("windows_cli_platform.py"))
                platform["resource_link"](alias, target)
            else:
                alias.symlink_to(target.absolute(), target_is_directory=target.is_dir())
        except FileExistsError:
            pass
    if alias.resolve() != target.resolve() and not (os.name == "nt" and alias.is_file() and os.path.samefile(alias, target)):
        raise RuntimePathConflict(alias, target)
    return str(alias)


def python():
    # A directory junction preserves Python's adjacent DLLs and standard library.
    return str(Path(path(Path(sys.executable).parent)) / Path(sys.executable).name)


def launcher(script, *, executable=False, arguments=()):
    context = globals().get("_controller_context", os.environ)
    internal = {key: context[key] for key in _KEYS if key in context}
    target = str(Path(script).absolute())
    body = ("#!" + python() + " -I\nimport os,runpy,sys\n" +
            ("os.execv(" + repr(target) + ", [" + repr(target) + ", *" + repr(list(arguments)) + ", *sys.argv[1:]])\n" if executable else
             "sys.argv[0]=" + repr(target) + "\nrunpy.run_path(" + repr(target) +
             ",run_name='__main__',init_globals={'_controller_context':" + repr(internal) + "})\n"))
    destination = root() / (hashlib.sha256(body.encode()).hexdigest() + ".py")
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            stream.write(body.encode())
            temporary = stream.name
        os.chmod(temporary, 0o700)
        os.replace(temporary, destination)
    elif destination.is_symlink() or destination.read_text() != body:
        raise ValueError("Runtime launcher is already in use")
    return str(destination)


def command(script, args=()):
    return [python(), "-I", launcher(script), *args]


def command_text(script, args=()):
    argv = command(script, args)
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def environment(values):
    clean = {key: value for key, value in values.items() if not key.upper().startswith("CAGE_")}
    if "PATH" in clean:
        clean["PATH"] = os.pathsep.join(path(entry) if entry else entry for entry in clean["PATH"].split(os.pathsep))
    for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH", "XDG_RUNTIME_DIR", "XAUTHORITY"):
        if clean.get(key):
            clean[key] = path(clean[key])
    browser = clean.get("BROWSER", "")
    if "cage" in browser.lower() and Path(browser).is_file():
        clean["BROWSER"] = launcher(browser, executable=True)
    for key, prefix in (("PULSE_SERVER", "unix:"), ("IBUS_ADDRESS", "unix:path=")):
        value = clean.get(key, "")
        if value.startswith(prefix):
            clean[key] = prefix + path(value[len(prefix):])
    return clean


if __name__ == "__main__":
    os.execvpe(sys.argv[1], sys.argv[1:], environment(os.environ))
