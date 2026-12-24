"""사용량 장부(SQLite 파일) — 호출마다 한 줄, 내용은 저장하지 않음, 다시 떠도 남음, 쓰지 못하면 부르지 않음.

GET /usage(설정용 비밀값): 오늘(서울 자정부터) · 최근 60분 · 용도별 건수와 상한 · 최근 호출 목록.
세는 결과: running · succeeded · failed · timed_out · interrupted. 세지 않는 결과: limit_reached · disabled ·
claude_unavailable. 세는 창에는 위쪽 경계(<= 지금)가 있다 — 시계가 뒤로 가 미래 시각이 된 줄은 그 시각이 올 때까지 세지 않는다.
다시 뜰 때 남은 running 줄은 interrupted 로 고치고(그대로 센다), 임시 폴더 뿌리의 claude-runner-* 폴더를 지운다.
"""
import os
import signal
import sqlite3
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.runner_test_case import (
    DEFAULT_START, FAKE_USAGE, SEOUL, TEST_CALL_SECRET, TEST_SETTINGS_SECRET, TEST_TOKEN, RunnerTestCase,
    process_state,
)

RECENT_KEYS = {"started_at", "request_id", "purpose", "result", "duration_ms", "usage"}


class LedgerRecordTest(RunnerTestCase):
    def test_each_result_is_recorded_once(self):
        expected = []
        for mode, result in (("json", "succeeded"), ("fail", "failed"), ("sleep", "timed_out"),
                             ("broken_json", "failed")):
            self.set_mode(mode)
            request_id = f"ledger-{mode.replace('_', '-')}"
            self.run_claude(request_id=request_id)
            expected.append((request_id, result))
        recent = self.usage()["recent"]
        self.assertEqual([(row["request_id"], row["result"]) for row in reversed(recent)], expected,
                         "장부의 최근 목록(새것이 앞)이 부른 차례 · 결과와 다르다")
        for row in recent:
            self.assertEqual(set(row), RECENT_KEYS)
            self.assertEqual(row["purpose"], "chat")
            self.assertIsInstance(row["duration_ms"], int)

    def test_usage_numbers_are_recorded_and_null_when_unknown(self):
        self.run_claude(request_id="usage-known")
        self.set_mode("json_without_usage")
        self.run_claude(request_id="usage-unknown")
        rows = {row["request_id"]: row for row in self.usage()["recent"]}
        self.assertEqual(rows["usage-known"]["usage"], FAKE_USAGE)
        self.assertIsNone(rows["usage-unknown"]["usage"])

    def test_started_at_is_the_clock_time_in_seoul(self):
        self.run_claude(request_id="time-1")
        row = self.usage()["recent"][0]
        self.assertEqual(row["started_at"], "2026-11-25T12:00:00+09:00")

    def test_exception_after_ledger_write_is_recorded_as_failed(self):
        with mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed")):
            self.assert_error(self.run_claude(request_id="exception-1"), 500, "internal")
        row = self.usage()["recent"][0]
        self.assertEqual((row["request_id"], row["result"]), ("exception-1", "failed"))
        self.assertEqual(self.usage()["total"]["today"], 1)

    def test_prompt_answer_and_secrets_are_not_stored(self):
        prompt_marker = "PROMPT-MARKER-9c1e 공부 노트 문서 본문"
        self.run_claude(prompt=prompt_marker, request_id="content-1")
        self.set_mode("fail")
        self.run_claude(prompt=prompt_marker, request_id="content-2")
        content = self.ledger_bytes()
        self.assertGreater(len(content), 0, "장부 파일이 없다")
        for marker in ("PROMPT-MARKER-9c1e", "공부 노트 문서 본문", "ANSWER-MARKER-4d2e", "STDERR-LEAK-MARKER",
                       TEST_TOKEN, TEST_CALL_SECRET, TEST_SETTINGS_SECRET):
            self.assertEqual(content.count(marker.encode("utf-8")), 0, f"장부 파일의 바이트에 {marker!r} 가 있다")

    def test_ledger_survives_restart(self):
        self.run_claude(request_id="before-restart-1")
        self.run_claude(request_id="before-restart-2")
        self.restart_server()
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 2)
        self.assertEqual({row["request_id"] for row in usage["recent"]}, {"before-restart-1", "before-restart-2"})


class UsageViewTest(RunnerTestCase):
    raise_limits_in_setup = False

    def test_usage_view_shape_with_defaults(self):
        usage = self.usage()
        self.assertEqual(usage["now"], "2026-11-25T12:00:00+09:00")
        self.assertEqual(usage["day_started_at"], "2026-11-25T00:00:00+09:00")
        self.assertIs(usage["enabled"], True)
        self.assertEqual(usage["total"], {"today": 0, "last_hour": 0, "per_day": 435, "per_hour": 107})
        self.assertEqual(usage["purposes"], {"chat": {"today": 0, "last_hour": 0, "per_day": 30, "per_hour": 10}})
        self.assertEqual(usage["recent"], [])

    def test_today_follows_seoul_midnight_and_last_hour_is_sixty_minutes(self):
        self.clock.set(datetime(2026, 11, 25, 23, 50, 0, tzinfo=SEOUL))
        self.run_claude(request_id="late-1")
        self.clock.advance(minutes=20)       # 서울 26일 00:10 — 날이 바뀜, 20분 전 호출은 최근 60분 안
        usage = self.usage()
        self.assertEqual(usage["day_started_at"], "2026-11-26T00:00:00+09:00")
        self.assertEqual(usage["total"]["today"], 0)
        self.assertEqual(usage["total"]["last_hour"], 1)

    def test_utc_clock_is_read_in_seoul(self):
        # 시계가 UTC 로 시각을 내도 날의 경계는 서울 자정이다 — UTC 15:00 = 서울 자정
        self.clock.set(datetime(2026, 11, 25, 14, 59, 0, tzinfo=timezone.utc))
        self.run_claude(request_id="utc-1")
        self.clock.set(datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc))
        usage = self.usage()
        self.assertEqual(usage["day_started_at"], "2026-11-26T00:00:00+09:00")
        self.assertEqual(usage["total"]["today"], 0)

    def test_limit_rejections_are_listed_but_not_counted(self):
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat={"per_day": 1, "per_hour": 1})
        self.run_claude(request_id="counted-1")
        self.assert_error(self.run_claude(request_id="rejected-1"), 429, "limit_reached")
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 1)
        self.assertEqual(usage["purposes"]["chat"]["today"], 1)
        results = {row["request_id"]: row["result"] for row in usage["recent"]}
        self.assertEqual(results, {"counted-1": "succeeded", "rejected-1": "limit_reached"})


class LedgerFailureTest(RunnerTestCase):
    """장부에 쓰지 못하거나 상한을 읽지 못하면 claude 를 부르지 않는다(닫힌 쪽)."""

    def execute_on_ledger(self, statement):
        connection = sqlite3.connect(self.ledger_path)
        try:
            connection.executescript(statement)
            connection.commit()
        finally:
            connection.close()

    def test_unwritable_call_record_means_no_claude(self):
        self.execute_on_ledger("CREATE TRIGGER block_calls BEFORE INSERT ON calls "
                               "BEGIN SELECT RAISE(ABORT, 'blocked by test'); END;")
        self.assert_error(self.run_claude(), 503, "ledger_unavailable")
        self.assertEqual(self.started_count(), 0, "장부에 쓰지 못했는데 claude 를 띄웠다")

    def test_unreadable_limits_mean_no_claude(self):
        for table in ("limits", "limit_settings"):
            with self.subTest(table=table):
                self.execute_on_ledger(f"ALTER TABLE {table} RENAME TO {table}_moved_by_test;")
                self.assert_error(self.run_claude(), 503, "limits_unavailable")
                self.assertEqual(self.started_count(), 0, f"{table} 를 읽지 못했는데 claude 를 띄웠다")
                self.execute_on_ledger(f"ALTER TABLE {table}_moved_by_test RENAME TO {table};")

    def test_corrupted_ledger_file_means_no_claude(self):
        with open(self.ledger_path, "r+b") as ledger_file:
            ledger_file.write(b"this is not a sqlite database at all " * 200)
        status, payload = self.run_claude()
        self.assertEqual(status, 503, payload)
        self.assertIn(payload["error"]["code"], ("ledger_unavailable", "limits_unavailable"))
        self.assertEqual(self.started_count(), 0, "장부가 깨졌는데 claude 를 띄웠다")

    def test_usage_view_reports_unreadable_ledger_as_503(self):
        with open(self.ledger_path, "r+b") as ledger_file:
            ledger_file.write(b"this is not a sqlite database at all " * 200)
        self.assert_error(self.settings_request("GET", "/usage"), 503, "ledger_unavailable")


class LedgerTimeWindowBoundaryTest(RunnerTestCase):
    def test_call_exactly_sixty_minutes_old_is_out_of_last_hour(self):
        self.run_claude(request_id="old-1")
        self.clock.advance(minutes=59, seconds=59)
        self.assertEqual(self.usage()["total"]["last_hour"], 1)
        self.clock.advance(seconds=1)
        self.assertEqual(self.usage()["total"]["last_hour"], 0)

    def test_day_boundary_moment(self):
        self.clock.set(datetime(2026, 11, 25, 23, 59, 59, tzinfo=SEOUL))
        self.run_claude(request_id="before-midnight")
        self.assertEqual(self.usage()["total"]["today"], 1)
        self.clock.set(datetime(2026, 11, 26, 0, 0, 0, tzinfo=SEOUL))
        self.assertEqual(self.usage()["total"]["today"], 0)


class LeftoverOnRestartTest(RunnerTestCase):
    """다시 뜰 때 — 끝나지 못한 running 줄은 interrupted(센다) · 남은 claude-runner-* 임시 폴더는 지운다."""

    def insert_running_row(self, request_id, moment):
        connection = sqlite3.connect(self.ledger_path)
        try:
            with connection:
                connection.execute(
                    "INSERT INTO calls (started_epoch, started_at, request_id, purpose, result, duration_ms) "
                    "VALUES (?, ?, ?, 'chat', 'running', 0)",
                    (moment.timestamp(), moment.astimezone(SEOUL).isoformat(timespec="seconds"), request_id))
        finally:
            connection.close()

    def make_leftover_directories(self):
        leftover = os.path.join(self.runner_temp_root, "claude-runner-leftover1")
        os.mkdir(leftover)
        with open(os.path.join(leftover, "inside.txt"), "w", encoding="utf-8") as inside_file:
            inside_file.write("left by a killed call")
        other = os.path.join(self.runner_temp_root, "other-leftover")
        os.mkdir(other)
        return leftover, other

    def test_running_row_becomes_interrupted_and_is_still_counted(self):
        self.insert_running_row("left-running-1", DEFAULT_START - timedelta(minutes=5))
        self.restart_server()
        usage = self.usage()
        rows = {row["request_id"]: row["result"] for row in usage["recent"]}
        self.assertEqual(rows, {"left-running-1": "interrupted"}, "다시 뜬 뒤 남은 running 줄이 interrupted 가 아니다")
        self.assertEqual((usage["total"]["today"], usage["total"]["last_hour"]), (1, 1),
                         "끊긴 호출을 건수에서 뺐다(구독 한도를 썼을 수 있다)")
        self.assertEqual(usage["purposes"]["chat"]["today"], 1)

    def test_interrupted_row_still_uses_up_the_limit(self):
        self.set_limits(total={"per_day": 100, "per_hour": 1}, chat={"per_day": 100, "per_hour": 100})
        self.insert_running_row("left-running-2", DEFAULT_START - timedelta(minutes=5))
        self.restart_server()
        result = self.run_claude()
        self.assert_error(result, 429, "limit_reached")
        self.assertEqual((result[1]["error"]["scope"], result[1]["error"]["window"]), ("total", "hour"))

    def test_health_is_not_running_after_restart(self):
        self.insert_running_row("left-running-3", DEFAULT_START - timedelta(minutes=5))
        self.restart_server()
        status, payload = self.health()
        self.assertEqual(status, 200, payload)
        self.assertIs(payload["running"], False)
        self.assertNotIn("running", [row["result"] for row in self.usage()["recent"]])

    def test_leftover_temporary_directories_are_removed_and_others_kept(self):
        leftover, other = self.make_leftover_directories()
        self.restart_server()
        self.assertFalse(os.path.exists(leftover), "다시 뜬 뒤에도 claude-runner-* 임시 폴더가 남아 있다")
        self.assertTrue(os.path.isdir(other), "다른 이름의 폴더까지 지웠다")


class KilledRunnerRestartTest(RunnerTestCase):
    """도는 중에 실행 자리가 kill -9 로 죽은 뒤 다시 뜨면 — 그 호출은 interrupted 로 남고 그 작업 폴더는 지워진다."""

    def test_call_cut_by_kill_is_interrupted_after_restart(self):
        server_process = self.use_runner_process()
        self.set_mode("block")
        request_thread = threading.Thread(target=self.request_ignoring_errors, args=("killed-run-1",), daemon=True)
        request_thread.start()
        self.wait_until(lambda: len(self.records()) == 1, 5, "요청이 claude 에 닿지 않았다")
        claude_entry = self.records()[0]
        server_process.kill()
        request_thread.join(10)
        # 거둘 쪽이 사라진 가짜를 끝낸다 — 그 작업 폴더는 남는다
        os.kill(claude_entry["pid"], signal.SIGKILL)
        self.wait_until(lambda: process_state(claude_entry["pid"]) in (None, "Z"), 3, "가짜 claude 가 끝나지 않았다")
        self.assertTrue(os.path.isdir(claude_entry["cwd"]), "준비가 틀렸다: 죽은 호출의 작업 폴더가 이미 없다")

        server_process.start()
        self.port = server_process.port
        usage = self.usage()
        rows = {row["request_id"]: row["result"] for row in usage["recent"]}
        self.assertEqual(rows.get("killed-run-1"), "interrupted", f"죽기 전의 호출이 interrupted 가 아니다: {rows}")
        self.assertEqual(usage["total"]["today"], 1, "끊긴 호출을 건수에서 뺐다")
        self.assertIs(self.health()[1]["running"], False)
        self.assertFalse(os.path.exists(claude_entry["cwd"]), "죽은 호출의 claude-runner-* 작업 폴더가 남아 있다")

    def request_ignoring_errors(self, request_id):
        try:
            self.run_claude(request_id=request_id)
        except (OSError, ValueError):
            pass   # 실행 자리가 응답 전에 죽는다 — 이 요청의 응답은 보지 않는다


class FutureRowTest(RunnerTestCase):
    """시계가 뒤로 가면 앞서 적은 줄이 '미래'가 된다 — 그 줄은 그 시각이 올 때까지 세지 않는다(창의 위쪽 경계 <= 지금)."""

    FUTURE = DEFAULT_START + timedelta(minutes=30)

    def record_call_in_the_future(self):
        self.clock.set(self.FUTURE)
        self.assertEqual(self.run_claude(request_id="future-1")[0], 200)
        self.clock.set(DEFAULT_START)

    def counts(self):
        usage = self.usage()
        return (usage["total"]["today"], usage["total"]["last_hour"],
                usage["purposes"]["chat"]["today"], usage["purposes"]["chat"]["last_hour"])

    def test_future_row_is_not_counted_now(self):
        self.record_call_in_the_future()
        self.assertEqual(self.counts(), (0, 0, 0, 0), "아직 오지 않은 시각의 줄을 오늘 · 최근 한 시간에 셌다")

    def test_future_row_is_counted_from_its_own_moment(self):
        self.record_call_in_the_future()
        self.clock.set(self.FUTURE - timedelta(seconds=1))
        self.assertEqual(self.counts(), (0, 0, 0, 0), "그 시각 1초 전에 셌다")
        self.clock.set(self.FUTURE)
        self.assertEqual(self.counts(), (1, 1, 1, 1), "시계가 그 시각에 닿았는데 세지 않는다")

    def test_future_row_does_not_use_up_the_limit_now(self):
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat={"per_day": 1, "per_hour": 1})
        self.record_call_in_the_future()
        status, payload = self.run_claude(request_id="now-1")
        self.assertEqual(status, 200, f"미래 시각의 줄이 지금의 상한을 썼다: {payload}")
