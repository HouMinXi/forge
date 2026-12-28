# SPDX-License-Identifier: Apache-2.0
"""Bind daily operation witnesses to literal Git patch records, not invented source lines."""

from dataclasses import dataclass
import hashlib
import json
import re

from .diff import patched_file_path
from .reviewer_json import (
    _diff_literal_complete,
    _parse_review_patches,
    _metadata_operation_paths,
    _same_git_header_paths,
    excerpt_lines,
)

_MAX_CONTEXT_BYTES = 96 * 1024
_NUMBERS = {
    "index",
    "start",
    "end",
    "patch_offset",
    "patch_line",
    "patch_bytes",
    "base_line",
    "target_line",
}
_FIELDS = _NUMBERS | {
    "status",
    "base_oid",
    "target_oid",
    "base_path",
    "target_path",
    "base_mode",
    "target_mode",
    "patch_sha256",
}


def safe_path(name):
    """Git names may contain Unicode and spaces, unlike ASCII replay artifact keys."""
    return (
        isinstance(name, str)
        and "\\" not in name
        and not re.search(r"[\x00-\x1f:]", name)
        and not set(name.split("/")) & {"", ".", "..", ".git", ".code-forge"}
    )


def _identity(part, width, name):
    status = part["status"]
    if not re.fullmatch(r"A|D|M|R(?:100|0[5-9][0-9])", status):
        raise ValueError("invalid patch operation")
    for side, absent in (("base", status == "A"), ("target", status == "D")):
        path, oid, mode = (part[side + key] for key in ("_path", "_oid", "_mode"))
        if absent:
            if (path, oid, mode) != (None, None, "000000"):
                raise ValueError("unexpected patch side")
        elif (
            not safe_path(path)
            or mode not in ("100644", "100755")
            or not re.fullmatch(r"[0-9a-f]{%d}" % width, oid)
            or not oid.strip("0")
        ):
            raise ValueError("invalid patch side")
    if name != (part["target_path"] or part["base_path"]):
        raise ValueError("wrong operation path")
    if status not in ("A", "D") and (
        part["base_mode"] != part["target_mode"]
        or (part["base_path"] != part["target_path"]) != status.startswith("R")
        or (part["base_oid"] == part["target_oid"]) != (status == "R100")
    ):
        raise ValueError("inconsistent patch objects")


def _check_text_patch(text):
    # A hunk record always starts with a sign, space or backslash, not metadata.
    if re.search(
        r"(?m)^(?:old mode |new mode |(?:new|deleted) file mode (?!100(?:644|755)\r?$)"
        r"|index [0-9a-f]+\.\.[0-9a-f]+ (?!100(?:644|755)\r?$)|GIT binary patch\r?$|Binary files )",
        text,
    ):
        raise ValueError("unsupported daily patch metadata")


_HUNK = re.compile(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(?: .*)?\r?$")


def _check_records(text, label):
    # Signed source records can look like ---/+++ metadata. A hunk header,
    # however, must always be followed by at least one source record.
    needs_body = False
    for record in text.removesuffix("\n").split("\n"):
        if record.startswith(("+", "-", " ")):
            needs_body = False
        elif not needs_body and _HUNK.fullmatch(record):
            needs_body = True
        elif needs_body or record.removesuffix("\r") != "\\ No newline at end of file":
            raise ValueError(f"invalid {label} record")
    if needs_body:
        raise ValueError(f"{label} has no hunk body")


def _check_header(part, text):
    status = part["status"]
    head, hunk, body = text.replace("\r\n", "\n").partition("\n@@ ")
    metadata = head.split("\n")
    if not hunk and len(text.encode()) < part["patch_bytes"]:
        raise ValueError("partial patch must include the first hunk")
    if hunk:
        _check_records("@@ " + body, "partial patch")
    # Git retains the literal prefixes and quoting from the diff header.
    # A tab after a path containing spaces separates it from the timestamp.
    pair = None
    if hunk:
        if (
            len(metadata) < 3
            or not metadata[-2].startswith("--- ")
            or not metadata[-1].startswith("+++ ")
        ):
            raise ValueError("missing patch body paths")
        pair = tuple(line[4:].partition("\t")[0] for line in metadata[-2:])
    if status.startswith("R"):
        if metadata[1:2] != [f"similarity index {int(status[1:])}%"]:
            raise ValueError("rename score mismatch")
        if (
            len(metadata) < 4
            or not metadata[2].startswith("rename from ")
            or _metadata_operation_paths(metadata[0], metadata[1:4], hunk_paths=pair)
            != (part["base_path"], part["target_path"])
        ):
            raise ValueError("rename header path mismatch")
    else:
        source, target, name = _same_git_header_paths(metadata[0])
        if name != (part["target_path"] or part["base_path"]):
            raise ValueError("operation header path mismatch")
        expected = ("/dev/null" if status == "A" else source, "/dev/null" if status == "D" else target)
        if pair is not None and pair != expected:
            raise ValueError("patch body path mismatch")
    if status in ("A", "D"):
        mode = (
            "new file mode " + part["target_mode"]
            if status == "A"
            else "deleted file mode " + part["base_mode"]
        )
        if metadata[1:2] != [mode]:
            raise ValueError("operation mode mismatch")
    indexes = [line for line in metadata if line.startswith("index ")]
    if status == "R100":
        if indexes or len(metadata) != 5 or metadata[-1]:
            raise ValueError("unexpected pure rename payload")
        return
    if len(indexes) != 1:
        raise ValueError("missing operation object names")
    match = re.fullmatch(r"index ([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})(?: (100644|100755))?", indexes[0])
    if not match or match[3] != (None if status in ("A", "D") else part["target_mode"]):
        raise ValueError("invalid operation index")
    for oid, prefix in ((part["base_oid"], match[1]), (part["target_oid"], match[2])):
        if not (oid or "0" * 64).startswith(prefix):
            raise ValueError("operation object mismatch")


def _check_complete(part, text):
    if hashlib.sha256(text.encode()).hexdigest() != part["patch_sha256"]:
        raise ValueError("patch digest mismatch")
    patches = _parse_review_patches(text)
    if len(patches) != 1 or not _diff_literal_complete(text, patches) or patches[0].is_binary_file:
        raise ValueError("incomplete operation patch")
    patch = patches[0]
    if (
        patched_file_path(patch, source=True) != part["base_path"]
        or (None if patch.is_removed_file else patched_file_path(patch)) != part["target_path"]
    ):
        raise ValueError("operation path mismatch")
    status = part["status"]
    if status.startswith("R"):
        if not patch.is_rename or bool(patch) == (status == "R100"):
            raise ValueError("rename metadata mismatch")
    elif not patch:
        if status not in ("A", "D"):
            raise ValueError("missing patch body")
        oid = part["target_oid"] or part["base_oid"]
        empty = (
            "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
            if len(oid) == 40
            else hashlib.sha256(b"blob 0\0").hexdigest()
        )
        if oid != empty:
            raise ValueError("nonempty blob without body")
    return patch


def _check_continuation(part, text):
    old, new = part["base_line"], part["target_line"]
    _check_records(text, "continuation")
    header = _HUNK.fullmatch(text.partition("\n")[0])
    if (
        not (old or new)
        or (part["base_path"] is None and old)
        or (part["target_path"] is None and new)
        or (text.startswith("@@ ") and (not header or (old, new) != tuple(map(int, header.groups()))))
        or (text.startswith("+") and not new)
        or (text.startswith("-") and not old)
        or (text.startswith(" ") and not (old and new))
    ):
        raise ValueError("invalid continuation source coordinates")


class PatchEvidenceError(ValueError):
    """A failed witness with a diagnostic code independent of model text."""

    def __init__(self, detail, message):
        super().__init__(message)
        self.detail = detail


@dataclass
class ReviewInput:
    diff: str
    files: list[str]
    context: str
    patches: dict[str, tuple[dict, list[str]]]

    def boundaries(self):
        notes = {}
        for path, (part, lines) in self.patches.items():
            left = part["patch_offset"]
            right = left + part["end"] - part["start"]
            size = part["patch_bytes"]
            if left or right < size:
                notes[path] = (
                    f"{path}: partial [{left},{right}) of {size} bytes, patch lines "
                    f"{part['patch_line']}..{part['patch_line'] + len(lines) - 1}. "
                    "This is an intentional review slice, not a truncated change. Original @@ counts "
                    "describe the WHOLE hunk. Earlier/later lines belong to separate groups. "
                    "Do not apply the slice as a standalone patch or infer a defect from its boundary. "
                    "Review the underlying change, including any actual defects visible here."
                )
        return notes

    def check_operations(self, reply):
        if not self.patches:
            return
        expected = [part["index"] for part, _ in self.patches.values()]
        if reply.get("operations") != expected or any(type(i) is not int for i in reply["operations"]):
            raise PatchEvidenceError("patch-operations", "missing or reordered operation witnesses")
        for path, (part, lines) in self.patches.items():
            quoted = set()
            for exc in reply["code_excerpts"]:
                if exc["file"] != path:
                    continue
                if (
                    _literal_slice(
                        lines, part["patch_line"], exc["start_line"], exc["end_line"], exc["content"]
                    )
                    is None
                ):
                    raise PatchEvidenceError("patch-quote", "wrong literal patch quote")
                start = exc["start_line"] - part["patch_line"]
                end = exc["end_line"] - part["patch_line"] + 1
                quoted.update(range(start, end))
            for kind, begin, end in _segments(part, lines):
                if kind == "header":
                    if not quoted.issuperset(range(begin, end)):
                        raise PatchEvidenceError("patch-header", "missing operation header")
                    continue
                body, added, removed = _hunk_parts(lines, begin, end)
                if (
                    (added and not quoted.intersection(added))
                    or (removed and not quoted.intersection(removed))
                    or (not added and not removed and not quoted.intersection(body))
                ):
                    raise PatchEvidenceError("patch-witness", "missing patch fragment witness")


def _excerpt_candidates(values):
    candidates = [values]
    if values and all(isinstance(value, str) and value.startswith("+") for value in values):
        candidates.append([value[1:] for value in values])
    return candidates


def _find_line_sequence(lines, values, start, stop):
    """Return the first line index in [start, stop] matching values, or None."""
    count = len(values)
    if not count or start > stop:
        return None
    prefix = [0] * count
    matched = 0
    for index in range(1, count):
        while matched and values[index] != values[matched]:
            matched = prefix[matched - 1]
        if values[index] == values[matched]:
            matched += 1
        prefix[index] = matched
    matched = 0
    limit = min(len(lines), stop + count)
    for index in range(start, limit):
        line = lines[index]
        while matched and line != values[matched]:
            matched = prefix[matched - 1]
        if line == values[matched]:
            matched += 1
            if matched == count:
                return index - count + 1
    return None


def _literal_values(content):
    return excerpt_lines(content) if isinstance(content, str) else content


def _literal_slice(lines, base, start, end, content):
    values = _literal_values(content)
    if not isinstance(values, list):
        return None
    begin, finish = start - base, end - base + 1
    if not 0 <= begin < finish <= len(lines) or values != lines[begin:finish]:
        return None
    return values


def _hunk_parts(lines, begin, end):
    body = range(begin + 1, end)
    return (
        body,
        [n for n in body if lines[n].startswith("+")],
        [n for n in body if lines[n].startswith("-")],
    )


def _segments(part, lines):
    """Return the exact header/hunk segments that check_operations requires."""
    headers = [i for i, line in enumerate(lines) if line.startswith("@@ ")]
    if part["patch_offset"] == 0:
        if not headers:
            return [("header", 0, len(lines))]
        segments = [("header", 0, headers[0])]
        segments.extend(
            ("hunk", begin, headers[i + 1] if i + 1 < len(headers) else len(lines))
            for i, begin in enumerate(headers)
        )
        return segments
    if not headers or headers[0]:
        headers.insert(0, -1)
    return [
        ("hunk", begin, headers[i + 1] if i + 1 < len(headers) else len(lines))
        for i, begin in enumerate(headers)
    ]


def _witness_need(lines, begin, end):
    body, added, removed = _hunk_parts(lines, begin, end)
    if added and removed:
        return "one + line and one - line"
    if added:
        return "one + line"
    if removed:
        return "one - line"
    if body and all(lines[n].startswith("\\") for n in body):
        return "the no-newline marker"
    return "one context line"


def normalize_patch_excerpts(reply, patches):
    """Normalize exact literal patch quotes that used the synthetic outer '+' or piece-relative lines in place."""
    if not patches or not isinstance(reply, dict):
        return
    excerpts = reply.get("code_excerpts")
    if isinstance(excerpts, list):
        for exc in excerpts:
            if (
                not isinstance(exc, dict)
                or not isinstance(exc.get("file"), str)
                or exc["file"] not in patches
            ):
                continue
            part, lines = patches[exc["file"]]
            base = part["patch_line"]
            content = exc.get("content")
            values = _literal_values(content)
            if not isinstance(values, list):
                continue
            candidates = _excerpt_candidates(values)
            start, end = exc.get("start_line"), exc.get("end_line")
            ranges = [(start, end)]
            if type(start) is int and type(end) is int:
                ranges.append((start + base - 1, end + base - 1))
            matched = False
            for candidate_start, candidate_end in ranges:
                if matched:
                    break
                if type(candidate_start) is not int or type(candidate_end) is not int:
                    continue
                for candidate in candidates:
                    if _literal_slice(lines, base, candidate_start, candidate_end, candidate) is None:
                        continue
                    exc["start_line"], exc["end_line"] = candidate_start, candidate_end
                    if isinstance(content, str):
                        exc["content"] = "\n".join(candidate) + ("\n" if content.endswith("\n") else "")
                    else:
                        exc["content"] = candidate
                    matched = True
                    break
    findings = reply.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("file"), str)
                or item["file"] not in patches
            ):
                continue
            part, lines = patches[item["file"]]
            base = part["patch_line"]
            excerpt = item.get("excerpt")
            line = item.get("line")
            if not isinstance(excerpt, str) or type(line) is not int or line < 0:
                continue
            values = excerpt_lines(excerpt)
            candidates = _excerpt_candidates(values)
            if line == 0:
                targets = [0]
            else:
                targets = []
                if base <= line < base + len(lines):
                    targets.append(line)
                relative = line + base - 1
                if 1 <= line <= len(lines) and relative not in targets:
                    targets.append(relative)
            for candidate_line in targets:
                if candidate_line == 0:
                    low, high = 0, len(lines) - len(values)
                else:
                    target_index = candidate_line - base
                    low = max(0, target_index - len(values) + 1)
                    high = min(target_index, len(lines) - len(values))
                if low > high:
                    continue
                for candidate in candidates:
                    if _find_line_sequence(lines, candidate, low, high) is None:
                        continue
                    item["line"] = candidate_line
                    item["excerpt"] = "\n".join(candidate) + ("\n" if excerpt.endswith("\n") else "")
                    break
                else:
                    continue
                break


def review_input(request):
    """Keep whole ordinary files on the source path; expose special changes as patch documents."""
    _check_text_patch(request["diff"])
    if request["kind"] == "daily-request-v1":
        return ReviewInput(request["diff"], request["files"], "", {})
    parts = request["parts"]
    if not isinstance(parts, list) or len(parts) != len(request["files"]):
        raise ValueError("invalid patch manifest")
    raw = request["diff"].encode()
    chunks, files, patches = [], [], {}
    previous, cursor = -1, 0
    for part, name in zip(parts, request["files"], strict=True):
        if (
            not isinstance(part, dict)
            or part.keys() != _FIELDS
            or any(type(part[k]) is not int or part[k] < 0 for k in _NUMBERS)
            or part["index"] <= previous
            or part["patch_line"] < 1
            or not re.fullmatch(r"[0-9a-f]{64}", part["patch_sha256"])
        ):
            raise ValueError("invalid patch part")
        _identity(part, len(request["base"]), name)
        previous = part["index"]
        size = part["end"] - part["start"]
        offset = part["patch_offset"]
        if (
            part["start"] != parts[0]["start"] + cursor
            or not 0 < size <= len(raw) - cursor
            or offset + size > part["patch_bytes"]
            or offset > part["start"]
            or (offset == 0) != (part["patch_line"] == 1)
            or (offset and cursor)
            or (offset + size < part["patch_bytes"] and cursor + size != len(raw))
        ):
            raise ValueError("discontinuous patch part")
        text = raw[cursor : cursor + size].decode()
        cursor += size
        if (
            not text.endswith("\n")
            or text.startswith("diff --git ") != (offset == 0)
            or "\ndiff --git " in text
        ):
            raise ValueError("invalid patch frame")
        if not offset:
            _check_header(part, text)
            if part["base_line"] or part["target_line"]:
                raise ValueError("unexpected initial line numbers")
        else:
            _check_continuation(part, text)
        if size == part["patch_bytes"]:
            patch = _check_complete(part, text)
            if (
                part["status"] in ("A", "M")
                and patch.added
                and all(hunk.target_length for hunk in patch)
            ):
                chunks.append(text)
                files.append(name)
                continue
        path = f"daily-patch/{previous}.patch"
        if path in request["files"]:
            raise ValueError("ambiguous patch name")
        lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
        patches[path] = (part, lines)
        files.append(path)
        chunks.append(
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -0,0 +{part['patch_line']},{len(lines)} @@\n"
            + "".join("+" + line + "\n" for line in lines)
        )
    if cursor != len(raw) or not patches:
        raise ValueError("unassigned patch bytes or no special operation")
    literal, witnesses = [], []
    for path, (part, lines) in patches.items():
        literal.append(f"{path} (absolute PATCH line number<TAB>literal line):")
        literal.extend(f"{part['patch_line'] + i}\t{line}" for i, line in enumerate(lines))
        hunk_number = 0
        for kind, begin, end in _segments(part, lines):
            if kind == "header":
                witnesses.append(
                    f"{path} header: lines {part['patch_line'] + begin}-"
                    f"{part['patch_line'] + end - 1}, quote all lines"
                )
                continue
            hunk_number += 1
            first = part["patch_line"] + (begin + 1 if begin >= 0 else 0)
            witnesses.append(
                f"{path} hunk {hunk_number}: lines {first}-{part['patch_line'] + end - 1}, "
                f"quote at least {_witness_need(lines, begin, end)}"
            )
    literal_text = "\n".join(literal)
    witness_text = "\n".join(witnesses)
    documents_text = json.dumps({p: item for p, (item, _) in patches.items()}, ensure_ascii=False)
    base = (
        "Daily patch documents are literal Git changes, NOT new source files. Review the underlying change. "
        "Only the OUTER diff markers are formatting. For patch documents use absolute PATCH line "
        "numbers and keep the inner signs (+/-), context spaces and literal @@ records. Quote ALL header "
        "lines before the first @@ on initial pieces. Quote at least one + and one - line wherever present "
        "in each internal hunk or fragment, or context if neither is present. For a deletion check the "
        "removed code; for renames check both paths. Cite findings on the patch document. "
        'Root JSON MUST include the exact field "operations": '
        + json.dumps([part["index"] for part, _ in patches.values()], separators=(",", ":"))
        + " listing each document's integer index once in order. "
        "These are minimum witnesses, not a coverage target. For the cycle's 60% coverage check, "
        "count the supplied patch document lines, not just the inner additions. "
    )
    with_literal = (
        "The synthetic diff adds one outer '+' to every patch-document line. In code_excerpts set file to "
        "the daily-patch path, start_line/end_line to the absolute PATCH line numbers in the literal "
        "listing, and content to the literal lines after the first tab, without that outer '+'. "
        "Exact literal lines:\n" + literal_text + "\n"
    )
    without_literal = (
        "The literal listing is omitted for size. In the annotated synthetic diff, ignore the bracketed "
        "line-number column; use its number as the absolute PATCH line number, strip exactly one leading "
        "'+' from the line to its right, and copy the remaining literal line exactly. The literal patch "
        "document is the synthetic hunk body; its header lines are the body lines before the literal "
        "'@@ ' line, including the 'diff --git', 'index', '---' and '+++' lines. "
    )

    def assemble(include_literal, include_witnesses, include_documents):
        parts = [base, with_literal if include_literal else without_literal]
        if include_witnesses:
            parts.append("Required witnesses:\n" + witness_text + "\n")
        if include_documents:
            parts.append("Documents: " + documents_text)
        return "".join(parts)

    for include_literal, include_witnesses, include_documents in (
        (True, True, True),
        (False, True, True),
        (False, False, True),
        (False, False, False),
    ):
        context = assemble(include_literal, include_witnesses, include_documents)
        if len(context.encode()) <= _MAX_CONTEXT_BYTES:
            break
    return ReviewInput("".join(chunks), files, context, patches)
