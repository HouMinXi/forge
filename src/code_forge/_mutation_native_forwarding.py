"""Forwarding seam over the real native stats recorder.

The recorder itself stays untouched. This module only decides whether a
child hit reaches it, and it checks the frozen snapshot first.
"""

from mutmut.stats import record_trampoline_hit

from code_forge._mutation_native_bootstrap import _check_preimport
from code_forge._mutation_native_compat import compatibility_diagnostic


class NativeForwarder:
    """One switch, one frozen snapshot, the real recorder underneath."""

    def __init__(self, *, effective_ref, enabled):
        self.effective_ref = effective_ref
        self.enabled = enabled
        self.child_hits = []

    def dispatch(self, name, nodeid):
        """Refuse before the target runs when the snapshot does not match."""
        if not _check_preimport(self.effective_ref):
            raise ValueError(compatibility_diagnostic("config-mismatch", context={"stage": "dispatch"}))
        self.child_hits.append((name, nodeid))
        if self.enabled:
            record_trampoline_hit(name)
        return nodeid
