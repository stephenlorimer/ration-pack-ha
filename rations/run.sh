#!/usr/bin/with-contenv sh
set -e
echo "[rations] starting Ration Pack on port 8099"
cd /app
exec python3 -u main.py
