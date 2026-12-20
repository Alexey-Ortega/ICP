#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
out=$(mktemp "$HOME/Proyectos/ICP-homelab-XXXXXX.tar.gz")
tar -czf "$out" app.py requirements.txt LICENSE THIRD_PARTY.md notices core/*.py services/*.py templates static scripts/migrate.py scripts/restore.py deploy/icp.service deploy/install-guest.sh
printf '%s\n' "$out"
