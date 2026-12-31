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
from apps.api.settings import Settings
from apps.api.version import __version__
from packages.contracts import release_version as rv, schemas as s
from scripts import generate_release_notes as gen
import pytest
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
    script = (
        f"const base={json.dumps(client_modules.as_uri() + '/')};"
        + r"""
const map=new Map(),storage={
  getItem:k=>map.has(k)?map.get(k):null,
  setItem:(k,v)=>map.set(k,String(v)),
  removeItem:k=>map.delete(k)
};
const {
  compareSemver,hasUnreadRelease,markReleaseSeen,readSeenRelease,maxSemver,
  parseReleaseVersion,compareReleaseVersion,formatCompactReleaseLabel,
  formatBuildIdentity,hasBuildCommitSkew
}=await import(base+'release_seen.js');
const cmp=[
  compareSemver('0.1.10','0.1.9'),
  compareSemver('0.1.9','0.1.9'),
  compareSemver('0.1.8','0.1.9')
];
const calverCmp=[
  compareReleaseVersion('2026.12.30.0','0.1.9'),
  compareReleaseVersion('2026.12.30.1','2026.12.30.0'),
  compareReleaseVersion('2026.12.30.10','2026.12.30.2'),
  compareReleaseVersion('2026.12.31.1','2026.12.30.99'),
];
const invalidCalver=parseReleaseVersion('2026.02.31.1');
const beforeA=hasUnreadRelease('acct-a','0.1.9',storage);
const emptyLatest=hasUnreadRelease('acct-a',null,storage);
const markedA=markReleaseSeen('acct-a','0.1.9',storage);
const afterA=hasUnreadRelease('acct-a','0.1.9',storage);
const newerForA=hasUnreadRelease('acct-a','0.1.10',storage);
const downgradeIgnored=markReleaseSeen('acct-a','0.1.8',storage);
const seenA=readSeenRelease('acct-a',storage);
const stillUnreadB=hasUnreadRelease('acct-b','0.1.9',storage);
const calverUnreadA=hasUnreadRelease('acct-a','2026.12.30.1',storage);
const calverMarkedA=markReleaseSeen('acct-a','2026.12.30.1',storage);
const calverAfterA=hasUnreadRelease('acct-a','2026.12.30.1',storage);
const labels=[
  formatCompactReleaseLabel('2026.12.30.1'),
  formatCompactReleaseLabel('2026.01.05.2'),
  formatCompactReleaseLabel('0.1.9')
];
const ids=[
  formatBuildIdentity('2026.12.30.1','abc1234'),
  formatBuildIdentity('0.1.9','abc1234'),
  formatBuildIdentity('2026.12.30.1',null)
];
const skew=[
  hasBuildCommitSkew('abc1234','def5678'),
  hasBuildCommitSkew('abc1234','ABC1234'),
  hasBuildCommitSkew('','def5678')
];
console.log(JSON.stringify({
  cmp,calverCmp,invalidCalver,beforeA,emptyLatest,markedA,afterA,newerForA,
  downgradeIgnored,seenA,stillUnreadB,calverUnreadA,calverMarkedA,calverAfterA,
  labels,ids,skew,max:maxSemver('0.1.9','2026.12.30.1')
}));"""
    )
    got = node(script)
    assert got == {
        "cmp": [1, 0, -1],
        "calverCmp": [1, 1, 1, 1],
        "invalidCalver": None,
        "beforeA": True,
        "emptyLatest": False,
        "markedA": True,
        "afterA": False,
        "newerForA": True,
        "downgradeIgnored": False,
        "seenA": "0.1.9",
        "stillUnreadB": True,
        "calverUnreadA": True,
        "calverMarkedA": True,
        "calverAfterA": False,
        "labels": ["Dec 30", "Jan 5", "v0.1.9"],
        "ids": ["2026.12.30.1 · abc1234", "v0.1.9 · abc1234", "2026.12.30.1"],
        "skew": [True, False, False],
        "max": "2026.12.30.1",
    }


def test_calver_and_semver_version_contract_ordering_and_validation():
    assert rv.parse_release_version("0.1.9") == (0, 0, 1, 9, 0)
    assert rv.parse_release_version("2026.12.30.0") == (1, 2026, 12, 30, 0)
    assert rv.parse_release_version("2026.12.30.1") == (1, 2026, 12, 30, 1)
    assert rv.parse_release_version("2028.02.29.1") == (1, 2028, 2, 29, 1)
    order = rv.release_version_order
    assert order("0.1.9") < order("999.999.999")
    assert order("999.999.999") < order("2026.12.30.0")
    assert order("2026.12.30.0") < order("2026.12.30.1")
    assert order("2026.12.30.2") < order("2026.12.30.10")
    assert order("2026.12.30.10") < order("2026.12.31.1")

    invalid_versions = (
        "2026.02.31.1",
        "2026.02.29.1",
        "2026.04.31.1",
        "2026.13.01.1",
        "0000.01.01.1",
        "2026.12.30.01",
        "2026.1.05.1",
        "v2026.12.30.1",
        "2026.12.30.1\n",
    )
    for invalid in invalid_versions:
        assert not rv.is_valid_release_version(invalid), invalid
        with pytest.raises(ValueError):
            rv.parse_release_version(invalid)

    # Sequence .0 is allowed on read/order parsing, rejected on write/publish paths.
    assert rv.validate_release_version("2026.12.30.0") == "2026.12.30.0"
    with pytest.raises(ValueError, match="at least 1"):
        rv.validate_write_release_version("2026.12.30.0")
    assert rv.validate_write_release_version("2026.12.30.1") == "2026.12.30.1"


def test_runtime_release_identity_env_validation_and_api_exposure(h, monkeypatch):
    sha = "a1b2c3d4" + "0" * 32
    monkeypatch.setenv("SHIFTEZ_RELEASE_ID", "2026.12.30.1")
    monkeypatch.setenv("SHIFTEZ_RELEASE_COMMIT", sha.upper())
    monkeypatch.delenv("ROTA_BUILD_COMMIT", raising=False)

    settings = Settings.from_env()
    settings.check(require_authentication=False)
    assert settings.release_id == "2026.12.30.1"
    assert settings.release_commit == sha.upper()

    me = h.get("staff", "/api/me")
    assert me["version"] == __version__
    assert me["deployed_release_id"] == "2026.12.30.1"
    assert me["deployed_release_commit"] == "a1b2c3d"
    about = h.get("staff", "/api/about")
    assert about["version"] == __version__
    assert about["deployed_release_id"] == "2026.12.30.1"
    assert about["deployed_release_commit"] == "a1b2c3d"

    # CalVer note is not filtered out against SemVer __version__.
    res = releases.publish_release_notes_for_engine(
        h.app.state.engine,
        release_id="2026.12.30.1",
        commit_sha=sha,
        title="Year-end update",
        summary="Faster checks.",
        items=[{"kind": "improved", "text": "Schedule checks finish faster."}],
        published_at="2026-12-30T09:00:00Z",
    )
    assert res["status"] == "created"
    assert h.get("staff", "/api/me")["latest_release_version"] == "2026.12.30.1"
    listing = h.get("staff", "/api/releases")
    assert listing["version"] == "2026.12.30.1"
    first = listing["releases"][0]
    assert first["version"] == "2026.12.30.1" and first["upcoming"] is False

    # Future CalVer stays upcoming for staff while current stays latest.
    future_put = h.client("operator").put(
        "/api/releases/2026.12.31.1",
        json={
            "title": "Next day",
            "summary": "Tomorrow.",
            "items": [{"kind": "new", "text": "Tomorrow."}],
            "published": True,
        },
    )
    assert future_put.status_code == 200
    assert h.get("staff", "/api/me")["latest_release_version"] == "2026.12.30.1"
    staff_releases = h.get("staff", "/api/releases")["releases"]
    staff_versions = [row["version"] for row in staff_releases]
    assert "2026.12.31.1" not in staff_versions

    # Invalid runtime env fails closed at Settings.check().
    monkeypatch.setenv("SHIFTEZ_RELEASE_ID", "2026.02.31.1")
    with pytest.raises(RuntimeError, match="SHIFTEZ_RELEASE_ID"):
        Settings.from_env().check(require_authentication=False)
    monkeypatch.setenv("SHIFTEZ_RELEASE_ID", "2026.12.30.1")
    monkeypatch.setenv("SHIFTEZ_RELEASE_COMMIT", "abc1234")
    with pytest.raises(RuntimeError, match="SHIFTEZ_RELEASE_COMMIT"):
        Settings.from_env().check(require_authentication=False)


def test_strict_changelog_mode_and_json_output_filter_internal_noise(tmp_path):
    digest_and_sha = "sha256:" + "a" * 64 + ", " + "b" * 40
    prs = [
        {
            "title": "feat(ui): missing changelog falls back only in non-strict",
            "body": "What: no changelog line",
            "labels": ["kind:gap"],
            "author": "alice",
        },
        {
            "title": "fix(api): explicit none",
            "body": "Changelog: none",
            "labels": ["kind:bug"],
            "author": "alice",
        },
        {
            "title": "perf(db): explicit internal",
            "body": "Changelog: internal",
            "labels": ["kind:perf"],
            "author": "alice",
        },
        {
            "title": "ci: fast shard",
            "body": "Changelog: Faster CI",
            "labels": ["kind:ci"],
            "author": "alice",
        },
        {
            "title": "test: coverage",
            "body": "Changelog: More tests",
            "labels": ["kind:test"],
            "author": "alice",
        },
        {
            "title": "fix: ignored",
            "body": "Changelog: Do not publish",
            "labels": ["ignore-for-release", "kind:bug"],
            "author": "alice",
        },
        {
            "title": "fix: bot bump",
            "body": "Changelog: Bot change",
            "labels": ["kind:security"],
            "author": "dependabot[bot]",
        },
        {
            "title": "feat(schedule): export",
            "body": (
                "Changelog: Export schedules faster by @alice "
                f"(`deadbeef1`, commit a1b2c3d4, {digest_and_sha})."
            ),
            "labels": ["kind:gap"],
            "author": "alice",
        },
        {
            "title": "perf(rules): faster",
            "body": "Changelog: Rule checks run faster.",
            "labels": ["kind:perf"],
            "author": "bob",
        },
        {
            "title": "fix(safety): rest",
            "body": "Changelog: Rest checks stay strict across DST.",
            "labels": ["kind:safety"],
            "author": "carol",
        },
        {
            "title": "fix(privacy): redact",
            "body": "Changelog: Redacted internal tokens in exports.",
            "labels": ["kind:privacy"],
            "author": "dave",
        },
    ]
    entry = gen.entry_from_prs(
        "2026.12.30.1",
        prs,
        published_at="2026-12-30T10:00:00Z",
        strict_changelog=True,
    )
    assert [(i["kind"], i["text"]) for i in entry["items"]] == [
        ("new", "Export schedules faster."),
        ("improved", "Rule checks run faster."),
        ("fixed", "Rest checks stay strict across DST."),
        ("security", "Redacted internal tokens in exports."),
    ]
    for item in entry["items"]:
        assert "@alice" not in item["text"] and "deadbeef1" not in item["text"]
        assert "sha256:" not in item["text"] and ("b" * 40) not in item["text"]

    # Internal-only deploy produces 0 items in strict --json mode.
    prs_path = tmp_path / "internal-prs.json"
    json_out = tmp_path / "out.json"
    internal_prs = [
        {
            "title": "feat: undocumented tweak",
            "body": "What: no changelog",
            "labels": ["kind:gap"],
            "author": "alice",
        },
        {
            "title": "chore: internal cleanup",
            "body": "Changelog: internal",
            "labels": ["kind:perf"],
            "author": "alice",
        },
    ]
    prs_path.write_text(json.dumps(internal_prs), encoding="utf-8")
    assert gen.main([
        "render-markdown",
        "--tag", "v2026.12.30.1",
        "--prs-json", str(prs_path),
        "--strict-changelog",
        "--json",
        "--published-at", "2026-12-30T10:00:00Z",
        "--output", str(json_out),
    ]) == 0
    doc = json.loads(json_out.read_text(encoding="utf-8"))
    assert doc["version"] == "2026.12.30.1"
    assert doc["items"] == [] and doc["summary"] == "" and "markdown" in doc


def test_publish_release_notes_cli_idempotent_and_preserves_developer_edits(
    h, tmp_path
):
    sha = "1234567890abcdef" * 2 + "12345678"
    empty_file = tmp_path / "empty.json"
    empty_file.write_text(json.dumps({"items": []}), encoding="utf-8")

    # Internal deploy with 0 user-facing items skips creating any DB row.
    res_empty = subprocess.run(  # noqa: S603
        [
            sys.executable, "scripts/manage.py", "publish-release-notes",
            "--release-id", "2026.12.30.1",
            "--commit-sha", sha,
            "--title", "Internal deploy",
            "--summary", "",
            "--items-json", str(empty_file),
            "--database-url", h.settings.database_url,
        ],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert json.loads(res_empty.stdout)["status"] == "skipped_empty"
    with transaction(h.app.state.engine) as db:
        found = db.scalar(
            select(m.ReleaseNote).where(m.ReleaseNote.version == "2026.12.30.1")
        )
        assert found is None

    # Sequence .0 is rejected on publish path.
    items_file = tmp_path / "items.json"
    items_file.write_text(
        json.dumps([{"kind": "new", "text": "Faster schedule view."}]),
        encoding="utf-8",
    )
    res_zero = subprocess.run(  # noqa: S603
        [
            sys.executable, "scripts/manage.py", "publish-release-notes",
            "--release-id", "2026.12.30.0",
            "--commit-sha", sha,
            "--title", "Zero seq",
            "--items-json", str(items_file),
            "--database-url", h.settings.database_url,
        ],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert res_zero.returncode != 0

    # User-facing publish creates automation-owned row; rerun is unchanged.
    cmd = [
        sys.executable, "scripts/manage.py", "publish-release-notes",
        "--release-id", "2026.12.30.1",
        "--commit-sha", sha,
        "--title", "December update",
        "--summary", "Speed improvements.",
        "--items-json", str(items_file),
        "--database-url", h.settings.database_url,
    ]
    out1 = subprocess.run(  # noqa: S603
        cmd, cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    created = json.loads(out1)
    assert created["status"] == "created" and created["revision"] == 1
    out2 = subprocess.run(  # noqa: S603
        cmd, cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    unchanged = json.loads(out2)
    assert unchanged["status"] == "unchanged" and unchanged["revision"] == 1

    # Updated automation payload updates automation-owned row cleanly.
    items_file.write_text(
        json.dumps([
            {"kind": "new", "text": "Faster schedule view."},
            {"kind": "fixed", "text": "Fixed swap display."},
        ]),
        encoding="utf-8",
    )
    out3 = subprocess.run(  # noqa: S603
        cmd, cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    updated = json.loads(out3)
    assert updated["status"] == "updated" and updated["revision"] == 2

    # Developer edit sets updated_by and is preserved across automation reruns.
    edited = h.client("operator").put(
        "/api/releases/2026.12.30.1",
        json={
            "expected_revision": 2,
            "title": "Curated by developer",
            "summary": "Hand-edited.",
            "items": [{"kind": "new", "text": "Curated highlight."}],
            "published": True,
        },
    )
    assert edited.status_code == 200, edited.text
    out4 = subprocess.run(  # noqa: S603
        cmd, cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    preserved = json.loads(out4)
    assert preserved["status"] == "preserved"
    assert preserved["revision"] == edited.json()["revision"]
    with transaction(h.app.state.engine) as db:
        row = db.scalar(
            select(m.ReleaseNote).where(m.ReleaseNote.version == "2026.12.30.1")
        )
        assert row.title == "Curated by developer" and row.updated_by is not None


def test_publish_release_notes_cli_stdin_mode_validation_and_bounds(h):
    sha = "abcdef1234567890" * 2 + "abcdef12"
    base_cmd = [
        sys.executable,
        "scripts/manage.py",
        "publish-release-notes",
        "--stdin",
        "--database-url",
        h.settings.database_url,
    ]

    def run_stdin(payload: str, *, extra: list[str] | None = None):
        return subprocess.run(  # noqa: S603
            [*base_cmd, *(extra or [])],
            input=payload,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    # Empty items cleanly no-op (exit 0, skip DB write).
    empty_res = run_stdin(json.dumps({
        "release_id": "2026.12.30.2",
        "commit_sha": sha,
        "title": "Internal deploy",
        "summary": "",
        "items": [],
    }))
    assert empty_res.returncode == 0, empty_res.stderr
    assert json.loads(empty_res.stdout)["status"] == "skipped_empty"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(
            select(m.ReleaseNote).where(m.ReleaseNote.version == "2026.12.30.2")
        ) is None

    # Invalid sequence .0, invalid calendar date, bad commit SHA, extra keys,
    # mixed flags, and >256 KiB payload all fail closed.
    bad_cases = [
        json.dumps({
            "release_id": "2026.12.30.0",
            "commit_sha": sha,
            "title": "Bad seq",
            "summary": "",
            "items": [],
        }),
        json.dumps({
            "release_id": "2026.02.31.1",
            "commit_sha": sha,
            "title": "Bad date",
            "summary": "",
            "items": [],
        }),
        json.dumps({
            "release_id": "2026.12.30.2",
            "commit_sha": "shortsha",
            "title": "Bad sha",
            "summary": "",
            "items": [],
        }),
        json.dumps({
            "release_id": "2026.12.30.2",
            "commit_sha": sha,
            "title": "Extra",
            "summary": "",
            "items": [],
            "unknown": True,
        }),
        json.dumps({
            "release_id": "2026.12.30.2",
            "commit_sha": sha,
            "title": "Too big",
            "summary": "x" * (256 * 1024 + 16),
            "items": [],
        }),
    ]
    for raw in bad_cases:
        assert run_stdin(raw).returncode != 0
    assert run_stdin("{}", extra=["--release-id", "2026.12.30.2"]).returncode != 0

    # User-facing stdin publish creates, reruns idempotently, updates, and
    # preserves Developer-edited rows.
    first_payload = json.dumps({
        "release_id": "2026.12.30.2",
        "commit_sha": sha,
        "title": "Continuous release",
        "summary": "Faster schedule loads.",
        "items": [{"kind": "improved", "text": "Schedules open faster."}],
    })
    created = run_stdin(first_payload)
    assert created.returncode == 0, created.stderr
    assert json.loads(created.stdout)["status"] == "created"
    rerun = run_stdin(first_payload)
    assert rerun.returncode == 0 and json.loads(rerun.stdout)["status"] == "unchanged"

    edited = h.client("operator").put(
        "/api/releases/2026.12.30.2",
        json={
            "expected_revision": 1,
            "title": "Developer curated",
            "summary": "Edited.",
            "items": [{"kind": "new", "text": "Curated item."}],
            "published": True,
        },
    )
    assert edited.status_code == 200, edited.text
    preserved = run_stdin(first_payload)
    assert preserved.returncode == 0
    assert json.loads(preserved.stdout)["status"] == "preserved"
