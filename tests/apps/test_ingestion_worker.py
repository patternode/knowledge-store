"""The queue worker (apps/ingestion_worker.py): its job contract, one lease a collection, and a child it can stop."""

import json
import logging
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from knowledge_store.apps import ingestion_worker as worker


JOB = {"schema_version": 1, "job_id": "a" * 32, "collection": "missions", "ontology_version": "1.0.0"}


@pytest.fixture(autouse=True)
def health_file(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "HEALTH_FILE", tmp_path / "ingestion-health")


class Queue:
    def __init__(self):
        self.messages = []
        self.deleted = []
        self.extensions = []

    def receive_message(self, **_):
        return {"Messages": self.messages[:1]}

    def delete_message(self, **values):
        self.deleted.append(values)
        self.messages = [item for item in self.messages if item["ReceiptHandle"] != values["ReceiptHandle"]]

    def change_message_visibility(self, **values):
        self.extensions.append(values)


class Table:
    def __init__(self):
        self.items = {}

    @staticmethod
    def _conditional_error():
        return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "condition failed"}},
                           "PutItem")

    def get_item(self, *, Key, **_):
        item = self.items.get(Key["pk"])
        return {"Item": item.copy()} if item else {}

    def put_item(self, *, Item, ConditionExpression, ExpressionAttributeValues):
        previous = self.items.get(Item["pk"])
        if Item["pk"].startswith("collection#"):
            now = ExpressionAttributeValues[":now"]
            if previous and previous["lease_until"] >= now:
                raise self._conditional_error()
        elif previous and previous["request_hash"] != ExpressionAttributeValues[":hash"]:
            raise self._conditional_error()
        self.items[Item["pk"]] = Item.copy()

    def update_item(self, *, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues, **_):
        item = self.items.get(Key["pk"])
        if not item or item.get("owner") != ExpressionAttributeValues[":owner"]:
            raise self._conditional_error()
        if Key["pk"].startswith("collection#"):
            if item["lease_until"] < ExpressionAttributeValues[":now"]:
                raise self._conditional_error()
            item["lease_until"] = ExpressionAttributeValues[":until"]
            item["expires_at"] = ExpressionAttributeValues[":ttl"]
        elif item.get("status") != ExpressionAttributeValues[":running"]:
            raise self._conditional_error()
        elif ":failure" in ExpressionAttributeValues:
            item.update(status=ExpressionAttributeValues[":status"], updated_at=ExpressionAttributeValues[":now"],
                        lease_until=0, failure_code=ExpressionAttributeValues[":failure"])
        else:
            item.update(lease_until=ExpressionAttributeValues[":until"], updated_at=ExpressionAttributeValues[":now"])

    def delete_item(self, *, Key, ExpressionAttributeValues, **_):
        item = self.items.get(Key["pk"])
        if item and item.get("owner") == ExpressionAttributeValues[":owner"]:
            del self.items[Key["pk"]]
        elif item:
            raise self._conditional_error()


def queued(body):
    return {"Body": json.dumps(body), "ReceiptHandle": "receipt-1"}


def state():
    return worker.State(Table())


def test_collection_configuration_requires_a_valid_nonempty_allowlist():
    assert worker.configured_collections("missions,policy-demo") == {"missions", "policy-demo"}
    for value in ("", "../private", "missions,UPPER"):
        with pytest.raises(ValueError):
            worker.configured_collections(value)


def test_job_contract_requires_a_unique_id_and_published_ontology():
    allowed = frozenset({"missions"})
    assert worker.parse_job(json.dumps(JOB), allowed) == JOB
    invalid = ["not-json", json.dumps({**JOB, "collection": "other"}), json.dumps({**JOB, "command": "publish"}),
               json.dumps({**JOB, "schema_version": True}), json.dumps({**JOB, "job_id": "bad"}),
               json.dumps({**JOB, "ontology_version": "DRAFT"}), json.dumps({**JOB, "collection": "../private"}),
               "x" * (worker.MAX_MESSAGE_BYTES + 1)]
    for body in invalid:
        with pytest.raises(ValueError):
            worker.parse_job(body, allowed)


def test_json_log_formatter_emits_only_safe_structured_fields():
    record = logging.LogRecord(worker.log.name, logging.ERROR, __file__, 1, "ingestion child failed", (), None)
    record.event = "child_failed"
    record.job_id = JOB["job_id"]
    record.failure_code = "sweep_not_started"
    record.error_type = "PipelineFailure"
    record.secret_detail = "sensitive document content"

    formatted = worker.JsonLogFormatter().format(record)
    payload = json.loads(formatted)

    assert payload["timestamp"].endswith("Z")
    assert payload["level"] == "ERROR"
    assert payload["event"] == "child_failed"
    assert payload["job_id"] == JOB["job_id"]
    assert payload["failure_code"] == "sweep_not_started"
    assert "secret_detail" not in payload
    assert "sensitive document content" not in formatted


def test_ingestion_log_filter_excludes_other_loggers():
    log_filter = worker._IngestionLogFilter()
    worker_record = logging.LogRecord(worker.log.name, logging.INFO, __file__, 1, "worker event", (), None)
    sweep_record = logging.LogRecord("knowledge_store.apps.sweep", logging.ERROR, __file__, 1,
                                     "sensitive exception detail", (), None)

    assert log_filter.filter(worker_record)
    assert not log_filter.filter(sweep_record)


def test_success_is_persisted_and_completed_duplicate_is_not_replayed():
    queue = Queue()
    queue.messages.append(queued(JOB))
    durable = state()
    completed = []
    def run(job, renew, **_):
        completed.append(job)
        renew()

    count = worker.process_once(queue, "queue-url", durable, frozenset({"missions"}), runner=run, clock=lambda: 100)
    assert count == 1
    assert completed == [JOB]
    assert queue.deleted == [{"QueueUrl": "queue-url", "ReceiptHandle": "receipt-1"}]
    assert durable.table.items["job#" + JOB["job_id"]]["status"] == "done"

    queue.messages.append(queued(JOB))
    worker.process_once(queue, "queue-url", durable, frozenset({"missions"}), runner=run, clock=lambda: 101)
    assert completed == [JOB]
    assert len(queue.deleted) == 2


def test_failed_job_is_recorded_and_left_for_sqs_redrive():
    queue = Queue()
    queue.messages.append(queued(JOB))
    durable = state()

    def fail(*_args, **_kwargs):
        raise RuntimeError("sensitive document detail")

    assert worker.process_once(queue, "queue-url", durable, frozenset({"missions"}), runner=fail,
                               clock=lambda: 100) == 1
    assert queue.deleted == []
    assert durable.table.items["job#" + JOB["job_id"]]["status"] == "failed"
    assert durable.table.items["job#" + JOB["job_id"]]["failure_code"] == "pipeline_failed"
    assert "sensitive document detail" not in str(durable.table.items)


def test_collection_job_runs_one_collection_at_the_pinned_ontology(monkeypatch):
    root = object()
    client = object()
    calls = []
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))
    monkeypatch.setattr(worker.collections, "ids", lambda _root: ["missions"])
    monkeypatch.setattr(worker.collections, "scoped", lambda _root, _collection: "scoped-lake")
    monkeypatch.setattr(worker.versions, "active_version", lambda _lake: "1.0.0")
    monkeypatch.setenv("EXTRACTION_MODEL_ID", "approved-profile")
    monkeypatch.setattr(worker, "runtime_client", lambda **kwargs: client)

    def run(actual_root, factory, model, **kwargs):
        calls.append((actual_root, factory(), model, kwargs))
        return {"missions": [{}]}

    monkeypatch.setattr(worker.sweep, "run", run)
    worker.execute_job(JOB, root, client_factory=lambda: client)
    assert calls == [(root, client, "approved-profile", {"only": ["missions"]})]


def test_collection_job_rejects_collection_not_in_lake(monkeypatch):
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))
    monkeypatch.setattr(worker.collections, "ids", lambda _root: [])
    with pytest.raises(ValueError, match="not configured in the lake"):
        worker.execute_job(JOB, object())


def test_collection_job_requires_active_published_ontology(monkeypatch):
    root = object()
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))
    monkeypatch.setattr(worker.collections, "ids", lambda _root: ["missions"])
    monkeypatch.setattr(worker.collections, "scoped", lambda _root, _collection: "scoped-lake")
    monkeypatch.setattr(worker.versions, "active_version", lambda _lake: "2.0.0")
    with pytest.raises(ValueError, match="active published version"):
        worker.execute_job(JOB, root)



def test_collection_job_rejects_failed_sweep(monkeypatch):
    root = object()
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))
    monkeypatch.setattr(worker.collections, "ids", lambda _root: ["missions"])
    monkeypatch.setattr(worker.collections, "scoped", lambda _root, _collection: "scoped-lake")
    monkeypatch.setattr(worker.versions, "active_version", lambda _lake: "1.0.0")
    monkeypatch.setattr(worker.sweep, "run", lambda *_args, **_kwargs: {"missions": [{"failed": True}]})
    with pytest.raises(worker.PipelineFailure, match="sweep_failed"):
        worker.execute_job(JOB, root, client_factory=lambda: object())


def test_collection_job_reports_when_sweep_did_not_start(monkeypatch):
    root = object()
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))
    monkeypatch.setattr(worker.collections, "ids", lambda _root: ["missions"])
    monkeypatch.setattr(worker.collections, "scoped", lambda _root, _collection: "scoped-lake")
    monkeypatch.setattr(worker.versions, "active_version", lambda _lake: "1.0.0")
    monkeypatch.setattr(worker.sweep, "run", lambda *_args, **_kwargs: {})

    with pytest.raises(worker.PipelineFailure, match="sweep_not_started"):
        worker.execute_job(JOB, root, client_factory=lambda: object())


def test_collection_job_rechecks_ontology_after_sweep(monkeypatch):
    root = object()
    versions_seen = iter(["1.0.0", "2.0.0"])
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))
    monkeypatch.setattr(worker.collections, "ids", lambda _root: ["missions"])
    monkeypatch.setattr(worker.collections, "scoped", lambda _root, _collection: "scoped-lake")
    monkeypatch.setattr(worker.versions, "active_version", lambda _lake: next(versions_seen))
    monkeypatch.setattr(worker.sweep, "run", lambda *_args, **_kwargs: {"missions": [{}]})
    with pytest.raises(RuntimeError, match="ontology changed during ingestion"):
        worker.execute_job(JOB, root, client_factory=lambda: object())


def test_lease_prevents_parallel_collection_runs_and_recovers_after_expiry():
    durable = state()
    other = {**JOB, "job_id": "b" * 32}
    assert durable.acquire(JOB, "first", 100) == "acquired"
    assert durable.acquire(other, "second", 101) == "busy"
    assert durable.acquire(other, "second", 221) == "acquired"
    durable.release(JOB, "first")
    assert durable.table.items["collection#missions"]["owner"] == "second"


def test_job_id_cannot_be_reused_for_a_different_request():
    durable = state()
    assert durable.acquire(JOB, "first", 100) == "acquired"
    durable.finish(JOB, "first", "done", 101)
    durable.release(JOB, "first")
    with pytest.raises(ValueError, match="different request"):
        durable.acquire({**JOB, "ontology_version": "2.0.0"}, "second", 102)


def test_lost_lease_cannot_be_renewed():
    durable = state()
    durable.acquire(JOB, "first", 100)
    with pytest.raises(ClientError):
        durable.renew(JOB, "first", 221)


@pytest.mark.parametrize(("error", "expected"), [
    (worker.PipelineFailure("pipeline_failed"), "pipeline_failed"),
    (InterruptedError(), "shutdown"),
    (TimeoutError(), "deadline_exceeded"),
    (ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"), "lease_lost"),
    (ClientError({"Error": {"Code": "AccessDeniedException"}}, "UpdateItem"), "backend_access_denied"),
    (ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem"), "backend_request_failed"),
    (EndpointConnectionError(endpoint_url="https://service.invalid"), "backend_unavailable"),
    (RuntimeError("failure"), "pipeline_failed"),
])
def test_failure_codes_are_stable_and_do_not_include_error_text(error, expected):
    assert worker._failure_code(error) == expected


class Child:
    pid = 4242

    def __init__(self, codes=()):
        self.codes = list(codes)
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.waits = 0

    def poll(self):
        if self.codes:
            self.returncode = self.codes.pop(0)
        return self.returncode

    def terminate(self):
        self.terminated = True

    def wait(self, **_kwargs):
        self.waits += 1
        if self.waits == 1 and self.killed:
            return -9
        if self.waits == 1 and self.terminate_timeout:
            raise subprocess.TimeoutExpired("ingestion", 10)
        return -15

    def kill(self):
        self.killed = True

    terminate_timeout = False


def test_child_runner_returns_on_success(monkeypatch):
    child = Child([0])
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_args, **_kwargs: child)
    worker.run_child(JOB, lambda: None, stop=threading.Event(), timeout=10)
    assert not child.terminated


def test_child_runner_maps_backend_exit_code(monkeypatch):
    child = Child([77])
    stop = threading.Event()
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_args, **_kwargs: child)
    with pytest.raises(worker.PipelineFailure, match="backend_access_denied"):
        worker.run_child(JOB, lambda: None, stop=stop, timeout=10)


def test_child_entrypoint_logs_sweep_not_started_without_exception_text(monkeypatch, caplog):
    monkeypatch.setattr(worker, "configured_collections", lambda: frozenset({"missions"}))

    def fail(_job):
        raise worker.PipelineFailure("sweep_not_started")

    monkeypatch.setattr(worker, "execute_job", fail)
    with caplog.at_level(logging.ERROR, logger=worker.log.name):
        exit_code = worker._execute_child(json.dumps(JOB))

    record = next(record for record in caplog.records if getattr(record, "event", None) == "child_failed")
    assert exit_code == 78
    assert record.job_id == JOB["job_id"]
    assert record.collection == JOB["collection"]
    assert record.failure_code == "sweep_not_started"
    assert record.error_type == "PipelineFailure"


def test_child_runner_maps_and_logs_sweep_failure(monkeypatch, caplog):
    child = Child([79])
    stop = threading.Event()
    popen_options = {}

    def start_child(*_args, **kwargs):
        popen_options.update(kwargs)
        return child

    monkeypatch.setattr(worker.subprocess, "Popen", start_child)
    with caplog.at_level(logging.ERROR, logger=worker.log.name):
        with pytest.raises(worker.PipelineFailure, match="sweep_failed"):
            worker.run_child(JOB, lambda: None, stop=stop, timeout=10)

    record = next(record for record in caplog.records if getattr(record, "event", None) == "child_failed")
    assert record.job_id == JOB["job_id"]
    assert record.collection == JOB["collection"]
    assert record.failure_code == "sweep_failed"
    assert record.exit_code == 79
    assert popen_options["stdout"] is subprocess.DEVNULL
    assert popen_options["stderr"] is None


def test_child_runner_renews_and_terminates_on_shutdown(tmp_path, monkeypatch):
    child = Child()
    renewals = []

    class StopAfterWait:
        stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, _seconds):
            self.stopped = True
            return True

    stop = StopAfterWait()
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(worker, "HEALTH_FILE", tmp_path / "health")
    monkeypatch.setattr(worker, "RENEW_SECONDS", 0)
    monkeypatch.setattr(worker.time, "monotonic", lambda: 0)
    with pytest.raises(InterruptedError):
        worker.run_child(JOB, lambda: renewals.append(True), stop=stop, timeout=10)
    assert renewals == [True]
    assert child.terminated
    assert worker.HEALTH_FILE.exists()


def test_child_runner_kills_process_that_exceeds_deadline(monkeypatch):
    child = Child()
    child.terminate_timeout = True
    times = iter([0, 0, 2])
    stop = threading.Event()
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(TimeoutError):
        worker.run_child(JOB, lambda: None, stop=stop, timeout=1)
    assert child.terminated
    assert child.killed


def test_stop_before_poll_does_not_consume_a_message():
    queue = Queue()
    queue.messages.append(queued(JOB))
    stop = threading.Event()
    stop.set()
    assert worker.process_once(queue, "queue-url", state(), frozenset({"missions"}), stop=stop) == 0
    assert queue.deleted == []
    assert len(queue.messages) == 1


def test_stop_after_receive_returns_message_to_queue():
    queue = Queue()
    stop = threading.Event()

    def receive(**_kwargs):
        stop.set()
        return {"Messages": [queued(JOB)]}

    queue.receive_message = receive
    assert worker.process_once(queue, "queue-url", state(), frozenset({"missions"}), stop=stop) == 1
    assert queue.extensions == [{"QueueUrl": "queue-url", "ReceiptHandle": "receipt-1", "VisibilityTimeout": 0}]
    assert queue.deleted == []


def test_supervisor_builds_clients_and_stops_cleanly(tmp_path, monkeypatch):
    queue = Queue()
    table = Table()
    calls = []
    monkeypatch.setenv("KNOWLEDGE_INGESTION_QUEUE_URL", "queue-url")
    monkeypatch.setenv("KNOWLEDGE_INGESTION_TABLE", "state-table")
    monkeypatch.setenv("KNOWLEDGE_INGESTION_COLLECTIONS", "missions")
    monkeypatch.setattr(worker, "HEALTH_FILE", tmp_path / "health")
    monkeypatch.setattr(worker.signal, "signal", lambda *_args: None)
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(
        client=lambda name, **kwargs: calls.append(("client", name, kwargs)) or queue,
        resource=lambda name, **kwargs: SimpleNamespace(
            Table=lambda table_name: calls.append(("table", table_name)) or table)))

    def stop_after_poll(client, queue_url, state, allowed, *, stop):
        calls.append((client, queue_url, allowed, state.table))
        stop.set()
        return 0

    monkeypatch.setattr(worker, "process_once", stop_after_poll)
    worker.main()
    assert calls[0] == ("client", "sqs", {})
    assert calls[1] == ("table", "state-table")
    assert calls[2] == (queue, "queue-url", frozenset({"missions"}), table)
    assert worker.HEALTH_FILE.exists()


def test_main_executes_child_mode(monkeypatch):
    monkeypatch.setattr(worker.sys, "argv", ["worker", "--execute", "job"])
    monkeypatch.setattr(worker, "_execute_child", lambda _body: 64)
    with pytest.raises(SystemExit) as error:
        worker.main()
    assert error.value.code == 64

def test_a_killed_childs_sweep_lock_is_given_up_and_another_runs_is_left(tmp_path, monkeypatch):
    from knowledge_store.platform_services.adapters.store import LocalStore
    monkeypatch.setenv("LAKE_URI", str(tmp_path / "lake"))
    lake = worker.collections.scoped(LocalStore(tmp_path / "lake"), "missions")
    assert worker.sweep.acquire(lake, "another-host-1")
    worker._unlock(JOB, 4242)
    assert worker.sweep.holder(lake) == "another-host-1"
    worker.sweep.release(lake)
    assert worker.sweep.acquire(lake, worker.sweep.owner_name(4242))
    worker._unlock(JOB, 4242)
    assert worker.sweep.holder(lake) is None
