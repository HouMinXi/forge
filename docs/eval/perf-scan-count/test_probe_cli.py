"""Manual subprocess checks for the traversal probe; no timing assertions."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROBE = Path(__file__).with_name("probe.py")
ROOT = PROBE.resolve().parents[3]
PARSER = Path("src/code_forge/verify.py")
NEEDLE = b"    for line in diff_text.splitlines():\n"


@pytest.fixture
def source(tmp_path):
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    fixture = Path("scripts/perf_regression.py")
    (tmp_path / fixture.parent).mkdir()
    shutil.copyfile(ROOT / fixture, tmp_path / fixture)
    return tmp_path


def check(source, *, probe=PROBE):
    return subprocess.run(
        [sys.executable, str(probe), "--source", str(source), "--check"],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )


def results(completed, expected_exit):
    assert completed.returncode == expected_exit, completed.stderr
    assert not completed.stderr
    return json.loads(completed.stdout)["results"]


def test_second_complete_traversal_fails_without_changing_parser_output(source):
    parser = source / PARSER
    original = parser.read_bytes()
    assert original.count(NEEDLE) == 1
    clean = results(check(source), 0)
    parser.write_bytes(
        original.replace(
            NEEDLE,
            b"    lines = diff_text.splitlines()\n"
            b"    for _ in lines:\n"
            b"        pass\n"
            b"    for line in lines:\n",
        )
    )
    repeated = results(check(source), 1)

    assert [row["fixture"] for row in clean] == ["20-file", "40-file"]
    for good, bad, lines in zip(clean, repeated, (4060, 8120), strict=True):
        assert good["input_lines"] == bad["input_lines"] == lines
        assert good["input_sha256"] == bad["input_sha256"]
        assert good["output_sha256"] == bad["output_sha256"]
        assert good["within_budget"] is True
        assert bad["within_budget"] is False
        assert good["counts"] == {"splitlines_calls": 1, "iterations": 1, "visited_lines": lines}
        assert bad["counts"] == {"splitlines_calls": 1, "iterations": 2, "visited_lines": 2 * lines}

    parser.write_bytes(original)
    assert results(check(source), 0) == clean


def assert_measurement_error(result):
    assert result.returncode == 2, result.stderr
    assert not result.stdout
    assert "Measurement error:" in result.stderr


def test_missing_source_is_not_a_regression(tmp_path):
    assert_measurement_error(check(tmp_path / "missing"))


def test_missing_parser_is_not_a_regression(source):
    (source / PARSER).unlink()
    assert_measurement_error(check(source))


def test_broken_child_report_is_not_a_regression(source):
    parser = source / PARSER
    parser.write_bytes(parser.read_bytes() + b'\nprint("extra diagnostic in child stdout")\n')
    assert_measurement_error(check(source))


def test_one_over_budget_row_is_enough_to_fail_check(source):
    parser = source / PARSER
    original = parser.read_bytes()
    assert original.count(NEEDLE) == 1
    clean = results(check(source), 0)
    parser.write_bytes(
        original.replace(
            NEEDLE,
            b"    lines = diff_text.splitlines()\n"
            b"    if len(lines) == 8120:\n"
            b"        for _ in lines:\n"
            b"            pass\n"
            b"    for line in lines:\n",
        )
    )
    limited, over = results(check(source), 1)

    assert limited == clean[0]
    assert over["fixture"] == "40-file"
    assert over["within_budget"] is False
    assert over["counts"] == {"splitlines_calls": 1, "iterations": 2, "visited_lines": 16240}
    assert over["input_sha256"] == clean[1]["input_sha256"]
    assert over["output_sha256"] == clean[1]["output_sha256"]


def test_valid_json_with_inconsistent_verdict_is_measurement_error(source, tmp_path):
    probe = tmp_path / "inconsistent_probe.py"
    original = PROBE.read_text(encoding="utf-8")
    report = "    print(json.dumps(rows))"
    assert original.count(report) == 1
    probe.write_text(
        original.replace(report, '    rows[0]["within_budget"] = False\n' + report),
        encoding="utf-8",
    )

    assert_measurement_error(check(source, probe=probe))
