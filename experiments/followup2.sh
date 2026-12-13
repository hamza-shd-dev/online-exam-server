#!/usr/bin/env bash
# Re-measure every "TCP_NODELAY off" configuration after fixing the client (asyncio enables NODELAY by default;
# the old runs are kept in results/_discarded).
cd "$(dirname "$0")/.."
set -x
python experiments/drop_reps.py E3 config:nodelay-0
python experiments/drop_reps.py E8 config:nodelay-0
python experiments/drop_reps.py LAB_NAGLE config:nodelay-0
python labnet/lab.py nagle --reps 5
python experiments/e8_tuning.py --reps 5
python experiments/e3_deadline.py --reps 5
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FOLLOWUP2_DONE
