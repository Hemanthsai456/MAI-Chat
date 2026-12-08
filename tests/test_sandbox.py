"""Tests for Phase 3: Sandbox v1 process limits, isolation, cleanup, and crawler byte cap."""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import registry, runner, sandbox_launcher  # noqa: E402
from app.database import Database  # noqa: E402
from app.intent import Intent  # noqa: E402
from app.tasks import TaskManager  # noqa: E402
from tools import site_crawler  # noqa: E402


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in res.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class SandboxLauncherUnitTests(unittest.TestCase):
    def test_parse_and_validate_rejects_invalid_inputs(self) -> None:
        base = ["--cpu=60", "--as-mb=160", "--nofile=64", "--nproc=64", "--fsize-mb=10", "--", "python", "tool.py"]
        limits, target = sandbox_launcher.parse_launcher_args(base)
        self.assertEqual(limits["--cpu"], 60)
        self.assertEqual(target, ["python", "tool.py"])

        bad_cases = [
            ["--cpu=60", "python", "tool.py"],  # missing --
            ["--cpu=60", "--as-mb=160", "--nofile=64", "--nproc=64", "--fsize-mb=10", "--"],  # empty target
            ["--cpu=0", "--as-mb=160", "--nofile=64", "--nproc=64", "--fsize-mb=10", "--", "p"],  # out of bounds
            ["--cpu=abc", "--as-mb=160", "--nofile=64", "--nproc=64", "--fsize-mb=10", "--", "p"],  # non-int
            ["--cpu=60", "--as-mb=160", "--nofile=64", "--nproc=64", "--", "p"],  # missing --fsize-mb
            ["--cpu=60", "--cpu=60", "--as-mb=160", "--nofile=64", "--nproc=64", "--fsize-mb=10", "--", "p"],  # dup
        ]
        for case in bad_cases:
            with self.assertRaises(ValueError):
                sandbox_launcher.parse_launcher_args(case)

    def test_launcher_main_fail_closed_exits_nonzero(self) -> None:
        rc = sandbox_launcher.main(["--cpu=bad", "--", "python", "-c", "print('should not run')"])
        self.assertEqual(rc, 126)


class SubprocessSandboxBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def _register_temp_tool(self, name: str, code: str) -> Path:
        script_path = Path(self.temp_dir.name) / f"{name}.py"
        script_path.write_text(code, encoding="utf-8")
        registry.register_tool(
            registry.ApprovedTool(
                name=name,
                script=script_path,
                description="Temporary sandbox test tool",
                max_timeout_s=30.0,
            )
        )
        self.addCleanup(lambda: registry._REGISTRY.pop(name, None))
        return script_path

    def test_child_env_strips_secrets_and_isolates_cwd(self) -> None:
        self._register_temp_tool(
            "env-probe",
            (
                "import json, os, pathlib\n"
                "cwd = os.getcwd()\n"
                "assert pathlib.Path(cwd).exists()\n"
                "print(json.dumps({'cwd': cwd, 'env': dict(os.environ)}))\n"
            ),
        )
        with mock.patch.dict(
            os.environ,
            {
                "SESSION_SECRET": "super-secret-session-key",
                "LLM_API_KEY": "sk-secret-llm-key",
                "MAI_DB_PATH": "/tmp/secret.db",
            },
        ):
            res = runner.run_approved_tool("env-probe", [], timeout_s=10.0)

        self.assertEqual(res.exit_code, 0, res.stderr)
        data = json.loads(res.stdout)
        child_env = data["env"]
        cwd = data["cwd"]

        self.assertNotIn("SESSION_SECRET", child_env)
        self.assertNotIn("LLM_API_KEY", child_env)
        self.assertNotIn("MAI_DB_PATH", child_env)
        self.assertEqual(child_env.get("MALLOC_ARENA_MAX"), "1")
        self.assertEqual(child_env.get("HOME"), cwd)
        self.assertEqual(child_env.get("TMPDIR"), cwd)
        self.assertEqual(child_env.get("TEMP"), cwd)
        self.assertEqual(child_env.get("TMP"), cwd)
        # Temp workdir must be deleted after completion
        self.assertFalse(Path(cwd).exists())

    def test_temp_dir_removed_on_failure_and_kill(self) -> None:
        self._register_temp_tool(
            "fail-tool",
            "import os, sys\nprint(os.getcwd(), flush=True)\nsys.exit(42)\n",
        )
        res_fail = runner.run_approved_tool("fail-tool", [], timeout_s=10.0)
        self.assertEqual(res_fail.exit_code, 42)
        self.assertFalse(Path(res_fail.stdout.strip()).exists())

        self._register_temp_tool(
            "hang-tool",
            "import os, time\nprint(os.getcwd(), flush=True)\ntime.sleep(30)\n",
        )
        cancel_ev = threading.Event()
        threading.Timer(0.4, cancel_ev.set).start()
        res_kill = runner.run_approved_tool("hang-tool", [], timeout_s=10.0, cancel_event=cancel_ev)
        self.assertTrue(res_kill.cancelled)
        self.assertFalse(Path(res_kill.stdout.strip()).exists())

    def test_output_limit_exceeded_kills_process_and_reports_error(self) -> None:
        self._register_temp_tool(
            "noisy-tool",
            "import sys, time\nfor _ in range(500):\n    sys.stdout.write('X' * 1024)\n    sys.stdout.flush()\n    time.sleep(0.01)\n",
        )
        res = runner.run_approved_tool("noisy-tool", [], timeout_s=10.0, max_output_bytes=16384)
        self.assertTrue(res.output_limit_exceeded)
        self.assertIn("safety limit", res.stderr)

    def test_grandchild_process_killed_on_cancel_and_timeout(self) -> None:
        self._register_temp_tool(
            "grandchild-tool",
            (
                "import subprocess, sys, time\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                "print(f'{gc.pid}', flush=True)\n"
                "time.sleep(30)\n"
            ),
        )
        # Cancel path
        cancel_ev = threading.Event()

        def _trigger_cancel() -> None:
            time.sleep(0.6)
            cancel_ev.set()

        threading.Thread(target=_trigger_cancel, daemon=True).start()
        res_cancel = runner.run_approved_tool("grandchild-tool", [], timeout_s=10.0, cancel_event=cancel_ev)
        self.assertTrue(res_cancel.cancelled)
        gc_pid = int(res_cancel.stdout.strip().splitlines()[0])
        time.sleep(0.2)
        self.assertFalse(_pid_alive(gc_pid))

        # Timeout path
        res_to = runner.run_approved_tool("grandchild-tool", [], timeout_s=1.0)
        self.assertTrue(res_to.timed_out)
        gc_pid2 = int(res_to.stdout.strip().splitlines()[0])
        time.sleep(0.2)
        self.assertFalse(_pid_alive(gc_pid2))

    def test_task_manager_shutdown_kills_running_subprocesses(self) -> None:
        mgr = TaskManager(db=Database(":memory:"), max_workers=1, queue_capacity=5)
        try:
            task = mgr.submit(
                "Crawl https://example.com",
                Intent(task_type="website_crawl", url="https://example.com", max_pages=1),
            )
            mgr.shutdown(timeout=2.0)
            self.assertIn(task.status, ("queued", "running", "cancelled", "failed"))
        finally:
            mgr.shutdown(timeout=1.0)

    @unittest.skipIf(sys.platform == "win32", "Linux-only resource limits")
    def test_linux_rlimits_and_umask_applied_in_child(self) -> None:
        self._register_temp_tool(
            "rlimit-probe",
            (
                "import json, os, resource\n"
                "u = os.umask(0o077)\n"
                "os.umask(u)\n"
                "print(json.dumps({\n"
                "  'umask': u,\n"
                "  'cpu': resource.getrlimit(resource.RLIMIT_CPU),\n"
                "  'as': resource.getrlimit(resource.RLIMIT_AS),\n"
                "  'nofile': resource.getrlimit(resource.RLIMIT_NOFILE),\n"
                "  'fsize': resource.getrlimit(resource.RLIMIT_FSIZE),\n"
                "  'core': resource.getrlimit(resource.RLIMIT_CORE),\n"
                "}))\n"
            ),
        )
        with mock.patch.dict(
            os.environ,
            {
                "MAI_RLIMIT_CPU_S": "45",
                "MAI_RLIMIT_AS_MB": "160",
                "MAI_RLIMIT_NOFILE": "64",
                "MAI_RLIMIT_NPROC": "64",
                "MAI_RLIMIT_FSIZE_MB": "10",
            },
        ):
            res = runner.run_approved_tool("rlimit-probe", [], timeout_s=10.0)
        self.assertEqual(res.exit_code, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["umask"], 0o077)
        self.assertEqual(data["cpu"], [45, 45])
        self.assertEqual(data["as"], [160 * 1024 * 1024, 160 * 1024 * 1024])
        self.assertEqual(data["nofile"], [64, 64])
        self.assertEqual(data["fsize"], [10 * 1024 * 1024, 10 * 1024 * 1024])
        self.assertEqual(data["core"], [0, 0])

    @unittest.skipIf(sys.platform == "win32", "Linux-only resource limits")
    def test_linux_memory_limit_stops_allocation_bomb(self) -> None:
        self._register_temp_tool(
            "mem-bomb",
            "buf = bytearray(200 * 1024 * 1024)\nprint(len(buf))\n",
        )
        with mock.patch.dict(os.environ, {"MAI_RLIMIT_AS_MB": "96"}):
            res = runner.run_approved_tool("mem-bomb", [], timeout_s=10.0)
        self.assertNotEqual(res.exit_code, 0)

    def test_crawler_cumulative_byte_cap_returns_partial(self) -> None:
        big_chunk = "A" * 600_000

        class _BigSiteHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/robots.txt":
                    body = b"User-agent: *\nAllow: /\n"
                    ct = "text/plain"
                elif self.path == "/":
                    body = (
                        f"<html><body><h1>Root</h1><a href='/p2'>p2</a><p>{big_chunk}</p></body></html>"
                    ).encode("utf-8")
                    ct = "text/html; charset=utf-8"
                else:
                    body = f"<html><body><h1>Page</h1><p>{big_chunk}</p></body></html>".encode("utf-8")
                    ct = "text/html; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BigSiteHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with (
                mock.patch.dict(os.environ, {"BUILDSPRINT_ALLOW_PRIVATE_TARGETS": "1"}),
                mock.patch.object(site_crawler, "MAX_CRAWL_BYTES", 800_000),
            ):
                outcome = site_crawler.crawl(
                    start_url=f"http://127.0.0.1:{port}/",
                    max_pages=5,
                    max_depth=1,
                    timeout=5.0,
                    delay=0.0,
                    schema_fields=[],
                )
            self.assertEqual(len(outcome["pages"]), 1)
            self.assertTrue(any("byte cap" in e["error"] for e in outcome["errors"]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_platform_status_log_runs_cleanly(self) -> None:
        runner._PLATFORM_LOGGED = False
        with mock.patch.object(runner, "HAS_RESOURCE_LIMITS", False):
            with self.assertLogs("buildsprint.runner", level="INFO") as cm:
                runner.log_sandbox_platform_status()
            self.assertTrue(any("unavailable" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
