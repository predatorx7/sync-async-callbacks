"""Writes the OpenAPI document to ``api/openapi.json`` at the repository root.

Run it from ``service/`` after you change a route or a schema:

    uv run python scripts/export_openapi.py
"""

import json
from pathlib import Path

from callbacks.api.app import app

OUTPUT = Path(__file__).resolve().parents[2] / "api" / "openapi.json"


def main() -> None:
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps(app.openapi(), indent=2) + "\n")
    print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
    main()
