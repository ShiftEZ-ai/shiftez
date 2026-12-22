"""The review-gate check: a critical pull request needs a maintainer's standalone verdict on its exact head commit.

A pull request is critical when it changes a path below or carries the needs-review label. Any other one passes at once.
Standard library only, so the job needs no installation. Whatever cannot be read fails the check.
"""
import json
import os
import re
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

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
    "scripts/ci_lkgr_revert.py",
    "scripts/ci_review_gate.py",
    "scripts/ci_select_tests.py",
    "scripts/ci_shard_tests.py",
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
    "apps/api/services/feature_flags.py",
    "apps/api/services/independence.py",
    "apps/api/services/leave_disclosure.py",
    "apps/api/services/person_accounts.py",
    "apps/api/services/workspace_access.py",
)
REVIEWERS = {"OWNER", "MEMBER", "COLLABORATOR"}
# The verdict must be a line of its own, so prose that quotes one never counts.
VERDICT = re.compile(r"(?m)^[^\S\n]*[*`]*VERDICT:[^\S\n]*GO[^\S\n]*\(?([0-9a-fA-F]{7,40})\)?[*`]*[^\S\n]*$")
FILES_LIMIT = 3000  # GitHub lists no more files than this, so a longer change cannot be checked by path.
MAX_PAGES = 100
TIMEOUT_SECONDS = 20
NEXT_PAGE = re.compile(r'<([^<>]+)>\s*;[^,<]*\brel="next"')


class GateError(Exception):
    """The pull request could not be checked."""


def request(url, token):
    """The JSON answer and the address of the next page, or None."""
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
               "X-GitHub-Api-Version": "2022-11-28"}
    with urlopen(Request(url, headers=headers), timeout=TIMEOUT_SECONDS) as response:
        following = NEXT_PAGE.search(response.headers.get("Link") or "")
        return json.load(response), following and following[1]


def pages(url, token):
    """Every row of a paginated list."""
    rows, origin = [], urlsplit(url)[:2]
    for _ in range(MAX_PAGES):
        page, url = request(url, token)
        if not isinstance(page, list):
            raise GateError("GitHub did not return a list")
        rows += page
        if not url:
            return rows
        if urlsplit(url)[:2] != origin:  # The token goes only to the API.
            raise GateError("GitHub named a next page on another host")
    raise GateError(f"GitHub returned more than {MAX_PAGES} pages")


def critical_files(files):
    """The changed files on a critical path. A renamed file counts under its old name too."""
    names = {name for file in files for name in (file["filename"], file.get("previous_filename")) if name}
    return sorted(name for name in names
                  if any(name.startswith(path) if path.endswith("/") else name == path for path in CRITICAL_PATHS))


def find_verdict(entries, head_sha):
    """The (author, SHA) of a verdict that counts, or None, and why each other verdict does not."""
    ignored = []
    for entry in entries:
        author, association = (entry.get("user") or {}).get("login", "unknown"), entry.get("author_association")
        for sha in VERDICT.findall(entry.get("body") or ""):
            if association not in REVIEWERS:
                ignored.append(f"{sha} by {author}: author association {association} is not one of "
                               f"{', '.join(sorted(REVIEWERS))}")
            elif entry.get("state") == "DISMISSED":
                ignored.append(f"{sha} by {author}: the review was dismissed")
            elif not head_sha.lower().startswith(sha.lower()):
                ignored.append(f"{sha} by {author}: the head commit is now {head_sha[:7]}")
            else:
                return (author, sha.lower()), ignored
    return None, ignored


def check(environment):
    """Whether the pull request passes, and the lines that say why."""
    missing = [name for name in ("PR_NUMBER", "HEAD_SHA", "REPO", "GH_TOKEN") if not environment.get(name)]
    if missing:
        raise GateError(f"missing environment variables: {', '.join(missing)}")
    number, head_sha, repo, token = (environment[name] for name in ("PR_NUMBER", "HEAD_SHA", "REPO", "GH_TOKEN"))
    for name, pattern in (("PR_NUMBER", r"[0-9]+"), ("HEAD_SHA", r"[0-9a-fA-F]{40}"), ("REPO", r"[\w.-]+/[\w.-]+")):
        if not re.fullmatch(pattern, environment[name]):
            raise GateError(f"{name} is malformed")
    root = f"{environment.get('GITHUB_API_URL') or 'https://api.github.com'}/repos/{repo}"

    files = pages(f"{root}/pulls/{number}/files?per_page=100", token)
    issue, _ = request(f"{root}/issues/{number}", token)
    reasons = [f"`{name}`" for name in critical_files(files)]
    if any(label["name"] == LABEL for label in issue["labels"]):
        reasons.append(f"label `{LABEL}`")
    if len(files) >= FILES_LIMIT:
        reasons.append(f"{FILES_LIMIT} or more changed files, more than GitHub lists")
    if not reasons:
        return True, ["Routine PR — no critical review required"]

    entries = (pages(f"{root}/issues/{number}/comments?per_page=100", token)
               + pages(f"{root}/pulls/{number}/reviews?per_page=100", token))
    verdict, ignored = find_verdict(entries, head_sha)
    if verdict:
        return True, [f"Critical review passed: {verdict[0]} approved {verdict[1]}"]
    lines = [f"Waiting for independent cross-provider review: post VERDICT: GO ({head_sha[:7]}) and re-run review-gate",
             "", "Review is required for:", *(f"- {reason}" for reason in reasons)]
    if ignored:
        lines += ["", "Verdicts that do not count:", *(f"- {reason}" for reason in ignored)]
    return False, lines


def main():
    try:
        passed, lines = check(os.environ)
    except Exception as error:  # Fail closed: an answer that cannot be read is never an approval.
        passed, lines = False, [f"review-gate could not check this pull request: {type(error).__name__}: {error}"]
    lines = [" ".join(line.split()) for line in lines]  # A file name may hold a line break, which could start a command.
    print("\n".join(lines))
    if not passed:
        print(f"::error title=review-gate::{lines[0]}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write("\n".join(["### review-gate", "", *lines, ""]))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
