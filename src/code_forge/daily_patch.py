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
            raise ValueError("missing or reordered operation witnesses")
        for path, (part, lines) in self.patches.items():
            quoted = set()
            for exc in reply["code_excerpts"]:
                if exc["file"] != path:
                    continue
                start = exc["start_line"] - part["patch_line"]
                end = exc["end_line"] - part["patch_line"] + 1
                content = exc["content"]
                values = excerpt_lines(content) if isinstance(content, str) else content
                if not 0 <= start < end <= len(lines) or values != lines[start:end]:
                    raise ValueError("wrong literal patch quote")
                quoted.update(range(start, end))
            headers = [i for i, line in enumerate(lines) if line.startswith("@@ ")]
            if part["patch_offset"] == 0:
                # The operation itself is evidence, even when there is no source hunk.
                if not quoted.issuperset(range(headers[0] if headers else len(lines))):
                    raise ValueError("missing operation header")
            elif not headers or headers[0]:
                headers.insert(0, -1)
            for i, begin in enumerate(headers):
                end = headers[i + 1] if i + 1 < len(headers) else len(lines)
                body = range(begin + 1, end)
                added = [n for n in body if lines[n].startswith("+")]
                removed = [n for n in body if lines[n].startswith("-")]
                if (
                    (added and not quoted.intersection(added))
                    or (removed and not quoted.intersection(removed))
                    or (not added and not removed and not quoted.intersection(body))
                ):
                    raise ValueError("missing patch fragment witness")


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
    context = (
        "Daily patch documents are literal Git changes, NOT new source files. Review the underlying change. "
        "For these documents use PATCH line numbers, keep inner +/- and context markers. Quote ALL header "
        "lines before the first @@ on initial pieces. Quote at least one + and one - line wherever present "
        "in each internal hunk or fragment, or context if neither is present. For a deletion check the "
        "removed code; for renames check both paths. Cite findings on the patch document. Include a root "
        "JSON field operations listing each document's integer index once in order. Documents: "
        + json.dumps({p: item for p, (item, _) in patches.items()}, ensure_ascii=False)
    )
    return ReviewInput("".join(chunks), files, context, patches)
