#!/usr/bin/env sh
# deploy/cloud_up.sh -- thin wrapper: python deploy/scout.py cloud-up "$@" (deploy/README.md).
# From PowerShell: python deploy\scout.py cloud-up <args>
set -eu
if command -v python3 >/dev/null 2>&1 && python3 -c "" >/dev/null 2>&1; then PY=python3; else PY=python; fi
exec "${PYTHON:-$PY}" "$(dirname "$0")/scout.py" cloud-up "$@"
