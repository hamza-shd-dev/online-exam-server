#!/usr/bin/env bash
# E1r: repeat E1 at 2,000 students (reproducibility check); E1b again with the corrected hash offload; final tests.
cd "$(dirname "$0")/.."
set -x
python experiments/e1_concurrency.py --sizes 2000 --exp E1r --reps 5
python experiments/drop_reps.py E1b config:hash_in_thread-1
python experiments/e1b_async_offload.py --reps 5
python -m unittest discover -s tests
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FOLLOWUP3_DONE
