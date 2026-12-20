"""Verify independent review evidence for a commit using protected policy."""

import argparse
from contextlib import chdir
from datetime import datetime
from functools import cache, partial
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_artifacts import GitHubAPI, GitHubRequestError, LIST_SECONDS, pages
from working_policy import PR_FENCE, PR_FENCE_END, commit, paths, pr_test_base, review_required, unique


VERDICT_LINE = re.compile(r"VERDICT:[ \t]+(GO|NO_GO)[ \t]+([0-9a-f]{40})[ \t]*")
UTC_TIME = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_REVIEWERS = Path(__file__).resolve().parents[1] / "review-verdict-reviewers.json"
TRUSTED = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ".github/workflows"
REVIEW_VERDICT_CONTEXT = "review-verdict"
REVIEW_VERDICT_BOT_ID = 368042591


def valid_numeric_id(value):
    return type(value) is int and value > 0


def validate_paths(changed_paths):
    if not isinstance(changed_paths, (list, tuple)) or any(
        not isinstance(path, str)
        or "\0" in path
        or "\\" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        for path in changed_paths
    ):
        raise ValueError("Changed paths must be a list of repository-relative filenames")


def merge_bases(base_sha, head_sha, cwd=None):
    """Return every merge base, failing closed when the histories share no ancestor."""
    command = ["git", "--no-replace-objects", "merge-base", "--all", "--end-of-options", base_sha, head_sha]
    result = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    if result.returncode not in {0, 1}:
        raise subprocess.CalledProcessError(result.returncode, command)
    bases = result.stdout.decode("ascii").splitlines() if result.returncode == 0 else []
    if not bases:
        raise ValueError(f"Base {base_sha} and head {head_sha} share no common ancestor")
    return [commit(sha) for sha in bases]


def changed_paths_for_range(base_sha, head_sha, cwd=None):
    """List paths the pull request changes, like GitHub's three-dot comparison.

    Diffing from each merge base ignores commits that landed on the base branch after
    the head diverged. Unioning every merge base keeps criss-cross histories fail-closed.
    """
    commit(base_sha)
    commit(head_sha)
    changed_paths = {}
    for merge_base in merge_bases(base_sha, head_sha, cwd=cwd):
        # Report both sides of a rename so moving a critical path still requires review.
        output = subprocess.check_output(
            [
                "git", "--no-replace-objects", "diff", "--name-only", "-z", "--no-renames", "--no-relative",
                "--ignore-submodules=none", "--end-of-options", merge_base, head_sha, "--",
            ],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
        )
        changed_paths.update(dict.fromkeys(path.decode("utf-8") for path in paths(output)))
    changed_paths = list(changed_paths)
    validate_paths(changed_paths)
    return changed_paths


def blob_entries_for_paths(sha, target_paths, *, cwd=None):
    """Read the exact tree entries without consulting the working tree."""
    commit(sha)
    validate_paths(target_paths)
    try:
        resolved = subprocess.check_output(
            ["git", "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
        ).decode("ascii").strip()
        if resolved != sha:
            raise ValueError(f"{sha} is not a commit object")
        if not target_paths:
            return {}
        output = subprocess.check_output(
            [
                "git", "--no-replace-objects", "--literal-pathspecs", "ls-tree", "--full-tree", "-z",
                "--end-of-options", sha, "--", *target_paths,
            ],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Git could not read commit or tree {sha}") from error

    entries = dict.fromkeys(target_paths)
    for entry in paths(output):
        metadata, path = entry.decode("utf-8").split("\t", 1)
        mode, object_type, blob_id = metadata.split(" ")
        if path not in entries or entries[path] is not None:
            raise ValueError(f"Unexpected or repeated tree entry {path!r} at {sha}")
        if object_type != "blob":
            raise ValueError(f"Critical path {path!r} at {sha} is {object_type}, not a blob")
        entries[path] = (mode, blob_id)
    return entries


def manifest_versions(path, *, base, head, cwd):
    """Only exempt regular files whose controls match every merge base."""
    versions = []
    for sha in [head, *merge_bases(base, head, cwd=cwd)]:
        entry = blob_entries_for_paths(sha, [path], cwd=cwd)[path]
        if entry is None or entry[0] != "100644":
            return []
        versions.append(subprocess.check_output(
            ["git", "--no-replace-objects", "cat-file", "blob", entry[1]], cwd=cwd, stderr=subprocess.DEVNULL,
        ))
    return versions


def critical_files_unchanged(reviewed_sha, head_sha, critical_paths, *, cwd=None, blob_reader=None):
    if blob_reader is None:
        blob_reader = partial(blob_entries_for_paths, cwd=cwd)

    before = blob_reader(reviewed_sha, critical_paths)
    after = blob_reader(head_sha, critical_paths)
    drifted = [path for path in critical_paths if before[path] != after[path]]
    return not drifted, drifted


def unfenced_verdict_lines(body):
    if not isinstance(body, str):
        return []
    fence = ""
    lines = []
    for line in body.split("\n"):
        line = line.removesuffix("\r")
        if fence:
            closing = PR_FENCE_END.fullmatch(line)
            if closing and closing[1].startswith(fence):
                fence = ""
        elif opener := PR_FENCE.fullmatch(line):
            fence = opener[1] or opener[2]
        elif line.startswith("VERDICT:"):
            lines.append(line)
    return lines


def parse_verdict_lines(lines):
    if len(lines) == 1 and (match := VERDICT_LINE.fullmatch(lines[0])):
        return match.groups()
    return None


def parse_verdict(body):
    return parse_verdict_lines(unfenced_verdict_lines(body))


def range_policy(base, head, cwd):
    versions = cache(partial(manifest_versions, base=base, head=head, cwd=cwd))
    return partial(review_required, manifest_versions=versions)


def classify_paths(changed_paths, review_required_fn):
    critical = [path for path in changed_paths if review_required_fn([path])]
    workflow = any(path == WORKFLOW_PATH or path.startswith(f"{WORKFLOW_PATH}/") for path in changed_paths)
    required = bool(critical or workflow or review_required_fn(changed_paths))
    return required, critical, workflow


def evaluate_review_verdict(
    changed_paths, head_sha, comments, allowed_reviewer_ids, *,
    review_required_fn=review_required, blob_reader=None, cwd=None,
):
    """Evaluate GitHub comments in creation order, using the comment ID to break timestamp ties.

    A comments loader runs only when the changed paths require a review.
    """
    try:
        commit(head_sha)
        validate_paths(changed_paths)
        if not isinstance(allowed_reviewer_ids, (dict, set, frozenset)) or not allowed_reviewer_ids or any(
            not valid_numeric_id(account_id) for account_id in allowed_reviewer_ids
        ):
            raise ValueError("Allowed reviewers must have positive integer account IDs")
        if not callable(comments) and not isinstance(comments, (list, tuple)):
            raise ValueError("Review comments must be a JSON array")
        required, critical_paths, workflow_changed = classify_paths(changed_paths, review_required_fn)
        if not required:
            return True, "No critical paths changed; review verdict not required"
        if callable(comments):
            comments = comments()
            if not isinstance(comments, (list, tuple)):
                raise ValueError("Review comments must be a JSON array")
    except (OSError, ValueError, RecursionError) as error:
        return False, str(error)

    verdicts = []
    for comment in comments:
        user = comment.get("user") if isinstance(comment, dict) else None
        account_id = user.get("id") if isinstance(user, dict) else None
        if not valid_numeric_id(account_id) or account_id not in allowed_reviewer_ids:
            continue
        lines = unfenced_verdict_lines(comment.get("body"))
        if not lines:
            continue
        verdict = parse_verdict_lines(lines)
        if verdict is None:
            verdict = ("AMBIGUOUS" if len(lines) > 1 else "MALFORMED", None)
        decision, target_sha = verdict
        comment_id = comment.get("id")
        try:
            created_at = datetime.strptime(comment.get("created_at"), UTC_TIME)
            if not valid_numeric_id(comment_id):
                raise ValueError("Invalid comment ID")
        except (TypeError, ValueError):
            return False, f"Missing or invalid ordering evidence for review verdict on {head_sha}"
        login = user.get("login")
        reviewer = f"{login!r} (id={account_id})" if isinstance(login, str) and login else f"id={account_id}"
        verdicts.append((created_at, comment_id, decision, target_sha, reviewer))

    if not verdicts:
        return False, f"Missing review verdict for {head_sha} on critical paths {json.dumps(critical_paths)}"
    # A blocking verdict wins if the same comment appears twice with conflicting bodies.
    created_at, comment_id, decision, target_sha, reviewer = max(
        verdicts, key=lambda row: (row[0], row[1], row[2] != "GO")
    )
    source = f"by {reviewer} in comment {comment_id}"
    if decision in {"AMBIGUOUS", "MALFORMED"}:
        return False, f"{decision.capitalize()} review verdict {source} for {head_sha}"
    if decision == "NO_GO":
        return False, f"Review verdict NO_GO {source} for {target_sha} (head {head_sha})"
    if any(row[:2] == (created_at, comment_id) and row[3] != target_sha for row in verdicts):
        return False, f"Conflicting review verdict targets in comment {comment_id} for {head_sha}"
    if target_sha == head_sha:
        return True, f"Review verdict GO {source} for {head_sha}"
    if workflow_changed:
        return False, f"Workflow changes require a GO for exact head {head_sha}; newest GO names {target_sha}"
    if not critical_paths:
        return False, f"Cannot carry forward GO for {target_sha} without identifying the critical paths"

    try:
        unchanged, drifted = critical_files_unchanged(
            target_sha, head_sha, critical_paths, cwd=cwd, blob_reader=blob_reader,
        )
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        return False, f"Cannot carry forward GO for {target_sha} to {head_sha}: {error}"
    if unchanged:
        return True, (
            f"Review verdict GO {source} for {target_sha} carried forward to {head_sha} "
            f"({len(critical_paths)} critical path(s) unchanged)"
        )
    return False, (
        f"Stale review verdict GO for {target_sha}; critical paths changed at {head_sha}: {json.dumps(drifted)}"
    )


def reject_json_constant(_value):
    raise ValueError("Invalid JSON constant in review evidence")


def read_json(raw):
    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_json_constant)


def pull_request_identity(event):
    if not isinstance(event, dict) or not valid_numeric_id(event.get("number")):
        raise ValueError("Missing or invalid pull request number in GitHub event")
    try:
        pr = event["pull_request"]
        return event["number"], commit(pr["base"]["sha"]), commit(pr["head"]["sha"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Missing or invalid pull request base or head in GitHub event") from None


def report_tested_base(event, number, repo):
    """Bind dispatch evidence to the tested merge and the checkout running this policy."""
    def checkout_sha(directory):
        raw = subprocess.check_output(
            ["git", "--no-replace-objects", "rev-parse", "--verify", "HEAD"],
            cwd=directory, stderr=subprocess.DEVNULL,
        )
        return commit(raw.decode("ascii").strip())

    if not os.environ.get("GITHUB_SHA") or os.getenv("TRUSTED_BOOTSTRAP") == "true":
        raise ValueError("Missing protected pull request merge evidence")
    try:
        with chdir(repo or "."):
            tested = pr_test_base(event, checkout_sha("."))
    except KeyError:
        raise ValueError("Missing pull request target in GitHub event") from None
    policy = checkout_sha(TRUSTED)
    print(f"PR #{number} tested base {tested}, live policy {policy}", flush=True)
    return tested, policy


def fetch_rows(api, path, label):
    url = f"{api.repository_url}/{path}?per_page=100"
    for page in pages(url, partial(api.read, seconds=LIST_SECONDS)):
        rows = read_json(page)
        if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"Invalid GitHub {label} page")
        yield from rows


def fetch_review_comments(api, number):
    if not valid_numeric_id(number):
        raise ValueError("Pull request number must be a positive integer")
    try:
        return list(fetch_rows(api, f"issues/{number}/comments", "comments"))
    except (GitHubRequestError, ValueError, RecursionError) as error:
        raise ValueError(f"Could not read GitHub comments for pull request {number}: {error}") from None


def require_live_subject(api, event, binding):
    number, base, head = pull_request_identity(event)
    repo = os.getenv("GITHUB_REPOSITORY")
    try:
        branch = event["repository"]["default_branch"]
        target = event["pull_request"]["base"]
        if (not repo or not api.repository_url.endswith(f"/repos/{repo}")
                or binding != (base, base) or event["repository"]["full_name"] != repo
                or not isinstance(branch, str) or not branch or target["ref"] != branch
                or target["repo"]["full_name"] != repo):
            raise ValueError("Review requires the tested protected base and matching policy")
        pull = read_json(api.read(f"{api.repository_url}/pulls/{number}", seconds=LIST_SECONDS))
        if (not valid_numeric_id(pull["number"]) or pull["number"] != number or pull["state"] != "open"
                or pull["base"]["repo"]["full_name"] != repo or pull["base"]["ref"] != branch
                or pull["base"]["sha"] != base or pull["head"]["sha"] != head):
            raise ValueError("Pull request no longer matches the protected base and exact head")
    except (KeyError, TypeError):
        raise ValueError("Incomplete pull request identity") from None


def latest_native_decision(comments, reviewers):
    """Any later message by a permitted reviewer can withdraw the linked decision."""
    decisions = {}
    edits = set()
    for comment in comments:
        user = comment.get("user")
        author = user.get("id") if isinstance(user, dict) else None
        if not valid_numeric_id(author) or author not in reviewers:
            continue
        key = comment.get("id")
        if not valid_numeric_id(key) or key in decisions:
            raise ValueError("Ambiguous review decision ID")
        try:
            created = datetime.strptime(comment.get("created_at"), UTC_TIME)
            updated = datetime.strptime(comment.get("updated_at"), UTC_TIME)
        except (TypeError, ValueError):
            raise ValueError("Missing review decision time") from None
        if updated < created:
            raise ValueError("Invalid review edit time")
        if updated != created:
            edits.add(updated)
        decisions[key] = updated, comment
    if not decisions:
        raise ValueError("Missing permitted review decision")
    # IDs order creations, but cannot order an edit tied with a new decision.
    latest = max(decisions, key=lambda key: (decisions[key][0], key))
    stamp, decision = decisions[latest]
    if stamp in edits:
        raise ValueError("Edited or ambiguous latest review decision")
    return decision, stamp


def verify_native_status(api, event, comment, created_at):
    """The staged issuer links an exact two-line decision, unlike the current comment gate."""
    number, base, head = pull_request_identity(event)
    repo = os.environ["GITHUB_REPOSITORY"]
    link = f"https://github.com/{repo}/pull/{number}#issuecomment-{comment['id']}"
    if (comment.get("html_url") != link or not isinstance(comment.get("body"), str)
            or not re.fullmatch(rf"VERDICT: GO {head}\r?\nFindings: none(?:\r?\n)?", comment["body"])):
        raise ValueError("Missing, edited or malformed review decision")

    latest = None
    for row in fetch_rows(api, f"commits/{head}/statuses", "statuses"):
        context = row.get("context")
        if not isinstance(context, str) or not context:
            raise ValueError("Missing status context")
        if context.casefold() != REVIEW_VERDICT_CONTEXT:
            continue
        try:
            stamp = datetime.strptime(row.get("created_at"), UTC_TIME)
        except (ValueError, TypeError):
            raise ValueError("Invalid review status creation time") from None
        if not valid_numeric_id(row.get("id")):
            raise ValueError("Invalid review status ID")
        # GitHub lists newest first. Never skip a newer failure or a different producer.
        if latest is None:
            latest = row
            published = stamp
        elif stamp > published or row["id"] >= latest["id"]:
            raise ValueError("Ambiguous review status order")
    if latest is None:
        raise ValueError("Missing review-verdict status")
    creator = latest.get("creator")
    if (not isinstance(creator, dict) or not valid_numeric_id(creator.get("id"))
            or creator["id"] != REVIEW_VERDICT_BOT_ID or creator.get("type") != "Bot"):
        raise ValueError("Wrong review-verdict producer")
    description = latest.get("description")
    if (latest["context"] != REVIEW_VERDICT_CONTEXT or latest.get("state") != "success"
            or latest.get("target_url") != link or published < created_at
            or latest.get("updated_at") != latest["created_at"] or not isinstance(description, str)
            or not re.fullmatch(rf"PR #{number}: GO \(Findings: none\) {head} {base} [0-9a-f]{{16}}", description)):
        raise ValueError("Missing or stale review-verdict GO for the protected subject")


def evaluate_native_snapshot(event, repo, api):
    """Offline evaluation only. A snapshot cannot enforce revocation through merge."""
    try:
        number, base, head = pull_request_identity(event)
        binding = report_tested_base(event, number, repo)
        changed = changed_paths_for_range(base, head, cwd=repo)
        required, _, _ = classify_paths(changed, range_policy(base, head, repo))
        if not required:
            return True, "No critical paths changed; review verdict not required"
        require_live_subject(api, event, binding)
        comments = fetch_review_comments(api, number)
        decision, created = latest_native_decision(comments, load_reviewers(DEFAULT_REVIEWERS))
        verify_native_status(api, event, decision, created)
        require_live_subject(api, event, binding)
    except (OSError, ValueError, RecursionError, subprocess.CalledProcessError) as error:
        return False, str(error)
    return True, "Matching review decision and status at time of read"


def load_reviewers(path=DEFAULT_REVIEWERS):
    try:
        config = read_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"Could not read reviewer configuration: {error}") from error
    if not isinstance(config, dict) or config.keys() != {"schema", "reviewers"}:
        raise ValueError("Reviewer configuration must contain exactly schema and reviewers")
    if type(config["schema"]) is not int or config["schema"] != 1:
        raise ValueError("Reviewer configuration schema must be 1")
    rows = config["reviewers"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Reviewer configuration must contain a nonempty reviewers array")

    reviewers = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.keys() != {"id", "login", "role"}:
            raise ValueError(f"Reviewer row {index} must contain exact fields id, login, role")
        account_id = row["id"]
        if not valid_numeric_id(account_id):
            raise ValueError(f"Reviewer row {index} has invalid numeric account id")
        for field in ("login", "role"):
            value = row[field]
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"Reviewer row {index} has invalid {field}")
        if account_id in reviewers:
            raise ValueError(f"Reviewer row {index} duplicates numeric account id {account_id}")
        reviewers[account_id] = row["login"]
    return reviewers


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--fetch-event", type=Path, help="Fetch comments for the pull request in this event JSON")
    parser.add_argument("--base", help="Base commit SHA")
    parser.add_argument("--head", help="Head commit SHA")
    parser.add_argument("--comments", type=Path, help="File containing the GitHub comments JSON array")
    parser.add_argument("--reviewers", type=Path, help="Trusted reviewers JSON file for offline evidence")
    parser.add_argument(
        "--changed-paths", help="Trusted JSON array of changed paths or a file containing that array"
    )
    parser.add_argument("--repo", type=Path, help="Git repository holding the base, head and reviewed commits")
    args = parser.parse_args(argv)
    if args.fetch_event is None:
        if args.base is None or args.head is None:
            parser.error("--base and --head are required without --fetch-event")
    elif any(value is not None for value in (
        args.base, args.head, args.comments, args.changed_paths, args.reviewers,
    )):
        parser.error("--fetch-event cannot be combined with offline evidence or a reviewer override")
    try:
        if args.fetch_event is not None:
            event = read_json(args.fetch_event.read_bytes())
            number, base, head = pull_request_identity(event)
            if "GITHUB_SHA" in os.environ or os.getenv("GITHUB_ACTIONS") == "true":
                report_tested_base(event, number, args.repo)
            api = GitHubAPI(os.environ.get("GITHUB_REPOSITORY"))
            comments = partial(fetch_review_comments, api, number)
        else:
            base, head = commit(args.base), commit(args.head)
            if args.comments is None:
                raise ValueError("A review comments JSON file is required")
            comments = read_json(args.comments.read_text(encoding="utf-8"))
        reviewers = load_reviewers(args.reviewers or DEFAULT_REVIEWERS)
        if args.changed_paths is None:
            changed_paths = changed_paths_for_range(base, head, cwd=args.repo)
        else:
            evidence = args.changed_paths
            if not evidence.lstrip().startswith("["):
                evidence = Path(evidence).read_text(encoding="utf-8")
            changed_paths = read_json(evidence)
        passed, reason = evaluate_review_verdict(
            changed_paths, head, comments, reviewers, cwd=args.repo,
            review_required_fn=range_policy(base, head, args.repo),
        )
    except subprocess.CalledProcessError:
        passed, reason = False, "Git could not read the changed paths for the requested commit range"
    except (OSError, ValueError, RecursionError) as error:
        passed, reason = False, str(error)
    print(reason, file=sys.stdout if passed else sys.stderr)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
