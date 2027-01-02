"""The review-gate check, run against a synthetic GitHub API, and its workflow, review-gate.yml."""
from email.message import Message
import http.client
import io
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from scripts import ci_http_retry, ci_review_gate

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.example.test"
HEAD = "abc1234" + "d" * 33
OLD = "f00dfee" + "e" * 33
GO = f"VERDICT: GO ({HEAD[:7]})"
CRITICAL, ROUTINE = "packages/domain/rota.py", "apps/web-v2/src/App.tsx"
FROZEN_V1 = "apps/web/src/week.ts"


PERMISSION = "/collaborators/synthetic-reviewer/permission"


def said(body, association="MEMBER", login="synthetic-reviewer", **fields):
    return {"user": {"login": login}, "author_association": association, "body": body, **fields}


class Answer(io.BytesIO):
    def __init__(self, data, link=None):
        super().__init__(json.dumps(data).encode())
        self.headers = Message()
        if link:
            self.headers["Link"] = link


@pytest.fixture
def gate(monkeypatch, tmp_path, capsys):
    """Run the check on a synthetic pull request; returns its exit code, output, step summary and requests."""
    summary = tmp_path / "summary.md"

    def run(files=(ROUTINE,), labels=("kind:ci",), comments=(), reviews=(), size=100, answer=None, permission=403,
            draft=False, title="Routine change", milestone="v0.1.8", body="Closes #1", issues=None, **environment):
        rows = {"/pulls/42/files": [file if isinstance(file, dict) else {"filename": file} for file in files],
                "/issues/42/comments": list(comments), "/pulls/42/reviews": list(reviews)}
        issue_map = {1: {"state": "open", "milestone": {"title": "v0.1.8"}}} if issues is None else issues
        requests = []

        def urlopen(request, timeout):
            assert timeout > 0 and request.get_header("Authorization") == "Bearer synthetic"
            address = urlsplit(request.full_url)
            path, query = address.path.removeprefix("/repos/example/synthetic"), parse_qs(address.query)
            requests.append(path)
            replaced = answer(path) if answer else None
            if path == "/pulls/42":
                default_milestone = {"title": milestone} if isinstance(milestone, str) else milestone
                metadata = json.load(replaced) if replaced else {
                    "user": {"login": "synthetic-author"}, "body": body, "title": title, "draft": draft,
                    "milestone": default_milestone, "labels": [{"name": name} for name in labels]}
                return Answer({"head": {"sha": HEAD}, "changed_files": len(files), "draft": draft, "title": title,
                               "milestone": default_milestone, **metadata})
            if replaced:
                return replaced
            if path.startswith("/issues/") and path.count("/") == 2:
                issue_id = int(path.removeprefix("/issues/"))
                if issue_id in issue_map:
                    return Answer(issue_map[issue_id])
                return Answer({"state": "open", "milestone": None})
            if path.startswith("/collaborators/"):
                if isinstance(permission, int):
                    raise HTTPError(API, permission, "Refused", Message(), None)
                return Answer(permission)
            assert query["per_page"] == ["100"]
            page = int(query.get("page", ["1"])[0])
            base = f"{API}{address.path}?per_page=100&page="
            link = f'<{base}1>; rel="first", <{base}{page + 1}>; rel="next"' if len(rows[path]) > page * size else (
                f'<{base}1>; rel="first"')
            return Answer(rows[path][(page - 1) * size:page * size], link)

        monkeypatch.setattr(ci_review_gate, "urlopen", urlopen)
        monkeypatch.setattr(ci_http_retry, "SLEEP", lambda _: None)
        for name, value in {"PR_NUMBER": "42", "HEAD_SHA": HEAD, "REPO": "example/synthetic", "GH_TOKEN": "synthetic",
                            "CI_REVIEW_APPROVERS": "", "GITHUB_API_URL": API, "GITHUB_STEP_SUMMARY": str(summary), **environment}.items():
            monkeypatch.setenv(name, value)
        summary.write_text("", encoding="utf-8")
        code = ci_review_gate.main()
        captured = capsys.readouterr()
        assert not captured.err
        return code, captured.out, summary.read_text(encoding="utf-8"), requests

    return run


def test_every_critical_path_exists():
    for path in ci_review_gate.CRITICAL_PATHS:
        assert (ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path


def test_every_frozen_path_rule_target_exists():
    for rule in ci_review_gate.FROZEN_PATH_RULES:
        for path in (rule.prefix, *rule.exempt_paths, rule.replacement):
            assert (ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path


def test_a_routine_pull_request_passes_without_reading_any_review(gate):
    code, output, summary, requests = gate(files=[ROUTINE, "README.md", "tests/test_about.py", "docs/infra/notes.md"])
    assert code == 0
    assert "Routine PR — no critical review required" in output and "Routine PR" in summary
    assert requests == ["/pulls/42/files", "/pulls/42", "/issues/1"]
    code, _, _, no_issue_requests = gate(files=[ROUTINE], body="No issue: routine docs tweak")
    assert code == 0 and no_issue_requests == ["/pulls/42/files", "/pulls/42"]


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml", "migrations/versions/0001_synthetic.py", CRITICAL, "packages/contracts/tenancy.py",
    "packages/contracts/schemas.py", "infra/compose.yml", "scripts/ci_review_gate.py", "scripts/deploy_digest.sh",
    "scripts/ci_http_retry.py",
    "scripts/ci_pr_python.py",
    "scripts/ci_retry.py",
    "scripts/ci_static.py",
    "apps/api/auth.py", "apps/api/db.py", "apps/api/services/access.py", "apps/api/services/feature_flags.py"])
def test_a_critical_path_waits_for_a_verdict(gate, path):
    code, output, summary, _ = gate(files=[ROUTINE, path])
    assert code == 1
    expected = "Waiting for independent cross-provider review: post VERDICT: GO (abc1234) on a line of its own"
    for text in (output, summary):
        assert expected in text and f"`{path}`" in text and ROUTINE not in text


def test_only_the_named_file_is_critical_not_one_that_starts_like_it(gate):
    assert gate(files=["apps/api/auth.py.md", "packages/contracts/schemas_notes.md", "infrastructure.md"])[0] == 0


def test_moving_a_file_off_a_critical_path_is_critical(gate):
    code, output, *_ = gate(files=[{"filename": "docs/old.py", "previous_filename": CRITICAL}])
    assert code == 1 and f"`{CRITICAL}`" in output


@pytest.mark.parametrize("lost_page", [False, True])
def test_a_critical_file_on_the_last_page_never_looks_routine(gate, lost_page):
    files = [f"docs/file-{number}.md" for number in range(299)] + [CRITICAL]

    def answer(path):
        if lost_page and path.endswith("/files"):
            return Answer([{"filename": name} for name in files[:100]])

    code, output, _, requests = gate(files=files, answer=answer)
    assert code == 1
    assert requests.count("/pulls/42/files") == (1 if lost_page else 3)
    assert ("expected number of changed files" if lost_page else CRITICAL) in output


@pytest.mark.parametrize("fault", [{"changed_files": 0}, {"changed_files": True}, {"changed_files": None},
                                    {"head": {"sha": OLD}}, {"head": None}])
def test_an_unverified_file_count_or_head_cannot_pass_review(gate, fault):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"body": "Refs #1", "labels": [{"name": "kind:ci"}], **fault})

    code, output, *_ = gate(answer=answer)
    assert code == 1 and "review-gate could not check" in output


def test_a_change_longer_than_github_lists_is_critical(gate):
    code, output, *_ = gate(files=[ROUTINE] * 3000)
    assert code == 1 and "3000 or more changed files" in output


def test_a_label_makes_a_routine_pull_request_wait_for_the_same_verdict(gate):
    code, output, *_ = gate(labels=["kind:ci", "needs-review"])
    assert code == 1 and "label `needs-review`" in output
    assert gate(labels=["kind:ci", "needs-review"], comments=[said(f"VERDICT: GO ({OLD[:7]})")])[0] == 1
    assert gate(labels=["kind:ci", "needs-review"], comments=[said(GO)])[0] == 0
    assert gate(labels=["kind:ci"])[0] == 0


TEMPLATE = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("body", [
    "Closes #123", "Fixes #1", "Resolves #2", "Refs #3", "No issue: trivial doc tweak",
    "Closes #1", "Fixes #2", "Resolves #3", "Refs #4", "No issue: docs cleanup", "closes #1", "REFS #4",
    "NO ISSUE: docs", "## What\r\n\r\nText.\r\n\r\nCloses #12\r\n", "<!-- hint -->\nRefs #4, refs #5",
    TEMPLATE.replace("Closes #N", "Closes #12"),
])
def test_routine_pull_request_accepts_issue_reference_or_opt_out(gate, body):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": "synthetic-author"}, "body": body, "labels": [{"name": "kind:docs"}]})
    assert gate(answer=answer)[0] == 0


@pytest.mark.parametrize("body", [
    "", "  \r\n\t ", "No issue:", "No issue:   ", "No issue:\r\n\r\nSomething else", "No issue: <reason>", "#12", "Closes #N",
    "Closes 12", "It discloses #12", "<!-- Closes #1 -->", "<!-- No issue: hidden", "Adds a button.",
    "$(touch pwned) `touch pwned` \"; touch pwned; '", TEMPLATE, "<!-- Closes #123 -->",
    "No issue:\n\n## What", "No issue:   \nnext", "Closes #0", "Closes\n#123", None,
    "<!-- hint\nRefs #12", "No issue:  <REASON>", "Closes #12abc", "Refs #01", "Refs #1٢",
])
def test_routine_pull_request_rejects_faulty_issue_metadata(gate, body, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": "synthetic-author"}, "body": body, "labels": [{"name": "kind:docs"}]})
    code, output, *_ = gate(answer=answer)
    assert code == 1 and output.count("PR body must include") == 1
    assert output.count("::error") == 1 and list(tmp_path.iterdir()) == [tmp_path / "summary.md"]


@pytest.mark.parametrize("labels", [[], ["kind:"], [{"name": "kind:   "}]])
def test_routine_pull_request_requires_non_empty_kind_label(gate, labels):
    answer = None if all(isinstance(label, str) for label in labels) else lambda path: Answer(
        {"user": {"login": "synthetic-author"}, "body": "Closes #1", "labels": labels}) if path == "/pulls/42" else None
    code, output, *_ = gate(labels=labels if answer is None else ("kind:docs",), answer=answer)
    assert code == 1 and "PR labels must include" in output


@pytest.mark.parametrize("labels", [["kind:bug"], [{"name": None}]])
def test_malformed_labels_fail_closed(gate, labels):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": "synthetic-author"}, "body": "Closes #1", "labels": labels})
    code, output, *_ = gate(answer=answer)
    assert code == 1 and "malformed pull request labels" in output


def test_user_none_is_not_exempt_from_metadata(gate):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": None, "body": None, "labels": []})
    code, output, *_ = gate(answer=answer)
    assert code == 1 and "PR metadata is incomplete" in output


@pytest.mark.parametrize("login", ["synthetic-author", "dependabot", "dependabot[bot]-fake", "other[bot]"])
def test_bot_like_branch_and_title_do_not_exempt_a_non_bot(gate, login):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": login}, "body": "", "title": 'Revert "dependabot/thing"',
                           "head": {"ref": "dependabot/thing", "sha": HEAD}, "labels": []})
    code, output, *_ = gate(answer=answer)
    assert code == 1 and "PR metadata is incomplete" in output


def test_missing_metadata_requirements_are_reported_together(gate):
    code, output, *_ = gate(labels=[], answer=lambda path: Answer({"user": {"login": "synthetic-author"}, "body": "No issue:", "labels": []}) if path == "/pulls/42" else None)
    assert code == 1 and "PR body must include" in output and "PR labels must include" in output


@pytest.mark.parametrize("login", ["dependabot[bot]", "renovate[bot]", "github-actions[bot]"])
def test_automated_bot_authors_are_exempt_from_metadata(gate, login):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": login}, "body": "", "labels": []})
    assert gate(answer=answer)[0] == 0
    assert gate(files=[CRITICAL], answer=answer, comments=[said(GO)])[0] == 0


def test_mixed_case_bot_author_is_exempt_from_metadata(gate):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": "Dependabot[bot]"}, "body": "", "labels": []})
    assert gate(answer=answer)[0] == 0


def test_critical_bot_pull_request_still_requires_a_verdict(gate):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": "Dependabot[bot]"}, "body": "", "labels": []})
    code, output, *_ = gate(files=[CRITICAL], answer=answer)
    assert code == 1 and "Waiting for independent" in output


def test_critical_pull_request_with_verdict_still_requires_metadata(gate):
    code, output, *_ = gate(files=[CRITICAL], labels=[], answer=lambda path: Answer({"user": {"login": "synthetic-author"}, "body": "", "labels": []}) if path == "/pulls/42" else None, comments=[said(GO)])
    assert code == 1 and "PR metadata is incomplete" in output and "Critical review passed" in output


def test_critical_pull_request_reports_missing_verdict_and_metadata(gate):
    code, output, *_ = gate(files=[CRITICAL], labels=[], answer=lambda path: Answer({"user": {"login": "synthetic-author"}, "body": "", "labels": []}) if path == "/pulls/42" else None)
    assert code == 1 and "PR metadata is incomplete" in output and "Waiting for independent" in output


@pytest.mark.parametrize("milestone", [None, {"title": ""}, {"title": "   "}])
def test_ready_pull_request_requires_milestone(gate, milestone):
    code, output, _, requests = gate(draft=False, milestone=milestone)
    assert code == 1
    assert "PR metadata is incomplete" in output
    assert 'gh pr edit 42 --milestone "<milestone>"' in output
    assert "/issues/1" not in requests


def test_draft_pull_request_is_exempt_from_milestone_requirement(gate):
    code, output, _, requests = gate(draft=True, milestone=None)
    assert code == 0 and "Routine PR" in output
    assert requests == ["/pulls/42/files", "/pulls/42"]


@pytest.mark.parametrize("login", ["dependabot[bot]", "renovate[bot]", "github-actions[bot]"])
def test_bot_pull_request_is_exempt_from_milestone_and_frozen_paths(gate, login):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": login}, "body": "", "labels": [], "draft": False, "milestone": None})

    code, output, *_ = gate(files=[FROZEN_V1], answer=answer)
    assert code == 0 and "Routine PR" in output


@pytest.mark.parametrize("verb", ["Closes", "Fixes", "Resolves", "Refs"])
def test_ready_pull_request_milestone_matching_linked_issue_passes(gate, verb):
    code, _, _, requests = gate(
        body=f"{verb} #12",
        milestone="v0.1.8",
        issues={12: {"state": "open", "milestone": {"title": "v0.1.8"}}},
    )
    assert code == 0 and "/issues/12" in requests


@pytest.mark.parametrize("verb", ["Closes", "Fixes", "Resolves", "Refs"])
def test_ready_pull_request_milestone_mismatching_linked_issue_fails(gate, verb):
    code, output, *_ = gate(
        body=f"{verb} #12",
        milestone="v0.2.0",
        issues={12: {"state": "open", "milestone": {"title": "v0.1.8"}}},
    )
    assert code == 1
    assert "PR milestone `v0.2.0` does not match linked issue #12 milestone `v0.1.8`" in output
    assert 'gh pr edit 42 --milestone "v0.1.8"' in output


@pytest.mark.parametrize("closing_verb", ["Closes", "Fixes", "Resolves"])
def test_ready_pull_request_prefers_closing_issue_over_refs(gate, closing_verb):
    code, output, _, requests = gate(
        body=f"<!-- Closes #99 -->\nRefs #12\n{closing_verb} #88",
        milestone="v0.2.0",
        issues={
            12: {"state": "open", "milestone": {"title": "v0.2.0"}},
            88: {"state": "open", "milestone": {"title": "v0.1.8"}},
            99: {"state": "open", "milestone": {"title": "v0.9.9"}},
        },
    )
    assert code == 1 and "#88" in output and requests == ["/pulls/42/files", "/pulls/42", "/issues/88"]


def test_ready_pull_request_checks_first_non_commented_refs_when_no_closing_issue(gate):
    code, output, _, requests = gate(
        body="<!-- Closes #99 -->\nRefs #12\nRefs #88",
        milestone="v0.2.0",
        issues={
            12: {"state": "open", "milestone": {"title": "v0.1.8"}},
            88: {"state": "open", "milestone": {"title": "v0.2.0"}},
            99: {"state": "open", "milestone": {"title": "v0.9.9"}},
        },
    )
    assert code == 1 and "#12" in output and requests == ["/pulls/42/files", "/pulls/42", "/issues/12"]


@pytest.mark.parametrize("linked", [
    {"state": "open", "pull_request": {}, "milestone": {"title": "v0.1.8"}},
    {"state": "open", "pull_request": {"url": f"{API}/pulls/12"}, "milestone": {"title": "v0.1.8"}},
    {"state": "closed", "milestone": {"title": "v0.1.8"}},
    {"state": "open", "milestone": None},
    ["not-a-dict"],
])
def test_linked_non_open_or_non_issue_or_unmilestoned_item_is_ignored(gate, linked):
    code, output, *_ = gate(body="Refs #12", milestone="v0.2.0", issues={12: linked})
    assert code == 0 and "Routine PR" in output


@pytest.mark.parametrize("failure", [404, 403, 429, "http_exception", "network", "json"])
def test_linked_issue_lookup_failure_is_ignored_gracefully(gate, failure):
    def answer(path):
        if path != "/issues/12":
            return None
        if isinstance(failure, int):
            raise HTTPError(API, failure, "Failed", Message(), None)
        if failure == "http_exception":
            raise http.client.BadStatusLine("malformed status line")
        if failure == "network":
            raise OSError("timeout")
        raw = io.BytesIO(b"not-json")
        raw.headers = Message()
        return raw

    code, output, *_ = gate(body="Closes #12", milestone="v0.2.0", answer=answer)
    assert code == 0 and "Routine PR" in output


def test_self_referencing_issue_number_skips_issue_lookup(gate):
    code, _, _, requests = gate(body="Refs #42", milestone="v0.1.8")
    assert code == 0 and requests == ["/pulls/42/files", "/pulls/42"]


@pytest.mark.parametrize("fault", [
    {"draft": None}, {"draft": "false"}, {"title": 123}, {"milestone": "v0.1.8"}, {"milestone": {"title": None}},
])
def test_malformed_draft_title_or_milestone_fails_closed(gate, fault):
    def answer(path):
        if path == "/pulls/42":
            return Answer({"user": {"login": "synthetic-author"}, "body": "Closes #1",
                           "labels": [{"name": "kind:ci"}], **fault})

    code, output, *_ = gate(answer=answer)
    assert code == 1 and "review-gate could not check" in output


@pytest.mark.parametrize("label", ["kind:feat", "kind:perf", "kind:ci"])
@pytest.mark.parametrize("draft", [False, True])
def test_frozen_legacy_v1_blocks_non_exempt_edits_on_draft_and_ready(gate, label, draft):
    code, output, summary, _ = gate(
        files=[{"filename": FROZEN_V1, "status": "modified"}],
        labels=(label,),
        draft=draft,
        milestone=None if draft else "v0.1.8",
    )
    assert code == 1
    for text in (output, summary):
        assert "Legacy `apps/web/src/` is frozen" in text
        assert "`apps/web-v2/`" in text
        assert f"`{FROZEN_V1}`" in text
        assert "bug/safety/privacy/security fixes" in text
        assert "`kind:bug`" in text and "`kind:privacy`" in text and "`kind:safety`" in text and "`kind:security`" in text


@pytest.mark.parametrize("labels", [
    ("kind:bug",),
    ("kind:privacy",),
    ("kind:safety",),
    ("kind:security",),
    ("kind:feat", "v1-exception"),
    ("kind:feat", "V1-EXCEPTION"),
])
def test_frozen_legacy_v1_allows_permitted_labels(gate, labels):
    code, output, *_ = gate(files=[{"filename": FROZEN_V1, "status": "modified"}], labels=labels)
    assert code == 0 and "Routine PR" in output


@pytest.mark.parametrize("title", ['Revert "Fix week view"', "revert legacy change", "  Revert something"])
def test_frozen_legacy_v1_allows_revert_pull_requests(gate, title):
    code, output, *_ = gate(files=[{"filename": FROZEN_V1, "status": "modified"}], labels=("kind:feat",), title=title)
    assert code == 0 and "Routine PR" in output


@pytest.mark.parametrize("title", ["Reverted week change", "Revert", "Fix revert bug"])
def test_frozen_legacy_v1_rejects_non_revert_titles(gate, title):
    code, output, *_ = gate(files=[{"filename": FROZEN_V1, "status": "modified"}], labels=("kind:feat",), title=title)
    assert code == 1 and "Legacy `apps/web/src/` is frozen" in output


def test_frozen_legacy_v1_allows_deletions_and_migrations_out_of_v1(gate):
    files = [
        {"filename": FROZEN_V1, "status": "removed"},
        {"filename": "apps/web-v2/src/week.tsx", "previous_filename": "apps/web/src/old_week.ts", "status": "renamed"},
    ]
    code, output, *_ = gate(files=files, labels=("kind:feat",))
    assert code == 0 and "Routine PR" in output


def test_frozen_legacy_v1_blocks_renaming_into_or_within_v1(gate):
    files = [{"filename": "apps/web/src/renamed.ts", "previous_filename": FROZEN_V1, "status": "renamed"}]
    code, output, *_ = gate(files=files, labels=("kind:feat",))
    assert code == 1 and "`apps/web/src/renamed.ts`" in output


@pytest.mark.parametrize("exempt_file", ["apps/web/src/generated.ts", "apps/web/src/generated_tables.ts"])
def test_frozen_legacy_v1_exempts_generated_contract_files(gate, exempt_file):
    code, output, *_ = gate(files=[{"filename": exempt_file, "status": "modified"}], labels=("kind:feat",))
    assert code == 0 and "Routine PR" in output


def test_frozen_legacy_v1_reports_only_non_exempt_files_and_truncates_long_lists(gate):
    files = [{"filename": "apps/web/src/generated.ts", "status": "modified"}] + [
        {"filename": f"apps/web/src/f{i}.ts", "status": "modified"} for i in range(6)
    ]
    code, output, *_ = gate(files=files, labels=("kind:feat",))
    assert code == 1
    assert "generated.ts" not in output
    assert "(+1 more)" in output


def test_critical_pull_request_with_verdict_still_enforces_freeze_and_milestone(gate):
    code, output, *_ = gate(
        files=[CRITICAL, {"filename": FROZEN_V1, "status": "modified"}],
        labels=("kind:feat",),
        milestone=None,
        comments=[said(GO)],
    )
    assert code == 1
    assert "Ready PR must set a milestone" in output
    assert "Legacy `apps/web/src/` is frozen" in output
    assert "Critical review passed" in output


@pytest.mark.parametrize("where", ["comments", "reviews"])
@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
@pytest.mark.parametrize("body", [
    GO, f"VERDICT: GO ({HEAD})", f"VERDICT: GO {HEAD}", f"VERDICT: GO ({HEAD[:12].upper()})", f"**{GO}**", f"`{GO}`",
    f"No findings.\r\n\r\n{GO}\r\n\r\nChecked the workflow.", f"VERDICT: GO ({OLD})\n{GO}"])
def test_a_maintainers_standalone_verdict_on_the_head_passes(gate, where, association, body):
    code, output, summary, _ = gate(files=[CRITICAL], **{where: [said("Looks fine."), said(body, association)]})
    assert code == 0, output
    assert "synthetic-reviewer approved abc1234" in output and "Critical review passed" in summary


@pytest.mark.parametrize("where", ["comments", "reviews"])
@pytest.mark.parametrize("body", [
    None, "", f"VERDICT: NO_GO ({HEAD[:7]})", f"VERDICT: NO-GO ({HEAD[:7]})", f"VERDICT: NO GO ({HEAD[:7]})",
    f'Please post "{GO}" when done.', f"post {GO}", f"{GO} once the tests pass", f"> {GO}", f"- {GO}",
    "VERDICT: GO", "VERDICT: GO (abc123)", f"VERDICT: GO ({HEAD}0)", "VERDICT: GO (<sha>)", f"GO ({HEAD[:7]})"])
def test_anything_but_a_standalone_go_never_counts(gate, where, body):
    assert gate(files=[CRITICAL], **{where: [said(body)]})[0] == 1


@pytest.mark.parametrize("where", ["comments", "reviews"])
@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", None])
def test_a_verdict_from_anyone_else_never_counts_and_says_why(gate, where, association):
    code, output, *_ = gate(files=[CRITICAL], **{where: [said(GO, association)]})
    assert code == 1 and f"author association {association} is not one of" in output


@pytest.mark.parametrize("where", ["comments", "reviews"])
@pytest.mark.parametrize("permission", ["admin", "maintain", "write"])
def test_a_private_member_who_can_write_counts(gate, where, permission):
    code, output, _, requests = gate(files=[CRITICAL], permission={"permission": permission},
                                     **{where: [said(GO, "CONTRIBUTOR")]})
    assert code == 0 and "synthetic-reviewer approved abc1234" in output and requests.count(PERMISSION) == 1


@pytest.mark.parametrize("permission,reason", [
    ({"permission": "read"}, "read"), ({"permission": "none"}, "none"), ({"permission": None}, "None"),
    (403, "unknown (HTTP 403)"), (404, "unknown (HTTP 404)"), (500, "unknown (HTTP 500)"),
    ({"message": "odd"}, "unknown (KeyError)"), (["odd"], "unknown (TypeError)")])
def test_an_author_without_a_confirmed_write_permission_never_counts(gate, permission, reason):
    comments = [said(GO, "CONTRIBUTOR"), said(GO, "CONTRIBUTOR", "Synthetic-Reviewer")]
    code, output, _, requests = gate(files=[CRITICAL], permission=permission, comments=comments)
    assert code == 1 and f"their repository permission is {reason}" in output
    expected_permission_calls = ci_http_retry.DEFAULT_MAX_ATTEMPTS if permission == 500 else 1
    assert requests.count(PERMISSION) == expected_permission_calls  # Asked once for each author (retried only on 5xx)
    assert gate(files=[CRITICAL], permission=permission, comments=[*comments, said(GO)])[0] == 0


def test_a_failed_permission_request_refuses_the_author_without_a_crash(gate):
    def answer(path):
        if path == PERMISSION:
            raise TimeoutError

    code, output, *_ = gate(files=[CRITICAL], comments=[said(GO, "CONTRIBUTOR")], answer=answer)
    assert code == 1 and "unknown (TimeoutError)" in output and "Waiting for" in output


def test_the_login_is_escaped_in_the_permission_request(gate):
    *_, requests = gate(files=[CRITICAL], comments=[said(GO, "NONE", "odd/../name[bot]")])
    assert requests[-1] == "/collaborators/odd%2F..%2Fname%5Bbot%5D/permission"


@pytest.mark.parametrize("where", ["comments", "reviews"])
@pytest.mark.parametrize("approvers", [
    "synthetic-reviewer", "Synthetic-REVIEWER", "someone,synthetic-reviewer", "someone synthetic-reviewer",
    " someone ,\n synthetic-reviewer, "])
def test_a_listed_private_member_counts_without_a_permission_request(gate, where, approvers):
    code, _, _, requests = gate(files=[CRITICAL], CI_REVIEW_APPROVERS=approvers, **{where: [said(GO, "CONTRIBUTOR")]})
    assert code == 0 and PERMISSION not in requests


@pytest.mark.parametrize("approvers", ["", " , ", "someone", "synthetic", "synthetic-reviewer-2", "*", "@synthetic-reviewer"])
def test_an_unlisted_author_never_counts(gate, approvers):
    code, output, *_ = gate(files=[CRITICAL], CI_REVIEW_APPROVERS=approvers, comments=[said(GO, "CONTRIBUTOR")])
    assert code == 1 and "CI_REVIEW_APPROVERS does not list them" in output


def test_a_deleted_author_never_counts(gate):
    entry = {**said(GO, "NONE"), "user": None}
    code, _, _, requests = gate(files=[CRITICAL], CI_REVIEW_APPROVERS=",", permission={"permission": "admin"}, comments=[entry])
    assert code == 1 and not [path for path in requests if "collaborators" in path]


@pytest.mark.parametrize("fallback", [{"CI_REVIEW_APPROVERS": "synthetic-reviewer"}, {"permission": {"permission": "admin"}}])
@pytest.mark.parametrize("review", [
    {"body": f"VERDICT: GO ({OLD[:7]})"}, {"body": f"VERDICT: NO_GO ({HEAD[:7]})"}, {"body": f"post {GO}"},
    {"body": "VERDICT: GO (abc123)"}, {"body": GO, "state": "DISMISSED"}])
def test_a_private_member_must_meet_every_other_rule(gate, fallback, review):
    code, _, _, requests = gate(files=[CRITICAL], reviews=[said(association="CONTRIBUTOR", **review)], **fallback)
    assert code == 1 and PERMISSION not in requests


def test_a_verdict_is_stale_after_a_new_push(gate):
    code, output, *_ = gate(files=[CRITICAL], comments=[said(f"VERDICT: GO ({OLD[:7]})")])
    assert code == 1 and "f00dfee by synthetic-reviewer: the head commit is now abc1234" in output


def test_a_dismissed_review_never_counts(gate):
    assert gate(files=[CRITICAL], reviews=[said(GO, state="DISMISSED")])[0] == 1
    assert gate(files=[CRITICAL], reviews=[said(GO, state="COMMENTED")])[0] == 0


@pytest.mark.parametrize("where", ["comments", "reviews"])
def test_every_page_is_read(gate, where):
    code, _, _, requests = gate(files=[ROUTINE] * 4 + [CRITICAL], size=2, **{where: [said("Noted.")] * 4 + [said(GO)]})
    assert code == 0
    assert requests.count("/pulls/42/files") == 3
    assert requests.count(f"/{'issues' if where == 'comments' else 'pulls'}/42/{where}") == 3
    assert gate(files=[ROUTINE] * 4 + [CRITICAL], size=2)[0] == 1


@pytest.mark.parametrize("name", ["PR_NUMBER", "HEAD_SHA", "REPO", "GH_TOKEN"])
def test_a_missing_input_fails_before_any_request(gate, name):
    code, output, _, requests = gate(**{name: ""})
    assert code == 1 and name in output and not requests


@pytest.mark.parametrize("name,value", [("PR_NUMBER", "42/../7"), ("HEAD_SHA", "abc1234"), ("REPO", "example")])
def test_a_malformed_input_fails_before_any_request(gate, name, value):
    code, output, _, requests = gate(**{name: value})
    assert code == 1 and f"{name} is malformed" in output and not requests


@pytest.mark.parametrize("path", ["/pulls/42/files", "/pulls/42", "/issues/42/comments", "/pulls/42/reviews"])
@pytest.mark.parametrize("failure", ["http", "message", "network"])
def test_an_unreadable_answer_fails_closed(gate, path, failure):
    def answer(requested):
        if requested != path:
            return None
        if failure == "http":
            raise HTTPError(API, 403, "Forbidden", Message(), None)
        if failure == "network":
            raise OSError("no route")
        return Answer({"message": "Not Found"})

    code, output, summary, _ = gate(files=[CRITICAL], comments=[said(GO)], reviews=[said(GO)], answer=answer)
    assert code == 1 and "review-gate could not check this pull request" in output and "could not check" in summary


@pytest.mark.parametrize("address", ["https://elsewhere.example.test/page", "http://api.example.test/page"])
def test_the_token_never_follows_a_next_page_to_another_host(gate, address):
    link = f'<{address}>; rel="next"'
    code, output, _, requests = gate(answer=lambda path: Answer([], link) if path.endswith("/files") else None)
    assert code == 1 and "another host" in output and requests == ["/pulls/42/files"]


def test_an_endless_list_fails_closed(gate):
    link = f'<{API}/repos/example/synthetic/pulls/42/files?per_page=100>; rel="next"'
    code, output, _, requests = gate(answer=lambda path: Answer([], link) if path.endswith("/files") else None)
    assert code == 1 and "more than 100 pages" in output and len(requests) == ci_review_gate.MAX_PAGES


def test_a_file_name_cannot_start_a_workflow_command(gate):
    _, output, *_ = gate(files=["infra/x\n::warning::forged"])
    assert "infra/x ::warning::forged" in output
    assert [line for line in output.splitlines() if line.startswith("::")] == [
        "::error title=review-gate::Waiting for independent cross-provider review: "
        "post VERDICT: GO (abc1234) on a line of its own"]


RUN = {"id": 900, "workflow_id": 7, "path": ".github/workflows/review-gate.yml", "status": "completed",
       "conclusion": "failure", "created_at": "2026-12-23T10:00:00Z"}
RUNS = "/actions/runs"
RERUN = ("POST", "/actions/runs/900/rerun")


@pytest.fixture
def comment(monkeypatch, capsys):
    """Run --rerun-from-comment on a synthetic comment; returns its exit code, output and (method, path) requests."""
    def run(body=GO, association="MEMBER", *, runs=(RUN,), size=100, state="open", head=HEAD, permission=403,
            status=201, answered_by=API, answer=None, **environment):
        requests = []

        def urlopen(request, timeout):
            assert timeout > 0 and request.get_header("Authorization") == "Bearer synthetic"
            assert request.get_header("Accept") == "application/vnd.github+json"
            assert request.get_header("X-github-api-version") == "2022-11-28"
            address = urlsplit(request.full_url)
            assert f"{address.scheme}://{address.netloc}" == API
            path, method = address.path.removeprefix("/repos/example/synthetic"), request.get_method()
            requests.append((method, path))
            if answer:
                answer(path)
            if method == "POST":
                assert request.data == b"{}"
                if status >= 400:
                    raise HTTPError(API, status, "Refused", Message(), None)
                reply = Answer({})
                reply.status, reply.url = status, f"{answered_by}{address.path}"
                return reply
            if path == "/pulls/42":
                return Answer({"state": state, "head": {"sha": head}})
            if path == PERMISSION:
                if isinstance(permission, int):
                    raise HTTPError(API, permission, "Refused", Message(), None)
                return Answer({"permission": permission})
            assert path == RUNS
            query = parse_qs(address.query)
            page = int(query.pop("page", ["1"])[0])
            assert query == {"event": ["pull_request"], "head_sha": [head], "per_page": ["100"]}
            following = (f'<{API}{address.path}?event=pull_request&head_sha={head}&per_page=100&page={page + 1}>; '
                         'rel="next"')
            return Answer({"total_count": len(runs), "workflow_runs": list(runs)[(page - 1) * size:page * size]},
                          following if len(runs) > page * size else None)

        monkeypatch.setattr(ci_review_gate, "urlopen", urlopen)
        monkeypatch.setattr(ci_http_retry, "SLEEP", lambda _: None)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        for name, value in {"PR_NUMBER": "42", "COMMENT_BODY": body, "COMMENT_AUTHOR": "synthetic-reviewer",
                            "COMMENT_ASSOCIATION": association, "REPO": "example/synthetic", "GH_TOKEN": "synthetic",
                            "CI_REVIEW_APPROVERS": "", "WORKFLOW_FILE": "review-gate.yml", "GITHUB_API_URL": API,
                            **environment}.items():
            monkeypatch.setenv(name, value)
        code = ci_review_gate.main(["--rerun-from-comment"])
        return code, capsys.readouterr().out, requests

    return run


@pytest.mark.parametrize("body", [GO, f"**{GO}**", f"No findings.\r\n\r\n{GO}\r\n", f"VERDICT: GO ({OLD})\n{GO}",
                                  f"VERDICT: GO ({HEAD.upper()})"])
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
@pytest.mark.parametrize("status", [201, 202, 204])
def test_a_maintainers_verdict_comment_reruns_the_check(comment, body, conclusion, status):
    code, output, requests = comment(body, runs=[{**RUN, "conclusion": conclusion}], status=status)
    assert code == 0 and "Re-running review-gate for abc1234: run 900" in output
    assert requests == [("GET", "/pulls/42"), ("GET", RUNS), RERUN]


@pytest.mark.parametrize("fallback", [{"permission": "admin"}, {"permission": "maintain"}, {"permission": "write"},
                                      {"CI_REVIEW_APPROVERS": "someone, Synthetic-Reviewer"}])
def test_a_private_members_verdict_comment_reruns_the_check(comment, fallback):
    code, _, requests = comment(association="CONTRIBUTOR", **fallback)
    assert code == 0 and requests[-1] == RERUN


def test_only_the_newest_run_counts(comment):
    older = {**RUN, "id": 800, "created_at": "2026-12-23T09:00:00Z"}
    assert comment(runs=[older, RUN])[2][-1] == RERUN
    assert comment(runs=[{**older, "conclusion": "success"}, RUN])[2][-1] == RERUN
    code, output, requests = comment(runs=[older, {**RUN, "conclusion": "success"}])
    assert code == 0 and "run 900 has already passed" in output and RERUN not in requests


@pytest.mark.parametrize("path", [".github/workflows/review-gate.yml", ".github/workflows/review-gate.yml@refs/heads/main"])
def test_a_run_that_a_ruleset_requires_is_found_by_its_file(comment, path):
    # Such a run has a workflow ID of its own, which the list of the file's ordinary runs leaves out.
    code, output, requests = comment(runs=[{**RUN, "workflow_id": 8, "path": path}])
    assert code == 0 and "run 900" in output and requests[-1] == RERUN


def test_the_newest_run_of_each_workflow_id_counts(comment):
    required = {**RUN, "id": 901, "workflow_id": 8, "created_at": "2026-12-23T10:00:01Z"}
    code, output, requests = comment(runs=[RUN, required])
    assert code == 0 and "run 900" in output and "run 901" in output
    assert requests[-2:] == [RERUN, ("POST", "/actions/runs/901/rerun")]
    for settled in ({"conclusion": "success"}, {"status": "in_progress", "conclusion": None}):
        code, _, requests = comment(runs=[RUN, {**required, **settled}])
        assert code == 0 and [path for method, path in requests if method == "POST"] == [RERUN[1]]


def test_a_run_of_another_file_is_never_rerun(comment):
    others = [{**RUN, "id": number, "path": path} for number, path in enumerate([
        ".github/workflows/ci.yml", ".github/workflows/old-review-gate.yml", ".github/workflows/review-gate.yml.md",
        "review-gate.yml", "dynamic/review-gate.yml"], 1)]
    code, output, requests = comment(runs=others)
    assert code == 0 and "has no pull request run for abc1234" in output and requests[-1] == ("GET", RUNS)
    assert comment(runs=[*others, RUN])[2][-1] == RERUN


def test_every_page_of_runs_is_read(comment):
    others = [{**RUN, "id": number, "path": ".github/workflows/ci.yml"} for number in range(1, 6)]
    _, _, requests = comment(runs=[*others, RUN], size=2)
    assert requests[1:] == [("GET", RUNS)] * 3 + [RERUN]

@pytest.mark.parametrize("case,reason,asked", [
    ({"body": f"Please post {GO}"}, "on a line of its own", 0),
    ({"body": f"> {GO}"}, "on a line of its own", 0),
    ({"body": f"VERDICT: NO_GO ({HEAD[:7]})"}, "on a line of its own", 0),
    ({"body": ""}, "on a line of its own", 0),
    ({"COMMENT_AUTHOR": ""}, "no author", 0),
    ({"association": "NONE"}, "may not approve", 1),
    ({"association": "CONTRIBUTOR", "permission": "read"}, "may not approve", 1),
    ({"association": "CONTRIBUTOR", "permission": 500}, "may not approve", ci_http_retry.DEFAULT_MAX_ATTEMPTS),
    ({"association": "", "CI_REVIEW_APPROVERS": "someone"}, "may not approve", 1),
    ({"state": "closed"}, "the pull request is closed", 1),
    ({"body": f"VERDICT: GO ({OLD[:7]})"}, "the head commit is now abc1234", 1),
    ({"runs": []}, "has no pull request run for abc1234", 2),
    ({"runs": [{**RUN, "status": "in_progress", "conclusion": None}]}, "already in_progress", 2),
    ({"runs": [{**RUN, "status": "queued", "conclusion": None}]}, "already queued", 2),
    ({"runs": [{**RUN, "conclusion": "success"}]}, "already passed", 2)])
def test_any_other_comment_starts_no_run_and_says_why(comment, case, reason, asked):
    code, output, requests = comment(**case)
    assert code == 0 and "No re-run: " in output and reason in output and "::error" not in output
    assert len(requests) == asked and not [path for method, path in requests if method != "GET"]


@pytest.mark.parametrize("status,reason", [(403, "HTTP Error 403"), (500, "HTTP Error 500"), (200, "HTTP 200")])
def test_a_refused_rerun_fails_loudly(comment, status, reason):
    code, output, requests = comment(status=status)
    assert code == 1 and requests[-1] == RERUN
    assert "::error title=review-gate::review-gate could not be re-run" in output and reason in output


def test_a_rerun_goes_only_to_the_api_over_https(comment, monkeypatch):
    code, output, _ = comment(answered_by="https://elsewhere.example.test")
    assert code == 1 and "another host" in output
    monkeypatch.setattr(ci_review_gate, "urlopen", lambda *_, **__: pytest.fail("sent the token"))
    with pytest.raises(ci_review_gate.GateError, match="https"):
        ci_review_gate.post("http://api.example.test/repos/example/synthetic/actions/runs/900/rerun", "synthetic")


@pytest.mark.parametrize("path", ["/pulls/42", RUNS])
def test_an_unreadable_answer_never_reruns_and_fails(comment, path):
    def answer(requested):
        if requested == path:
            raise OSError("no route")

    code, output, requests = comment(answer=answer)
    assert code == 1 and "could not be re-run" in output and RERUN not in requests


@pytest.mark.parametrize("name,value", [
    ("PR_NUMBER", ""), ("REPO", ""), ("GH_TOKEN", ""), ("WORKFLOW_FILE", ""),
    ("PR_NUMBER", "42/../7"), ("REPO", "example"), ("WORKFLOW_FILE", "../ci.yml")])
def test_a_bad_rerun_input_fails_before_any_request(comment, name, value):
    code, output, requests = comment(**{name: value})
    assert code == 1 and name in output and not requests


def test_a_comment_cannot_start_a_workflow_command(comment):
    _, output, _ = comment(association="NONE\n::warning::forged")
    assert not [line for line in output.splitlines() if line.startswith("::")]


def workflow(name="review-gate.yml"):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_the_workflow_starts_only_for_pull_requests_and_comments_and_reads_by_default():
    gate = workflow()
    # PyYAML reads the "on" key as True.
    assert gate[True] == {"pull_request": {"types": ["opened", "synchronize", "reopened", "ready_for_review"]},
                          "issue_comment": {"types": ["created", "edited"]}}
    assert gate["permissions"] == {"contents": "read"}
    assert set(gate["jobs"]) == {"review-gate", "rerun-on-verdict"}
    # A cancelled run would leave the check red or missing, so no run may cancel or wait for another.
    assert "concurrency" not in gate and not [job for job in gate["jobs"].values() if "concurrency" in job]


def test_every_pull_request_run_does_the_check():
    # A skipped job counts as passed. So the job's only condition is the event, whatever its type, and no step has one.
    job = workflow()["jobs"]["review-gate"]
    assert job["if"] == "github.event_name == 'pull_request'"
    for part in (job, *job["steps"]):
        assert "continue-on-error" not in part
    assert not [step for step in job["steps"] if "if" in step]


def test_no_other_workflow_reports_the_same_check():
    names = [job.get("name", key) for path in (ROOT / ".github/workflows").iterdir()
             for key, job in workflow(path.name)["jobs"].items()]
    assert names.count("review-gate") == 1
    assert "review-gate" not in workflow("ci.yml")["jobs"]


def test_the_check_is_fast_and_read_only():
    job = workflow()["jobs"]["review-gate"]
    assert job["name"] == "review-gate" and job["if"] == "github.event_name == 'pull_request'"
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == 5 and "needs" not in job
    assert job["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "read"}
    checkout, check = job["steps"]
    assert checkout["uses"] == "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}
    assert check["run"] == "python3 scripts/ci_review_gate.py"
    assert check["env"] == {
        "PR_NUMBER": "${{ github.event.pull_request.number }}", "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "REPO": "${{ github.repository }}", "GH_TOKEN": "${{ github.token }}",
        "CI_REVIEW_APPROVERS": "${{ vars.CI_REVIEW_APPROVERS }}"}


def test_the_rerun_job_runs_only_code_from_main_and_reads_the_comment_from_the_environment():
    job = workflow()["jobs"]["rerun-on-verdict"]
    assert job["name"] == "Rerun review-gate on verdict"
    assert job["if"] == ("github.event_name == 'issue_comment' && github.event.issue.pull_request != null "
                         "&& contains(github.event.comment.body, 'VERDICT:')")
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == 5 and "needs" not in job
    assert job["permissions"] == {"actions": "write", "contents": "read", "pull-requests": "read"}
    checkout, rerun = job["steps"]
    # Without a ref or repository, a comment's run checks out the default branch.
    assert checkout["uses"] == "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    assert checkout["with"] == {"persist-credentials": False}
    assert rerun["run"] == "python3 scripts/ci_review_gate.py --rerun-from-comment"
    assert rerun["env"] == {
        "PR_NUMBER": "${{ github.event.issue.number }}", "COMMENT_BODY": "${{ github.event.comment.body }}",
        "COMMENT_AUTHOR": "${{ github.event.comment.user.login }}",
        "COMMENT_ASSOCIATION": "${{ github.event.comment.author_association }}",
        "REPO": "${{ github.repository }}", "GH_TOKEN": "${{ github.token }}",
        "CI_REVIEW_APPROVERS": "${{ vars.CI_REVIEW_APPROVERS }}", "WORKFLOW_FILE": "review-gate.yml"}


@pytest.mark.parametrize(
    "make_transient",
    [
        lambda: HTTPError(API, 503, "Service Unavailable", Message(), None),
        lambda: HTTPError(API, 429, "Too Many Requests", Message(), None),
        lambda: http.client.RemoteDisconnected("peer reset"),
        lambda: URLError("temporary failure"),
    ],
)
def test_check_recovers_from_transient_errors_with_backoff(monkeypatch, tmp_path, capsys, make_transient):
    delays: list[float] = []
    attempts = {"/pulls/42/files": 0, "/pulls/42": 0}

    def urlopen(request, timeout):
        assert timeout == ci_review_gate.TIMEOUT_SECONDS
        path = urlsplit(request.full_url).path.removeprefix("/repos/example/synthetic")
        attempts[path] = attempts.get(path, 0) + 1
        if path == "/pulls/42/files" and attempts[path] <= 2:
            raise make_transient()
        if path == "/pulls/42/files":
            return Answer([{"filename": ROUTINE}])
        if path == "/issues/1":
            return Answer({"state": "open", "milestone": {"title": "v0.1.8"}})
        return Answer({"user": {"login": "synthetic-author"}, "body": "Closes #1", "draft": False,
                       "milestone": {"title": "v0.1.8"}, "labels": [{"name": "kind:ci"}],
                       "head": {"sha": HEAD}, "changed_files": 1})

    monkeypatch.setattr(ci_review_gate, "urlopen", urlopen)
    monkeypatch.setattr(ci_http_retry, "SLEEP", delays.append)
    summary = tmp_path / "summary.md"
    for name, value in {"PR_NUMBER": "42", "HEAD_SHA": HEAD, "REPO": "example/synthetic", "GH_TOKEN": "synthetic",
                        "CI_REVIEW_APPROVERS": "", "GITHUB_API_URL": API, "GITHUB_STEP_SUMMARY": str(summary)}.items():
        monkeypatch.setenv(name, value)

    assert ci_review_gate.main() == 0
    captured = capsys.readouterr()
    assert "Routine PR — no critical review required" in captured.out
    assert not captured.err
    assert attempts["/pulls/42/files"] == 3
    assert delays == [1.0, 2.0]


@pytest.mark.parametrize(
    "make_transient",
    [
        lambda: HTTPError(API, 503, "Service Unavailable", Message(), None),
        lambda: HTTPError(API, 429, "Too Many Requests", Message(), None),
        lambda: ConnectionResetError("connection dropped"),
    ],
)
def test_rerun_from_comment_recovers_from_transient_post_errors(monkeypatch, capsys, make_transient):
    delays: list[float] = []
    post_attempts = 0

    def urlopen(request, timeout):
        nonlocal post_attempts
        assert timeout == ci_review_gate.TIMEOUT_SECONDS
        address = urlsplit(request.full_url)
        path = address.path.removeprefix("/repos/example/synthetic")
        if request.get_method() == "POST":
            post_attempts += 1
            if post_attempts < 3:
                raise make_transient()
            reply = Answer({})
            reply.status, reply.url = 201, request.full_url
            return reply
        if path == "/pulls/42":
            return Answer({"state": "open", "head": {"sha": HEAD}})
        return Answer({"total_count": 1, "workflow_runs": [RUN]})

    monkeypatch.setattr(ci_review_gate, "urlopen", urlopen)
    monkeypatch.setattr(ci_http_retry, "SLEEP", delays.append)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    for name, value in {"PR_NUMBER": "42", "COMMENT_BODY": GO, "COMMENT_AUTHOR": "synthetic-reviewer",
                        "COMMENT_ASSOCIATION": "MEMBER", "REPO": "example/synthetic", "GH_TOKEN": "synthetic",
                        "CI_REVIEW_APPROVERS": "", "WORKFLOW_FILE": "review-gate.yml", "GITHUB_API_URL": API}.items():
        monkeypatch.setenv(name, value)

    assert ci_review_gate.main(["--rerun-from-comment"]) == 0
    assert "Re-running review-gate for abc1234: run 900" in capsys.readouterr().out
    assert post_attempts == 3
    assert delays == [1.0, 2.0]


@pytest.mark.parametrize("status", [400, 403, 404])
def test_non_transient_4xx_fails_immediately_without_retry(monkeypatch, tmp_path, capsys, status):
    delays: list[float] = []
    calls = 0
    secret_token = "ghs_unique_non_transient_token_987654"

    def urlopen(request, timeout):
        nonlocal calls
        calls += 1
        raise HTTPError(request.full_url, status, "Client Error", Message(), None)

    monkeypatch.setattr(ci_review_gate, "urlopen", urlopen)
    monkeypatch.setattr(ci_http_retry, "SLEEP", delays.append)
    summary = tmp_path / "summary.md"
    for name, value in {"PR_NUMBER": "42", "HEAD_SHA": HEAD, "REPO": "example/synthetic", "GH_TOKEN": secret_token,
                        "CI_REVIEW_APPROVERS": "", "GITHUB_API_URL": API, "GITHUB_STEP_SUMMARY": str(summary)}.items():
        monkeypatch.setenv(name, value)

    assert ci_review_gate.main() == 1
    captured = capsys.readouterr()
    assert calls == 1
    assert delays == []
    assert f"HTTP Error {status}" in captured.out
    assert secret_token not in captured.out + captured.err + summary.read_text(encoding="utf-8")


def test_exhausted_transient_retries_fail_loudly_without_leaking_token(monkeypatch, tmp_path, capsys):
    delays: list[float] = []
    calls = 0
    secret_token = "ghs_unique_exhausted_token_123456"

    def urlopen(request, timeout):
        nonlocal calls
        calls += 1
        raise HTTPError(request.full_url, 503, "Service Unavailable", Message(), None)

    monkeypatch.setattr(ci_review_gate, "urlopen", urlopen)
    monkeypatch.setattr(ci_http_retry, "SLEEP", delays.append)
    summary = tmp_path / "summary.md"
    for name, value in {"PR_NUMBER": "42", "HEAD_SHA": HEAD, "REPO": "example/synthetic", "GH_TOKEN": secret_token,
                        "CI_REVIEW_APPROVERS": "", "GITHUB_API_URL": API, "GITHUB_STEP_SUMMARY": str(summary)}.items():
        monkeypatch.setenv(name, value)

    assert ci_review_gate.main() == 1
    captured = capsys.readouterr()
    assert calls == ci_http_retry.DEFAULT_MAX_ATTEMPTS
    assert delays == [1.0, 2.0]
    assert "::error title=review-gate::review-gate could not check this pull request" in captured.out
    assert "HTTP Error 503" in captured.out
    assert secret_token not in captured.out + captured.err + summary.read_text(encoding="utf-8")
