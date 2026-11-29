#!/usr/bin/env sh
# deploy/switch_to_cloud.sh -- thin wrapper: python deploy/scout.py switch-to-cloud "$@" (deploy/README.md).
# From PowerShell: python deploy\scout.py switch-to-cloud <args>
set -eu
if command -v python3 >/dev/null 2>&1 && python3 -c "" >/dev/null 2>&1; then PY=python3; else PY=python; fi
exec "${PYTHON:-$PY}" "$(dirname "$0")/scout.py" switch-to-cloud "$@"
