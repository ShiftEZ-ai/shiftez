"""Automated release notes generator, bundled JSON validation, idempotent DB sync, and /api/me exposure."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import main as api_main, models as m
from apps.api.db import transaction
from apps.api.services import releases
from apps.api.version import __version__
from packages.contracts import schemas as s
from scripts import generate_release_notes as gen
from .test_client_app_fragments import node
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "packages/contracts/release_notes.json"
EXPECTED_VERSIONS = [__version__, "0.1.9", "0.1.8", "0.1.7", "0.1.6"]


def test_extract_changelog_parses_formats_and_skips_none():
    assert gen.extract_changelog("What: x\nChangelog: Clearer swap confirmation prompts.") == (True, "Clearer swap confirmation prompts.")
    assert gen.extract_changelog("**Changelog:** Added interactive web schedule export (#4761) by @devuser") == (True, "Added interactive web schedule export")
    assert gen.extract_changelog("## Changelog\n- Faster rule checking across drafts.\n\n## Test\n- pytest") == (True, "Faster rule checking across drafts.")
    assert gen.extract_changelog("What: CI tweak\nChangelog: none") == (True, None)
    assert gen.extract_changelog("Changelog: N/A") == (True, None)
    assert gen.extract_changelog("What: no changelog section here") == (False, None)


def test_entry_from_prs_filters_noise_maps_kinds_and_strips_handles():
    prs = [
        {"title": "feat: internal helper", "body": "Changelog: none", "labels": ["kind:gap"], "author": "alice"},
        {"title": "ci: speed up shards", "body": "Changelog: Faster CI", "labels": ["kind:ci"], "author": "alice"},
        {"title": "test: add regression", "body": "", "labels": ["kind:test"], "author": "alice"},
        {"title": "fix: hidden tweak", "body": "Changelog: Skip me", "labels": ["ignore-for-release", "kind:bug"], "author": "alice"},
        {"title": "fix: bump package", "body": "Changelog: Updated dep", "labels": ["kind:security"], "author": {"login": "dependabot[bot]"}},
        {"title": "fix: update action", "body": "", "labels": ["kind:bug"], "author": "renovate[bot]"},
        {"title": "fix(privacy): guard export (#9001)", "body": "Changelog: Prevented private notes in shared exports by @alice (Closes #88).", "labels": ["kind:privacy", "kind:bug"], "author": "alice"},
        {"title": "fix(safety): keep minimum rest (#9002)", "body": "Changelog: Minimum rest rules apply over clock changes.", "labels": ["kind:safety"], "author": "bob"},
        {"title": "perf(schedule): faster grid (#9003)", "body": "Changelog: Schedule views load faster on large departments.", "labels": ["kind:perf"], "author": "carol"},
        {"title": "feat(web): interactive exported web schedule (#4761)", "body": "What: interactive HTML export.", "labels": ["kind:gap"], "author": "dave"},
        {"title": "perf(schedule): duplicate", "body": "Changelog: schedule views load faster on large departments.", "labels": ["kind:perf"], "author": "eve"},
        {"title": "chore(deps): tidy lockfile", "body": "", "labels": [], "author": "frank"},
    ]
    entry = gen.entry_from_prs("0.2.0", prs, published_at="2026-12-30T10:00:00Z")
    validated = s.BundledReleaseNote.model_validate(entry)
    assert validated.version == "0.2.0"
    assert [(i.kind, i.text) for i in validated.items] == [
        ("new", "Interactive exported web schedule."),
        ("improved", "Schedule views load faster on large departments."),
        ("fixed", "Minimum rest rules apply over clock changes."),
        ("security", "Prevented private notes in shared exports."),
    ]
    rendered = gen.render_markdown(entry, tag="v0.2.0", image_ref="ghcr.io/shiftez-ai/shiftez@sha256:" + "a" * 64, commit_sha="b" * 40)
    assert "**Image:** `ghcr.io/shiftez-ai/shiftez@sha256:" in rendered and ("**Commit:** `" + "b" * 40 + "`") in rendered
    assert "### New\n\n- Interactive exported web schedule." in rendered and "### Security\n\n- Prevented private notes" in rendered
    assert "@alice" not in rendered and "#9001" not in rendered and "dependabot" not in rendered


def test_entry_from_prs_enforces_release_limits():
    oversized = "A" * (s.RELEASE_LIMITS["item"] + 50)
    prs = [{"title": f"fix: item {i}", "body": f"Changelog: {i} {oversized}", "labels": ["kind:bug"], "author": "dev"}
           for i in range(s.RELEASE_LIMITS["items"] + 10)]
    entry = gen.entry_from_prs("0.2.1", prs, published_at="2026-12-30T10:00:00Z")
    assert len(entry["items"]) == s.RELEASE_LIMITS["items"]
    assert all(len(item["text"]) <= s.RELEASE_LIMITS["item"] for item in entry["items"])


def test_bundled_release_notes_json_is_valid_and_clean():
    raw = json.loads(BUNDLE.read_text(encoding="utf-8"))
    bundle = s.ReleaseNotesBundle.model_validate(raw)
    gen.validate_bundle_data(raw)
    assert [entry.version for entry in bundle.releases] == EXPECTED_VERSIONS
    for entry in bundle.releases:
        assert entry.summary and entry.items
        for text in (entry.title, entry.summary, *(i.text for i in entry.items)):
            assert not re.search(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_-]+", text) and not re.search(r"\(#\d+\)", text)
            assert "/home/" not in text and "http://" not in text and "https://" not in text


def test_generate_release_notes_cli_subcommands(tmp_path):
    assert gen.main(["validate-bundle", "--bundle", str(BUNDLE)]) == 0
    md_out = tmp_path / "notes.md"
    assert gen.main(["render-markdown", "--tag", "v0.1.9", "--bundle", str(BUNDLE),
                     "--image-ref", "ghcr.io/example/app@sha256:" + "1" * 64, "--commit-sha", "2" * 40, "--output", str(md_out)]) == 0
    rendered = md_out.read_text(encoding="utf-8")
    assert "**Image:** `ghcr.io/example/app@sha256:" in rendered and "Exported web schedules are interactive" in rendered

    prs_path, temp_bundle = tmp_path / "prs.json", tmp_path / "bundle.json"
    prs_path.write_text(json.dumps([{"title": "feat: new report", "body": "Changelog: Added monthly summary report.", "labels": ["kind:gap"], "author": "dev"}]), encoding="utf-8")
    temp_bundle.write_text(BUNDLE.read_text(encoding="utf-8"), encoding="utf-8")
    assert gen.main(["update-bundle", "--version", "0.1.11", "--bundle", str(temp_bundle), "--prs-json", str(prs_path),
                     "--title", "Monthly summary reporting", "--published-at", "2026-12-30T12:00:00Z"]) == 0
    updated = gen.load_bundle(temp_bundle)
    assert updated["releases"][0]["version"] == "0.1.11"
    assert updated["releases"][0]["items"] == [{"kind": "new", "text": "Added monthly summary report."}]


def test_sync_bundled_notes_is_idempotent_skips_upcoming_and_preserves_developer_overrides(h, tmp_path):
    bundle_file = tmp_path / "release_notes.json"
    payload = {"releases": [
        {"version": "0.10.0", "title": "Upcoming", "summary": "Future.", "published_at": "2026-12-31T00:00:00Z", "items": [{"kind": "new", "text": "Future."}]},
        {"version": "0.1.9", "title": "Bundled 0.1.9", "summary": "Initial.", "published_at": "2026-12-29T05:08:44Z", "items": [{"kind": "improved", "text": "Faster."}]},
        {"version": "0.1.8", "title": "Bundled 0.1.8", "summary": "Earlier.", "published_at": "2026-12-28T19:34:40Z", "items": [{"kind": "fixed", "text": "Cleaner."}]},
    ]}
    bundle_file.write_text(json.dumps(payload), encoding="utf-8")

    assert releases.sync_bundled_notes_for_engine(h.app.state.engine, current_version="0.1.9", bundle_path=bundle_file) == {
        "created": 2, "updated": 0, "unchanged": 0, "preserved": 0, "skipped_upcoming": 1}
    assert releases.sync_bundled_notes_for_engine(h.app.state.engine, current_version="0.1.9", bundle_path=bundle_file) == {
        "created": 0, "updated": 0, "unchanged": 2, "preserved": 0, "skipped_upcoming": 1}
    with transaction(h.app.state.engine) as db:
        assert {row.version: (row.revision, row.updated_by) for row in db.scalars(select(m.ReleaseNote))} == {"0.1.8": (1, None), "0.1.9": (1, None)}

    edited = h.client("operator").put("/api/releases/0.1.9", json={
        "expected_revision": 1, "title": "Developer custom 0.1.9", "summary": "Custom wording.",
        "items": [{"kind": "new", "text": "Manually curated highlight."}], "published": True})
    assert edited.status_code == 200, edited.text
    custom_rev = edited.json()["revision"]

    payload["releases"][1]["title"] = "Updated bundled 0.1.9"
    payload["releases"][2]["title"] = "Updated bundled 0.1.8"
    bundle_file.write_text(json.dumps(payload), encoding="utf-8")
    assert releases.sync_bundled_notes_for_engine(h.app.state.engine, current_version="0.1.9", bundle_path=bundle_file) == {
        "created": 0, "updated": 1, "unchanged": 0, "preserved": 1, "skipped_upcoming": 1}
    with transaction(h.app.state.engine) as db:
        r18 = db.scalar(select(m.ReleaseNote).where(m.ReleaseNote.version == "0.1.8"))
        r19 = db.scalar(select(m.ReleaseNote).where(m.ReleaseNote.version == "0.1.9"))
        assert r18.title == "Updated bundled 0.1.8" and r18.revision == 2 and r18.updated_by is None
        assert r19.title == "Developer custom 0.1.9" and r19.revision == custom_rev and r19.updated_by is not None


def test_me_exposes_latest_release_version_across_roles_and_organisations(tenants):  # noqa: F811
    h, engine, _, _ = tenants
    assert h.get("staff", "/api/me")["latest_release_version"] is None
    assert h.get(OTHER + "admin", "/api/me")["latest_release_version"] is None
    releases.sync_bundled_notes_for_engine(engine)
    assert h.get("staff", "/api/me")["latest_release_version"] == __version__
    assert h.get("admin", "/api/me")["latest_release_version"] == __version__
    assert h.get(OTHER + "admin", "/api/me")["latest_release_version"] == __version__
    assert h.client("operator").put("/api/releases/9.9.9", json={"title": "Future", "summary": "Soon", "items": [], "published": True}).status_code == 200
    assert h.get("staff", "/api/me")["latest_release_version"] == __version__
    assert h.get("operator", "/api/me")["latest_release_version"] == __version__


def test_lifespan_startup_and_manage_cli_sync_release_notes(h):
    assert api_main.app.state.sync_release_notes is True
    h.app.state.sync_release_notes = True
    with TestClient(h.app, base_url=h.settings.public_origin):
        pass
    with transaction(h.app.state.engine) as db:
        assert sorted(db.scalars(select(m.ReleaseNote.version)), key=releases._order, reverse=True) == EXPECTED_VERSIONS
    result = subprocess.run([sys.executable, "scripts/manage.py", "sync-release-notes", "--database-url", h.settings.database_url],
                            cwd=ROOT, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {"created": 0, "updated": 0, "unchanged": len(EXPECTED_VERSIONS),
                                       "preserved": 0, "skipped_upcoming": 0}


def test_release_seen_semver_and_per_account_storage(client_modules):
    got = node(f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
const map=new Map(),storage={getItem:k=>map.has(k)?map.get(k):null,setItem:(k,v)=>map.set(k,String(v)),removeItem:k=>map.delete(k)};
const {compareSemver,hasUnreadRelease,markReleaseSeen,readSeenRelease,maxSemver}=await import(base+'release_seen.js');
const cmp=[compareSemver('0.1.10','0.1.9'),compareSemver('0.1.9','0.1.9'),compareSemver('0.1.8','0.1.9')];
const beforeA=hasUnreadRelease('acct-a','0.1.9',storage),emptyLatest=hasUnreadRelease('acct-a',null,storage);
const markedA=markReleaseSeen('acct-a','0.1.9',storage),afterA=hasUnreadRelease('acct-a','0.1.9',storage);
const newerForA=hasUnreadRelease('acct-a','0.1.10',storage),downgradeIgnored=markReleaseSeen('acct-a','0.1.8',storage);
const seenA=readSeenRelease('acct-a',storage),stillUnreadB=hasUnreadRelease('acct-b','0.1.9',storage);
console.log(JSON.stringify({cmp,beforeA,emptyLatest,markedA,afterA,newerForA,downgradeIgnored,seenA,stillUnreadB,max:maxSemver('0.1.9','0.1.10')}));""")
    assert got == {"cmp": [1, 0, -1], "beforeA": True, "emptyLatest": False, "markedA": True, "afterA": False,
                   "newerForA": True, "downgradeIgnored": False, "seenA": "0.1.9", "stillUnreadB": True, "max": "0.1.10"}
