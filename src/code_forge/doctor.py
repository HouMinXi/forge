"""Self-check command for forge workspace health.

Aggregates existing public functions (no new diagnostic engine).
Exit 0 = all green, 1 = any FAIL (mandatory checks also fail on
SKIP; optional rows like the tool audit report SKIP without
failing the exit code).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

import yaml

from code_forge.workspace import resolve_workspace

# -- Registry map ---------------------------------------------------------


@dataclass(frozen=True)
class RegistryEntry:
    name: str
    paths: list[str]
    key: str
    xml: bool = False


REGISTRY_MAP = [
    RegistryEntry(
        name="Claude Code",
        paths=["~/.claude.json", "~/.claude/settings.json"],
        key="mcpServers",
    ),
    RegistryEntry(
        name="Cursor",
        paths=["~/.cursor/mcp.json"],
        key="mcpServers",
    ),
    RegistryEntry(
        name="VS Code",
        paths=[
            "~/.vscode/settings.json",
            "~/.config/Code/User/settings.json",
        ],
        key="servers",
    ),
    RegistryEntry(
        name="Windsurf",
        paths=["~/.codeium/windsurf/mcp_config.json"],
        key="mcpServers",
    ),
    RegistryEntry(
        name="JetBrains",
        paths=["~/.config/JetBrains/*/llm.mcpServers.xml"],
        key="",
        xml=True,
    ),
    RegistryEntry(
        name="JetBrains JSON",
        paths=["~/.config/JetBrains/*/mcp.json"],
        key="mcpServers",
    ),
]


# -- Individual checks -----------------------------------------------------


def _check_workspace(
    cwd: Path,
    env: Mapping[str, str],
) -> tuple[bool, str, Optional[Path]]:
    try:
        ws = resolve_workspace(cwd, env)
        return (True, str(ws), ws)
    except Exception as exc:  # noqa: BLE001  workspace resolution reports any failure instead of crashing doctor
        return (False, str(exc), None)


def _check_gate_yaml(
    workspace: Path,
) -> tuple[bool, str, Optional[dict]]:
    gate_path = workspace / ".code-forge" / "gate.yaml"
    try:
        with open(gate_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        return (False, "not found: %s" % gate_path, None)
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        return (False, "gate.yaml: %s" % exc, None)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return (
            False,
            "gate.yaml must be a mapping, got %s" % type(data).__name__,
            None,
        )
    return (True, str(gate_path), data)


def _check_trust(
    gate_yaml_path: Path,
    gate_data: dict,
) -> tuple[bool, str]:
    from code_forge.trust import trust_status

    status = trust_status(gate_yaml_path, gate_data)
    if status.trusted:
        return (True, "granted")
    return (False, "not granted (run: code-forge trust)")


def _check_backends(
    workspace: Path,
    gate_data: dict,
    env: Mapping[str, str],
    live: bool = False,
) -> tuple[list[tuple[bool, str]], list | None]:
    """Return diagnostic lines AND merged BackendConfig list.

    Returns configs=None on config-validation error (backends exist but
    are invalid), distinct from configs=[] (no backends at all).
    """
    from code_forge.backend import (
        load_backend_configs,
        probe_backend,
        probe_backend_live,
    )
    from code_forge.errors import CliError
    from code_forge.user_config import load_user_backends, merge_backends

    try:
        project_raw = gate_data.get("backends") or {}
        user_raw = load_user_backends()
        merged_raw = merge_backends(project_raw, user_raw)
        configs = load_backend_configs({"backends": merged_raw})
    except CliError as exc:
        return ([(False, "backend config error: %s" % exc)], None)
    except Exception as exc:  # noqa: BLE001  non-CliError means no backends; CliError is handled above
        return ([(False, "backend config error: %s" % exc)], [])

    if not configs:
        return ([(False, "no backends configured")], [])

    diag: list[tuple[bool, str]] = []
    for cfg in configs:
        provenance = "(project)" if cfg.name in project_raw else "(user)"
        # Informational: note the shadow, then probe the project version
        if cfg.name in project_raw and cfg.name in user_raw:
            diag.append((True, "%s (user) SHADOWED by project" % cfg.name))
        try:
            result = probe_backend(cfg, env=env)
            if result.ok:
                diag.append((True, "%s %s" % (cfg.name, provenance)))
            else:
                diag.append(
                    (False, "%s %s: %s" % (cfg.name, provenance, result.error or "probe failed"))
                )
        except Exception as exc:  # noqa: BLE001  a probe failure is a failed check, not a doctor crash
            diag.append((False, "%s %s: %s" % (cfg.name, provenance, exc)))

        if not live:
            continue
        # Direct call, never probe_backend: its 5-minute success cache
        # would suppress the network call the live probe exists to
        # make, and doctor would report a cached guess as liveness.
        if cfg.type != "api":
            diag.append(
                (
                    True,
                    "%s %s live: skipped (cli backends are trusted as "
                    "configured; no live probe applies)" % (cfg.name, provenance),
                )
            )
            continue
        try:
            live_result = probe_backend_live(cfg)
            if live_result.ok:
                diag.append((True, "%s %s live: ok" % (cfg.name, provenance)))
            else:
                diag.append(
                    (
                        False,
                        "%s %s live: %s -- %s; %s"
                        % (
                            cfg.name,
                            provenance,
                            live_result.error_class,
                            live_result.detail,
                            live_result.suggestion,
                        ),
                    )
                )
        except Exception as exc:  # noqa: BLE001  a live probe failure is a failed check, not a doctor crash
            diag.append(
                (
                    False,
                    "%s %s live: %s" % (cfg.name, provenance, exc),
                )
            )
    return (diag, configs)


def _check_outlet(
    workspace: Path,
    gate_data: dict,
    env: Mapping[str, str],
    configs: list,
) -> tuple[bool, str]:
    from code_forge.outlet_resolver import resolve_outlet

    gate_yaml_path = workspace / ".code-forge" / "gate.yaml"
    try:
        outlet = resolve_outlet(
            env,
            gate_yaml_path,
            cli_value=None,
            configs=configs,
            has_explicit_backend=False,
            reachability_fn=None,
        )
    except Exception as exc:  # noqa: BLE001  outlet resolution failure is reported as a failed check
        return (False, str(exc))
    return (True, outlet)


def _check_handshake() -> tuple[bool, str]:
    async def _async():
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        binary = shutil.which("code-forge-mcp")
        cmd = binary or sys.executable
        args = [] if binary else ["-m", "code_forge.mcp_server"]
        # The SDK filters inherited Python settings. Preserve only the active
        # bytecode policy, before an installed console script imports Forge.
        child_env = {"PYTHONDONTWRITEBYTECODE": "1"} if sys.dont_write_bytecode else None
        params = StdioServerParameters(command=cmd, args=args, env=child_env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                result = await asyncio.wait_for(session.initialize(), 15)
                info = getattr(result, "server_info", getattr(result, "serverInfo", None))
                name = info.name if info else "unknown"
                return (True, name)

    coro = _async()
    try:
        return asyncio.run(coro)
    except ImportError:
        return (False, "mcp not installed -- pip install code-forge[mcp]")
    except asyncio.TimeoutError:
        return (False, "handshake timed out after 15s")
    except Exception as exc:  # noqa: BLE001  handshake failures other than import and timeout are reported
        return (False, str(exc))
    finally:
        # asyncio.run may raise before it ever awaits the coroutine
        # (mocked in tests, or event-loop setup fails). Close it so it
        # does not surface later as "coroutine was never awaited".
        coro.close()


def _check_registries(home: Path) -> list[tuple[str, str]]:
    import glob
    import json

    results: list[tuple[str, str]] = []
    for entry in REGISTRY_MAP:
        found = False
        for pattern in entry.paths:
            expanded = os.path.expanduser(pattern)
            for fpath in glob.glob(expanded):
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        content = f.read()
                except (OSError, UnicodeDecodeError):
                    continue
                if entry.xml:
                    if "forge" in content or "code-forge" in content:
                        found = True
                        break
                else:
                    try:
                        data = json.loads(content)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    servers = data.get(entry.key, {})
                    if isinstance(servers, dict):
                        for sname, cfg in servers.items():
                            if "forge" in sname.lower():
                                found = True
                                break
                            cmd = ""
                            if isinstance(cfg, dict):
                                cmd = str(cfg.get("command", ""))
                            if "code-forge" in cmd or "forge" in cmd:
                                found = True
                                break
                if found:
                    break
            if found:
                break
        results.append((entry.name, "PRESENT" if found else "ABSENT"))
    return results


# -- Installed hook drift --------------------------------------------------


# Header markers the installer itself uses to recognize its own hooks.
_HOOK_MARKERS = {
    "pre-commit": (
        "code-forge gate-check",
        "installed by code-forge install-hooks",
    ),
    "commit-msg": ("code-forge commit-msg",),
}


def _flat(exc: Exception) -> str:
    """One-line form of an exception message.

    Diagnostic rows are a fixed-width table; a multi-line message (gate.yaml
    validation errors embed a YAML snippet) would shred it.
    """
    return " ".join(str(exc).split())


def _check_hook_drift(
    workspace: Path,
) -> list[tuple[Optional[bool], str]]:
    """Compare installed git hooks against what install-hooks writes now.

    A hook installed before a generator change keeps enforcing the old
    rules, and until now nothing said so: the repo looks gated while
    running last month's gate.

    Returns (ok, message) tuples where ok=None means SKIP.
    """
    from code_forge.install_hooks import (
        _collect_hook_config,
        _interpreter_invocation,
        _invocation_detail,
        _plan_hook_upgrade,
        _resolve_forge_invocation,
        generate_commit_msg_hook_content,
        generate_hook_content,
        resolve_hooks_dir,
    )

    def expected_for(invocation, config, chain):
        return generate_hook_content(
            invocation,
            chain,
            presubmit_entries=config.presubmit_entries,
            non_ascii_mode=config.non_ascii_mode,
            planning_leak_guard=config.planning_leak_guard,
            review_policy=config.review_policy,
        )

    try:
        hooks_dir = resolve_hooks_dir(workspace)
    except RuntimeError:
        # Not a git repo: git hooks are not a concept here, so say nothing
        # rather than report a row the user cannot act on.
        return []

    inputs = None
    results: list[tuple[Optional[bool], str]] = []
    for name, markers in _HOOK_MARKERS.items():
        path = hooks_dir / name
        try:
            installed = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            results.append((None, "%s: not installed" % name))
            continue
        except (OSError, UnicodeDecodeError) as exc:
            results.append((False, "%s: %s" % (name, _flat(exc))))
            continue

        header = "".join(installed.splitlines(keepends=True)[:3])
        if not any(m in header for m in markers):
            results.append((None, "%s: not code-forge generated" % name))
            continue

        # Reuse installer's read-only preflight; matching the generated
        # text alone does not establish that its backup chain is intact.
        try:
            chain = _plan_hook_upgrade(hooks_dir, name).chain
        except ValueError as exc:
            results.append((False, _flat(exc)))
            continue
        except OSError as exc:
            results.append((False, "%s: %s" % (name, _flat(exc))))
            continue

        # A canonical wrapper can still be disabled by its filesystem mode.
        # Keep this out of installer preflight so reinstall can restore it.
        if not os.access(path, os.X_OK):
            results.append(
                (False, f"{name}: installed Forge hook is not executable; run code-forge install-hooks")
            )
            continue

        # Deferred until a forge hook is actually present: a repo whose
        # gate.yaml cannot produce a hook has nothing to compare against.
        if inputs is None:
            try:
                inputs = _collect_hook_config(workspace)
            except Exception as exc:  # noqa: BLE001  hook input collection failure fails the drift check
                # A forge hook is installed and we cannot tell whether it
                # is current. Fail rather than imply it was checked.
                return results + [(False, "cannot regenerate: %s" % _flat(exc))]

        if name == "pre-commit":
            try:
                resolution = _resolve_forge_invocation()
            except Exception as exc:  # noqa: BLE001  invocation uncertainty must fail closed
                results.append(
                    (False, "pre-commit: cannot verify invocation: %s" % _invocation_detail(str(exc)))
                )
                continue
            if resolution.invocation is None or resolution.status not in (
                "primary_ok",
                "fallback_no_primary",
            ):
                detail = resolution.detail
                if resolution.invocation is None:
                    detail += "; no usable fallback invocation"
                results.append(
                    (False, "pre-commit: cannot verify invocation: %s" % _invocation_detail(detail))
                )
                continue

            expected = expected_for(resolution.invocation, inputs, chain)
            # A different currently supported invocation is not proven
            # equivalent. Use it only to classify a non-PASS precisely.
            # Never parse or execute commands supplied by installed text.
            if installed != expected and resolution.status == "primary_ok":
                try:
                    alternate = _interpreter_invocation()
                except Exception as exc:  # noqa: BLE001  identity uncertainty must fail closed
                    results.append(
                        (
                            False,
                            "pre-commit: cannot verify invocation: %s" % _invocation_detail(str(exc)),
                        )
                    )
                    continue
                if alternate is not None and installed == expected_for(alternate, inputs, chain):
                    results.append(
                        (
                            False,
                            "pre-commit: installed invocation differs from current "
                            "executable selection; equivalence is unverified",
                        )
                    )
                    continue

        else:
            expected = generate_commit_msg_hook_content(chain, non_ascii_mode=inputs.non_ascii_mode)

        if installed == expected:
            results.append((True, "%s: current" % name))
        else:
            results.append(
                (
                    False,
                    "%s: differs from generated -- run code-forge install-hooks" % name,
                )
            )
    return results


# -- Tool audit -----------------------------------------------------------


def _audit_python_deps(
    extras: tuple[str, ...] = ("dev", "mcp", "semgrep"),
) -> list[tuple[bool | None, str]]:
    """Check installed versions against the extras forge declares.

    A stale or downgraded dependency (mutmut 2.x where 3.x is required)
    breaks a review with an error that points at the review, not at the
    environment. The requirement list comes from the installed
    distribution's own metadata, so it cannot drift from pyproject.
    """
    import importlib.metadata as md

    # Forge shells out to these rather than importing them, so a copy on
    # PATH does the job even when it is not installed in this environment.
    # Everything else has to be importable here or it is simply missing.
    shelled_out = {"semgrep", "ruff", "mutmut"}

    try:
        from packaging.markers import (
            InvalidMarker,
            UndefinedEnvironmentName,
        )
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:
        return [(None, "packaging not installed")]

    try:
        declared = md.requires("code-review-forge") or []
    except md.PackageNotFoundError:
        return [(None, "code-review-forge not installed")]

    results: list[tuple[bool | None, str]] = []
    for spec in declared:
        try:
            req = Requirement(spec)
            marker = req.marker
            if marker is None:
                continue
            if not any(marker.evaluate({"extra": e}) for e in extras):
                continue
            try:
                found = md.version(req.name)
            except md.PackageNotFoundError:
                if req.name in shelled_out and shutil.which(req.name) is not None:
                    results.append((None, f"{req.name}: on PATH, version unchecked"))
                else:
                    want = req.specifier or "any"
                    results.append((False, f"{req.name}: not installed (want {want})"))
                continue
            if req.specifier and found not in req.specifier:
                results.append((False, f"{req.name}: {found} installed, want {req.specifier}"))
            else:
                results.append((True, f"{req.name}: {found}"))
        except (InvalidRequirement, InvalidMarker, UndefinedEnvironmentName) as exc:
            # Metadata comes from whatever is installed, so a malformed
            # requirement string is possible. A diagnostic that crashes
            # tells the user less than one naming the spec it cannot read.
            results.append((False, f"{spec}: audit error: {exc}"))
    return results or [(None, "no extra requirements")]


def _audit_tools(
    workspace: Path,
) -> list[tuple[Optional[bool], str]]:
    """Verify every registry tool resolves and runs.

    Returns a list of (ok, message) tuples where ok=None means SKIP.
    Called by run_doctor after workspace resolution succeeds.
    """
    from code_forge.registry import load_registry
    from code_forge.runner import capture_tool_version

    tools_yaml = workspace / ".code-forge" / "tools.yaml"
    if not tools_yaml.exists():
        return [(None, "no tools.yaml")]

    try:
        registry = load_registry(str(tools_yaml))
    except (OSError, ValueError) as exc:
        return [(False, "tools.yaml error: %s" % exc)]

    if not registry:
        return [(None, "no tools configured")]

    try:
        original_cwd = os.getcwd()
        os.chdir(workspace)
    except OSError as exc:
        return [(False, "audit error: CWD failure: %s" % exc)]

    results: list[tuple[Optional[bool], str]] = []
    try:
        for tc in registry.values():
            try:
                if tc.working_dir == "cargo_root":
                    results.append((None, "%s: cargo_root" % tc.name))
                    continue
                version = capture_tool_version(tc.command, tc.args)
                if version == "not_installed":
                    results.append((False, "%s: not_installed" % tc.name))
                else:
                    results.append((True, "%s: %s" % (tc.name, version)))
            except Exception as exc:  # noqa: BLE001  a tool audit error is reported per tool
                results.append((False, "%s: audit error: %s" % (tc.name, exc)))
    finally:
        try:
            os.chdir(original_cwd)
        except OSError:
            pass

    return results


# -- Orchestrator ----------------------------------------------------------


def run_doctor(
    cwd: Path,
    env: Mapping[str, str],
    live: bool = False,
) -> int:
    """Run all checks and print diagnostic output. Returns 0 or 1."""
    has_fail = False

    ok_ws, msg_ws, workspace = _check_workspace(cwd, env)
    _line("workspace", msg_ws, ok_ws)
    if not ok_ws:
        has_fail = True
        for label in ("gate.yaml", "trust", "backend", "outlet", "tool-audit", "hooks"):
            _line(label, "", None)
    else:
        ok_gy, msg_gy, gate_data = _check_gate_yaml(workspace)
        _line("gate.yaml", msg_gy, ok_gy)
        if not ok_gy:
            has_fail = True
            for label in ("trust", "backend", "outlet"):
                _line(label, "", None)
        else:
            gate_path = workspace / ".code-forge" / "gate.yaml"
            ok_t, msg_t = _check_trust(gate_path, gate_data)
            _line("trust", msg_t, ok_t)
            if not ok_t:
                has_fail = True

            diag_lines, configs = _check_backends(workspace, gate_data, env, live=live)
            for ok_b, msg_b in diag_lines:
                _line("backend", msg_b, ok_b)
                if not ok_b:
                    has_fail = True

            has_explicit_outlet = "outlet" in gate_data
            if configs is not None and (configs or has_explicit_outlet):
                ok_o, msg_o = _check_outlet(workspace, gate_data, env, configs)
                _line("outlet", msg_o, ok_o)
                if not ok_o:
                    has_fail = True
            else:
                _line("outlet", "", None)
                has_fail = True

    # Tool audit: verify registry tools resolve
    if workspace is not None:
        for ok, msg in _audit_tools(workspace):
            _line("tool-audit", msg, ok)
            if ok is False:
                has_fail = True

        for ok, msg in _check_hook_drift(workspace):
            _line("hooks", msg, ok)
            if ok is False:
                has_fail = True

    # Dependency audit is host state, not workspace state: a stale
    # install breaks review the same way in every workspace.
    for ok, msg in _audit_python_deps():
        _line("python-deps", msg, ok)
        if ok is False:
            has_fail = True

    # Always run (never short-circuited)
    ok_h, msg_h = _check_handshake()
    _line("self-check", msg_h, ok_h)
    if not ok_h:
        has_fail = True

    # User-level config is host state, not workspace state: report it
    # every run, outside the workspace-gated block above.
    from code_forge.user_config import user_config_dir, user_config_path

    user_cfg = user_config_path()
    if user_cfg is not None:
        print("  user config: %s" % user_cfg)
    else:
        print(
            "  user config: none at %s -- shared backends can be set "
            "there once; a project gate.yaml backend wins by name" % (user_config_dir() / "config.yaml")
        )

    reg_results = _check_registries(Path(os.path.expanduser("~")))
    print("  registries:")
    for name, status in reg_results:
        print("    %-15s%s" % (name + ":", status))

    print("  ---")
    print("  If a tool is still missing, run /mcp list in your agent.")

    return 1 if has_fail else 0


def _line(label: str, msg: str, ok: Optional[bool]) -> None:
    """Print one diagnostic line.  ok=None means SKIP."""
    if ok is None:
        tag = "SKIP"
    elif ok:
        tag = "PASS"
    else:
        tag = "FAIL"
    print("  %-13s  %-40s %s" % (label + ":", msg, tag))
