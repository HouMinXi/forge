# Internal falsification observation seam

`RealFalsifier(observer=...)` is an in-process, default-off seam for a trusted
caller. It receives detached metadata after the existing falsifier decides:
finding fingerprint, file, line range and returned disposition. There is no
CLI, configuration, model or receipt input that can enable it. It does not
include prompts, replies, reasons or excerpts.

The result is the falsifier's own disposition, not the machine's eventual
finding disposition or gate verdict. Subsequent source-excerpt binding may
still downgrade a finding. Do not treat the metadata as evidence about source
identity, likelihood, relevance, or final release eligibility. A caller
supplies and separately validates any source- and call-bound observation.

A callable's return value is ignored; an ordinary exception does not change the
decided result. Failed or interrupted falsifications do not yield a completed
event. A trusted caller must keep its callback fast, safe for concurrent calls,
and any retained output private. This is not an isolation boundary for
untrusted Python code and does not intercept process cancellation.

The observer contract tests run in the standard service-free Linux CI suite.
To run them on their own from the repository root:

    python -m pytest -q tests/test_falsification_observer.py
