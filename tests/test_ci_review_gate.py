"""The review-gate check, run against a synthetic GitHub API, and its job in ci.yml."""
from email.message import Message
import io
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from scripts import ci_review_gate

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.example.test"
HEAD = "abc1234" + "d" * 33
OLD = "f00dfee" + "e" * 33
GO = f"VERDICT: GO ({HEAD[:7]})"
CRITICAL, ROUTINE = "packages/domain/rota.py", "apps/web/src/week.ts"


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

    def run(files=(ROUTINE,), labels=(), comments=(), reviews=(), size=100, answer=None, permission=403, **environment):
        rows = {"/pulls/42/files": [file if isinstance(file, dict) else {"filename": file} for file in files],
                "/issues/42/comments": list(comments), "/pulls/42/reviews": list(reviews)}
        requests = []

        def urlopen(request, timeout):
            assert timeout > 0 and request.get_header("Authorization") == "Bearer synthetic"
            address = urlsplit(request.full_url)
            path, query = address.path.removeprefix("/repos/example/synthetic"), parse_qs(address.query)
            requests.append(path)
            if answer and (replaced := answer(path)):
                return replaced
            if path == "/issues/42":
                return Answer({"labels": [{"name": name} for name in labels]})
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
        for name, value in {"PR_NUMBER": "42", "HEAD_SHA": HEAD, "REPO": "example/synthetic", "GH_TOKEN": "synthetic",
                            "CI_REVIEW_APPROVERS": "", "GITHUB_API_URL": API, "GITHUB_STEP_SUMMARY": str(summary), **environment}.items():
            monkeypatch.setenv(name, value)
        summary.write_text("", encoding="utf-8")
        code = ci_review_gate.main()
        return code, capsys.readouterr().out, summary.read_text(encoding="utf-8"), requests

    return run


def test_every_critical_path_exists():
    for path in ci_review_gate.CRITICAL_PATHS:
        assert (ROOT / path).is_dir() if path.endswith("/") else (ROOT / path).is_file(), path


def test_a_routine_pull_request_passes_without_reading_any_review(gate):
    code, output, summary, requests = gate(files=[ROUTINE, "README.md", "tests/test_about.py", "docs/infra/notes.md"])
    assert code == 0
    assert "Routine PR — no critical review required" in output and "Routine PR" in summary
    assert requests == ["/pulls/42/files", "/issues/42"]


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml", "migrations/versions/0001_synthetic.py", CRITICAL, "packages/contracts/tenancy.py",
    "packages/contracts/schemas.py", "infra/compose.yml", "scripts/ci_review_gate.py", "scripts/deploy_digest.sh",
    "apps/api/auth.py", "apps/api/db.py", "apps/api/services/access.py", "apps/api/services/feature_flags.py"])
def test_a_critical_path_waits_for_a_verdict(gate, path):
    code, output, summary, _ = gate(files=[ROUTINE, path])
    assert code == 1
    expected = "Waiting for independent cross-provider review: post VERDICT: GO (abc1234) and re-run review-gate"
    for text in (output, summary):
        assert expected in text and f"`{path}`" in text and ROUTINE not in text


def test_only_the_named_file_is_critical_not_one_that_starts_like_it(gate):
    assert gate(files=["apps/api/auth.py.md", "packages/contracts/schemas_notes.md", "infrastructure.md"])[0] == 0


def test_moving_a_file_off_a_critical_path_is_critical(gate):
    code, output, *_ = gate(files=[{"filename": "docs/old.py", "previous_filename": CRITICAL}])
    assert code == 1 and f"`{CRITICAL}`" in output


def test_a_change_longer_than_github_lists_is_critical(gate):
    code, output, *_ = gate(files=[ROUTINE] * 3000)
    assert code == 1 and "3000 or more changed files" in output


def test_a_label_makes_a_routine_pull_request_wait_for_the_same_verdict(gate):
    code, output, *_ = gate(labels=["kind:ci", "needs-review"])
    assert code == 1 and "label `needs-review`" in output
    assert gate(labels=["needs-review"], comments=[said(f"VERDICT: GO ({OLD[:7]})")])[0] == 1
    assert gate(labels=["needs-review"], comments=[said(GO)])[0] == 0
    assert gate(labels=["kind:ci"])[0] == 0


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
    assert requests.count(PERMISSION) == 1  # Asked once for each author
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


@pytest.mark.parametrize("path", ["/pulls/42/files", "/issues/42", "/issues/42/comments", "/pulls/42/reviews"])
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
        "post VERDICT: GO (abc1234) and re-run review-gate"]


def test_the_job_is_fast_read_only_and_separate_from_every_other_job():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    # PyYAML reads the "on" key as True. Other pull request types, such as labeled, would run every test job again.
    assert workflow[True]["pull_request"] is None
    job = workflow["jobs"]["review-gate"]
    assert job["name"] == "review-gate" and job["if"] == "github.event_name == 'pull_request'"
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == 5 and "needs" not in job
    assert job["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert not [name for name, other in workflow["jobs"].items() if "review-gate" in other.get("needs", [])]
    checkout, check = job["steps"]
    assert checkout["with"] == {"persist-credentials": False}
    assert check["run"] == "python3 scripts/ci_review_gate.py"
    assert check["env"] == {
        "PR_NUMBER": "${{ github.event.pull_request.number }}", "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "REPO": "${{ github.repository }}", "GH_TOKEN": "${{ github.token }}",
        "CI_REVIEW_APPROVERS": "${{ vars.CI_REVIEW_APPROVERS }}"}
