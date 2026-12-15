#!/usr/bin/python3 -I
"""Forced command of the triage-ro SSH key: incident-triage on finland-01
asks for host data about one netdata alarm and gets JSON back.

Request (SSH_ORIGINAL_COMMAND): "<alarm name> <chart id>". It only selects
entries of /etc/triage-collect.json; nothing from it reaches a command line
except names that are already in that allowlist.

Read-only by construction: pm2 logs are read as files (the pm2 CLI would start
a daemon when none is running), systemd state comes from `systemctl show` and
`journalctl`, never from anything that can change a unit. Runs as the
unprivileged triage-ro user (group systemd-journal for other units' logs).

Answer: {"sources": {name: text}, "errors": {name: reason}}. Unknown alarm =
empty sources, exit 0: "nothing to add" is not a failure."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys

CONFIG = "/etc/triage-collect.json"
TOKEN = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
LINES = 100
SOURCE_BYTES = 16 * 1024
TOTAL_BYTES = 48 * 1024
CMD_TIMEOUT = 5
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "SYSTEMD_COLORS": "0", "SYSTEMD_PAGER": ""}
UNIT_PROPS = "ActiveState,SubState,Result,NRestarts,ExecMainStatus,ActiveEnterTimestamp,InactiveEnterTimestamp"


def parse(request: str) -> tuple[str, str] | None:
    parts = request.split()
    if len(parts) != 2 or not all(TOKEN.match(p) for p in parts):
        return None
    return parts[0], parts[1]


def pm2_app_of(chart: str, apps: list[str]) -> str | None:
    """`app.pm2_<app>_<metric>` -> the longest allowlisted app it starts with."""
    hits = [a for a in apps if chart.startswith(f"app.pm2_{a}_")]
    return max(hits, key=len) if hits else None


def plan(alarm: str, chart: str, cfg: dict) -> list[tuple[str, str, str]]:
    """[(source name, kind, argument)]: what to read for this alarm."""
    out: list[tuple[str, str, str]] = []
    if alarm in cfg.get("kernel_alarms", []):
        out.append(("kernel", "kernel", ""))
    entry = cfg.get("alarms", {}).get(alarm, {})
    apps = list(entry.get("pm2", []))
    app = pm2_app_of(chart, cfg.get("pm2_apps", []))
    if app and app not in apps:
        apps.insert(0, app)
    for a in apps:
        out.append((f"pm2:{a}", "pm2", a))
    for unit in entry.get("units", []):
        out.append((f"unit:{unit}:state", "unit_state", unit))
        out.append((f"unit:{unit}:journal", "unit_journal", unit))
    return out


def tail_file(path: str) -> str:
    # O_NONBLOCK: a FIFO planted under a log name must not hang the read.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        os.lseek(fd, max(0, st.st_size - SOURCE_BYTES), os.SEEK_SET)
        data = os.read(fd, SOURCE_BYTES)
    finally:
        os.close(fd)
    lines = data.decode("utf-8", "replace").splitlines()
    if st.st_size > SOURCE_BYTES:
        lines = lines[1:]  # the first line is cut mid-way
    return "\n".join(lines[-LINES:])


def pm2_logs(app: str, log_dir: str) -> dict[str, str]:
    """Current (not rotated) out/error logs of one pm2 app: `<app>-out.log`,
    `<app>-error-3.log` for a cluster instance."""
    name = re.compile(rf"^{re.escape(app)}-(out|error)(-\d+)?\.log$")
    found = sorted(f for f in os.listdir(log_dir) if name.match(f))
    if not found:
        raise OSError("no pm2 log files")
    # error first: it is what the model needs most if the total cap bites
    found.sort(key=lambda f: "-out" in f)
    return {f.removesuffix(".log"): tail_file(os.path.join(log_dir, f)) for f in found[:4]}


def run(argv: list[str]) -> str:
    res = subprocess.run(argv, capture_output=True, timeout=CMD_TIMEOUT, env=ENV, stdin=subprocess.DEVNULL,
                         check=False)
    text = res.stdout[-SOURCE_BYTES:].decode("utf-8", "replace")
    if res.returncode != 0:
        err = res.stderr[-500:].decode("utf-8", "replace").strip()
        raise OSError(f"exit {res.returncode}: {err}")
    return text


def read(kind: str, arg: str, cfg: dict) -> dict[str, str] | str:
    if kind == "kernel":
        return run(["journalctl", "-k", "--since=-1h", f"-n{LINES}", "--no-pager", "-q", "-o", "short-iso"])
    if kind == "pm2":
        return pm2_logs(arg, cfg["pm2_log_dir"])
    if kind == "unit_state":
        return run(["systemctl", "show", "--no-pager", f"--property={UNIT_PROPS}", "--", arg])
    if kind == "unit_journal":
        return run(["journalctl", f"--unit={arg}", "--since=-6h", f"-n{LINES}", "--no-pager", "-q", "-o",
                    "short-iso"])
    raise ValueError(kind)


def collect(request: str, cfg: dict, reader=read) -> dict:
    parsed = parse(request)
    if parsed is None:
        return {"error": "expected: <alarm> <chart>"}
    sources: dict[str, str] = {}
    errors: dict[str, str] = {}
    budget = TOTAL_BYTES
    for name, kind, arg in plan(*parsed, cfg):
        try:
            got = reader(kind, arg, cfg)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            errors[name] = str(e)[:300]
            continue
        for key, text in (got.items() if isinstance(got, dict) else [(name, got)]):
            key = key if key == name else f"{name}:{key.removeprefix(arg + '-')}"
            if budget <= 0:
                errors[key] = "skipped: total size cap"
                continue
            sources[key] = text[-budget:]
            budget -= len(sources[key])
    return {"sources": sources, "errors": errors}


def main() -> int:
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        print(json.dumps({"error": f"config: {e}"}))
        return 1
    out = collect(os.environ.get("SSH_ORIGINAL_COMMAND", ""), cfg)
    print(json.dumps(out, ensure_ascii=False))
    return 64 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main())
