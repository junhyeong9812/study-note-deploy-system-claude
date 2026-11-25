"""claude 의 출력을 답으로 바꾸는 계약 — 용도의 output_format 이 정한다(추측하지 않는다).

json: 공개 문서(headless · Agent SDK 의 SDKResultMessage)의 꼴 {"type": "result", "is_error": …, "result": "…", "usage": {…}}.
      result 가 문자열이면 답, usage 의 네 수(정수)를 뽑는다. 깨졌거나 result 가 없으면 502 — 답을 꾸며 내지 않는다.
text: 표준 출력 전체가 답, 사용량은 null.
"""
import os
import sys
import time

from tests.runner_test_case import (
    FAKE_ANSWER, FAKE_USAGE, RunnerTestCase, chat_purpose_for_tests, peak_memory_kilobytes, process_state,
)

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

    def test_output_of_exactly_one_mebibyte_is_the_answer(self):
        self.set_mode("output_at_limit")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, f"상한(1MiB) 그대로의 정상 출력을 거절했다: {payload}")
        self.assertEqual(payload["data"]["text"], FAKE_ANSWER.strip())
        self.assertEqual(payload["data"]["usage"], FAKE_USAGE)

    def test_output_one_byte_over_one_mebibyte_is_502(self):
        self.set_mode("output_over_limit")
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


class OutputCutWhileReadingTest(RunnerTestCase):
    """표준 출력이 1MiB 를 넘는 순간 claude 의 프로세스 그룹을 끝내고 502 bad_output — 다 받은 뒤 재지 않는다.

    실행 자리의 메모리를 보려고 `python -m runner` 별도 프로세스로 띄운다(용도 표 그대로 — 시간 상한 120초).
    가짜는 자식을 하나 띄워 표준 출력을 함께 쥐게 한 뒤 160MiB 를 내고 20초 잔다.
    """
    ALLOWED_GROWTH_KILOBYTES = 64 * 1024

    def setUp(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("리눅스가 아니다 — /proc 으로 실행 자리의 최대 메모리 · 남은 프로세스를 보지 못했다")
        super().setUp()
        self.server_process = self.use_runner_process()
        self.assertEqual(self.run_claude()[0], 200, "별도 프로세스의 실행 자리가 평소 호출에 답하지 않는다")
        self.clear_records()
        self.peak_before = peak_memory_kilobytes(self.server_process.pid)
        self.set_mode("endless_output")
        started = time.monotonic()
        try:
            self.result = self.run_claude(request_id="endless-1")
        except TimeoutError:
            self.result = None     # 클라이언트의 기다림(20초)이 먼저 다했다
        self.elapsed = time.monotonic() - started

    def test_endless_output_is_502_long_before_the_time_limit(self):
        self.assertIsNotNone(self.result, f"{self.elapsed:.0f}초가 지나도 답이 없다(출력을 끝까지 받으려고 기다렸다)")
        self.assert_error(self.result, 502, "bad_output")
        self.assertLess(self.elapsed, 5, f"출력을 다 받거나 시간 상한까지 기다렸다({self.elapsed:.1f}초 — 상한 120초)")

    def test_runner_memory_stays_small(self):
        growth = peak_memory_kilobytes(self.server_process.pid) - self.peak_before
        self.assertLess(growth, self.ALLOWED_GROWTH_KILOBYTES,
                        f"실행 자리의 최대 메모리가 {growth // 1024}MB 늘었다(출력을 메모리에 받았다)")

    def test_claude_and_its_child_are_gone(self):
        with open(self.started_path, encoding="utf-8") as started_file:
            claude_id = int(started_file.read().split()[0])
        self.wait_until(lambda: process_state(claude_id) is None, 3,
                        f"출력을 끊은 뒤 claude 프로세스({claude_id})가 남아 있다(죽지 않았거나 거두지 않음)")
        self.wait_until(lambda: os.path.exists(self.grandchild_path), 2, "가짜가 자식을 띄우지 못했다")
        with open(self.grandchild_path, encoding="utf-8") as grandchild_file:
            grandchild_id = int(grandchild_file.read())
        self.wait_until(lambda: process_state(grandchild_id) in (None, "Z"), 3,
                        f"출력을 끊은 뒤 claude 가 띄운 프로세스({grandchild_id})가 살아 있다")

    def test_cut_output_is_recorded_as_a_counted_failure(self):
        # claude 는 이미 돌았다 — 구독 한도를 썼을 수 있으니 실패로 센다
        self.wait_until(lambda: self.usage()["recent"][0]["result"] != "running", 30, "끊은 호출이 끝나지 않았다")
        usage = self.usage()
        rows = {row["request_id"]: row["result"] for row in usage["recent"]}
        self.assertEqual(rows.get("endless-1"), "failed", f"장부의 결과가 failed 가 아니다: {rows}")
        self.assertEqual(usage["total"]["today"], 2)
