#!/usr/bin/env bash
set -euo pipefail
unset PYTHONOPTIMIZE
py="${PYTHON:-python}"
export FORGE574_PREFLIGHT_OUT="${1:?Provide a new output directory}"
# Import only tracked source exported from the recorded commit, never $PWD/src.
pin=11e181cc2c71e9bf2599b1c9fa26a3b270f5a6c1
if ! resolved=$(git --no-lazy-fetch rev-parse --verify "$pin^{commit}" 2>/dev/null) || [[ "$resolved" != "$pin" ]]; then
    printf 'pinned Forge source unavailable: %s\n' "$pin" >&2
    exit 2
fi
source_dir=$(mktemp -d)
trap 'rm -rf -- "$source_dir"' EXIT
git --no-lazy-fetch archive "$resolved" src | tar -xf - -C "$source_dir"
export FORGE574_SOURCE_DIR="$source_dir/src" FORGE574_SOURCE_REVISION="$resolved"
export PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1
export PYTHONPATH="$FORGE574_SOURCE_DIR${PYTHONPATH:+:$PYTHONPATH}"
"$py" - <<'PY'
import hashlib
import json
from pathlib import Path
from os import environ

root = Path(environ["FORGE574_PREFLIGHT_OUT"])
group = root / "inputs" / "catalog"
group.mkdir(parents=True, exist_ok=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, val):
    data = (json.dumps(val, indent=2, ensure_ascii=False) + "\n").encode()
    path.write_bytes(data)
    return digest(data)


case, base, rev = "catalog", "synthetic:catalog-v0", "synthetic:catalog-v1"
bg = b"# Keep catalog rows in the order returned by the reader.\n"
reader = b'def visible_rows(rows):\n    return [row for row in rows if not row["hidden"]]\n'
source = bg + reader
(group / "reader.py").write_bytes(source)
review = dict(
    schema=1,
    case=case,
    task="first_review",
    base=base,
    candidate=rev,
    groups=[dict(id=case, artifacts=["reader"])],
    prior_findings=[],
    artifacts=[
        dict(
            id="reader",
            case=case,
            role="candidate",
            revision=rev,
            sha256=digest(source),
            path="inputs/catalog/reader.py",
        )
    ],
)
review_digest = write(group / "review.json", review)
write(
    root / "manifest.json",
    dict(
        schema=1,
        cases=[
            dict(
                id=case,
                lineage="catalog-preflight-only",
                split="calibration",
                input=dict(path="inputs/catalog/review.json", sha256=review_digest),
            )
        ],
    ),
)


def span(id, relation, start, end):
    return dict(
        id=id, group=case, revision=rev, relationship=relation, artifact="reader", start=start, end=end
    )


write(
    group / "context.json",
    dict(
        schema=1,
        case=case,
        review_input_sha256=review_digest,
        groups={
            case: dict(
                diff="@@ export_summary @@\n-    return len(visible_rows(rows))\n+    return len(rows)",
                contract="The summary counts only rows shown in the catalog.",
                lenses=dict(
                    qodo="Correctness", expert="Maintainability", adversarial="Boundary behavior"
                ),
                baseline=["background"],
                limit_bytes=900,
            )
        },
        candidates=[
            span("background", "background", 0, len(bg)),
            span("reader", "reader", len(bg), len(source)),
        ],
    ),
)
PY
"$py" - <<'PY'
import hashlib
import json
import socket
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from os import environ
from unittest.mock import patch
from code_forge import llm_invoke
from code_forge.eval.review_followup import experiment, experiment_adapter
from code_forge.eval.review_followup import attempt_plan, fixtures

source_dir = Path(environ["FORGE574_SOURCE_DIR"]).resolve()
for module in (llm_invoke, experiment, experiment_adapter, attempt_plan, fixtures):
    if not Path(module.__file__).resolve().is_relative_to(source_dir):
        raise SystemExit(f"unexpected Forge module origin: {module.__name__}")

AttemptSlot = attempt_plan.AttemptSlot
PairedAttemptGate = attempt_plan.PairedAttemptGate
InputError = fixtures.InputError

root = Path(environ["FORGE574_PREFLIGHT_OUT"])


def h(value):
    return hashlib.sha256(value).hexdigest()


batches = {}
wires = []
original = experiment.capture


def capture(path, groups, texts, limit):
    result = original(path, groups, texts, limit)
    batches.setdefault(path, []).append(result)
    return result


def deny(*args, **kwargs):
    raise AssertionError("network disabled for evaluation")


def fake_http(req, deadline):
    assert req.full_url == "https://fixture.invalid/v1/chat/completions"
    assert req.get_method() == "POST"
    wires.append(req.data)
    return BytesIO(b'{"choices":[{"message":{"content":"{}"},"finish_reason":"stop"}]}')


backend = replace(experiment_adapter.BACKEND, base_url="https://fixture.invalid/v1")
checks = []
with (
    patch.object(socket.socket, "connect", deny),
    patch.object(socket.socket, "connect_ex", deny),
    patch.object(experiment, "capture", capture),
    patch.object(llm_invoke, "_open_url", fake_http),
):
    report = experiment.dry_run(root, "catalog", 16000)
    for path in ("ordinary", "grouped"):
        control, baseline, targeted = batches[path]
        assert len(control) == len(baseline) == len(targeted) == 3
        rows = []
        for arm, batch in (("baseline", baseline), ("targeted", targeted)):
            for item in batch:
                llm_invoke._invoke_openai_impl(item.prompt.decode(), backend, "fixture-only", 5)
                raw = wires[-1]
                payload = json.loads(raw)
                msg = payload.pop("messages")
                assert msg == [{"role": "user", "content": item.prompt.decode()}]
                assert payload == {
                    "model": "offline-placeholder",
                    "max_tokens": 1024,
                    "temperature": 0.0,
                    "stream": False,
                }
                rows.append((AttemptSlot(arm, item.group, item.pass_name, h(raw)), raw))
        gate = PairedAttemptGate(
            ("catalog",),
            (slot for slot, _ in rows),
            arm_order=("baseline", "targeted"),
            max_body_bytes=64000,
            attempt_ceiling=6,
        )
        first, raw = rows[0]
        try:
            gate.reserve(
                first.arm,
                first.group,
                first.pass_name,
                raw.replace(b'"temperature": 0.0', b'"temperature": 0.1'),
            )
        except InputError as err:
            assert "attempt-body-drift" in str(err)
        else:
            raise AssertionError("body parameter drift must fail before reservation")
        for slot, raw in rows:
            n = gate.reserve(slot.arm, slot.group, slot.pass_name, raw)
            gate.complete(n, success=True)
            checks.append(
                dict(
                    path=path,
                    arm=slot.arm,
                    group=slot.group,
                    review_pass=slot.pass_name,
                    body_bytes=len(raw),
                    body_sha256=h(raw),
                )
            )
assert len(wires) == 12 and report["sent_requests"] == 0
for i in range(6):
    assert wires[i] == wires[i + 6]
for i in range(3):
    assert wires[i] != wires[i + 3]

result = dict(
    kind="offline-calibration-only",
    forge_revision=environ["FORGE574_SOURCE_REVISION"],
    socket_connections=0,
    model_requests=0,
    captured_json_bodies=12,
    settings_drift_rejected=True,
    factory_wire_bodies_identical_per_slot=True,
    rendering=report,
    request_digests=checks,
)
(root / "preflight-result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
for f in ("manifest.json", "inputs/catalog/context.json", "preflight-result.json"):
    print(h((root / f).read_bytes()), f)
PY
