"""How fast this machine is: `python -m scripts.machine_speed` prints one JSON line.

Hosted runners have different processors, and the difference is large enough to turn a time limit red. The numbers explain
a result. They never change it."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

# Provisional. On three machines the load test's normal day passed at 0.26 seconds and failed at 0.31 and 0.32 (22 December
# 2026). The quality lane records the number every night, so that this can be set from more machines.
SLOW_SECONDS = 0.28


def processor():
    try:
        lines = Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return "unknown"
    return next((line.partition(":")[2].strip() for line in lines if line.startswith("model name")), "unknown")


def fixed_work():
    """CPU seconds for a fixed piece of the kind of work that the server does: Python objects, sorting, JSON and hashing."""
    started = time.process_time()
    for _ in range(12):
        rows = [{"id": f"{n * 7919 % 10007:05}", "start": n * 37 % 1440, "people": [n % 13, n % 7]} for n in range(8000)]
        rows.sort(key=lambda row: (row["start"], row["id"]))
        found = defaultdict(int)
        for row in json.loads(json.dumps(rows)):
            for person in row["people"]:
                found[person, row["start"] // 60] += 1
        hashlib.sha256(repr(sorted(found.items())).encode()).hexdigest()
    return time.process_time() - started


def main():
    """The same work alone, at its best of five, and on every processor at once."""
    count = os.cpu_count()
    with ProcessPoolExecutor(count, mp_context=multiprocessing.get_context("spawn")) as pool:
        alone = min(pool.submit(fixed_work).result() for _ in range(5))
        together = [work.result() for work in [pool.submit(fixed_work) for _ in range(3 * count)]]
    print(json.dumps({"processor": processor(), "processors": count, "alone_seconds": round(alone, 3),
                      "together_seconds": round(statistics.median(together), 3)}))


def measure():
    """Measured in a process of its own, before the caller starts its work."""
    done = subprocess.run([sys.executable, "-m", "scripts.machine_speed"], cwd=Path(__file__).resolve().parents[1],
                          check=True, stdout=subprocess.PIPE, text=True)
    return json.loads(done.stdout)


def is_slow(machine):
    return machine["alone_seconds"] > SLOW_SECONDS


def note(machine):
    """A remark beside a result, such as "slow machine (0.32 s)"."""
    return f"{'slow machine' if is_slow(machine) else 'usual machine'} ({machine['alone_seconds']:.2f} s)"


if __name__ == "__main__":
    main()
