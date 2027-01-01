"""Exercise the deploy records through the publisher's GitHub request interface."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from fcntl import LOCK_EX, LOCK_NB
from hashlib import sha256
import json
import os
import stat
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from scripts import deployment_records as records


REF = "a" * 40
TAG_SHA = "e" * 40
OTHER_REF = "f" * 40
DIGEST = "sha256:" + "b" * 64
PREVIOUS = "sha256:" + "c" * 64
DIAGNOSTIC = "private-receiver-diagnostic"
ATTEMPT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_ATTEMPT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
STATUS_READ = call("deployments/17/statuses?per_page=100", "status-read", "--paginate", "--slurp")


@pytest.fixture
def audit_path(tmp_path):
    audit = tmp_path / "audit.jsonl"
    audit.write_text(json.dumps({"receiver_output": DIAGNOSTIC}) + "\n")
    return audit


def status_row(body):
    return {**body, "id": 31}


def deployment_row(environment, version, digest=DIGEST, *, row_id=17, attempt_id=ATTEMPT):
    return {
        "id": row_id, "sha": REF, "environment": environment,
        "payload": {"digest": digest, "version": version, "attempt_id": attempt_id},
    }


def tag_reads(tag, *, commit=REF, tag_sha=TAG_SHA):
    return [
        {"ref": f"refs/tags/{tag}", "object": {"type": "tag", "sha": tag_sha}},
        {"sha": tag_sha, "tag": tag, "object": {"type": "commit", "sha": commit}},
    ]


def tag_read_calls(tag, *, tag_sha=TAG_SHA):
    return [
        call(f"git/ref/tags/{tag}", "tag-ref-read"),
        call(f"git/tags/{tag_sha}", "tag-object-read"),
    ]


@pytest.mark.parametrize(("environment", "version", "transient", "production"), [
    ("dev", "1.2.3", False, False),
    ("release-candidate", "v1.2.3-rc.1", True, False),
    ("production", "v1.2.3", False, True),
])
def test_deployment_creates_a_distinct_row_with_the_exact_artifact(audit_path, environment, version, transient, production):
    deployment = records.Deployment(environment, REF, DIGEST, version, ATTEMPT)
    other = records.Deployment(environment, REF, DIGEST, version, OTHER_ATTEMPT)
    first_row = deployment_row(environment, version)
    second_row = deployment_row(environment, version, row_id=18, attempt_id=OTHER_ATTEMPT)
    tag_responses = tag_reads(version) if version.startswith("v") else []
    tag_calls = tag_read_calls(version) if version.startswith("v") else []
    github = Mock(side_effect=[*tag_responses, [[]], first_row, *tag_responses, [[first_row]], second_row])

    assert records.create_deployment(deployment, github, audit_path=audit_path) == 17
    assert records.create_deployment(other, github, audit_path=audit_path) == 18
    body = {
        "ref": REF, "environment": environment, "auto_merge": False, "required_contexts": [],
        "transient_environment": transient, "production_environment": production,
    }
    look_up = call(f"deployments?environment={environment}&sha={REF}", "deployments-read", "--paginate", "--slurp")
    assert github.call_args_list == [
        *tag_calls, look_up, call("deployments", "deployment-write", body={**body, "payload": first_row["payload"]}),
        *tag_calls, look_up, call("deployments", "deployment-write", body={**body, "payload": second_row["payload"]}),
    ]


@pytest.mark.parametrize("environment", ["dev", "release-candidate", "production"])
def test_failed_gate_records_failure_on_its_own_deployment(audit_path, environment):
    version = {"dev": "1.2.3", "release-candidate": "v1.2.3-rc.1", "production": "v1.2.3"}[environment]
    deployment = records.Deployment(environment, REF, DIGEST, version, ATTEMPT)
    description = "rollback=not-run" if environment == "release-candidate" else "Deploy gate failed"
    status = {"state": "failure", "description": description, "environment": environment}
    tag_responses = tag_reads(version) if version.startswith("v") else []
    tag_calls = tag_read_calls(version) if version.startswith("v") else []
    github = Mock(side_effect=[
        *tag_responses, deployment_row(environment, version), [[]], status_row(status), [[status_row(status)]],
    ])

    records.record_status(deployment, 17, "failure", github, audit_path=audit_path)

    assert github.call_args_list == [
        *tag_calls,
        call("deployments/17", "deployment-read"),
        STATUS_READ,
        call("deployments/17/statuses", "status-write", body={**status, "auto_inactive": False}),
        STATUS_READ,
    ]


@pytest.mark.parametrize(("installed", "ready", "health", "outcome"), [
    (True, True, "passed", "success"),
    (True, False, "failed", "failure"),
    (False, False, "not-checked", "failure"),
])
def test_candidate_rehearsal_records_previous_digest_elapsed_seconds_and_readiness(
    audit_path, monkeypatch, installed, ready, health, outcome,
):
    deployment = records.Deployment("release-candidate", REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    receiver = Mock()
    receiver.install.return_value = installed
    receiver.ready.return_value = ready
    monkeypatch.setattr(records, "monotonic", Mock(side_effect=[100, 102.25]))
    rehearsal = records.rehearse_rollback(deployment, PREVIOUS, receiver.install, receiver.ready)
    redeploy = "passed" if ready else "not-checked"
    status = {"state": outcome, "environment": deployment.environment,
              "description": f"rollback={PREVIOUS} seconds=3 health={health} redeploy={redeploy}"}
    row = deployment_row("release-candidate", deployment.version)
    github = Mock(side_effect=[*tag_reads(deployment.version), row, [[]], status_row(status), [[status_row(status)]]])

    records.record_status(deployment, 17, outcome, github, audit_path=audit_path, rehearsal=rehearsal)

    expected = [call.install(PREVIOUS), call.ready(PREVIOUS)] if installed else [call.install(PREVIOUS)]
    if ready:
        expected += [call.install(DIGEST), call.ready(DIGEST)]
    assert receiver.mock_calls == expected
    github.assert_any_call("deployments/17/statuses", "status-write", body={
        **status, "auto_inactive": outcome == "success",
    })


def test_candidate_success_requires_a_healthy_rollback_to_a_distinct_digest(audit_path):
    deployment = records.Deployment("release-candidate", REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    github = Mock()
    for rehearsal in (
        None, records.RollbackRehearsal(DIGEST, 0, "passed", "passed", deployment),
        records.RollbackRehearsal(PREVIOUS, 3, "failed"),
        records.RollbackRehearsal(PREVIOUS, 3, "passed"),
        records.RollbackRehearsal(PREVIOUS, 3, "passed", "passed", replace(deployment, attempt_id=OTHER_ATTEMPT)),
        records.RollbackRehearsal(PREVIOUS, 3, "passed", "passed", replace(deployment, digest="sha256:" + "d" * 64)),
    ):
        with pytest.raises(ValueError, match="Candidate success requires a healthy rollback"):
            records.record_status(deployment, 17, "success", github, audit_path=audit_path, rehearsal=rehearsal)
    receiver = Mock()
    with pytest.raises(ValueError, match="distinct previous release digest"):
        records.rehearse_rollback(deployment, DIGEST, receiver.install, receiver.ready)
    github.assert_not_called()
    assert receiver.mock_calls == []


def test_status_retry_reads_back_the_write_without_posting_again(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    row = deployment_row("dev", "1.2.3")
    status = {"state": "success", "description": "Deploy gate passed", "environment": "dev"}
    github = Mock(side_effect=[
        row, [[]], TimeoutError(DIAGNOSTIC), row, [[]], row, [[{"state": "inactive"}], [status_row(status)]],
    ])

    with pytest.raises(records.AmbiguousWrite, match="write was not confirmed") as refusal:
        records.record_status(deployment, 17, "success", github, audit_path=audit_path)
    assert DIAGNOSTIC not in str(refusal.value)
    assert refusal.value.__context__ is None
    with pytest.raises(records.AmbiguousWrite, match="awaiting confirmation"):
        records.record_status(deployment, 17, "success", github, audit_path=audit_path)
    records.record_status(deployment, 17, "success", github, audit_path=audit_path)

    reads = [call("deployments/17", "deployment-read"), STATUS_READ]
    post = call("deployments/17/statuses", "status-write", body={**status, "auto_inactive": True})
    assert github.call_args_list == [*reads, post, *reads, *reads]


def test_status_refuses_an_id_for_another_artifact_and_preserves_a_recorded_outcome(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    wrong_artifact = Mock(return_value=deployment_row("dev", "1.2.3", PREVIOUS))
    with pytest.raises(RuntimeError, match="did not match the receiver's artifact"):
        records.record_status(deployment, 17, "failure", wrong_artifact, audit_path=audit_path)
    wrong_artifact.assert_called_once_with("deployments/17", "deployment-read")

    changed_outcome = Mock(side_effect=[
        deployment_row("dev", "1.2.3"), [
            [status_row({"state": "failure", "description": "Deploy gate failed", "environment": "dev"})],
            [status_row({"state": "success", "description": "Deploy gate passed", "environment": "dev"})],
        ],
    ])
    with pytest.raises(RuntimeError, match="already has a different terminal status"):
        records.record_status(deployment, 17, "failure", changed_outcome, audit_path=audit_path)
    assert changed_outcome.call_args == STATUS_READ


def test_public_requests_reject_private_receiver_values_without_echoing_them(audit_path):
    github = Mock()
    values = {
        "environment": "release-candidate", "ref": REF, "digest": DIGEST, "version": "v1.2.3-rc.1", "attempt_id": ATTEMPT,
    }
    for field in values:
        with pytest.raises(ValueError) as refusal:
            records.create_deployment(records.Deployment(**{**values, field: DIAGNOSTIC}), github, audit_path=audit_path)
        assert DIAGNOSTIC not in str(refusal.value)

    deployment = records.Deployment(**values)
    inputs = [
        {"recorded_id": DIAGNOSTIC, "outcome": "failure"},
        {"recorded_id": 17, "outcome": DIAGNOSTIC},
        {"recorded_id": 17, "outcome": "failure", "rehearsal": {"health": DIAGNOSTIC}},
    ]
    for entry in inputs:
        with pytest.raises(ValueError) as refusal:
            records.record_status(deployment, github=github, audit_path=audit_path, **entry)
        assert DIAGNOSTIC not in str(refusal.value)

    for fields in ((DIAGNOSTIC, 3, "passed"), (PREVIOUS, DIAGNOSTIC, "passed"), (PREVIOUS, 3, DIAGNOSTIC)):
        with pytest.raises(ValueError) as refusal:
            records.RollbackRehearsal(*fields)
        assert DIAGNOSTIC not in str(refusal.value)
    github.assert_not_called()


def test_write_boundary_rejects_an_audit_object_and_a_modified_digest(audit_path):
    malformed = SimpleNamespace(
        environment="dev", ref=REF, digest=DIAGNOSTIC, version="1.2.3", attempt_id=ATTEMPT,
        payload={"diagnostics": DIAGNOSTIC},
    )
    github = Mock()
    with pytest.raises(ValueError, match="validated deployment attempt"):
        records.create_deployment(malformed, github, audit_path=audit_path)

    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    object.__setattr__(deployment, "digest", DIAGNOSTIC)
    with pytest.raises(ValueError, match="full artifact digest"):
        records.record_status(deployment, 17, "failure", github, audit_path=audit_path)
    github.assert_not_called()


@pytest.mark.parametrize(("callback", "health"), [("install", "not-checked"), ("ready", "failed")])
def test_callback_exceptions_produce_timed_candidate_failure_without_diagnostics(audit_path, monkeypatch, callback, health):
    deployment = records.Deployment("release-candidate", REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    receiver = Mock()
    receiver.install.return_value = True
    receiver.ready.return_value = True
    getattr(receiver, callback).side_effect = RuntimeError(DIAGNOSTIC)
    monkeypatch.setattr(records, "monotonic", Mock(side_effect=[100, 102.25]))
    rehearsal = records.rehearse_rollback(deployment, PREVIOUS, receiver.install, receiver.ready)
    assert rehearsal == records.RollbackRehearsal(PREVIOUS, 3, health)
    if callback == "install":
        receiver.ready.assert_not_called()

    status = {"state": "failure", "environment": deployment.environment,
              "description": f"rollback={PREVIOUS} seconds=3 health={health} redeploy=not-checked"}
    row = deployment_row("release-candidate", deployment.version)
    github = Mock(side_effect=[*tag_reads(deployment.version), row, [[]], status_row(status), [[status_row(status)]]])
    with pytest.raises(ValueError, match="Candidate success requires a healthy rollback"):
        records.record_status(deployment, 17, "success", github, audit_path=audit_path, rehearsal=rehearsal)
    github.assert_not_called()
    records.record_status(deployment, 17, "failure", github, audit_path=audit_path, rehearsal=rehearsal)
    github.assert_any_call("deployments/17/statuses", "status-write", body={**status, "auto_inactive": False})


def test_create_reply_loss_reconciles_the_durable_attempt_id(audit_path, monkeypatch):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    row = deployment_row("dev", "1.2.3")
    row["payload"] = json.dumps(row["payload"])
    old = deployment_row("dev", "1.2.3", row_id=16, attempt_id=OTHER_ATTEMPT)
    look_up = call(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")
    intent_at_post = []
    publication = []
    fsync = os.fsync
    journal_path = records.publisher_journal_path(audit_path)

    def observe_sync(descriptor):
        synced = os.fstat(descriptor)
        fsync(descriptor)
        publication.append(("sync", synced))

    monkeypatch.setattr(records.os, "fsync", observe_sync)

    def lose_reply(route, operation, *options, body=None):
        if body is None:
            return [[old]]
        publication.append(("post", None))
        marker = records.load_journal(journal_path)[ATTEMPT]
        intent_at_post.append((marker, body))
        raise TimeoutError(DIAGNOSTIC)

    first = Mock(side_effect=lose_reply)
    with pytest.raises(records.AmbiguousWrite, match="write was not confirmed") as refusal:
        records.create_deployment(deployment, first, audit_path=audit_path)
    assert DIAGNOSTIC not in str(refusal.value)
    assert refusal.value.__context__ is None
    [(marker, posted)] = intent_at_post
    assert marker == {"deployment": posted, "create": {"pending": True}}
    assert posted["payload"]["attempt_id"] == ATTEMPT
    assert [operation for operation, _ in publication] == ["sync", "sync", "post"]
    assert os.path.samestat(publication[0][1], journal_path.stat())
    assert os.path.samestat(publication[1][1], journal_path.parent.stat())

    # The first read after the interruption can still omit the accepted deployment.
    retry = Mock(side_effect=[[[old]], [[old], [row]]])
    with pytest.raises(records.AmbiguousWrite, match="awaiting confirmation"):
        records.create_deployment(deployment, retry, audit_path=audit_path)
    assert records.create_deployment(deployment, retry, audit_path=audit_path) == 17
    assert retry.call_args_list == [look_up, look_up]


def test_audit_sync_failure_stops_the_post(audit_path, monkeypatch):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    github = Mock(return_value=[[]])
    monkeypatch.setattr(records.os, "fsync", Mock(side_effect=OSError(DIAGNOSTIC)))

    with pytest.raises(records.DeploymentRecordError, match="Could not lock the deploy audit or access") as refusal:
        records.create_deployment(deployment, github, audit_path=audit_path)

    assert DIAGNOSTIC not in str(refusal.value)
    github.assert_called_once_with(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")


def test_publisher_directory_sync_failure_stops_the_post(audit_path, monkeypatch):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    github = Mock(return_value=[[]])
    fsync = os.fsync

    def fail_directory_sync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(DIAGNOSTIC)
        fsync(descriptor)

    monkeypatch.setattr(records.os, "fsync", fail_directory_sync)
    with pytest.raises(records.DeploymentRecordError, match="Could not lock the deploy audit or access"):
        records.create_deployment(deployment, github, audit_path=audit_path)
    assert github.call_args_list == [
        call(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp"),
    ]


@pytest.mark.parametrize("receiver_appended", [False, True])
@pytest.mark.parametrize("cut", [1, 8, 100, -1])
def test_torn_audit_intent_preserves_committed_intents_and_allows_later_publication(
    audit_path, monkeypatch, receiver_appended, cut,
):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    other = records.Deployment("dev", REF, DIGEST, "1.2.3", OTHER_ATTEMPT)
    first = Mock(side_effect=[[[]], TimeoutError(DIAGNOSTIC)])
    audit_bytes = audit_path.read_bytes()
    with pytest.raises(records.AmbiguousWrite):
        records.create_deployment(deployment, first, audit_path=audit_path)

    journal = records.publisher_journal_path(audit_path)
    committed = journal.read_bytes()
    abandoned = journal.with_name(f".{journal.name}.interrupted")

    def interrupt_replace(temporary, destination):
        abandoned.write_bytes(temporary.read_bytes()[:cut])
        raise OSError("publication interrupted before replacing the journal")

    look_up = call(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")
    interrupted = Mock(return_value=[[]])
    with monkeypatch.context() as patch:
        patch.setattr(records.os, "replace", interrupt_replace)
        with pytest.raises(records.DeploymentRecordError, match="Could not lock the deploy audit or access"):
            records.create_deployment(other, interrupted, audit_path=audit_path)
    assert interrupted.call_args_list == [look_up]
    assert journal.read_bytes() == committed
    assert abandoned.is_file()

    receiver_row = b' \t{"receiver":{"outcome":"passed"}}\n'
    if receiver_appended:
        with audit_path.open("ab") as audit:
            audit.write(receiver_row)
        audit_bytes += receiver_row
    rows = [json.loads(line) for line in audit_path.read_bytes().splitlines()]
    assert rows == [{"receiver_output": DIAGNOSTIC}] + ([{"receiver": {"outcome": "passed"}}] if receiver_appended else [])

    second = Mock(side_effect=[[[]], deployment_row("dev", "1.2.3", row_id=18, attempt_id=OTHER_ATTEMPT)])
    assert records.create_deployment(other, second, audit_path=audit_path) == 18
    assert audit_path.read_bytes() == audit_bytes
    assert second.call_args_list[0] == look_up

    retry = Mock(return_value=[[]])
    with pytest.raises(records.AmbiguousWrite, match="awaiting confirmation"):
        records.create_deployment(deployment, retry, audit_path=audit_path)
    assert retry.call_args_list == [look_up]


def test_complete_intent_remains_reserved_without_a_trailing_newline(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    first = Mock(side_effect=[[[]], TimeoutError(DIAGNOSTIC)])
    with pytest.raises(records.AmbiguousWrite):
        records.create_deployment(deployment, first, audit_path=audit_path)
    assert records.publisher_journal_path(audit_path).read_bytes().endswith(b"}")
    github = Mock(return_value=[[]])

    with pytest.raises(records.AmbiguousWrite, match="awaiting confirmation"):
        records.create_deployment(deployment, github, audit_path=audit_path)

    github.assert_called_once_with(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")


def test_complete_corrupt_intent_is_refused(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    first = Mock(side_effect=[[[]], TimeoutError(DIAGNOSTIC)])
    with pytest.raises(records.AmbiguousWrite):
        records.create_deployment(deployment, first, audit_path=audit_path)
    journal = records.publisher_journal_path(audit_path)
    checksum, _, payload = journal.read_bytes().partition(b"\n")
    changed = payload.replace(ATTEMPT.encode("ascii"), OTHER_ATTEMPT.encode("ascii"), 1)
    github = Mock()
    for contents, message in (
        (checksum + b"\n" + payload[:-1], "integrity check failed"),
        (checksum + b"\n" + changed, "integrity check failed"),
        (sha256(changed).hexdigest().encode("ascii") + b"\n" + changed, "Invalid publisher journal intent"),
    ):
        journal.write_bytes(contents)
        with pytest.raises(records.DeploymentRecordError, match=message):
            records.create_deployment(deployment, github, audit_path=audit_path)
    github.assert_not_called()


def test_inconsistent_status_in_another_attempt_is_refused_before_transport(audit_path):
    candidate = records.Deployment("release-candidate", REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    rehearsal = records.RollbackRehearsal(PREVIOUS, 3, "passed", "passed", candidate)
    first = Mock(side_effect=[
        *tag_reads(candidate.version), deployment_row("release-candidate", candidate.version), [[]], TimeoutError(DIAGNOSTIC),
    ])
    with pytest.raises(records.AmbiguousWrite):
        records.record_status(candidate, 17, "success", first, audit_path=audit_path, rehearsal=rehearsal)

    path = records.publisher_journal_path(audit_path)
    journal = records.load_journal(path)
    journal[ATTEMPT]["status"]["rehearsal"]["health"] = "failed"
    records.save_journal(path, journal)
    other = records.Deployment("dev", REF, DIGEST, "1.2.3", OTHER_ATTEMPT)
    github = Mock()
    with pytest.raises(records.DeploymentRecordError, match="Invalid publisher journal intent"):
        records.create_deployment(other, github, audit_path=audit_path)
    github.assert_not_called()


def publication_case(audit_path, operation):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    row = deployment_row("dev", "1.2.3")
    if operation == "create":
        def publish(github):
            return records.create_deployment(deployment, github, audit_path=audit_path)

        reads = [[[]]]
        expected = [row]
        read_calls = [call(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")]
        route = "deployments"
        action = "deployment-write"
    else:
        def publish(github):
            return records.record_status(deployment, 17, "success", github, audit_path=audit_path)

        reads = [row, [[]]]
        status = status_row({"state": "success", "description": "Deploy gate passed", "environment": "dev"})
        expected = [status, [[status]]]
        read_calls = [call("deployments/17", "deployment-read"), STATUS_READ]
        route = "deployments/17/statuses"
        action = "status-write"

    return publish, reads, expected, read_calls, route, action


@pytest.mark.parametrize("operation", ["create", "status"])
def test_proven_pre_send_failure_releases_the_write_for_a_reconciled_retry(audit_path, operation):
    publish, reads, expected, read_calls, route, action = publication_case(audit_path, operation)
    refused = Mock(side_effect=[*reads, records.RequestNotSent(DIAGNOSTIC)])
    with pytest.raises(records.RequestNotSent, match="write was not sent") as failure:
        publish(refused)
    assert DIAGNOSTIC not in str(failure.value)
    assert failure.value.__context__ is None

    retry = Mock(side_effect=[*reads, *expected])
    publish(retry)
    assert retry.call_args_list[:len(read_calls)] == read_calls
    assert retry.call_args_list[len(read_calls)].args == (route, action)


@pytest.mark.parametrize("operation", ["create", "status"])
@pytest.mark.parametrize("recovery_fails", [False, True])
def test_directory_sync_recovery_releases_only_the_unsent_reservation(
    audit_path, monkeypatch, operation, recovery_fails,
):
    other = records.Deployment("dev", REF, DIGEST, "1.2.3", OTHER_ATTEMPT)
    with pytest.raises(records.AmbiguousWrite):
        records.create_deployment(other, Mock(side_effect=[[[]], TimeoutError(DIAGNOSTIC)]), audit_path=audit_path)
    path = records.publisher_journal_path(audit_path)
    held = records.load_journal(path)[OTHER_ATTEMPT]
    publish, reads, expected, read_calls, route, action = publication_case(audit_path, operation)
    fsync = os.fsync
    syncs = []

    def interrupt_sync(descriptor):
        syncs.append("directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file")
        if len(syncs) == 2:
            assert records.load_journal(path)[ATTEMPT][operation]["pending"] is True
            raise OSError(DIAGNOSTIC)
        if len(syncs) == 3:
            with audit_path.open("rb") as competing_audit:
                with pytest.raises(BlockingIOError):
                    records.flock(competing_audit, LOCK_EX | LOCK_NB)
            if recovery_fails:
                raise OSError(DIAGNOSTIC)
        fsync(descriptor)

    refused = Mock(side_effect=reads)
    with monkeypatch.context() as patch:
        patch.setattr(records.os, "fsync", interrupt_sync)
        with pytest.raises(records.DeploymentRecordError, match="access the publisher journal") as failure:
            publish(refused)
    assert DIAGNOSTIC not in str(failure.value)
    assert refused.call_args_list == read_calls
    assert syncs == ["file", "directory", "file"] + ([] if recovery_fails else ["directory"])
    journal = records.load_journal(path)
    assert journal[OTHER_ATTEMPT] == held
    assert journal[ATTEMPT][operation]["pending"] is recovery_fails

    retry = Mock(side_effect=[*reads, *expected])
    if recovery_fails:
        with pytest.raises(records.AmbiguousWrite, match="awaiting confirmation"):
            publish(retry)
        assert retry.call_args_list == read_calls
    else:
        publish(retry)
        assert retry.call_args_list[:len(read_calls)] == read_calls
        assert retry.call_args_list[len(read_calls)].args == (route, action)

    still_held = Mock(return_value=[[]])
    with pytest.raises(records.AmbiguousWrite, match="awaiting confirmation"):
        records.create_deployment(other, still_held, audit_path=audit_path)
    still_held.assert_called_once_with(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")


def test_github_string_payload_uses_the_same_allowlist_as_an_object(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    row = deployment_row("dev", "1.2.3")
    row["payload"] = json.dumps({**row["payload"], "diagnostics": DIAGNOSTIC})
    github = Mock(return_value=[[row]])
    with pytest.raises(records.DeploymentRecordError, match="conflicting rows") as refusal:
        records.create_deployment(deployment, github, audit_path=audit_path)
    assert DIAGNOSTIC not in str(refusal.value)
    github.assert_called_once_with(f"deployments?environment=dev&sha={REF}", "deployments-read", "--paginate", "--slurp")


def test_transport_read_failure_has_public_safe_diagnostics(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    github = Mock(side_effect=OSError(DIAGNOSTIC))
    with pytest.raises(records.DeploymentRecordError, match="Could not read GitHub deployment evidence") as refusal:
        records.create_deployment(deployment, github, audit_path=audit_path)
    assert not isinstance(refusal.value, records.AmbiguousWrite)
    assert DIAGNOSTIC not in str(refusal.value)
    assert refusal.value.__context__ is None


def test_overlapping_publishers_cannot_record_conflicting_terminal_outcomes(audit_path, monkeypatch):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    post_started = Event()
    release_post = Event()
    second_lock = Event()
    original_lock = records.flock
    statuses = []

    def observe_lock(file, operation):
        if post_started.is_set():
            second_lock.set()
        original_lock(file, operation)

    def github(route, operation, *options, body=None):
        if operation == "deployment-read":
            return deployment_row("dev", "1.2.3")
        if operation == "status-read":
            return [statuses.copy()]
        post_started.set()
        if not release_post.wait(5):
            raise AssertionError("test did not release the publisher")
        statuses.append(status_row(body))
        return statuses[-1]

    monkeypatch.setattr(records, "flock", observe_lock)
    transport = Mock(side_effect=github)
    with ThreadPoolExecutor(max_workers=2) as workers:
        success = workers.submit(records.record_status, deployment, 17, "success", transport, audit_path=audit_path)
        try:
            assert post_started.wait(5)
            with audit_path.open("rb") as competing_audit:
                with pytest.raises(BlockingIOError):
                    original_lock(competing_audit, LOCK_EX | LOCK_NB)
            failure = workers.submit(records.record_status, deployment, 17, "failure", transport, audit_path=audit_path)
            assert second_lock.wait(5)
        finally:
            release_post.set()
        success.result(timeout=5)
        with pytest.raises(records.DeploymentRecordError, match="conflicting write"):
            failure.result(timeout=5)
    assert transport.call_args_list == [
        call("deployments/17", "deployment-read"), STATUS_READ,
        call("deployments/17/statuses", "status-write", body={
            "state": "success", "description": "Deploy gate passed", "environment": "dev", "auto_inactive": True,
        }),
        STATUS_READ,
    ]


@pytest.mark.parametrize(("decision", "health", "expected"), [
    ("success", "passed", "success"), ("success", "failed", "failure"),
    ("success", "not-checked", "failure"), ("failure", "passed", "failure"),
])
def test_publish_receiver_outcome_resumes_after_restart_and_duplicate_event(
    audit_path, decision, health, expected,
):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    event = {**asdict(deployment), "decision": decision, "health": health, "diagnostic": DIAGNOSTIC}
    audit_path.write_text(json.dumps(event) + "\n")
    original = audit_path.read_bytes()

    def read_outcome(audit, attempt_id):
        assert attempt_id == ATTEMPT and not audit.writable()
        with audit_path.open("rb") as competing_audit:
            with pytest.raises(BlockingIOError):
                records.flock(competing_audit, LOCK_EX | LOCK_NB)
        data = json.load(audit)
        identity = records.Deployment(**{key: data[key] for key in asdict(deployment)})
        return records.ReceiverOutcome(identity, data["decision"], data["health"])

    def publish(transport):
        return records.publish_outcome(deployment, transport, audit_path=audit_path, read_outcome=read_outcome)

    row = deployment_row("dev", "1.2.3")
    status = status_row({"state": expected, "environment": "dev",
                         "description": "Deploy gate passed" if expected == "success" else "Deploy gate failed"})
    interrupted = Mock(side_effect=[[[]], row, row, [[]], status, [[]]])
    with pytest.raises(records.AmbiguousWrite, match="readback"):
        publish(interrupted)
    assert [entry.args[1] for entry in interrupted.call_args_list] == [
        "deployments-read", "deployment-write", "deployment-read", "status-read", "status-write", "status-read",
    ]
    assert DIAGNOSTIC not in repr(interrupted.call_args_list)
    for _ in range(2):
        restarted = Mock(side_effect=[[[row]], row, [[status]]])
        assert publish(restarted) == (17, 31)
        assert [entry.args[1] for entry in restarted.call_args_list] == [
            "deployments-read", "deployment-read", "status-read",
        ]
    assert audit_path.read_bytes() == original
    journal = records.publisher_journal_path(audit_path)
    assert DIAGNOSTIC not in journal.read_text()
    assert records.load_journal(journal)[ATTEMPT]["status"]["outcome"] == expected


@pytest.mark.parametrize("field", ["digest", "attempt_id", "version", "ref", "environment"])
def test_missing_identity_and_mismatched_readback_fail_closed(audit_path, field):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    with pytest.raises(ValueError):
        replace(deployment, **{field: None})
    row = deployment_row("dev", deployment.version)
    if field in row["payload"]:
        del row["payload"][field]
    else:
        del row["sha" if field == "ref" else field]
    github = Mock(return_value=row)
    with pytest.raises(records.DeploymentRecordError, match="did not match"):
        records.record_status(deployment, 17, "failure", github, audit_path=audit_path)
    github.assert_called_once_with("deployments/17", "deployment-read")


def test_invalid_or_incomplete_audit_never_creates_a_deployment(audit_path):
    candidate = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    result = records.ReceiverOutcome(candidate, "success", "passed")
    github = Mock()
    for invalid in (
        None, replace(result, health=None), replace(result, outcome="pending"),
        replace(result, deployment=replace(candidate, attempt_id=OTHER_ATTEMPT)),
        replace(result, deployment=replace(candidate, ref="f" * 40)),
        result, replace(result, rehearsal=records.RollbackRehearsal(PREVIOUS, 3, "passed")),
    ):
        with pytest.raises((records.DeploymentRecordError, ValueError)):
            records.publish_outcome(candidate, github, audit_path=audit_path, read_outcome=Mock(return_value=invalid))
    with pytest.raises(records.DeploymentRecordError) as refusal:
        records.publish_outcome(candidate, github, audit_path=audit_path, read_outcome=Mock(side_effect=OSError(DIAGNOSTIC)))
    assert DIAGNOSTIC not in str(refusal.value) and refusal.value.__context__ is None
    github.assert_not_called()


@pytest.mark.parametrize("callback", ["install", "ready"])
@pytest.mark.parametrize("failure", [False, RuntimeError(DIAGNOSTIC)])
def test_redeploy_must_install_and_verify_the_original_candidate(monkeypatch, callback, failure):
    candidate = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    receiver = Mock()
    receiver.install.return_value = receiver.ready.return_value = True
    getattr(receiver, callback).side_effect = [True, failure]
    monkeypatch.setattr(records, "monotonic", Mock(side_effect=[50, 51.5]))
    proof = records.rehearse_rollback(candidate, PREVIOUS, receiver.install, receiver.ready)
    assert receiver.mock_calls == [
        call.install(PREVIOUS), call.ready(PREVIOUS), call.install(DIGEST),
    ] + ([call.ready(DIGEST)] if callback == "ready" else [])
    assert proof == records.RollbackRehearsal(PREVIOUS, 2, "passed", "failed")
    with pytest.raises(ValueError, match="same-candidate"):
        records.status_body(candidate, "success", proof)
    assert records.status_body(candidate, "failure", proof)["description"].endswith("redeploy=failed")


def test_duplicates_changed_ids_and_conflicting_readback_are_refused(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    row = deployment_row("dev", deployment.version)
    status = status_row({"state": "success", "description": "Deploy gate passed", "environment": "dev"})
    for rows in ([[row], [row]], [[row, {**row, "id": 18}]]):
        with pytest.raises(records.DeploymentRecordError, match="conflicting rows"):
            records.create_deployment(deployment, Mock(return_value=rows), audit_path=audit_path)
    assert records.create_deployment(deployment, Mock(return_value=[[row]]), audit_path=audit_path) == 17
    with pytest.raises(records.DeploymentRecordError, match="ID changed"):
        records.create_deployment(deployment, Mock(return_value=[[{**row, "id": 18}]]), audit_path=audit_path)
    for statuses in ([[status], [status]], [[{**status, "environment": records.CANDIDATE}]],
                     [[{**status, "description": "Other"}]], [[{**status, "state": "failure"}]]):
        github = Mock(side_effect=[row, statuses])
        with pytest.raises(records.DeploymentRecordError, match="different terminal status"):
            records.record_status(deployment, 17, "success", github, audit_path=audit_path)
        assert github.call_args == STATUS_READ


def test_newer_pending_state_cannot_confirm_an_older_success(audit_path):
    deployment = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    row = deployment_row("dev", deployment.version)
    status = status_row({"state": "success", "description": "Deploy gate passed", "environment": "dev"})
    github = Mock(side_effect=[row, [[{"state": "pending"}], [status]]])
    with pytest.raises(records.DeploymentRecordError, match="resumed"):
        records.record_status(deployment, 17, "success", github, audit_path=audit_path)
    assert github.call_args == STATUS_READ


def test_candidate_result_replay_requires_the_whole_rehearsal(audit_path):
    candidate = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.1", ATTEMPT)
    proof = records.RollbackRehearsal(PREVIOUS, 3, "passed", "passed", candidate)
    reader = Mock(return_value=records.ReceiverOutcome(candidate, "success", "passed", proof))
    row = deployment_row(records.CANDIDATE, candidate.version)
    description = f"rollback={PREVIOUS} seconds=3 health=passed"
    status = status_row({"state": "success", "description": description + " redeploy=passed",
                         "environment": records.CANDIDATE})
    github = Mock(side_effect=[
        *tag_reads(candidate.version), [[]], row,
        *tag_reads(candidate.version), row, [[]], status, [[status]],
    ])
    assert records.publish_outcome(candidate, github, audit_path=audit_path, read_outcome=reader) == (17, 31)
    restarted = Mock(side_effect=[
        *tag_reads(candidate.version), [[row]],
        *tag_reads(candidate.version), row, [[{**status, "description": description}]],
    ])
    with pytest.raises(records.DeploymentRecordError, match="different terminal status"):
        records.publish_outcome(candidate, restarted, audit_path=audit_path, read_outcome=reader)
    assert restarted.call_args == STATUS_READ


@pytest.mark.parametrize(("environment", "version"), [
    ("release-candidate", "1.2.3"),
    ("release-candidate", "1.2.3-rc.1"),
    ("release-candidate", "v1.2.3"),
    ("production", "1.2.3"),
    ("production", "1.2.3-rc.1"),
    ("dev", "1.2.3-rc.1"),
])
def test_environment_version_formats_require_tags_where_expected(environment, version):
    with pytest.raises(ValueError):
        records.Deployment(environment, REF, DIGEST, version, ATTEMPT)


@pytest.mark.parametrize(("environment", "version"), [
    ("release-candidate", "v1.2.3-rc.4"),
    ("production", "v1.2.3"),
    ("production", "v1.2.3-rc.4"),
    ("dev", "v1.2.3-rc.4"),
])
def test_untagged_release_label_is_refused_before_deployment_creation(audit_path, environment, version):
    deployment = records.Deployment(environment, REF, DIGEST, version, ATTEMPT)
    missing = Mock(side_effect=LookupError(f"404 {DIAGNOSTIC}"))
    with pytest.raises(records.DeploymentRecordError, match="Could not read GitHub deployment evidence") as refusal:
        records.create_deployment(deployment, missing, audit_path=audit_path)
    assert not isinstance(refusal.value, records.AmbiguousWrite)
    assert DIAGNOSTIC not in str(refusal.value)
    assert refusal.value.__context__ is None
    missing.assert_called_once_with(f"git/ref/tags/{version}", "tag-ref-read")
    assert not records.publisher_journal_path(audit_path).exists()

    for bad_ref in (
        [{"ref": f"refs/tags/{version}0", "object": {"type": "tag", "sha": TAG_SHA}}],
        {"ref": f"refs/heads/release/{version.split('-rc.')[0]}", "object": {"type": "tag", "sha": TAG_SHA}},
        {"ref": f"refs/tags/{version}"},
        None,
    ):
        github = Mock(return_value=bad_ref)
        with pytest.raises(records.DeploymentRecordError, match="Missing or invalid immutable release tag ref"):
            records.create_deployment(deployment, github, audit_path=audit_path)
        github.assert_called_once_with(f"git/ref/tags/{version}", "tag-ref-read")


@pytest.mark.parametrize("target", [
    {"type": "commit", "sha": REF},
    {"type": "tree", "sha": TAG_SHA},
    {"type": "tag", "sha": "not-a-sha"},
    {"type": "tag", "sha": TAG_SHA.upper()},
])
def test_lightweight_or_malformed_tag_is_refused_before_deployment_creation(audit_path, target):
    deployment = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.4", ATTEMPT)
    github = Mock(return_value={"ref": "refs/tags/v1.2.3-rc.4", "object": target})
    with pytest.raises(records.DeploymentRecordError, match="immutable annotated tag"):
        records.create_deployment(deployment, github, audit_path=audit_path)
    github.assert_called_once_with("git/ref/tags/v1.2.3-rc.4", "tag-ref-read")
    assert not records.publisher_journal_path(audit_path).exists()


@pytest.mark.parametrize("bad_tag_object", [
    {"sha": TAG_SHA, "tag": "v1.2.3-rc.4", "object": {"type": "commit", "sha": OTHER_REF}},
    {"sha": TAG_SHA, "tag": "v1.2.3-rc.4", "object": {"type": "tag", "sha": REF}},
    {"sha": TAG_SHA, "tag": "v1.2.3-rc.3", "object": {"type": "commit", "sha": REF}},
    {"sha": OTHER_REF, "tag": "v1.2.3-rc.4", "object": {"type": "commit", "sha": REF}},
    {"sha": TAG_SHA, "tag": "v1.2.3-rc.4"},
    None,
])
def test_annotated_tag_mismatch_is_refused_before_deployment_creation(audit_path, bad_tag_object):
    deployment = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.4", ATTEMPT)
    ref_row = {"ref": "refs/tags/v1.2.3-rc.4", "object": {"type": "tag", "sha": TAG_SHA}}
    github = Mock(side_effect=[ref_row, bad_tag_object])
    with pytest.raises(records.DeploymentRecordError, match="does not point to the target commit"):
        records.create_deployment(deployment, github, audit_path=audit_path)
    assert github.call_args_list == tag_read_calls("v1.2.3-rc.4")
    assert not records.publisher_journal_path(audit_path).exists()


def test_tag_object_transport_failure_redacts_diagnostics(audit_path):
    deployment = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.4", ATTEMPT)
    ref_row = {"ref": "refs/tags/v1.2.3-rc.4", "object": {"type": "tag", "sha": TAG_SHA}}
    github = Mock(side_effect=[ref_row, OSError(DIAGNOSTIC)])
    with pytest.raises(records.DeploymentRecordError, match="Could not read GitHub deployment evidence") as refusal:
        records.create_deployment(deployment, github, audit_path=audit_path)
    assert not isinstance(refusal.value, records.AmbiguousWrite)
    assert DIAGNOSTIC not in str(refusal.value)
    assert refusal.value.__context__ is None
    assert github.call_args_list == tag_read_calls("v1.2.3-rc.4")


def test_record_status_and_publish_outcome_refuse_unverified_release_tags(audit_path):
    candidate = records.Deployment(records.CANDIDATE, REF, DIGEST, "v1.2.3-rc.4", ATTEMPT)
    proof = records.RollbackRehearsal(PREVIOUS, 3, "passed", "passed", candidate)
    reader = Mock(return_value=records.ReceiverOutcome(candidate, "success", "passed", proof))

    lightweight = Mock(return_value={"ref": "refs/tags/v1.2.3-rc.4", "object": {"type": "commit", "sha": REF}})
    with pytest.raises(records.DeploymentRecordError, match="immutable annotated tag"):
        records.record_status(candidate, 17, "success", lightweight, audit_path=audit_path, rehearsal=proof)
    lightweight.assert_called_once_with("git/ref/tags/v1.2.3-rc.4", "tag-ref-read")

    missing = Mock(side_effect=LookupError(DIAGNOSTIC))
    with pytest.raises(records.DeploymentRecordError, match="Could not read GitHub deployment evidence") as refusal:
        records.publish_outcome(candidate, missing, audit_path=audit_path, read_outcome=reader)
    assert DIAGNOSTIC not in str(refusal.value) and refusal.value.__context__ is None
    missing.assert_called_once_with("git/ref/tags/v1.2.3-rc.4", "tag-ref-read")
    assert not records.publisher_journal_path(audit_path).exists()


def test_dev_plain_version_skips_tag_lookup_while_dev_tag_requires_annotated_tag(audit_path):
    plain_dev = records.Deployment("dev", REF, DIGEST, "1.2.3", ATTEMPT)
    plain_row = deployment_row("dev", "1.2.3")
    plain_github = Mock(side_effect=[[[]], plain_row])
    assert records.create_deployment(plain_dev, plain_github, audit_path=audit_path) == 17
    assert [entry.args[1] for entry in plain_github.call_args_list] == ["deployments-read", "deployment-write"]

    tagged_dev = records.Deployment("dev", REF, DIGEST, "v1.2.3-rc.4", OTHER_ATTEMPT)
    tagged_row = deployment_row("dev", "v1.2.3-rc.4", row_id=18, attempt_id=OTHER_ATTEMPT)
    tagged_github = Mock(side_effect=[*tag_reads("v1.2.3-rc.4"), [[plain_row]], tagged_row])
    assert records.create_deployment(tagged_dev, tagged_github, audit_path=audit_path) == 18
    assert [entry.args[1] for entry in tagged_github.call_args_list] == [
        "tag-ref-read", "tag-object-read", "deployments-read", "deployment-write",
    ]


def test_calver_release_tags_are_accepted_verified_and_invalid_rejected(audit_path):
    prod = records.Deployment("production", REF, DIGEST, "v2026.12.30.1", ATTEMPT)
    prod_row = deployment_row("production", "v2026.12.30.1")
    github = Mock(side_effect=[*tag_reads("v2026.12.30.1"), [[]], prod_row])
    assert records.create_deployment(prod, github, audit_path=audit_path) == 17
    assert github.call_args_list[:2] == tag_read_calls("v2026.12.30.1")

    for bad_version in ("v2026.02.31.1", "v2026.12.30.0", "2026.12.30.1"):
        with pytest.raises(ValueError, match="release tag"):
            records.Deployment("production", REF, DIGEST, bad_version, ATTEMPT)

    dev_calver = records.Deployment("dev", REF, DIGEST, "2026.12.30.1", OTHER_ATTEMPT)
    assert dev_calver.version == "2026.12.30.1"
    with pytest.raises(ValueError):
        records.Deployment("dev", REF, DIGEST, "2026.02.31.1", OTHER_ATTEMPT)
