"""Approved-tool runner with streaming bounded output capture and process lifecycle controls.

Rules enforced here:
  * only tools registered in the approved registry can run;
  * arguments are strictly validated against tool specifications;
  * the process is started with an argument list and shell=False (no shell injection);
  * the child gets a minimal, safe environment allowlist (never leaking API keys);
  * on POSIX with `resource`, a fail-closed launcher applies umask 077 and RLIMIT_* before exec;
  * timeouts, output-cap breaches, and user cancellation terminate the entire process group;
  * stdout and stderr are captured incrementally with bounded in-flight memory;
  * exit code, duration, stdout, and stderr are captured and returned.
"""
from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .registry import _REGISTRY, ApprovedTool, get_tool  # noqa: F401

try:
    import resource as _resource_mod  # noqa: F401
    HAS_RESOURCE_LIMITS = sys.platform != "win32"
except ImportError:
    HAS_RESOURCE_LIMITS = False

log = logging.getLogger("buildsprint.runner")

PROJECT_DIR = Path(__file__).resolve().parent.parent
TOOLS_DIR = PROJECT_DIR / "tools"
SANDBOX_LAUNCHER = Path(__file__).resolve().parent / "sandbox_launcher.py"
MAX_CAPTURE_BYTES = 2_000_000
MAX_LINE_BYTES = 1_000_000

DEFAULT_RLIMIT_CPU_S = 60
DEFAULT_RLIMIT_AS_MB = 160
DEFAULT_RLIMIT_NOFILE = 64
DEFAULT_RLIMIT_NPROC = 64
DEFAULT_RLIMIT_FSIZE_MB = 10

_PLATFORM_LOGGED = False
_PLATFORM_LOG_LOCK = threading.Lock()

# Proxy, CA and OS-critical runtime variables.
# API keys, session secrets, and temp paths are deliberately EXCLUDED.
CHILD_ENV_ALLOWLIST = (
    "PATH", "LANG", "LC_ALL",
    "SYSTEMROOT", "SystemRoot", "WINDIR", "windir", "SYSTEMDRIVE",
    "COMSPEC", "PATHEXT",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
)

# Explicit allowlist of crawler configuration env vars forwarded to site-crawler.
# No other MAI_* or secret variables are ever forwarded.
ALLOWED_CRAWL_ENV_VARS = (
    "MAI_CRAWL_MAX_TOTAL_PAGES",
    "MAI_CRAWL_MAX_PRIMARY_PAGES",
    "MAI_CRAWL_MAX_EXTERNAL_HOSTS",
    "MAI_CRAWL_MAX_PAGES_PER_EXTERNAL",
    "MAI_CRAWL_MIN_HOST_DELAY_S",
    "MAI_CRAWL_MAX_CRAWL_DELAY_S",
    "MAI_CRAWL_MAX_PAGE_TEXT_CHARS",
    "MAI_CRAWL_MAX_PAGE_TEXT_BYTES",
    "MAI_CRAWL_MAX_EMITTED_BYTES",
    "MAI_CRAWL_MAX_URLS_PER_PATH",
    "MAI_CRAWL_SITEMAP_MAX_BYTES",
    "MAI_CRAWL_SITEMAP_MAX_DECOMPRESSED_BYTES",
    "MAI_CRAWL_SITEMAP_MAX_URLS",
    "MAI_CRAWL_SITEMAP_MAX_FETCHES",
    "MAI_CRAWL_WALL_DEADLINE_S",
)

# Backward-compatibility alias
APPROVED_TOOLS = _REGISTRY


def log_sandbox_platform_status() -> None:
    """Log once at startup when POSIX resource limits are unavailable (e.g. Windows)."""
    global _PLATFORM_LOGGED
    with _PLATFORM_LOG_LOCK:
        if _PLATFORM_LOGGED:
            return
        _PLATFORM_LOGGED = True
    if not HAS_RESOURCE_LIMITS:
        log.info("Linux resource limits are unavailable on this platform; subprocess rlimits will not be applied.")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, str(default)).strip()
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def get_rlimit_config() -> dict[str, int]:
    """Return configured POSIX resource limits for tool subprocesses."""
    return {
        "cpu": _env_int("MAI_RLIMIT_CPU_S", DEFAULT_RLIMIT_CPU_S),
        "as_mb": _env_int("MAI_RLIMIT_AS_MB", DEFAULT_RLIMIT_AS_MB),
        "nofile": _env_int("MAI_RLIMIT_NOFILE", DEFAULT_RLIMIT_NOFILE),
        "nproc": _env_int("MAI_RLIMIT_NPROC", DEFAULT_RLIMIT_NPROC),
        "fsize_mb": _env_int("MAI_RLIMIT_FSIZE_MB", DEFAULT_RLIMIT_FSIZE_MB),
    }


@dataclass
class CliResult:
    tool: str
    args: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    duration_s: float
    timeout_s: float
    timed_out: bool
    cancelled: bool
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    output_limit_exceeded: bool = False


class _StreamCapture(threading.Thread):
    """Thread that reads a process stream incrementally up to a strict byte limit."""

    def __init__(
        self,
        stream,
        limit_bytes: int,
        on_line: Callable[[str], None] | None = None,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.limit_bytes = limit_bytes
        self.on_line = on_line
        self.max_line_bytes = max_line_bytes
        self.buffer = bytearray()
        self.truncated = False
        self.total_bytes_read = 0

    def _emit_line(self, raw_line: bytes) -> None:
        if self.on_line is None:
            return
        stripped = raw_line.rstrip(b"\r\n")
        if not stripped:
            return
        if len(stripped) > self.max_line_bytes:
            self.on_line("__OVERSIZED_LINE__")
            return
        self.on_line(stripped.decode("utf-8", errors="replace"))

    def run(self) -> None:
        line_buf = bytearray()
        dropping_oversized = False
        try:
            chunk_size = 4096
            while True:
                chunk = self.stream.read(chunk_size)
                if not chunk:
                    break
                self.total_bytes_read += len(chunk)
                if self.on_line is not None:
                    start = 0
                    while True:
                        nl = chunk.find(b"\n", start)
                        if nl == -1:
                            part = chunk[start:]
                            if not dropping_oversized:
                                if len(line_buf) + len(part) > self.max_line_bytes:
                                    dropping_oversized = True
                                    line_buf.clear()
                                else:
                                    line_buf.extend(part)
                            break
                        part = chunk[start : nl + 1]
                        if dropping_oversized:
                            self.on_line("__OVERSIZED_LINE__")
                            dropping_oversized = False
                        else:
                            line_buf.extend(part)
                            self._emit_line(bytes(line_buf))
                            line_buf.clear()
                        start = nl + 1
                else:
                    remaining = self.limit_bytes - len(self.buffer)
                    if remaining > 0:
                        self.buffer.extend(chunk[:remaining])
                    if len(self.buffer) >= self.limit_bytes and len(chunk) > remaining:
                        self.truncated = True
            if self.on_line is not None:
                if dropping_oversized:
                    self.on_line("__OVERSIZED_LINE__")
                elif line_buf:
                    self._emit_line(bytes(line_buf))
                    line_buf.clear()
        except (ValueError, OSError):
            pass
        finally:
            try:
                self.stream.close()
            except Exception:
                pass

    def get_text(self) -> tuple[str, bool]:
        text = self.buffer.decode("utf-8", errors="replace")
        return text, self.truncated


def _kill_proc_tree(proc: subprocess.Popen) -> None:
    """Safely terminate a process and its child/grandchild processes on Windows or POSIX."""
    if proc.poll() is not None:
        return

    pid = proc.pid
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        # POSIX: SIGTERM the process group first, short grace period, then SIGKILL
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=0.5)
                return
            except subprocess.TimeoutExpired:
                pass
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def run_approved_tool(
    name: str,
    args: list[str],
    timeout_s: float,
    cancel_event: threading.Event | None = None,
    max_output_bytes: int | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
) -> CliResult:
    """Run an approved tool with bounded execution and streaming output capture."""
    tool = get_tool(name)
    if tool is None:
        raise KeyError(f"tool '{name}' is not on the approved list")

    if not all(isinstance(arg, str) for arg in args):
        raise TypeError("CLI arguments must be strings")

    validated_args = tool.validate_args(args)
    timeout = min(max(float(timeout_s), 1.0), tool.max_timeout_s)
    if max_output_bytes is not None:
        effective_max_output = max_output_bytes
    elif "MAI_MAX_OUTPUT_BYTES" in os.environ:
        effective_max_output = _env_int("MAI_MAX_OUTPUT_BYTES", tool.max_output_bytes)
    else:
        effective_max_output = tool.max_output_bytes

    target_argv = [sys.executable, "-I", str(tool.script), *validated_args]
    if HAS_RESOURCE_LIMITS:
        cfg = get_rlimit_config()
        argv = [
            sys.executable,
            "-I",
            str(SANDBOX_LAUNCHER),
            f"--cpu={cfg['cpu']}",
            f"--as-mb={cfg['as_mb']}",
            f"--nofile={cfg['nofile']}",
            f"--nproc={cfg['nproc']}",
            f"--fsize-mb={cfg['fsize_mb']}",
            "--",
            *target_argv,
        ]
    else:
        argv = target_argv

    timed_out = cancelled = output_limit_exceeded = False
    started = time.monotonic()
    cancel_ev = cancel_event or threading.Event()

    workdir = tempfile.mkdtemp(prefix="bs-task-")
    if sys.platform != "win32":
        os.chmod(workdir, 0o700)

    # Build clean allowlisted environment with HOME/TMPDIR isolated to the per-task temp dir
    env: dict[str, str] = {}
    for key in CHILD_ENV_ALLOWLIST:
        if key in os.environ:
            env[key] = os.environ[key]
    if name == "site-crawler":
        for key in ALLOWED_CRAWL_ENV_VARS:
            if key in os.environ:
                env[key] = os.environ[key]
    env["HOME"] = workdir
    env["TMPDIR"] = workdir
    env["TEMP"] = workdir
    env["TMP"] = workdir
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["MALLOC_ARENA_MAX"] = "1"

    if "SSL_CERT_FILE" not in env:
        try:
            import certifi
            env["SSL_CERT_FILE"] = certifi.where()
        except ImportError:
            pass

    # Restrict BUILDSPRINT_ALLOW_PRIVATE_TARGETS strictly to explicit test runs
    is_test_env = (
        os.environ.get("MAI_TESTING") == "1"
        or "unittest" in sys.modules
        or "pytest" in sys.modules
        or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    )
    if is_test_env and os.environ.get("BUILDSPRINT_ALLOW_PRIVATE_TARGETS") == "1":
        env["BUILDSPRINT_ALLOW_PRIVATE_TARGETS"] = "1"

    proc = None
    try:
        if cancel_ev.is_set():
            return CliResult(
                tool=name,
                args=list(validated_args),
                exit_code=-1,
                stdout="",
                stderr="Task was cancelled prior to tool execution.",
                duration_s=0.0,
                timeout_s=timeout,
                timed_out=False,
                cancelled=True,
            )

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": env,
            "cwd": workdir,
            "shell": False,
        }

        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
        else:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        proc = subprocess.Popen(argv, **popen_kwargs)

        stdout_capture = _StreamCapture(proc.stdout, effective_max_output, on_line=on_stdout_line)
        stderr_capture = _StreamCapture(proc.stderr, effective_max_output)
        stdout_capture.start()
        stderr_capture.start()

        while proc.poll() is None:
            if cancel_ev.is_set():
                cancelled = True
                _kill_proc_tree(proc)
                break
            if stdout_capture.total_bytes_read + stderr_capture.total_bytes_read > effective_max_output:
                output_limit_exceeded = True
                _kill_proc_tree(proc)
                break
            if time.monotonic() - started >= timeout:
                timed_out = True
                _kill_proc_tree(proc)
                break
            time.sleep(0.05)

        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc)
            proc.wait(timeout=2.0)

        stdout_capture.join(timeout=1.0)
        stderr_capture.join(timeout=1.0)

        if not output_limit_exceeded and (
            stdout_capture.total_bytes_read + stderr_capture.total_bytes_read > effective_max_output
        ):
            output_limit_exceeded = True

        stdout_str, stdout_trunc = stdout_capture.get_text()
        stderr_str, stderr_trunc = stderr_capture.get_text()
        if output_limit_exceeded:
            limit_note = f"Tool output exceeded the {effective_max_output}-byte safety limit and was terminated."
            stderr_str = f"{stderr_str}\n{limit_note}".strip()

    finally:
        if proc and proc.poll() is None:
            _kill_proc_tree(proc)

        def _cleanup() -> None:
            for _ in range(5):
                try:
                    shutil.rmtree(workdir, ignore_errors=False)
                    break
                except Exception:
                    time.sleep(0.1)
            else:
                shutil.rmtree(workdir, ignore_errors=True)

        _cleanup()

    duration = round(time.monotonic() - started, 2)
    return CliResult(
        tool=name,
        args=list(validated_args),
        exit_code=proc.returncode if proc else None,
        stdout=stdout_str,
        stderr=stderr_str,
        duration_s=duration,
        timeout_s=timeout,
        timed_out=timed_out,
        cancelled=cancelled,
        stdout_truncated=stdout_trunc,
        stderr_truncated=stderr_trunc,
        output_limit_exceeded=output_limit_exceeded,
    )
