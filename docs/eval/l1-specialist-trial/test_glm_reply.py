import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from glm_reply import InvalidReply, main, parse_response, request_body

OK = '{"status":"no_findings","findings":[]}'
MODEL = "glm-5.3-flash"
ENDPOINT = "https://fixture.invalid/v1/chat/completions"


def response(content=OK, finish="stop", model=MODEL, **message):
    return json.dumps(
        {
            "model": model,
            "choices": [{"finish_reason": finish, "message": {"content": content, **message}}],
        }
    ).encode()


class GlmReply(unittest.TestCase):
    def test_request_controls_are_explicit_without_mutating_settings(self):
        settings = {"model": MODEL, "reasoning_effort": "high", "max_tokens": 8192}
        actual = request_body(settings, [])
        self.assertEqual(actual["response_format"], {"type": "json_object"})
        self.assertEqual(actual["reasoning_effort"], "low")
        self.assertEqual(actual["max_tokens"], 8192)
        self.assertEqual(settings["reasoning_effort"], "high")
        self.assertNotIn("response_format", settings)

    def test_reject_incompatible_controls(self):
        for settings in ({"stream": True}, {"thinking": {"type": "disabled"}}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                request_body(settings, [])

    def test_finish_before_content(self):
        for content in (None, "", OK):
            with self.subTest(content=content), self.assertRaisesRegex(InvalidReply, "^output_limit$"):
                parse_response(response(content, "length"), MODEL)

    def test_strict_shape_and_model(self):
        self.assertEqual(parse_response(response(), MODEL)["status"], "no_findings")
        cases = [
            (response(model="other"), "model_mismatch"),
            (response("empty", "content_filter"), "unexpected_finish"),
            (response(tool_calls=[{}]), "unexpected_message"),
            (response(refusal="declined"), "unexpected_message"),
            (response(None), "non_text_content"),
            (response("```json\n" + OK + "\n```"), "invalid_json"),
            (response(OK + "\nprose"), "invalid_json"),
            (response('{"status":"findings","status":"no_findings","findings":[]}'), "invalid_json"),
            (response('{"status":"no_findings","findings":NaN}'), "invalid_json"),
            (response('{"status":"no_findings","findings":[],"extra":0}'), "invalid_contract"),
            (response('{"status":"findings","findings":[]}'), "invalid_contract"),
        ]
        for raw, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(InvalidReply, f"^{reason}$"):
                parse_response(raw, MODEL)

    @patch("glm_reply.build_opener")
    def test_default_is_no_send(self, opener):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--endpoint", ENDPOINT]), 0)
        self.assertEqual(json.loads(out.getvalue())["requests_sent"], 0)
        opener.assert_not_called()

    @patch("glm_reply.build_opener")
    def test_real_command_shape_uses_one_post_and_surfaces_low_budget(self, opener):
        opened = opener.return_value.open
        received = MagicMock()
        received.read.return_value = response()
        opened.return_value.__enter__.return_value = received
        with (
            patch.dict(os.environ, {"SEVENTHY_GLM_API_KEY": "synthetic"}),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(main(["--endpoint", ENDPOINT, "--send"]), 0)
        opened.assert_called_once()
        req = opened.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data)["response_format"], {"type": "json_object"})
        self.assertEqual(json.loads(out.getvalue())["status"], "pass")
