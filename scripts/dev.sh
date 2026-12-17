#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export ICP_DATA_DIR="$PWD/data/pruebas"
export ICP_ENV=development
export ICP_DEV_AUTOLOGIN=1
exec .venv/bin/python - <<'PY'
import errno
import http.client
import json
import os
import sys

url = "http://127.0.0.1:8001"
conn = http.client.HTTPConnection("127.0.0.1", 8001, timeout=3)
try:
    conn.request("GET", "/openapi.json")
    response = conn.getresponse()
    spec = json.loads(response.read(1024 * 1024))
    if response.status == 200 and spec.get("info", {}).get("title") == "ICP":
        print(f"ICP ya está en marcha. Abre {url}")
        sys.exit(0)
except OSError as exc:
    if exc.errno == errno.ECONNREFUSED:
        os.execv(sys.executable, [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "8001"])
except (http.client.HTTPException, ValueError, AttributeError):
    pass
finally:
    conn.close()
sys.exit("El puerto 8001 no responde como ICP. Revisa qué servicio lo está usando.")
PY
