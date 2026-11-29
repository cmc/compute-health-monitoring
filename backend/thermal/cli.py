"""``thermalctl`` — set up, validate and diagnose a deployment.

The dashboard itself needs only a config file; this command exists so that
operators can create one, check it before a restart, and find out why a host
is not reporting.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.resources
import logging
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__
from .config import Config, load_config
from .rules import DEFAULT_THRESHOLDS

REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_config() -> str:
    """$THERMAL_CONFIG, else ./config/hosts.yaml, else the checkout's copy."""
    env = os.environ.get("THERMAL_CONFIG")
    if env:
        return env
    local = Path.cwd() / "config" / "hosts.yaml"
    if local.is_file():
        return str(local)
    repo = REPO_ROOT / "config" / "hosts.yaml"
    return str(repo if repo.is_file() else local)


def example_config_text() -> str:
    """The annotated starter config, shipped as package data."""
    return importlib.resources.files("thermal").joinpath("data/hosts.example.yaml").read_text(
        encoding="utf-8"
    )

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


@contextlib.contextmanager
def _quiet():
    """Silence config warnings; the command reports them itself."""
    logging.disable(logging.WARNING)
    try:
        yield
    finally:
        logging.disable(logging.NOTSET)


def _ok(message: str) -> None:
    print(f"  ok    {message}")


def _warn(message: str) -> None:
    print(f"  warn  {message}")


def _bad(message: str) -> None:
    print(f"  FAIL  {message}")


# --------------------------------------------------------------------------- init


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.config).expanduser()
    if target.exists() and not args.force:
        print(f"{target} already exists; pass --force to overwrite")
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(example_config_text(), encoding="utf-8")
    print(f"wrote {target}")

    env_file = target.parent / "ntfy.env"
    if not env_file.exists() or args.force:
        env_file.write_text(
            "# Sourced by docker compose; keep this file out of version control.\n"
            "NTFY_URL=https://ntfy.example.com\n"
            "NTFY_TOPIC=thermal-alerts\n"
            "NTFY_TOKEN=\n",
            encoding="utf-8",
        )
        env_file.chmod(0o600)
        print(f"wrote {env_file} (mode 600)")

    print("\nNext: edit the hosts, then run `thermalctl validate` and `thermalctl doctor`.")
    return 0


# ----------------------------------------------------------------------- validate


def _check_config(cfg: Config) -> list[str]:
    problems: list[str] = []

    if not cfg.hosts:
        problems.append("hosts: at least one host is required")
    seen: set[str] = set()
    for host in cfg.hosts:
        if not NAME_RE.match(host.name):
            problems.append(
                f"hosts: invalid name {host.name!r} (use lowercase letters, digits, . _ -)"
            )
        if host.name in seen:
            problems.append(f"hosts: duplicate name {host.name!r}")
        seen.add(host.name)
        if not host.ssh_host:
            problems.append(f"hosts[{host.name}]: ssh.host is required")
        if not host.ssh_user:
            problems.append(f"hosts[{host.name}]: ssh.user is required")
        if not host.ssh_key:
            problems.append(f"hosts[{host.name}]: ssh.key is required")

    if cfg.poll_interval_s < 5:
        problems.append("poll_interval_s: must be at least 5 seconds")
    if cfg.retention_days < 1:
        problems.append("retention_days: must be at least 1")

    for rule in cfg.workload_labels:
        try:
            re.compile(rule.match)
        except re.error as exc:
            problems.append(f"workload_labels: {rule.match!r} is not a regex ({exc})")
    for pattern in cfg.steady_fans:
        try:
            re.compile(pattern)
        except re.error as exc:
            problems.append(f"steady_fans: {pattern!r} is not a regex ({exc})")

    unknown = sorted(set(cfg.thresholds) - set(DEFAULT_THRESHOLDS))
    for key in unknown:
        problems.append(f"thresholds: unknown key {key!r} (ignored at runtime)")

    if cfg.notify.ntfy_enabled:
        if not cfg.notify.ntfy_url:
            problems.append("notify.ntfy.server: required when ntfy is enabled")
        if not cfg.notify.ntfy_topic:
            problems.append("notify.ntfy.topic: required when ntfy is enabled")
    if cfg.notify.dashboard_url and not cfg.notify.dashboard_url.startswith(
        ("http://", "https://")
    ):
        problems.append("notify.dashboard_url: must start with http:// or https://")

    return problems


def cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.config).expanduser()
    if not path.is_file():
        print(f"config not found: {path}")
        print("Run `thermalctl init` to create one.")
        return 1
    try:
        with _quiet():
            cfg = load_config(str(path))
    except Exception as exc:  # noqa: BLE001 - report any parse error to the operator
        print(f"cannot load {path}: {exc}")
        return 1

    problems = _check_config(cfg)
    if problems:
        for problem in problems:
            _bad(problem)
        return 1

    print(f"{path}: valid")
    print(f"  {len(cfg.hosts)} host(s): {', '.join(h.name for h in cfg.hosts)}")
    print(f"  poll every {cfg.poll_interval_s}s, keep {cfg.retention_days} days")
    print(f"  ntfy: {'enabled' if cfg.notify.ntfy_enabled else 'disabled'}")
    return 0


# ------------------------------------------------------------------------- doctor


def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return 127, f"{cmd[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s"
    return proc.returncode, (proc.stderr or proc.stdout).strip()


def _check_key(key: str) -> None:
    path = Path(key).expanduser()
    if not path.is_file():
        _warn(f"{key}: not readable here (expected when running on the container host)")
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        _bad(f"{path}: mode {mode:o}; ssh wants 600 or 400")
    else:
        _ok(f"{path}: mode {mode:o}")


def _check_host(host, timeout: float) -> bool:
    ssh = [
        "ssh",
        "-i",
        str(Path(host.ssh_key).expanduser()),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"ConnectTimeout={int(timeout)}",
        f"{host.ssh_user}@{host.ssh_host}",
    ]
    code, out = _run(ssh + ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"], timeout)
    if code != 0:
        _bad(f"{host.name}: ssh/nvidia-smi failed: {out.splitlines()[-1] if out else code}")
        return False
    count = len([line for line in out.splitlines() if line.strip()])
    _ok(f"{host.name}: {count} GPU(s) via ssh")

    if host.bmc is not None:
        code, out = _run(ssh + ["sudo", "-n", "ipmitool", "sensor"], timeout)
        if code == 0:
            _ok(f"{host.name}: passwordless ipmitool")
        else:
            _warn(
                f"{host.name}: ipmitool needs a sudoers rule "
                f"(see README); {out.splitlines()[-1] if out else code}"
            )
    return True


def _check_ntfy(cfg: Config, timeout: float) -> None:
    if not cfg.notify.ntfy_enabled:
        _ok("ntfy: disabled")
        return
    request = urllib.request.Request(cfg.notify.ntfy_url, method="GET")
    if cfg.notify.ntfy_token:
        request.add_header("Authorization", f"Bearer {cfg.notify.ntfy_token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            _ok(f"ntfy: {cfg.notify.ntfy_url} answered {response.status}")
    except urllib.error.HTTPError as exc:
        _warn(f"ntfy: {cfg.notify.ntfy_url} answered {exc.code}")
    except Exception as exc:  # noqa: BLE001 - any network error is the finding
        _bad(f"ntfy: {cfg.notify.ntfy_url} unreachable ({exc})")


def cmd_doctor(args: argparse.Namespace) -> int:
    path = Path(args.config).expanduser()
    try:
        with _quiet():
            cfg = load_config(str(path))
    except Exception as exc:  # noqa: BLE001
        print(f"cannot load {path}: {exc}")
        return 1

    print(f"config {path}")
    failures = 0
    for host in cfg.hosts:
        _check_key(host.ssh_key)
        if not _check_host(host, args.timeout):
            failures += 1
    _check_ntfy(cfg, args.timeout)

    print()
    if failures:
        print(f"{failures} host(s) unreachable")
        return 1
    print("all checks passed")
    return 0


# ------------------------------------------------------------------------- version


def cmd_version(_args: argparse.Namespace) -> int:
    print(f"thermalctl {__version__}")
    return 0


# ---------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="thermalctl",
        description="Configure and diagnose the thermal dashboard.",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        default=argparse.SUPPRESS,
        help="path to hosts.yaml (default: $THERMAL_CONFIG or config/hosts.yaml)",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=_default_config(),
        help=argparse.SUPPRESS,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", parents=[common], help="write a starter config and ntfy.env")
    init.add_argument("--force", action="store_true", help="overwrite existing files")
    init.set_defaults(func=cmd_init)

    validate = sub.add_parser(
        "validate", parents=[common], help="check the config without starting the app"
    )
    validate.set_defaults(func=cmd_validate)

    doctor = sub.add_parser(
        "doctor", parents=[common], help="probe ssh, nvidia-smi, ipmitool and ntfy"
    )
    doctor.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="seconds per network check (default: 8)",
    )
    doctor.set_defaults(func=cmd_doctor)

    version = sub.add_parser("version", parents=[common], help="print the version")
    version.set_defaults(func=cmd_version)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
