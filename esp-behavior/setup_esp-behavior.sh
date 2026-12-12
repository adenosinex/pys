#!/bin/bash
# One-click redeploy for esp-behavior (pys, shoc). Run on the box as root.
set -euo pipefail
SLUG=esp-behavior
PORT=18596
CODE_DIR=/srv/apphub/code/python/${SLUG}
DATA_DIR=/srv/apphub/data/projects/${SLUG}
echo '[setup] data dir + symlink ...'
mkdir -p ${DATA_DIR}/cache
[ -L ${CODE_DIR}/data ] || ln -s ${DATA_DIR} ${CODE_DIR}/data
chown -R apphub:apphub ${CODE_DIR} ${DATA_DIR}
echo '[setup] venv deps ...'
runuser -u apphub -- /srv/apphub/envs/isolated/${SLUG}/bin/pip install --no-cache-dir -q -r ${CODE_DIR}/requirements.txt
echo '[setup] restart ...'
runuser -u apphub -- /srv/apphub/envs/panel/bin/python3 -c "
import sys; sys.path.insert(0,'/srv/apphub/panel')
from services.runner import restart_project_service
print(restart_project_service('${SLUG}'))
"
for i in $(seq 1 10); do
  if curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:${PORT}/api/overview"; then
    echo "[setup] OK: port ${PORT} responding"
    exit 0
  fi
  sleep 1
done
echo '[setup] FAIL: port not responding' >&2
exit 1
