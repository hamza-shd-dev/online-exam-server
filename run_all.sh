#!/usr/bin/env bash
# Reproduce everything: tests, local experiments E1-E8, lab experiments, analysis, figures.
# Works in Git Bash on Windows and in bash on Linux. Docker is needed for the lab part.
# Usage:  ./run_all.sh            (full: several hours)
#         REPS=3 ./run_all.sh     (fewer repetitions)
#         QUICK=1 ./run_all.sh    (tiny smoke run, ~15 min)
set -e
cd "$(dirname "$0")"
PY=${PY:-python}
REPS=${REPS:-5}
Q=${QUICK:-0}

echo "== 1. unit / end-to-end / crash tests"
$PY -m unittest discover -s tests

echo "== 2. local experiments (one machine)"
for e in e1_concurrency e2_burst e3_deadline e4_timewait e5_failures e6_heterogeneous e7_security e8_tuning; do
  $PY experiments/$e.py --reps "$REPS" --quick "$Q"
done

if [ "$Q" = "0" ] && command -v docker >/dev/null 2>&1; then
  echo "== 3. Linux-kernel experiments in the ISOLATED docker lab"
  $PY labnet/lab.py all --reps "$REPS"
  $PY labnet/lab.py down
else
  echo "== 3. skipped lab experiments (quick mode or no docker)"
fi

echo "== 4. analysis + figures"
$PY experiments/capacity_model.py
$PY experiments/plot_results.py
$PY experiments/results_report.py
echo "done: see results/RESULTS.md, results/figures/, results/analysis/capacity_model.md"
