#!/bin/sh
# Solo para una primera instalación en un contenedor Debian dedicado.
set -eu
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] && [ "$(systemd-detect-virt --container)" = lxc ] && ! command -v pveversion >/dev/null || exit 1
[ ! -e /opt/icp ] && [ ! -e /var/lib/icp ] && [ ! -e /etc/systemd/system/icp.service ] || exit 1
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3-venv ca-certificates curl
adduser --system --group --home /var/lib/icp --no-create-home icp
install -d -m 0755 /opt/icp
cp -r app.py requirements.txt services core static templates scripts /opt/icp/
python3 -m venv /opt/icp/.venv
/opt/icp/.venv/bin/python -m pip install --disable-pip-version-check -r /opt/icp/requirements.txt
install -m 0644 deploy/icp.service /etc/systemd/system/icp.service
systemctl daemon-reload
systemctl enable --now icp
curl -fsSL --retry 6 --retry-connrefused http://127.0.0.1:8000/ | grep -qi 'Crear base'
