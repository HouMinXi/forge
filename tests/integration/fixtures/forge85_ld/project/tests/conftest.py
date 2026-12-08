import json
import os
from pathlib import Path


def pytest_exception_interact(node, call, report):
    selector = os.environ.get("MUTANT_UNDER_TEST", "")
    destination = os.environ.get("FORGE_ASSERTION_LOG")
    if (
        call.when != "call"
        or not report.failed
        or not selector.startswith("subject.x_canonical__mutmut_")
        or not destination
    ):
        return
    Path(destination).write_text(
        json.dumps(
            {
                "nodeid": node.nodeid,
                "when": call.when,
                "selector": selector,
                "exception_type": call.excinfo.type.__name__,
                "longrepr": str(report.longrepr),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
