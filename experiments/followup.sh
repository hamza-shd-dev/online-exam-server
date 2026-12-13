#!/usr/bin/env bash
# Follow-up measurements after the full run (see report: E1b, E7b, lab Nagle at 50 students, LAB_E6 rep 1).
cd "$(dirname "$0")/.."
set -x
python experiments/drop_reps.py LAB_E6 1
for e in LAB_E2 LAB_E4 LAB_E7 LAB_E8 LAB_DEADPEER; do python experiments/drop_reps.py $e errors; done
python labnet/lab.py e8 --reps 5
python labnet/lab.py e4 --reps 3
python labnet/lab.py e6 --reps 5
python labnet/lab.py nagle --reps 5
python experiments/e1b_async_offload.py --reps 5
python experiments/e7_security.py --reps 5 --cases slow_weak,nat_strict --exp E7b
python -m unittest discover -s tests
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FOLLOWUP_DONE
