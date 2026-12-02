"""mutmut adapter (spec Table: native source of truth = per-source .meta
files plus pytest plugin events).

Status rules that override mutmut's native labels:

- native exit 3 is labelled killed upstream but is pytest's internal
  error: it maps to runtime_error, never killed;
- native exit 1 (killed) is accepted only with plugin phase evidence of
  at least one executed assertion failure and zero harness errors;
- native exit 0 (survived) is accepted only with plugin evidence of at
  least one executed test and no failures or harness errors;
- a missing .meta for any selected source is a missing completion
  signal: the run goes on hold, never a zero-mutant pass.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from code_forge.mutation_engines import isolate, state
from code_forge.mutation_engines.adapters.base import (
    CapabilityReport,
    CapabilityState,
    ExecutionContext,
    InputEntry,
    InputSnapshot,
    MutationAdapter,
    isolation_probe_errors,
    sandbox_failure_result,
)
from code_forge.mutation_engines.pytest_report_plugin import PLUGIN_ID
from code_forge.mutation_engines.schemas import (
    ArtifactReference,
    BaselineRecord,
    BaselineState,
    Cleanup,
    CleanupState,
    CommandReceipt,
    Generation,
    InfrastructureError,
    Inventory,
    InventoryManifestEntry,
    NormalizedStatus,
    Outcome,
    RunIdentity,
    RunState,
    TargetDeclaration,
    TargetResult,
)
from code_forge.mutation_engines.targets import TargetSelection, _glob_to_regex

ADAPTER_ID = "python-mutmut"
ADAPTER_VERSION = "1"
SUPPORTED_MUTMUT_VERSION = "3.8.0"

_PLUGIN_MODULE = "code_forge.mutation_engines.pytest_report_plugin"
_PLUGIN_SRC_ROOT = str(Path(__file__).resolve().parents[3])
_FORGE_SRC_BIND = "/opt/forge-src"

_NO_TESTS_CODES = frozenset({5, 33})
_TIMEOUT_CODES = frozenset({36, 24, -24})


class AdapterError(Exception):
    """Internal adapter failure (recorded, never raised across run())."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _copy_snapshot_file(snapshot: InputSnapshot, entry: InputEntry, destination: Path) -> None:
    """Publish only manifest-checked bytes from one bounded source read."""
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as copied:
        temporary = Path(copied.name)
    try:
        digest = hashlib.sha256()
        with (Path(snapshot.root) / entry.path).open("rb") as source, temporary.open("wb") as copied:
            for chunk in iter(lambda: source.read(65536), b""):
                digest.update(chunk)
                copied.write(chunk)
        actual_digest = digest.hexdigest()
        if actual_digest != entry.digest:
            raise AdapterError(
                "snapshot digest mismatch for %r: manifest %s, file %s"
                % (entry.path, entry.digest, actual_digest)
            )
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _artifact(run_directory: Path, name: str, payload: bytes) -> ArtifactReference:
    state.publish(run_directory, name, payload)
    return ArtifactReference(
        relative_run_path="results/" + name,
        digest=hashlib.sha256(payload).hexdigest(),
        bytes=len(payload),
    )


def _source_digest(workspace: Path, src: Path) -> str:
    path = workspace / src
    try:
        return _sha256_file(path)
    except OSError:
        return ""


def _native_label(exit_code: int | None) -> str:
    if exit_code is None:
        return "not checked"
    return {
        0: "survived",
        1: "killed",
        2: "interrupted",
        3: "killed",
        34: "skipped",
        35: "suspicious",
        37: "caught by type check",
    }.get(exit_code, "suspicious")


def _load_event(events_dir: Path, run_id: str, mutant: str | None) -> dict | None:
    name = "%s__%s.json" % (
        _safe_component(run_id),
        _safe_component(mutant) if mutant else "baseline",
    )
    path = events_dir / name
    try:
        with open(path, "rb") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("plugin") != PLUGIN_ID:
        return None
    return data


def _safe_component(value: str) -> str:
    import re

    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value)
    return safe[:128] or "unknown"


def _event_identity_ok(event: dict, run_id: str, mutant: str | None) -> bool:
    return (
        event.get("final") is True
        and event.get("run_id") == run_id
        and (event.get("mutant_id") or None) == mutant
    )


def _harness_errors(event: dict) -> int:
    return (
        int(event.get("setup_errors", 0))
        + int(event.get("call_errors", 0))
        + int(event.get("teardown_errors", 0))
        + int(event.get("collection_errors", 0))
        + int(event.get("internal_errors", 0))
    )


def _event_proves_killed(event: dict | None, run_id: str, mutant: str) -> bool:
    if event is None or not _event_identity_ok(event, run_id, mutant):
        return False
    return int(event.get("failed_assertions", 0)) >= 1 and _harness_errors(event) == 0


def _event_proves_survived(event: dict | None, run_id: str, mutant: str) -> bool:
    if event is None or not _event_identity_ok(event, run_id, mutant):
        return False
    return (
        int(event.get("executed", 0)) >= 1
        and int(event.get("failed_assertions", 0)) == 0
        and _harness_errors(event) == 0
    )


def _map_outcome(
    exit_code: int | None, event: dict | None, run_id: str, mutant: str
) -> NormalizedStatus:
    """Translate a native exit code plus plugin evidence (spec status rules)."""
    if exit_code is None:
        return NormalizedStatus.PENDING
    if exit_code == 3:
        # pytest internal error: never killed, whatever mutmut labels it.
        return NormalizedStatus.RUNTIME_ERROR
    if exit_code == 1:
        return (
            NormalizedStatus.KILLED
            if _event_proves_killed(event, run_id, mutant)
            else NormalizedStatus.UNKNOWN
        )
    if exit_code == 0:
        return (
            NormalizedStatus.SURVIVED
            if _event_proves_survived(event, run_id, mutant)
            else NormalizedStatus.UNKNOWN
        )
    if exit_code in _NO_TESTS_CODES:
        return NormalizedStatus.NO_COVERAGE
    if exit_code in _TIMEOUT_CODES:
        return NormalizedStatus.TIMED_OUT
    if exit_code == 34:
        return NormalizedStatus.IGNORED
    if exit_code == 37:
        return NormalizedStatus.NONVIABLE
    if exit_code == 2:
        return NormalizedStatus.RUNTIME_ERROR
    return NormalizedStatus.UNKNOWN


class MutmutAdapter:
    """Python adapter driving mutmut under the isolation supervisor."""

    id = ADAPTER_ID

    # -- probe -------------------------------------------------------------

    def probe(self, target: TargetDeclaration, context: ExecutionContext) -> CapabilityReport:
        errors: list[InfrastructureError] = []
        evidence: list[str] = []
        python = shutil.which(context.approved_python) or (
            context.approved_python if os.path.exists(context.approved_python) else None
        )
        if python is None:
            errors.append(
                InfrastructureError(
                    code="missing-python",
                    phase="probe",
                    target_id=target.id,
                    message="approved python %r not found" % context.approved_python,
                    retryable=False,
                    evidence_refs=(),
                )
            )
            return CapabilityReport(
                state=CapabilityState.MISSING_DEPENDENCY,
                resolved_tool_version=None,
                evidence=tuple(evidence),
                errors=tuple(errors),
            )
        try:
            out = subprocess.run(
                [python, "-c", "import mutmut; print(mutmut.__version__)"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            out = None
            errors.append(
                InfrastructureError(
                    code="probe-exec-failed",
                    phase="probe",
                    target_id=target.id,
                    message="mutmut version probe failed: %s" % exc,
                    retryable=True,
                    evidence_refs=(),
                )
            )
        version = None
        if out is not None and out.returncode == 0:
            version = out.stdout.strip() or None
        if version is None:
            if not any(e.code == "probe-exec-failed" for e in errors):
                errors.append(
                    InfrastructureError(
                        code="missing-mutmut",
                        phase="probe",
                        target_id=target.id,
                        message="mutmut not importable by %s" % python,
                        retryable=False,
                        evidence_refs=(),
                    )
                )
            return CapabilityReport(
                state=CapabilityState.MISSING_DEPENDENCY,
                resolved_tool_version=None,
                evidence=tuple(evidence),
                errors=tuple(errors),
            )
        evidence.append("mutmut " + version)
        if version != SUPPORTED_MUTMUT_VERSION:
            return CapabilityReport(
                state=CapabilityState.UNSUPPORTED_VERSION,
                resolved_tool_version=version,
                evidence=tuple(evidence),
                errors=tuple(errors),
            )
        try:
            isolate.verify_isolation_support(context.cgroup_root)
        except isolate.IsolationUnavailable as exc:
            errors.extend(isolation_probe_errors(exc, target.id))
            return CapabilityReport(
                state=CapabilityState.UNAVAILABLE_ISOLATION,
                resolved_tool_version=version,
                evidence=tuple(evidence),
                errors=tuple(errors),
            )
        return CapabilityReport(
            state=CapabilityState.AVAILABLE,
            resolved_tool_version=version,
            evidence=tuple(evidence),
            errors=tuple(errors),
        )

    def _capture_registered(
        self,
        target: TargetDeclaration,
        selection: TargetSelection,
        snapshot: InputSnapshot,
        context: ExecutionContext,
        run_directory: Path,
    ) -> dict | None:
        """Capture one declaration before creating a workspace or running a tool."""
        from code_forge._mutation_native_compat import (
            canonicalize_native_exec_declaration,
            capture_native_exec_declaration,
            issue_baseline,
            validate_native_exec_declaration,
        )

        raw = capture_native_exec_declaration(environ=os.environ)
        if raw is None:
            return None
        declaration = validate_native_exec_declaration(raw)
        declared = next(item for item in declaration["tests"] if item["role"] == "target")
        if target.adapter != ADAPTER_ID or selection.target_id != target.id:
            raise ValueError("target-mismatch: declaration run does not match the selected target")
        target_source = declared["target_source"]
        test_source = declared["test_source"]
        if target_source not in selection.files:
            raise ValueError("target-mismatch: declared source is outside the selection")
        if not any(_glob_to_regex(pattern).match(target_source) for pattern in target.sources):
            raise ValueError("target-mismatch: declared source is outside the target")
        nodeid = declared["nodeid"]
        if not nodeid.startswith(test_source + "::"):
            raise ValueError("invalid-declaration: target nodeid does not match its test source")
        if not any(
            _glob_to_regex(pattern).match(nodeid) or _glob_to_regex(pattern).match(test_source)
            for pattern in target.tests
        ):
            raise ValueError("target-mismatch: declared test is outside the target")
        entries = {entry.path: entry for entry in snapshot.files}
        for path, digest_name in ((target_source, "target_sha256"), (test_source, "test_sha256")):
            entry = entries.get(path)
            if entry is None or entry.digest != declared[digest_name]:
                raise ValueError(
                    "snapshot-mismatch: declared artifact is absent from the input snapshot"
                )
        canonical = canonicalize_native_exec_declaration(declaration)
        evidence_dir = run_directory / "native-evidence"
        if evidence_dir.exists():
            raise ValueError("registered-evidence-already-exists: run directory is not fresh")
        evidence_dir.mkdir(mode=0o700)
        issue_baseline(evidence_dir, slot=0)
        capture = {
            "original_input_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "declaration_sha256": hashlib.sha256(canonical).hexdigest(),
            "target_id": target.id,
            "selection_target_id": selection.target_id,
            "selection_files": list(selection.files),
            "reviewed_source_id": snapshot.reviewed_source_id,
            "input_manifest_digest": snapshot.manifest_digest,
            "selection_digest": snapshot.selection_digest,
            "config_digest": context.config_digest,
            "execution_policy_digest": context.execution_policy_digest,
            "toolchain_fingerprint": context.toolchain_fingerprint,
            "run_id": context.run_id,
            "artifacts": {
                "target_source": {"path": target_source, "sha256": declared["target_sha256"]},
                "test_source": {"path": test_source, "sha256": declared["test_sha256"]},
            },
        }
        state.publish(
            run_directory,
            "registered-capture.json",
            json.dumps(capture, sort_keys=True).encode("utf-8"),
        )
        return {
            "raw": raw,
            "declaration": declaration,
            "evidence_dir": evidence_dir,
            "capture": capture,
            "descriptor": None,
            "run_id": None,
        }

    @staticmethod
    def _verify_registered_materialized(
        registered: dict,
        workspace: Path,
        sources: list[Path],
    ) -> None:
        """Recheck the declared source and test bytes after materialization."""
        declared = next(item for item in registered["declaration"]["tests"] if item["role"] == "target")
        for path_key, digest_key in (("target_source", "target_sha256"), ("test_source", "test_sha256")):
            path = workspace / declared[path_key]
            if path.is_symlink() or not path.is_file() or _sha256_file(path) != declared[digest_key]:
                raise ValueError(
                    "materialized-source-mismatch: declared artifact differs after materialization"
                )
        if declared["target_source"] not in {str(source) for source in sources}:
            raise ValueError("target-mismatch: materialized source is not selected")

    # -- run ---------------------------------------------------------------

    def run(
        self,
        target: TargetDeclaration,
        selection: TargetSelection,
        snapshot: InputSnapshot,
        context: ExecutionContext,
    ) -> TargetResult:
        run_directory = state.run_dir(context.state_root, context.run_id)
        run_directory.mkdir(parents=True, exist_ok=True)
        receipts: list[CommandReceipt] = []
        artifacts: list[ArtifactReference] = []
        infra_errors: list[InfrastructureError] = []
        identity = RunIdentity(
            run_id=context.run_id,
            reviewed_source_id=snapshot.reviewed_source_id,
            input_manifest_digest=snapshot.manifest_digest,
            selection_digest=snapshot.selection_digest,
            config_digest=context.config_digest,
            execution_policy_digest=context.execution_policy_digest,
            toolchain_fingerprint=context.toolchain_fingerprint,
            target_id=target.id,
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            tool_version=SUPPORTED_MUTMUT_VERSION,
        )

        registered = self._capture_registered(target, selection, snapshot, context, run_directory)
        workspace = Path(tempfile.mkdtemp(prefix="forge-mutmut-"))
        events_dir = workspace / "events"
        events_dir.mkdir()
        baseline_record: BaselineRecord | None = None
        try:
            self._materialize(snapshot, workspace)
            sources = self._selected_sources(target, snapshot, workspace)
            if registered is not None:
                self._verify_registered_materialized(registered, workspace, sources)
            self._write_mutmut_config(target, workspace, sources)

            baseline_control = self._prepare_registered_control(
                workspace, context, "baseline", registered
            )
            baseline, baseline_receipt = self._run_baseline(
                target, selection, workspace, events_dir, context, baseline_control
            )
            receipts.append(baseline_receipt)
            baseline_event_ref = _artifact(
                run_directory,
                "events__baseline.json",
                (events_dir / ("%s__baseline.json" % _safe_component(context.run_id))).read_bytes()
                if (events_dir / ("%s__baseline.json" % _safe_component(context.run_id))).exists()
                else b"{}",
            )
            baseline_record = BaselineRecord(
                state=baseline,
                test_count=self._baseline_test_count(events_dir, context.run_id),
                command_receipt=baseline_receipt,
                native_evidence=(baseline_event_ref,),
            )

            if baseline is not BaselineState.PASSED:
                return TargetResult(
                    identity=identity,
                    target_id=target.id,
                    adapter_id=ADAPTER_ID,
                    adapter_version=ADAPTER_VERSION,
                    tool_version=SUPPORTED_MUTMUT_VERSION,
                    run_state=RunState.COMPLETE,
                    reason_code="baseline-not-passed",
                    baseline=baseline_record,
                    generation=Generation(
                        inventory_artifact=baseline_event_ref,
                        completion_evidence=baseline_event_ref,
                        extractor_version=ADAPTER_VERSION,
                    ),
                    inventory=Inventory(generated=0, selected=0, excluded=0, completed=0, manifest=()),
                    outcomes=(),
                    native_artifacts=tuple(artifacts),
                    command_receipts=tuple(receipts),
                    infrastructure_errors=tuple(infra_errors),
                    cleanup=Cleanup(
                        state=CleanupState.COMPLETE,
                        owned_group_empty=True,
                        owned_mounts_removed=True,
                        errors=(),
                    ),
                )

            mutmut_receipt = self._run_mutmut(
                workspace, events_dir, context, target, snapshot, registered
            )
            receipts.append(mutmut_receipt)
            if (workspace / "native-command.log").is_file():
                shutil.copy2(workspace / "native-command.log", run_directory / "native-command.log")
            if registered is not None and (workspace / "native-evidence").is_dir():
                shutil.copytree(
                    workspace / "native-evidence", run_directory / "native-evidence", dirs_exist_ok=True
                )

            if (
                registered is not None
                and not (workspace / "native-evidence" / "native-result-child-000000.json").is_file()
            ):
                diagnosis = _artifact(
                    run_directory,
                    "native-incomplete.json",
                    json.dumps(
                        {
                            "status": "incomplete",
                            "reason": "missing-completion",
                            "exit_code": mutmut_receipt.exit_code,
                            "timeout": mutmut_receipt.timeout,
                        },
                        sort_keys=True,
                    ).encode("utf-8"),
                )
                return TargetResult(
                    identity=identity,
                    target_id=target.id,
                    adapter_id=ADAPTER_ID,
                    adapter_version=ADAPTER_VERSION,
                    tool_version=SUPPORTED_MUTMUT_VERSION,
                    run_state=RunState.INCOMPLETE,
                    reason_code="missing-completion",
                    baseline=baseline_record,
                    generation=Generation(
                        inventory_artifact=diagnosis,
                        completion_evidence=diagnosis,
                        extractor_version=ADAPTER_VERSION,
                    ),
                    inventory=Inventory(generated=0, selected=0, excluded=0, completed=0, manifest=()),
                    outcomes=(),
                    native_artifacts=tuple(artifacts) + (diagnosis,),
                    command_receipts=tuple(receipts),
                    infrastructure_errors=tuple(infra_errors),
                    cleanup=Cleanup(
                        state=CleanupState.COMPLETE,
                        owned_group_empty=True,
                        owned_mounts_removed=True,
                        errors=(),
                    ),
                )

            meta_by_source, missing_meta = self._collect_meta(workspace, sources)
            meta_bundle = _artifact(
                run_directory,
                "mutmut-meta.json",
                json.dumps(
                    {str(src): meta for src, meta in meta_by_source.items()},
                    sort_keys=True,
                ).encode("utf-8"),
            )
            artifacts.append(meta_bundle)

            outcomes, event_artifacts = self._build_outcomes(
                meta_by_source, events_dir, context.run_id, run_directory, workspace, registered
            )
            artifacts.extend(event_artifacts)

            generated = sum(len(m["exit_code_by_key"]) for m in meta_by_source.values())
            completed = sum(
                1
                for m in meta_by_source.values()
                for code in m["exit_code_by_key"].values()
                if code is not None
            )
            manifest = tuple(
                InventoryManifestEntry(
                    mutant_id=key,
                    source_path=str(src),
                    source_digest=_source_digest(workspace, src),
                    operator="mutmut",
                    selected=True,
                    exclusion=None,
                )
                for src, meta in meta_by_source.items()
                for key in meta["exit_code_by_key"]
            )
            if missing_meta:
                infra_errors.append(
                    InfrastructureError(
                        code="missing-completion",
                        phase="parse",
                        target_id=target.id,
                        message="no .meta for selected sources: %s"
                        % ", ".join(sorted(str(s) for s in missing_meta)),
                        retryable=True,
                        evidence_refs=(meta_bundle,),
                    )
                )
            native_incomplete = registered is not None and any(
                outcome.normalized_status == NormalizedStatus.UNKNOWN for outcome in outcomes
            )
            return TargetResult(
                identity=identity,
                target_id=target.id,
                adapter_id=ADAPTER_ID,
                adapter_version=ADAPTER_VERSION,
                tool_version=SUPPORTED_MUTMUT_VERSION,
                run_state=RunState.INCOMPLETE
                if missing_meta or native_incomplete
                else RunState.COMPLETE,
                reason_code="missing-completion"
                if missing_meta
                else "native-evidence-incomplete"
                if native_incomplete
                else "complete",
                baseline=baseline_record,
                generation=Generation(
                    inventory_artifact=meta_bundle,
                    completion_evidence=meta_bundle,
                    extractor_version=ADAPTER_VERSION,
                ),
                inventory=Inventory(
                    generated=generated,
                    selected=generated,
                    excluded=0,
                    completed=completed,
                    manifest=manifest,
                ),
                outcomes=tuple(outcomes),
                native_artifacts=tuple(artifacts),
                command_receipts=tuple(receipts),
                infrastructure_errors=tuple(infra_errors),
                cleanup=Cleanup(
                    state=CleanupState.COMPLETE,
                    owned_group_empty=True,
                    owned_mounts_removed=True,
                    errors=(),
                ),
            )
        except (isolate.CgroupCleanupError, isolate.IsolationUnavailable) as exc:
            return sandbox_failure_result(
                exc, identity, run_directory, baseline_record, receipts, artifacts
            )
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    def _materialize(self, snapshot: InputSnapshot, workspace: Path) -> None:
        for entry in snapshot.files:
            destination = workspace / entry.path
            destination.parent.mkdir(parents=True, exist_ok=True)
            if entry.symlink_target is not None:
                target = Path(entry.symlink_target)
                if target.is_absolute() or ".." in target.parts:
                    raise AdapterError(
                        "snapshot symlink escapes workspace: %r -> %r"
                        % (entry.path, entry.symlink_target)
                    )
                os.symlink(entry.symlink_target, destination)
                continue
            _copy_snapshot_file(snapshot, entry, destination)
            os.chmod(destination, entry.mode & 0o777)

    def _selected_sources(
        self, target: TargetDeclaration, snapshot: InputSnapshot, workspace: Path
    ) -> list[Path]:
        patterns = [_glob_to_regex(p) for p in target.sources]
        selected: list[Path] = []
        for entry in snapshot.files:
            if entry.symlink_target is not None:
                continue
            if any(pattern.match(entry.path) for pattern in patterns):
                selected.append(Path(entry.path))
        if not selected:
            raise AdapterError("no selected sources for target %r in snapshot" % target.id)
        return sorted(selected)

    def _prepare_registered_control(
        self, workspace: Path, context: ExecutionContext, arm: str, registered: dict | None = None
    ) -> dict | None:
        if registered is None:
            return None
        declaration = registered["declaration"]
        tests = declaration.get("tests")
        # The current controlled input binds one immutable source file.
        # Admit its exact declared nodes; never fall back to ordinary argv
        # for a declaration that cannot be represented by this mount.
        if (
            not isinstance(tests, list)
            or not tests
            or not all(isinstance(entry, dict) for entry in tests)
        ):
            raise ValueError("controlled-input-invalid: registered test list is invalid")
        [declared] = [entry for entry in tests if entry.get("role") == "target"]
        test_source = declared["test_source"]
        nodeid = declared["nodeid"]
        relative = Path(test_source)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or any(
                entry["nodeid"].split("::", 1)[0] != test_source
                or entry["test_source"] != test_source
                or entry["test_sha256"] != declared["test_sha256"]
                for entry in tests
            )
        ):
            raise ValueError(
                "controlled-input-invalid: registered nodes must bind one immutable test file"
            )
        collection_argv = tuple("/input/" + entry["nodeid"] for entry in tests)
        original = workspace / relative
        if not original.is_file():
            raise ValueError("controlled-input-invalid: registered test file is missing")
        source_bytes = original.read_bytes()
        digest = hashlib.sha256(source_bytes).hexdigest()
        if digest != declared.get("test_sha256"):
            raise ValueError(
                "controlled-input-source-mismatch: registered test digest differs from its declaration"
            )
        source_root = workspace / ".forge-controlled-input"
        copied = source_root / relative
        copied.parent.mkdir(parents=True, exist_ok=True)
        copied.write_bytes(source_bytes)
        cache = workspace / (".forge-controlled-cache-" + arm)
        cache.mkdir()
        if any(cache.iterdir()):
            raise ValueError("controlled-input-cache-not-empty: registered cache was not created empty")
        python = Path(shutil.which(context.approved_python) or context.approved_python)
        real_prefix = python.resolve().parents[1]
        alias_prefix = Path(os.readlink(python)).parents[1] if python.is_symlink() else real_prefix
        ro_binds = [
            (str(source_root), "/input"),
            (str(python.parents[1]), str(python.parents[1])),
            (str(real_prefix), str(real_prefix)),
        ]
        if str(alias_prefix) != str(real_prefix):
            ro_binds.append((str(real_prefix), str(alias_prefix)))
        return {
            "binding": {
                "source_root": "/input",
                "test_source": test_source,
                "test_sha256": digest,
                "input_destination": "/input",
                "cache_path": "/cache",
                "cache_destination": "/cache",
                "pytest_argv": ["/input/" + nodeid],
            },
            "selected_node": nodeid,
            "collection_argv": collection_argv,
            "ro_binds": tuple(ro_binds),
            "rw_binds": ((str(cache), "/cache"),),
            "host": {
                "source_root": str(source_root),
                "cache": str(cache),
                "bytes": len(source_bytes),
                "sha256": digest,
            },
            "evidence_dir": registered["evidence_dir"],
        }

    def _write_mutmut_config(
        self,
        target: TargetDeclaration,
        workspace: Path,
        sources: list[Path],
        control: dict | None = None,
    ) -> None:
        source_args = ",".join(str(s) for s in sources)
        test_selection = (
            "\n ".join(control["collection_argv"]) if control is not None else " ".join(target.tests)
        )
        rootdir = "\n --rootdir=/input" if control is not None else ""
        (workspace / "setup.cfg").write_text(
            "[mutmut]\n"
            "source_paths=%s\n"
            "pytest_add_cli_args=-p %s%s\n"
            "pytest_add_cli_args_test_selection=%s\n"
            % (source_args, _PLUGIN_MODULE, rootdir, test_selection),
            encoding="utf-8",
        )

    def _sandbox_env(
        self, context: ExecutionContext, mutant_id: str | None = None, control: dict | None = None
    ) -> tuple[tuple[str, str], ...]:
        python_paths = [_FORGE_SRC_BIND] + [
            "/opt/extra-%d" % i for i in range(len(context.extra_python_paths))
        ]
        if control is not None:
            python_paths.append("/input")
        env = [
            (
                "PATH",
                "/opt/recorder:/opt/cargo:/opt/rustup/toolchains/1.88.0-x86_64-unknown-linux-gnu/bin:/opt/node-0:/usr/bin:/bin",
            ),
            ("HOME", "/workspace"),
            ("FORGE_GO_JOURNAL", "/workspace/go-journal.jsonl"),
            ("FORGE_REAL_GO", "/opt/realgo/go"),
            ("GOROOT", "/usr/lib/go-1.22"),
            ("RUSTUP_HOME", "/opt/rustup"),
            ("CARGO_HOME", "/opt/cargo-home"),
            ("GOFLAGS", "-mod=mod"),
            ("GOPROXY", "off"),
            ("GO111MODULE", "on"),
            ("PYTHONPATH", ":".join(python_paths)),
            ("FORGE_MUTATION_EVENTS_DIR", "/workspace/events"),
            ("FORGE_MUTATION_RUN_ID", context.run_id),
        ]
        if mutant_id:
            env.append(("MUTANT_UNDER_TEST", mutant_id))
        if control is not None:
            env.append(("PYTHONPYCACHEPREFIX", "/cache"))
        return tuple(env)

    def _extra_binds(self, context: ExecutionContext) -> tuple[tuple[str, str], ...]:
        binds = [(_PLUGIN_SRC_ROOT, _FORGE_SRC_BIND)]
        binds += [(host, "/opt/extra-%d" % i) for i, host in enumerate(context.extra_python_paths)]
        for index, host in enumerate(context.extra_node_paths):
            binds.append((host, "/opt/node-%d" % index))
        return tuple(binds)

    def _run_sandboxed(
        self,
        context: ExecutionContext,
        argv: tuple[str, ...],
        timeout: int,
        workspace: Path,
        receipt_id: str,
        target_id: str,
        mutant_id: str | None = None,
        extra_binds: tuple[tuple[str, str], ...] = (),
        extra_rw_binds: tuple[tuple[str, str], ...] = (),
        control: dict | None = None,
    ) -> tuple[int, bool, CommandReceipt]:
        spec = isolate.SandboxSpec(
            run_id=context.run_id + "-" + receipt_id[:24],
            command=argv,
            cwd="/workspace",
            memory_mb=context.memory_mb,
            pids=context.pids,
            workspace_mb=context.workspace_mb,
            env=self._sandbox_env(context, mutant_id, control),
            workspace_host=str(workspace),
            extra_ro_binds=self._extra_binds(context) + extra_binds,
            extra_rw_binds=extra_rw_binds,
        )
        supervisor = isolate.Supervisor(spec, context.cgroup_root)
        thread = isolate.SupervisorThread(supervisor)
        started = _utcnow()
        thread.start()
        timed_out = False
        try:
            thread.wait_started(timeout=60)
            try:
                code = supervisor.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                code = -1
            # Read inside the try, so an interrupt here still tears down and joins.
            memory_peak = supervisor.read_resource_peak("memory.peak")
        except BaseException as exc:
            # The in-flight error (including KeyboardInterrupt, SystemExit or
            # CancelledError) is the one that propagates. A cgroup cleanup
            # failure rides along as a note instead of replacing it.
            try:
                supervisor.teardown()
            except isolate.CgroupCleanupError as cleanup:
                isolate.attach_note(exc, str(cleanup))
                if isinstance(exc, isolate.IsolationUnavailable):
                    exc.cleanup_failure = cleanup
            finally:
                thread.join(timeout=30)
            raise
        cleanup_failure: isolate.CgroupCleanupError | None = None
        try:
            supervisor.teardown()
        except isolate.CgroupCleanupError as cleanup:
            cleanup_failure = cleanup
        finally:
            thread.join(timeout=30)
        python_path = shutil.which(context.approved_python) or context.approved_python
        receipt = CommandReceipt(
            id=receipt_id,
            run_id=context.run_id,
            target_id=target_id,
            executable_digest=(
                _sha256_file(Path(python_path))
                if os.path.exists(python_path)
                else _sha256_text(context.approved_python)
            ),
            argv=argv,
            started_at=started,
            finished_at=_utcnow(),
            exit_code=code,
            signal=None,
            timeout=timed_out,
            applied_limits={
                "memory_mb": context.memory_mb,
                "pids": context.pids,
                "workspace_mb": context.workspace_mb,
            },
            resource_events={"memory_peak_bytes": memory_peak},
            evidence_refs=(),
        )
        if cleanup_failure is not None:
            # Fail closed: a run cgroup left behind means the host is not in
            # the state the next run assumes, so the run is not reported as
            # completed. The receipt and exit code stay on the error.
            cleanup_failure.receipt = receipt
            cleanup_failure.exit_code = code
            cleanup_failure.timed_out = timed_out
            raise cleanup_failure
        return code, timed_out, receipt

    def _run_baseline(
        self,
        target: TargetDeclaration,
        selection: TargetSelection,
        workspace: Path,
        events_dir: Path,
        context: ExecutionContext,
        control: dict | None = None,
    ) -> tuple[BaselineState, CommandReceipt]:
        selection_argv = control["collection_argv"] if control is not None else tuple(target.tests)
        rootdir = ("--rootdir=/input",) if control is not None else ()
        argv = (
            (
                context.approved_python,
                "-m",
                "pytest",
                "-p",
                _PLUGIN_MODULE,
                "-q",
                "-p",
                "no:cacheprovider",
            )
            + rootdir
            + selection_argv
        )
        if control is not None:
            (control["evidence_dir"] / "registered-controlled-input-baseline.json").write_text(
                json.dumps(
                    {
                        "host": control["host"],
                        "ro_binds": control["ro_binds"],
                        "rw_binds": control["rw_binds"],
                        "binding": control["binding"],
                    },
                    sort_keys=True,
                )
                + "\n"
            )
        code, timed_out, receipt = self._run_sandboxed(
            context,
            argv,
            target.budget.baseline_seconds,
            workspace,
            "baseline-" + context.run_id,
            target.id,
            extra_binds=control["ro_binds"] if control is not None else (),
            extra_rw_binds=control["rw_binds"] if control is not None else (),
            control=control,
        )
        event = _load_event(events_dir, context.run_id, None)
        if timed_out:
            return BaselineState.UNKNOWN, receipt
        if event is None or not _event_identity_ok(event, context.run_id, None):
            return BaselineState.UNKNOWN, receipt
        executed = int(event.get("executed", 0))
        if executed == 0:
            return BaselineState.EMPTY, receipt
        if _harness_errors(event) > 0:
            return BaselineState.UNSTABLE, receipt
        if int(event.get("failed_assertions", 0)) > 0:
            return BaselineState.FAILED, receipt
        if code != 0:
            return BaselineState.UNKNOWN, receipt
        return BaselineState.PASSED, receipt

    def _baseline_test_count(self, events_dir: Path, run_id: str) -> int:
        event = _load_event(events_dir, run_id, None)
        if event is None or not _event_identity_ok(event, run_id, None):
            return 0
        return int(event.get("executed", 0))

    def _admit_native(
        self,
        workspace: Path,
        context: ExecutionContext,
        target: TargetDeclaration,
        snapshot,
        registered: dict,
        control: dict | None = None,
    ) -> None:
        """Issue this invocation's registry and bind its exact owner identities."""
        import hashlib
        import json

        from code_forge._mutation_native_compat import (
            issue_native,
            measure_native_installation,
            prepare_native_binding,
            publish_native_owner_limits,
            registered_owner_limits,
            validate_native_binding,
        )
        from code_forge.mutation import (
            _native_binding_context,
            _native_binding_limits,
            _native_binding_roots,
        )

        evidence_dir = registered["evidence_dir"]
        issue_native(evidence_dir, "registered", run_dir="/workspace/native-evidence")
        registry_bytes = (evidence_dir / "registry.json").read_bytes()
        registry = json.loads(registry_bytes)
        binding_context = _native_binding_context("native")
        binding_context.update(measure_native_installation(Path(context.approved_python)))
        payload = registered_owner_limits(
            registry["run_id"],
            memory_mb=context.memory_mb,
            pids=context.pids,
            workspace_mb=context.workspace_mb,
            process_headroom_mb=context.process_headroom_mb,
            timeout=target.budget.total_seconds,
        )
        limits = _native_binding_limits()
        limits["owner_limits_ref"] = publish_native_owner_limits(evidence_dir, payload)
        binding_context.update(
            run_id=registry["run_id"],
            reviewed_source_id=snapshot.reviewed_source_id,
            input_manifest_digest=snapshot.manifest_digest,
            selection_digest=snapshot.selection_digest,
            existing_config_digest=context.config_digest,
            execution_policy_digest=context.execution_policy_digest,
            target_id=target.id,
            producer_registry_ref={
                "name": "registry.json",
                "bytes": len(registry_bytes),
                "sha256": hashlib.sha256(registry_bytes).hexdigest(),
            },
        )
        roots = _native_binding_roots()
        roots["project"]["namespace"] = "sandbox"
        roots["project"]["absolute_path"] = "/workspace"
        bound = prepare_native_binding(
            raw=registered["raw"],
            launcher="registered",
            phase_kind="native",
            context=binding_context,
            roots=roots,
            limits=limits,
        )
        descriptor_bytes = json.dumps(bound["run_descriptor"], sort_keys=True).encode() + b"\n"
        validate_native_binding(bound, roots=bound["run_descriptor"]["roots"], phase_kind="native")
        if control is not None:
            bound["controlled_input"] = control["binding"]
        issued = issue_native(
            evidence_dir,
            "registered",
            descriptor_bytes=descriptor_bytes,
            run_dir="/workspace/native-evidence",
        )
        carried = json.loads(issued["descriptor"])
        carried["binding"] = bound
        registered["descriptor"] = json.dumps(carried, sort_keys=True)
        registered["run_id"] = bound["run_descriptor"]["run_id"]
        published = (evidence_dir / "descriptor-native-registered.json").read_bytes()
        if hashlib.sha256(published).hexdigest() != hashlib.sha256(descriptor_bytes).hexdigest():
            raise ValueError("descriptor-mismatch: published bytes differ from the issued descriptor")

    def _run_mutmut(
        self,
        workspace: Path,
        events_dir: Path,
        context: ExecutionContext,
        target: TargetDeclaration,
        snapshot=None,
        registered: dict | None = None,
    ) -> CommandReceipt:
        control = None
        if registered is not None:
            control = self._prepare_registered_control(workspace, context, "mutmut", registered)
            if control is not None:
                self._write_mutmut_config(
                    target, workspace, self._selected_sources(target, snapshot, workspace), control
                )
                (registered["evidence_dir"] / "registered-controlled-input.json").write_text(
                    json.dumps(
                        {
                            "host": control["host"],
                            "ro_binds": control["ro_binds"],
                            "rw_binds": control["rw_binds"],
                            "binding": control["binding"],
                        },
                        sort_keys=True,
                    )
                    + "\n"
                )
            self._admit_native(workspace, context, target, snapshot, registered, control)
            projected = workspace / "native-evidence"
            projected.mkdir()
            names = {
                "registry.json",
                "lease-native.json",
                "owner-limits-child-000000.json",
                "issued-native-registered.json",
                "issued-native-registered-digest-child-000000.json",
                "descriptor-native-registered.json",
            }
            registry = json.loads((registered["evidence_dir"] / "registry.json").read_text())
            names.update(
                ref["name"]
                for ref in registry.get("leases", [])
                if isinstance(ref, dict) and isinstance(ref.get("name"), str)
            )
            for name in sorted(names):
                source = (registered["evidence_dir"] / name).read_bytes()
                (projected / name).write_bytes(source)
                if (
                    hashlib.sha256((projected / name).read_bytes()).hexdigest()
                    != hashlib.sha256(source).hexdigest()
                ):
                    raise ValueError("descriptor-mismatch: projected bytes differ")
            descriptor = registered["descriptor"]
            argv = (
                context.approved_python,
                "-m",
                "code_forge._mutation_native_bootstrap",
                "native",
                "--descriptor",
                descriptor,
                "--",
                "run",
            )
        else:
            argv = (context.approved_python, "-m", "mutmut", "run")
        if control is not None:
            argv = (
                "/bin/sh",
                "-c",
                'exec "$@" > /workspace/native-command.log 2>&1',
                "registered-native",
                *argv,
            )
        _code, _timed_out, receipt = self._run_sandboxed(
            context,
            argv,
            target.budget.total_seconds,
            workspace,
            "mutmut-" + context.run_id,
            target.id,
            extra_binds=control["ro_binds"] if control is not None else (),
            extra_rw_binds=control["rw_binds"] if control is not None else (),
            control=control,
        )
        return receipt

    @staticmethod
    def _collect_meta(workspace: Path, sources: list[Path]) -> tuple[dict[Path, dict], list[Path]]:
        meta_by_source: dict[Path, dict] = {}
        missing: list[Path] = []
        for src in sources:
            meta_path = workspace / "mutants" / (str(src) + ".meta")
            if not meta_path.exists():
                missing.append(src)
                continue
            try:
                with open(meta_path, "rb") as handle:
                    meta = json.load(handle)
            except (OSError, ValueError):
                missing.append(src)
                continue
            if not isinstance(meta, dict) or not isinstance(meta.get("exit_code_by_key"), dict):
                missing.append(src)
                continue
            meta_by_source[src] = meta
        return meta_by_source, missing

    def _build_outcomes(
        self,
        meta_by_source: dict[Path, dict],
        events_dir: Path,
        run_id: str,
        run_directory: Path,
        workspace: Path,
        registered: dict | None = None,
    ) -> tuple[list[Outcome], list[ArtifactReference]]:
        outcomes: list[Outcome] = []
        artifacts: list[ArtifactReference] = []
        registered_run = registered is not None and (workspace / "native-evidence").is_dir()
        declared_target = {}
        if registered_run:
            declared_tests = registered["declaration"].get("tests", [])
            targets = [
                entry
                for entry in declared_tests
                if isinstance(entry, dict) and entry.get("role") == "target"
            ]
            if len(targets) == 1:
                declared_target = targets[0]
        for src, meta in meta_by_source.items():
            for key, exit_code in meta["exit_code_by_key"].items():
                event = _load_event(events_dir, run_id, key)
                event_ref: tuple[ArtifactReference, ...] = ()
                event_name = "%s__%s.json" % (
                    _safe_component(run_id),
                    _safe_component(key),
                )
                event_path = events_dir / event_name
                if event_path.exists():
                    ref = _artifact(
                        run_directory,
                        "events__" + event_name,
                        event_path.read_bytes(),
                    )
                    artifacts.append(ref)
                    event_ref = (ref,)
                if registered_run and exit_code == 1:
                    from code_forge._mutation_native_compat import verified_kill

                    normalized = (
                        NormalizedStatus.KILLED
                        if verified_kill(
                            workspace / "native-evidence",
                            run_id=registered["run_id"],
                            key=key,
                            exit_code=exit_code,
                            target=declared_target,
                        )
                        else NormalizedStatus.UNKNOWN
                    )
                else:
                    normalized = _map_outcome(exit_code, event, run_id, key)
                outcomes.append(
                    Outcome(
                        mutant_id=key,
                        source_path=str(src),
                        source_digest=_source_digest(workspace, src),
                        location=key,
                        operator="mutmut",
                        native_status=_native_label(exit_code),
                        normalized_status=normalized,
                        test_evidence=event_ref,
                        native_evidence=(),
                    )
                )
        return outcomes, artifacts


def make_adapter() -> MutationAdapter:
    return MutmutAdapter()
