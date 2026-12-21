#!/usr/bin/env bash
# Deploy custom_components/ankermake into the HAOS VM (VMID 102 on proxmox .89).
# Usage: bash deploy.sh   (run from C:\Hermes\ankermake-ha)
# Proxmox has no `qm push` on PVE 9.2 and the VM has no wget, so file transfer
# goes: scp to .89 -> python3 http.server on .89 -> curl inside the VM.
set -euo pipefail
cd "$(dirname "$0")"

PVE=root@192.168.89.89
VM=102
CFG=/mnt/data/supervisor/homeassistant

STAGE=/tmp/am-stage
mkdir -p "$STAGE"
cp -r custom_components/ankermake "$STAGE/"
find "$STAGE" -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
find "$STAGE" -name "*.pyc" -delete

tar czf /tmp/ankermake.tar -C "$STAGE" ankermake
scp -q /tmp/ankermake.tar "$PVE":/tmp/ankermake.tar

ssh "$PVE" "cd /tmp && nohup python3 -m http.server 8765 >/dev/null 2>&1 & PID=\$!; sleep 1; \
  qm guest exec $VM -- /bin/sh -c 'curl -sS http://192.168.89.89:8765/ankermake.tar -o /tmp/ankermake.tar'; \
  RC=\$?; kill \$PID 2>/dev/null; exit \$RC"

ssh "$PVE" "qm guest exec $VM -- /bin/sh -c 'mkdir -p $CFG/custom_components && \
  tar xzf /tmp/ankermake.tar -C $CFG/custom_components && \
  ls $CFG/custom_components/ankermake/manifest.json && echo DEPLOY-OK'"

echo "--- restarting HA core ---"
ssh "$PVE" "qm guest exec $VM -- /bin/sh -c 'ha core restart'" >/dev/null
echo "deployed (HA restarting; ~60s to come back)"