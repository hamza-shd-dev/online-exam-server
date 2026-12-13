#!/usr/bin/env bash
# Finish after the C: disk-full stop (run from D:). E1b re-measured from scratch (its runs.csv was emptied),
# E3/E8 NODELAY-on rows re-measured in the same session, then tests, report, model, figures.
cd "$(dirname "$0")/.."
export TMP=/d/cn/tmp TEMP=/d/cn/tmp TMPDIR=/d/cn/tmp
set -x
python experiments/e1b_async_offload.py --reps 5
python experiments/drop_reps.py E3 config:nodelay-1
python experiments/drop_reps.py E8 config:nodelay-1
python experiments/e8_tuning.py --reps 5
python experiments/e3_deadline.py --reps 5
python -m unittest discover -s tests
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FINISH_DONE
