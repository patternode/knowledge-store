"""Run sweeps from a queue of jobs, one job at a time (docs/design/layers.md).

The other way in, the scheduled or uploaded-to sweep (sweep.py), takes no request at all. This worker is for a
deployment that wants another system to ask for a sweep and know it happened. A job names a collection the
deployment allows and the ontology version it expects to be active, and nothing else: no path, command, model or
option comes from the queue. The sweep runs in a child process with a time limit, so one that hangs or is told to
stop never takes the worker with it.

A DynamoDB table with the string key `pk` and time-to-live on `expires_at` holds one row a job, so a job that is
delivered twice runs once, and one lease a collection. A job that fails stays on the queue for its redrive policy.

    KNOWLEDGE_INGESTION_QUEUE_URL    the SQS queue
    KNOWLEDGE_INGESTION_TABLE        the table
    KNOWLEDGE_INGESTION_COLLECTIONS  the collections jobs may name, separated by commas
    LAKE_URI or LAKE_BUCKET          the lake; EXTRACTION_MODEL_ID and LLM_PROVIDER as for the sweep

    {"schema_version": 1, "job_id": "<32 hex characters>", "collection": "default", "ontology_version": "1.0.0"}

The reference Terraform makes neither the queue nor the table, and nothing runs this module by default.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from knowledge_store.apps import sweep
from knowledge_store.apps.cli import DEFAULT_MODEL
from knowledge_store.ontology.slices import versions
from knowledge_store.platform_services import runtime_client, store_from_uri
from knowledge_store.platform_services.slices import collections

log = logging.getLogger("knowledge_store.apps.ingestion_worker")
_LOG_FIELDS = ("event", "job_id", "message_id", "collection", "ontology_version", "failure_code",
               "error_type", "exit_code", "duration_seconds", "receive_count")


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")
        payload = {"timestamp": timestamp.replace("+00:00", "Z"), "level": record.levelname,
                   "message": record.getMessage(), "logger": record.name}
        payload.update({field: getattr(record, field) for field in _LOG_FIELDS if getattr(record, field, None) is not None})
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


class _IngestionLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.name == log.name


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonLogFormatter())
    handler.addFilter(_IngestionLogFilter())
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), handlers=[handler], force=True)


def _log_failure_event(message: str, **fields: object) -> None:
    log.error(message, extra=fields)


MAX_MESSAGE_BYTES = 4096
LEASE_SECONDS = 120
RENEW_SECONDS = 30
JOB_RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_JOB_SECONDS = 1800
_COLLECTION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")
_JOB_ID = re.compile(r"[0-9a-f]{32}\Z")
_ONTOLOGY_VERSION = re.compile(r"\d+\.\d+\.\d+\Z", re.ASCII)
_JOB_FIELDS = {"schema_version", "job_id", "collection", "ontology_version"}
_COLLECTION_PK_PREFIX = "collection#"
_JOB_PK_PREFIX = "job#"
_OWNER_ATTRIBUTE = "#owner"
_OWNER_VALUE = ":owner"
HEALTH_FILE = Path(os.environ.get("WORKER_HEALTH_FILE") or Path(tempfile.gettempdir(), "knowledge-store-ingestion-health"))


def configured_collections(value: str | None = None) -> frozenset[str]:
    """The collection allowlist configured by the deployment, never by a queue message."""
    raw = os.environ.get("KNOWLEDGE_INGESTION_COLLECTIONS", "") if value is None else value
    collections = frozenset(part.strip() for part in raw.split(",") if part.strip())
    if not collections or any(_COLLECTION_ID.fullmatch(item) is None for item in collections):
        raise ValueError("KNOWLEDGE_INGESTION_COLLECTIONS must list valid collection IDs")
    return collections


def parse_job(body: str, allowed: frozenset[str]) -> dict:
    """Validate the versioned job contract; messages carry no executable options."""
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("ingestion message is invalid or too large")
    try:
        job = json.loads(body)
    except ValueError:
        raise ValueError("ingestion message must be JSON") from None
    if not isinstance(job, dict) or set(job) != _JOB_FIELDS or type(job.get("schema_version")) is not int:
        raise ValueError("ingestion message has invalid fields")
    if job["schema_version"] != 1 or not isinstance(job["job_id"], str) or not _JOB_ID.fullmatch(job["job_id"]):
        raise ValueError("ingestion message has an invalid schema version or job ID")
    collection = job.get("collection")
    if not isinstance(collection, str) or not _COLLECTION_ID.fullmatch(collection) or collection not in allowed:
        raise ValueError("ingestion collection is not enabled for this worker")
    version = job.get("ontology_version")
    if not isinstance(version, str) or not _ONTOLOGY_VERSION.fullmatch(version):
        raise ValueError("ingestion requires a published ontology version")
    return job


def fingerprint(job: dict) -> str:
    return hashlib.sha256(json.dumps(job, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _conditional_failure(error: Exception) -> bool:
    return getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class PipelineFailure(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class State:
    """Persist job deduplication and one active collection lease in the table."""

    def __init__(self, table):
        self.table = table

    def acquire(self, job: dict, owner: str, now: int) -> str:
        from botocore.exceptions import ClientError

        job_key = {"pk": _JOB_PK_PREFIX + job["job_id"]}
        previous = self.table.get_item(Key=job_key, ConsistentRead=True).get("Item")
        request_hash = fingerprint(job)
        if previous:
            if previous.get("request_hash") != request_hash:
                raise ValueError("job ID was already used for a different request")
            if previous.get("status") == "done":
                return "done"
        expires_at = now + JOB_RETENTION_SECONDS
        try:
            self.table.put_item(
                Item={"pk": _COLLECTION_PK_PREFIX + job["collection"], "owner": owner,
                      "lease_until": now + LEASE_SECONDS, "expires_at": expires_at},
                ConditionExpression="attribute_not_exists(pk) OR lease_until < :now",
                ExpressionAttributeValues={":now": now})
        except ClientError as error:
            if _conditional_failure(error):
                return "busy"
            raise
        try:
            self.table.put_item(
                Item={**job_key, "request_hash": request_hash, "status": "running", "owner": owner,
                      "collection": job["collection"], "ontology_version": job["ontology_version"],
                      "attempts": int(previous.get("attempts", 0)) + 1 if previous else 1,
                      "updated_at": now, "lease_until": now + LEASE_SECONDS, "expires_at": expires_at},
                ConditionExpression="attribute_not_exists(pk) OR request_hash = :hash",
                ExpressionAttributeValues={":hash": request_hash})
        except Exception:
            self.release(job, owner)
            raise
        return "acquired"

    def renew(self, job: dict, owner: str, now: int) -> None:
        self.table.update_item(
            Key={"pk": _COLLECTION_PK_PREFIX + job["collection"]},
            UpdateExpression="SET lease_until = :until, expires_at = :ttl",
            ConditionExpression=f"{_OWNER_ATTRIBUTE} = {_OWNER_VALUE} AND lease_until >= :now",
            ExpressionAttributeNames={_OWNER_ATTRIBUTE: "owner"},
            ExpressionAttributeValues={_OWNER_VALUE: owner, ":now": now, ":until": now + LEASE_SECONDS,
                                       ":ttl": now + JOB_RETENTION_SECONDS})
        self.table.update_item(
            Key={"pk": _JOB_PK_PREFIX + job["job_id"]},
            UpdateExpression="SET lease_until = :until, updated_at = :now",
            ConditionExpression=f"{_OWNER_ATTRIBUTE} = {_OWNER_VALUE} AND #status = :running",
            ExpressionAttributeNames={_OWNER_ATTRIBUTE: "owner", "#status": "status"},
            ExpressionAttributeValues={_OWNER_VALUE: owner, ":running": "running", ":now": now,
                                       ":until": now + LEASE_SECONDS})

    def finish(self, job: dict, owner: str, status: str, now: int, failure_code: str = "") -> None:
        self.table.update_item(
            Key={"pk": _JOB_PK_PREFIX + job["job_id"]},
            UpdateExpression="SET #status = :status, updated_at = :now, lease_until = :zero, failure_code = :failure",
            ConditionExpression=f"{_OWNER_ATTRIBUTE} = {_OWNER_VALUE} AND #status = :running",
            ExpressionAttributeNames={_OWNER_ATTRIBUTE: "owner", "#status": "status"},
            ExpressionAttributeValues={_OWNER_VALUE: owner, ":running": "running", ":status": status,
                                       ":now": now, ":zero": 0, ":failure": failure_code})

    def release(self, job: dict, owner: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self.table.delete_item(Key={"pk": _COLLECTION_PK_PREFIX + job["collection"]},
                                   ConditionExpression=f"{_OWNER_ATTRIBUTE} = {_OWNER_VALUE}",
                                   ExpressionAttributeNames={_OWNER_ATTRIBUTE: "owner"},
                                   ExpressionAttributeValues={_OWNER_VALUE: owner})
        except ClientError as error:
            if not _conditional_failure(error):
                raise


def execute_job(job: dict, root=None, *, client_factory=None, model_id: str | None = None) -> None:
    """Run one approved collection sweep without allowing the job to change its inputs."""
    job = parse_job(json.dumps(job, separators=(",", ":")), configured_collections())
    root = root if root is not None else _root()
    if job["collection"] not in collections.ids(root):
        raise ValueError("collection is not configured in the lake")
    lake = collections.scoped(root, job["collection"])
    if versions.active_version(lake) != job["ontology_version"]:
        raise ValueError("requested ontology is not the active published version")
    log.info("starting collection sweep", extra={"event": "sweep_started", "job_id": job["job_id"],
                                                   "collection": job["collection"],
                                                   "ontology_version": job["ontology_version"]})
    result = sweep.run(root, client_factory or (lambda: runtime_client(read_timeout=600)),
                       model_id or os.environ.get("EXTRACTION_MODEL_ID", DEFAULT_MODEL),
                       only=[job["collection"]])
    rounds = result.get(job["collection"])
    if rounds is None:
        raise PipelineFailure("sweep_not_started")
    if any(item.get("failed") or item.get("cancelled") for item in rounds):
        raise PipelineFailure("sweep_failed")
    if versions.active_version(lake) != job["ontology_version"]:
        raise RuntimeError("active ontology changed during ingestion")
    log.info("collection sweep completed", extra={"event": "sweep_completed", "job_id": job["job_id"],
                                                    "collection": job["collection"],
                                                    "ontology_version": job["ontology_version"]})


def _failure_code(error: Exception) -> str:
    if isinstance(error, PipelineFailure):
        return error.code
    if isinstance(error, InterruptedError):
        return "shutdown"
    if isinstance(error, TimeoutError):
        return "deadline_exceeded"
    if _conditional_failure(error):
        return "lease_lost"
    try:
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        return "pipeline_failed"
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code")
        return "backend_access_denied" if code in {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"} else "backend_request_failed"
    if isinstance(error, BotoCoreError):
        return "backend_unavailable"
    return "pipeline_failed"


def run_child(job: dict, renew, *, stop: threading.Event, timeout: int = MAX_JOB_SECONDS) -> None:
    started = time.monotonic()
    child = subprocess.Popen([sys.executable, "-m", "knowledge_store.apps.ingestion_worker", "--execute",
                              json.dumps(job, separators=(",", ":"))],
                             stdout=subprocess.DEVNULL, stderr=None)
    log.info("ingestion child started", extra={"event": "child_started", "job_id": job["job_id"],
                                                "collection": job["collection"]})
    deadline = started + timeout
    next_renew = time.monotonic() + RENEW_SECONDS
    try:
        while True:
            if stop.is_set():
                raise InterruptedError("ingestion is stopping")
            if time.monotonic() >= deadline:
                raise TimeoutError("ingestion exceeded its runtime budget")
            code = child.poll()
            if code is not None:
                if code:
                    reason = {64: "invalid_configuration", 75: "backend_unavailable", 77: "backend_access_denied",
                              78: "sweep_not_started", 79: "sweep_failed"}.get(code, "pipeline_failed")
                    log.error("ingestion child failed", extra={"event": "child_failed", "job_id": job["job_id"],
                                                                "collection": job["collection"],
                                                                "failure_code": reason, "exit_code": code,
                                                                "duration_seconds": round(time.monotonic() - started, 3)})
                    raise PipelineFailure(reason)
                log.info("ingestion child completed", extra={"event": "child_completed", "job_id": job["job_id"],
                                                             "collection": job["collection"],
                                                             "duration_seconds": round(time.monotonic() - started, 3)})
                return
            HEALTH_FILE.touch()
            if time.monotonic() >= next_renew:
                renew()
                next_renew = time.monotonic() + RENEW_SECONDS
            stop.wait(1)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            _unlock(job, child.pid)


def _root():
    return store_from_uri(os.environ.get("LAKE_URI") or f"s3://{os.environ['LAKE_BUCKET']}")


def _unlock(job: dict, pid: int) -> None:
    """Give up the collection's lock a stopped child still holds; left alone it would block sweeps for hours."""
    try:
        lake = collections.scoped(_root(), job["collection"])
        if sweep.holder(lake) == sweep.owner_name(pid):
            sweep.release(lake)
    except Exception as error:
        _log_failure_event("the stopped sweep's lock could not be released", event="sweep_lock_release_failed",
                           job_id=job["job_id"], collection=job["collection"], error_type=type(error).__name__)


def _return_message_on_stop(client, queue_url: str, receipt: object, stop: threading.Event) -> bool:
    if not stop.is_set():
        return False
    if isinstance(receipt, str) and receipt:
        client.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=receipt, VisibilityTimeout=0)
    return True


def _run_acquired_job(client, queue_url: str, state: State, job: dict, owner: str, receipt: str,
                      stop: threading.Event, runner, clock, timeout: int) -> None:
    def renew():
        state.renew(job, owner, int(clock()))
        client.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=receipt,
                                         VisibilityTimeout=LEASE_SECONDS)

    runner(job, renew, stop=stop, timeout=timeout)
    renew()
    state.finish(job, owner, "done", int(clock()))
    client.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt)


def _persist_failure(state: State, job: dict, owner: str, error: Exception, clock) -> None:
    try:
        state.finish(job, owner, "failed", int(clock()), failure_code=_failure_code(error))
    except Exception as state_error:
        _log_failure_event("ingestion failure state could not be persisted", event="job_state_persist_failed",
                           job_id=job["job_id"], collection=job["collection"],
                           error_type=type(state_error).__name__)


def _release_lease(state: State, job: dict, owner: str) -> None:
    try:
        state.release(job, owner)
    except Exception as error:
        _log_failure_event("ingestion collection lease could not be released",
                           event="collection_lease_release_failed", job_id=job["job_id"],
                           collection=job["collection"], error_type=type(error).__name__)


def _handle_existing_job(client, queue_url: str, message: dict, job: dict, result: str) -> bool:
    if result == "busy":
        log.warning("collection lease is busy", extra={"event": "collection_lease_busy",
                                                         "job_id": job["job_id"],
                                                         "message_id": message.get("MessageId"),
                                                         "collection": job["collection"]})
        return True
    if result == "done":
        log.info("completed duplicate acknowledged", extra={"event": "completed_duplicate",
                                                              "job_id": job["job_id"],
                                                              "message_id": message.get("MessageId"),
                                                              "collection": job["collection"]})
        client.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
        return True
    return False


def _record_job_failure(state: State, job: dict | None, owner: str, message: dict, error: Exception,
                        acquired: bool, clock) -> None:
    _log_failure_event("ingestion job failed; retained for SQS retry or dead-letter handling",
                       event="job_failed", job_id=job.get("job_id") if job else None,
                       message_id=message.get("MessageId"), collection=job.get("collection") if job else None,
                       failure_code=_failure_code(error), error_type=type(error).__name__,
                       receive_count=(message.get("Attributes") or {}).get("ApproximateReceiveCount"))
    if acquired and job is not None:
        _persist_failure(state, job, owner, error, clock)


def _process_message(client, queue_url: str, state: State, allowed: frozenset[str], message: dict,
                     stop: threading.Event, runner, clock, timeout: int) -> None:
    receipt = message.get("ReceiptHandle")
    if _return_message_on_stop(client, queue_url, receipt, stop):
        return
    owner = uuid.uuid4().hex
    job = None
    acquired = False
    try:
        if not isinstance(receipt, str) or not receipt:
            raise ValueError("ingestion message has no receipt handle")
        job = parse_job(message.get("Body", ""), allowed)
        result = state.acquire(job, owner, int(clock()))
        if _handle_existing_job(client, queue_url, message, job, result):
            return
        acquired = True
        log.info("ingestion job acquired", extra={"event": "job_acquired", "job_id": job["job_id"],
                                                    "message_id": message.get("MessageId"),
                                                    "collection": job["collection"],
                                                    "ontology_version": job["ontology_version"],
                                                    "receive_count": (message.get("Attributes") or {}).get("ApproximateReceiveCount")})
        _run_acquired_job(client, queue_url, state, job, owner, receipt, stop, runner, clock, timeout)
    except Exception as error:
        _record_job_failure(state, job, owner, message, error, acquired, clock)
    finally:
        if acquired and job is not None:
            _release_lease(state, job, owner)


def process_once(client, queue_url: str, state: State, allowed: frozenset[str], *,
                 stop: threading.Event | None = None, runner=run_child, clock=time.time,
                 timeout: int = MAX_JOB_SECONDS) -> int:
    """Process one job; completed duplicates are acknowledged, failures remain for redrive."""
    stop = stop or threading.Event()
    if stop.is_set():
        return 0
    response = client.receive_message(QueueUrl=queue_url, WaitTimeSeconds=20, MaxNumberOfMessages=1,
                                     VisibilityTimeout=LEASE_SECONDS)
    messages = response.get("Messages") or []
    HEALTH_FILE.touch()
    for message in messages:
        _process_message(client, queue_url, state, allowed, message, stop, runner, clock, timeout)
    return len(messages)


def _execute_child(body: str) -> int:
    job = None
    try:
        job = parse_job(body, configured_collections())
        execute_job(job)
    except ValueError as error:
        _log_failure_event("ingestion child rejected job", event="child_failed",
                           failure_code="invalid_configuration", error_type=type(error).__name__)
        return 64
    except Exception as error:
        code = _failure_code(error)
        exit_code = {"backend_unavailable": 75, "backend_access_denied": 77,
                     "sweep_not_started": 78, "sweep_failed": 79}.get(code, 1)
        _log_failure_event("ingestion child execution failed", event="child_failed",
                   job_id=job.get("job_id") if job else None,
                   collection=job.get("collection") if job else None,
                   failure_code=code, error_type=type(error).__name__, exit_code=exit_code)
        return exit_code
    return 0


def main() -> None:
    configure_logging()
    if len(sys.argv) == 3 and sys.argv[1] == "--execute":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))   # so the sweep gives up its lock on the way out
        raise SystemExit(_execute_child(sys.argv[2]))

    import boto3

    queue_url = os.environ["KNOWLEDGE_INGESTION_QUEUE_URL"]
    allowed = configured_collections()
    table_name = os.environ["KNOWLEDGE_INGESTION_TABLE"]
    sqs = boto3.client("sqs")
    table = boto3.resource("dynamodb").Table(table_name)
    state = State(table)
    HEALTH_FILE.touch()
    stop = threading.Event()

    def request_stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        while not stop.is_set():
            try:
                process_once(sqs, queue_url, state, allowed, stop=stop)
            except Exception as error:
                _log_failure_event("ingestion queue poll failed", event="queue_poll_failed",
                                   failure_code=_failure_code(error), error_type=type(error).__name__)
                stop.wait(5)
    finally:
        stop.set()


if __name__ == "__main__":
    main()