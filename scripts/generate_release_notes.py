#!/usr/bin/env python3
"""Generate and validate plain-English release notes from merged PR metadata and the bundled JSON."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUNDLE = ROOT / "packages/contracts/release_notes.json"

EXCLUDED_LABELS = frozenset({"ignore-for-release", "kind:ci", "kind:test"})
EXCLUDED_AUTHORS = frozenset({"dependabot[bot]", "renovate[bot]", "github-actions[bot]", "app/dependabot", "app/renovate", "dependabot", "renovate"})
KIND_HEADINGS = {"new": "New", "improved": "Improved", "fixed": "Fixed", "security": "Security"}
LABEL_PRIORITY: tuple[tuple[str, str], ...] = (
    ("kind:security", "security"), ("kind:privacy", "security"), ("kind:gap", "new"),
    ("kind:safety", "fixed"), ("kind:bug", "fixed"), ("kind:perf", "improved"),
    ("kind:design", "improved"), ("kind:data", "improved"),
)

sys.path.insert(0, str(ROOT))
from packages.contracts.release_version import (  # noqa: E402
    RELEASE_VERSION_PATTERN as _RELEASE_VERSION_PATTERN,
    is_valid_release_version,
    release_version_order,
)

RELEASE_VERSION_RE = re.compile(_RELEASE_VERSION_PATTERN)

try:
    from packages.contracts import schemas as _schemas
    RELEASE_LIMITS = dict(_schemas.RELEASE_LIMITS)
    RELEASE_ITEM_KINDS: tuple[str, ...] = tuple(_schemas.RELEASE_ITEM_KINDS)
except Exception:  # pragma: no cover - minimal CI runner without pydantic
    _schemas = None
    RELEASE_LIMITS = {"title": 120, "summary": 1000, "items": 50, "item": 500}
    RELEASE_ITEM_KINDS = ("new", "improved", "fixed", "security")

_SKIP_CHANGELOG = frozenset({
    "none", "n/a", "na", "no", "internal", "internal.",
    "internal only", "internal only.", "null", "-", "—", "none.",
})
_INTERNAL_TITLE_RE = re.compile(r"^(?:(?:ci|test|tests|chore|build|docs|style|refactor)(?:\([^)]*\))?!?:|revert\b|bump\b|merge\b)", re.I)
_CONVENTIONAL_RE = re.compile(r"^(?P<type>feat|fix|perf|design|security|safety|privacy|data)(?:\([^)]*\))?!?\s*:\s*", re.I)
_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9][A-Za-z0-9_-]*")
_PR_REF_RE = re.compile(r"\s*\((?:(?:Closes|Fixes|Resolves|Refs)\s+)?#\d+(?:,\s*#\d+)*\)", re.I)
_INLINE_ISSUE_RE = re.compile(r"\b(?:Closes|Fixes|Resolves|Refs)\s+#\d+\b[.:;]?\s*", re.I)
_DIGEST_HASH_RE = re.compile(r"\bsha256:[0-9a-fA-F]{12,64}\b")
_FULL_SHA_RE = re.compile(r"\b[0-9a-fA-F]{40}\b")
_COMMIT_HASH_RE = re.compile(r"\bcommit\s+[0-9a-fA-F]{7,40}\b", re.I)
_PAREN_HASH_RE = re.compile(
    r"\s*\((?:commit\s+)?(?=[0-9a-fA-F]*[0-9])[0-9a-fA-F]{7,40}\)", re.I
)
_CODE_HASH_RE = re.compile(r"`(?=[0-9a-fA-F]*[0-9])[0-9a-fA-F]{7,40}`")
_CHANGELOG_INLINE_RE = re.compile(r"(?im)^[ \t]*(?:[-*]\s*)?(?:\*\*changelog\s*:\*\*|\*\*changelog\*\*\s*:|changelog\s*:)\s*(.*)$")
_CHANGELOG_HEADING_RE = re.compile(r"(?im)^[ \t]*#{1,4}\s+changelog\s*$")
_NEXT_SECTION_RE = re.compile(r"(?im)^[ \t]*(?:#{1,4}\s+\S|(?:\*\*)?(?:what|why|test|tests|testing|verification|summary|notes|checklist|risk|rollback)(?:\*\*)?\s*:)")


def version_order(version: str) -> tuple[int, int, int, int, int]:
    return release_version_order(version)


def sanitize_text(text: str, *, max_length: int) -> str:
    """Strip handles, internal PR/issue refs, hashes, bullets, and extra spaces."""
    lines = [re.sub(r"^\s*(?:[-*•]\s+|\d+\.\s+)", "", line).strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").splitlines()]
    joined = " ".join(part for part in lines if part)
    joined = re.sub(r"\s+\bby\s+@[A-Za-z0-9][A-Za-z0-9_-]*", "", joined, flags=re.I)
    joined = _HANDLE_RE.sub("", joined)
    joined = _INLINE_ISSUE_RE.sub("", _PR_REF_RE.sub("", joined))
    joined = _DIGEST_HASH_RE.sub("", joined)
    joined = _COMMIT_HASH_RE.sub("", joined)
    joined = _PAREN_HASH_RE.sub("", joined)
    joined = _CODE_HASH_RE.sub("", joined)
    joined = _FULL_SHA_RE.sub("", joined)
    joined = re.sub(r"\s*\([\s,;:–—-]*\)", "", joined)
    joined = re.sub(r"\s*\bby\s+in\s+https?://\S+", "", joined, flags=re.I)
    joined = re.sub(r"\s+([,.;:!?])", r"\1", joined)
    joined = re.sub(r"\s{2,}", " ", joined).strip(" \t-–—:")
    if len(joined) > max_length:
        joined = joined[: max_length - 1].rstrip(" ,;:-") + "…"
    return joined


def extract_changelog(body: str | None) -> tuple[bool, str | None]:
    """Return (found, cleaned_text_or_None) from a PR body's Changelog section."""
    if not body:
        return False, None
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    match = _CHANGELOG_INLINE_RE.search(text)
    if match:
        collected = [match.group(1).strip()] if match.group(1).strip() else []
        rest = text[match.end():].splitlines()
        tail = rest[1:] if rest and rest[0] == "" else rest
    else:
        heading = _CHANGELOG_HEADING_RE.search(text)
        if not heading:
            return False, None
        collected, tail = [], text[heading.end():].splitlines()
    for line in tail:
        stripped = line.strip()
        if not stripped:
            if collected:
                break
            continue
        if _NEXT_SECTION_RE.match(line):
            break
        collected.append(stripped)
    raw = "\n".join(collected).strip()
    if not raw or raw.strip("`*_ ").casefold() in _SKIP_CHANGELOG:
        return True, None
    cleaned = sanitize_text(raw, max_length=RELEASE_LIMITS["item"])
    return (True, None) if not cleaned or cleaned.casefold() in _SKIP_CHANGELOG else (True, cleaned)


def _labels(raw: Iterable[Any]) -> set[str]:
    out = set()
    for item in raw or ():
        name = (item if isinstance(item, str) else item.get("name", "") if isinstance(item, dict) else "").strip().casefold()
        if name:
            out.add(name)
    return out


def _author(pr: dict[str, Any]) -> str:
    author = pr.get("author") or pr.get("user")
    return str(author.get("login", "") if isinstance(author, dict) else author or "").strip().casefold()


def map_kind(labels: set[str], title: str = "") -> str | None:
    for label, kind in LABEL_PRIORITY:
        if label in labels:
            return kind
    match = _CONVENTIONAL_RE.match(title.strip())
    if not match:
        return None
    word = match.group("type").casefold()
    return "security" if word in {"security", "privacy"} else "new" if word == "feat" else "fixed" if word in {"fix", "safety"} else "improved"


def fallback_item_text(title: str) -> str | None:
    stripped = title.strip()
    if not stripped or _INTERNAL_TITLE_RE.match(stripped):
        return None
    cleaned = sanitize_text(_CONVENTIONAL_RE.sub("", stripped), max_length=RELEASE_LIMITS["item"])
    if not cleaned:
        return None
    if cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned if cleaned[-1] in ".!?" else cleaned + "."


def item_from_pr(
    pr: dict[str, Any], *, strict_changelog: bool = False
) -> dict[str, str] | None:
    labels, author = _labels(pr.get("labels") or ()), _author(pr)
    if (labels & EXCLUDED_LABELS) or author in EXCLUDED_AUTHORS or author.endswith("[bot]"):
        return None
    title = str(pr.get("title") or "").strip()
    found, text = extract_changelog(pr.get("body"))
    if found:
        return {"kind": map_kind(labels, title) or "improved", "text": text} if text else None
    if strict_changelog:
        return None
    if _INTERNAL_TITLE_RE.match(title):
        return None
    kind, fallback = map_kind(labels, title), fallback_item_text(title)
    return {"kind": kind, "text": fallback} if kind and fallback else None


def validate_entry_dict(
    entry: dict[str, Any], *, allow_empty: bool = False
) -> dict[str, Any]:
    if _schemas is not None and not allow_empty:
        return _schemas.BundledReleaseNote.model_validate(entry).model_dump(mode="json")
    version = str(entry.get("version", ""))
    title = str(entry.get("title", "")).strip()
    summary = str(entry.get("summary", "")).strip()
    if (
        not is_valid_release_version(version)
        or not title
        or len(title) > RELEASE_LIMITS["title"]
        or len(summary) > RELEASE_LIMITS["summary"]
    ):
        raise ValueError(f"Invalid release header for {version!r}")
    items = [{"kind": raw.get("kind"), "text": str(raw.get("text", "")).strip()} for raw in (entry.get("items") or ())]
    if len(items) > RELEASE_LIMITS["items"] or any(i["kind"] not in RELEASE_ITEM_KINDS or not i["text"] or len(i["text"]) > RELEASE_LIMITS["item"] for i in items):
        raise ValueError(f"Invalid release items for {version!r}")
    if not allow_empty and not (items or summary):
        raise ValueError(f"Release {version!r} needs a summary or at least one item")
    stamp = str(entry.get("published_at", "")).strip()
    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return {"version": version, "title": title, "summary": summary, "published_at": stamp, "items": items}


def validate_bundle_data(data: dict[str, Any]) -> dict[str, Any]:
    if _schemas is not None:
        dumped = _schemas.ReleaseNotesBundle.model_validate(data).model_dump(mode="json")
    else:
        raw = data.get("releases")
        if not isinstance(raw, list):
            raise ValueError("Bundle must contain a 'releases' list")
        validated = [validate_entry_dict(item) for item in raw]
        if len({e["version"] for e in validated}) != len(validated):
            raise ValueError("Duplicate release version in bundle")
        dumped = {"releases": validated}
    for entry in dumped["releases"]:
        for field in (entry["title"], entry["summary"], *(i["text"] for i in entry["items"])):
            if _HANDLE_RE.search(field):
                raise ValueError(f"Release {entry['version']} contains a raw @handle: {field!r}")
    return dumped


def load_bundle(path: Path = DEFAULT_BUNDLE) -> dict[str, Any]:
    return validate_bundle_data(json.loads(path.read_text(encoding="utf-8")))


def entry_from_prs(
    version: str,
    prs: Iterable[dict[str, Any]],
    *,
    title: str | None = None,
    summary: str = "",
    published_at: str | None = None,
    strict_changelog: bool = False,
) -> dict[str, Any]:
    if not is_valid_release_version(version):
        raise ValueError(f"Invalid release version: {version!r}")
    items, seen = [], set()
    for pr in prs:
        item = item_from_pr(pr, strict_changelog=strict_changelog)
        if item and item["text"].casefold() not in seen:
            seen.add(item["text"].casefold())
            items.append(item)
    rank = {kind: idx for idx, kind in enumerate(RELEASE_ITEM_KINDS)}
    items = sorted(items, key=lambda i: rank[i["kind"]])[: RELEASE_LIMITS["items"]]
    default_summary = (
        "" if (items or strict_changelog) else "Maintenance and reliability updates."
    )
    clean_summary = (
        sanitize_text(summary, max_length=RELEASE_LIMITS["summary"]) or default_summary
    )
    clean_title = (
        sanitize_text(title or f"Version {version}", max_length=RELEASE_LIMITS["title"])
        or f"Version {version}"
    )
    return validate_entry_dict({
        "version": version,
        "title": clean_title,
        "summary": clean_summary,
        "published_at": published_at
        or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": items,
    }, allow_empty=strict_changelog)


def render_markdown(entry: dict[str, Any] | None, *, tag: str, image_ref: str = "", commit_sha: str = "") -> str:
    blocks = []
    provenance = ([f"**Image:** `{image_ref}`"] if image_ref else []) + ([f"**Commit:** `{commit_sha}`"] if commit_sha else [])
    if provenance:
        blocks.append("\n\n".join(provenance))
    if entry is None:
        return "\n\n".join(blocks + ["Maintenance and reliability updates."]) + "\n"
    summary = str(entry.get("summary") or "").strip()
    if summary:
        blocks.append(summary)
    items = list(entry.get("items") or ())
    grouped = [f"### {KIND_HEADINGS[k]}\n\n" + "\n".join(f"- {i['text']}" for i in items if i.get("kind") == k)
               for k in RELEASE_ITEM_KINDS if any(i.get("kind") == k for i in items)]
    if grouped:
        blocks.append("\n\n".join(grouped))
    elif not summary:
        blocks.append("Maintenance and reliability updates.")
    return "\n\n".join(blocks) + "\n"


def _previous_tag(ref: str, *, exclude_tag: str | None = None) -> str | None:
    tags = subprocess.check_output(
        ["git", "tag", "--list", "v*", "--sort=-version:refname"], cwd=ROOT, text=True
    ).splitlines()
    excluded = {ref, exclude_tag} - {None}
    for candidate in (
        t.strip() for t in tags if t.strip() and t.strip() not in excluded and "-" not in t
    ):
        if (
            subprocess.run(
                ["git", "merge-base", "--is-ancestor", candidate, ref],
                cwd=ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        ):
            return candidate
    return None


def fetch_merged_prs(
    ref: str, *, prev_tag: str | None = None, exclude_tag: str | None = None
) -> list[dict[str, Any]]:
    previous = prev_tag or _previous_tag(ref, exclude_tag=exclude_tag)
    rev_range = f"{previous}..{ref}" if previous else ref
    subjects = [s for s in subprocess.check_output(["git", "log", "--format=%s", rev_range], cwd=ROOT, text=True).splitlines() if s.strip()]
    repo, token = os.getenv("GH_REPO") or os.getenv("GITHUB_REPOSITORY") or "", os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or ""
    numbers = list(dict.fromkeys(int(m.group(1)) for s in subjects if (m := re.search(r"\(#(\d+)\)\s*$", s))))
    if repo and token and numbers:
        fetched = []
        for num in numbers:
            req = Request(f"https://api.github.com/repos/{quote(repo, safe='/')}/pulls/{num}",
                          headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "shiftez-release-notes"})
            try:
                with urlopen(req, timeout=15) as resp:
                    fetched.append(json.loads(resp.read().decode("utf-8")))
            except (HTTPError, URLError, TimeoutError, ValueError):
                pass
        if fetched:
            return fetched
    return [{"title": subject, "body": "", "labels": [], "author": ""} for subject in subjects]


def _format_bundle_json(bundle: dict[str, Any]) -> str:
    lines = ['{', '  "releases": [']
    for idx, entry in enumerate(bundle["releases"]):
        lines += ['    {', f'      "version": {json.dumps(entry["version"])},', f'      "title": {json.dumps(entry["title"])},',
                  f'      "summary": {json.dumps(entry["summary"])},', f'      "published_at": {json.dumps(entry["published_at"])},', '      "items": [']
        for j, item in enumerate(entry["items"]):
            comma = "," if j + 1 < len(entry["items"]) else ""
            lines.append(f'        {json.dumps(item, separators=(", ", ": "))}{comma}')
        lines.append('      ]')
        lines.append('    }' + ("," if idx + 1 < len(bundle["releases"]) else ""))
    return "\n".join(lines + ['  ]', '}']) + "\n"


def _cmd_validate_bundle(args: argparse.Namespace) -> int:
    versions = [entry["version"] for entry in load_bundle(args.bundle)["releases"]]
    expected = sorted(versions, key=version_order, reverse=True)
    if versions != expected:
        raise SystemExit(f"Release bundle versions must be sorted newest-first: {versions} != {expected}")
    print(f"Validated {len(versions)} bundled release note(s): {', '.join(versions)}")
    return 0


def _cmd_render_markdown(args: argparse.Namespace) -> int:
    version = args.tag.removeprefix("v").split("-", 1)[0]
    valid_version = is_valid_release_version(version)
    entry = None
    if not args.strict_changelog and args.bundle.exists() and valid_version:
        entry = next(
            (
                r
                for r in load_bundle(args.bundle)["releases"]
                if r["version"] == version
            ),
            None,
        )
    if entry is None:
        prs = (
            json.loads(args.prs_json.read_text(encoding="utf-8"))
            if args.prs_json
            else fetch_merged_prs(
                args.commit_sha or args.tag,
                prev_tag=args.prev_tag,
                exclude_tag=args.tag,
            )
            if args.fetch_prs
            else []
        )
        if valid_version and (prs or args.strict_changelog or args.json):
            entry = entry_from_prs(
                version, prs, title=args.title, summary=args.summary or "",
                published_at=args.published_at, strict_changelog=args.strict_changelog,
            )
    markdown = render_markdown(entry, tag=args.tag, image_ref=args.image_ref, commit_sha=args.commit_sha)
    if args.json:
        now_stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            **(entry if entry is not None else {
                "version": version,
                "title": args.title or f"Version {version}",
                "summary": args.summary or "",
                "published_at": args.published_at or now_stamp,
                "items": [],
            }),
            "tag": args.tag,
            "markdown": markdown,
        }
        rendered = json.dumps(payload, indent=2) + "\n"
    else:
        rendered = markdown
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


def _cmd_update_bundle(args: argparse.Namespace) -> int:
    if not args.prs_json and not args.fetch_prs:
        raise SystemExit("update-bundle requires --prs-json or --fetch-prs")
    prs = json.loads(args.prs_json.read_text(encoding="utf-8")) if args.prs_json else fetch_merged_prs(args.ref or f"v{args.version}", prev_tag=args.prev_tag)
    entry = entry_from_prs(
        args.version, prs, title=args.title, summary=args.summary or "",
        published_at=args.published_at, strict_changelog=args.strict_changelog,
    )
    existing = load_bundle(args.bundle)["releases"] if args.bundle.exists() else []
    merged = sorted([r for r in existing if r["version"] != args.version] + [entry], key=lambda r: version_order(r["version"]), reverse=True)
    args.bundle.write_text(_format_bundle_json(validate_bundle_data({"releases": merged})), encoding="utf-8")
    print(f"Updated {args.bundle} with version {args.version} ({len(entry['items'])} item(s))")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_val = sub.add_parser("validate-bundle", help="Validate packages/contracts/release_notes.json")
    p_val.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE)
    p_val.set_defaults(func=_cmd_validate_bundle)
    p_md = sub.add_parser(
        "render-markdown", help="Render GitHub Release markdown (or JSON) for a tag"
    )
    for flag, kw in (
        ("--tag", {"required": True}),
        ("--bundle", {"type": Path, "default": DEFAULT_BUNDLE}),
        ("--prs-json", {"type": Path}),
        ("--fetch-prs", {"action": "store_true"}),
        ("--prev-tag", {}),
        ("--strict-changelog", {"action": "store_true"}),
        ("--json", {"action": "store_true"}),
        ("--title", {}),
        ("--summary", {}),
        ("--published-at", {}),
        ("--image-ref", {"default": ""}),
        ("--commit-sha", {"default": ""}),
        ("--output", {"type": Path}),
    ):
        p_md.add_argument(flag, **kw)
    p_md.set_defaults(func=_cmd_render_markdown)
    p_upd = sub.add_parser("update-bundle", help="Generate or update one version in the release notes bundle")
    for flag, kw in (
        ("--version", {"required": True}),
        ("--bundle", {"type": Path, "default": DEFAULT_BUNDLE}),
        ("--prs-json", {"type": Path}),
        ("--fetch-prs", {"action": "store_true"}),
        ("--ref", {}),
        ("--prev-tag", {}),
        ("--strict-changelog", {"action": "store_true"}),
        ("--title", {}),
        ("--summary", {}),
        ("--published-at", {}),
    ):
        p_upd.add_argument(flag, **kw)
    p_upd.set_defaults(func=_cmd_update_bundle)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
