#!/usr/bin/env bash
# Полный прогон: ./run_all.sh /path/to/dataset [labels.csv]
set -euo pipefail
DATA=${1:?путь к данным}
LABELS=${2:-}
WORK=${WORK:-work}
EXTRA=""
[ -n "$LABELS" ] && EXTRA="--labels $LABELS"

python scripts/01_prepare.py --data "$DATA" $EXTRA --work "$WORK"
python scripts/02_embed.py --work "$WORK" --backbones miewid mega dinov2 --variants masked raw
python scripts/03_evaluate.py --work "$WORK" --ablation \
  --use miewid_masked mega_masked dinov2_masked miewid_raw
python scripts/03_evaluate.py --work "$WORK" --use miewid_masked mega_masked dinov2_masked --local --shortlist 10
echo "Готово. Отчёт: $WORK/report/report.html ; демо: streamlit run app.py -- --work $WORK"
