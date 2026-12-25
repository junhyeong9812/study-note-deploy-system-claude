"""용도 grading(학습 흐름의 채점 제안) — 채팅과 같은 값으로 claude 를 부르되 한도는 따로 넓다.

- 용도 표: 모델 sonnet · 시간 상한 120초 · 프롬프트 6만 자 · 답 2만 자 · 출력 꼴 json(글의 답 — chat 과 같은 응답 꼴
  `text` · `truncated`, 답의 스키마 없음). 인자는 chat 의 고정 인자 그대로.
- 한도: 처음 만든 장부는 전체 하루 435 · 시간당 107, chat · analysis 는 30 · 10 그대로, grading 은 300 · 60.
- 이미 있는 장부(전체 · chat · analysis 의 줄만)로 뜨면 grading 의 줄만 기본값으로 한 번 더한다 — 이미 있는 줄
  (전체의 값 포함)과 켬/끔 · 바꾼 사람 · 시각은 그대로(운영의 전체 상한은 사람이 PUT /limits 로 바꾼다).
- grading 의 호출은 전체와 grading 의 몫에서 센다(chat 의 몫은 세지 않는다 — 그 반대도).
- PUT /limits 는 grading 을 받고, grading 이 빠진 문서는 지금 규칙대로 422 invalid_limits.
"""
import dataclasses
import re
import sqlite3
import threading

from tests.runner_test_case import (
    EXPECTED_CHAT_ARGUMENTS, FAKE_ANSWER, FAKE_USAGE, WIDE_LIMITS, RunnerTestCase, analysis_purpose_for_tests,
    chat_purpose_for_tests,
)

CHAT_DATA_KEYS = {"text", "purpose", "request_id", "duration_ms", "usage", "truncated"}
ADMIN_PURPOSE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
CHAT_DEFAULT = {"per_day": 30, "per_hour": 10}
ANALYSIS_DEFAULT = {"per_day": 30, "per_hour": 10}
GRADING_DEFAULT = {"per_day": 300, "per_hour": 60}
ROADMAP_DEFAULT = {"per_day": 40, "per_hour": 15}
PRACTICE_REVIEW_DEFAULT = {"per_day": 30, "per_hour": 10}
FIX_DEFAULT = {"per_day": 5, "per_hour": 2}
TOTAL_DEFAULT = {"per_day": 435, "per_hour": 107}


def grading_purpose_for_tests(timeout_seconds=2.0):
    """테스트가 쓰는 grading 용도 — 실행 자리의 용도 표의 값 그대로에 시간 상한만 짧게."""
    from runner.purposes import PURPOSES
    return dataclasses.replace(PURPOSES["grading"], timeout_seconds=timeout_seconds)


def three_purposes_for_tests():
    return {"chat": chat_purpose_for_tests(), "analysis": analysis_purpose_for_tests(),
            "grading": grading_purpose_for_tests()}


class GradingTestCase(RunnerTestCase):
    def purposes_for_test(self):
        return three_purposes_for_tests()

    def grade(self, prompt="채점할 답", request_id=None):
        return self.run_claude(prompt=prompt, purpose="grading", request_id=request_id)

    def limit_rows(self):
        connection = sqlite3.connect(self.ledger_path)
        try:
            return connection.execute("SELECT scope, per_day, per_hour FROM limits ORDER BY scope").fetchall()
        finally:
            connection.close()

    def get_limits(self):
        status, payload = self.settings_request("GET", "/limits")
        self.assertEqual(status, 200, f"GET /limits 가 200 이 아니다: {payload}")
        return payload["data"]


# --- 1. 용도 표와 /runs ---
class GradingPurposeTableTest(RunnerTestCase):
    """실행 자리의 용도 표 그대로(시간 상한 120초) 띄운다."""
    use_real_purposes = True

    def test_grading_purpose_values(self):
        from runner.purposes import PURPOSES, Purpose
        self.assertIn("grading", PURPOSES, "용도 표에 grading 이 없다")
        self.assertEqual(PURPOSES["grading"], Purpose(name="grading", model="sonnet", timeout_seconds=120,
                                                      max_prompt_characters=60_000, max_answer_characters=20_000,
                                                      output_format="json"),
                         "grading 은 chat 과 같은 값(sonnet · 120초 · 6만 자 · 2만 자 · json · 스키마 없음)이어야 한다")

    def test_grading_differs_from_chat_only_in_its_name(self):
        from runner.purposes import PURPOSES
        self.assertEqual(dataclasses.replace(PURPOSES["grading"], name="chat"), PURPOSES["chat"])

    def test_grading_run_answers_in_the_chat_shape_with_the_chat_arguments(self):
        status, payload = self.run_claude(prompt="채점할 답", purpose="grading", request_id="grading-shape-1")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(set(data), CHAT_DATA_KEYS, "grading 의 응답 칸이 chat 의 꼴(text · truncated)과 다르다")
        self.assertEqual((data["text"], data["purpose"], data["request_id"], data["truncated"], data["usage"]),
                         (FAKE_ANSWER.strip(), "grading", "grading-shape-1", False, FAKE_USAGE))
        arguments = self.records()[0]["argv"]
        self.assertEqual(arguments, EXPECTED_CHAT_ARGUMENTS, "grading 의 인자가 chat 의 고정 인자(sonnet · 도구 차단)와 다르다")
        self.assertNotIn("--json-schema", arguments)


class GradingSizeTest(GradingTestCase):
    def test_prompt_at_and_over_the_character_limit(self):
        self.assertEqual(self.grade("a" * 60_000)[0], 200)
        self.clear_records()
        self.assert_error(self.grade("a" * 60_001), 422, "prompt_too_long")
        self.assertEqual(self.started_count(), 0, "상한을 넘는 프롬프트인데 claude 를 띄웠다")

    def test_answer_over_the_limit_is_cut_and_marked(self):
        self.set_mode("big_answer")
        status, payload = self.grade()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], "x" * 20_000)
        self.assertIs(payload["data"]["truncated"], True, "자른 답에 truncated 표시가 없다(조용한 절단)")


# --- 2. 처음 만든 장부 ---
class GradingFreshLedgerDefaultsTest(RunnerTestCase):
    use_real_purposes = True
    raise_limits_in_setup = False

    def test_new_ledger_has_the_wide_total_and_grading_defaults(self):
        status, payload = self.settings_request("GET", "/limits")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"], {
            "enabled": True, "total": TOTAL_DEFAULT,
            "purposes": {"chat": CHAT_DEFAULT, "analysis": ANALYSIS_DEFAULT, "grading": GRADING_DEFAULT,
                         "roadmap": ROADMAP_DEFAULT, "practice_review": PRACTICE_REVIEW_DEFAULT,
                         "fix": FIX_DEFAULT},
            "changed_at": None, "changed_by": None})

    def test_new_ledger_usage_shows_the_defaults(self):
        usage = self.usage()
        self.assertEqual(usage["total"], dict(TOTAL_DEFAULT, today=0, last_hour=0))
        self.assertEqual(usage["purposes"], {"chat": dict(CHAT_DEFAULT, today=0, last_hour=0),
                                             "analysis": dict(ANALYSIS_DEFAULT, today=0, last_hour=0),
                                             "grading": dict(GRADING_DEFAULT, today=0, last_hour=0),
                                             "roadmap": dict(ROADMAP_DEFAULT, today=0, last_hour=0),
                                             "practice_review": dict(PRACTICE_REVIEW_DEFAULT, today=0, last_hour=0),
                                             "fix": dict(FIX_DEFAULT, today=0, last_hour=0)})


class GradingDefaultLimitsEnforcedTest(GradingTestCase):
    """처음 만든 장부의 기본값이 실제로 막는 자리 — 전체(시간당 107)는 몫의 합(60 + 10 + 10 + 15 + 10 + 2) 이상이다."""
    raise_limits_in_setup = False

    def assert_rejected_at(self, result, scope, window, limit):
        self.assert_error(result, 429, "limit_reached")
        error = result[1]["error"]
        self.assertEqual((error["scope"], error["window"], error["limit"]), (scope, window, limit),
                         f"막은 상한이 다르다: {error}")

    def test_grading_hour_default_is_sixty(self):
        for index in range(60):
            self.assertEqual(self.grade()[0], 200, f"grading {index + 1}번째가 거절됐다")
        self.assert_rejected_at(self.grade(), "grading", "hour", 60)

    def test_full_grading_share_leaves_chat_and_analysis_their_whole_shares(self):
        # chat · analysis 가 함께 읽는 출력 — 봉투의 result(chat 의 답)와 structured_output(analysis 의 답)
        from tests.test_analysis_purpose import VALID_ANSWER, envelope
        self.set_raw_output(envelope(result="채팅 답", structured_output=VALID_ANSWER))
        for index in range(60):
            self.assertEqual(self.grade()[0], 200, f"grading {index + 1}번째가 거절됐다")
        for index in range(10):
            self.assertEqual(self.run_claude()[0], 200,
                             f"grading 이 몫을 다 쓴 뒤 chat {index + 1}번째가 거절됐다(합계에 막혔다)")
        self.assert_rejected_at(self.run_claude(), "chat", "hour", 10)
        for index in range(10):
            self.assertEqual(self.run_claude(purpose="analysis")[0], 200,
                             f"grading · chat 이 몫을 다 쓴 뒤 analysis {index + 1}번째가 거절됐다(합계에 막혔다)")
        # 셋이 몫을 다 써도 막는 것은 저마다의 몫이고 전체에는 roadmap · practice_review · fix 의 몫(15 · 10 · 2)이 남는다
        # — 여섯 몫을 다 쓴 뒤 전체가 막는 것은 test_fix_purpose 가 본다
        self.assert_rejected_at(self.run_claude(purpose="analysis"), "analysis", "hour", 10)
        self.assertEqual(self.started_count(), 80)
        self.assertEqual(self.usage()["total"], dict(TOTAL_DEFAULT, today=80, last_hour=80))


# --- 3. 이미 있는 장부(grading 의 줄이 없는 — 지금 운영의 꼴) ---
class GradingLedgerMigrationTest(GradingTestCase):
    """chat · analysis 만 아는 서버가 만든 장부로 grading 을 아는 서버가 뜬다."""
    raise_limits_in_setup = False

    def purposes_for_test(self):
        # 앞 판(지금 운영)의 용도 — grading 없음
        return {"chat": chat_purpose_for_tests(), "analysis": analysis_purpose_for_tests()}

    def setUp(self):
        super().setUp()
        self.set_limits(total={"per_day": 50, "per_hour": 15}, chat={"per_day": 7, "per_hour": 2},
                        purposes={"chat": {"per_day": 7, "per_hour": 2}, "analysis": {"per_day": 12, "per_hour": 4}},
                        changed_by="admin-a")
        self.assertEqual([scope for scope, _, _ in self.limit_rows()], ["analysis", "chat", "total"], "준비가 틀렸다")
        self.before = self.get_limits()
        self.purposes = three_purposes_for_tests()
        self.restart_server()

    def test_grading_row_is_added_and_existing_rows_are_kept(self):
        status, payload = self.settings_request("GET", "/limits")
        self.assertEqual(status, 200, f"grading 의 줄이 없는 장부에서 상한을 읽지 못했다: {payload}")
        data = payload["data"]
        self.assertEqual(data["total"], {"per_day": 50, "per_hour": 15}, "이미 있는 전체 상한을 바꿨다")
        self.assertEqual(data["purposes"], {"chat": {"per_day": 7, "per_hour": 2},
                                            "analysis": {"per_day": 12, "per_hour": 4}, "grading": GRADING_DEFAULT})
        self.assertEqual((data["changed_by"], data["changed_at"], data["enabled"]),
                         (self.before["changed_by"], self.before["changed_at"], self.before["enabled"]),
                         "새 용도를 더하며 바꾼 사람 · 시각 · 켬/끔을 바꿨다")

    def test_grading_row_is_added_only_once(self):
        self.restart_server()
        self.restart_server()
        self.assertEqual(self.limit_rows(), [("analysis", 12, 4), ("chat", 7, 2), ("grading", 300, 60),
                                             ("total", 50, 15)])

    def test_changed_grading_limits_survive_restart(self):
        self.set_limits(total={"per_day": 50, "per_hour": 15}, chat=WIDE_LIMITS,
                        purposes={"chat": {"per_day": 7, "per_hour": 2}, "analysis": {"per_day": 12, "per_hour": 4},
                                  "grading": {"per_day": 5, "per_hour": 1}})
        self.restart_server()
        self.assertEqual(self.get_limits()["purposes"]["grading"], {"per_day": 5, "per_hour": 1},
                         "다시 뜨며 바꾼 grading 의 상한을 기본값으로 되돌렸다")

    def test_migrated_ledger_serves_health_usage_and_grading_calls(self):
        status, health = self.health()
        self.assertEqual((status, health["status"]), (200, "ok"), f"옮겨 온 장부에서 헬스가 ok 가 아니다: {health}")
        usage = self.usage()
        self.assertEqual(usage["purposes"]["grading"], dict(GRADING_DEFAULT, today=0, last_hour=0))
        status, payload = self.grade()
        self.assertEqual(status, 200, f"옮겨 온 장부에서 grading 이 돌지 못했다: {payload}")


class GradingLedgerWithOldDefaultTotalTest(GradingTestCase):
    """손대지 않은 앞 판의 장부(전체도 옛 기본값 30 · 10, 바꾼 사람 없음) — 전체를 새 기본값 435 · 107 로 덮어쓰지 않는다."""
    raise_limits_in_setup = False

    def purposes_for_test(self):
        return {"chat": chat_purpose_for_tests(), "analysis": analysis_purpose_for_tests()}

    def setUp(self):
        super().setUp()
        self.http_server.stopped_by_test = True
        self.stop_server()
        # 앞 판이 처음 만든 그대로의 값 — 이 판의 기본값이 무엇이든 옛 꼴로 맞춘다
        connection = sqlite3.connect(self.ledger_path)
        try:
            with connection:
                connection.execute("UPDATE limits SET per_day = 30, per_hour = 10")
                connection.execute("UPDATE limit_settings SET enabled = 1, changed_at = NULL, changed_by = NULL")
        finally:
            connection.close()
        self.assertEqual(self.limit_rows(), [("analysis", 30, 10), ("chat", 30, 10), ("total", 30, 10)], "준비가 틀렸다")
        self.purposes = three_purposes_for_tests()
        self.start_server()

    def test_old_default_total_is_not_overwritten(self):
        self.assertEqual(self.get_limits(), {
            "enabled": True, "total": {"per_day": 30, "per_hour": 10},
            "purposes": {"chat": CHAT_DEFAULT, "analysis": ANALYSIS_DEFAULT, "grading": GRADING_DEFAULT},
            "changed_at": None, "changed_by": None})


# --- 4. 세는 자리 ---
class GradingCountingTest(GradingTestCase):
    def test_grading_is_counted_in_total_and_its_own_share_only(self):
        self.assertEqual(self.grade(request_id="counted-grading-1")[0], 200)
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 1)
        self.assertEqual((usage["purposes"]["grading"]["today"], usage["purposes"]["grading"]["last_hour"]), (1, 1))
        self.assertEqual((usage["purposes"]["chat"]["today"], usage["purposes"]["analysis"]["today"]), (0, 0),
                         "grading 의 호출을 다른 용도의 몫에 셌다")
        self.assertEqual({row["request_id"]: (row["purpose"], row["result"]) for row in usage["recent"]},
                         {"counted-grading-1": ("grading", "succeeded")})

    def test_full_chat_share_does_not_block_grading(self):
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS,
                        purposes={"chat": {"per_day": 100, "per_hour": 1}, "analysis": WIDE_LIMITS,
                                  "grading": WIDE_LIMITS})
        self.assertEqual(self.run_claude()[0], 200)
        result = self.run_claude()
        self.assert_error(result, 429, "limit_reached")
        self.assertEqual(result[1]["error"]["scope"], "chat")
        self.assertEqual(self.grade()[0], 200, "chat 의 몫이 다 찼는데 grading 까지 막혔다")

    def test_full_grading_share_does_not_block_chat(self):
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS,
                        purposes={"chat": WIDE_LIMITS, "analysis": WIDE_LIMITS,
                                  "grading": {"per_day": 100, "per_hour": 1}})
        self.assertEqual(self.grade()[0], 200)
        result = self.grade()
        self.assert_error(result, 429, "limit_reached")
        self.assertEqual((result[1]["error"]["scope"], result[1]["error"]["window"]), ("grading", "hour"))
        self.assertEqual(self.run_claude()[0], 200, "grading 의 몫이 다 찼는데 chat 까지 막혔다")

    def test_total_limit_is_shared_by_chat_and_grading(self):
        self.set_limits(total={"per_day": 100, "per_hour": 1}, chat=WIDE_LIMITS,
                        purposes={"chat": WIDE_LIMITS, "analysis": WIDE_LIMITS, "grading": WIDE_LIMITS})
        self.assertEqual(self.run_claude()[0], 200)
        result = self.grade()
        self.assert_error(result, 429, "limit_reached")
        self.assertEqual(result[1]["error"]["scope"], "total")

    def test_grading_is_busy_while_chat_runs(self):
        self.set_mode("block")
        thread = threading.Thread(target=lambda: self.run_claude(prompt="blocked", request_id="blocked-chat"))
        thread.start()
        self.wait_until(lambda: len(self.records()) == 1, 5, "첫 요청이 claude 에 닿지 않았다")
        result = self.grade()
        open(self.release_path, "w").close()
        thread.join(10)
        self.assert_error(result, 429, "busy")
        self.assertEqual(self.usage()["purposes"]["grading"]["today"], 0, "busy 로 돌려보낸 grading 을 셌다")

    def test_log_line_names_the_grading_purpose(self):
        with self.captured_output() as (standard_output, _):
            self.assertEqual(self.grade(prompt="PROMPT-MARKER-2b7 채점할 답", request_id="grading-log-1")[0], 200)
        lines = [line for line in standard_output.getvalue().splitlines() if line.startswith("grading-log-1:")]
        self.assertEqual(len(lines), 1, f"요청 한 건의 로그 줄이 하나가 아니다: {lines}")
        self.assertRegex(lines[0], r"^grading-log-1:claude-runner:run purpose=grading result=succeeded duration_ms=\d+")
        self.assertNotIn("PROMPT-MARKER", standard_output.getvalue())


# --- 5 · 6. PUT /limits 와 GET /usage ---
class GradingLimitsSettingsTest(GradingTestCase):
    def test_put_limits_accepts_grading(self):
        document = self.limits_document(WIDE_LIMITS, WIDE_LIMITS, purposes={
            "chat": CHAT_DEFAULT, "analysis": ANALYSIS_DEFAULT, "grading": {"per_day": 250, "per_hour": 40}})
        status, payload = self.settings_request("PUT", "/limits", document)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["purposes"]["grading"], {"per_day": 250, "per_hour": 40})
        self.assertEqual(self.get_limits()["purposes"]["grading"], {"per_day": 250, "per_hour": 40})

    def test_put_limits_without_grading_is_rejected(self):
        before = self.get_limits()
        document = self.limits_document(WIDE_LIMITS, WIDE_LIMITS,
                                        purposes={"chat": CHAT_DEFAULT, "analysis": ANALYSIS_DEFAULT})
        self.assert_error(self.settings_request("PUT", "/limits", document), 422, "invalid_limits")
        self.assertEqual(self.get_limits(), before, "거절된 PUT 이 상한을 바꿨다")

    def test_usage_and_limits_list_grading_in_the_admin_shape(self):
        self.assertEqual(self.grade()[0], 200)
        limits = self.get_limits()
        usage = self.usage()
        for where, names in (("/limits", list(limits["purposes"])), ("/usage", list(usage["purposes"]))):
            with self.subTest(where=where):
                self.assertEqual(set(names), {"chat", "analysis", "grading"})
                self.assertTrue(1 <= len(names) <= 8)
                for name in names:
                    self.assertRegex(name, ADMIN_PURPOSE_NAME)
        self.assertEqual(usage["purposes"]["grading"], dict(WIDE_LIMITS, today=1, last_hour=1))
