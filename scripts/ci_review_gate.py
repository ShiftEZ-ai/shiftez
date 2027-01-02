"""The review-gate check: a critical pull request needs a maintainer's standalone verdict on its exact head commit.

A pull request is critical when it changes a path below or carries the needs-review label. Any other one passes at once.
Standard library only, so the job needs no installation. Whatever cannot be read fails the check.

--rerun-from-comment runs for a new or edited comment instead. When the comment is such a verdict, it re-runs the pull
request's latest review-gate run, unless it passed. It never approves anything itself: that run reads every verdict
again.
"""
import argparse
from dataclasses import dataclass
from functools import cache
import http.client
import json
import os
import re
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

try:
    from scripts import ci_http_retry
except ModuleNotFoundError:  # Direct invocation: `python3 scripts/ci_review_gate.py`.
    import ci_http_retry  # type: ignore[import-not-found,no-redef]

LABEL = "needs-review"
# A name ending in "/" covers the whole directory. tests/test_ci_review_gate.py checks that every path exists.
CRITICAL_PATHS = (
    ".github/workflows/",
    "migrations/",
    "packages/domain/",
    "packages/contracts/schemas.py",
    "packages/contracts/tenancy.py",
    "infra/",
    # CI and deploy security
    "scripts/check_tenancy.py",
    "scripts/ci_http_retry.py",
    "scripts/ci_lkgr_revert.py",
    "scripts/ci_pr_python.py",
    "scripts/ci_retry.py",
    "scripts/ci_review_gate.py",
    "scripts/ci_select_tests.py",
    "scripts/ci_shard_tests.py",
    "scripts/ci_static.py",
    "scripts/ci_tailscale_oidc.py",
    "scripts/deploy_digest.sh",
    # Sign-in, sessions, command authority, secrets and the database boundary
    "apps/api/agent_transport.py",
    "apps/api/auth.py",
    "apps/api/commands.py",
    "apps/api/data_crypto.py",
    "apps/api/db.py",
    "apps/api/identity_store.py",
    "apps/api/oidc.py",
    "apps/api/rate_limit.py",
    "apps/api/session_activity.py",
    "apps/api/settings.py",
    # Permissions, accounts, credentials and disclosure
    "apps/api/services/access.py",
    "apps/api/services/account_onboarding.py",
    "apps/api/services/accounts.py",
    "apps/api/services/agent_clients.py",
    "apps/api/services/agent_grants.py",
    "apps/api/services/agent_oauth.py",
    "apps/api/services/agent_tokens.py",
    "apps/api/services/audit_log.py",
    "apps/api/services/auth_configuration.py",
    "apps/api/services/billing.py",
    "apps/api/services/invoices.py",
    "apps/api/services/checkouts.py",
    "apps/api/services/payment_providers.py",
    "apps/api/services/feature_flags.py",
    "apps/api/services/independence.py",
    "apps/api/services/leave_disclosure.py",
    "apps/api/services/person_accounts.py",
    "apps/api/services/releases.py",
    "apps/api/services/workspace_access.py",
    # Organisation, support, GitHub integration, agent authority, and tenant safety boundaries
    "apps/api/services/support_access.py",
    "apps/api/services/github_integrations.py",
    "apps/api/services/organisations.py",
    "apps/api/services/organisation_pause.py",
    "apps/api/services/organisation_settings.py",
    "apps/api/main.py",
    "apps/api/agent_tools.py",
    "apps/api/models.py",
    "apps/api/schema.py",
    "apps/api/publication_rules.py",
    "apps/api/services/approved_rules.py",
    "apps/api/services/policies.py",
    "packages/contracts/agent_access.py",
    "packages/contracts/agent_tools.py",
    "packages/contracts/audit.py",
    "packages/contracts/rule_catalogue.py",
    # CI, release, recovery, and dependency supply-chain controls
    "scripts/ci_change_scope.py",
    "scripts/ci_test_history.py",
    "scripts/deploy_smoke.py",
    "scripts/backup.py",
    "scripts/backup_job.py",
    "scripts/restore_drill.py",
    "scripts/manage.py",
    "scripts/preflight.py",
    "scripts/generate_contracts.py",
    "requirements/audit-tool.lock",
    "requirements/build.lock",
    "requirements/ci-postgres.lock.json",
    "requirements/ci-toolchain.lock.json",
    "requirements/hosted-lint.lock",
    "requirements/policy.lock",
    "requirements/postgres.lock",
    "requirements/runtime.lock",
    "requirements/test.lock",
    "requirements/uv-tool.lock",
    "package.json",
    "package-lock.json",
    "pyproject.toml",
    "alembic.ini",
)
REVIEWERS = {"OWNER", "MEMBER", "COLLABORATOR"}
WRITERS = {"admin", "maintain", "write"}
LOGIN = re.compile(r"[a-z0-9][a-z0-9_-]*")
ISSUE_REFERENCE = re.compile(r"(?i)\b(closes|fixes|resolves|refs)[ \t]+#([1-9][0-9]*)\b")
NO_ISSUE = re.compile(r"(?i)\bno issue:[ \t]*(?!<reason>)\S")
BOT_AUTHORS = {"dependabot[bot]", "renovate[bot]", "github-actions[bot]"}


@dataclass(frozen=True)
class FrozenPathRule:
    prefix: str
    exempt_paths: tuple[str, ...]
    allowed_labels: frozenset[str]
    replacement: str


# Non-bot PRs (draft or ready) modifying non-exempt files under a frozen prefix need an allowed label or a "Revert ..."
# title. Deletions (status == "removed") are always allowed. tests/test_ci_review_gate.py checks every path exists.
FROZEN_PATH_RULES = (
    FrozenPathRule(
        prefix="apps/web/src/",
        exempt_paths=(
            "apps/web/src/generated.ts",
            "apps/web/src/generated_tables.ts",
        ),
        allowed_labels=frozenset({"kind:bug", "kind:privacy", "kind:safety", "kind:security", "v1-exception"}),
        replacement="apps/web-v2/",
    ),
)
# The verdict must be a line of its own, so prose that quotes one never counts.
VERDICT = re.compile(r"(?m)^[^\S\n]*[*`]*VERDICT:[^\S\n]*GO[^\S\n]*\(?([0-9a-fA-F]{7,40})\)?[*`]*[^\S\n]*$")
FILES_LIMIT = 3000  # GitHub lists no more files than this, so a longer change cannot be checked by path.
MAX_PAGES = 100
TIMEOUT_SECONDS = 20
INPUTS = {"PR_NUMBER": r"[0-9]+", "HEAD_SHA": r"[0-9a-fA-F]{40}", "REPO": r"[\w.-]+/[\w.-]+", "GH_TOKEN": r"\S+",
          "WORKFLOW_FILE": r"[\w-]+\.yml"}
NEXT_PAGE = re.compile(r'<([^<>]+)>\s*;[^,<]*\brel="next"')


class GateError(Exception):
    """The pull request could not be checked."""


def inputs(environment, *names):
    """The values of these environment variables, each present and well formed."""
    missing = [name for name in names if not environment.get(name)]
    if missing:
        raise GateError(f"missing environment variables: {', '.join(missing)}")
    for name in names:
        if not re.fullmatch(INPUTS[name], environment[name]):
            raise GateError(f"{name} is malformed")
    return [environment[name] for name in names]


def repository_url(environment, repo):
    return f"{environment.get('GITHUB_API_URL') or 'https://api.github.com'}/repos/{repo}"


def headers(token):
    return {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28"}


def request(url, token):
    """The JSON answer and the address of the next page, or None."""
    if urlsplit(url).scheme != "https":
        raise GateError("the GitHub API address is not https")

    def _call():
        req = Request(url, headers=headers(token))  # noqa: S310 - scheme validated as https above
        with urlopen(req, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - scheme validated as https above
            following = NEXT_PAGE.search(response.headers.get("Link") or "")
            return json.load(response), following and following[1]

    return ci_http_retry.run_with_retry(_call)


def post(url, token):
    """Send an empty POST. Any answer but a success from the same host is an error."""
    if urlsplit(url).scheme != "https":
        raise GateError("the GitHub API address is not https")

    def _call():
        call = Request(url, data=b"{}", headers={**headers(token), "Content-Type": "application/json"}, method="POST")  # noqa: S310 - scheme validated as https above
        with urlopen(call, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - scheme validated as https above
            if urlsplit(response.url)[:2] != urlsplit(url)[:2]:
                raise GateError("another host answered the request")
            if response.status not in (201, 202, 204):
                raise GateError(f"GitHub answered HTTP {response.status}")

    ci_http_retry.run_with_retry(_call)


def pages(url, token, key=None):
    """Every row of a paginated list, or of the list under this key of each page."""
    rows, origin = [], urlsplit(url)[:2]
    for _ in range(MAX_PAGES):
        page, url = request(url, token)
        if key:
            page = page[key]
        if not isinstance(page, list):
            raise GateError("GitHub did not return a list")
        rows += page
        if not url:
            return rows
        if urlsplit(url)[:2] != origin:  # The token goes only to the API.
            raise GateError("GitHub named a next page on another host")
    raise GateError(f"GitHub returned more than {MAX_PAGES} pages")


def names_on(paths, names):
    """The names that are one of these paths, or inside one that ends in "/"."""
    return sorted(name for name in set(names)
                  if any(name.startswith(path) if path.endswith("/") else name == path for path in paths))


def critical_files(files):
    """The changed files on a critical path. A renamed file counts under its old name too."""
    return names_on(CRITICAL_PATHS, [name for file in files
                                     for name in (file["filename"], file.get("previous_filename")) if name])


def primary_linked_issue(body, pr_number=None):
    """The primary linked issue number from body, preferring closing verbs over Refs."""
    matches = ISSUE_REFERENCE.findall(body)
    for verb, issue_number in matches:
        if verb.lower() != "refs" and issue_number != pr_number:
            return issue_number
    for _, issue_number in matches:
        if issue_number != pr_number:
            return issue_number
    return None


def linked_issue_milestone(root, token, issue_number):
    """The milestone title of an open same-repo issue, or None when absent, closed, a PR, or unreadable."""
    try:
        issue, _ = request(f"{root}/issues/{issue_number}", token)
    except HTTPError as error:
        error.close()
        return None
    except (http.client.HTTPException, OSError, ValueError):
        return None
    if not isinstance(issue, dict) or issue.get("pull_request") is not None or issue.get("state") != "open":
        return None
    milestone = issue.get("milestone")
    if not isinstance(milestone, dict) or not isinstance(milestone.get("title"), str):
        return None
    return milestone["title"].strip() or None


def frozen_path_errors(files, labels, title):
    """Actionable errors for non-exempt modifications under FROZEN_PATH_RULES."""
    if isinstance(title, str) and title.lstrip().lower().startswith("revert "):
        return []
    label_names = {label["name"].lower() for label in labels}
    active_names = [file["filename"] for file in files if file.get("status") != "removed"]
    errors = []
    for rule in FROZEN_PATH_RULES:
        if label_names & {label.lower() for label in rule.allowed_labels}:
            continue
        matched = names_on((rule.prefix,), active_names)
        if rule.exempt_paths:
            exempt = set(names_on(rule.exempt_paths, matched))
            matched = [name for name in matched if name not in exempt]
        if matched:
            allowed = ", ".join(f"`{label}`" for label in sorted(rule.allowed_labels))
            sample = ", ".join(f"`{name}`" for name in matched[:5])
            extra = f" (+{len(matched) - 5} more)" if len(matched) > 5 else ""
            errors.append(
                f"Legacy `{rule.prefix}` is frozen for new features/perf — build new UI in `{rule.replacement}` "
                f"(bug/safety/privacy/security fixes or approved exceptions with {allowed}, or `Revert ...` PRs, are allowed): "
                f"{sample}{extra}"
            )
    return errors


def reviewer_check(root, token, approvers):
    """A function that says why an author may not approve, or None when they may.

    GitHub calls a private organisation member CONTRIBUTOR when the token cannot see the membership. Such an author also
    counts when CI_REVIEW_APPROVERS lists them, or when GitHub says that they can write to the repository."""
    listed = {name for name in re.split(r"[,\s]+", approvers.lower()) if LOGIN.fullmatch(name)}

    @cache
    def permission(login):
        try:
            answer, _ = request(f"{root}/collaborators/{quote(login, safe='')}/permission", token)
            return answer["permission"]
        except HTTPError as error:
            error.close()
            return f"unknown (HTTP {error.code})"
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:  # Without an answer the author may not approve.
            return f"unknown ({type(error).__name__})"

    def refusal(login, association):
        login = (login or "").lower()
        if association in REVIEWERS or login in listed:
            return None
        found = permission(login) if login else "unknown"
        if found in WRITERS:
            return None
        return (f"author association {association} is not one of {', '.join(sorted(REVIEWERS))}, "
                f"CI_REVIEW_APPROVERS does not list them, and their repository permission is {found}")

    return refusal


def is_head(sha, head_sha):
    return head_sha.lower().startswith(sha.lower())


def find_verdict(entries, head_sha, refusal):
    """The (author, SHA) of a verdict that counts, or None, and why each other verdict does not."""
    ignored = []
    for entry in entries:
        login = (entry.get("user") or {}).get("login")
        author = login or "unknown"
        for sha in VERDICT.findall(entry.get("body") or ""):
            if entry.get("state") == "DISMISSED":
                ignored.append(f"{sha} by {author}: the review was dismissed")
            elif not is_head(sha, head_sha):
                ignored.append(f"{sha} by {author}: the head commit is now {head_sha[:7]}")
            elif reason := refusal(login, entry.get("author_association")):
                ignored.append(f"{sha} by {author}: {reason}")
            else:
                return (author, sha.lower()), ignored
    return None, ignored


def check(environment):
    """Whether the pull request passes, and the lines that say why."""
    number, head_sha, repo, token = inputs(environment, "PR_NUMBER", "HEAD_SHA", "REPO", "GH_TOKEN")
    root = repository_url(environment, repo)

    files = pages(f"{root}/pulls/{number}/files?per_page=100", token)
    pull, _ = request(f"{root}/pulls/{number}", token)
    if not isinstance(pull, dict) or not isinstance(pull.get("labels"), list):
        raise GateError("GitHub returned malformed pull request metadata")
    if not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in pull["labels"]):
        raise GateError("GitHub returned malformed pull request labels")
    head = pull.get("head")
    if not isinstance(head, dict) or head.get("sha") != head_sha:
        raise GateError("GitHub did not return the expected pull request head")
    changed = pull.get("changed_files")
    if type(changed) is not int or changed < 1 or len(files) != min(changed, FILES_LIMIT):
        raise GateError("GitHub did not return the expected number of changed files")
    draft = pull.get("draft")
    if not isinstance(draft, bool):
        raise GateError("GitHub returned malformed pull request draft state")
    title = pull.get("title")
    if title is None:
        title = ""
    elif not isinstance(title, str):
        raise GateError("GitHub returned malformed pull request title")
    milestone = pull.get("milestone")
    if milestone is not None and (not isinstance(milestone, dict) or not isinstance(milestone.get("title"), str)):
        raise GateError("GitHub returned malformed pull request milestone")
    user = pull.get("user")
    author = user.get("login") if isinstance(user, dict) else None
    is_bot = isinstance(author, str) and author.lower() in BOT_AUTHORS
    body = pull.get("body")
    if body is None:
        body = ""
    elif not isinstance(body, str):
        raise GateError("GitHub returned malformed pull request body")
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.DOTALL)
    metadata_missing = []
    freeze_errors = []
    if not is_bot:
        issue_match = ISSUE_REFERENCE.search(body)
        if not (issue_match or NO_ISSUE.search(body)):
            metadata_missing.append("PR body must include `Closes #N`, `Fixes #N`, `Resolves #N`, `Refs #N`, or `No issue: <reason>`")
        if not any(label["name"].startswith("kind:") and bool(label["name"][len("kind:"):].strip())
                   for label in pull["labels"]):
            metadata_missing.append("PR labels must include a non-empty `kind:*` label")
        if not draft:
            pr_milestone = milestone["title"].strip() if isinstance(milestone, dict) else ""
            if not pr_milestone:
                metadata_missing.append(
                    f'Ready PR must set a milestone (run `gh pr edit {number} --milestone "<milestone>"`)'
                )
            elif linked_number := primary_linked_issue(body, number):
                issue_milestone = linked_issue_milestone(root, token, linked_number)
                if issue_milestone and issue_milestone != pr_milestone:
                    metadata_missing.append(
                        f"PR milestone `{pr_milestone}` does not match linked issue #{linked_number} milestone "
                        f'`{issue_milestone}` (run `gh pr edit {number} --milestone "{issue_milestone}"`)'
                    )
        freeze_errors = frozen_path_errors(files, pull["labels"], title)

    reasons = [f"`{name}`" for name in critical_files(files)]
    if any(label["name"] == LABEL for label in pull["labels"]):
        reasons.append(f"label `{LABEL}`")
    if len(files) >= FILES_LIMIT:
        reasons.append(f"{FILES_LIMIT} or more changed files, more than GitHub lists")
    if not reasons and not metadata_missing and not freeze_errors:
        return True, ["Routine PR — no critical review required"]

    lines = []
    critical_passed = True
    if metadata_missing:
        lines += ["PR metadata is incomplete:", *(f"- {reason}" for reason in metadata_missing),
                  "Fix the PR body, labels, or milestone, then re-run `review-gate` (there is no need to re-run `ci.yml`)."]
    if freeze_errors:
        if lines:
            lines.append("")
        lines += freeze_errors
    if reasons:
        entries = (pages(f"{root}/issues/{number}/comments?per_page=100", token)
                   + pages(f"{root}/pulls/{number}/reviews?per_page=100", token))
        refusal = reviewer_check(root, token, environment.get("CI_REVIEW_APPROVERS") or "")
        verdict, ignored = find_verdict(entries, head_sha, refusal)
        if verdict:
            lines += [f"Critical review passed: {verdict[0]} approved {verdict[1]}"]
        else:
            critical_passed = False
            lines += [f"Waiting for independent cross-provider review: post VERDICT: GO ({head_sha[:7]}) on a line of its own",
                      "", "Review is required for:", *(f"- {reason}" for reason in reasons)]
            if ignored:
                lines += ["", "Verdicts that do not count:", *(f"- {reason}" for reason in ignored)]
    return (not metadata_missing and not freeze_errors and critical_passed), lines


def rerun_from_comment(environment):
    """Re-run the pull request's latest review-gate run when the comment is a verdict that counts. Says what it did.

    A run that a ruleset requires has another workflow ID than an ordinary run of the same file, and the list of that
    file's runs leaves it out. So this looks through every run of the head commit for the file's path, and takes the
    latest run of each workflow ID."""
    number, repo, token, workflow = inputs(environment, "PR_NUMBER", "REPO", "GH_TOKEN", "WORKFLOW_FILE")
    root = repository_url(environment, repo)

    verdicts = VERDICT.findall(environment.get("COMMENT_BODY") or "")
    if not verdicts:
        return "No re-run: the comment has no VERDICT: GO (<sha>) on a line of its own"
    author = environment.get("COMMENT_AUTHOR")
    if not author:
        return "No re-run: the comment has no author"
    refusal = reviewer_check(root, token, environment.get("CI_REVIEW_APPROVERS") or "")
    if reason := refusal(author, environment.get("COMMENT_ASSOCIATION")):
        return f"No re-run: {author} may not approve: {reason}"

    pull, _ = request(f"{root}/pulls/{number}", token)
    if pull["state"] != "open":
        return f"No re-run: the pull request is {pull['state']}"
    head_sha = pull["head"]["sha"]
    if not re.fullmatch(INPUTS["HEAD_SHA"], head_sha):
        raise GateError("GitHub returned a malformed head commit")
    if not any(is_head(sha, head_sha) for sha in verdicts):
        return f"No re-run: the verdict is for {', '.join(verdicts)}, but the head commit is now {head_sha[:7]}"

    runs = pages(f"{root}/actions/runs?event=pull_request&head_sha={head_sha}&per_page=100", token, "workflow_runs")
    latest = {}
    for run in sorted(runs, key=lambda run: (run["created_at"], run["id"])):
        if run["path"].partition("@")[0] == f".github/workflows/{workflow}":  # GitHub may add "@" and a ref.
            latest[run["workflow_id"]] = run
    if not latest:
        return f"No re-run: {workflow} has no pull request run for {head_sha[:7]}"

    rerun, settled = [], []
    for run in latest.values():
        if run["status"] != "completed":
            settled.append(f"run {run['id']} is already {run['status']}")
        elif run["conclusion"] == "success":
            settled.append(f"run {run['id']} has already passed")
        else:
            post(f"{root}/actions/runs/{int(run['id'])}/rerun", token)
            rerun.append(f"run {run['id']}")
    if not rerun:
        return f"No re-run: {', '.join(settled)}"
    return f"Re-running review-gate for {head_sha[:7]}: {', '.join(rerun)}, verdict by {author}"


def main(arguments=()):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rerun-from-comment", action="store_true", help="re-run the check for a verdict comment")
    rerun = parser.parse_args(arguments).rerun_from_comment
    try:
        passed, lines = (True, [rerun_from_comment(os.environ)]) if rerun else check(os.environ)
    except Exception as error:  # Fail closed: an answer that cannot be read is never an approval.
        failure = "review-gate could not be re-run" if rerun else "review-gate could not check this pull request"
        passed, lines = False, [f"{failure}: {type(error).__name__}: {error}"]
    lines = [" ".join(line.split()) for line in lines]  # A file name may hold a line break, which could start a command.
    print("\n".join(lines))
    if not passed:
        print(f"::error title=review-gate::{lines[0]}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write("\n".join(["### review-gate", "", *lines, ""]))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
