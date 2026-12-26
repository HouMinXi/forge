import code_forge.llm_invoke as invoke
from code_forge.backend import BackendConfig


def api_backend(*, name="synthetic", model="synthetic", output_token_limit=0):
    return BackendConfig(
        name=name,
        type="api",
        model=model,
        format="openai",
        api_key_env="CONTINUATION_TEST_KEY",
        max_tokens=100,
        output_token_limit=output_token_limit,
    )


def cancel_on_gate(monkeypatch, cancelled, call):
    original_gate = invoke._check_invocation_send_gate
    state = {"calls": 0}

    def gate():
        state["calls"] += 1
        if state["calls"] == call:
            raise cancelled
        original_gate()

    monkeypatch.setattr(invoke, "_check_invocation_send_gate", gate)
    return state
