"""POST /runs 의 꼴 — 본문 {purpose, prompt, request_id?} · 답의 봉투 {success, data | error}.

봉투는 이웃 서비스(llm 래퍼 · 알림 서버)와 같다: 성공 {"success": true, "data": …},
실패 {"success": false, "error": {"code": …, "detail"?: …}}.
"""
import json
import os
import re
import socket
import sqlite3
import struct
import threading

from tests.runner_test_case import (
    CALL_SECRET_HEADER, FAKE_ANSWER, FAKE_USAGE, SETTINGS_SECRET_HEADER, TEST_CALL_SECRET, TEST_SETTINGS_SECRET,
    RunnerTestCase,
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

    def test_deeply_nested_json_is_422_not_500(self):
        for name, body in (("열린 채", b"[" * 100_000), ("닫힌", b"[" * 100_000 + b"]" * 100_000)):
            with self.subTest(body=name):
                self.assert_rejected_before_claude(self.send(body), 422, "invalid_body")
        status, payload = self.run_claude()
        self.assertEqual(status, 200, f"깊은 JSON 뒤 다음 요청을 받지 못한다: {payload}")

    def test_deeply_nested_limits_body_is_422(self):
        body = b'{"enabled": ' + b"[" * 100_000
        status, data = self.raw_request("PUT", "/limits", body, {
            SETTINGS_SECRET_HEADER: TEST_SETTINGS_SECRET, "Content-Length": str(len(body))})
        self.assert_error((status, json.loads(data)), 422, "invalid_body")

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


class ClientDisconnectTest(RunnerTestCase):
    """응답을 받기 전에 클라이언트가 끊으면 — 표준 오류에 traceback 이 아니라 표준 출력에 로그 한 줄
    `<요청ID 또는 ->:claude-runner:client_disconnected …` 이고, 다음 요청은 평소대로다."""

    def send_and_abandon(self, request_id):
        """claude 가 도는 동안 클라이언트가 소켓을 끊는다(RST) — 실행 자리는 끊긴 소켓에 응답을 쓰게 된다."""
        self.set_mode("block")
        body = json.dumps({"purpose": "chat", "prompt": "hello", "request_id": request_id}).encode("utf-8")
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        connection.sendall(b"POST /runs HTTP/1.1\r\nHost: runner\r\n"
                           + f"{CALL_SECRET_HEADER}: {TEST_CALL_SECRET}\r\n".encode()
                           + f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        self.wait_until(lambda: len(self.records()) == 1, 5, "요청이 claude 에 닿지 않았다")
        # 닫을 때 남은 것을 버리고 바로 재설정을 보낸다 — 실행 자리의 쓰기가 끊긴 연결을 만나게
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        connection.close()
        open(self.release_path, "w").close()

    def test_disconnected_client_leaves_one_log_line_and_no_traceback(self):
        with self.captured_output() as (standard_output, standard_error):
            self.send_and_abandon("abandoned-1")
            self.wait_until(lambda: "client_disconnected" in standard_output.getvalue()
                            or "Traceback" in standard_error.getvalue(), 5,
                            "끊긴 클라이언트에 대한 로그 줄도 traceback 도 없다")
            # 같은 처리 안에서 뒤따르는 출력이 있으면 다 받도록 잠깐 더 붙잡는다
            threading.Event().wait(0.3)
        output, error_output = standard_output.getvalue(), standard_error.getvalue()
        self.assertNotIn("Traceback", error_output, f"끊긴 클라이언트에 traceback 을 냈다: {error_output[:400]}")
        lines = [line for line in output.splitlines() if "client_disconnected" in line]
        self.assertEqual(len(lines), 1, f"끊긴 클라이언트의 로그 줄이 하나가 아니다: {lines}")
        self.assertRegex(lines[0], r"^[A-Za-z0-9._-]+:claude-runner:client_disconnected\b")
        run_lines = [line for line in output.splitlines() if line.startswith("abandoned-1:claude-runner:run ")]
        self.assertEqual(len(run_lines), 1, f"끊긴 요청의 호출 로그 줄이 하나가 아니다: {run_lines}")
        self.assertIn("result=succeeded", run_lines[0])

    def test_next_request_after_disconnect_is_normal(self):
        with self.captured_output() as (standard_output, _):
            self.send_and_abandon("abandoned-2")
            self.wait_until(lambda: "abandoned-2:claude-runner:run " in standard_output.getvalue(), 5,
                            "끊긴 요청의 호출이 끝나지 않았다")
            self.set_mode("json")
            status, payload = self.run_claude(request_id="after-abandon")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], FAKE_ANSWER.strip())


class InternalErrorLogTest(RunnerTestCase):
    """라우트 안의 예기치 않은 예외 — 500 internal 과 표준 출력 한 줄
    `<요청ID 또는 ->:claude-runner:internal_error path=<경로> type=<예외 종류의 이름>`. 예외의 글 · traceback 은 싣지 않는다."""

    BROKEN_USAGE_TEXT = "BROKEN-USAGE-MARKER not json"

    def break_usage_column(self):
        # 장부의 usage 칸을 JSON 이 아닌 글로 — GET /usage 가 그 줄을 읽다 예외를 낸다
        self.run_claude(request_id="broken-usage-1")
        connection = sqlite3.connect(self.ledger_path)
        try:
            with connection:
                connection.execute("UPDATE calls SET usage = ?", (self.BROKEN_USAGE_TEXT,))
        finally:
            connection.close()

    def test_unexpected_exception_in_route_is_500_with_one_log_line(self):
        self.break_usage_column()
        with self.captured_output() as (standard_output, standard_error):
            result = self.settings_request("GET", "/usage")
        self.assert_error(result, 500, "internal")
        output, error_output = standard_output.getvalue(), standard_error.getvalue()
        lines = [line for line in output.splitlines() if ":internal_error" in line]
        self.assertEqual(len(lines), 1, f"예기치 않은 예외의 로그 줄이 하나가 아니다: {output.splitlines()}")
        self.assertRegex(lines[0], r"^-:claude-runner:internal_error path=/usage type=[A-Za-z_][A-Za-z0-9_]*$")
        for leaked in (self.BROKEN_USAGE_TEXT, "Expecting value", "Traceback"):
            self.assertNotIn(leaked, output, f"로그에 예외의 글이 있다({leaked})")
            self.assertNotIn(leaked, error_output, f"표준 오류에 예외의 글이 있다({leaked})")
        self.assertNotIn(self.BROKEN_USAGE_TEXT, json.dumps(result[1]), "응답에 예외의 글이 있다")

    def test_server_answers_normally_after_an_internal_error(self):
        self.break_usage_column()
        with self.captured_output():
            self.settings_request("GET", "/usage")
        status, payload = self.health()
        self.assertEqual(status, 200, payload)


class LaunchFailureLogTest(RunnerTestCase):
    """사전 검사(있고 실행할 수 있음)는 지나지만 띄우지 못하는 claude — 해석기가 없는 shebang.
    500 internal · 장부에 failed 한 건(세는 쪽이 닫힌 쪽) · 표준 출력에
    `<요청ID>:claude-runner:internal_error path=/runs type=<예외 종류>` 한 줄. 예외의 글(경로 등)은 싣지 않는다."""

    MISSING_INTERPRETER = "/nonexistent-interpreter-for-test/python-missing"

    def setUp(self):
        super().setUp()
        broken = os.path.join(self.work_root, "bin", "claude-with-missing-interpreter")
        with open(broken, "w", encoding="utf-8") as broken_file:
            broken_file.write(f"#!{self.MISSING_INTERPRETER}\nprint('never runs')\n")
        os.chmod(broken, 0o755)
        self.restart_server(claude_path=broken)

    def test_launch_failure_is_500_counted_and_logged_by_type(self):
        status, payload = self.health()
        self.assertEqual((status, payload["claude_available"]), (200, True), "준비가 틀렸다: 사전 검사에서 걸렸다")
        with self.captured_output() as (standard_output, standard_error):
            result = self.run_claude(request_id="launch-failure-1")
        self.assert_error(result, 500, "internal")
        output, error_output = standard_output.getvalue(), standard_error.getvalue()
        lines = [line for line in output.splitlines() if ":internal_error" in line]
        self.assertEqual(len(lines), 1, f"띄우지 못한 호출의 internal_error 줄이 하나가 아니다: {output.splitlines()}")
        self.assertRegex(lines[0], r"^launch-failure-1:claude-runner:internal_error path=/runs type=[A-Za-z_][A-Za-z0-9_]*$")
        for leaked in (self.MISSING_INTERPRETER, "No such file", "Traceback"):
            self.assertNotIn(leaked, output, f"로그에 예외의 글이 있다({leaked})")
            self.assertNotIn(leaked, error_output, f"표준 오류에 예외의 글이 있다({leaked})")
        usage = self.usage()
        rows = {row["request_id"]: row["result"] for row in usage["recent"]}
        self.assertEqual(rows, {"launch-failure-1": "failed"}, "띄우다 실패한 호출이 장부에 failed 한 건이 아니다")
        self.assertEqual(usage["total"]["today"], 1, "띄우다 실패한 호출을 세지 않았다(세는 쪽이 닫힌 쪽)")
