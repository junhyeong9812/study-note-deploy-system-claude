"""용도 practice_review(채점된 실습 제출에 주는 의견) — chat 과 같은 인자 · 응답 꼴로 부르되 시간 · 크기 상한과 한도가 따로다.

- 용도 표: 모델 sonnet · 시간 상한 50초(backend 의 55초보다 먼저) · 프롬프트 4만 8천 자 · 답 2만 자 · 출력 꼴 json(답의 스키마 없음).
- 한도: 처음 만든 장부는 practice_review 하루 30 · 시간당 10, 전체 435 · 107(여섯 용도의 몫의 합 이상).
- 이미 있는 장부(용도 넷)로 뜨면 practice_review 의 줄만 기본값으로 한 번 더한다 — 전체를 비롯한 나머지는 그대로.
- PUT /limits 에 practice_review 가 빠지면 422 invalid_limits.
"""
import dataclasses
import json

from tests.runner_test_case import EXPECTED_CHAT_ARGUMENTS, FAKE_ANSWER, FAKE_USAGE, WIDE_LIMITS, RunnerTestCase
from tests.test_analysis_purpose import VALID_ANSWER, envelope
from tests.test_grading_purpose import (
    ANALYSIS_DEFAULT, CHAT_DATA_KEYS, CHAT_DEFAULT, GRADING_DEFAULT, PRACTICE_REVIEW_DEFAULT, ROADMAP_DEFAULT,
    TOTAL_DEFAULT,
)
from tests.test_roadmap_purpose import RoadmapTestCase, four_purposes_for_tests


def five_purposes_for_tests():
    """용도 넷에 practice_review 를 더한다 — 용도 표의 값 그대로에 시간 상한만 짧게."""
    from runner.purposes import PURPOSES
    return dict(four_purposes_for_tests(),
                practice_review=dataclasses.replace(PURPOSES["practice_review"], timeout_seconds=2.0))


class PracticeReviewTestCase(RoadmapTestCase):
    def purposes_for_test(self):
        return five_purposes_for_tests()

    def ask(self, prompt="제출한 풀이", request_id=None):
        return self.run_claude(prompt=prompt, purpose="practice_review", request_id=request_id)


# --- 1. 용도 표와 /runs ---
class PracticeReviewPurposeTableTest(RunnerTestCase):
    """실행 자리의 용도 표 그대로 띄운다."""
    use_real_purposes = True

    def test_practice_review_purpose_values(self):
        from runner.purposes import PURPOSES, Purpose
        self.assertEqual(PURPOSES["practice_review"], Purpose(
            name="practice_review", model="sonnet", timeout_seconds=50, max_prompt_characters=48_000,
            max_answer_characters=20_000, output_format="json"))

    def test_practice_review_run_answers_in_the_chat_shape_with_the_chat_arguments(self):
        status, payload = self.run_claude(prompt="제출한 풀이", purpose="practice_review", request_id="practice-shape-1")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(set(data), CHAT_DATA_KEYS, "practice_review 의 응답 칸이 chat 의 꼴과 다르다")
        self.assertEqual((data["text"], data["purpose"], data["request_id"], data["truncated"], data["usage"]),
                         (FAKE_ANSWER.strip(), "practice_review", "practice-shape-1", False, FAKE_USAGE))
        self.assertEqual(self.records()[0]["argv"], EXPECTED_CHAT_ARGUMENTS,
                         "practice_review 의 인자가 chat 의 고정 인자(sonnet · 도구 차단)와 다르다")


class PracticeReviewSizeTest(PracticeReviewTestCase):
    def test_prompt_at_and_over_the_character_limit(self):
        # 본문은 한글 한 글자를 \uXXXX 여섯 바이트로 싣는다 — 한글을 가장 길게 적은 꼴도 본문의 바이트 상한에 걸리지 않는다
        self.assertEqual(self.ask("가" * 48_000)[0], 200)
        self.clear_records()
        self.assert_error(self.ask("가" * 48_001), 422, "prompt_too_long")
        self.assertEqual(self.started_count(), 0, "상한을 넘는 프롬프트인데 claude 를 띄웠다")

    def test_answer_at_the_limit_is_whole_and_over_it_is_cut_and_marked(self):
        for length, truncated in ((20_000, False), (20_001, True)):
            with self.subTest(length=length):
                self.set_raw_output(envelope(result="가" * length))
                status, payload = self.ask()
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["data"]["text"], "가" * 20_000)
                self.assertIs(payload["data"]["truncated"], truncated)

    def test_longest_answer_of_the_agreed_shape_is_not_cut(self):
        # 글 칸 300자 · 인용 120자를 모두 이스케이프가 필요한 글자로 채운다 — 잘린 JSON 은 통째로 못 쓴다
        place = {"file": "가" * 200, "line": 9999, "quote": '"' * 120}
        text = '"' * 300
        longest = json.dumps({"summary": text, "good": [dict(place, text=text)] * 3,
                              "issues": [dict(place, look=text, why=text, direction=text)] * 3, "next": text},
                             ensure_ascii=False, indent=2)
        self.set_raw_output(envelope(result=longest))
        status, payload = self.ask()
        self.assertEqual(status, 200, payload)
        self.assertEqual((payload["data"]["text"], payload["data"]["truncated"]), (longest, False))


# --- 2. 처음 만든 장부의 기본값이 막는 자리 ---
class PracticeReviewDefaultLimitsEnforcedTest(PracticeReviewTestCase):
    raise_limits_in_setup = False

    def test_total_default_covers_the_sum_of_the_shares(self):
        limits = self.get_limits()
        self.assertEqual((limits["total"], limits["purposes"]["practice_review"]),
                         (TOTAL_DEFAULT, PRACTICE_REVIEW_DEFAULT))
        for window in ("per_day", "per_hour"):
            with self.subTest(window=window):
                self.assertGreaterEqual(limits["total"][window],
                                        sum(pair[window] for pair in limits["purposes"].values()))

    def test_practice_review_day_default_is_thirty(self):
        # 한 시간에 10 까지라 창을 넘기며 하루의 몫을 채운다
        for _ in range(3):
            for _ in range(10):
                self.assertEqual(self.ask()[0], 200)
            self.clock.advance(minutes=61)
        self.assert_rejected_at(self.ask(), "practice_review", "day", 30)
        self.assertEqual(self.started_count(), 30)

    def test_five_purposes_can_use_their_whole_shares(self):
        # chat 의 꼴과 analysis 가 함께 읽는 출력 — 봉투의 result 와 structured_output
        self.set_raw_output(envelope(result="답", structured_output=VALID_ANSWER))
        for purpose, share in (("practice_review", 10), ("roadmap", 15), ("grading", 60), ("chat", 10)):
            for index in range(share):
                self.assertEqual(self.run_claude(purpose=purpose)[0], 200, f"{purpose} {index + 1}번째가 거절됐다")
            self.assert_rejected_at(self.run_claude(purpose=purpose), purpose, "hour", share)
        for index in range(10):
            self.assertEqual(self.run_claude(purpose="analysis")[0], 200, f"analysis {index + 1}번째가 거절됐다")
        # 다섯이 몫을 다 써도 전체에는 fix 의 몫(2)이 남는다 — 전체가 막는 것은 test_fix_purpose 가 본다
        self.assert_rejected_at(self.run_claude(purpose="analysis"), "analysis", "hour", 10)
        self.assertEqual(self.started_count(), 105)


# --- 3. 이미 있는 장부(practice_review 의 줄이 없는 — 용도 넷인 앞 판의 꼴) ---
class PracticeReviewLedgerMigrationTest(PracticeReviewTestCase):
    raise_limits_in_setup = False

    def purposes_for_test(self):
        return four_purposes_for_tests()

    def setUp(self):
        super().setUp()
        self.set_limits(total={"per_day": 400, "per_hour": 95}, chat=CHAT_DEFAULT, changed_by="admin-a",
                        purposes={"chat": {"per_day": 7, "per_hour": 2}, "analysis": ANALYSIS_DEFAULT,
                                  "grading": GRADING_DEFAULT, "roadmap": {"per_day": 20, "per_hour": 5}})
        self.before = self.get_limits()
        self.assertNotIn("practice_review", self.before["purposes"], "준비가 틀렸다")
        self.purposes = five_purposes_for_tests()
        self.restart_server()

    def test_only_the_practice_review_row_is_added(self):
        # 전체 400 · 95 도 새 기본값 435 · 107 로 바뀌지 않는다
        self.assertEqual(self.get_limits(), dict(
            self.before, purposes=dict(self.before["purposes"], practice_review=PRACTICE_REVIEW_DEFAULT)))

    def test_practice_review_row_is_added_only_once(self):
        self.restart_server()
        self.assertEqual(self.limit_rows(), [("analysis", 30, 10), ("chat", 7, 2), ("grading", 300, 60),
                                             ("practice_review", 30, 10), ("roadmap", 20, 5), ("total", 400, 95)])

    def test_changed_practice_review_limits_survive_restart(self):
        purposes = dict(self.get_limits()["purposes"], practice_review={"per_day": 5, "per_hour": 1})
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS, purposes=purposes)
        self.restart_server()
        self.assertEqual(self.get_limits()["purposes"]["practice_review"], {"per_day": 5, "per_hour": 1},
                         "다시 뜨며 바꾼 practice_review 의 상한을 기본값으로 되돌렸다")

    def test_migrated_ledger_serves_practice_review_calls(self):
        status, health = self.health()
        self.assertEqual((status, health["status"]), (200, "ok"), health)
        status, payload = self.ask()
        self.assertEqual(status, 200, f"옮겨 온 장부에서 practice_review 가 돌지 못했다: {payload}")


# --- 4. 세는 자리와 설정 ---
class PracticeReviewCountingAndSettingsTest(PracticeReviewTestCase):
    def test_practice_review_is_counted_in_total_and_its_own_share_only(self):
        self.assertEqual(self.ask()[0], 200)
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 1)
        self.assertEqual({name: view["today"] for name, view in usage["purposes"].items()},
                         {"chat": 0, "analysis": 0, "grading": 0, "roadmap": 0, "practice_review": 1})

    def test_zero_limit_stops_practice_review_only(self):
        # 코드를 되돌리지 않고 멈추는 길 — 상한 0
        purposes = dict(self.get_limits()["purposes"], practice_review={"per_day": 0, "per_hour": 0})
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS, purposes=purposes)
        self.assert_rejected_at(self.ask(), "practice_review", "day", 0)
        self.assertEqual(self.run_claude(purpose="roadmap")[0], 200, "practice_review 를 멈췄는데 roadmap 까지 막혔다")

    def test_put_limits_without_practice_review_is_rejected(self):
        before = self.get_limits()
        document = self.limits_document(WIDE_LIMITS, WIDE_LIMITS, purposes={
            "chat": CHAT_DEFAULT, "analysis": ANALYSIS_DEFAULT, "grading": GRADING_DEFAULT,
            "roadmap": ROADMAP_DEFAULT})
        self.assert_error(self.settings_request("PUT", "/limits", document), 422, "invalid_limits")
        self.assertEqual(self.get_limits(), before, "거절된 PUT 이 상한을 바꿨다")
