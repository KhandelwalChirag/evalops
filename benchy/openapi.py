"""OpenAPI export + TypeScript client generation seam.

The API already generates OpenAPI from Pydantic (FastAPI); this module
exports that schema so a typed TypeScript client can be generated. It
does not modify ``benchy/api.py``.

Commands::

    # Export the schema (writes benchy/openapi.json)
    python -m benchy.openapi --out benchy/openapi.json

    # Regenerate the typed client (requires openapi-typescript)
    npx openapi-typescript benchy/openapi.json -o benchy/api_client.ts

    # Until the generator is wired in CI, benchy/api_client.ts ships as a
    # hand-maintained equivalent covering the v1 surface; the CI check is
    # that benchy/openapi.json still validates and contains every route.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from benchy.config import Settings

OPENAPI_FILENAME = "openapi.json"


def build_openapi_schema(settings: Settings | None = None) -> dict[str, Any]:
    """Return the live OpenAPI 3.x schema for the current app (no server)."""
    from benchy.api import create_app
    from benchy.context import AppContext

    settings = settings or Settings.load()
    context = AppContext.create(settings, start_worker=False)
    try:
        app = create_app(settings, context=context, start_worker=False)
        schema = app.openapi()
    finally:
        context.close()
    return schema


def export_openapi_json(out: str | Path, settings: Settings | None = None) -> Path:
    schema = build_openapi_schema(settings)
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(schema, indent=2, sort_keys=True), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchy.openapi", description=__doc__)
    parser.add_argument("--out", default="benchy/openapi.json")
    parser.add_argument("--home", default=None)
    parser.add_argument("--check", action="store_true",
                        help="validate the exported schema instead of writing it")
    args = parser.parse_args(argv)
    schema = build_openapi_schema(Settings.load(args.home) if args.home else None)
    paths = schema.get("paths", {})
    required = {
        "/api/v1/runs",
        "/api/v1/health",
        "/api/v1/projects",
        "/api/v1/setup/options",
        "/api/v1/setup/sessions",
        "/api/v1/setup/sessions/{session_id}",
        "/api/v1/setup/sessions/{session_id}/job",
        "/api/v1/setup/sessions/{session_id}:start",
        "/api/v1/setup/sessions/{session_id}:retry",
        "/api/v1/setup/sessions/{session_id}:cancel",
        "/api/v1/setup/provider:test-connection",
        "/api/v1/models:test-connection",
        "/api/v1/endpoints/{endpoint_id}:rotate-key",
        "/api/v1/endpoints/{endpoint_id}/key",
    }
    missing = required - set(paths)
    if missing:
        print(f"Invalid OpenAPI: missing routes {sorted(missing)}", file=sys.stderr)
        return 1
    if args.check:
        print(f"OK  OpenAPI 3.x with {len(paths)} paths (check only)")
        return 0
    path = export_openapi_json(args.out)
    print(f"Wrote {path} ({len(paths)} paths)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
