from dataclasses import FrozenInstanceError

import pytest

from code_forge.disposition import Disposition
from code_forge.falsify_real import FalsificationObservation, RealFalsifier
from code_forge.llm_invoke import FalsifyProtocolError, LLMResult
from code_forge.state import StateFinding


def finding(text="Touching half-open intervals are incorrectly included."):
    return StateFinding(
        id="l1-1",
        fingerprint="fingerprint-1",
        source="L1",
        disposition=Disposition.UNCERTAIN,
        file="intervals.py",
        line_range=[3, 3],
        description=text,
    )


@pytest.mark.parametrize(
    "verdict", [Disposition.CONFIRMED, Disposition.DISMISSED, Disposition.UNCERTAIN]
)
@pytest.mark.parametrize("observer_mode", ["off", "records", "attempts_mutation", "disk_error"])
def test_observer_does_not_change_completed_falsification(monkeypatch, verdict, observer_mode):
    calls = []
    rows = []

    def fake(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return LLMResult({"verdict": verdict.value, "reasoning": "Checked the comparison itself."})

    monkeypatch.setattr("code_forge.falsify_real.llm_invoke", fake)

    def observer(row):
        rows.append(row)
        if observer_mode == "attempts_mutation":
            with pytest.raises(FrozenInstanceError):
                row.disposition = Disposition.STYLE
        if observer_mode == "disk_error":
            raise OSError("private sidecar failed")
        return Disposition.STYLE

    source = finding()
    baseline = finding()
    auditor = object()
    original = RealFalsifier().falsify(baseline, host_audit=auditor)
    returned = RealFalsifier(observer=None if observer_mode == "off" else observer).falsify(
        source, host_audit=auditor
    )
    assert returned is original is verdict
    assert calls[0] == calls[1]
    assert calls[1][1]["host_audit"] is auditor
    assert source == baseline
    if observer_mode == "off":
        assert rows == []
    else:
        assert rows == [FalsificationObservation("fingerprint-1", "intervals.py", (3, 3), verdict)]
        source.line_range[0] = 4
        assert rows[0].line_range == (3, 3)
        assert not hasattr(rows[0], "description")
        assert not hasattr(rows[0], "falsify_reasoning")


def test_observer_sees_host_downgrade_not_model_reply(monkeypatch):
    monkeypatch.setattr(
        "code_forge.falsify_real.llm_invoke",
        lambda *args, **kwargs: LLMResult(
            {"verdict": "CONFIRMED", "reasoning": "numpy sorts this for you"}
        ),
    )
    rows = []
    source = finding("isinstance(x, numbers.Real) is True for numpy scalars")
    assert RealFalsifier(observer=rows.append).falsify(source) is Disposition.UNCERTAIN
    assert [r.disposition for r in rows] == [Disposition.UNCERTAIN]


def test_protocol_failure_is_not_an_observed_disposition(monkeypatch):
    monkeypatch.setattr("code_forge.falsify_real.llm_invoke", lambda *args, **kwargs: LLMResult({}))
    rows = []
    with pytest.raises(FalsifyProtocolError):
        RealFalsifier(observer=rows.append).falsify(finding())
    assert rows == []
