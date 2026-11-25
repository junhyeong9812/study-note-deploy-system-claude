"""claude 의 출력을 답으로 바꾸는 계약 — 용도의 output_format 이 정한다(추측하지 않는다).

json: 공개 문서(headless · Agent SDK 의 SDKResultMessage)의 꼴 {"type": "result", "is_error": …, "result": "…", "usage": {…}}.
      result 가 문자열이면 답, usage 의 네 수(정수)를 뽑는다. 깨졌거나 result 가 없으면 502 — 답을 꾸며 내지 않는다.
text: 표준 출력 전체가 답, 사용량은 null.
"""
from tests.runner_test_case import FAKE_ANSWER, FAKE_USAGE, RunnerTestCase, chat_purpose_for_tests

USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


class JsonOutputTest(RunnerTestCase):
    def test_json_result_and_usage_are_extracted(self):
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], FAKE_ANSWER.strip())
        self.assertEqual(payload["data"]["usage"], FAKE_USAGE)

    def test_json_without_usage_gives_null_usage(self):
        self.set_mode("json_without_usage")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], FAKE_ANSWER.strip())
        self.assertIsNone(payload["data"]["usage"])

    def test_non_integer_usage_values_become_null(self):
        self.set_mode("json_odd_usage")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["usage"], {"input_tokens": None, "output_tokens": 5,
                                                    "cache_creation_input_tokens": None,
                                                    "cache_read_input_tokens": None})

    def test_bad_json_outputs_are_502_without_made_up_answer(self):
        for mode in ("broken_json", "json_no_result", "json_result_not_string", "json_not_object", "text", "badbytes"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                status, payload = self.run_claude()
                self.assert_error((status, payload), 502, "bad_output")
                self.assertNotIn("data", payload, "깨진 출력에 답을 실었다")
                self.assertNotIn("ANSWER-MARKER", str(payload))

    def test_error_result_is_502_claude_failed(self):
        self.set_mode("json_is_error")
        self.assert_error(self.run_claude(), 502, "claude_failed")

    def test_nonzero_exit_is_502_claude_failed(self):
        for mode in ("fail", "fail_plain"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.assert_error(self.run_claude(), 502, "claude_failed")

    def test_answer_over_purpose_limit_is_cut_and_marked(self):
        self.set_mode("big_answer")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], "x" * 20_000)
        self.assertIs(payload["data"]["truncated"], True, "자른 답에 truncated 표시가 없다(조용한 절단)")

    def test_output_over_byte_limit_is_502(self):
        # 표준 출력이 1MiB 를 넘으면 답으로 쓰지 않는다
        self.set_mode("huge_output")
        self.assert_error(self.run_claude(), 502, "bad_output")


class TextOutputTest(RunnerTestCase):
    def setUp(self):
        super().setUp()
        self.purposes = {"chat": chat_purpose_for_tests(output_format="text")}
        self.restart_server()

    def test_text_output_is_the_answer_and_usage_is_null(self):
        self.set_mode("text")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], FAKE_ANSWER.strip())
        self.assertIsNone(payload["data"]["usage"])

    def test_text_purpose_passes_output_format_text(self):
        self.set_mode("text")
        _, _, entry = self.run_and_get_record()
        arguments = entry["argv"]
        self.assertEqual(arguments[arguments.index("--output-format") + 1], "text")

    def test_text_output_starting_with_brace_is_still_the_answer(self):
        # 글 모드에서는 JSON 처럼 보이는 답도 그대로 답이다(⑩ 이 JSON 꼴의 답을 받을 수 있게)
        self.set_mode("json")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["text"].startswith("{"))
        self.assertIsNone(payload["data"]["usage"])

    def test_undecodable_text_is_502(self):
        self.set_mode("badbytes")
        self.assert_error(self.run_claude(), 502, "bad_output")
