"""이어지는 실패를 헬스로 — 토큰의 만료 · 인증의 실패가 `/health` 의 503 으로 드러나게 한다.

- 세는 것: 실제로 `claude` 를 띄운 호출이 `claude_failed`(종료 코드가 0 이 아님 · `is_error`) 또는 `bad_output` 으로
  끝나면 이어지는 실패의 수가 1 는다. 성공(답을 준 호출) 한 번이면 0.
- 수가 그대로인 것(늘지도 0 이 되지도 않는다): `claude` 를 띄우지 않은 거절 전부(인증 · 경로 · 본문 · busy ·
  limit_reached · disabled · token_missing · claude_unavailable · limits_unavailable · ledger_unavailable ·
  요청을 다 받기 전에 닫은 연결) · timeout(느린 것은 만료의 신호가 아니다) · invalid_answer(claude 는 답했다 —
  꼴이 틀렸을 뿐이다) · internal(띄웠는지 알 수 없다).
- 답을 쓰기 전에 호출하는 쪽이 떠나도 claude 가 끝난 결과대로 센다(실패는 실패, 성공은 0).
- 헬스: 수가 3 이상이면 503 `claude_failing`. 칸 `consecutive_failures`(정수)는 늘 있다. 상태의 차례는
  ledger_unavailable → claude_unavailable → token_missing → claude_failing → ok.
- 헬스가 503 이어도 호출은 받는다 — 성공 한 번이 푼다(다시 뜨지 않아도).
- 수는 메모리에만 — 다시 뜨면 0. 장부의 표 · 장부 폴더의 파일은 늘지 않는다.
- 로그: 상태가 바뀔 때만 한 줄 — `<요청 ID>:claude-runner:health claude_failing consecutive_failures=3`(3 에 닿은 호출) ·
  `<요청 ID>:claude-runner:health recovered after=<풀리기 전의 수>`(푼 호출). 그 호출의 run 줄 뒤에 온다.
"""
import json
import os
import re
import socket
import sqlite3
import threading
import time

from tests.runner_test_case import (
    CALL_SECRET_HEADER, STDERR_MARKER, TEST_CALL_SECRET, TEST_TOKEN, WIDE_LIMITS, RunnerTestCase,
    analysis_purpose_for_tests, chat_purpose_for_tests,
)

FAILING_THRESHOLD = 3
HEALTH_KEYS = {"status", "ledger_readable", "ledger_writable", "claude_available", "token_configured",
               "running", "enabled", "consecutive_failures"}
HEALTH_LINE = re.compile(r"^[^:]*:claude-runner:health ")
LEDGER_TABLES = {"calls", "limits", "limit_settings"}
LEDGER_FILE_SUFFIXES = ("", "-wal", "-shm", "-journal")
# SQLite 파일 머리의 "쓰기 판" 바이트 — 2 보다 크면 그 파일을 읽기만 한다
SQLITE_WRITE_VERSION_OFFSET = 18
# claude 의 출력 · 표준 오류에 든 글 — 헬스 · 로그에 실리면 안 된다
CLAUDE_OUTPUT_TEXTS = (TEST_TOKEN, "TOKEN-MARKER", STDERR_MARKER, "failed with", "authentication failed")


class ConsecutiveFailuresTestCase(RunnerTestCase):
    def failures(self):
        status, payload = self.health()
        self.assertIn("consecutive_failures", payload, f"헬스에 칸 consecutive_failures 가 없다: {payload}")
        count = payload["consecutive_failures"]
        self.assertIs(type(count), int, f"consecutive_failures 가 정수가 아니다: {count!r}")
        return count

    def run_failing_call(self, request_id=None, mode="fail", code="claude_failed"):
        self.set_mode(mode)
        self.assert_error(self.run_claude(request_id=request_id), 502, code)

    def fail_times(self, count, mode="fail", prefix="failure"):
        for index in range(count):
            self.run_failing_call(request_id=f"{prefix}-{index + 1}", mode=mode)

    def succeed(self, request_id=None):
        self.set_mode("json")
        status, payload = self.run_claude(request_id=request_id)
        self.assertEqual(status, 200, f"성공해야 할 호출이 실패했다: {payload}")

    def assert_health(self, status, health_status, count):
        actual_status, payload = self.health()
        self.assertEqual((actual_status, payload.get("status"), payload.get("consecutive_failures")),
                         (status, health_status, count), f"헬스가 다르다: {payload}")
        return payload

    def assert_failing(self, count):
        return self.assert_health(503, "claude_failing", count)

    def assert_ok(self, count):
        return self.assert_health(200, "ok", count)

    def health_lines(self, output):
        return [line for line in output.splitlines() if HEALTH_LINE.match(line)]


class CountedFailureTest(ConsecutiveFailuresTestCase):
    def test_health_starts_ok_with_zero_failures(self):
        payload = self.assert_ok(0)
        self.assertEqual(set(payload), HEALTH_KEYS, "헬스의 칸이 정한 것과 다르다")

    def test_nonzero_exit_failures_are_counted(self):
        for mode in ("fail", "fail_plain"):
            with self.subTest(mode=mode):
                self.succeed()
                self.run_failing_call(mode=mode)
                self.assertEqual(self.failures(), 1, f"종료 코드가 0 이 아닌 실패({mode})를 세지 않았다")

    def test_is_error_result_is_counted(self):
        self.run_failing_call(mode="json_is_error")
        self.assertEqual(self.failures(), 1, "is_error 의 실패를 세지 않았다")

    def test_bad_output_is_counted(self):
        for index, mode in enumerate(("broken_json", "json_no_result", "json_not_object", "badbytes", "huge_output")):
            with self.subTest(mode=mode):
                self.run_failing_call(mode=mode, code="bad_output")
                self.assertEqual(self.failures(), index + 1, f"bad_output({mode})을 세지 않았다")

    def test_two_failures_keep_health_ok(self):
        self.fail_times(FAILING_THRESHOLD - 1)
        self.assert_ok(FAILING_THRESHOLD - 1)

    def test_three_failures_make_health_503_claude_failing(self):
        self.fail_times(FAILING_THRESHOLD)
        payload = self.assert_failing(FAILING_THRESHOLD)
        self.assertEqual(payload, {"status": "claude_failing", "ledger_readable": True, "ledger_writable": True,
                                   "claude_available": True, "token_configured": True, "running": False,
                                   "enabled": True, "consecutive_failures": FAILING_THRESHOLD},
                         "헬스의 다른 칸이 바뀌었다")

    def test_failures_keep_counting_past_three(self):
        self.fail_times(5)
        self.assert_failing(5)

    def test_mixed_failure_kinds_add_up(self):
        self.run_failing_call(mode="fail")
        self.run_failing_call(mode="json_is_error")
        self.run_failing_call(mode="broken_json", code="bad_output")
        self.assert_failing(3)

    def test_one_success_resets_the_count(self):
        self.fail_times(FAILING_THRESHOLD - 1)
        self.succeed()
        self.assert_ok(0)
        self.run_failing_call()
        self.assert_ok(1)

    def test_success_after_failing_makes_health_ok_again(self):
        self.fail_times(4)
        self.assert_failing(4)
        self.succeed()
        self.assert_ok(0)

    def test_truncated_answer_is_a_success(self):
        self.fail_times(2)
        self.set_mode("big_answer")
        status, payload = self.run_claude()
        self.assertEqual((status, payload["data"]["truncated"]), (200, True), payload)
        self.assert_ok(0)


class FailingHealthStillAcceptsRunsTest(ConsecutiveFailuresTestCase):
    def test_runs_are_accepted_and_reach_claude_while_failing(self):
        self.fail_times(FAILING_THRESHOLD)
        self.assert_failing(FAILING_THRESHOLD)
        self.clear_records()
        self.set_mode("json")
        status, payload = self.run_claude(request_id="after-fix-1")
        self.assertEqual(status, 200, f"헬스가 503 인 동안 호출을 막았다: {payload}")
        self.assertEqual(self.started_count(), 1, "헬스가 503 인 동안 claude 를 띄우지 않았다")
        self.assert_ok(0)

    def test_failures_while_failing_still_reach_claude(self):
        self.fail_times(FAILING_THRESHOLD)
        self.clear_records()
        self.run_failing_call(request_id="still-failing-1")
        self.assertEqual(self.started_count(), 1, "헬스가 503 인 동안 claude 를 띄우지 않았다")
        self.assert_failing(FAILING_THRESHOLD + 1)


class UncountedOutcomeTest(ConsecutiveFailuresTestCase):
    """claude 를 띄우지 않은 거절 · 시간 초과 · 띄웠는지 모르는 internal — 수가 그대로다(늘지도 0 이 되지도 않는다).

    두 번 실패한 뒤 그것을 끼우고 수가 2 그대로인지 본다: 세면 3(503), 0 으로 돌리면 0.
    """
    STARTING_FAILURES = FAILING_THRESHOLD - 1

    def setUp(self):
        super().setUp()
        self.fail_times(self.STARTING_FAILURES)

    def assert_unchanged(self, message):
        self.assertEqual(self.failures(), self.STARTING_FAILURES, message)
        # 그대로인 수에서 실패 한 번이면 503 — 0 으로 돌렸으면 여기서 200 이다
        self.run_failing_call(request_id="after-uncounted")
        self.assert_failing(self.STARTING_FAILURES + 1)

    def execute_on_ledger(self, statement):
        connection = sqlite3.connect(self.ledger_path)
        try:
            connection.executescript(statement)
            connection.commit()
        finally:
            connection.close()

    def test_unauthorized_is_not_counted(self):
        self.assert_error(self.run_claude(secret="wrong-secret"), 401, "unauthorized")
        self.assert_error(self.run_claude(secret=None), 401, "unauthorized")
        self.assert_unchanged("인증 실패가 수를 바꿨다")

    def test_bad_requests_are_not_counted(self):
        self.assert_error(self.run_claude(extra_fields={"model": "opus"}), 422, "unknown_field")
        self.assert_error(self.run_claude(purpose="no-such-purpose"), 422, "unknown_purpose")
        self.assert_error(self.run_claude(prompt="   "), 422, "empty_prompt")
        self.assert_error(self.run_claude(prompt="x" * 60_001), 422, "prompt_too_long")
        self.assert_error(self.run_claude(request_id="bad id!"), 422, "invalid_request_id")
        self.assert_error(self.json_request("GET", "/no-such-path"), 404, "not_found")
        status, _ = self.raw_request("POST", "/runs", b"", {CALL_SECRET_HEADER: TEST_CALL_SECRET})
        self.assertEqual(status, 411)
        self.assert_unchanged("잘못된 요청이 수를 바꿨다")

    def test_busy_is_not_counted(self):
        if os.path.exists(self.release_path):
            os.remove(self.release_path)
        self.set_mode("block")
        holder = {}
        first_thread = threading.Thread(target=lambda: holder.setdefault(
            "result", self.run_claude(request_id="blocked-1")))
        first_thread.start()
        try:
            self.wait_until(lambda: len(self.records()) == self.STARTING_FAILURES + 1, 5, "첫 요청이 claude 에 닿지 않았다")
            self.assert_error(self.run_claude(request_id="busy-1"), 429, "busy")
            self.assert_error(self.run_claude(request_id="busy-2"), 429, "busy")
            # 첫 호출이 아직 도는 동안에 본다 — 끝나면 성공이라 0 이 된다
            self.assertEqual(self.failures(), self.STARTING_FAILURES, "busy 가 수를 바꿨다")
        finally:
            open(self.release_path, "w").close()
            first_thread.join(10)
        self.assertEqual(holder["result"][0], 200)
        os.remove(self.release_path)
        self.assert_ok(0)

    def test_limit_reached_is_not_counted(self):
        self.set_limits(total={"per_day": 1000, "per_hour": self.STARTING_FAILURES}, chat=WIDE_LIMITS)
        self.assert_error(self.run_claude(), 429, "limit_reached")
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS)
        self.assert_unchanged("limit_reached 가 수를 바꿨다")

    def test_disabled_is_not_counted(self):
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS, enabled=False)
        self.assert_error(self.run_claude(), 429, "disabled")
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS, enabled=True)
        self.assert_unchanged("disabled 가 수를 바꿨다")

    def test_claude_unavailable_is_not_counted(self):
        os.chmod(self.fake_claude_path, 0o644)
        self.assert_error(self.run_claude(), 503, "claude_unavailable")
        os.chmod(self.fake_claude_path, 0o755)
        self.assert_unchanged("claude_unavailable 가 수를 바꿨다")

    def test_limits_unavailable_is_not_counted(self):
        self.execute_on_ledger("ALTER TABLE limits RENAME TO limits_moved_by_test;")
        self.assert_error(self.run_claude(), 503, "limits_unavailable")
        self.execute_on_ledger("ALTER TABLE limits_moved_by_test RENAME TO limits;")
        self.assert_unchanged("limits_unavailable 가 수를 바꿨다")

    def test_ledger_unavailable_is_not_counted(self):
        self.execute_on_ledger("CREATE TRIGGER block_calls BEFORE INSERT ON calls "
                               "BEGIN SELECT RAISE(ABORT, 'blocked by test'); END;")
        self.assert_error(self.run_claude(), 503, "ledger_unavailable")
        self.execute_on_ledger("DROP TRIGGER block_calls;")
        self.assert_unchanged("ledger_unavailable 가 수를 바꿨다")

    def test_timeout_is_not_counted(self):
        self.set_mode("sleep")
        self.assert_error(self.run_claude(request_id="timeout-1"), 504, "timeout")
        self.assert_unchanged("timeout 이 수를 바꿨다")

    def test_timeouts_alone_never_make_health_503(self):
        self.set_mode("sleep")
        for index in range(FAILING_THRESHOLD):
            self.assert_error(self.run_claude(request_id=f"timeout-{index}"), 504, "timeout")
        self.assert_ok(self.STARTING_FAILURES)

    def test_internal_launch_failure_is_not_counted(self):
        # 사전 검사는 지나지만 띄우지 못하는 claude — 해석기가 없는 shebang 으로 잠시 바꿔 둔다
        with open(self.fake_claude_path, encoding="utf-8") as fake_file:
            original = fake_file.read()
        with open(self.fake_claude_path, "w", encoding="utf-8") as fake_file:
            fake_file.write("#!/nonexistent-interpreter-for-test/python-missing\nprint('never runs')\n")
        try:
            with self.captured_output():
                self.assert_error(self.run_claude(request_id="internal-1"), 500, "internal")
        finally:
            with open(self.fake_claude_path, "w", encoding="utf-8") as fake_file:
                fake_file.write(original)
        self.assert_unchanged("internal 이 수를 바꿨다")


class TokenMissingIsNotCountedTest(ConsecutiveFailuresTestCase):
    def test_token_missing_is_not_counted(self):
        self.restart_server(oauth_token="")
        for _ in range(FAILING_THRESHOLD):
            self.assert_error(self.run_claude(), 503, "token_missing")
        status, payload = self.health()
        self.assertEqual((status, payload["status"], payload["consecutive_failures"]), (503, "token_missing", 0),
                         f"token_missing 을 이어지는 실패로 셌다: {payload}")


class ConnectionCutBeforeRunTest(ConsecutiveFailuresTestCase):
    DEADLINE_SECONDS = 1.0

    def test_connection_cut_before_the_body_is_not_counted(self):
        self.restart_server(request_deadline_seconds=self.DEADLINE_SECONDS)
        self.fail_times(2)
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            connection.sendall(b"POST /runs HTTP/1.1\r\nHost: runner\r\nContent-Type: application/json\r\n"
                               + f"{CALL_SECRET_HEADER}: {TEST_CALL_SECRET}\r\n".encode("ascii")
                               + b"Content-Length: 200\r\n\r\n{\"purpose\": \"chat\"")
            connection.settimeout(self.DEADLINE_SECONDS + 3)
            try:
                while connection.recv(65536):
                    pass
            except OSError:
                pass
        finally:
            connection.close()
        self.assertEqual(self.started_count(), 2, "다 받지 못한 요청이 claude 를 띄웠다")
        self.assert_ok(2)
        self.run_failing_call()
        self.assert_failing(3)


class ClientLeftDuringRunTest(ConsecutiveFailuresTestCase):
    """답을 쓰기 전에 호출하는 쪽이 떠나도 claude 가 끝난 결과대로 센다 — 실패는 claude 의 사실이다."""

    def leave_during_run(self, mode, request_id):
        if os.path.exists(self.release_path):
            os.remove(self.release_path)
        self.set_mode(mode)
        body = json.dumps({"purpose": "chat", "prompt": "hello", "request_id": request_id}).encode("utf-8")
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        records_before = len(self.records())
        try:
            connection.sendall(b"POST /runs HTTP/1.1\r\nHost: runner\r\nContent-Type: application/json\r\n"
                               + f"{CALL_SECRET_HEADER}: {TEST_CALL_SECRET}\r\n".encode("ascii")
                               + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            self.wait_until(lambda: len(self.records()) == records_before + 1, 5, "요청이 claude 에 닿지 않았다")
        finally:
            connection.close()
        with self.captured_output():
            open(self.release_path, "w").close()
            self.wait_until(lambda: {row["request_id"]: row["result"] for row in self.usage()["recent"]}
                            .get(request_id) not in (None, "running"), 10, "떠난 호출이 끝나지 않았다")
            # 장부를 고친 뒤 수를 고치는 차례일 수 있다 — 헬스가 따라올 틈을 준다
            time.sleep(0.2)
        os.remove(self.release_path)

    def test_failure_after_the_client_left_is_counted(self):
        self.fail_times(2)
        self.leave_during_run("block_fail", "left-failure-1")
        self.assert_failing(3)

    def test_success_after_the_client_left_resets(self):
        self.fail_times(2)
        self.leave_during_run("block", "left-success-1")
        self.assert_ok(0)


class InvalidAnswerIsNotCountedTest(ConsecutiveFailuresTestCase):
    def purposes_for_test(self):
        return {"chat": chat_purpose_for_tests(), "analysis": analysis_purpose_for_tests()}

    def test_invalid_answer_keeps_the_count(self):
        self.fail_times(2)
        self.set_raw_output(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                        "result": "not an analysis answer", "usage": {}}))
        self.assert_error(self.run_claude(purpose="analysis", request_id="invalid-answer-1"), 502, "invalid_answer")
        self.assertEqual(self.failures(), 2, "invalid_answer 가 수를 바꿨다(늘리지도 0 으로 돌리지도 않는다)")
        self.run_failing_call()
        self.assert_failing(3)


class HealthStatusOrderTest(ConsecutiveFailuresTestCase):
    """지금의 503 까닭이 claude_failing 보다 앞선다 — 수는 그 동안에도 칸에 보인다."""

    def test_ledger_unavailable_comes_before_claude_failing(self):
        self.fail_times(FAILING_THRESHOLD)
        with open(self.ledger_path, "r+b") as ledger_file:
            ledger_file.seek(SQLITE_WRITE_VERSION_OFFSET)
            original = ledger_file.read(1)
            ledger_file.seek(SQLITE_WRITE_VERSION_OFFSET)
            ledger_file.write(bytes([3]))
        try:
            self.assert_health(503, "ledger_unavailable", FAILING_THRESHOLD)
        finally:
            with open(self.ledger_path, "r+b") as ledger_file:
                ledger_file.seek(SQLITE_WRITE_VERSION_OFFSET)
                ledger_file.write(original)
        self.assert_failing(FAILING_THRESHOLD)

    def test_claude_unavailable_comes_before_claude_failing(self):
        self.fail_times(FAILING_THRESHOLD)
        os.chmod(self.fake_claude_path, 0o644)
        try:
            self.assert_health(503, "claude_unavailable", FAILING_THRESHOLD)
        finally:
            os.chmod(self.fake_claude_path, 0o755)
        self.assert_failing(FAILING_THRESHOLD)


class FailuresLiveInMemoryOnlyTest(ConsecutiveFailuresTestCase):
    def ledger_directory_files(self):
        return sorted(os.listdir(os.path.dirname(self.ledger_path)))

    def ledger_tables_and_columns(self):
        connection = sqlite3.connect(self.ledger_path)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            columns = {table: [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
                       for table in tables}
        finally:
            connection.close()
        return tables, columns

    def test_restart_resets_the_count(self):
        self.fail_times(FAILING_THRESHOLD + 1)
        self.assert_failing(FAILING_THRESHOLD + 1)
        self.restart_server()
        self.assert_ok(0)
        self.run_failing_call()
        self.assert_ok(1)

    def test_count_is_not_written_to_the_ledger_or_its_directory(self):
        self.succeed()
        tables_before, columns_before = self.ledger_tables_and_columns()
        files_allowed = {os.path.basename(self.ledger_path) + suffix for suffix in LEDGER_FILE_SUFFIXES}
        self.fail_times(FAILING_THRESHOLD + 1)
        self.assert_failing(FAILING_THRESHOLD + 1)
        self.assertEqual(self.ledger_tables_and_columns(), (tables_before, columns_before),
                         "이어지는 실패를 장부의 표 · 칸에 적었다")
        self.assertEqual(tables_before, LEDGER_TABLES)
        self.assertEqual(set(self.ledger_directory_files()) - files_allowed, set(),
                         f"장부 폴더에 다른 파일이 생겼다: {self.ledger_directory_files()}")
        # 헬스를 불러도 장부의 바이트는 그대로다
        before = self.ledger_bytes()
        for _ in range(3):
            self.assert_failing(FAILING_THRESHOLD + 1)
        self.assertEqual(self.ledger_bytes(), before, "헬스가 장부를 바꿨다")


class HealthCarriesNoClaudeOutputTest(ConsecutiveFailuresTestCase):
    def test_failing_health_has_no_token_or_claude_output(self):
        with self.captured_output():
            self.run_failing_call(mode="fail")
            self.run_failing_call(mode="json_is_error")
            self.run_failing_call(mode="fail_plain")
        status, payload = self.health()
        self.assertEqual(status, 503, payload)
        self.assertEqual(set(payload), HEALTH_KEYS, "claude_failing 의 헬스에 정하지 않은 칸이 있다")
        text = json.dumps(payload, ensure_ascii=False)
        for leaked in CLAUDE_OUTPUT_TEXTS + ("ANSWER-MARKER", "hello"):
            self.assertNotIn(leaked, text, f"헬스에 claude 의 출력 · 토큰 · 프롬프트가 있다({leaked})")
        self.assertNotIn(TEST_TOKEN[:8], text)


class TransitionLogTest(ConsecutiveFailuresTestCase):
    def run_sequence(self, steps):
        """steps: (요청 ID, "fail" | "succeed" | "reject") — 붙잡은 표준 출력을 돌려준다."""
        with self.captured_output() as (standard_output, _):
            for request_id, step in steps:
                if step == "fail":
                    self.run_failing_call(request_id=request_id)
                elif step == "succeed":
                    self.succeed(request_id=request_id)
                else:
                    self.assert_error(self.run_claude(request_id=request_id, purpose="no-such-purpose"),
                                      422, "unknown_purpose")
                self.health()
        return standard_output.getvalue()

    def test_lines_only_when_the_state_changes(self):
        steps = ([(f"f{index}", "fail") for index in range(1, 6)] + [("s1", "succeed")]
                 + [("f6", "fail"), ("f7", "fail"), ("s2", "succeed")]
                 + [("f8", "fail"), ("r1", "reject"), ("f9", "fail"), ("f10", "fail"), ("f11", "fail")])
        output = self.run_sequence(steps)
        self.assertEqual(self.health_lines(output), [
            "f3:claude-runner:health claude_failing consecutive_failures=3",
            "s1:claude-runner:health recovered after=5",
            "f10:claude-runner:health claude_failing consecutive_failures=3",
        ], "상태가 바뀔 때만 한 줄씩이어야 한다")

    def test_health_line_follows_the_run_line_of_that_call(self):
        output = self.run_sequence([("a1", "fail"), ("a2", "fail"), ("a3", "fail"), ("b1", "succeed")])
        lines = output.splitlines()
        for request_id in ("a3", "b1"):
            run_index = next(index for index, line in enumerate(lines)
                             if line.startswith(f"{request_id}:claude-runner:run "))
            health_index = next(index for index, line in enumerate(lines)
                                if line.startswith(f"{request_id}:claude-runner:health "))
            self.assertGreater(health_index, run_index, f"{request_id} 의 health 줄이 run 줄보다 앞선다: {lines}")

    def test_no_health_line_without_reaching_three(self):
        output = self.run_sequence([("c1", "fail"), ("c2", "fail"), ("c3", "succeed"), ("c4", "fail")])
        self.assertEqual(self.health_lines(output), [], "3 에 닿지 않았는데 health 줄이 있다")

    def test_health_requests_write_no_lines(self):
        with self.captured_output():
            self.fail_times(FAILING_THRESHOLD)
        with self.captured_output() as (standard_output, _):
            for _ in range(5):
                self.assert_failing(FAILING_THRESHOLD)
        self.assertEqual(standard_output.getvalue(), "", "헬스를 부를 때 로그 줄을 남겼다")

    def test_health_lines_carry_no_token_or_claude_output(self):
        with self.captured_output() as (standard_output, standard_error):
            for index, mode in enumerate(("fail", "json_is_error", "fail_plain")):
                self.run_failing_call(request_id=f"leak-{index}", mode=mode)
            self.succeed(request_id="leak-recover")
        lines = self.health_lines(standard_output.getvalue())
        self.assertEqual(len(lines), 2, lines)
        for line in lines:
            for leaked in CLAUDE_OUTPUT_TEXTS + ("ANSWER-MARKER", "hello"):
                self.assertNotIn(leaked, line, f"health 줄에 claude 의 출력 · 토큰 · 프롬프트가 있다({leaked})")
        for leaked in (TEST_TOKEN, STDERR_MARKER):
            self.assertNotIn(leaked, standard_output.getvalue() + standard_error.getvalue())


class HealthDuringRunsTest(ConsecutiveFailuresTestCase):
    """헬스를 세게 부르면서 실패 · 성공을 번갈아 — 헬스가 본 상태와 수가 늘 서로 맞고, 바뀐 줄은 바뀐 수만큼이다."""
    HEALTH_THREADS = 4
    CYCLES = 4

    def test_health_is_consistent_while_runs_change_the_count(self):
        stop = threading.Event()
        observed = []
        observed_lock = threading.Lock()
        errors = []

        def hammer():
            while not stop.is_set():
                try:
                    status, payload = self.health()
                except Exception as error:      # 헬스가 답하지 못한 것도 실패로 모은다
                    errors.append(repr(error))
                    continue
                with observed_lock:
                    observed.append((status, payload))

        threads = [threading.Thread(target=hammer) for _ in range(self.HEALTH_THREADS)]
        with self.captured_output() as (standard_output, _):
            for thread in threads:
                thread.start()
            try:
                for cycle in range(self.CYCLES):
                    self.fail_times(FAILING_THRESHOLD, prefix=f"cycle-{cycle}")
                    self.succeed(request_id=f"cycle-{cycle}-success")
            finally:
                stop.set()
                for thread in threads:
                    thread.join(10)
        self.assertEqual(errors, [], "헬스가 답하지 못했다")
        self.assertGreater(len(observed), self.CYCLES * 4, "헬스를 충분히 부르지 못했다")
        seen_counts = set()
        for status, payload in observed:
            count = payload.get("consecutive_failures")
            seen_counts.add(count)
            self.assertIn(count, range(0, FAILING_THRESHOLD + 1), f"있을 수 없는 수: {payload}")
            failing = count >= FAILING_THRESHOLD
            self.assertEqual((status, payload["status"]), (503, "claude_failing") if failing else (200, "ok"),
                             f"헬스의 상태와 수가 서로 맞지 않는다: {status} {payload}")
        self.assertIn(FAILING_THRESHOLD, seen_counts, "헬스가 503 인 때를 한 번도 보지 못했다")
        lines = self.health_lines(standard_output.getvalue())
        self.assertEqual(len([line for line in lines if " claude_failing " in line]), self.CYCLES, lines)
        self.assertEqual(len([line for line in lines if " recovered " in line]), self.CYCLES, lines)
        self.assertNotIn("internal_error", standard_output.getvalue())
        self.assertNotIn("handler_error", standard_output.getvalue())
        self.assert_ok(0)
