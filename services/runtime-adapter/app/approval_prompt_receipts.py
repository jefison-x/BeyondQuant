"""Durable, one-shot admission receipts for Product continuations."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

KEY = re.compile(r"approval-continuation-agent_approval_[0-9a-f]{32}\Z")
RESEARCH_KEY = re.compile(r"rdcontinuation_[0-9a-f]{32}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
RUN = re.compile(r"[0-9a-f]{32}\Z")
SCHEMA = "prompt-receipt.v1"


class _PromptReceipts:
    pattern: re.Pattern
    prefix = ""
    allow_prepared_retry = True

    def __init__(self, root: Path):
        self.root = root

    def _path(self, session, key):
        if not isinstance(key, str) or not self.pattern.fullmatch(key):
            raise ValueError("invalid continuation key")
        from .identifiers import validate_identifier
        validate_identifier(session, field="session_id")
        return self.root / (self.prefix + hashlib.sha256((session + "\0" + key).encode()).hexdigest() + ".json")

    @contextmanager
    def _locked(self, session, key):
        path = self._path(session, key)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield path

    @staticmethod
    def _read(path):
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        if (not isinstance(data, dict) or set(data) != {"schema_version", "scope", "digest", "state", "run_id"}
                or data["schema_version"] != SCHEMA or data["state"] not in {"prepared", "accepted"}
                or not isinstance(data["scope"], list) or len(data["scope"]) != 3
                or not all(isinstance(v,str) and v for v in data["scope"])
                or not isinstance(data["digest"],str) or not DIGEST.fullmatch(data["digest"])
                or (data["state"] == "prepared" and data["run_id"] is not None)
                or (data["state"] == "accepted" and (not isinstance(data["run_id"],str) or not RUN.fullmatch(data["run_id"])))):
            raise ValueError("invalid durable prompt receipt")
        return data

    @staticmethod
    def _write(path, data):
        fd, name = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, separators=(",", ":"), sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @staticmethod
    def _public(data):
        result = {"schema_version": SCHEMA, "state": data["state"] if data else "outcome_unknown"}
        if data and data["state"] == "accepted":
            result["run_id"] = data["run_id"]
        return result

    def inspect(self, session, key, digest, scope=None):
        if not DIGEST.fullmatch(digest):
            raise ValueError("invalid prompt content digest")
        with self._locked(session, key) as path:
            data = self._read(path)
            if data and (data["digest"] != digest or (scope is not None and data["scope"] != list(scope))):
                raise ValueError("prompt receipt content conflicts")
            return self._public(data)

    def prepare(self, session, key, digest, scope):
        if not DIGEST.fullmatch(digest) or len(scope) != 3 or not all(isinstance(v,str) and v for v in scope):
            raise ValueError("invalid prompt receipt scope")
        with self._locked(session, key) as path:
            data = self._read(path)
            if data:
                if data["digest"] != digest or data["scope"] != list(scope):
                    raise ValueError("prompt receipt identity conflicts")
                if data["state"] == "prepared" and not self.allow_prepared_retry:
                    raise ValueError("research continuation admission requires reconciliation")
            else:
                data = {"schema_version": SCHEMA, "scope": list(scope), "digest": digest,
                        "state": "prepared", "run_id": None}
                self._write(path, data)
            return self._public(data)

    def accept(self, session, key, digest, scope, run_id):
        if not isinstance(run_id, str) or not RUN.fullmatch(run_id):
            raise ValueError("invalid prompt run identity")
        with self._locked(session, key) as path:
            data = self._read(path)
            if not data or data["digest"] != digest or data["scope"] != list(scope):
                raise ValueError("prompt receipt is not prepared")
            if data["state"] != "prepared":
                raise ValueError("prompt receipt already accepted")
            data.update(state="accepted", run_id=run_id)
            self._write(path, data)


class ApprovalPromptReceipts(_PromptReceipts):
    pattern = KEY


class ResearchPromptReceipts(_PromptReceipts):
    # Use the same trusted Adapter-only volume with a disjoint filename space.
    # A crash after reservation may have crossed the Backend binding boundary.
    # Never return a retryable "prepared" state for a research continuation.
    pattern = RESEARCH_KEY
    prefix = "research-"
    allow_prepared_retry = False

    @staticmethod
    def _public(data):
        return _PromptReceipts._public(data if data and data["state"] == "accepted" else None)
