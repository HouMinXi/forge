"""Opt-in GLM output contract for a new specialist trial, not old rescoring."""

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_RESPONSE = 1024 * 1024
STATUSES = {"findings", "no_findings", "insufficient_evidence", "not_applicable"}
FINDING_KEYS = {"file", "line", "trigger", "cause", "consequence", "blocks"}


class InvalidReply(ValueError):
    """Stable machine-readable reason; never includes provider response text."""


def request_body(settings, messages, *, effort="low"):
    # Do not silently combine incompatible provider controls or permit streaming.
    if effort not in ("low", "high"):
        raise ValueError("unsupported reasoning effort")
    if settings.get("stream", False) is not False or "thinking" in settings:
        raise ValueError("expected non-streaming request without a thinking override")
    return {
        **settings,
        "messages": messages,
        "stream": False,
        "reasoning_effort": effort,
        "response_format": {"type": "json_object"},
    }


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _constant(_):
    raise ValueError("non-JSON constant")


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_constant)


def parse_response(raw, model):
    if not 0 < len(raw) <= MAX_RESPONSE:
        raise InvalidReply("response_size")
    try:
        envelope = _decode(raw)
        (choice,) = envelope["choices"]
        if not isinstance(envelope["choices"], list):
            raise TypeError
        if envelope["model"] != model:
            raise InvalidReply("model_mismatch")
        finish = choice["finish_reason"]
    except InvalidReply:
        raise
    except (ValueError, TypeError, KeyError, RecursionError):
        raise InvalidReply("invalid_envelope") from None

    # A length reply is incomplete even if its content happens to parse.
    if finish == "length":
        raise InvalidReply("output_limit")
    if finish != "stop":
        raise InvalidReply("unexpected_finish")
    try:
        message = choice["message"]
        if message.get("refusal") or message.get("tool_calls") or message.get("function_call"):
            raise InvalidReply("unexpected_message")
        content = message["content"]
        if not isinstance(content, str):
            raise InvalidReply("non_text_content")
        reply = _decode(content)
    except InvalidReply:
        raise
    except (AttributeError, ValueError, TypeError, KeyError, RecursionError):
        raise InvalidReply("invalid_json") from None

    if not isinstance(reply, dict) or reply.keys() != {"status", "findings"}:
        raise InvalidReply("invalid_contract")
    status, findings = reply["status"], reply["findings"]
    if (
        not isinstance(status, str)
        or status not in STATUSES
        or not isinstance(findings, list)
        or len(findings) > 4
        or bool(findings) != (status == "findings")
    ):
        raise InvalidReply("invalid_contract")
    for finding in findings:
        if (
            not isinstance(finding, dict)
            or finding.keys() != FINDING_KEYS
            or type(finding["line"]) is not int
            or finding["line"] < 1
            or type(finding["blocks"]) is not bool
            or any(
                not isinstance(finding[key], str) or not finding[key].strip()
                for key in ("file", "trigger", "cause", "consequence")
            )
        ):
            raise InvalidReply("invalid_contract")
    return reply


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="One-request GLM JSON smoke, using synthetic input only."
    )
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", default="glm-5.3-flash")
    parser.add_argument("--effort", choices=("low", "high"), default="low")
    parser.add_argument(
        "--send", action="store_true", help="make one real request with the supplied route"
    )
    args = parser.parse_args(argv)
    try:
        endpoint = urlsplit(args.endpoint)
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
            or not endpoint.path.endswith("/chat/completions")
        ):
            raise ValueError
    except ValueError:
        parser.error("provide an HTTPS Chat Completions URL without userinfo, query or fragment")
    body = request_body(
        {"model": args.model, "max_tokens": 8192, "temperature": 0.0},
        [
            {
                "role": "system",
                "content": "Return exactly one JSON object with status and findings. No Markdown.",
            },
            {
                "role": "user",
                "content": 'Synthetic control: no change and no defect. Return {"status":"no_findings","findings":[]}.',
            },
        ],
        effort=args.effort,
    )
    if not args.send:
        print(json.dumps({"requests_sent": 0, "request": body}))
        return 0
    key = os.environ.get("SEVENTHY_GLM_API_KEY")
    if not key or key.strip() != key or "\r" in key or "\n" in key:
        parser.error("the route key is missing or malformed")
    req = Request(  # noqa: S310 - HTTPS checked above; redirects are disabled.
        args.endpoint,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        method="POST",
    )
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=30) as response:
            raw = response.read(MAX_RESPONSE + 1)
        result = parse_response(raw, args.model)
        if result["status"] != "no_findings":
            raise InvalidReply("unexpected_control_result")
        usage = _decode(raw).get("usage")
        usage = usage if isinstance(usage, dict) else {}
        details = usage.get("completion_tokens_details")
        details = details if isinstance(details, dict) else {}
        counts = {
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": details.get("reasoning_tokens"),
        }
        print(
            json.dumps(
                {"status": "pass", **{k: v if type(v) is int else None for k, v in counts.items()}}
            )
        )
        return 0
    except HTTPError as exc:
        with exc:
            print(json.dumps({"status": "http_error", "http": exc.code}))
    except InvalidReply as exc:
        print(json.dumps({"status": str(exc)}))
    except (URLError, OSError, ValueError):
        print(json.dumps({"status": "transport_error"}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
