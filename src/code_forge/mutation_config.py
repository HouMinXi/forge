"""Mutation execution settings shared by configuration and public entry points."""

from collections.abc import Mapping

DEFAULT_MUTATION_TIMEOUT = 600
DEFAULT_TEST_TIMEOUT = 120


def mutation_test_command(test_config: Mapping) -> list[str]:
    """Return the mutation command without changing test.command semantics."""
    if "mutation_command" in test_config:
        return test_config["mutation_command"]
    return test_config["command"]


def mutation_baseline_timeout(test_config: Mapping) -> int:
    """Return the baseline deadline, falling back to the full test deadline."""
    return test_config.get(
        "mutation_baseline_timeout_seconds", test_config.get("timeout_seconds", DEFAULT_TEST_TIMEOUT)
    )


def is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def positive_timeout_or_default(value: object, default: int) -> int:
    """Return value when it is a positive integer, otherwise default."""
    return value if is_positive_int(value) else default


def validate_mutation_timeout(value: object, name: str = "timeout") -> int:
    """Reject absent or unbounded deadlines instead of passing them to subprocess."""
    if not is_positive_int(value):
        raise ValueError(f"{name} must be a positive integer")
    return value


def mutation_step_timeouts(test_config: Mapping) -> list[int]:
    """Return validated full, mutation-baseline, and mutation step deadlines."""
    full_timeout = positive_timeout_or_default(
        test_config.get("timeout_seconds", DEFAULT_TEST_TIMEOUT), DEFAULT_TEST_TIMEOUT
    )
    baseline_timeout = positive_timeout_or_default(mutation_baseline_timeout(test_config), full_timeout)
    mutation_timeout = positive_timeout_or_default(
        test_config.get("mutation_timeout_seconds", DEFAULT_MUTATION_TIMEOUT),
        DEFAULT_MUTATION_TIMEOUT,
    )
    return [full_timeout, baseline_timeout, mutation_timeout]
