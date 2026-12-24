"""Validate surrounding context against immutable Git blobs, not live files."""

import json
import subprocess

import pytest

from code_forge.diff import parse_diff_hunks
from code_forge.source import compute_source_hash
from code_forge.verify import (
    _diff_validation_context,
    _reconstruct_post_image,
    parse_diff_files,
    run_verify,
    validate_excerpts_against_diff,
)


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True)


@pytest.fixture
def candidate(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    file = tmp_path / "CHANGELOG.md"
    lines = [f"context {i}" for i in range(1, 50)]
    lines[43] = ""
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "CHANGELOG.md")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[39] = "Document the new retention setting."
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "CHANGELOG.md")
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    excerpt = {
        "file": "CHANGELOG.md",
        "start_line": 37,
        "end_line": 44,
        "content": "\n".join(lines[35:43]),
        "rationale": "context",
    }
    return tmp_path, diff, excerpt


@pytest.fixture
def unstaged_gap(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    before = [f"line {n}" for n in range(1, 31)]
    path = tmp_path / "changed.py"
    path.write_text("\n".join(before) + "\n")
    git(tmp_path, "add", "changed.py")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    after = before.copy()
    after[4] = "changed five"
    after[19] = "changed twenty"
    path.write_text("\n".join(after) + "\n")
    diff = git(tmp_path, "diff", "-U3", "HEAD", "--", "changed.py")
    excerpt = {
        "file": "changed.py",
        "start_line": 5,
        "end_line": 10,
        "content": "\n".join(after[4:10]),
    }
    other = {
        "file": "changed.py",
        "start_line": 20,
        "end_line": 20,
        "content": after[19],
    }
    full = {
        "file": "changed.py",
        "start_line": 1,
        "end_line": 26,
        "content": "\n".join(after[:26]),
    }
    return tmp_path, diff, excerpt, other, full


def test_unstaged_zero_context_insert_reconstructs_without_shifting_base():
    base = "base 1\nbase 2\nbase 3\n"
    first = "a/f b/f\nindex 0000000..1111111 100644\n--- a/f\n+++ b/f\n@@ -0,0 +1,1 @@\n+new start\n"
    middle = "a/f b/f\nindex 0000000..1111111 100644\n--- a/f\n+++ b/f\n@@ -2,0 +3,1 @@\n+new middle\n"
    assert _reconstruct_post_image(base, first) == [
        "new start",
        "base 1",
        "base 2",
        "base 3",
    ]
    assert _reconstruct_post_image(base, middle) == [
        "base 1",
        "base 2",
        "new middle",
        "base 3",
    ]


def test_unstaged_zero_context_git_diff_recovers_gap(unstaged_gap):
    root, _, excerpt, _, _ = unstaged_gap
    diff = git(root, "diff", "-U0", "HEAD", "--", "changed.py")
    assert "@@ -5 +5 @@" in diff
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root) == []


def test_unstaged_crlf_diff_keeps_immutable_gap(unstaged_gap):
    root, diff, excerpt, _, _ = unstaged_gap
    crlf_diff = diff.replace("\n", "\r\n")
    assert validate_excerpts_against_diff(crlf_diff, [excerpt], cwd=root) == []


@pytest.mark.parametrize("staged", [False, True])
def test_unstaged_gap_with_crlf_file_keeps_context(tmp_path, staged):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    git(tmp_path, "config", "core.autocrlf", "false")
    path = tmp_path / "changed.py"
    before = [f"line {n}" for n in range(1, 31)]
    path.write_bytes(("\r\n".join(before) + "\r\n").encode())
    git(tmp_path, "add", "changed.py")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    after = before.copy()
    after[4] = "changed five"
    after[20] = "changed twenty-one"
    path.write_bytes(("\r\n".join(after) + "\r\n").encode())
    git(tmp_path, "config", "core.autocrlf", "false")
    if staged:
        git(tmp_path, "add", "changed.py")
    args = ["--cached"] if staged else []
    diff = subprocess.check_output(
        ["git", "diff", *args, "HEAD", "--", "changed.py"], cwd=tmp_path
    ).decode()
    assert " line 2\r\n" in diff
    assert path.read_bytes().count(b"\r\n") == len(after)
    excerpt = {"file": "changed.py", "start_line": 5, "end_line": 10, "content": "\n".join(after[4:10])}
    post, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert post["changed.py"][10] == "line 10"
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []


@pytest.mark.parametrize("special_line", [6, 10])
def test_unstaged_gap_preserves_embedded_carriage_return(tmp_path, special_line):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    path = tmp_path / "changed.py"
    before = [f"line {n}" for n in range(1, 31)]
    before[special_line - 1] = f"line {special_line}\rsegment"
    git(tmp_path, "config", "core.autocrlf", "false")
    path.write_bytes(("\n".join(before) + "\n").encode())
    git(tmp_path, "add", "changed.py")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    after = before.copy()
    after[4] = "changed five"
    after[20] = "changed twenty-one"
    path.write_bytes(("\n".join(after) + "\n").encode())
    diff = subprocess.check_output(["git", "diff", "HEAD", "--", "changed.py"], cwd=tmp_path).decode()
    special = before[special_line - 1]
    assert (special in diff) == (special_line == 6)
    post, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert post["changed.py"][special_line] == special
    excerpt = {"file": "changed.py", "start_line": 5, "end_line": 10, "content": "\n".join(after[4:10])}
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []
    git(tmp_path, "add", "changed.py")
    staged = subprocess.check_output(
        ["git", "diff", "--cached", "HEAD", "--", "changed.py"],
        cwd=tmp_path,
    ).decode()
    staged_post, _, _ = _diff_validation_context(staged, cwd=tmp_path)
    assert staged_post["changed.py"][special_line] == special
    assert validate_excerpts_against_diff(staged, [excerpt], cwd=tmp_path) == []
    excerpt["content"] = excerpt["content"].replace("segment", "forged")
    mismatch = [f"excerpt content mismatch at changed.py:5-10 (line {special_line})"]
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == mismatch
    assert validate_excerpts_against_diff(staged, [excerpt], cwd=tmp_path) == mismatch


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_final_bare_cr_is_preserved(tmp_path, staged, eol):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "core.autocrlf", "false")
    before = [f"line {n}" for n in range(1, 31)]
    before[-1] += "\r"
    path = tmp_path / "changed.py"
    path.write_bytes(eol.join(before).encode())
    git(tmp_path, "add", "changed.py")
    git(
        tmp_path, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-qm", "base"
    )
    after = before.copy()
    after[4] = "changed five"
    after[27] = "changed twenty-eight"
    path.write_bytes(eol.join(after).encode())
    if staged:
        git(tmp_path, "add", "changed.py")
    args = ["--cached"] if staged else []
    diff = subprocess.check_output(["git", "diff", *args, "HEAD"], cwd=tmp_path).decode()
    post, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert post["changed.py"][30] == "line 30\r"
    assert post["changed.py"][10] == "line 10"
    section = diff.split("diff --git ", 1)[1]
    assert _reconstruct_post_image(eol.join(before), section) == after
    forged = section.replace(" line 30\r\n", " line 30\n")
    assert forged != section
    assert _reconstruct_post_image(eol.join(before), forged) is None


def test_unstaged_no_final_newline_keeps_immutable_gap(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    path = tmp_path / "changed.py"
    before = [f"line {n}" for n in range(1, 31)]
    path.write_text("\n".join(before))
    git(tmp_path, "add", "changed.py")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    after = before.copy()
    after[4] = "changed five"
    after[-1] = "changed thirty"
    path.write_text("\n".join(after))
    diff = git(tmp_path, "diff", "-U3", "HEAD", "--", "changed.py")
    assert "\\ No newline at end of file" in diff
    excerpt = {
        "file": "changed.py",
        "start_line": 5,
        "end_line": 10,
        "content": "\n".join(after[4:10]),
    }
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []


def _verify_receipt_gap(root, diff, excerpts):
    from code_forge.receipt import write_receipts

    receipts_dir = root / ".code-forge" / "receipts"
    files = write_receipts(
        receipts_dir,
        0,
        [],
        compute_source_hash(git_diff=diff),
        [root / "changed.py"],
        root,
        diff_text=diff,
        diff_files=parse_diff_files(diff),
        reviewer_excerpts=[
            dict(exc, pass_name=name) for name in ("qodo", "expert", "adversarial") for exc in excerpts
        ],
    )
    result = run_verify(
        root,
        compute_source_hash(git_diff=diff),
        parse_diff_files(diff),
        diff_text=diff,
        required_cycles=1,
        respect_floor=False,
    )
    return result, [json.loads(path.read_text()) for path in files]


def test_unstaged_gap_matches_immutable_base(unstaged_gap):
    root, diff, excerpt, other, full = unstaged_gap
    assert len([line for line in diff.splitlines() if line.startswith("@@ ")]) == 2
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root) == []
    result, receipts = _verify_receipt_gap(root, diff, [excerpt, other, full])
    assert result.passed, result.reason
    assert all(receipt["pass_status"] == "completed" for receipt in receipts)
    post, hunks, _ = _diff_validation_context(diff, cwd=root)
    assert post["changed.py"][10] == "line 10"
    assert hunks["changed.py"][0]["end"] < 10 < hunks["changed.py"][1]["start"]
    (root / "changed.py").write_text("tampered working tree\n")
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root) == []


def test_unstaged_gap_refuses_fabricated_or_unproven_content(unstaged_gap):
    root, diff, excerpt, _, _ = unstaged_gap
    excerpt["content"] = excerpt["content"].replace("line 10", "forged line")
    errors = validate_excerpts_against_diff(diff, [excerpt], cwd=root)
    assert errors == ["excerpt content mismatch at changed.py:5-10 (line 10)"]
    excerpt["content"] = excerpt["content"].replace("forged line", "line 10")
    # An unresolvable base object is not evidence for an omitted line.
    import re

    broken = re.sub(r"(?<=index )[0-9a-f]+", "f" * 40, diff)
    errors = validate_excerpts_against_diff(broken, [excerpt], cwd=root)
    assert errors == [
        "excerpt changed.py:5-10 claims line 9 outside the diff post-image; it cannot be verified"
    ]
    # The base blob must also agree with every old-side hunk line.
    forged = diff.replace("-line 5", "-invented")
    errors = validate_excerpts_against_diff(forged, [excerpt], cwd=root)
    assert errors == [
        "excerpt changed.py:5-10 claims line 9 outside the diff post-image; it cannot be verified"
    ]


def test_unstaged_gap_receipt_preflight_matches_gate(unstaged_gap, caplog):
    from code_forge.receipt import _warn_on_fabricated_excerpts

    root, diff, excerpt, _, _ = unstaged_gap
    _warn_on_fabricated_excerpts(diff, [excerpt], cwd=root)
    assert "pre-flight" not in caplog.text
    # Missing immutable objects cannot be silently treated as verified gaps.
    import re

    broken = re.sub(r"(?<=index )[0-9a-f]+", "f" * 40, diff)
    _warn_on_fabricated_excerpts(broken, [excerpt], cwd=root)
    assert "references lines 9, 10 not in diff post-image" in caplog.text
    excerpt["content"] = excerpt["content"].replace("line 10", "forged")
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root)


def test_frozen_blob_supplies_missing_boundary(candidate):
    root, diff, excerpt = candidate
    assert validate_excerpts_against_diff(diff, [excerpt])
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root) == []
    (root / "CHANGELOG.md").write_text("unrelated live content\n")
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root) == []


def test_fabricated_boundary_stays_rejected(candidate):
    root, diff, excerpt = candidate
    excerpt["content"] = excerpt["content"].replace("context 36", "fabricated()")
    errs = validate_excerpts_against_diff(diff, [excerpt], cwd=root)
    assert any("content mismatch" in e for e in errs)


def test_crlf_diff_context_enrichment(candidate):
    root, diff, excerpt = candidate
    diff_crlf = diff.replace("\n", "\r\n")
    assert validate_excerpts_against_diff(diff_crlf, [excerpt], cwd=root) == []
    diff_files = parse_diff_files(diff_crlf)
    assert "CHANGELOG.md" in diff_files
    assert not any("\r" in k for k in diff_files)
    hunks, _ = parse_diff_hunks(diff_crlf)
    assert "CHANGELOG.md" in hunks
    assert not any("\r" in k for k in hunks)


def test_whitespace_path_boundary_context(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    file = tmp_path / "spaced name.py"
    lines = [f"line {i} = {i}" for i in range(1, 50)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "spaced name.py")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[39] = "line 40 = 'updated'"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "spaced name.py")
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    excerpt = {
        "file": "spaced name.py",
        "start_line": 37,
        "end_line": 44,
        "content": "\n".join(lines[36:44]),
        "rationale": "context",
    }
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []
    post, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert "spaced name.py" in post
    assert not any("\t" in k for k in post)
    diff_files = parse_diff_files(diff)
    assert "spaced name.py" in diff_files
    assert not any("\t" in k for k in diff_files)
    hunks, _ = parse_diff_hunks(diff)
    assert "spaced name.py" in hunks

    receipts = tmp_path / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    sha = compute_source_hash(git_diff=diff)
    for cycle in range(1, 4):
        for pass_n, skill in enumerate(["qodo-review", "code-review-expert", "adversarial-qe"], 1):
            receipt = {
                "cycle": cycle,
                "pass": pass_n,
                "skill": skill,
                "diff_sha256": sha,
                "timestamp": f"2026-09-16T10:{cycle * 3 + pass_n:02d}:00Z",
                "pass_status": "completed",
                "findings_count": 0,
                "findings": [],
                "anchors": [{"file": "spaced name.py", "line": 40}],
                "code_excerpts": [excerpt],
                "covered_line_ranges": [],
            }
            p = receipts / f"receipt-c{cycle}p{pass_n}.json"
            p.write_text(json.dumps(receipt))
    gate = tmp_path / ".code-forge" / "gate.yaml"
    gate.write_text("verify:\n  required_cycles: 3\n")
    res = run_verify(tmp_path, sha, diff_files, diff_text=diff)
    assert res.passed, res.reason


def test_quoted_non_ascii_path_attests_through_run_verify(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    name = "café.py"
    file = tmp_path / name
    lines = [f"line {i}" for i in range(1, 20)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", name)
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[9] = "line 10 changed"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", name)
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    assert '+++ "b/' in diff
    excerpt = {
        "file": name,
        "start_line": 8,
        "end_line": 12,
        "content": "\n".join(lines[7:12]),
        "rationale": "context",
    }
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []
    diff_files = parse_diff_files(diff)
    hunks, _ = parse_diff_hunks(diff)
    post, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert list(diff_files) == [name]
    assert list(hunks) == [name]
    assert list(post) == [name]
    receipts = tmp_path / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    sha = compute_source_hash(git_diff=diff)
    for cycle in range(1, 4):
        for pass_n, skill in enumerate(["qodo-review", "code-review-expert", "adversarial-qe"], 1):
            receipt = {
                "cycle": cycle,
                "pass": pass_n,
                "skill": skill,
                "diff_sha256": sha,
                "timestamp": f"2026-09-16T10:{cycle * 3 + pass_n:02d}:00Z",
                "pass_status": "completed",
                "findings_count": 0,
                "findings": [],
                "anchors": [{"file": name, "line": 10}],
                "code_excerpts": [excerpt],
                "covered_line_ranges": [],
            }
            (receipts / f"receipt-c{cycle}p{pass_n}.json").write_text(json.dumps(receipt))
    gate = tmp_path / ".code-forge" / "gate.yaml"
    gate.write_text("verify:\n  required_cycles: 3\n")
    res = run_verify(tmp_path, sha, diff_files, diff_text=diff)
    assert res.passed, res.reason


def test_directory_named_a_keeps_prefix_through_hunks():
    from unidiff import PatchSet

    from code_forge.diff import extract_changed_lines, normalize_diff_path

    diff = (
        "diff --git a/a/x.py b/a/x.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/a/x.py\n"
        "+++ b/a/x.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def f():\n"
        "+    return 1\n"
        "     pass\n"
    )
    unidiff_key = next(iter(PatchSet(diff))).path
    assert unidiff_key == "a/x.py"
    assert normalize_diff_path(unidiff_key) == "a/x.py"
    assert list(parse_diff_files(diff)) == ["a/x.py"]
    assert list(parse_diff_hunks(diff)[0]) == ["a/x.py"]
    assert list(extract_changed_lines(diff)) == ["a/x.py"]


def test_added_plus_plus_line_is_not_a_new_file():
    from code_forge.diff import path_from_plus_header

    assert path_from_plus_header("+++ i;") is None
    assert path_from_plus_header("+++ b/inc.cpp") == "inc.cpp"
    diff = (
        "diff --git a/inc.cpp b/inc.cpp\n"
        "index 1111111..2222222 100644\n"
        "--- a/inc.cpp\n"
        "+++ b/inc.cpp\n"
        "@@ -1,3 +1,4 @@\n"
        " int main() {\n"
        "-return 0;\n"
        "+++ i;\n"
        "+return 0;\n"
        " }\n"
        "@@ -20,3 +21,4 @@\n"
        " void other() {\n"
        "     return;\n"
        "+}\n"
        " }\n"
    )
    files = parse_diff_files(diff)
    assert list(files) == ["inc.cpp"]
    post, hunks, _ = _diff_validation_context(diff)
    assert list(post) == ["inc.cpp"]
    assert list(hunks) == ["inc.cpp"]


def test_latin1_c_quoted_octal_does_not_raise():
    from code_forge.diff import path_from_plus_header, unquote_git_path

    decoded = unquote_git_path(r"caf\351.py")
    assert decoded.encode("utf-8", "surrogateescape")[3] == 0xE9
    assert path_from_plus_header('+++ "b/caf\\351.py"') == decoded
    diff = (
        'diff --git "a/caf\\351.py" "b/caf\\351.py"\n'
        "index 1111111..2222222 100644\n"
        '--- "a/caf\\351.py"\n'
        '+++ "b/caf\\351.py"\n'
        "@@ -1 +1,2 @@\n"
        " old\n"
        "+new\n"
    )
    assert list(parse_diff_files(diff)) == [decoded]
    assert list(parse_diff_hunks(diff)[0]) == [decoded]


def test_quoted_path_under_dir_a_keeps_prefix(tmp_path):
    from code_forge.diff import extract_changed_lines

    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    rel = "a/café x.py"
    path = tmp_path / "a"
    path.mkdir()
    file = path / "café x.py"
    lines = [f"line {i}" for i in range(1, 20)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", rel)
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[9] = "line 10 changed"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", rel)
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    assert '+++ "b/' in diff
    keys = {
        "files": list(parse_diff_files(diff)),
        "hunks": list(parse_diff_hunks(diff)[0]),
        "changed": list(extract_changed_lines(diff)),
        "dvc": list(_diff_validation_context(diff)[0]),
    }
    assert keys["files"] == [rel]
    assert keys["hunks"] == [rel]
    assert keys["changed"] == [rel]
    assert keys["dvc"] == [rel]
    excerpt = {
        "file": rel,
        "start_line": 8,
        "end_line": 12,
        "content": "\n".join(lines[7:12]),
        "rationale": "context",
    }
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []
    receipts = tmp_path / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    sha = compute_source_hash(git_diff=diff)
    for cycle in range(1, 4):
        for pass_n, skill in enumerate(["qodo-review", "code-review-expert", "adversarial-qe"], 1):
            receipt = {
                "cycle": cycle,
                "pass": pass_n,
                "skill": skill,
                "diff_sha256": sha,
                "timestamp": f"2026-09-16T10:{cycle * 3 + pass_n:02d}:00Z",
                "pass_status": "completed",
                "findings_count": 0,
                "findings": [],
                "anchors": [{"file": rel, "line": 10}],
                "code_excerpts": [excerpt],
                "covered_line_ranges": [],
            }
            (receipts / f"receipt-c{cycle}p{pass_n}.json").write_text(json.dumps(receipt))
    (tmp_path / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
    res = run_verify(tmp_path, sha, parse_diff_files(diff), diff_text=diff)
    assert res.passed, res.reason


def test_hunk_body_plus_plus_b_is_not_a_new_file(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    file = tmp_path / "doc.md"
    lines = [f"line{i}" for i in range(1, 30)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "doc.md")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[1] = "++ b/evil.py"
    lines[20] = "second hunk change"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "doc.md")
    diff = git(tmp_path, "diff", "--cached", "--full-index", "-U2")
    assert list(parse_diff_files(diff)) == ["doc.md"]
    post, hunks, _ = _diff_validation_context(diff)
    assert list(post) == ["doc.md"]
    assert list(hunks) == ["doc.md"]
    assert list(parse_diff_hunks(diff)[0]) == ["doc.md"]
    assert post["doc.md"][2] == "++ b/evil.py"


def test_unquoted_path_with_b_slash_directory(tmp_path):
    from code_forge.diff import extract_changed_lines, path_from_git_header

    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    rel = "foo b/bar.py"
    path = tmp_path / "foo b"
    path.mkdir()
    file = path / "bar.py"
    lines = [f"line {i}" for i in range(1, 20)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", rel)
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[9] = "changed"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", rel)
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    gitline = next(ln for ln in diff.splitlines() if ln.startswith("diff --git"))
    assert path_from_git_header(gitline) == rel
    assert list(parse_diff_files(diff)) == [rel]
    assert list(parse_diff_hunks(diff)[0]) == [rel]
    assert list(extract_changed_lines(diff)) == [rel]
    assert list(_diff_validation_context(diff)[0]) == [rel]
    excerpt = {
        "file": rel,
        "start_line": 8,
        "end_line": 12,
        "content": "\n".join(lines[7:12]),
        "rationale": "context",
    }
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []
    receipts = tmp_path / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    sha = compute_source_hash(git_diff=diff)
    for cycle in range(1, 4):
        for pass_n, skill in enumerate(["qodo-review", "code-review-expert", "adversarial-qe"], 1):
            receipt = {
                "cycle": cycle,
                "pass": pass_n,
                "skill": skill,
                "diff_sha256": sha,
                "timestamp": f"2026-09-16T10:{cycle * 3 + pass_n:02d}:00Z",
                "pass_status": "completed",
                "findings_count": 0,
                "findings": [],
                "anchors": [{"file": rel, "line": 10}],
                "code_excerpts": [excerpt],
                "covered_line_ranges": [],
            }
            (receipts / f"receipt-c{cycle}p{pass_n}.json").write_text(json.dumps(receipt))
    (tmp_path / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
    res = run_verify(tmp_path, sha, parse_diff_files(diff), diff_text=diff)
    assert res.passed, res.reason


def test_unquoted_b_slash_path_rejects_fabricated_excerpt(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    rel = "foo b/bar.py"
    path = tmp_path / "foo b"
    path.mkdir()
    file = path / "bar.py"
    lines = [f"line {i}" for i in range(1, 20)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", rel)
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[9] = "changed"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", rel)
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    hunks, exempt = parse_diff_hunks(diff)
    assert rel in hunks
    assert rel not in exempt
    fake = {
        "file": rel,
        "start_line": 8,
        "end_line": 12,
        "content": "TOTALLY FAKE\n" * 5,
        "rationale": "probe",
    }
    assert validate_excerpts_against_diff(diff, [fake], cwd=tmp_path)
    receipts = tmp_path / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    sha = compute_source_hash(git_diff=diff)
    for cycle in range(1, 4):
        for pass_n, skill in enumerate(["qodo-review", "code-review-expert", "adversarial-qe"], 1):
            receipt = {
                "cycle": cycle,
                "pass": pass_n,
                "skill": skill,
                "diff_sha256": sha,
                "timestamp": f"2026-09-16T10:{cycle * 3 + pass_n:02d}:00Z",
                "pass_status": "completed",
                "findings_count": 0,
                "findings": [],
                "anchors": [{"file": rel, "line": 10}],
                "code_excerpts": [fake],
                "covered_line_ranges": [],
            }
            (receipts / f"receipt-c{cycle}p{pass_n}.json").write_text(json.dumps(receipt))
    (tmp_path / ".code-forge" / "gate.yaml").write_text("verify:\n  required_cycles: 3\n")
    res = run_verify(tmp_path, sha, parse_diff_files(diff), diff_text=diff)
    assert not res.passed
    assert "mismatch" in res.reason or "excerpt" in res.reason


def test_added_line_starting_with_plus_stays_in_post_image(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    file = tmp_path / "u.py"
    lines = [f"line {i}" for i in range(1, 20)]
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "u.py")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    lines[5] = "+unary"
    file.write_text("\n".join(lines) + "\n")
    git(tmp_path, "add", "u.py")
    diff = git(tmp_path, "diff", "--cached", "--full-index")
    excerpt = {
        "file": "u.py",
        "start_line": 5,
        "end_line": 8,
        "content": "\n".join(lines[4:8]),
        "rationale": "context",
    }
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=tmp_path) == []
    post, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert post["u.py"][6] == "+unary"


def test_unavailable_blob_does_not_invent_context(candidate):
    root, diff, excerpt = candidate
    import re

    diff = re.sub(r"(?<=index )[0-9a-f]{40}", "e" * 40, diff)
    diff = re.sub(r"(?<=\.\.)[0-9a-f]{40}", "f" * 40, diff)
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root)


def test_blob_must_agree_with_frozen_hunk(candidate):
    root, diff, excerpt = candidate
    diff = diff.replace("+Document the new retention setting.", "+different change")
    assert validate_excerpts_against_diff(diff, [excerpt], cwd=root)


def test_context_does_not_expand_hunk_witness_scope(candidate):
    root, diff, _excerpt = candidate
    before = _diff_validation_context(diff)
    after = _diff_validation_context(diff, cwd=root)
    assert after[1:] == before[1:]
    assert 36 not in before[0]["CHANGELOG.md"]
    assert after[0]["CHANGELOG.md"][36] == "context 36"


def test_terminal_gate_uses_same_frozen_context(candidate):
    root, diff, excerpt = candidate
    receipts = root / ".code-forge" / "receipts"
    receipts.mkdir(parents=True)
    sha = compute_source_hash(git_diff=diff)
    for cycle in range(1, 4):
        for pass_n, skill in enumerate(["qodo-review", "code-review-expert", "adversarial-qe"], 1):
            receipt = {
                "cycle": cycle,
                "pass": pass_n,
                "skill": skill,
                "diff_sha256": sha,
                "timestamp": f"2026-09-16T10:{cycle * 3 + pass_n:02d}:00Z",
                "pass_status": "completed",
                "findings_count": 0,
                "findings": [],
                "anchors": [],
                "code_excerpts": [excerpt],
                "covered_line_ranges": [],
            }
            (receipts / f"receipt-c{cycle}p{pass_n}.json").write_text(json.dumps(receipt))
    result = run_verify(root, sha, parse_diff_files(diff), diff_text=diff)
    assert result.passed, result.reason


def test_receipt_producer_accepts_frozen_context(candidate):
    from code_forge.receipt import write_receipts

    root, diff, excerpt = candidate
    files = write_receipts(
        root / ".code-forge" / "receipts",
        0,
        [],
        compute_source_hash(git_diff=diff),
        [],
        root,
        diff_text=diff,
        reviewer_excerpts=[dict(excerpt, pass_name=p) for p in ("qodo", "expert", "adversarial")],
    )
    assert len(files) == 3
    assert all(json.loads(f.read_text())["pass_status"] == "completed" for f in files)


def test_machine_round_and_quality_use_frozen_context(candidate):
    from code_forge.machine import StateMachine
    from code_forge.state import State

    root, diff, excerpt = candidate
    machine = object.__new__(StateMachine)
    # The round gate now consumes persisted L1 evidence-gap state.
    machine._state = State()
    machine.cwd = root
    machine._receipt_diff = lambda: diff
    machine._last_receipt_write_errors = []
    machine._attempted_last_round = []
    machine._excerpts_last_round = [excerpt]
    # 93c9229: the round gate also reads the rejected-unavailable passes.
    machine._unavailable_rejected_passes_last_round = set()
    assert machine._receipt_gate_round_errors() == []
    assert machine._downgrade_one_line_slips([], [excerpt]) == ([], [excerpt])
    # No blank separator means a quality warning, not an infrastructure error.
    lines = (root / "CHANGELOG.md").read_text().splitlines()
    lines[43] = "nonblank boundary"
    (root / "CHANGELOG.md").write_text("\n".join(lines) + "\n")
    git(root, "add", "CHANGELOG.md")
    diff = git(root, "diff", "--cached", "--full-index")
    findings, kept = machine._downgrade_one_line_slips([], [excerpt])
    assert kept == [excerpt]
    assert len(findings) == 1
    assert findings[0].id == "RECEIPT_UNTRUSTED"


def test_hunk_deleted_line_starting_with_dashes_is_not_a_file_header():
    """A deleted '-- target' must not be skipped as a '--- ' file header."""
    from code_forge.verify import _diff_validation_context

    diff = (
        "diff --git a/Makefile b/Makefile\n"
        "--- a/Makefile\n"
        "+++ b/Makefile\n"
        "@@ -1,3 +1,2 @@\n"
        " keep\n"
        "--- target\n"
        " stay\n"
    )
    post, hunks, _ = _diff_validation_context(diff)
    assert list(post) == ["Makefile"]
    assert post["Makefile"][1] == "keep"
    assert post["Makefile"][2] == "stay"
    assert hunks["Makefile"][0]["start"] == 1
    assert hunks["Makefile"][0]["end"] == 2


def test_blob_reader_rejects_non_string_oid(candidate):
    from code_forge.git import read_diff_blob

    root, _diff, _excerpt = candidate
    assert read_diff_blob(None, root) is None
    assert read_diff_blob(123, root) is None


@pytest.mark.parametrize("oid", ["HEAD:CHANGELOG.md", "--help", "0" * 40, "zzz"])
def test_blob_selector_rejects_non_object_syntax(candidate, oid):
    from code_forge.git import read_diff_blob

    root, _diff, _excerpt = candidate
    assert read_diff_blob(oid, root) is None


@pytest.mark.parametrize(
    "content",
    [b"binary\x00payload", b"\xff", b"a" * 2_000_001],
    ids=["binary", "invalid-utf8", "oversized"],
)
def test_blob_reader_rejects_non_text_or_oversized(candidate, content):
    from code_forge.git import read_diff_blob

    root, _diff, _excerpt = candidate
    result = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=root, input=content, capture_output=True, check=True
    )
    assert read_diff_blob(result.stdout.decode().strip(), root) is None


def test_non_blob_object_is_not_source(candidate):
    from code_forge.git import read_diff_blob

    root, _diff, _excerpt = candidate
    assert read_diff_blob(git(root, "rev-parse", "HEAD").strip(), root) is None


def test_git_replacement_does_not_substitute_source(candidate):
    from code_forge.git import read_diff_blob

    root, _diff, _excerpt = candidate
    original = git(root, "rev-parse", ":CHANGELOG.md").strip()
    replacement = git(root, "rev-parse", "HEAD:CHANGELOG.md").strip()
    git(root, "replace", original, replacement)
    assert "new retention setting" in read_diff_blob(original, root)


def test_missing_git_falls_back(candidate, monkeypatch):
    from code_forge.git import read_diff_blob

    root, _diff, _excerpt = candidate
    oid = git(root, "rev-parse", ":CHANGELOG.md").strip()
    monkeypatch.setenv("PATH", "")
    assert read_diff_blob(oid, root) is None


def test_deleted_file_does_not_load_post_image(candidate):
    from code_forge.verify import _diff_validation_context

    root, _diff, _excerpt = candidate
    git(root, "reset", "--", "CHANGELOG.md")
    git(root, "rm", "-f", "CHANGELOG.md")
    diff = git(root, "diff", "--cached", "--full-index")
    assert _diff_validation_context(diff, cwd=root) == ({}, {}, [])
    # A deletion-only hunk in a surviving file has no literal post-image.
    diff = diff.replace("+++ /dev/null", "+++ b/CHANGELOG.md")
    post, _hunks, exempt = _diff_validation_context(diff, cwd=root)
    assert post == {"CHANGELOG.md": {}}
    assert exempt == ["CHANGELOG.md"]


def _finding_blob(root, text):
    return (
        subprocess.check_output(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=root,
            input=text.encode("utf-8"),
        )
        .decode("ascii")
        .strip()
    )


def _finding_section(path, new_oid, old_oid=None):
    before = old_oid or ("0" * len(new_oid))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index {before}..{new_oid} 100644\n"
        f"--- a/{path}\n+++ b/{path}\n"
        "@@ -3 +3 @@\n-old\n+new\n"
    )


def test_finding_binding_reads_only_own_blob_and_receipts_still_read_all(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge.verify import finding_excerpt_binding

    git(tmp_path, "init", "-q")
    target_oid = _finding_blob(tmp_path, "first\nsource context\nnew\n")
    invalid_oid = _finding_blob(tmp_path, "first\nwrong context\nnot the hunk\n")
    missing_oid = "1" * len(target_oid)
    diff = (
        _finding_section("missing.py", missing_oid)
        + _finding_section("target.py", target_oid)
        + _finding_section("invalid.py", invalid_oid)
    )
    reads = []
    original = git_module.read_diff_blob

    def observe(oid, cwd):
        reads.append(oid)
        return original(oid, cwd)

    monkeypatch.setattr(git_module, "read_diff_blob", observe)
    assert finding_excerpt_binding(diff, "target.py", 3, "source context\nnew", cwd=tmp_path) is True
    assert reads == [target_oid]
    reads.clear()
    full, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert reads == [missing_oid, "0" * len(target_oid), target_oid, invalid_oid]
    assert full["target.py"][2] == "source context"
    assert full["missing.py"] == full["invalid.py"] == {3: "new"}
    assert finding_excerpt_binding(diff, "missing.py", 3, "source context\nnew", cwd=tmp_path) is False
    assert finding_excerpt_binding(diff, "invalid.py", 3, "wrong context\nnew", cwd=tmp_path) is False


def test_finding_binding_rechecks_availability_after_prior_success(tmp_path):
    from code_forge.verify import finding_excerpt_binding

    git(tmp_path, "init", "-q")
    oid = _finding_blob(tmp_path, "first\nsource context\nnew\n")
    diff = _finding_section("target.py", oid)
    assert finding_excerpt_binding(diff, "target.py", 3, "source context\nnew", cwd=tmp_path) is True
    # The hunk alone still proves its own line; context cannot survive loss of its source blob.
    (tmp_path / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    (tmp_path / "target.py").write_text("first\nsource context\nnew\n")
    assert finding_excerpt_binding(diff, "target.py", 3, "source context\nnew", cwd=tmp_path) is False
    assert finding_excerpt_binding(diff, "target.py", 3, "new", cwd=tmp_path) is True


def test_finding_binding_preserves_duplicate_section_order_and_nfc_selection(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge.verify import finding_excerpt_binding

    git(tmp_path, "init", "-q")
    nfc = "caf\u00e9.py"
    nfd = "cafe\u0301.py"
    first_oid = _finding_blob(tmp_path, "first\nfirst spelling\nnew\n")
    selected_oid = _finding_blob(tmp_path, "first\nselected spelling\nnew\n")
    later_oid = _finding_blob(tmp_path, "first\nconflicting context\nnew\n")
    # Each spelling has its own raw context. The last raw key in the NFC
    # map wins, but the later section of that key cannot overwrite context
    # inconsistent with the earlier successful section.
    diff = (
        _finding_section(nfc, first_oid)
        + _finding_section(nfd, selected_oid)
        + _finding_section(nfd, later_oid)
    )
    reads = []
    original = git_module.read_diff_blob

    def observe(oid, cwd):
        reads.append(oid)
        return original(oid, cwd)

    monkeypatch.setattr(git_module, "read_diff_blob", observe)
    full, _, _ = _diff_validation_context(diff, cwd=tmp_path)
    assert full[nfc][2] == "first spelling"
    assert full[nfd][2] == "selected spelling"
    reads.clear()
    for path in (nfc, nfd):
        assert finding_excerpt_binding(diff, path, 3, "selected spelling\nnew", cwd=tmp_path) is True
        assert reads == [selected_oid, later_oid]
        reads.clear()
        assert finding_excerpt_binding(diff, path, 3, "first spelling\nnew", cwd=tmp_path) is False
        assert reads == [selected_oid, later_oid]
        reads.clear()
    assert finding_excerpt_binding(diff, nfc, 3, "conflicting context\nnew", cwd=tmp_path) is False


def test_finding_binding_reconstructs_from_target_base_when_postimage_absent(tmp_path):
    from code_forge.verify import finding_excerpt_binding

    git(tmp_path, "init", "-q")
    base_oid = _finding_blob(tmp_path, "first\nbase context\nold\n")
    missing_oid = "1" * len(base_oid)
    diff = _finding_section("target.py", missing_oid, base_oid)
    assert finding_excerpt_binding(diff, "target.py", 3, "base context\nnew", cwd=tmp_path) is True
    assert finding_excerpt_binding(diff, "target.py", 3, "base context\nold", cwd=tmp_path) is False


def test_finding_binding_absolute_path_preserves_full_reads_before_root_resolution(
    tmp_path, monkeypatch
):
    from code_forge import git as git_module
    from code_forge.verify import finding_excerpt_binding

    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    for repo in (left, right):
        git(repo, "init", "-q")
    root = tmp_path / "root"
    root.symlink_to(left, target_is_directory=True)
    target_oid = _finding_blob(left, "first\nsource context\nnew\n")
    other_oid = _finding_blob(left, "first\nother context\nnew\n")
    diff = _finding_section("target.py", target_oid) + _finding_section("other.py", other_oid)
    absolute_path = str(left / "target.py")
    original = git_module.read_diff_blob
    reads = []
    switch_root = False

    def observe(oid, cwd):
        reads.append(oid)
        value = original(oid, cwd)
        if switch_root and oid == target_oid:
            root.unlink()
            root.symlink_to(right, target_is_directory=True)
        return value

    monkeypatch.setattr(git_module, "read_diff_blob", observe)
    assert finding_excerpt_binding(diff, absolute_path, 3, "source context\nnew", cwd=root) is True
    stable_reads = reads.copy()
    reads.clear()
    switch_root = True
    # The original path resolution observes the new root *after* enrichment;
    # it must not bind a quote whose absolute path is outside that root.
    assert finding_excerpt_binding(diff, absolute_path, 3, "source context\nnew", cwd=root) is False
    assert stable_reads == [target_oid, other_oid]
    assert reads == [target_oid, other_oid, "0" * len(other_oid)]
    assert root.resolve() == right


def test_finding_diff_index_concurrent_enrichment_rereads_removed_blob(tmp_path, monkeypatch):
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    text = "first\nsource context\nnew\n"
    oid = _finding_blob(tmp_path, text)
    diff = _finding_section("target.py", oid)
    context = verify._FindingDiffContext(diff)
    original_parse = verify._diff_validation_context
    original_read = git_module.read_diff_blob
    parses = []
    reads = []
    lock = Lock()
    barrier = Barrier(4)

    def parse(*args, **kwargs):
        with lock:
            parses.append(args[0])
        return original_parse(*args, **kwargs)

    def read(oid, cwd):
        with lock:
            reads.append(oid)
        return original_read(oid, cwd)

    def bind(quote):
        return verify.finding_excerpt_binding(
            diff, "target.py", 3, quote, cwd=tmp_path, _diff_context=context
        )

    def concurrent(_):
        barrier.wait(timeout=5)
        return bind("source context\nnew")

    monkeypatch.setattr(verify, "_diff_validation_context", parse)
    monkeypatch.setattr(git_module, "read_diff_blob", read)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(concurrent, range(4))) == [True] * 4
    assert parses == [diff]
    assert Counter(reads) == {oid: 4}
    frozen = context.index_for(diff)
    assert frozen.post_image["target.py"] == {3: "new"}
    with pytest.raises(TypeError):
        frozen.post_image["target.py"][2] = "injected"
    with pytest.raises(TypeError):
        frozen.paths["other.py"] = "target.py"
    assert frozen.hunks["target.py"] == ((3, 3),)
    # Source availability can change after the pure parse, even when the
    # working file would still support the excerpt. Never reuse enrichment.
    (tmp_path / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    (tmp_path / "target.py").write_text(text)
    assert bind("source context\nnew") is False
    assert bind("new") is True
    assert _finding_blob(tmp_path, text) == oid
    assert bind("source context\nnew") is True
    assert parses == [diff]
    assert reads.count(oid) == 7
    assert frozen.post_image["target.py"] == {3: "new"}


def test_finding_diff_index_identity_fallback_and_failed_parse_not_cached(tmp_path, monkeypatch):
    from code_forge import verify

    git(tmp_path, "init", "-q")
    oid = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    diff = _finding_section("target.py", oid)
    equal = (" " + diff)[1:]
    assert equal == diff and equal is not diff
    context = verify._FindingDiffContext(diff)
    original_parse = verify._diff_validation_context
    calls = []

    def parse(text, **kwargs):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("synthetic parser failure")
        return original_parse(text, **kwargs)

    monkeypatch.setattr(verify, "_diff_validation_context", parse)
    with pytest.raises(RuntimeError, match="synthetic parser failure"):
        verify.finding_excerpt_binding(diff, "target.py", 3, "new", _diff_context=context)
    assert verify.finding_excerpt_binding(diff, "target.py", 3, "new", _diff_context=context)
    assert verify.finding_excerpt_binding(equal, "target.py", 3, "new", _diff_context=context)
    assert context.index_for(equal) is None
    assert verify.finding_excerpt_binding(diff, "target.py", 3, "new", _diff_context=context)
    assert calls == [diff, diff, equal]
    assert calls[2] is equal
    malformed = object()
    with pytest.raises(AttributeError):
        verify.finding_excerpt_binding(malformed, "target.py", 3, "new", _diff_context=context)
    assert calls[-1] is malformed
    assert verify.finding_excerpt_binding(diff, "target.py", 3, "new", _diff_context=context)


def test_finding_diff_index_preserves_nfc_duplicate_sections(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    nfc, nfd = "caf\u00e9.py", "cafe\u0301.py"
    first = _finding_blob(tmp_path, "first\nwrong spelling\nnew\n")
    selected = _finding_blob(tmp_path, "first\nselected spelling\nnew\n")
    later = _finding_blob(tmp_path, "first\nconflicting context\nnew\n")
    diff = _finding_section(nfc, first) + _finding_section(nfd, selected) + _finding_section(nfd, later)
    context = verify._FindingDiffContext(diff)
    reads = []
    original = git_module.read_diff_blob

    def read(oid, cwd):
        reads.append(oid)
        return original(oid, cwd)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    for path, quote, expected in (
        (nfc, "selected spelling\nnew", True),
        (nfd, "wrong spelling\nnew", False),
        (nfc, "conflicting context\nnew", False),
    ):
        assert (
            verify.finding_excerpt_binding(diff, path, 3, quote, cwd=tmp_path, _diff_context=context)
            is expected
        )
    assert reads == [selected, later] * 3
    assert context.index_for(diff).paths[nfc] == nfd


def test_finding_diff_index_keeps_absolute_root_resolution_after_all_git_reads(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    left, right = tmp_path / "left", tmp_path / "right"
    for repo in (left, right):
        repo.mkdir()
        git(repo, "init", "-q")
    root = tmp_path / "root"
    root.symlink_to(left, target_is_directory=True)
    target_oid = _finding_blob(left, "first\nsource context\nnew\n")
    other_oid = _finding_blob(left, "first\nother context\nnew\n")
    diff = _finding_section("target.py", target_oid) + _finding_section("other.py", other_oid)
    context = verify._FindingDiffContext(diff)
    context.index_for(diff)  # warm pure index, which absolute path must bypass
    reads = []
    original = git_module.read_diff_blob

    def switch(oid, cwd):
        reads.append(oid)
        value = original(oid, cwd)
        if oid == target_oid:
            root.unlink()
            root.symlink_to(right, target_is_directory=True)
        return value

    monkeypatch.setattr(git_module, "read_diff_blob", switch)
    assert not verify.finding_excerpt_binding(
        diff, str(left / "target.py"), 3, "source context\nnew", cwd=root, _diff_context=context
    )
    assert reads == [target_oid, other_oid, "0" * len(other_oid)]
    assert root.resolve() == right
    assert context.index_for(diff).post_image["other.py"] == {3: "new"}


def test_adjudication_diff_index_is_batch_local_and_cross_repo_falls_back(tmp_path, monkeypatch):
    from threading import Lock

    from code_forge import verify
    from code_forge.disposition import Disposition
    from code_forge.falsify import Falsifier
    from code_forge.l1_adjudication import adjudicate_candidates
    from code_forge.state import StateFinding

    git(tmp_path, "init", "-q")
    oid = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    diff = _finding_section("target.py", oid)
    distinct_equal = (" " + diff)[1:]
    other_root = tmp_path / "other-repo"
    other_root.mkdir()
    git(other_root, "init", "-q")
    other_oid = _finding_blob(other_root, "first\nother context\nnew\n")
    different = _finding_section("other.py", other_oid)
    assert distinct_equal == diff and distinct_equal is not diff
    calls = []
    lock = Lock()
    original = verify._diff_validation_context

    def observe(text, **kwargs):
        with lock:
            calls.append(text)
        return original(text, **kwargs)

    class Confirm(Falsifier):
        def falsify(self, finding):
            return Disposition.CONFIRMED

        def evidence_scope(self, finding):
            if finding.id == "equal":
                return distinct_equal, "target.py", tmp_path
            if finding.id == "cross":
                return different, "other.py", other_root
            if finding.id == "missing-cross":
                # Same pure diff object, but the owning repository does
                # not have its blob. No earlier enrichment may follow it.
                return diff, "target.py", other_root
            return None

    def run_batch():
        candidates = [
            StateFinding(
                id=name,
                fingerprint=name,
                source="L1",
                disposition=Disposition.UNCERTAIN,
                file="target.py",
                line_range=[3, 3],
                description="fixture",
                excerpt=quote,
            )
            for name, quote in (
                ("first", "context\nnew"),
                ("second", "new"),
                ("wrong", "invented"),
                ("equal", "new"),
                ("cross", "other context\nnew"),
                ("missing-cross", "context\nnew"),
                ("blocked", "new"),
            )
        ]
        infra = []
        batch = adjudicate_candidates(
            candidates,
            Confirm(),
            review_diff=diff,
            cwd=tmp_path,
            workers=4,
            protocol_findings=[],
            failed_findings=[],
            infra_errors=infra,
            context_blocked_ids={"blocked"},
        )
        assert batch.findings == candidates
        assert [f.disposition for f in batch.findings] == [
            Disposition.CONFIRMED,
            Disposition.CONFIRMED,
            Disposition.UNCERTAIN,
            Disposition.CONFIRMED,
            Disposition.CONFIRMED,
            Disposition.UNCERTAIN,
            Disposition.UNCERTAIN,
        ]
        assert sorted(batch.evidence_incomplete) == ["missing-cross", "wrong"]
        assert len(infra) == 2 and all(
            any(name in error for error in infra) for name in ("wrong", "missing-cross")
        )

    monkeypatch.setattr(verify, "_diff_validation_context", observe)
    for _ in range(2):
        run_batch()
        assert sum(text is diff for text in calls) == 1
        assert sum(text is distinct_equal for text in calls) == 1
        assert sum(text is different for text in calls) == 1
        assert len(calls) == 3
        calls.clear()


@pytest.mark.parametrize(
    "scenario",
    ["deleted-file", "deleted-lines", "emptied-file", "mode-only", "rename-only", "mixed"],
)
def test_finding_diff_index_preserves_empty_postimage_and_metadata(tmp_path, monkeypatch, scenario):
    """Use actual Git -U0 frames, including empty target spans and metadata."""
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    git(tmp_path, "config", "core.filemode", "true")
    originals = {
        "deleted.py": "deleted entire file\n",
        "reduced.py": "survives before\nremove lone line\nsurvives after\n",
        "empty.py": "clear all contents\n",
        "mode.py": "unchanged executable content\n",
        "rename_old.py": "rename only unique content\n",
        "normal.py": (
            "normal before\nold value\nintervening stable\nremoved lone\n"
            "unchanged mid\nold tail\nnormal after\n"
        ),
    }
    for path, content in originals.items():
        (tmp_path / path).write_text(content)
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")

    cases = []
    mixed = scenario == "mixed"
    if mixed or scenario == "deleted-file":
        (tmp_path / "deleted.py").unlink()
        cases.append(("deleted.py", 1, "deleted entire file", False if mixed else None, []))
    if mixed or scenario == "deleted-lines":
        (tmp_path / "reduced.py").write_text("survives before\nsurvives after\n")
        cases.extend(
            [
                ("reduced.py", 1, "survives before", False, []),
                ("reduced.py", 0, "remove lone line", False, []),
            ]
        )
    if mixed or scenario == "emptied-file":
        (tmp_path / "empty.py").write_text("")
        cases.append(("empty.py", 1, "clear all contents", False, []))
    if mixed or scenario == "rename-only":
        git(tmp_path, "mv", "rename_old.py", "rename_new.py")
        cases.extend(
            [
                ("rename_old.py", 1, "rename only unique content", False if mixed else None, []),
                ("rename_new.py", 1, "rename only unique content", False if mixed else None, []),
            ]
        )
    if mixed:
        (tmp_path / "normal.py").write_text(
            "normal before\nnew value\nintervening stable\nunchanged mid\nnew tail\nnormal after\n"
        )
    git(tmp_path, "add", "-A")
    if mixed or scenario == "mode-only":
        # Stage the mode directly, without relying on the host filesystem's
        # executable-bit support or changing the file's bytes.
        git(tmp_path, "update-index", "--chmod=+x", "mode.py")
        cases.append(("mode.py", 1, "unchanged executable content", False if mixed else None, []))
    diff = git(tmp_path, "diff", "--cached", "--full-index", "--find-renames", "-U0")
    assert diff
    if mixed or scenario == "deleted-file":
        assert "+++ /dev/null" in diff
    if mixed or scenario == "mode-only":
        assert "old mode 100644\nnew mode 100755" in diff
    if mixed or scenario == "rename-only":
        assert "similarity index 100%" in diff
        assert "rename from rename_old.py\nrename to rename_new.py" in diff

    pure_post, pure_hunks, pure_exempt = verify._diff_validation_context(diff)
    expected_empty = set()
    if mixed or scenario == "deleted-lines":
        expected_empty.add("reduced.py")
        assert pure_post["reduced.py"] == {}
        assert pure_hunks["reduced.py"] == [{"start": 1, "end": 0}]
    if mixed or scenario == "emptied-file":
        expected_empty.add("empty.py")
        assert pure_post["empty.py"] == {}
        assert pure_hunks["empty.py"] == [{"start": 0, "end": -1}]
    assert set(pure_exempt) == expected_empty
    assert pure_post.keys() == pure_hunks.keys()
    if mixed:
        normal_oid = git(tmp_path, "rev-parse", ":normal.py").strip()
        assert pure_post["normal.py"] == {2: "new value", 5: "new tail"}
        assert pure_hunks["normal.py"] == [
            {"start": 2, "end": 2},
            {"start": 3, "end": 2},
            {"start": 5, "end": 5},
        ]
        cases.extend(
            [
                ("normal.py", 2, "normal before\nnew value", True, [normal_oid]),
                ("normal.py", 3, "intervening stable", True, [normal_oid]),
                ("normal.py", 0, "intervening stable", False, [normal_oid]),
                ("normal.py", 0, "new value\nintervening stable", True, [normal_oid]),
                ("normal.py", 5, "new tail", True, [normal_oid]),
                ("normal.py", 5, "old tail", False, [normal_oid]),
            ]
        )
    else:
        assert set(pure_post) == expected_empty

    original_read = git_module.read_diff_blob
    original_parse = verify._diff_validation_context
    reads = []
    parses = []

    def read(oid, cwd):
        reads.append(oid)
        return original_read(oid, cwd)

    def parse(text, **kwargs):
        parses.append(text)
        return original_parse(text, **kwargs)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    monkeypatch.setattr(verify, "_diff_validation_context", parse)
    context = verify._FindingDiffContext(diff)
    control = []
    indexed = []
    for path, line, quote, expected, expected_reads in cases:
        reads.clear()
        result = verify.finding_excerpt_binding(diff, path, line, quote, cwd=tmp_path)
        assert result is expected and reads == expected_reads
        control.append((result, tuple(reads)))

        reads.clear()
        result = verify.finding_excerpt_binding(
            diff, path, line, quote, cwd=tmp_path, _diff_context=context
        )
        assert result is expected and reads == expected_reads
        indexed.append((result, tuple(reads)))
    assert control == indexed
    # One real parse per control plus one for the shared exact diff object.
    assert parses == [diff] * (len(cases) + 1)
    frozen = context.index_for(diff)
    assert frozen.post_image == pure_post
    assert frozen.hunks == {
        file: tuple((span["start"], span["end"]) for span in spans) for file, spans in pure_hunks.items()
    }


def test_finding_enrichment_offsets_keep_duplicate_raw_sections_and_fallback(tmp_path, monkeypatch):
    import re

    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    selected = _finding_blob(tmp_path, "first\nselected spelling\nnew\n")
    wrong = _finding_blob(tmp_path, "first\nwrong spelling\nnew\n")
    base = _finding_blob(tmp_path, "first\nselected spelling\nold\n")
    missing = "1" * len(base)
    nfc, nfd = "caf\u00e9.py", "cafe\u0301.py"
    first = _finding_section(nfc, wrong)
    second = _finding_section(nfd, selected).replace("\n", "\r\n")
    no_index = re.sub(r"(?m)^index .*\n", "", _finding_section(nfd, selected))
    # The last duplicate has no final LF. When the post-image blob is
    # missing, the whole original section must be available for reconstruction.
    last = _finding_section(nfd, missing, base).rstrip("\n")
    diff = "preamble ignored by enrichment\n" + first + second + no_index + last
    context = verify._FindingDiffContext(diff)
    offsets = context.section_offsets_for(diff, nfd)
    expected = re.split(r"(?m)^diff --git ", diff)[2:]
    assert [diff[start:end] for start, end in offsets] == expected
    assert len(offsets) == 3
    assert [diff[start:end] for start, end in context.section_offsets_for(diff, nfc)] == [
        re.split(r"(?m)^diff --git ", diff)[1]
    ]
    reads = []
    original = git_module.read_diff_blob
    splits = []
    real_split = re.split

    def observed_read(oid, cwd):
        reads.append(oid)
        return original(oid, cwd)

    def observed_split(pattern, text, *args, **kwargs):
        if pattern == r"(?m)^diff --git " and text is diff:
            splits.append(text)
        return real_split(pattern, text, *args, **kwargs)

    monkeypatch.setattr(git_module, "read_diff_blob", observed_read)
    monkeypatch.setattr(re, "split", observed_split)
    for cache in (None, context):
        reads.clear()
        assert (
            verify.finding_excerpt_binding(
                diff, nfc, 3, "selected spelling\nnew", cwd=tmp_path, _diff_context=cache
            )
            is True
        )
        assert reads == [selected, missing, base]
        reads.clear()
        assert (
            verify.finding_excerpt_binding(
                diff, nfd, 3, "wrong spelling\nnew", cwd=tmp_path, _diff_context=cache
            )
            is False
        )
        assert reads == [selected, missing, base]
    assert splits == [diff, diff]


def test_finding_enrichment_offsets_lazy_and_failed_build_retries(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    target = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    diff = _finding_section("target.py", target)
    equal = (" " + diff)[1:]
    context = verify._FindingDiffContext(diff)
    real = verify._enrichment_section_offsets
    calls = []
    reads = []
    real_read = git_module.read_diff_blob

    def build(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("offset build interrupted")
        return real(text)

    def read(oid, root):
        reads.append(oid)
        return real_read(oid, root)

    monkeypatch.setattr(verify, "_enrichment_section_offsets", build)
    monkeypatch.setattr(git_module, "read_diff_blob", read)
    assert verify.finding_excerpt_binding(diff, "target.py", 3, "new", _diff_context=context)
    assert calls == [] and reads == []
    assert (
        verify.finding_excerpt_binding(diff, "absent.py", 3, "new", cwd=tmp_path, _diff_context=context)
        is False
    )
    assert calls == [] and reads == []
    with pytest.raises(RuntimeError, match="offset build interrupted"):
        verify.finding_excerpt_binding(diff, "target.py", 3, "new", cwd=tmp_path, _diff_context=context)
    assert reads == []
    for text in (diff, equal, diff):
        assert verify.finding_excerpt_binding(
            text, "target.py", 3, "context\nnew", cwd=tmp_path, _diff_context=context
        )
    assert calls == [diff, diff]
    assert reads == [target] * 3
    assert context.section_offsets_for(equal, "target.py") is None


def test_finding_enrichment_offsets_malformed_header_keeps_prior_reads(tmp_path, monkeypatch):
    """splitlines sees a malformed quoted path the LF-only hunk parser ignores."""
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    oid = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    # The embedded line separator in a metadata line is recognized by the
    # enrichment header scanner, not _diff_records. The unpaired surrogate
    # makes the quoted path invalid in the existing unquote helper.
    malformed = 'diff --git a/invalid.py b/invalid.py\nmeta\u2028+++ "b/bad\ud800.py"\n'
    diff = _finding_section("target.py", oid) + malformed
    pure, _, _ = verify._diff_validation_context(diff)
    assert pure == {"target.py": {3: "new"}}
    context = verify._FindingDiffContext(diff)
    original = git_module.read_diff_blob
    reads = []

    def read(blob, cwd):
        reads.append(blob)
        return original(blob, cwd)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    for cache in (None, context, context):
        reads.clear()
        with pytest.raises(UnicodeEncodeError):
            verify.finding_excerpt_binding(
                diff, "target.py", 3, "context\nnew", cwd=tmp_path, _diff_context=cache
            )
        assert reads == [oid]
    assert context._section_offsets is None


def test_finding_enrichment_offsets_warm_absolute_binding_keeps_all_reads(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    left, right = tmp_path / "left", tmp_path / "right"
    for root in (left, right):
        root.mkdir()
        git(root, "init", "-q")
    root = tmp_path / "root"
    root.symlink_to(left, target_is_directory=True)
    target = _finding_blob(left, "first\ncontext\nnew\n")
    other = _finding_blob(left, "first\nother context\nnew\n")
    diff = _finding_section("target.py", target) + _finding_section("other.py", other)
    context = verify._FindingDiffContext(diff)
    assert context.section_offsets_for(diff, "target.py")
    reads = []
    original = git_module.read_diff_blob

    def switch(oid, cwd):
        reads.append(oid)
        value = original(oid, cwd)
        if oid == target:
            root.unlink()
            root.symlink_to(right, target_is_directory=True)
        return value

    monkeypatch.setattr(git_module, "read_diff_blob", switch)
    assert (
        verify.finding_excerpt_binding(
            diff, str(left / "target.py"), 3, "context\nnew", cwd=root, _diff_context=context
        )
        is False
    )
    assert reads == [target, other, "0" * len(other)]
    assert root.resolve() == right


def test_finding_enrichment_offsets_reconstructs_whole_section_without_final_lf(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    other = _finding_blob(tmp_path, "first\nother\nnew\n")
    base = _finding_blob(tmp_path, "first\nrestored immutable context\nold\n")
    missing = "1" * len(base)
    diff = _finding_section("other.py", other) + _finding_section("target.py", missing, base).rstrip(
        "\n"
    )
    context = verify._FindingDiffContext(diff)
    reads = []
    sections = []
    original_read = git_module.read_diff_blob
    original_reconstruct = verify._reconstruct_post_image

    def read(oid, cwd):
        reads.append(oid)
        return original_read(oid, cwd)

    def reconstruct(text, section):
        sections.append(section)
        return original_reconstruct(text, section)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    monkeypatch.setattr(verify, "_reconstruct_post_image", reconstruct)
    for cache in (None, context):
        assert (
            verify.finding_excerpt_binding(
                diff,
                "target.py",
                3,
                "restored immutable context\nnew",
                cwd=tmp_path,
                _diff_context=cache,
            )
            is True
        )
    assert reads == [missing, base] * 2
    assert (
        sections
        == [_finding_section("target.py", missing, base).removeprefix("diff --git ").rstrip("\n")] * 2
    )


def test_finding_enrichment_offsets_concurrent_once_with_fresh_blob_reads(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    target = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    other = _finding_blob(tmp_path, "first\nother context\nnew\n")
    diff = _finding_section("target.py", target) + _finding_section("other.py", other)
    context = verify._FindingDiffContext(diff)
    original = verify._enrichment_section_offsets
    real_read = git_module.read_diff_blob
    calls = []
    reads = []
    lock = Lock()
    barrier = Barrier(4)

    def build(text):
        with lock:
            calls.append(text)
        return original(text)

    def read(oid, cwd):
        with lock:
            reads.append(oid)
        return real_read(oid, cwd)

    def bind(_):
        barrier.wait(timeout=5)
        return verify.finding_excerpt_binding(
            diff, "target.py", 3, "context\nnew", cwd=tmp_path, _diff_context=context
        )

    monkeypatch.setattr(verify, "_enrichment_section_offsets", build)
    monkeypatch.setattr(git_module, "read_diff_blob", read)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(bind, range(4))) == [True] * 4
    assert calls == [diff] and reads == [target] * 4
    # An immutable offset map cannot retain an earlier successful source.
    (tmp_path / ".git" / "objects" / target[:2] / target[2:]).unlink()
    assert (
        verify.finding_excerpt_binding(
            diff, "target.py", 3, "context\nnew", cwd=tmp_path, _diff_context=context
        )
        is False
    )
    assert reads == [target] * 5 + ["0" * len(target)]
    assert calls == [diff]


def test_finding_enrichment_offsets_empty_match_does_not_scan_or_read(tmp_path, monkeypatch):
    import re

    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    oid = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    # Valid +++ / hunk records, but no enrichment section delimiter.
    diff = _finding_section("target.py", oid).split("\n", 1)[1]
    pure, hunks, _ = verify._diff_validation_context(diff)
    assert pure == {"target.py": {3: "new"}}
    assert hunks == {"target.py": [{"start": 3, "end": 3}]}
    assert re.split(r"(?m)^diff --git ", diff) == [diff]
    context = verify._FindingDiffContext(diff)
    original_split = re.split
    original_read = git_module.read_diff_blob
    splits = []
    reads = []

    def split(pattern, text, *args, **kwargs):
        if pattern == r"(?m)^diff --git " and text is diff:
            splits.append(text)
        return original_split(pattern, text, *args, **kwargs)

    def read(blob, cwd):
        reads.append(blob)
        return original_read(blob, cwd)

    monkeypatch.setattr(re, "split", split)
    monkeypatch.setattr(git_module, "read_diff_blob", read)
    for quote, expected in (("new", True), ("context\nnew", False)):
        assert verify.finding_excerpt_binding(diff, "target.py", 3, quote, cwd=tmp_path) is expected
    assert splits == [diff, diff] and reads == []
    for quote, expected in (("new", True), ("context\nnew", False)):
        assert (
            verify.finding_excerpt_binding(
                diff, "target.py", 3, quote, cwd=tmp_path, _diff_context=context
            )
            is expected
        )
    # The empty tuple is a completed lookup, not the no-index sentinel.
    assert context.section_offsets_for(diff, "target.py") == ()
    assert splits == [diff, diff] and reads == []


def test_finding_enrichment_offsets_malformed_header_before_target_never_reads(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    oid = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    malformed = 'diff --git a/invalid.py b/invalid.py\nmeta\u2028+++ "b/bad\ud800.py"\n'
    diff = malformed + _finding_section("target.py", oid)
    pure, _, _ = verify._diff_validation_context(diff)
    assert pure == {"target.py": {3: "new"}}
    context = verify._FindingDiffContext(diff)
    original = git_module.read_diff_blob
    reads = []

    def read(blob, cwd):
        reads.append(blob)
        return original(blob, cwd)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    for cache in (None, context, context):
        with pytest.raises(UnicodeEncodeError):
            verify.finding_excerpt_binding(
                diff, "target.py", 3, "context\nnew", cwd=tmp_path, _diff_context=cache
            )
        assert reads == []
    assert context._section_offsets is None


@pytest.mark.parametrize("empty_segment", ["tail", "interior"])
def test_finding_enrichment_offsets_empty_delimiter_keeps_order(tmp_path, monkeypatch, empty_segment):
    import re

    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    first = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    second = _finding_blob(tmp_path, "first\ncontext\nnew\nextra\n")
    first_section = _finding_section("target.py", first)
    second_section = _finding_section("target.py", second)
    if empty_segment == "tail":
        diff = first_section + second_section + "diff --git "
        assert re.split(r"(?m)^diff --git ", diff)[-1] == ""
    else:
        diff = first_section + "diff --git \n" + second_section
        assert re.split(r"(?m)^diff --git ", diff)[2] == "\n"
    context = verify._FindingDiffContext(diff)
    sections = re.split(r"(?m)^diff --git ", diff)[1:]
    expected = [
        first_section.removeprefix("diff --git "),
        second_section.removeprefix("diff --git "),
    ]
    assert [section for section in sections if section.strip()] == expected
    index = verify._enrichment_section_offsets(diff)
    assert set(index) == {"target.py"}
    assert [diff[start:end] for start, end in index["target.py"]] == expected

    original = git_module.read_diff_blob
    reads = []

    def read(blob, cwd):
        reads.append(blob)
        return original(blob, cwd)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    for cache in (None, context):
        reads.clear()
        assert verify.finding_excerpt_binding(
            diff, "target.py", 3, "context\nnew\nextra", cwd=tmp_path, _diff_context=cache
        )
        assert reads == [first, second]
        reads.clear()
        assert not verify.finding_excerpt_binding(
            diff, "target.py", 3, "invented\nnew", cwd=tmp_path, _diff_context=cache
        )
        assert reads == [first, second]
    assert context.section_offsets_for(diff, "target.py") == index["target.py"]


@pytest.mark.parametrize("post_blob_present", [True, False])
def test_indexed_enrichment_reads_header_then_materializes_only_for_rebuild(
    tmp_path, monkeypatch, post_blob_present
):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    base = _finding_blob(tmp_path, "first\nimmutable context\nold\n")
    post = _finding_blob(tmp_path, "first\nimmutable context\nnew\n")
    if not post_blob_present:
        (tmp_path / ".git" / "objects" / post[:2] / post[2:]).unlink()
    other = _finding_blob(tmp_path, "first\nother context\nnew\n")
    diff = _finding_section("other.py", other) + _finding_section("target.py", post, base)
    offsets = verify._enrichment_section_offsets(diff)["target.py"]
    assert len(offsets) == 1
    start, end = offsets[0]
    header_end = diff.find("\n@@", start, end)
    pure, hunks, _ = verify._diff_validation_context(diff)
    reads = []
    rebuilt_sections = []
    slices = []
    original = git_module.read_diff_blob
    original_reconstruct = verify._reconstruct_post_image

    def read(oid, cwd):
        reads.append(oid)
        return original(oid, cwd)

    def reconstruct(text, section):
        rebuilt_sections.append(section)
        return original_reconstruct(text, section)

    class SliceObserved(str):
        def __getitem__(self, key):
            if isinstance(key, slice):
                slices.append(key)
            return super().__getitem__(key)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    monkeypatch.setattr(verify, "_reconstruct_post_image", reconstruct)
    # The indexed helper receives an observed str only to record slicing;
    # the end-to-end control below uses the exact builtin str required by
    # the public finding binding path.
    target = {"target.py": dict(pure["target.py"])}
    verify._enrich_diff_validation_context(
        SliceObserved(diff),
        tmp_path,
        target,
        {"target.py": hunks["target.py"]},
        only_file="target.py",
        _section_offsets=offsets,
    )
    assert target["target.py"] == {1: "first", 2: "immutable context", 3: "new"}
    expected_reads = [post] if post_blob_present else [post, base]
    assert reads == expected_reads
    expected_slices = [slice(start, header_end)]
    if not post_blob_present:
        expected_slices.append(slice(start, end))
    assert slices == expected_slices
    assert rebuilt_sections == ([] if post_blob_present else [diff[start:end]])

    context = verify._FindingDiffContext(diff)
    for cache in (None, context):
        reads.clear()
        assert verify.finding_excerpt_binding(
            diff, "target.py", 3, "immutable context\nnew", cwd=tmp_path, _diff_context=cache
        )
        assert reads == expected_reads


@pytest.mark.parametrize("failure", ["both-missing", "post-contradicts-hunk"])
def test_indexed_enrichment_unusable_blob_never_materializes_body(tmp_path, monkeypatch, failure):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    base = _finding_blob(tmp_path, "first\nimmutable context\nold\n")
    post = _finding_blob(tmp_path, "first\nuntrusted context\nwrong\n")
    if failure == "both-missing":
        for oid in (post, base):
            (tmp_path / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    diff = _finding_section("target.py", post, base)
    offsets = verify._enrichment_section_offsets(diff)["target.py"]
    assert len(offsets) == 1
    start, end = offsets[0]
    header_end = diff.find("\n@@", start, end)
    pure, hunks, _ = verify._diff_validation_context(diff)
    assert pure == {"target.py": {3: "new"}}
    reads = []
    results = []
    rebuilt_sections = []
    slices = []
    real_read = git_module.read_diff_blob
    real_reconstruct = verify._reconstruct_post_image

    def read(oid, cwd):
        reads.append(oid)
        value = real_read(oid, cwd)
        results.append(value)
        return value

    def reconstruct(text, section):
        rebuilt_sections.append(section)
        return real_reconstruct(text, section)

    class SliceObserved(str):
        def __getitem__(self, key):
            if isinstance(key, slice):
                slices.append(key)
            return super().__getitem__(key)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    monkeypatch.setattr(verify, "_reconstruct_post_image", reconstruct)
    target = {"target.py": dict(pure["target.py"])}
    verify._enrich_diff_validation_context(
        SliceObserved(diff),
        tmp_path,
        target,
        {"target.py": hunks["target.py"]},
        only_file="target.py",
        _section_offsets=offsets,
    )
    expected_reads = [post, base] if failure == "both-missing" else [post]
    expected_results = (
        [None, None] if failure == "both-missing" else ["first\nuntrusted context\nwrong\n"]
    )
    assert target == pure
    assert reads == expected_reads and results == expected_results
    assert slices == [slice(start, header_end)]
    assert rebuilt_sections == []
    context = verify._FindingDiffContext(diff)
    for cache in (None, context):
        for quote, expected in (
            ("new", True),
            ("immutable context\nnew", False),
            ("untrusted context\nnew", False),
        ):
            reads.clear()
            results.clear()
            assert (
                verify.finding_excerpt_binding(
                    diff, "target.py", 3, quote, cwd=tmp_path, _diff_context=cache
                )
                is expected
            )
            assert reads == expected_reads and results == expected_results
    assert rebuilt_sections == []


def test_indexed_enrichment_header_search_stops_at_next_section(tmp_path, monkeypatch):
    from code_forge import git as git_module
    from code_forge import verify

    git(tmp_path, "init", "-q")
    first = _finding_blob(tmp_path, "first\ncontext\nnew\n")
    next_file = _finding_blob(tmp_path, "first\nother\nnew\n")
    later = _finding_blob(tmp_path, "first\ncontext\nnew\nextra\n")
    metadata = _finding_section("target.py", first).split("\n@@", 1)[0] + "\n"
    diff = metadata + _finding_section("other.py", next_file) + _finding_section("target.py", later)
    offsets = verify._enrichment_section_offsets(diff)["target.py"]
    assert len(offsets) == 2
    start, end = offsets[0]
    assert diff.find("\n@@", start, end) == -1
    assert diff.find("\n@@", start) > end  # unbounded search would enter other.py
    later_start, later_end = offsets[1]
    later_header = diff.find("\n@@", later_start, later_end)
    assert later_header != -1
    pure, hunks, _ = verify._diff_validation_context(diff)
    assert pure["target.py"] == {3: "new"}
    original = git_module.read_diff_blob
    reads = []
    slices = []

    def read(oid, cwd):
        reads.append(oid)
        return original(oid, cwd)

    class SliceObserved(str):
        def __getitem__(self, key):
            if isinstance(key, slice):
                slices.append(key)
            return super().__getitem__(key)

    monkeypatch.setattr(git_module, "read_diff_blob", read)
    expected_reads = [first, later]
    control = {"target.py": dict(pure["target.py"])}
    verify._enrich_diff_validation_context(
        diff, tmp_path, control, {"target.py": hunks["target.py"]}, only_file="target.py"
    )
    assert reads == expected_reads
    reads.clear()
    indexed = {"target.py": dict(pure["target.py"])}
    verify._enrich_diff_validation_context(
        SliceObserved(diff),
        tmp_path,
        indexed,
        {"target.py": hunks["target.py"]},
        only_file="target.py",
        _section_offsets=offsets,
    )
    assert reads == expected_reads
    assert slices == [slice(start, end), slice(later_start, later_header)]
    assert indexed == control == {"target.py": {1: "first", 2: "context", 3: "new", 4: "extra"}}
