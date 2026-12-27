"""Mutation execution settings shared by configuration and public entry points."""

from collections.abc import Mapping

DEFAULT_MUTATION_TIMEOUT = 600
DEFAULT_TEST_TIMEOUT = 120


def is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def validate_command_list(command: object, label: str) -> list[str]:
    """Validate a command list shape shared by configuration and callers."""
    if not isinstance(command, list):
        raise ValueError(f"'{label}' must be a list")  # noqa: TRY004
    if not command:
        raise ValueError(f"'{label}' cannot be empty")
    if not all(isinstance(arg, str) for arg in command):
        raise ValueError(f"'{label}' elements must be strings")
    return command


def validate_timeout_value(value: object, label: str) -> int:
    """Validate a positive integer timeout with one error wording."""
    if value is False:
        raise ValueError(f"{label} must be positive")
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")  # noqa: TRY004
    if not is_positive_int(value):
        raise ValueError(f"{label} must be positive")
    return value


def validate_mutation_timeout(value: object, name: str = "timeout") -> int:
    """Reject absent or unbounded deadlines instead of passing them to subprocess."""
    if not is_positive_int(value):
        raise ValueError(f"{name} must be a positive integer")
    return value


def mutation_test_command(test_config: Mapping) -> list[str]:
    """Return the validated mutation command without changing test.command semantics."""
    if "mutation_command" in test_config:
        return validate_command_list(test_config["mutation_command"], "test.mutation_command")
    if "command" in test_config:
        return validate_command_list(test_config["command"], "test.command")
    raise ValueError("'test.command' or 'test.mutation_command' is required")


def mutation_baseline_timeout(test_config: Mapping) -> int:
    """Return the validated baseline deadline, falling back to the full test deadline."""
    if "mutation_baseline_timeout_seconds" in test_config:
        return validate_timeout_value(
            test_config["mutation_baseline_timeout_seconds"],
            "'test.mutation_baseline_timeout_seconds'",
        )
    if "timeout_seconds" in test_config:
        return validate_timeout_value(test_config["timeout_seconds"], "'test.timeout_seconds'")
    return DEFAULT_TEST_TIMEOUT


def mutation_step_timeouts(test_config: Mapping) -> list[int]:
    """Return validated full, mutation-baseline, and mutation step deadlines."""
    if "timeout_seconds" in test_config:
        full_timeout = validate_timeout_value(test_config["timeout_seconds"], "'test.timeout_seconds'")
    else:
        full_timeout = DEFAULT_TEST_TIMEOUT
    baseline_timeout = (
        mutation_baseline_timeout(test_config)
        if "mutation_baseline_timeout_seconds" in test_config
        else full_timeout
    )
    if "mutation_timeout_seconds" in test_config:
        mutation_timeout = validate_mutation_timeout(
            test_config["mutation_timeout_seconds"], "test.mutation_timeout_seconds"
        )
    else:
        mutation_timeout = DEFAULT_MUTATION_TIMEOUT
    return [full_timeout, baseline_timeout, mutation_timeout]
