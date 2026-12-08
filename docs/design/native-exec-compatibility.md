# Native mutmut compatibility

This is an opt-in cooperative path for a declared, waited Python subprocess.
Without the declaration, Forge keeps the ordinary launcher and configuration.
A present malformed or unsupported declaration is a refusal, not a fallback.

| Entry / condition | Contract |
| --- | --- |
| Legacy direct | Capture before baseline and native work; bind to the actual project and private evidence roots. |
| Legacy detached | Capture at launch; forward the original text or explicit absence to the worker without reading the later environment. |
| Registered adapter | Keep the existing sandbox namespace, configuration writer and process owner. No unfiltered host environment or host project path in the sandbox descriptor. |
| Accepted native settings | Pinned mutmut 3.8.0 with measured native sources and Python 3.12. Require effective fork, no dependency tracking, depth settings -1 and no pre-generation line coverage. Reject explicitly unsupported requested/effective values. |
| Configuration selection | Existing mutmut precedence: a pyproject mutmut table takes priority; otherwise setup.cfg. Keep selected disk bytes separate from the exact in-memory effective snapshot; do not edit the configuration writer. |
| Ordinary baseline | Run ordinary pytest; child receipt binds the original source and native fields are absent or null as specified. A green exit alone is insufficient. |
| Native result | Bind generated source, metadata and line spans to the actual submitted key; credit only a validated, waited child and exact test node. A missing/invalid receipt, stale config, setup or I/O error, or incomplete teardown is not KILLED. |
| Runtime limits and cleanup | Existing route limits and process owners remain authoritative. The qualification grant supplies exact runtime identity, limits, evidence location and cleanup responsibility; unsupported route state is not success. |

The declared sandbox path uses the existing private, empty `/tmp` as the
waited child's working directory. The child verifies that working directory
against the request. Source paths are still anchored in the admitted project
at `/workspace`, not relative to the child's working directory. The pytest
owner refuses a nonempty outside directory before registering the request.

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

The native compatibility contract has a separate CI job pinned to mutmut
3.8.0 so the ordinary Linux suite can retain its own dependency selection.
In a fresh virtual environment, run:

    python -m pip install -e '.[dev]' 'pytest==9.2.0' -c scripts/ci-native-contract-constraints.txt
    python -m pytest tests/contracts/mutation_native_compat.py

This job does not run opt-in route diagnostics or grant qualification.
