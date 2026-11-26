"""동시에 한 건(둘째는 기다리지 않고 429 busy) · 헬스(인증 없이 · claude 를 부르지 않고 · 토큰은 있다/없다만).

헬스는 장부를 읽기만 하지 않고 쓸 수 있는지까지 본다(쓰기를 시험하고 되돌린다 — 호출의 줄은 남기지 않는다).
상태의 차례: ledger_unavailable → claude_unavailable → token_missing → ok.
"""
import json
import os
import sqlite3
import threading

from tests.runner_test_case import TEST_TOKEN, RunnerTestCase

HEALTH_KEYS = {"status", "ledger_readable", "ledger_writable", "claude_available", "token_configured",
               "running", "enabled", "consecutive_failures"}
# SQLite 파일 머리의 "쓰기 판" 바이트(오프셋 18) — 2 보다 크면 SQLite 는 그 파일을 읽기만 한다(소유자 · root 무관)
SQLITE_WRITE_VERSION_OFFSET = 18


def make_ledger_read_only(ledger_path):
    with open(ledger_path, "r+b") as ledger_file:
        ledger_file.seek(SQLITE_WRITE_VERSION_OFFSET)
        ledger_file.write(bytes([3]))


class BlockedRunMixin:
    def start_blocked_run(self):
        """한 건을 claude 안에서 멈춰 둔다 — 풀 때까지."""
        self.set_mode("block")
        first_result = {}

        def first_request():
            first_result["value"] = self.run_claude("first", request_id="first-run")

        first_thread = threading.Thread(target=first_request)
        first_thread.start()
        self.wait_until(lambda: len(self.records()) == 1, 5, "첫 요청이 claude 에 닿지 않았다")
        return first_thread, first_result

    def release(self, first_thread):
        open(self.release_path, "w").close()
        first_thread.join(10)


class ConcurrencyTest(BlockedRunMixin, RunnerTestCase):
    def test_second_request_while_running_is_429_busy(self):
        first_thread, first_result = self.start_blocked_run()
        second = self.run_claude("second")
        self.release(first_thread)
        self.assert_error(second, 429, "busy")
        status, payload = first_result["value"]
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], "released")
        self.assertEqual(self.started_count(), 1, "둘째 요청이 claude 를 띄웠다")

    def test_many_simultaneous_requests_never_run_claude_twice(self):
        first_thread, _ = self.start_blocked_run()
        results = []

        def other_request(index):
            results.append(self.run_claude(f"other {index}"))

        others = [threading.Thread(target=other_request, args=(index,)) for index in range(5)]
        for thread in others:
            thread.start()
        for thread in others:
            thread.join(10)
        self.release(first_thread)
        self.assertEqual(sorted(status for status, _ in results), [429] * 5)
        self.assertEqual(self.started_count(), 1)
        self.assertTrue(all(entry["running_at_start"] == 1 for entry in self.records()), "claude 가 동시에 둘 떴다")

    def test_busy_requests_are_not_counted(self):
        first_thread, _ = self.start_blocked_run()
        self.assert_error(self.run_claude("second"), 429, "busy")
        self.release(first_thread)
        self.assertEqual(self.usage()["total"]["today"], 1)

    def test_back_to_back_requests_are_never_busy(self):
        # 자리는 응답을 보내기 전에 놓는다 — 바로 이은 요청이 429 를 받지 않는다(다시 부르지 않고)
        statuses = [self.run_claude(f"sequential {index}")[0] for index in range(15)]
        self.assertEqual(statuses, [200] * 15)


class HealthTest(BlockedRunMixin, RunnerTestCase):
    def test_health_needs_no_secret_and_does_not_call_claude(self):
        status, payload = self.health()
        self.assertEqual(status, 200, payload)
        self.assertEqual(set(payload), HEALTH_KEYS, "헬스의 칸이 정한 것과 다르다(토큰의 길이 등을 내면 안 된다)")
        self.assertEqual(payload, {"status": "ok", "ledger_readable": True, "ledger_writable": True,
                                   "claude_available": True, "token_configured": True,
                                   "running": False, "enabled": True, "consecutive_failures": 0})
        self.assertEqual(self.started_count(), 0, "헬스가 claude 를 불렀다")

    def test_health_shows_token_presence_only(self):
        text = json.dumps(self.health()[1])
        self.assertNotIn(TEST_TOKEN, text)
        self.assertNotIn(str(len(TEST_TOKEN)), text, "헬스에 토큰의 길이로 읽히는 수가 있다")
        self.assertNotIn(TEST_TOKEN[:8], text)

    def test_missing_token_is_shown_in_health_and_runs_are_503(self):
        self.restart_server(oauth_token="")
        status, payload = self.health()
        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "token_missing")
        self.assertIs(payload["token_configured"], False)
        self.assert_error(self.run_claude(), 503, "token_missing")
        self.assertEqual(self.started_count(), 0, "토큰이 없는데 claude 를 띄웠다")
        self.assertEqual(self.usage()["total"]["today"], 0, "토큰이 없어 부르지 않은 것을 셌다")

    def test_health_answers_while_a_run_is_in_progress(self):
        first_thread, _ = self.start_blocked_run()
        status, payload = self.health()
        self.release(first_thread)
        self.assertEqual(status, 200, payload)
        self.assertIs(payload["running"], True)

    def test_health_shows_disabled(self):
        self.set_limits(total={"per_day": 5, "per_hour": 5}, chat={"per_day": 5, "per_hour": 5}, enabled=False)
        self.assertIs(self.health()[1]["enabled"], False)

    def test_unreadable_ledger_is_shown_in_health(self):
        with open(self.ledger_path, "r+b") as ledger_file:
            ledger_file.write(b"this is not a sqlite database at all " * 200)
        status, payload = self.health()
        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "ledger_unavailable")
        self.assertIs(payload["ledger_readable"], False)
        self.assertIs(payload["ledger_writable"], False, "읽지도 못하는 장부를 쓸 수 있다고 답했다")
        self.assertIsNone(payload["enabled"], "장부를 읽지 못했는데 켬/끔을 안다고 답했다")

    def test_readable_but_unwritable_ledger_is_503_in_health(self):
        make_ledger_read_only(self.ledger_path)
        status, payload = self.health()
        self.assertEqual(status, 503, f"쓸 수 없는 장부인데 헬스가 503 이 아니다: {payload}")
        self.assertEqual(payload["status"], "ledger_unavailable")
        self.assertIs(payload["ledger_readable"], True)
        self.assertIs(payload["ledger_writable"], False)
        self.assertIs(payload["enabled"], True, "읽을 수 있는 장부의 켬/끔을 답하지 않았다")

    def test_unwritable_ledger_closes_runs_without_claude(self):
        make_ledger_read_only(self.ledger_path)
        self.assert_error(self.run_claude(), 503, "ledger_unavailable")
        self.assertEqual(self.started_count(), 0, "장부에 쓸 수 없는데 claude 를 띄웠다")

    def test_ledger_status_comes_before_claude_and_token(self):
        self.restart_server(claude_path=self.fake_claude_path + "-missing", oauth_token="")
        make_ledger_read_only(self.ledger_path)
        self.assertEqual(self.health()[1]["status"], "ledger_unavailable")

    def test_claude_status_comes_before_token(self):
        self.restart_server(claude_path=self.fake_claude_path + "-missing", oauth_token="")
        status, payload = self.health()
        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "claude_unavailable")
        self.assertIs(payload["token_configured"], False)

    def test_health_does_not_write_to_ledger(self):
        # 쓰기를 시험해도 남기지 않는다 — 호출의 줄도, 상한 · 켬/끔의 값도 그대로다
        before = self.usage()["recent"]
        limits_before = self.settings_request("GET", "/limits")[1]
        for _ in range(3):
            self.assertEqual(self.health()[0], 200)
        self.assertEqual(self.usage()["recent"], before)
        self.assertEqual(self.settings_request("GET", "/limits")[1], limits_before)
        connection = sqlite3.connect(self.ledger_path)
        try:
            count = connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 0)
        self.assertTrue(os.path.exists(self.ledger_path))
