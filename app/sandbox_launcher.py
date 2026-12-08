"""POSIX-only fail-closed subprocess sandbox launcher.

Applies umask(0o077) and resource limits (RLIMIT_*) from validated CLI arguments
before execv-ing the target tool, so no limit configuration leaks into the child
environment and fork/thread-safety issues of Python preexec_fn are avoided.
"""
from __future__ import annotations

import os
import sys

try:
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None  # type: ignore[assignment]


_BOUNDS: dict[str, tuple[int, int]] = {
    "--cpu": (1, 3600),
    "--as-mb": (16, 1024),
    "--nofile": (16, 4096),
    "--nproc": (1, 4096),
    "--fsize-mb": (1, 512),
}


def _fail(msg: str) -> int:
    sys.stderr.write(f"sandbox_launcher error: {msg}\n")
    sys.stderr.flush()
    return 126


def parse_launcher_args(argv: list[str]) -> tuple[dict[str, int], list[str]]:
    """Parse and strictly validate launcher flags before '--' and the target command after '--'."""
    if "--" not in argv:
        raise ValueError("missing '--' separator before target command")
    sep_idx = argv.index("--")
    flag_args = argv[:sep_idx]
    target_argv = argv[sep_idx + 1 :]
    if not target_argv:
        raise ValueError("missing target command after '--'")

    limits: dict[str, int] = {}
    for item in flag_args:
        if "=" not in item:
            raise ValueError(f"invalid launcher flag format: {item!r}")
        key, raw_val = item.split("=", 1)
        if key not in _BOUNDS:
            raise ValueError(f"unknown launcher flag: {key!r}")
        if key in limits:
            raise ValueError(f"duplicate launcher flag: {key!r}")
        try:
            val = int(raw_val)
        except ValueError as exc:
            raise ValueError(f"flag {key} requires an integer, got {raw_val!r}") from exc
        lo, hi = _BOUNDS[key]
        if val < lo or val > hi:
            raise ValueError(f"flag {key} value {val} out of bounds [{lo}, {hi}]")
        limits[key] = val

    missing = [k for k in _BOUNDS if k not in limits]
    if missing:
        raise ValueError(f"missing required launcher flags: {', '.join(missing)}")

    return limits, target_argv


def apply_limits(limits: dict[str, int]) -> None:
    """Apply umask 077 and POSIX rlimits; raises on any failure (fail-closed)."""
    from typing import Any

    if resource is None:
        raise RuntimeError("resource module is unavailable on this platform")
    res: Any = resource

    os.umask(0o077)

    cpu_s = limits["--cpu"]
    as_bytes = limits["--as-mb"] * 1024 * 1024
    nofile = limits["--nofile"]
    nproc = limits["--nproc"]
    fsize_bytes = limits["--fsize-mb"] * 1024 * 1024

    res.setrlimit(res.RLIMIT_CPU, (cpu_s, cpu_s))
    res.setrlimit(res.RLIMIT_AS, (as_bytes, as_bytes))
    res.setrlimit(res.RLIMIT_NOFILE, (nofile, nofile))
    if hasattr(res, "RLIMIT_NPROC"):
        res.setrlimit(res.RLIMIT_NPROC, (nproc, nproc))
    res.setrlimit(res.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))
    res.setrlimit(res.RLIMIT_CORE, (0, 0))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        limits, target_argv = parse_launcher_args(args)
        apply_limits(limits)
    except Exception as exc:
        return _fail(str(exc))

    os.execv(target_argv[0], target_argv)
    return 126  # pragma: no cover - execv replaces process


if __name__ == "__main__":
    raise SystemExit(main())
