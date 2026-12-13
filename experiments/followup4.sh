#!/usr/bin/env bash
# Same-session comparison: re-measure the NODELAY-on rows of E3 and E8 (interleaved with nothing else changed),
# so that every row of each table comes from the same session.
cd "$(dirname "$0")/.."
set -x
python experiments/drop_reps.py E3 config:nodelay-1
python experiments/drop_reps.py E8 config:nodelay-1
python experiments/e8_tuning.py --reps 5
python experiments/e3_deadline.py --reps 5
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FOLLOWUP4_DONE
