#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
"${PYTHON:-python3}" - <<'PY'
import json
from pathlib import Path
from jrmshare.client import app as client
from jrmshare.server import app as server
for name, app in (("client", client), ("server", server)):
    Path(f"docs/openapi-{name}.json").write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n")
PY
