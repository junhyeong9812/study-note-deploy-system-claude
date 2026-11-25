"""동시에 한 건(둘째는 기다리지 않고 429 busy) · 헬스(인증 없이 · claude 를 부르지 않고 · 토큰은 있다/없다만)."""
import json
import os
import sqlite3
import threading

from tests.runner_test_case import TEST_TOKEN, RunnerTestCase

HEALTH_KEYS = {"status", "ledger_readable", "token_configured", "running", "enabled"}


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
        self.assertEqual(payload, {"status": "ok", "ledger_readable": True, "token_configured": True,
                                   "running": False, "enabled": True})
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
        self.assertIsNone(payload["enabled"], "장부를 읽지 못했는데 켬/끔을 안다고 답했다")

    def test_health_does_not_write_to_ledger(self):
        before = self.usage()["recent"]
        for _ in range(3):
            self.health()
        self.assertEqual(self.usage()["recent"], before)
        connection = sqlite3.connect(self.ledger_path)
        try:
            count = connection.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 0)
        self.assertTrue(os.path.exists(self.ledger_path))
