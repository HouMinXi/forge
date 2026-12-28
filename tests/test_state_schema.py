# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""Tests for forge.state -- schema round-trip, error handling, invariants."""

import json
from dataclasses import fields

import pytest

from code_forge.disposition import Disposition
from code_forge.errors import CorruptedStateError, SchemaVersionMismatchError
from code_forge.state import (
    SCHEMA_VERSION,
    Mode,
    State,
    StateFinding,
    Verdict,
    load_state,
    save_state,
)


def _make_finding(
    fid="f-001",
    fp="fp-001",
    source="L0",
    disp=Disposition.CONFIRMED,
    file_path="src/foo.py",
    line_range=None,
    desc="test finding",
    error=None,
    anchor=None,
    evidence_files=None,
):
    """Helper to construct a StateFinding with defaults."""
    return StateFinding(
        id=fid,
        fingerprint=fp,
        source=source,
        disposition=disp,
        file=file_path,
        line_range=line_range if line_range is not None else [10, 20],
        description=desc,
        error=error,
        anchor=anchor,
        evidence_files=evidence_files,
    )


class TestRoundTrip:
    """(a) save_state + load_state preserves all fields."""

    def test_round_trip_with_all_optional_fields(self, tmp_path):
        """SC-5: non-trivial fixture, 3+ findings, all optionals."""
        findings = [
            _make_finding(
                fid="f-001",
                fp="fp-001",
                source="L0",
                disp=Disposition.CONFIRMED,
                error="falsify raised",
                anchor={"before": "old", "after": "new"},
                evidence_files=["src/bar.py", "src/baz.py"],
            ),
            _make_finding(
                fid="f-002",
                fp="fp-002",
                source="L1",
                disp=Disposition.DISMISSED,
            ),
            _make_finding(
                fid="f-003",
                fp="fp-003",
                source="L0",
                disp=Disposition.UNCERTAIN,
                line_range=[1, 5],
            ),
        ]
        state = State(
            round=2,
            mode=Mode.CI,
            source_hash="abc123",
            findings=findings,
            fix_attempts={"fp-001": 2},
            verdict=Verdict.PENDING,
            converged=False,
        )
        path = tmp_path / "state.json"
        save_state(state, path)
        loaded = load_state(path)

        assert loaded is not None
        assert loaded.schema_version == SCHEMA_VERSION
        assert loaded.round == 2
        assert loaded.mode == Mode.CI
        assert loaded.source_hash == "abc123"
        assert loaded.verdict == Verdict.PENDING
        assert loaded.converged is False
        assert loaded.fix_attempts == {"fp-001": 2}
        assert len(loaded.findings) == 3

        # Verify enum reconstruction
        assert loaded.findings[0].disposition == Disposition.CONFIRMED
        assert loaded.findings[1].disposition == Disposition.DISMISSED
        assert loaded.findings[2].disposition == Disposition.UNCERTAIN

        # Verify optional fields preserved
        assert loaded.findings[0].error == "falsify raised"
        assert loaded.findings[0].anchor == {"before": "old", "after": "new"}
        assert loaded.findings[0].evidence_files == ["src/bar.py", "src/baz.py"]
        assert loaded.findings[1].error is None
        assert loaded.findings[1].anchor is None
        assert loaded.findings[1].evidence_files is None

        # Verify line_range stays list[int]
        assert loaded.findings[2].line_range == [1, 5]
        assert isinstance(loaded.findings[2].line_range, list)

        # Verify dispositions cache matches findings
        assert loaded.dispositions == {
            "f-001": Disposition.CONFIRMED,
            "f-002": Disposition.DISMISSED,
            "f-003": Disposition.UNCERTAIN,
        }


class TestMissingFile:
    """(b) Missing file -> load_state returns None (SC-3)."""

    def test_missing_file_returns_none(self, tmp_path):
        path = tmp_path / "nonexistent" / "state.json"
        result = load_state(path)
        assert result is None


class TestCorruptedJson:
    """(c) Corrupted JSON -> CorruptedStateError."""

    def test_corrupted_json_raises(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text("{not valid json")
        with pytest.raises(CorruptedStateError, match="cannot parse"):
            load_state(path)


class TestMalformedShapes:
    """Malformed JSON shapes are reported as CorruptedStateError."""

    @staticmethod
    def _state(**overrides):
        data = {
            "schema_version": SCHEMA_VERSION,
            "disposition_protocol_version": 1,
            "round": 0,
            "mode": "LOCAL",
            "findings": [],
            "dispositions": {},
            "fix_attempts": {},
            "verdict": "PENDING",
            "converged": False,
        }
        data.update(overrides)
        return json.dumps(data).encode()

    @pytest.mark.parametrize(
        "payload",
        [
            b"[]",
            b"null",
            b"\xff\xfe",
            b'{"schema_version": 1, "findings": "bad"}',
            b'{"schema_version": 1, "findings": [1]}',
            b'{"schema_version": 1, "dispositions": []}',
            b'{"schema_version": 1, "fix_attempts": []}',
        ],
    )
    def test_malformed_shape_raises_corrupted_state(self, tmp_path, payload):
        path = tmp_path / "state.json"
        path.write_bytes(payload)
        with pytest.raises(CorruptedStateError):
            load_state(path)

    def test_deeply_nested_json_raises_corrupted_state(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_bytes(b"[" * 10000)
        with pytest.raises(CorruptedStateError, match="cannot parse"):
            load_state(path)

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("infra_errors", "bad", "invalid infra_errors list"),
            ("promoted_fingerprints", "bad", "invalid promoted_fingerprints list"),
            ("promoted_fingerprints", [[]], "invalid promoted_fingerprints list"),
            ("cost", [], "invalid cost map"),
        ],
    )
    def test_malformed_field_raises_corrupted_state(self, tmp_path, field, value, message):
        path = tmp_path / "state.json"
        path.write_bytes(self._state(**{field: value}))
        with pytest.raises(CorruptedStateError, match=message):
            load_state(path)

    def test_unhashable_finding_id_raises_corrupted_state(self, tmp_path):
        path = tmp_path / "state.json"
        finding = {
            "id": [],
            "fingerprint": "fp",
            "source": "L0",
            "disposition": "CONFIRMED",
            "file": "x.py",
            "line_range": [1, 2],
            "description": "test",
        }
        path.write_bytes(self._state(findings=[finding], dispositions={}))
        with pytest.raises(CorruptedStateError, match="invalid finding or disposition"):
            load_state(path)


class TestSchemaMismatch:
    """(d) schema_version mismatch -> SchemaVersionMismatchError."""

    def test_schema_mismatch_raises(self, tmp_path):
        path = tmp_path / "state.json"
        data = {
            "schema_version": 999,
            "disposition_protocol_version": 1,
            "round": 0,
            "mode": "LOCAL",
            "findings": [],
            "dispositions": {},
            "fix_attempts": {},
            "verdict": "PENDING",
            "converged": False,
        }
        path.write_text(json.dumps(data))
        with pytest.raises(
            SchemaVersionMismatchError,
            match="schema_version=999",
        ):
            load_state(path)


class TestDispositionsCacheDrift:
    """(e) Dispositions cache out-of-sync -> CorruptedStateError (H1)."""

    def test_cache_drift_raises(self, tmp_path):
        path = tmp_path / "state.json"
        data = {
            "schema_version": SCHEMA_VERSION,
            "disposition_protocol_version": 1,
            "round": 0,
            "mode": "LOCAL",
            "findings": [
                {
                    "id": "f-001",
                    "fingerprint": "fp-001",
                    "source": "L0",
                    "disposition": "CONFIRMED",
                    "file": "x.py",
                    "line_range": [1, 2],
                    "description": "test",
                }
            ],
            "dispositions": {"f-001": "DISMISSED"},
            "fix_attempts": {},
            "verdict": "PENDING",
            "converged": False,
        }
        path.write_text(json.dumps(data))
        with pytest.raises(
            CorruptedStateError,
            match="dispositions cache out of sync",
        ):
            load_state(path)


class TestSaveRebuildsCacheFromFindings:
    """(f) save_state rebuilds dispositions cache from findings (H1)."""

    def test_manual_mutation_overwritten_on_save(self, tmp_path):
        findings = [
            _make_finding(fid="f-001", disp=Disposition.CONFIRMED),
        ]
        state = State(findings=findings)
        # Manually corrupt the cache
        state.dispositions = {"f-001": Disposition.DISMISSED}

        path = tmp_path / "state.json"
        save_state(state, path)

        loaded = load_state(path)
        assert loaded is not None
        # Cache was rebuilt from findings, not from manual mutation
        assert loaded.dispositions == {"f-001": Disposition.CONFIRMED}


class TestStateFindingVsParsersBaseFinding:
    """(g) Both Finding types importable in same module (B3)."""

    def test_no_import_collision(self):
        from code_forge.parsers.base import Finding  # noqa: F811
        from code_forge.state import StateFinding  # noqa: F811

        assert Finding is not StateFinding
        # Verify they have different fields
        finding_fields = {f.name for f in fields(Finding)}
        state_finding_fields = {f.name for f in fields(StateFinding)}
        assert finding_fields != state_finding_fields


class TestStateDefaultInstantiation:
    """SC-10: State dataclass instantiates with no arguments."""

    def test_no_args_instantiation(self):
        s = State()
        assert s.schema_version == SCHEMA_VERSION
        assert s.round == 0
        assert s.mode == Mode.LOCAL
        assert s.findings == []
        assert s.dispositions == {}
        assert s.fix_attempts == {}
        assert s.verdict == Verdict.PENDING
        assert s.converged is False


class TestAutoCreateDirectory:
    """SC-4: save_state creates .code-forge/ directory if it does not exist."""

    def test_auto_create_parent_dir(self, tmp_path):
        path = tmp_path / "sub" / "dir" / "state.json"
        assert not path.parent.exists()
        save_state(State(), path)
        assert path.exists()


class TestStateFindingFieldCount:
    """Guard: field-count assertion catches drift in _finding_from_dict.

    Adding a field to StateFinding without teaching _finding_from_dict
    to read it makes the field vanish on every state.json round trip,
    silently. This count is the tripwire; update it in the same commit
    that adds the field, after confirming the reader was updated too.
    """

    def test_field_count(self):
        expected = 20  # id, fingerprint, source, disposition, file,
        # line_range, description, error, anchor, evidence_files,
        # is_timeout, backend, severity, excerpt, falsify_reasoning,
        # evidence_downgrade (#46), diagnostic_kind, provider_failure,
        # receipt_subtype (W2-6), output_limit_reported
        assert len(fields(StateFinding)) == expected


class TestConsecutiveSurvivorRounds:
    """Test 17-18: consecutive_survivor_rounds serialization round-trip."""

    def test_save_state_includes_consecutive_survivor_rounds(self, tmp_path):
        """Test 17: save_state includes consecutive_survivor_rounds in JSON output."""
        state = State()
        state.consecutive_survivor_rounds = 2

        path = tmp_path / "state.json"
        save_state(state, path)

        data = json.loads(path.read_text())
        assert "consecutive_survivor_rounds" in data
        assert data["consecutive_survivor_rounds"] == 2

    def test_load_state_reads_consecutive_survivor_rounds(self, tmp_path):
        """Test 18: load_state reads consecutive_survivor_rounds; defaults to 0 for old state files."""
        # Case 1: new state file with consecutive_survivor_rounds
        state = State()
        state.consecutive_survivor_rounds = 3
        path = tmp_path / "state.json"
        save_state(state, path)

        loaded = load_state(path)
        assert loaded is not None
        assert loaded.consecutive_survivor_rounds == 3

        # Case 2: old state file without consecutive_survivor_rounds
        data = json.loads(path.read_text())
        del data["consecutive_survivor_rounds"]
        path.write_text(json.dumps(data))

        loaded = load_state(path)
        assert loaded is not None
        assert loaded.consecutive_survivor_rounds == 0


class TestCachedTokenCostRoundTrip:
    """total_cached_tokens persists and loads; absent key stays 0.

    Old state.json files predate the field, so load must default to 0
    rather than raise -- a cache-visibility field must not break
    resume of an older run.
    """

    def test_round_trip_total_cached(self, tmp_path):
        state = State(round=1, mode=Mode.CI, source_hash="abc")
        state.cost_total_cached = 6720
        path = tmp_path / "state.json"
        save_state(state, path)
        loaded = load_state(path)
        assert loaded.cost_total_cached == 6720

    def test_absent_key_loads_zero(self, tmp_path):
        state = State(round=1, mode=Mode.CI, source_hash="abc")
        path = tmp_path / "state.json"
        save_state(state, path)
        raw = json.loads(path.read_text())
        raw["cost"].pop("total_cached_tokens")
        path.write_text(json.dumps(raw))
        loaded = load_state(path)
        assert loaded.cost_total_cached == 0


def test_product_round_history_wraps_malformed_row(tmp_path, monkeypatch):
    from code_forge import state
    from tests.test_phase6_schema_coverage_credit import _earned_row

    monkeypatch.setattr(state, "validate_round_history", lambda *args, **kwargs: None)
    row = _earned_row(0, 1)
    row["l0_fingerprints"] = 123
    with pytest.raises(CorruptedStateError, match="invalid round history row"):
        state.product_round_history([row])
