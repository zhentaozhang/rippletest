import os
import shutil
import sys

from rippletest.defaults import RippleError
from rippletest.paths import is_real_within

SANDBOX_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
SANDBOX_MAX_PROCESSES = 2048
SANDBOX_MAX_OPEN_FILES = 512
SANDBOX_MAX_FILE_SIZE_BYTES = 64 * 1024 * 1024
SANDBOX_DEFAULT_TIMEOUT_SEC = 120.0
ALLOW_UNSANDBOXED_ENV = "RIPPLE_ALLOW_UNSANDBOXED"
_SENSITIVE_HOME_PATHS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".azure",
    ".config/gcloud", ".netrc", ".git-credentials", ".pypirc",
)


class SandboxUnavailableError(RippleError):
    pass


def is_unsandboxed_allowed() -> bool:
    value = os.environ.get(ALLOW_UNSANDBOXED_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


def _contains_path(parent: str, child: str) -> bool:
    try:
        return is_real_within(child, parent)
    except OSError:
        return False


def _sensitive_home_paths(
    cwd: str, writable_paths: list[str],
) -> list[str]:
    home = os.path.expanduser("~")
    found: list[str] = []
    # 若工作区或可写路径位于敏感目录之下(如临时家目录场景),不能屏蔽
    # 该父目录,否则会把正常测试所需路径一并隐藏。
    protected = [cwd, *writable_paths]
    for rel in _SENSITIVE_HOME_PATHS:
        path = os.path.join(home, rel)
        if not os.path.exists(path):
            continue
        real = os.path.realpath(path)
        if any(_contains_path(real, item) for item in protected):
            continue
        if real not in found:
            found.append(real)
    return found


def _sbpl_string(path: str) -> str:
    escaped = (path.replace("\\", "\\\\")
               .replace('"', '\\"')
               .replace("\n", "\\n")
               .replace("\r", "\\r")
               .replace("\t", "\\t"))
    return f'"{escaped}"'


def build_sbpl_profile(
    writable_paths: list[str],
    denied_read_paths: list[str] | None = None,
) -> str:
    # 策略默认允许 file-read,再对敏感家目录追加 deny;写权限只开放显式
    # 可写目录及 /dev/null、/dev/zero。
    roots: list[str] = []
    for path in writable_paths:
        for candidate in (os.path.abspath(path), os.path.realpath(path)):
            if candidate and candidate not in roots:
                roots.append(candidate)
    write_rules = [
        "(literal " + _sbpl_string("/dev/null") + ")",
        "(literal " + _sbpl_string("/dev/zero") + ")",
    ]
    for root in roots:
        write_rules.append("(subpath " + _sbpl_string(root) + ")")
    deny_rules = []
    for path in denied_read_paths or ():
        real = os.path.realpath(path)
        if not real:
            continue
        if os.path.isdir(real):
            deny_rules.append(
                "(deny file-read* (subpath " + _sbpl_string(real) + "))")
        else:
            deny_rules.append(
                "(deny file-read* (literal " + _sbpl_string(real) + "))")
    return "\n".join([
        "(version 1)",
        "(deny default)",
        "(deny network*)",
        "(allow process*)",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow file-read*)",
        *deny_rules,
        "(allow file-write* " + " ".join(write_rules) + ")",
        "",
    ])


def _sandbox_exec_path() -> str | None:
    found = shutil.which("sandbox-exec")
    if found:
        return found
    candidate = "/usr/bin/sandbox-exec"
    return candidate if os.path.exists(candidate) else None


def _bwrap_path() -> str | None:
    return shutil.which("bwrap")


def backend_name() -> str:
    if sys.platform == "darwin":
        if _sandbox_exec_path():
            return "sandbox-exec"
        raise SandboxUnavailableError(
            "OS isolation unavailable: macOS sandbox-exec not found")
    if sys.platform.startswith("linux"):
        if _bwrap_path():
            return "bwrap"
        raise SandboxUnavailableError(
            "OS isolation unavailable: bubblewrap (bwrap) not found; "
            "install bubblewrap to run sandboxed probes")
    raise SandboxUnavailableError(
        f"OS isolation unavailable on platform {sys.platform!r}")


def _ensure_unprivileged() -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise SandboxUnavailableError(
            "refusing to run sandboxed code as root (uid 0)")


def write_profile(
    path: str, writable_paths: list[str],
    denied_read_paths: list[str] | None = None,
) -> str:
    backend_name()
    _ensure_unprivileged()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(build_sbpl_profile(writable_paths, denied_read_paths))
    return path


def wrap_command(
    cmd: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    writable_paths: list[str],
    profile_path: str,
) -> list[str]:
    if is_unsandboxed_allowed():
        return list(cmd)
    backend = backend_name()
    _ensure_unprivileged()
    if backend == "sandbox-exec":
        sandbox_exec = _sandbox_exec_path()
        if not sandbox_exec:
            raise SandboxUnavailableError(
                "OS isolation unavailable: sandbox-exec not found")
        write_profile(
            profile_path, writable_paths,
            denied_read_paths=_sensitive_home_paths(cwd, writable_paths))
        return [sandbox_exec, "-f", profile_path, "--", *cmd]

    bwrap = _bwrap_path()
    if not bwrap:
        raise SandboxUnavailableError(
            "OS isolation unavailable: bubblewrap (bwrap) not found")
    # 只读根 + 私有 /dev、/proc;先屏蔽敏感家目录,再 bind 可写目录,
    # 挂载顺序保证可写路径不会覆盖前面的敏感路径隔离。
    args = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--clearenv",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]
    for sensitive in _sensitive_home_paths(cwd, writable_paths):
        if os.path.isdir(sensitive):
            args.extend(["--tmpfs", sensitive])
        else:
            args.extend(["--ro-bind", "/dev/null", sensitive])
    for path in sorted({
        p for raw in writable_paths
        for p in (os.path.abspath(raw), os.path.realpath(raw))
    }):
        args.extend(["--bind", path, path])
    args.extend(["--chdir", cwd])
    for key in sorted(env):
        args.extend(["--setenv", key, env[key]])
    args.append("--")
    args.extend(cmd)
    return args
