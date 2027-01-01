"""Publish the public portion of a receiver audit through the deployment recorder App."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fcntl import LOCK_EX, flock
from hashlib import sha256
import json
from math import ceil
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.contracts.release_version import (  # noqa: E402
    CALVER_PATTERN,
    is_calver,
    is_valid_calver_tag,
)

NUMBER = r"(?:0|[1-9][0-9]*)"
APP_VERSION = re.compile(rf"(?:{NUMBER}\.{NUMBER}\.{NUMBER}|{CALVER_PATTERN})")
CANDIDATE_TAG = re.compile(rf"v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER})-rc\.{NUMBER}")
SEMVER_RELEASE_TAG = re.compile(
    rf"v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER})(?:-rc\.{NUMBER})?"
)
RELEASE_TAG = re.compile(
    rf"v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER}(?:-rc\.{NUMBER})?|{CALVER_PATTERN})"
)


CANDIDATE = "release-candidate"
ENVIRONMENTS = ("dev", CANDIDATE, "production")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
ATTEMPT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
HEALTH_RESULTS = ("passed", "failed", "not-checked")
TERMINAL_STATES = ("success", "failure", "error")
OTHER_STATES = ("inactive", "in_progress", "pending", "queued")
PAGINATE = ("--paginate", "--slurp")


class DeploymentRecordError(RuntimeError):
    """A deployment record could not be verified or published."""


class AmbiguousWrite(DeploymentRecordError):
    """The previous write may have succeeded. Reconcile before writing again."""


class RequestNotSent(DeploymentRecordError):
    """The transport proved the request was never sent."""


def matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def is_valid_release_tag(value):
    return type(value) is str and (
        matches(SEMVER_RELEASE_TAG, value)
        or is_valid_calver_tag(value, allow_zero_sequence=False)
    )


def is_valid_app_version(value):
    if type(value) is not str:
        return False
    if re.fullmatch(rf"{NUMBER}\.{NUMBER}\.{NUMBER}", value):
        return True
    return is_calver(value, allow_zero_sequence=False)


@dataclass(frozen=True, slots=True)
class Deployment:
    environment: str
    ref: str
    digest: str
    version: str
    attempt_id: str

    def __post_init__(self):
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS or not matches(COMMIT, self.ref):
            raise ValueError("Expected a deploy environment and a full commit SHA")
        if not matches(DIGEST, self.digest):
            raise ValueError("Expected a full artifact digest")
        if self.environment == CANDIDATE:
            if not matches(CANDIDATE_TAG, self.version):
                raise ValueError("Expected a release-candidate tag")
        elif self.environment == "production":
            if not is_valid_release_tag(self.version):
                raise ValueError("Expected a release tag")
        elif not (
            is_valid_app_version(self.version) or is_valid_release_tag(self.version)
        ):
            raise ValueError("Expected an application version or a release tag")
        if not matches(ATTEMPT_ID, self.attempt_id):
            raise ValueError("Expected a random deployment attempt UUID")


@dataclass(frozen=True, slots=True)
class RollbackRehearsal:
    previous_digest: str
    seconds: int
    health: str
    redeploy_health: str = "not-checked"
    redeployed: Deployment | None = None

    def __post_init__(self):
        if not matches(DIGEST, self.previous_digest):
            raise ValueError("Expected the previous release digest")
        if (type(self.seconds) is not int or self.seconds < 0
                or any(type(value) is not str or value not in HEALTH_RESULTS
                       for value in (self.health, self.redeploy_health))):
            raise ValueError("Expected rollback seconds and a health result")
        if self.redeploy_health != "not-checked" and self.health != "passed":
            raise ValueError("Redeploy requires a verified rollback")
        if self.redeployed is not None:
            deployment_body(self.redeployed)
        if (self.redeploy_health == "passed") != (self.redeployed is not None):
            raise ValueError("Expected the verified redeployment identity")


def rehearse_rollback(candidate, previous_digest, install, ready):
    """Time rollback to readiness, then reinstall and verify the same candidate.

    The receiver holds the deploy lock. ready(digest) verifies both identity and
    readiness. The callbacks return booleans and retain private diagnostics.
    """
    deployment_body(candidate)
    if candidate.environment != CANDIDATE or not matches(DIGEST, previous_digest) or previous_digest == candidate.digest:
        raise ValueError("A candidate rehearsal needs a distinct previous release digest")
    started = monotonic()
    health = "not-checked"
    try:
        if install(previous_digest) is True:
            health = "failed"
            if ready(previous_digest) is True:
                health = "passed"
    except Exception:
        # The receiver owns callback diagnostics. Report only how far the rehearsal got.
        pass
    seconds = ceil(monotonic() - started)
    if health != "passed":
        return RollbackRehearsal(previous_digest, seconds, health)
    try:
        if install(candidate.digest) is True and ready(candidate.digest) is True:
            return RollbackRehearsal(previous_digest, seconds, health, "passed", candidate)
    except Exception:
        pass
    return RollbackRehearsal(previous_digest, seconds, health, "failed")


def deployment_body(deployment):
    if type(deployment) is not Deployment:
        raise ValueError("Expected a validated deployment attempt")
    deployment.__post_init__()
    return {
        "ref": deployment.ref,
        "environment": deployment.environment,
        "auto_merge": False,
        "required_contexts": [],
        "transient_environment": deployment.environment == CANDIDATE,
        "production_environment": deployment.environment == "production",
        "payload": {"digest": deployment.digest, "version": deployment.version, "attempt_id": deployment.attempt_id},
    }


@contextmanager
def locked_audit(audit_path):
    """Lock the receiver audit inode while working on the separate publisher journal."""
    try:
        audit_path = Path(audit_path).resolve(strict=True)
        with audit_path.open("rb") as audit:
            flock(audit, LOCK_EX)
            yield audit
    except OSError:
        pass
    else:
        return
    raise DeploymentRecordError("Could not lock the deploy audit or access the publisher journal")


def publisher_journal_path(audit_path):
    return audit_path.with_name(f"{audit_path.name}.publisher-journal")


def journal_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def validate_journal_attempt(attempt_id, entry):
    if not isinstance(entry, dict) or set(entry) - {"deployment", "create", "status"} or len(entry) < 2:
        raise ValueError
    body = entry["deployment"]
    payload = body["payload"]
    deployment = Deployment(body["environment"], body["ref"], payload["digest"], payload["version"], attempt_id)
    if journal_json(body) != journal_json(deployment_body(deployment)):
        raise ValueError
    for operation in entry.keys() - {"deployment"}:
        intent = entry[operation]
        fields = {"pending"} if operation == "create" else {"pending", "id", "outcome", "rehearsal"}
        if "confirmed_id" in intent:
            fields.add("confirmed_id")
            if type(intent["confirmed_id"]) is not int or intent["confirmed_id"] <= 0 or intent["pending"]:
                raise ValueError
        if set(intent) != fields or type(intent["pending"]) is not bool:
            raise ValueError
    if "status" in entry:
        status = entry["status"]
        if type(status["id"]) is not int or status["id"] <= 0:
            raise ValueError
        if entry.get("create", {}).get("confirmed_id", status["id"]) != status["id"]:
            raise ValueError
        rehearsal = status["rehearsal"]
        if rehearsal is not None:
            if not isinstance(rehearsal, dict):
                raise ValueError
            fields = dict(rehearsal)
            if fields.get("redeployed") is not None:
                fields["redeployed"] = Deployment(**fields["redeployed"])
            rehearsal = RollbackRehearsal(**fields)
        status_body(deployment, status["outcome"], rehearsal)


def load_journal(path):
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return {}
    checksum, _, payload = contents.partition(b"\n")
    if checksum != sha256(payload).hexdigest().encode("ascii"):
        raise DeploymentRecordError("Publisher journal integrity check failed")
    try:
        journal = json.loads(payload)
        if not isinstance(journal, dict) or not journal or journal_json(journal) != payload:
            raise ValueError
        for attempt_id, entry in journal.items():
            validate_journal_attempt(attempt_id, entry)
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    else:
        return journal
    raise DeploymentRecordError("Invalid publisher journal intent")


def save_journal(path, journal):
    payload = journal_json(journal)
    contents = sha256(payload).hexdigest().encode("ascii") + b"\n" + payload
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
            temporary = Path(output.name)
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        os.fsync(directory)
    finally:
        os.close(directory)
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_intent(journal, artifact, operation, fields):
    attempt_id = artifact["payload"]["attempt_id"]
    attempt = journal.setdefault(attempt_id, {"deployment": artifact})
    intent = attempt.setdefault(operation, {"pending": False, **fields})
    if attempt["deployment"] != artifact or any(intent[key] != value for key, value in fields.items()):
        raise DeploymentRecordError("Deployment attempt has a conflicting write in the publisher journal")
    if operation == "status" and attempt.get("create", {}).get("confirmed_id", fields["id"]) != fields["id"]:
        raise DeploymentRecordError("Deployment ID changed for this attempt")
    return intent


def confirm_write(journal_path, journal, intent, recorded_id):
    if "confirmed_id" not in intent:
        intent.update(pending=False, confirmed_id=recorded_id)
        save_journal(journal_path, journal)
    elif intent["confirmed_id"] != recorded_id:
        raise DeploymentRecordError("GitHub record ID changed for this attempt")
    return recorded_id


def publish_write(journal_path, journal, intent, github, route, operation, body):
    if intent["pending"] or "confirmed_id" in intent:
        raise AmbiguousWrite("GitHub deployment write is still awaiting confirmation")
    intent["pending"] = True
    try:
        save_journal(journal_path, journal)
    except OSError:
        # A directory sync can fail after replacement. Still under the audit
        # lock, release only our visible reservation before leaving without a POST.
        if load_journal(journal_path) == journal:
            intent["pending"] = False
            save_journal(journal_path, journal)
        raise
    try:
        return github_request(github, route, operation, body=body)
    except RequestNotSent:
        intent["pending"] = False
        save_journal(journal_path, journal)
        raise


def github_request(github, route, operation, *options, body=None):
    not_sent = False
    try:
        if body is None:
            return github(route, operation, *options)
        return github(route, operation, body=body)
    except RequestNotSent:
        not_sent = True
    except Exception:
        # The publisher owns transport diagnostics. Never attach them to a public error.
        pass
    if body is not None:
        if not_sent:
            raise RequestNotSent("GitHub deployment write was not sent")
        raise AmbiguousWrite("GitHub deployment write was not confirmed")
    raise DeploymentRecordError("Could not read GitHub deployment evidence")


def github_rows(github, route, operation):
    pages = github_request(github, route, operation, *PAGINATE)
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise DeploymentRecordError("Unexpected GitHub deployment history")
    for page in pages:
        for row in page:
            if not isinstance(row, dict):
                raise DeploymentRecordError("Unexpected GitHub deployment history")
            yield row


def github_payload(row):
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return None
    return payload if isinstance(payload, dict) else None


def matching_deployment(row, body):
    return (
        isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
        and row.get("sha") == body["ref"] and row.get("environment") == body["environment"]
        and github_payload(row) == body["payload"]
    )


def verify_release_tag(deployment, github):
    """Require an immutable annotated tag in refs/tags/ pointing directly to deployment.ref."""
    if deployment.environment == "dev" and not is_valid_release_tag(deployment.version):
        return
    if not is_valid_release_tag(deployment.version):
        raise ValueError("Expected a release tag")
    tag = deployment.version
    ref_row = github_request(github, f"git/ref/tags/{tag}", "tag-ref-read")
    target = ref_row.get("object") if isinstance(ref_row, dict) else None
    if not isinstance(ref_row, dict) or ref_row.get("ref") != f"refs/tags/{tag}" or not isinstance(target, dict):
        raise DeploymentRecordError("Missing or invalid immutable release tag ref on GitHub")
    tag_sha = target.get("sha")
    if target.get("type") != "tag" or not matches(COMMIT, tag_sha):
        raise DeploymentRecordError("Release tag must be an immutable annotated tag")
    tag_object = github_request(github, f"git/tags/{tag_sha}", "tag-object-read")
    peeled = tag_object.get("object") if isinstance(tag_object, dict) else None
    if (not isinstance(tag_object, dict) or tag_object.get("sha") != tag_sha
            or tag_object.get("tag") != tag or not isinstance(peeled, dict)
            or peeled.get("type") != "commit" or peeled.get("sha") != deployment.ref):
        raise DeploymentRecordError("Immutable annotated tag does not point to the target commit")


def create_deployment(deployment, github, *, audit_path):
    """Create or recover the GitHub row for an attempt with a durable journal intent."""
    body = deployment_body(deployment)
    route = f"deployments?environment={body['environment']}&sha={body['ref']}"
    attempt_id = body["payload"]["attempt_id"]
    with locked_audit(audit_path) as audit:
        journal_path = publisher_journal_path(Path(audit.name))
        journal = load_journal(journal_path)
        intent = write_intent(journal, body, "create", {})
        verify_release_tag(deployment, github)
        found = None
        for row in github_rows(github, route, "deployments-read"):
            payload = github_payload(row)
            if payload is None or payload.get("attempt_id") != attempt_id:
                continue
            if found is not None or not matching_deployment(row, body):
                raise DeploymentRecordError("GitHub has conflicting rows for this deployment attempt")
            found = row["id"]
        status = journal[attempt_id].get("status")
        if status and found != status["id"]:
            raise DeploymentRecordError("GitHub deployment history does not match the recorded status")
        if found is None:
            row = publish_write(journal_path, journal, intent, github, "deployments", "deployment-write", body)
            if not matching_deployment(row, body):
                raise AmbiguousWrite("GitHub did not confirm the deployment attempt")
            found = row["id"]
        return confirm_write(journal_path, journal, intent, found)


def status_body(deployment, outcome, rehearsal):
    if type(outcome) is not str or outcome not in ("success", "failure"):
        raise ValueError("Expected a terminal deploy outcome")
    description = "Deploy gate passed" if outcome == "success" else "Deploy gate failed"
    if deployment.environment == CANDIDATE:
        if rehearsal is None and outcome == "failure":
            description = "rollback=not-run"
        else:
            if type(rehearsal) is not RollbackRehearsal:
                raise ValueError("Candidate success requires a healthy rollback to the previous release")
            rehearsal.__post_init__()
            if (rehearsal.previous_digest == deployment.digest
                    or (rehearsal.redeployed is not None and rehearsal.redeployed != deployment)
                    or (outcome == "success" and rehearsal.redeploy_health != "passed")):
                raise ValueError("Candidate success requires a healthy rollback and same-candidate redeploy")
            description = (f"rollback={rehearsal.previous_digest} seconds={rehearsal.seconds} "
                           f"health={rehearsal.health} redeploy={rehearsal.redeploy_health}")
    elif rehearsal is not None:
        raise ValueError("Rollback rehearsal evidence is for a release candidate")
    if len(description) > 140:
        raise ValueError("Rollback evidence exceeds the deployment status description limit")
    return {"state": outcome, "description": description, "environment": deployment.environment,
            "auto_inactive": outcome == "success"}


def confirms_status(row, body):
    return (isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
            and all(row.get(key) == body[key] for key in ("state", "description", "environment")))


def terminal_status(github, route, body):
    confirmed = None
    newer_activity = False
    for status in github_rows(github, f"{route}?per_page=100", "status-read"):
        state = status.get("state")
        if state in TERMINAL_STATES:
            if newer_activity:
                raise DeploymentRecordError("GitHub deployment has resumed after its terminal status")
            if confirmed is not None or not confirms_status(status, body):
                raise DeploymentRecordError("GitHub deployment already has a different terminal status or duplicates")
            confirmed = status["id"]
        elif state not in OTHER_STATES:
            raise DeploymentRecordError("Unexpected GitHub deployment status")
        elif confirmed is None and state != "inactive":
            # History is newest first. A later deployment can inactivate a completed one.
            newer_activity = True
    return confirmed


def record_status(deployment, recorded_id, outcome, github, *, audit_path, rehearsal=None):
    """Write a terminal status to the exact deployment, or verify a prior write on retry."""
    artifact = deployment_body(deployment)
    body = status_body(deployment, outcome, rehearsal)
    if type(recorded_id) is not int or recorded_id <= 0:
        raise ValueError("Expected a GitHub deployment ID")
    route = f"deployments/{recorded_id}"
    with locked_audit(audit_path) as audit:
        journal_path = publisher_journal_path(Path(audit.name))
        journal = load_journal(journal_path)
        fields = {"id": recorded_id, "outcome": outcome, "rehearsal": None if rehearsal is None else asdict(rehearsal)}
        intent = write_intent(journal, artifact, "status", fields)
        verify_release_tag(deployment, github)
        row = github_request(github, route, "deployment-read")
        if not matching_deployment(row, artifact) or row["id"] != recorded_id:
            raise DeploymentRecordError("GitHub deployment did not match the receiver's artifact")

        statuses = f"{route}/statuses"
        confirmed = terminal_status(github, statuses, body)
        if confirmed is None:
            written = publish_write(journal_path, journal, intent, github, statuses, "status-write", body)
            if not confirms_status(written, body):
                raise AmbiguousWrite("GitHub did not confirm the deployment status")
            confirmed = terminal_status(github, statuses, body)
            if confirmed != written["id"]:
                raise AmbiguousWrite("GitHub deployment status readback did not confirm the write")
        return confirm_write(journal_path, journal, intent, confirmed)


@dataclass(frozen=True, slots=True)
class ReceiverOutcome:
    """The receiver's terminal audit projection, excluding private diagnostics."""

    deployment: Deployment
    outcome: str
    health: str
    rehearsal: RollbackRehearsal | None = None


def publish_outcome(deployment, github, *, audit_path, read_outcome):
    """Publish a completed receiver attempt and return the two verified GitHub IDs.

    The receiver supplies read_outcome(audit, attempt_id) for its private audit
    format. It must select a unique final result and use public manifest digests.
    Replay reads the same immutable result without running the deployment again.
    """
    deployment_body(deployment)
    with locked_audit(audit_path) as audit:
        try:
            result = read_outcome(audit, deployment.attempt_id)
        except Exception:
            result = None
    if (type(result) is not ReceiverOutcome or type(result.deployment) is not Deployment
            or result.deployment != deployment):
        raise DeploymentRecordError("Missing or mismatched receiver outcome")
    if type(result.health) is not str or result.health not in HEALTH_RESULTS:
        raise DeploymentRecordError("Missing or invalid receiver health")
    if type(result.outcome) is not str or result.outcome not in ("success", "failure"):
        raise DeploymentRecordError("Missing or invalid receiver decision")
    outcome = result.outcome if result.health == "passed" else "failure"
    status_body(deployment, outcome, result.rehearsal)
    recorded_id = create_deployment(deployment, github, audit_path=audit_path)
    status_id = record_status(deployment, recorded_id, outcome, github,
                              audit_path=audit_path, rehearsal=result.rehearsal)
    return recorded_id, status_id
