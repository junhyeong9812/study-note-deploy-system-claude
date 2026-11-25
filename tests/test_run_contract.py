"""POST /runs 의 꼴 — 본문 {purpose, prompt, request_id?} · 답의 봉투 {success, data | error}.

봉투는 이웃 서비스(llm 래퍼 · 알림 서버)와 같다: 성공 {"success": true, "data": …},
실패 {"success": false, "error": {"code": …, "detail"?: …}}.
"""
import json
import re

from tests.runner_test_case import (
    CALL_SECRET_HEADER, FAKE_ANSWER, FAKE_USAGE, TEST_CALL_SECRET, RunnerTestCase,
)

MAX_BODY_BYTES = 524_288


class SuccessShapeTest(RunnerTestCase):
    def test_success_envelope_has_text_purpose_request_id_duration_and_usage(self):
        status, payload = self.run_claude(request_id="req-shape-1")
        self.assertEqual(status, 200, payload)
        self.assertEqual(set(payload), {"success", "data"})
        self.assertIs(payload["success"], True)
        data = payload["data"]
        self.assertEqual(set(data), {"text", "purpose", "request_id", "duration_ms", "usage", "truncated"})
        self.assertEqual(data["text"], FAKE_ANSWER.strip())
        self.assertEqual(data["purpose"], "chat")
        self.assertEqual(data["request_id"], "req-shape-1")
        self.assertIsInstance(data["duration_ms"], int)
        self.assertGreaterEqual(data["duration_ms"], 0)
        self.assertEqual(data["usage"], FAKE_USAGE)
        self.assertIs(data["truncated"], False)

    def test_missing_request_id_gets_one_from_runner(self):
        status, payload = self.run_claude()
        self.assertEqual(status, 200, payload)
        self.assertRegex(payload["data"]["request_id"], r"^[A-Za-z0-9._-]{1,64}$")

    def test_two_runs_without_request_id_get_different_ids(self):
        first = self.run_claude()[1]["data"]["request_id"]
        second = self.run_claude()[1]["data"]["request_id"]
        self.assertNotEqual(first, second)


class RequestValidationTest(RunnerTestCase):
    def assert_rejected_before_claude(self, result, status, code):
        self.assert_error(result, status, code)
        self.assertEqual(self.started_count(), 0, f"{code} 인데 claude 를 띄웠다")

    def send(self, body, extra_headers=None, method="POST", path="/runs"):
        headers = {CALL_SECRET_HEADER: TEST_CALL_SECRET, "Content-Length": str(len(body))}
        headers.update(extra_headers or {})
        status, data = self.raw_request(method, path, body, headers)
        return status, json.loads(data)

    def test_blank_prompt_is_422(self):
        for prompt in ("", "   \n "):
            with self.subTest(prompt=prompt):
                self.assert_rejected_before_claude(self.run_claude(prompt), 422, "empty_prompt")

    def test_non_string_prompt_is_422(self):
        for prompt in (None, 123, ["a"], {"a": 1}):
            with self.subTest(prompt=prompt):
                self.assert_rejected_before_claude(self.run_claude(prompt), 422, "invalid_body")

    def test_non_object_json_is_422(self):
        self.assert_rejected_before_claude(self.send(b"[1, 2]"), 422, "invalid_body")

    def test_broken_json_is_422(self):
        self.assert_rejected_before_claude(self.send(b'{"purpose": "chat", "prompt": '), 422, "invalid_body")

    def test_invalid_request_id_is_422(self):
        for request_id in ("", "a" * 65, "has space", "line\nbreak", "colon:inside", 12, None):
            with self.subTest(request_id=request_id):
                document = {"purpose": "chat", "prompt": "hi", "request_id": request_id}
                result = self.json_request("POST", "/runs", document, {CALL_SECRET_HEADER: TEST_CALL_SECRET})
                self.assert_rejected_before_claude(result, 422, "invalid_request_id")

    def test_request_id_at_length_limit_is_accepted(self):
        status, payload = self.run_claude(request_id="a" * 64)
        self.assertEqual(status, 200, payload)

    def test_transfer_encoding_is_411(self):
        status, data = self.raw_request("POST", "/runs", b"0\r\n\r\n", {
            CALL_SECRET_HEADER: TEST_CALL_SECRET, "Transfer-Encoding": "chunked"})
        self.assert_rejected_before_claude((status, json.loads(data)), 411, "length_required")

    def test_bad_content_length_is_400(self):
        status, data = self.raw_request("POST", "/runs", b"", {CALL_SECRET_HEADER: TEST_CALL_SECRET, "Content-Length": "abc"})
        self.assert_rejected_before_claude((status, json.loads(data)), 400, "bad_length")

    def test_zero_length_is_413(self):
        status, data = self.raw_request("POST", "/runs", b"", {CALL_SECRET_HEADER: TEST_CALL_SECRET, "Content-Length": "0"})
        self.assert_rejected_before_claude((status, json.loads(data)), 413, "bad_length")

    def test_length_over_body_limit_is_413(self):
        status, data = self.raw_request("POST", "/runs", b"", {
            CALL_SECRET_HEADER: TEST_CALL_SECRET, "Content-Length": str(MAX_BODY_BYTES + 1)})
        self.assert_rejected_before_claude((status, json.loads(data)), 413, "bad_length")

    def test_unknown_path_is_404(self):
        for method, path in (("POST", "/ask"), ("GET", "/runs"), ("POST", "/"), ("DELETE", "/limits"), ("POST", "/health")):
            with self.subTest(method=method, path=path):
                status, data = self.raw_request(method, path, b"", {CALL_SECRET_HEADER: TEST_CALL_SECRET, "Content-Length": "0"})
                self.assert_rejected_before_claude((status, json.loads(data)), 404, "not_found")


class LogLineTest(RunnerTestCase):
    """호출 한 건에 표준 출력 한 줄 — `요청ID:서버이름:run …` (llm 래퍼의 로그 규약과 같은 꼴)."""

    def run_and_capture(self, request_id, mode="json"):
        self.set_mode(mode)
        with self.captured_output() as (standard_output, standard_error):
            result = self.run_claude(prompt="PROMPT-MARKER-9c1e 프롬프트", request_id=request_id)
        return result, standard_output.getvalue(), standard_error.getvalue()

    def lines_for(self, output, request_id):
        return [line for line in output.splitlines() if line.startswith(request_id + ":")]

    def test_success_writes_one_line_with_counts(self):
        _, output, _ = self.run_and_capture("log-ok-1")
        lines = self.lines_for(output, "log-ok-1")
        self.assertEqual(len(lines), 1, f"요청 한 건의 로그 줄이 하나가 아니다: {lines}")
        line = lines[0]
        self.assertRegex(line, r"^log-ok-1:[^:\s]+:run ")
        for expected in ("purpose=chat", "result=succeeded", "input_tokens=11", "output_tokens=22",
                         "cache_creation_input_tokens=3", "cache_read_input_tokens=4"):
            self.assertIn(expected, line)
        self.assertRegex(line, r"duration_ms=\d+")

    def test_line_has_no_prompt_or_answer(self):
        _, output, error_output = self.run_and_capture("log-content-1")
        for marker in ("PROMPT-MARKER-9c1e", "ANSWER-MARKER-4d2e", "프롬프트"):
            self.assertNotIn(marker, output, f"로그에 프롬프트 · 답의 내용({marker})이 있다")
            self.assertNotIn(marker, error_output, f"표준 오류에 프롬프트 · 답의 내용({marker})이 있다")

    def test_failure_and_timeout_write_one_line_each(self):
        for mode, result in (("fail", "failed"), ("sleep", "timed_out"), ("broken_json", "failed")):
            with self.subTest(mode=mode):
                request_id = f"log-{mode.replace('_', '-')}"
                _, output, _ = self.run_and_capture(request_id, mode)
                lines = self.lines_for(output, request_id)
                self.assertEqual(len(lines), 1, f"{mode}: 로그 줄이 하나가 아니다: {lines}")
                self.assertIn(f"result={result}", lines[0])
                self.assertIsNone(re.search(r"input_tokens=\d", lines[0]), "사용량을 모르는데 수를 적었다")

    def test_limit_rejection_writes_one_line(self):
        self.set_limits(total={"per_day": 0, "per_hour": 0}, chat={"per_day": 5, "per_hour": 5})
        (status, _), output, _ = self.run_and_capture("log-limit-1")
        self.assertEqual(status, 429)
        lines = self.lines_for(output, "log-limit-1")
        self.assertEqual(len(lines), 1, f"상한 거절의 로그 줄이 하나가 아니다: {lines}")
        self.assertIn("result=limit_reached", lines[0])
