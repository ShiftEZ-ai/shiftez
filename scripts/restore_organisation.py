#!/usr/bin/env python3
"""Restore one encrypted organisation export into an empty organisation slot.

The target is explicit and is checked by the inventory-driven restore service.
No existing organisation rows are updated or deleted.
"""
import argparse
import json
from pathlib import Path
import sys

from sqlalchemy import create_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.api.services.organisation_export import OrganisationExportError, open_export_artifact, restore_organisation
from apps.api.settings import Settings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args()
    try:
        payload = json.loads(args.artifact.read_text())
        if "ciphertext" in payload:
            payload = open_export_artifact(payload, Settings.from_env())
        engine = create_engine(args.database_url)
        with engine.begin() as db:
            result = restore_organisation(db, payload, target_organisation_id=args.target)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, OrganisationExportError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
