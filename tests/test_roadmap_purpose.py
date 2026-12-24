"""용도 roadmap(학습 화면의 로드맵 에이전트) — chat 과 같은 인자 · 응답 꼴로 부르되 시간 · 크기 상한과 한도가 따로다.

- 용도 표: 모델 sonnet · 시간 상한 60초 · 프롬프트 3만 자 · 답 8천 자 · 출력 꼴 json(답의 스키마 없음).
- 한도: 처음 만든 장부는 roadmap 하루 40 · 시간당 15, 전체 430 · 105(다섯 용도의 몫의 합 이상).
- 이미 있는 장부(용도 셋)로 뜨면 roadmap 의 줄만 기본값으로 한 번 더한다 — 전체를 비롯한 나머지는 그대로.
- PUT /limits 에 roadmap 이 빠지면 422 invalid_limits.
"""
import dataclasses

from tests.runner_test_case import EXPECTED_CHAT_ARGUMENTS, FAKE_ANSWER, FAKE_USAGE, WIDE_LIMITS, RunnerTestCase
from tests.test_grading_purpose import (
    ANALYSIS_DEFAULT, CHAT_DATA_KEYS, CHAT_DEFAULT, GRADING_DEFAULT, ROADMAP_DEFAULT, TOTAL_DEFAULT, GradingTestCase,
    three_purposes_for_tests,
)


def four_purposes_for_tests():
    """용도 셋에 roadmap 을 더한다 — 용도 표의 값 그대로에 시간 상한만 짧게."""
    from runner.purposes import PURPOSES
    return dict(three_purposes_for_tests(), roadmap=dataclasses.replace(PURPOSES["roadmap"], timeout_seconds=2.0))


class RoadmapTestCase(GradingTestCase):
    def purposes_for_test(self):
        return four_purposes_for_tests()

    def ask(self, prompt="다음에 무엇을 공부할까", request_id=None):
        return self.run_claude(prompt=prompt, purpose="roadmap", request_id=request_id)

    def assert_rejected_at(self, result, scope, window, limit):
        self.assert_error(result, 429, "limit_reached")
        error = result[1]["error"]
        self.assertEqual((error["scope"], error["window"], error["limit"]), (scope, window, limit),
                         f"막은 상한이 다르다: {error}")


# --- 1. 용도 표와 /runs ---
class RoadmapPurposeTableTest(RunnerTestCase):
    """실행 자리의 용도 표 그대로 띄운다."""
    use_real_purposes = True

    def test_roadmap_purpose_values(self):
        from runner.purposes import PURPOSES, Purpose
        self.assertEqual(PURPOSES["roadmap"], Purpose(name="roadmap", model="sonnet", timeout_seconds=60,
                                                      max_prompt_characters=30_000, max_answer_characters=8_000,
                                                      output_format="json"))

    def test_roadmap_run_answers_in_the_chat_shape_with_the_chat_arguments(self):
        status, payload = self.run_claude(prompt="다음 주제", purpose="roadmap", request_id="roadmap-shape-1")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(set(data), CHAT_DATA_KEYS, "roadmap 의 응답 칸이 chat 의 꼴과 다르다")
        self.assertEqual((data["text"], data["purpose"], data["request_id"], data["truncated"], data["usage"]),
                         (FAKE_ANSWER.strip(), "roadmap", "roadmap-shape-1", False, FAKE_USAGE))
        self.assertEqual(self.records()[0]["argv"], EXPECTED_CHAT_ARGUMENTS,
                         "roadmap 의 인자가 chat 의 고정 인자(sonnet · 도구 차단)와 다르다")


class RoadmapSizeTest(RoadmapTestCase):
    def test_prompt_at_and_over_the_character_limit(self):
        self.assertEqual(self.ask("가" * 30_000)[0], 200)
        self.clear_records()
        self.assert_error(self.ask("가" * 30_001), 422, "prompt_too_long")
        self.assertEqual(self.started_count(), 0, "상한을 넘는 프롬프트인데 claude 를 띄웠다")

    def test_answer_over_the_limit_is_cut_and_marked(self):
        self.set_mode("big_answer")
        status, payload = self.ask()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], "x" * 8_000)
        self.assertIs(payload["data"]["truncated"], True, "자른 답에 truncated 표시가 없다(조용한 절단)")


# --- 2. 처음 만든 장부의 기본값이 막는 자리 ---
class RoadmapDefaultLimitsEnforcedTest(RoadmapTestCase):
    raise_limits_in_setup = False

    def test_total_default_covers_the_sum_of_the_shares(self):
        limits = self.get_limits()
        self.assertEqual((limits["total"], limits["purposes"]["roadmap"]), (TOTAL_DEFAULT, ROADMAP_DEFAULT))
        for window in ("per_day", "per_hour"):
            with self.subTest(window=window):
                self.assertGreaterEqual(limits["total"][window],
                                        sum(pair[window] for pair in limits["purposes"].values()))

    def test_roadmap_day_default_is_forty(self):
        # 한 시간에 15 까지라 창을 넘기며 하루의 몫을 채운다
        for count in (15, 15, 10):
            for _ in range(count):
                self.assertEqual(self.ask()[0], 200)
            self.clock.advance(minutes=61)
        self.assert_rejected_at(self.ask(), "roadmap", "day", 40)
        self.assertEqual(self.started_count(), 40)

    def test_four_purposes_can_use_their_whole_shares(self):
        # chat 의 꼴과 analysis 가 함께 읽는 출력 — 봉투의 result 와 structured_output
        from tests.test_analysis_purpose import VALID_ANSWER, envelope
        self.set_raw_output(envelope(result="답", structured_output=VALID_ANSWER))
        for purpose, share in (("roadmap", 15), ("grading", 60), ("chat", 10)):
            for index in range(share):
                self.assertEqual(self.run_claude(purpose=purpose)[0], 200, f"{purpose} {index + 1}번째가 거절됐다")
            self.assert_rejected_at(self.run_claude(purpose=purpose), purpose, "hour", share)
        for index in range(10):
            self.assertEqual(self.run_claude(purpose="analysis")[0], 200, f"analysis {index + 1}번째가 거절됐다")
        # 넷이 몫을 다 써도 전체에는 practice_review 의 몫(10)이 남는다 — 전체가 막는 것은 test_practice_review_purpose 가 본다
        self.assert_rejected_at(self.run_claude(purpose="analysis"), "analysis", "hour", 10)
        self.assertEqual(self.started_count(), 95)


# --- 3. 이미 있는 장부(roadmap 의 줄이 없는 — 용도 셋인 앞 판의 꼴) ---
class RoadmapLedgerMigrationTest(RoadmapTestCase):
    raise_limits_in_setup = False

    def purposes_for_test(self):
        return three_purposes_for_tests()

    def setUp(self):
        super().setUp()
        self.set_limits(total={"per_day": 360, "per_hour": 80}, chat=CHAT_DEFAULT, changed_by="admin-a",
                        purposes={"chat": {"per_day": 7, "per_hour": 2}, "analysis": ANALYSIS_DEFAULT,
                                  "grading": GRADING_DEFAULT})
        self.before = self.get_limits()
        self.assertNotIn("roadmap", self.before["purposes"], "준비가 틀렸다")
        self.purposes = four_purposes_for_tests()
        self.restart_server()

    def test_only_the_roadmap_row_is_added(self):
        # 전체 360 · 80 도 새 기본값 430 · 105 로 바뀌지 않는다
        self.assertEqual(self.get_limits(),
                         dict(self.before, purposes=dict(self.before["purposes"], roadmap=ROADMAP_DEFAULT)))

    def test_roadmap_row_is_added_only_once(self):
        self.restart_server()
        self.assertEqual(self.limit_rows(), [("analysis", 30, 10), ("chat", 7, 2), ("grading", 300, 60),
                                             ("roadmap", 40, 15), ("total", 360, 80)])

    def test_changed_roadmap_limits_survive_restart(self):
        purposes = dict(self.get_limits()["purposes"], roadmap={"per_day": 5, "per_hour": 1})
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS, purposes=purposes)
        self.restart_server()
        self.assertEqual(self.get_limits()["purposes"]["roadmap"], {"per_day": 5, "per_hour": 1},
                         "다시 뜨며 바꾼 roadmap 의 상한을 기본값으로 되돌렸다")

    def test_migrated_ledger_serves_roadmap_calls(self):
        status, health = self.health()
        self.assertEqual((status, health["status"]), (200, "ok"), health)
        status, payload = self.ask()
        self.assertEqual(status, 200, f"옮겨 온 장부에서 roadmap 이 돌지 못했다: {payload}")


# --- 4. 세는 자리와 설정 ---
class RoadmapCountingAndSettingsTest(RoadmapTestCase):
    def test_roadmap_is_counted_in_total_and_its_own_share_only(self):
        self.assertEqual(self.ask()[0], 200)
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 1)
        self.assertEqual({name: view["today"] for name, view in usage["purposes"].items()},
                         {"chat": 0, "analysis": 0, "grading": 0, "roadmap": 1})

    def test_put_limits_without_roadmap_is_rejected(self):
        before = self.get_limits()
        document = self.limits_document(WIDE_LIMITS, WIDE_LIMITS, purposes={
            "chat": CHAT_DEFAULT, "analysis": ANALYSIS_DEFAULT, "grading": GRADING_DEFAULT})
        self.assert_error(self.settings_request("PUT", "/limits", document), 422, "invalid_limits")
        self.assertEqual(self.get_limits(), before, "거절된 PUT 이 상한을 바꿨다")
