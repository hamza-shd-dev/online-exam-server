"""
experiments/drop_reps.py EXP REP [REP ...] | EXP errors | EXP config:TEXT - remove repetitions (or all failed runs,
or all runs whose config contains TEXT) from results/EXP/runs.csv so they are
measured again (their raw folders are MOVED to results/_discarded, never deleted).
Used when a repetition was made with settings that differ from the others (documented in the report).
"""
import csv
import os
import shutil
import sys

from common import RESULTS, aggregate

exp, reps = sys.argv[1], set(sys.argv[2:])
path = os.path.join(RESULTS, exp, "runs.csv")
rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
cols = list(rows[0].keys())
def drop(r):
    if reps == {"errors"}:
        return r["status"] != "ok"
    if len(reps) == 1 and next(iter(reps)).startswith("config:"):
        return next(iter(reps))[7:] in r["config"]
    return r["rep"] in reps


keep = [r for r in rows if not drop(r)]
for r in rows:
    if drop(r):
        src = os.path.join(RESULTS, exp, "raw", r["config"], f"rep{r['rep']}")
        dst = os.path.join(RESULTS, "_discarded", f"{exp}_{r['config']}_rep{r['rep']}")
        n = 2
        while os.path.exists(dst):                       # earlier discard of the same run: keep both
            dst = os.path.join(RESULTS, "_discarded", f"{exp}_{r['config']}_rep{r['rep']}_v{n}")
            n += 1
        if os.path.exists(src):
            shutil.move(src, dst)
with open(path + ".tmp", "w", newline="", encoding="utf-8") as f:   # temp + swap: never truncates runs.csv
    w = csv.DictWriter(f, fieldnames=cols)
    w.writeheader()
    w.writerows(keep)
os.replace(path + ".tmp", path)
aggregate(exp)
print(f"{exp}: removed {len(rows) - len(keep)} rows")
