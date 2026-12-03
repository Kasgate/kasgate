"""Make the gateway package (app.channels) and the harness importable for local, CI-free runs."""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for path in (HERE, HERE.parents[1] / "apps" / "gateway"):
    sys.path.insert(0, str(path))
