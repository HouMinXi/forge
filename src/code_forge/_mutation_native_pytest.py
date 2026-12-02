"""Pytest fixture seam for one waited native child.

The fixture does not launch or wait itself. The owning test creates the Popen,
waits for it, and passes that same object back. complete_child reads the
receipt the child wrote. It does not accept a caller-supplied hit list.
"""

import contextvars
import copy
import json
from pathlib import Path
import os
import subprocess
import sys

from mutmut.stats import record_trampoline_hit

OWNER = None
_ACTIVE_OWNER = contextvars.ContextVar("forge_native_child_owner", default=None)


def _set_active_owner(owner):
    """Set the owner for the current pytest node only."""
    _ACTIVE_OWNER.set(owner)


def child_command(request_label, *, code, target_args=None):
    """Use the owner established from the current validated node registration."""
    owner = _ACTIVE_OWNER.get()
    if owner is None:
        raise ValueError("request-mismatch")
    return owner.child_command(request_label, code=code, target_args=target_args)


def complete_child(request_label, *, process, receipt_path=None):
    """Consume one child receipt only after the same Popen has been waited."""
    owner = _ACTIVE_OWNER.get()
    if owner is None:
        raise ValueError("request-mismatch")
    return owner.complete_child(request_label, process=process, receipt_path=receipt_path)


class NativeChildFixture:
    """One request and its actual waited child."""

    def __init__(self, *, registration=None, evidence=None):
        self.requests = {}
        self.pending = {}
        self._registration = copy.deepcopy(registration)
        self._evidence = evidence
        self._launched_argv = None
        self._descriptor = None
        self._descriptor_ref = None

    def register(self, request_label, *, process, receipt_path):
        """Record the child this request is waiting for. Does not forward."""
        if request_label in self.requests:
            raise ValueError("request-consumed")
        if request_label in self.pending:
            raise ValueError("request-registered")
        self.pending[request_label] = {"process": process, "receipt_path": receipt_path}

    def publish_request(self, path, request_label, *, process, receipt_path):
        """Write the waited child so the stats process can read the same request."""
        path.write_text(
            json.dumps(
                {
                    "request": request_label,
                    "pid": process.pid,
                    "returncode": process.returncode,
                    "receipt": str(receipt_path),
                }
            )
        )

    def load_request(self, path):
        """Read one published request. A second label is a different request."""
        record = json.loads(Path(path).read_text())
        return record["request"], record

    def child_command(self, request_label, *, code, target_args=None):
        """Publish this node's request before returning its Forge bootstrap argv."""
        if (
            not isinstance(self._registration, dict)
            or self._evidence is None
            or request_label != self._registration.get("request_id")
        ):
            raise ValueError("request-mismatch")
        if type(code) is not str or not code:
            raise TypeError("child code must be a non-empty string")
        args = list(target_args or [])
        if any(type(arg) is not str for arg in args):
            raise TypeError("child arguments must be strings")
        from code_forge._mutation_native_compat import (
            _file_ref,
            _json_bytes,
            _publish_record,
        )

        descriptor = copy.deepcopy(self._registration)
        descriptor["child_argv"] = ["-c", code, *args]
        payload = _json_bytes(descriptor) + b"\n"
        evidence = Path(self._evidence)
        slot = descriptor["invocation_slot"]
        owner_id = f"request-{request_label}-slot-{slot:02d}"
        _publish_record(evidence, payload, {"owner_id": owner_id, "sequence": 0})
        descriptor_path = evidence / f"{owner_id}-child-000000.json"
        argv = [
            sys.executable,
            "-B",
            "-m",
            "code_forge._mutation_native_bootstrap",
            "child",
            "--descriptor",
            str(descriptor_path),
            "--request",
            request_label,
            "--",
            *descriptor["child_argv"],
        ]
        self._launched_argv = list(argv)
        self._descriptor = descriptor
        self._descriptor_ref = _file_ref(descriptor_path.name, payload)
        return argv

    def complete_child(self, request_label, *, process, receipt_path=None):
        if not isinstance(process, subprocess.Popen):
            raise ValueError("wait evidence must be the actual Popen")  # noqa: TRY004 - invalid wait evidence
        if process.poll() is None or not isinstance(process.returncode, int):
            raise ValueError("child has not been waited")
        if not isinstance(process.pid, int) or process.pid <= 0:
            raise ValueError("child pid is not positive")
        if (
            not isinstance(self._registration, dict)
            or self._launched_argv is None
            or request_label != self._registration.get("request_id")
            or list(process.args) != self._launched_argv
        ):
            raise ValueError("request-mismatch")
        if request_label in self.requests:
            raise ValueError("request-consumed")
        producer_id = self._registration["child_producer_id"]
        path = Path(self._evidence) / f"child-complete-{producer_id}-child-000000.json"
        if receipt_path is not None and Path(receipt_path) != path:
            raise ValueError("receipt-mismatch")
        if path.is_symlink() or not path.is_file():
            raise ValueError("receipt-missing")
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("receipt-mismatch")
        from code_forge._mutation_native_compat import (
            _file_ref,
            _json_bytes,
            validate_child_record,
        )

        try:
            receipt = json.loads(raw)
            if not isinstance(receipt, dict) or raw != _json_bytes(receipt) + b"\n":
                raise ValueError("receipt-mismatch")
        except (ValueError, TypeError) as exc:
            raise ValueError("receipt-mismatch") from exc
        expected_keys = {
            "version",
            "kind",
            "run_id",
            "invocation_slot",
            "request_id",
            "nodeid",
            "producer_id",
            "producer_pid",
            "producer_ppid",
            "request_descriptor_ref",
            "observed_selector",
            "config_readback",
            "hits",
            "value",
            "outcome",
            "exception_type",
            "returncode",
        }
        if (
            set(receipt) != expected_keys
            or receipt.get("version") != 1
            or receipt.get("kind") != "child-complete"
        ):
            raise ValueError("receipt-mismatch")
        request = dict(self._registration)
        from mutmut.mutation.trampoline import get_mutant_under_test

        request["selector"] = get_mutant_under_test()
        binding = {"producer_registry_ref": self._registration["producer_registry_ref"]}
        validation = validate_child_record(
            receipt,
            request=request,
            binding=binding,
            wait_returncode=process.returncode,
            waited_child_pid=process.pid,
            wait_owner_pid=os.getpid(),
        )
        if (
            receipt.get("run_id") != self._registration["run_id"]
            or receipt.get("invocation_slot") != self._registration["invocation_slot"]
            or receipt.get("request_id") != request_label
            or receipt.get("nodeid") != self._registration["nodeid"]
            or receipt.get("producer_id") != producer_id
            or receipt.get("producer_pid") != process.pid
            or receipt.get("producer_ppid") != os.getpid()
            or receipt.get("request_descriptor_ref") != self._descriptor_ref
            or receipt.get("config_readback")
            != self._registration["effective_ref"]["snapshot"]["fields"]
            or receipt.get("outcome") != "returned"
            or receipt.get("exception_type") is not None
            or type(receipt.get("value")) is not int
            or process.returncode != 0
        ):
            raise ValueError("receipt-mismatch")
        hits = receipt.get("hits")
        if (
            not isinstance(hits, list)
            or not hits
            or any(type(hit) is not str or not hit for hit in hits)
            or hits != sorted(set(hits))
        ):
            raise ValueError("receipt-mismatch")
        delivered = []
        for hit in hits:
            record_trampoline_hit(hit)
            delivered.append(hit)
        record = {
            "run_id": self._registration["run_id"],
            "invocation_slot": self._registration["invocation_slot"],
            "request_id": request_label,
            "producer_id": producer_id,
            "pid": process.pid,
            "returncode": process.returncode,
            "owner_pid": os.getpid(),
            "hits": delivered,
            "recorder_calls": len(delivered),
            "value": receipt["value"],
            "outcome": receipt["outcome"],
            "exception_type": receipt["exception_type"],
            "receipt_ref": _file_ref(path.name, raw),
            "validation": validation,
        }
        self.requests[request_label] = record
        return record

    def read_completion(self, request_label):
        """Return the stored record. Reading it again does not complete it."""
        return dict(self.requests[request_label])
