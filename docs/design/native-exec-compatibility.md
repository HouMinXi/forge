# Native mutmut compatibility

This is an opt-in cooperative path for a declared, waited Python subprocess.
Without the declaration, Forge keeps the ordinary launcher and configuration.
A present malformed or unsupported declaration is a refusal, not a fallback.

| Entry / condition | Contract |
| --- | --- |
| Legacy direct | Capture before baseline and native work; bind to the actual project and private evidence roots. |
| Legacy detached | Capture at launch; forward the original text or explicit absence to the worker without reading the later environment. |
| Registered adapter | Keep the existing sandbox namespace, configuration writer and process owner. No unfiltered host environment or host project path in the sandbox descriptor. |
| Accepted native settings | Exact mutmut 3.8.0 or 3.10.0, with measured native sources. The 3.10.0 course is tested on Linux with Python 3.14 and pytest 9.2.0. Require effective fork, no dependency tracking, depth settings -1 and no pre-generation line coverage. Reject explicitly unsupported requested/effective values. |
| Configuration selection | Existing mutmut precedence: a pyproject mutmut table takes priority; otherwise setup.cfg. Keep selected disk bytes separate from the exact in-memory effective snapshot; do not edit the configuration writer. |
| Ordinary baseline | Run ordinary pytest; child receipt binds the original source and native fields are absent or null as specified. A green exit alone is insufficient. |
| Native result | Bind generated source, metadata and line spans to the actual submitted key; credit only a validated, waited child and exact test node. A missing/invalid receipt, stale config, setup or I/O error, or incomplete teardown is not KILLED. |
| Runtime limits and cleanup | Existing route limits and process owners remain authoritative. The qualification grant supplies exact runtime identity, limits, evidence location and cleanup responsibility; unsupported route state is not success. |

The declared sandbox path uses the existing private, empty `/tmp` as the
waited child's working directory. The child verifies that working directory
against the request. Source paths are still anchored in the admitted project
at `/workspace`, not relative to the child's working directory. The pytest
owner refuses a nonempty outside directory before registering the request.

The declaration accepts a single non-keyword ASCII module identifier of up to
64 characters, with no leading double underscore (except the target-script
mode below). This is the child's import
alias, not the engine key. The reported alias must match the declaration;
the scheduled key and function identity still come from the sealed generation.

This first slice does not include arbitrary subprocesses, forkserver, pytest
xdist, dependency-edge forwarding, or enabled pre-generation coverage. A
cooperative declaration is not hostile attestation; undeclared hard-coded child
launches are not guaranteed detectable. Diagnostics do not confer deployment,
merge permission or formal qualification.

For an explicitly admitted registered run, the pinned pytest boundary maps only
the declared test node selectors to their existing read-only input mount. The
ordinary mutmut config writers are unchanged; the selected and effective config
snapshots retain the writer's exact test-selection field. The boundary accepts
the exact writer-produced joined selector or individual declared selectors from
the native runner, retains the recorder and unrelated arguments, and supplies
the root for that mount. This does not apply to legacy or ordinary registered
runs or change the native scheduler arguments.

The registered scheduled pytest invocation uses its per-call bytecode cache
prefix from before collection through session finish. The completion record
must match the issued prefix, and the interpreter's previous prefix is restored
after pytest returns or raises. The bound pytest assertion, not a particular
integer return value, determines whether a failed mutant earns credit.

The 3.10.0 course uses its own release revision, source hashes and closed
32-field Config snapshot. It requires the relative `mutants` directory and
empty `disable_mutation_types`, `preload_modules`,
`pytest_add_cli_args_clean_run` and `pytest_add_cli_args_stats_run`. It checks
the actual trampoline depth as well as the inherited environment. It does not
admit Windows spawn or xdist; the existing Linux fork owner, selected/effective
config join and evidence/cleanup checks still apply.

The separate CI job retains the frozen 3.8.0 contract and checks the 3.10.0
contract in a different virtual environment. To reproduce the 3.10.0 contract:

    python -m pip install -e '.[dev]' -c scripts/ci-native-contract-constraints.txt
    python -m pytest tests/contracts/mutation_native_310.py

For real Linux registration acceptance, use that virtual environment outside
`/tmp`, with Bubblewrap and an **already delegated**, writable cgroup-v2 root.
Set `FORGE_NATIVE_TEST_CGROUP_ROOT` to that root and run:

    python -m pytest tests/contracts/mutation_native_310_registered.py

The latter exercises the actual adapter, bwrap, baseline, stats, mutant and
receipt/cleanup chain, including an unconsumed-child rejection. It is explicit
because the ordinary CI runner is not assumed to delegate a cgroup to pytest.
The contract tests are not a deployment or qualification grant.

### File-backed child entry

The owner may give `child_command(..., script=...)` the absolute sandbox
path of that node's declared pytest source file. The path and its SHA-256
must match that node's declaration. The bootstrap runs the admitted bytes
as the child `__main__` module with script argv and an unchanged working
directory. Engine identity still comes from the generated target imported
by that script, not from `__main__`. This does not support arbitrary scripts,
`python -m`, or arbitrary application launchers.

A target with import alias `__main__` instead names the declared target source
as the script. This narrow route admits one undecorated function followed by
a final `if __name__ == "__main__"` guard. The baseline executes the declared
original as `__main__`; native executes the sealed generated bytes in that
same module, preserving the admitted file argv while binding runtime bodies
to the generated code positions and the engine's original key.

### Two sequential children

Set the optional top-level declaration field `"sequential_children": 2`.
Without it, the single-child wire behavior is unchanged. In each target
invocation, call `child_command` with the declared request label, start the
returned argv, wait for that exact process, then pass it to `complete_child`.
Repeat once only after completion. The second child has its own reserved
producer, request, receipt and wait, bound to the same pytest node and mode.
Each pair must observe the same result and canonical hit; the parent forwards
that hit once, after both waits. The host reopens both sets of records and
reconstructs the ordered pytest event stream before accepting the outcome.
This is not concurrent or nested execution.

### Two concurrent children

Set `"concurrent_children": 2` instead of `"sequential_children": 2`. The
owner uses the same declared request label for both children but issues a
separate `child_command` for each before consuming either wait, and supplies
`complete_child` with the exact respective waited `Popen` objects in issue
order. The mode allows two outstanding requests; the host verifies the
registration and consumption order, not whether the processes overlapped.
The caller may run both processes at once, and they may exit in either order.

Each child has its own producer, descriptor and receipt. The parent checks
that both receipts agree on value, outcome, and hits before committing the
pair. The baseline checks the same agreement. The native parent publishes
the consumption artifact and wait event before forwarding the hit, and only
marks the pair complete after the recorder returns. A write failure prevents
forwarding. A recorder exception invalidates the whole native invocation,
even if the test catches it or the recorder already changed in-memory stats.
In both cases, partial evidence may remain, but it cannot qualify the run.
Missing, swapped, replayed, or inconsistent receipts cannot give credit.
The single-child and sequential modes keep their ordering constraints.

This opt-in admits two cooperating children for the same node and target
only. It does not admit nested children, arbitrary/independent pytest
workers, or additional targets. It does not change resource limits outside
the pair's active-child allowance.

### Generated source size is separate from event size

The sealed source for the admitted native target may use the fixed 1 MiB
generated-file budget. The exact bytes stay digest-bound at capture, script
dispatch, registered return, and departure verification. This does not change
the 16 KiB event and ordinary receipt limits or the aggregate evidence budget.
The current contract still binds one selected function and one scheduled
mutation key; it does not admit a multi-function generated module simply
because the module fits a byte budget.
