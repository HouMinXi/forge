# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026, Minxi Hou <houminxi@gmail.com>
"""install-hooks subcommand: write .git/hooks/pre-commit hook.

Resolves the hooks directory (worktree-safe), backs up and chains any
existing hook, embeds an absolute code-forge path, and aborts when
core.hooksPath is set. Idempotent on re-install.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import IO, Callable, Mapping, NamedTuple, Optional

from .exit_codes import EXIT_FAIL, EXIT_PASS
from .gate_check import (
    InvalidMutationTestConfig,
    InvalidPresubmitConfig,
    InvalidTestConfig,
    load_gate_config,
)
from .review_policy import InvalidReviewPolicy, review_policy_from_config, validate_review_policy
from .git import git_subprocess_env


def _hook_git_env() -> dict[str, str]:
    """Ignore inherited Git configuration injection for hook path resolution.

    Drops GIT_CONFIG_COUNT, GIT_CONFIG_PARAMETERS, GIT_CONFIG_KEY_* and
    GIT_CONFIG_VALUE_*. GIT_CONFIG_GLOBAL and GIT_CONFIG_NOSYSTEM stay: they
    isolate configuration rather than inject entries.
    """
    return {
        key: value
        for key, value in git_subprocess_env().items()
        if key not in {"GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }


def resolve_hooks_dir(
    cwd: Path,
    run_cmd: Callable = subprocess.run,
) -> Path:
    """Resolve git hooks directory via git rev-parse --git-path hooks.

    Args:
        cwd: working directory (repo root)
        run_cmd: subprocess.run callable (injected for testing)

    Returns:
        Absolute Path to hooks directory

    Raises:
        RuntimeError: if not in a git repo or git command fails
    """
    try:
        result = run_cmd(
            ["git", "rev-parse", "--git-path", "hooks"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=5,
            cwd=str(cwd),
            env=_hook_git_env(),
        )
        hooks_path = result.stdout.strip()
    except subprocess.CalledProcessError as e:
        raise RuntimeError("Not in a git repository or git command failed: %s" % e) from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("git rev-parse timed out: %s" % e) from e

    # If relative, resolve against repo root
    hooks_path_obj = Path(hooks_path)
    if not hooks_path_obj.is_absolute():
        # Get repo root via git rev-parse --show-toplevel
        try:
            root_result = run_cmd(
                ["git", "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                timeout=5,
                cwd=str(cwd),
                env=_hook_git_env(),
            )
            repo_root = Path(root_result.stdout.strip())
            hooks_path_obj = repo_root / hooks_path_obj
        except subprocess.CalledProcessError as e:
            raise RuntimeError("git rev-parse --show-toplevel failed: %s" % e) from e

    return hooks_path_obj.resolve()


def check_hooks_path_override(
    cwd: Path,
    run_cmd: Callable = subprocess.run,
) -> str | None:
    """Check if core.hooksPath is set.

    Args:
        cwd: working directory
        run_cmd: subprocess.run callable (injected for testing)

    Returns:
        The value of core.hooksPath if set and non-empty, None otherwise
    """
    try:
        result = run_cmd(
            ["git", "config", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
            cwd=str(cwd),
            env=_hook_git_env(),
        )
        # returncode 1 means "not set", which is normal
        if result.returncode == 0:
            value = result.stdout.strip()
            return value if value else None
        return None
    except subprocess.TimeoutExpired:
        return None


_NO_FORGE_INVOCATION = (
    "Cannot resolve code-forge path: 'code-forge' not on PATH and sys.executable is not valid"
)
_INVOCATION_DETAIL_LIMIT = 240


class _ForgeInvocationResolution(NamedTuple):
    invocation: str | None
    status: str
    detail: str


def _invocation_detail(text: str) -> str:
    """Bound only new diagnostic detail, never compatibility log messages."""
    flat = " ".join(text.split())
    if len(flat) > _INVOCATION_DETAIL_LIMIT:
        return flat[: _INVOCATION_DETAIL_LIMIT - 3] + "..."
    return flat


def _interpreter_invocation() -> str | None:
    if sys.executable and os.access(sys.executable, os.X_OK):
        return "%s -m code_forge gate-check" % shlex.quote(sys.executable)
    return None


def _resolve_forge_invocation() -> _ForgeInvocationResolution:
    """Retain probe provenance without changing the installer's fallback."""
    logger = logging.getLogger("code_forge")
    status = "fallback_no_primary"
    detail = "no executable code-forge on PATH"
    forge_exe = shutil.which("code-forge")
    if forge_exe is not None and os.access(forge_exe, os.X_OK):
        try:
            result = subprocess.run(
                [forge_exe, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1,
                check=False,
            )
            if result.returncode == 0 and result.stdout.strip().startswith("code-forge "):
                # Preserve the successful-primary short circuit: do not touch
                # sys.executable or probe interpreter access here.
                return _ForgeInvocationResolution(
                    "%s gate-check" % shlex.quote(forge_exe), "primary_ok", ""
                )
            else:
                logger.warning(
                    "code-forge at %s failed --version check; falling back to sys.executable",
                    forge_exe,
                )
                if result.returncode != 0:
                    status = "primary_exit_failure"
                    detail = "PATH executable --version exited with status %s" % result.returncode
                else:
                    status = "primary_invalid_output"
                    detail = "PATH executable --version returned invalid version output"
        except subprocess.TimeoutExpired:
            logger.warning(
                "code-forge at %s --version timed out; falling back to sys.executable",
                forge_exe,
            )
            status = "primary_timeout"
            detail = "PATH executable --version timed out"
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(
                "code-forge at %s --version raised %s; falling back to sys.executable",
                forge_exe,
                e,
            )
            status = "primary_os_error" if isinstance(e, OSError) else "primary_subprocess_error"
            detail = "PATH executable --version raised %s: %s" % (type(e).__name__, e)

    invocation = _interpreter_invocation()
    if invocation is None and status == "fallback_no_primary":
        status = "no_usable_invocation"
        detail = _NO_FORGE_INVOCATION
    return _ForgeInvocationResolution(invocation, status, _invocation_detail(detail))


def resolve_forge_path() -> str:
    """Resolve the same preferred executable/fallback used by install-hooks."""
    resolution = _resolve_forge_invocation()
    if resolution.invocation is not None:
        return resolution.invocation
    raise RuntimeError(_NO_FORGE_INVOCATION)


# Non-ASCII grep patterns for two-mode check (ai-smell and strict).
# ai-smell: only confusable typographic chars by Unicode codepoint (PCRE \x{HHHH}).
# Codepoints covered:
#   U+2014 em dash, U+2013 en dash,
#   U+2018/U+2019 smart single quotes, U+201C/U+201D smart double quotes,
#   U+2026 ellipsis, U+2192 right arrow, U+00A0 non-breaking space.
# Byte-mode perl patterns (no -CSD; perl matches raw bytes).
# grep -P (PCRE) is GNU-only; BSD grep rejects it with exit 2.
# UTF-8 continuation bytes (0x80-0xBF) cannot alias start bytes, so
# these multi-byte sequences cannot false-positive inside other chars.
_NON_ASCII_PATTERN_AI_SMELL = (
    r"\xE2\x80\x94|\xE2\x80\x93|\xE2\x80\x98|\xE2\x80\x99|"
    r"\xE2\x80\x9C|\xE2\x80\x9D|\xE2\x80\xA6|\xE2\x86\x92|\xC2\xA0"
)
# strict: all non-ASCII bytes; TAB, LF, CR are allowed.
_NON_ASCII_PATTERN_STRICT = r"[^\t\x0A\x0D\x20-\x7E]"

# AI-vocab check: 6-word high-signal subset from the full 19-word SKILL.md list.
# This narrower set is intentional -- the full 19-word list produces false
# positives in technical code (e.g. "robust", "ensure", "leverage" appear in
# legitimate API docs and release notes). The 6-word subset catches the
# clearest AI-smell markers with very low false-positive rate.
_AI_VOCAB_PATTERN = "delve|tapestry|testament|moreover|furthermore|it is worth noting"


def _build_non_ascii_pattern(non_ascii_mode: str) -> str:
    """Return perl regex pattern string for the given non_ascii_mode."""
    if non_ascii_mode == "strict":
        return _NON_ASCII_PATTERN_STRICT
    return _NON_ASCII_PATTERN_AI_SMELL


def _build_d12_precommit_block(non_ascii_mode: str) -> str:
    """Build the staged-diff non-ASCII + AI-vocab check block.

    Placed after carveout and attestation, before presubmit runner.
    Runs only for code commits (non-code exits at carveout).
    """
    pattern = _build_non_ascii_pattern(non_ascii_mode)
    return (
        "# built-in: non-ASCII check on staged diff\n"
        "# ai-smell mode blocks confusable typographic chars;"
        " strict mode blocks all non-ASCII\n"
        "_NON_ASCII=$(git diff --cached -U0 | grep '^+' | grep -v '^+++' | \\\n"
        "    perl -ne 'print if /%s/' | head -5)\n" % pattern + 'if [ -n "$_NON_ASCII" ]; then\n'
        '    echo "code-forge: non-ASCII characters in staged diff:" >&2\n'
        "    printf '%%s\\n' \"$_NON_ASCII\" >&2\n"
        "    exit 1\n"
        "fi\n"
        "# built-in: AI-vocab check on staged diff\n"
        "# 6-word high-signal subset (narrower than SKILL.md's 19-word list"
        " to reduce false positives)\n"
        "_AI_VOCAB=$(git diff --cached -U0 | grep '^+' | grep -v '^+++' | grep -iE \\\n"
        "    '%s' | head -5)\n" % _AI_VOCAB_PATTERN + 'if [ -n "$_AI_VOCAB" ]; then\n'
        '    echo "code-forge: AI vocabulary detected in staged diff:" >&2\n'
        "    printf '%s\\n' \"$_AI_VOCAB\" >&2\n"
        "    exit 1\n"
        "fi\n"
        "\n"
    )


def _build_presubmit_block(entries: list[dict]) -> str:
    """Build the presubmit runner block for each configured linter entry.

    Each entry dict must have:
        command: list[str]       -- linter command (already validated)
        applies_to: str          -- glob (for display only)
        on: str                  -- "diff" or "patch"
        applies_to_grep: str     -- POSIX ERE for grep -E (precomputed by schema validator)
        when_exists: str         -- optional activation path

    Args:
        entries: list of validated presubmit entry dicts

    Returns:
        Shell script fragment (empty string if entries is empty)

    Raises:
        ValueError: if an entry has an unexpected 'on' value (defensive;
                    schema validation rejects on=message before this point)
    """
    if not entries:
        return ""

    lines = []
    for entry in entries:
        on_value = entry.get("on", "")
        if on_value not in ("diff", "patch"):
            raise ValueError("presubmit entry 'on' must be 'diff' or 'patch', got: %r" % on_value)

        cmd = entry["command"]
        # shlex.quote each element for safe shell embedding (F3 constraint)
        cmd_str = " ".join(shlex.quote(c) for c in cmd)
        cmd0_quoted = shlex.quote(cmd[0])
        grep_pattern = entry["applies_to_grep"]
        when_exists = entry.get("when_exists")

        indent = ""
        if when_exists is not None:
            lines.append('if [ -e "%s" ]; then' % when_exists)
            indent = "    "

        # Binary existence check: handles PATH executables (command -v)
        # AND relative/absolute paths like scripts/my-linter.sh ([ -x ]).
        lines.append(
            "%scommand -v %s >/dev/null 2>&1 || [ -x %s ] || {" % (indent, cmd0_quoted, cmd0_quoted)
        )
        lines.append(
            '%s    echo "code-forge: presubmit FAILED: %s not found" >&2; exit 1; }' % (indent, cmd[0])
        )

        # Filter staged files matching applies_to_grep
        lines.append("%s_MATCH=$(printf '%%s\\n' \"$STAGED\" | grep -E '%s')" % (indent, grep_pattern))
        lines.append('%sif [ -n "$_MATCH" ]; then' % indent)

        # Run command: pipe git diff --cached -- $_MATCH to the linter
        lines.append("%s    git diff --cached -- $_MATCH | %s || {" % (indent, cmd_str))
        lines.append(
            '%s        echo "code-forge: presubmit FAILED: %s returned non-zero" >&2;'
            " exit 1; }" % (indent, cmd[0])
        )
        lines.append("%sfi" % indent)

        if when_exists is not None:
            lines.append("fi")

        lines.append("")

    return "\n".join(lines)


def _build_planning_leak_guard() -> str:
    """Build the planning-leak guard block.

    Blocks staging of .planning/ and CLAUDE.md paths.
    Placed BEFORE the non-code carveout (these paths must never
    enter history regardless of commit type).
    """
    return (
        "# planning-leak guard: block .planning/ and CLAUDE.md staging\n"
        "_LEAK=$(git diff --cached --no-relative --name-only -z | tr '\\0' '\\n' | "
        "grep -E '^\\.planning/|(^|/)CLAUDE\\.md$')\n"
        'if [ -n "$_LEAK" ]; then\n'
        '    echo "code-forge: BLOCKED: staged paths must never '
        'enter history:" >&2\n'
        "    printf '%s\\n' \"$_LEAK\" | sed 's/^/  /' >&2\n"
        "    exit 1\n"
        "fi\n"
        "\n"
    )


def _build_review_block(forge_invocation: str) -> str:
    """Build the LLM review block for the pre-commit hook.

    Calls code-forge review on staged changes (HEAD commit vs staged files).
    Blocks by default when no backend is configured (exit 2) or when
    the review is delegated to an inline outlet (exit 5). Set
    FORGE_ALLOW_NO_BACKEND=1 to allow graceful degradation. The review
    still measures mutation normally, so its receipts authorize a cycle;
    the staged snapshot itself is measured separately by
    `mutation-check --head INDEX`.

    Args:
        forge_invocation: the forge invocation string (e.g.
            "/usr/bin/code-forge gate-check"); MUST end with
            " gate-check" -- the suffix is stripped via rsplit to
            derive the base binary path for the review command.
            This invariant is maintained by resolve_forge_path().

    Returns:
        Shell script fragment for the review invocation.
    """
    base_path = forge_invocation.rsplit(" gate-check", 1)[0]
    # Unquote shlex-embedded path for safe use in shell.
    # shlex.split reverses shlex.quote correctly (handles
    # paths with spaces, apostrophes, etc.).
    try:
        tokens = shlex.split(base_path)
    except ValueError:
        tokens = [base_path]
    # cmd_name: basename of the executable for PATH lookup.
    cmd_name = os.path.basename(tokens[0])
    # Detect Python-module invocation (python3 -m code_forge).
    is_python_module = len(tokens) >= 3 and tokens[1] == "-m"
    if is_python_module:
        # Python-module: PATH lookup on interpreter, then
        # add module args. Unquoted for word splitting.
        mod_args = " ".join(shlex.quote(t) for t in tokens[2:])
        invoke = (
            "    FORGE_SKIP_WORKTREE_CHECK=1 FORGE_INDEX_NON_NATIVE_L2=1 "
            '"$_FORGE" -m %s review \\\n' % mod_args
        )
    else:
        invoke = '    FORGE_SKIP_WORKTREE_CHECK=1 FORGE_INDEX_NON_NATIVE_L2=1 "$_FORGE" review \\\n'
    # Fallback: absolute path for off-PATH installs.
    abs_path = shlex.quote(tokens[0])
    result = (
        "# LLM review: up to 2 rounds via CN backend\n"
        "_FORGE=$(command -v %s 2>/dev/null)\n"
        'if [ -z "$_FORGE" ]; then\n'
        "    _FORGE=%s\n"
        "fi\n"
        'if [ -n "$_FORGE" ] && [ -x "$_FORGE" ]; then\n'
    ) % (cmd_name, abs_path)
    result += invoke
    result += (
        "        --baseline HEAD --head INDEX \\\n"
        "        --max-total-rounds 2 --quiet || {\n"
        "        _RC=$?\n"
        '        if [ "$_RC" -eq 2 ]; then\n'
        '            echo "code-forge: review skipped'
        ' (no backend configured)" >&2\n'
        '            if [ "${FORGE_ALLOW_NO_BACKEND:-0}" != "1" ];'
        " then exit 1; fi\n"
        '        elif [ "$_RC" -eq 5 ]; then\n'
        '            echo "code-forge: review delegated'
        ' (inline outlet)" >&2\n'
        '            if [ "${FORGE_ALLOW_NO_BACKEND:-0}" != "1" ];'
        " then exit 1; fi\n"
        "        else\n"
        '            echo "code-forge: review FAILED'
        ' (exit $_RC)" >&2\n'
        "            exit 1\n"
        "        fi\n"
        "    }\n"
        "else\n"
        '    echo "code-forge: review: code-forge not found,'
        ' skipping" >&2\n'
        "fi\n"
        "\n"
    )
    return result


def _verify_attempt(
    command: str,
    indent: str,
    *,
    output_var: str = "VERIFY_OUT",
    on_failure: str | None = None,
) -> str:
    """Build one verify command block that replays failure output."""
    body = on_failure
    if body is None:
        body = f'{indent}    echo "${output_var}" >&2\n{indent}    exit 1\n'
    return f"{indent}{output_var}=$({command}) || {{\n{body}{indent}}}\n"


def _build_attestation_block(forge_command: str, review_policy: str) -> str:
    """Build the receipt attestation block for one review policy."""
    forge_verify = f"{forge_command} verify --head INDEX 2>&1"
    six_lens_verify = f"{forge_command} verify --six-lens --head INDEX 2>&1"
    if review_policy == "forge":
        return (
            "# code-forge receipt attestation check"
            " (skipped for declared-class commits)\n"
            'if [ -z "$_FORGE_DECLARED" ]; then\n' + _verify_attempt(forge_verify, "    ") + "fi\n\n"
        )
    if review_policy == "six-lens":
        return (
            "# code-forge six-lens attestation check"
            " (skipped for declared-class commits)\n"
            'if [ -z "$_FORGE_DECLARED" ]; then\n' + _verify_attempt(six_lens_verify, "    ") + "fi\n\n"
        )
    inner_failure = (
        '            echo "$SIX_LENS_OUT" >&2\n            echo "$VERIFY_OUT" >&2\n            exit 1\n'
    )
    fallback = (
        _verify_attempt(forge_verify, "        ", on_failure=inner_failure)
        + "        _FORGE_SIX_LENS_FALLBACK=1\n"
    )
    return (
        "# code-forge six-lens attestation with full Forge fallback"
        " (skipped for declared-class commits)\n"
        "_FORGE_SIX_LENS_FALLBACK=\n"
        'if [ -z "$_FORGE_DECLARED" ]; then\n'
        + _verify_attempt(
            six_lens_verify,
            "    ",
            output_var="SIX_LENS_OUT",
            on_failure=fallback,
        )
        + "fi\n\n"
    )


def generate_hook_content(
    forge_invocation: str,
    chain_path: Path | None,
    presubmit_entries: list[dict] | None = None,
    non_ascii_mode: str = "ai-smell",
    planning_leak_guard: bool = False,
    review_policy: str = "forge",
) -> str:
    """Generate pre-commit hook shell script content.

    Hook execution order:
      0a. .git jurisdiction check  -- non-git dirs silently skip
      0b. planning-leak guard      -- optional, blocks .planning/ and CLAUDE.md
      1.  carveout block           -- non-code commits exit 0 here
      2.  declared-class block     -- FORGE_COMMIT_CLASS=docs|config|chore|wip
                                      marks _FORGE_DECLARED
      3.  attestation              -- per review_policy: verify receipts, the
                                      six-lens credential, or six-lens with
                                      full Forge fallback; skipped for declared
                                      commits (output captured, shown on failure)
      4.  built-in staged-diff     -- non-ASCII + AI-vocab on staged diff;
                                      ALSO runs for declared commits
      5.  presubmit runner         -- user-configured linters (fail-closed);
                                      also runs for declared commits
      6.  staged mutation          -- require a result for applicable staged Python,
                                      including declared commits
      7.  declared-class exit      -- declared commits exit 0 here: no LLM
                                      review, no chain, no gate-check
      8.  LLM review               -- code-forge review for forge, or for the
                                      either fallback; skipped when six-lens passes
      9.  chain call               -- existing hook (if chaining)
     10.  gate-check               -- R1 test gate
     11.  staged identity          -- reject changes to the checked candidate

    Args:
        forge_invocation: absolute code-forge path + args
        chain_path: Path to existing hook backup, or None
        presubmit_entries: validated presubmit entry dicts from gate.yaml, or None
        non_ascii_mode: "ai-smell" (default) or "strict"
        planning_leak_guard: if True, emit planning-leak guard before carveout
        review_policy: "forge" (default), "six-lens", or "either"

    Returns:
        Shell script content as string

    Raises:
        ValueError: if review_policy is invalid or a presubmit entry has an
            unexpected 'on' value
    """
    review_policy = validate_review_policy(review_policy)
    # 0a. .git jurisdiction check -- non-git dirs silently skip
    git_check_block = (
        "# .git jurisdiction check: silently skip in non-git directories\n"
        "git rev-parse --git-dir >/dev/null 2>&1 || exit 0\n"
        "\n"
    )

    # 0b. planning-leak guard (optional)
    leak_guard_block = ""
    if planning_leak_guard:
        leak_guard_block = _build_planning_leak_guard()

    carveout_block = (
        "# non-code carve-out: skip the remaining checks for non-code commits\n"
        "NON_CODE="
        r"'\.md$|\.txt$|\.yaml$|\.yml$|\.json$|\.toml$|\.cfg$|\.ini$"
        r"|\.conf$|(^|/)\.gitignore$|(^|/)\.editorconfig$|(^|/)\.env\.example$"
        r"|(^|/)LICENSE$|(^|/)README$|(^|/)CHANGELOG$"
        r"|(^|/)Makefile$|(^|/)Dockerfile$|(^|/)\.dockerignore$'"
        "\n"
        "STAGED=$(git -c core.quotepath=false diff --cached --no-relative --name-only --no-renames --)"
        " || exit 1\n"
        'if [ -z "$STAGED" ]; then exit 0; fi\n'
        'NON_MATCH=$(printf \'%s\\n\' "$STAGED" | grep -vE "$NON_CODE") || [ "$?" -eq 1 ] || exit 1\n'
        'if [ -z "$NON_MATCH" ]; then\n'
        '    echo "code-forge: skipping verify (non-code commit)" >&2\n'
        "    exit 0\n"
        "fi\n"
        "\n"
        "_forge_staged_identity() {\n"
        '    _FORGE_HEAD=$(git rev-parse --verify --quiet HEAD) || [ "$?" -eq 1 ] || return 1\n'
        '    printf "%s\\n" "$_FORGE_HEAD"\n'
        "    git diff --cached --raw --no-abbrev --no-renames --no-relative --ita-invisible-in-index"
        " --no-ext-diff --no-textconv --no-color --ignore-submodules=none --\n"
        "}\n"
        "_forge_check_staged_identity() {\n"
        "    _FORGE_CURRENT=$(_forge_staged_identity) || return 1\n"
        '    if [ "$_FORGE_CURRENT" != "$_FORGE_SUBJECT" ]; then\n'
        '        echo "code-forge: HEAD or index changed during pre-commit; review the new staged changes and retry" >&2\n'
        "        return 1\n"
        "    fi\n"
        "}\n"
        "_FORGE_SUBJECT=$(_forge_staged_identity) || exit 1\n"
        "\n"
    )
    declared_class_block = (
        "# declared-class carve-out: a docs/config/chore/wip change inside a code\n"
        "# file cannot match the extension carve-out above, so the author declares\n"
        "# the class explicitly with FORGE_COMMIT_CLASS. One value, one commit:\n"
        "# verify, LLM review, chain, and gate-check are skipped; the staged-diff\n"
        "# text gates, presubmit linters, and eligible Python mutation still run.\n"
        "# An unrecognized value falls through to the full gate.\n"
        "_FORGE_DECLARED=\n"
        'case "${FORGE_COMMIT_CLASS:-}" in\n'
        "    docs|config|chore|wip)\n"
        "        _FORGE_DECLARED=1\n"
        '        echo "code-forge: declared $FORGE_COMMIT_CLASS commit,'
        ' skipping verify/review/chain/gate-check" >&2\n'
        "    ;;\n"
        "esac\n"
        "\n"
    )
    forge_command = forge_invocation.rsplit(" gate-check", 1)[0]
    attestation_block = _build_attestation_block(forge_command, review_policy)
    d12_block = _build_d12_precommit_block(non_ascii_mode)

    effective_entries = presubmit_entries if presubmit_entries else []
    presubmit_block = _build_presubmit_block(effective_entries)

    mutation_block = (
        "# Require the staged mutation result before any review exemption.\n"
        "_forge_check_staged_identity || exit 1\n"
        f"{forge_command} mutation-check --head INDEX || exit 1\n\n"
    )
    declared_exit_block = (
        "# Declared commits still run the staged mutation and text checks above.\n"
        "# They skip LLM review, chain, and gate-check.\n"
        'if [ -n "$_FORGE_DECLARED" ]; then _forge_check_staged_identity; exit $?; fi\n'
        "\n"
    )
    gate_block = f"{forge_invocation} || exit $?\n_forge_check_staged_identity\n"

    if review_policy == "forge":
        review_block = _build_review_block(forge_invocation)
    elif review_policy == "six-lens":
        review_block = ""
    else:
        review_block = (
            'if [ -n "$_FORGE_SIX_LENS_FALLBACK" ]; then\n'
            + _build_review_block(forge_invocation)
            + "fi\n"
        )

    if chain_path is not None:
        return (
            "#!/bin/sh\n"
            "# code-forge pre-commit gate-check"
            " (installed by code-forge install-hooks)\n"
            "# Chained existing hook: %s\n"
            % chain_path
            + git_check_block
            + leak_guard_block
            + carveout_block
            + declared_class_block
            + attestation_block
            + d12_block
            + presubmit_block
            + mutation_block
            + declared_exit_block
            + review_block
            + '"%s" "$@" || exit 1\n' % chain_path
            + gate_block
        )
    else:
        return (
            "#!/bin/sh\n"
            "# code-forge pre-commit gate-check"
            " (installed by code-forge install-hooks)\n"
            + git_check_block
            + leak_guard_block
            + carveout_block
            + declared_class_block
            + attestation_block
            + d12_block
            + presubmit_block
            + mutation_block
            + declared_exit_block
            + review_block
            + gate_block
        )


def generate_commit_msg_hook_content(
    chain_path: Path | None,
    non_ascii_mode: str = "ai-smell",
) -> str:
    """Generate commit-msg hook shell script content.

    Checks commit message for non-ASCII characters and AI vocabulary.
    Runs for ALL commits (no non-code carveout: commit messages must
    always be clean).

    The message file path is received as $1 (git commit-msg hook contract).

    Args:
        chain_path: Path to existing commit-msg backup hook, or None
        non_ascii_mode: "ai-smell" (default) or "strict"

    Returns:
        Shell script content as string
    """
    pattern = _build_non_ascii_pattern(non_ascii_mode)
    chain_call = ""
    if chain_path is not None:
        chain_call = '"%s" "$1" || exit 1\n' % chain_path

    return (
        "#!/bin/sh\n"
        "# code-forge commit-msg non-ASCII + AI-vocab check (installed by code-forge install-hooks)\n"
        '_MSG_FILE="$1"\n'
        "_NON_ASCII=$(perl -ne 'print if /%s/' \"$_MSG_FILE\" | head -5)\n"
        % pattern
        + 'if [ -n "$_NON_ASCII" ]; then\n'
        '    echo "code-forge: non-ASCII in commit message:" >&2\n'
        "    printf '%%s\\n' \"$_NON_ASCII\" >&2\n"
        "    exit 1\n"
        "fi\n"
        "_AI_VOCAB=$(grep -iE '%s' \\\n" % _AI_VOCAB_PATTERN + '    "$_MSG_FILE" | head -5)\n'
        'if [ -n "$_AI_VOCAB" ]; then\n'
        '    echo "code-forge: AI vocabulary in commit message:" >&2\n'
        "    printf '%s\\n' \"$_AI_VOCAB\" >&2\n"
        "    exit 1\n"
        "fi\n" + chain_call + "exit 0\n"
    )


class HookConfig(NamedTuple):
    """Configuration inputs for hook generation, before invocation resolution."""

    presubmit_entries: list[dict] | None
    non_ascii_mode: str
    planning_leak_guard: bool
    review_policy: str


class HookInputs(NamedTuple):
    """Public four-field installation inputs for hook generation.

    Kept as a stable tuple for existing callers. review_policy is read
    separately through collect_hook_config so this public shape stays
    compatible.
    """

    forge_invocation: str
    presubmit_entries: list[dict] | None
    non_ascii_mode: str
    planning_leak_guard: bool


def collect_hook_config(cwd: Path) -> HookConfig:
    """Read configuration before any executable resolution, as installation does."""
    presubmit_entries = None
    non_ascii_mode = "ai-smell"
    review_policy = "forge"
    try:
        gate_config = load_gate_config(cwd / ".code-forge" / "gate.yaml")
        non_ascii_mode = gate_config.get("non_ascii", "ai-smell")
        review_policy = review_policy_from_config(gate_config)
        if "presubmit" in gate_config:
            presubmit_entries = gate_config["presubmit"]
    except FileNotFoundError:
        pass

    is_forge_repo = (cwd / "src" / "code_forge" / "__init__.py").is_file()
    return HookConfig(presubmit_entries, non_ascii_mode, is_forge_repo, review_policy)


def collect_hook_inputs(cwd: Path) -> HookInputs:
    """Read configuration and then resolve the installation's invocation.

    This public four-field compatibility entry only supports the default
    forge policy. Use run_install_hooks for policy-aware installation.
    """
    config = collect_hook_config(cwd)
    if config.review_policy != "forge":
        raise ValueError(
            "collect_hook_inputs only supports the default forge review_policy; "
            "use run_install_hooks for policy-aware hook installation"
        )
    return HookInputs(
        forge_invocation=resolve_forge_path(),
        presubmit_entries=config.presubmit_entries,
        non_ascii_mode=config.non_ascii_mode,
        planning_leak_guard=config.planning_leak_guard,
    )


def ensure_claude_worktree_hook(cwd: Path) -> None:
    """Register check_worktree.sh in .claude/settings.local.json.

    Ensures that Claude Code's PreToolUse Edit|Write hook chain includes
    check_worktree.sh, which blocks direct edits in the main git worktree.
    Creates .claude/settings.local.json with the minimal required structure
    when the file does not exist. Idempotent: a second call is a no-op if
    check_worktree.sh is already registered.

    Writes atomically via a temp file so the settings file is never
    partially written.
    """
    import json
    import tempfile

    check_wt_path = str(Path.home() / ".claude" / "hooks" / "check_worktree.sh")
    settings_path = cwd / ".claude" / "settings.local.json"

    if settings_path.exists():
        try:
            with open(settings_path, encoding="utf-8") as f:
                settings = json.load(f)
        except (json.JSONDecodeError, OSError):
            settings = {}
    else:
        settings = {}

    settings.setdefault("hooks", {})
    settings["hooks"].setdefault("PreToolUse", [])

    # Find or create the Edit|Write entry
    edit_write_entry = None
    for entry in settings["hooks"]["PreToolUse"]:
        if entry.get("matcher") == "Edit|Write":
            edit_write_entry = entry
            break
    if edit_write_entry is None:
        edit_write_entry = {"matcher": "Edit|Write", "hooks": []}
        settings["hooks"]["PreToolUse"].insert(0, edit_write_entry)

    # Idempotency: skip if already registered
    if any(h.get("command") == check_wt_path for h in edit_write_entry.get("hooks", [])):
        return

    # Prepend so it runs before the review-tracker hook
    edit_write_entry["hooks"].insert(
        0,
        {
            "type": "command",
            "command": check_wt_path,
            "timeout": 10,
        },
    )

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=settings_path.parent, suffix=".json.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=4)
            f.write("\n")
        os.replace(tmp, settings_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class _HookUpgrade(NamedTuple):
    path: Path
    chain: Path | None
    move_existing: bool


def _plan_hook_upgrade(hooks_dir: Path, name: str) -> _HookUpgrade:
    """Preserve an existing generated chain, never guess from a backup alone."""
    path = hooks_dir / name
    backup = hooks_dir / f"{name}.code-forge-backup"

    def ambiguous(reason: str) -> ValueError:
        return ValueError(f"{name}: {reason}; inspect the hook and backup before reinstalling")

    if path.is_symlink() or backup.is_symlink():
        raise ambiguous("hook or backup is a symbolic link")
    if not path.exists():
        if backup.exists():
            raise ambiguous("backup exists without an installed hook")
        return _HookUpgrade(path, None, False)
    if not path.is_file():
        raise ambiguous("installed hook is not a regular file")

    # Existing custom hooks can be non-UTF-8; reading does not change their bytes.
    text = path.read_bytes().decode("utf-8", errors="replace")
    lines = text.splitlines()
    header = "\n".join(lines[:3])
    generated = (
        "code-forge gate-check" in header or "installed by code-forge install-hooks" in header
        if name == "pre-commit"
        else "code-forge commit-msg" in header
    )
    if not generated:
        if backup.exists():
            raise ambiguous("custom hook and backup both exist")
        if not os.access(path, os.X_OK):
            raise ambiguous("existing custom hook is not executable")
        return _HookUpgrade(path, backup, True)

    arg = '"$@"' if name == "pre-commit" else '"$1"'
    expected = f'"{backup}" {arg} || exit 1'
    if lines.count(expected) == 1 and backup.is_file():
        if not os.access(backup, os.X_OK):
            raise ambiguous(f"{backup.name} is not executable")
        return _HookUpgrade(path, backup, False)
    if backup.exists() or backup.name in text:
        raise ambiguous("cannot verify the existing backup chain")
    return _HookUpgrade(path, None, False)


def run_install_hooks(
    args=None,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
    stdout: Optional[IO] = None,
    stderr: Optional[IO] = None,
) -> int:
    """Main install-hooks entry point.

    Installs BOTH pre-commit and commit-msg hooks.

    Args:
        args: parsed argparse Namespace; reads args.quiet if present
        env: environment variables (os.environ if None)
        cwd: working directory (Path.cwd() if None)
        stdout: output stream (sys.stdout if None)
        stderr: error stream (sys.stderr if None)

    Returns:
        EXIT_PASS (0) on success, EXIT_FAIL (1) on any error
    """
    if env is None:
        env = os.environ
    if cwd is None:
        cwd = Path.cwd()
    if stdout is None:
        stdout = sys.stdout
    if stderr is None:
        stderr = sys.stderr

    quiet = getattr(args, "quiet", False)

    def info(msg):
        if not quiet:
            print(msg, file=stderr)

    try:
        # Step a: check core.hooksPath override
        hooks_path_override = check_hooks_path_override(cwd)
        if hooks_path_override is not None:
            print(
                "code-forge: error: core.hooksPath is set to '%s'. "
                "code-forge install-hooks cannot install to a custom hooks path. "
                "See the README for the staged verification and mutation commands "
                "to add to your pre-commit hook." % hooks_path_override,
                file=stderr,
            )
            return EXIT_FAIL

        # Step b: resolve hooks directory
        hooks_dir = resolve_hooks_dir(cwd)

        # Step c: check for .pre-commit-config.yaml
        pre_commit_config = cwd / ".pre-commit-config.yaml"
        if pre_commit_config.exists():
            info(
                "code-forge: warning: pre-commit framework detected. "
                "code-forge hook will chain after existing hooks."
            )

        # Step d: resolve code-forge path, gate.yaml presubmit/non_ascii/review
        # policy config, and forge-repo detection
        try:
            config = collect_hook_config(cwd)
            forge_invocation = resolve_forge_path()
        except ValueError as e:
            # Malformed gate config: fail-closed. Silently proceeding would
            # generate a hook that omits configured linters or policy.
            if isinstance(e, InvalidReviewPolicy):
                print(
                    "code-forge: error: gate.yaml review_policy invalid: %s" % e,
                    file=stderr,
                )
            elif isinstance(e, InvalidMutationTestConfig):
                print(
                    "code-forge: error: gate.yaml mutation test config invalid: %s" % e,
                    file=stderr,
                )
            elif isinstance(e, InvalidTestConfig):
                print(
                    "code-forge: error: gate.yaml test config invalid: %s" % e,
                    file=stderr,
                )
            elif isinstance(e, InvalidPresubmitConfig):
                print(
                    "code-forge: error: gate.yaml presubmit config invalid: %s" % e,
                    file=stderr,
                )
            else:
                print(
                    "code-forge: error: gate.yaml config invalid: %s" % e,
                    file=stderr,
                )
            return EXIT_FAIL
        non_ascii_mode = config.non_ascii_mode
        if config.review_policy != "forge":
            if not quiet:
                print(
                    "code-forge: installing review_policy=%s from %s"
                    % (config.review_policy, cwd / ".code-forge" / "gate.yaml"),
                    file=stderr,
                )

        # Plan both upgrades before writing either hook. An ambiguous
        # commit-msg chain must not leave pre-commit partially upgraded.
        pre_commit = _plan_hook_upgrade(hooks_dir, "pre-commit")
        commit_msg = _plan_hook_upgrade(hooks_dir, "commit-msg")
        hook_content = generate_hook_content(
            forge_invocation,
            pre_commit.chain,
            presubmit_entries=config.presubmit_entries,
            non_ascii_mode=non_ascii_mode,
            planning_leak_guard=config.planning_leak_guard,
            review_policy=config.review_policy,
        )
        commit_msg_content = generate_commit_msg_hook_content(
            commit_msg.chain, non_ascii_mode=non_ascii_mode
        )

        hooks_dir.mkdir(parents=True, exist_ok=True)
        for plan, content in ((pre_commit, hook_content), (commit_msg, commit_msg_content)):
            if plan.move_existing:
                assert plan.chain is not None
                shutil.move(str(plan.path), str(plan.chain))
                info("code-forge: existing %s hook backed up to %s" % (plan.path.name, plan.chain))
            elif plan.path.exists():
                info(
                    "code-forge: re-installing %s hook (existing is code-forge-generated)"
                    % plan.path.name
                )
            plan.path.write_text(content, encoding="utf-8")
            plan.path.chmod(0o755)  # noqa: S103 -- Git hooks must be executable by their users.
            info("code-forge: %s hook installed at %s" % (plan.path.name, plan.path))
        if config.review_policy == "forge":
            info(
                "code-forge: code commits now require a passing review. "
                "Run 'code-forge review' on staged changes before your "
                "first commit."
            )
        elif config.review_policy == "six-lens":
            info(
                "code-forge: code commits now require a passing six-lens credential. "
                "Run 'code-forge verify --six-lens --head INDEX' on staged changes "
                "before your first commit."
            )
        else:
            info(
                "code-forge: code commits now require a passing six-lens credential "
                "or a full Forge review. Run 'code-forge verify --six-lens --head INDEX' "
                "or 'code-forge review' on staged changes before your first commit."
            )

        # Register check_worktree.sh in .claude/settings.local.json so Claude
        # Code's Edit|Write PreToolUse hook chain blocks direct main-tree edits.
        # Non-fatal: a missing ~/.claude/hooks/check_worktree.sh just means the
        # hook is not installed in the local Claude config yet -- don't abort.
        try:
            ensure_claude_worktree_hook(cwd)
            info("code-forge: check_worktree.sh registered in .claude/settings.local.json")
        except Exception as wt_err:  # noqa: BLE001 -- CLI boundary reports installation failures without a traceback.
            print(
                "code-forge: warning: could not register check_worktree.sh "
                "in .claude/settings.local.json: %s" % wt_err,
                file=stderr,
            )

        return EXIT_PASS

    except Exception as e:  # noqa: BLE001 -- CLI boundary reports installation failures without a traceback.
        print(
            "code-forge: error: install-hooks failed: %s" % e,
            file=stderr,
        )
        return EXIT_FAIL
