#!/usr/bin/env python3
"""Плагин netdata: OOM-убийства вне контейнеров bug-hunt (чарт host_oom.kills).

Штатный mem.oom_kill считает и PoC, которые упираются в свой лимит памяти по
задумке. Диспетчер bug-hunt кладёт их в bughunt.slice, остальные верхние cgroup
считаются здесь. memory.events иерархичен: счётчик не теряется с контейнером."""
import glob
import os
import sys
import time

ROOT = "/sys/fs/cgroup"
SKIP = "bughunt.slice"
EVERY = 10


def kills(root=ROOT):
    """Имя верхней cgroup → сколько её процессов убито с её создания."""
    out = {}
    for path in glob.glob(os.path.join(root, "*", "memory.events")):
        name = os.path.basename(os.path.dirname(path))
        if name == SKIP:
            continue
        try:
            with open(path) as f:
                out[name] = int(dict(line.split() for line in f)["oom_kill"])
        except FileNotFoundError:
            continue  # cgroup исчезла между glob и open
    if not out:
        raise RuntimeError(f"no memory.events under {root}")
    return out


def delta(prev, cur):
    return sum(max(0, n - prev.get(name, 0)) for name, n in cur.items())


def main():
    every = max(EVERY, int(sys.argv[1]) if len(sys.argv) > 1 else 0)
    prev = kills()
    print(f"CHART host_oom.kills '' 'OOM kills outside bug-hunt containers' kills oom host_oom.kills line 900 {every}")
    print("DIMENSION kills '' absolute 1 1", flush=True)
    while True:
        time.sleep(every)
        cur = kills()
        print(f"BEGIN host_oom.kills\nSET kills = {delta(prev, cur)}\nEND", flush=True)
        prev = cur


if __name__ == "__main__":
    main()
