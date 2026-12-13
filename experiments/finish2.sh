#!/usr/bin/env bash
# Same-session E3 and E8: every row (NODELAY on AND off) re-measured interleaved in one session on 2026-12-02,
# because the NODELAY-off rows came from an earlier session and the machine's speed drifts between sessions.
cd "$(dirname "$0")/.."
export TMP=/d/cn/tmp TEMP=/d/cn/tmp TMPDIR=/d/cn/tmp
set -x
python experiments/drop_reps.py E3 config:nodelay
python experiments/drop_reps.py E8 config:nodelay
python experiments/e3_deadline.py --reps 5
python experiments/e8_tuning.py --reps 5
python experiments/results_report.py
python experiments/capacity_model.py
python experiments/plot_results.py
echo FINISH2_DONE
