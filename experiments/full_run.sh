#!/usr/bin/env bash
# Phase 6: the full measured run used for the report (host first, then the Linux lab;
# never both at the same time so they do not compete for CPU).
cd "$(dirname "$0")/.."
set -x
python labnet/lab.py e7 --reps 1
python experiments/e1_concurrency.py --reps 5
python experiments/e3_deadline.py --reps 5
python experiments/e2_burst.py --reps 5
python experiments/e5_failures.py --reps 5
python experiments/e7_security.py --reps 5
python experiments/e8_tuning.py --reps 5
python experiments/e6_heterogeneous.py --reps 5
python experiments/e4_timewait.py --reps 3
python labnet/lab.py deadpeer --reps 5
python labnet/lab.py e2 --reps 5
python labnet/lab.py nagle --reps 5
python labnet/lab.py e7 --reps 5
python labnet/lab.py e6 --reps 5
python labnet/lab.py e8 --reps 5
python labnet/lab.py e4 --reps 3
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FULL_RUN_DONE
