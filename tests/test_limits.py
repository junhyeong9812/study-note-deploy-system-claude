"""상한 — 전체와 용도별의 하루(서울 자정부터) · 최근 60분(미끄러지는 창) 건수 + 켬/끔.

상한에 닿으면 claude 를 부르지 않고 429 limit_reached(어느 상한인지 본문에). 실패 · 시간 초과도 센다.
상한으로 거절된 것은 세지 않는다. 바꾸는 길: GET/PUT /limits(설정용 비밀값) — 다시 떠도 남고 바꾼 시각 · 사람을 남긴다.
"""
import json
from datetime import datetime

from tests.runner_test_case import SEOUL, SETTINGS_SECRET_HEADER, TEST_SETTINGS_SECRET, RunnerTestCase

# 전체의 기본값(435 · 107)은 용도마다의 기본값(chat 30 · 10)보다 넓다 — 기본값만으로는 chat 의 몫이 먼저 막는다
DEFAULT_LIMITS_VIEW = {"enabled": True, "total": {"per_day": 435, "per_hour": 107},
                       "purposes": {"chat": {"per_day": 30, "per_hour": 10}},
                       "changed_at": None, "changed_by": None}
WIDE = {"per_day": 1000, "per_hour": 1000}


class LimitEnforcementTest(RunnerTestCase):
    raise_limits_in_setup = False

    def assert_limit_reached(self, scope, window, limit):
        result = self.run_claude()
        self.assert_error(result, 429, "limit_reached")
        error = result[1]["error"]
        self.assertEqual((error.get("scope"), error.get("window"), error.get("limit")), (scope, window, limit),
                         f"어느 상한에 닿았는지 본문이 다르다: {error}")

    def test_default_hour_limit_is_ten(self):
        statuses = [self.run_claude()[0] for _ in range(10)]
        self.assertEqual(statuses, [200] * 10)
        self.assert_limit_reached("chat", "hour", 10)
        self.assertEqual(self.started_count(), 10, "상한에 닿았는데 claude 를 띄웠다")

    def test_default_day_limit_is_thirty(self):
        for index in range(30):
            self.assertEqual(self.run_claude()[0], 200, f"{index + 1}번째가 거절됐다")
            self.clock.advance(minutes=7)    # 최근 60분 상한(10)에 닿지 않게 벌린다 — 서울 12:00 부터 15:30 까지
        self.assert_limit_reached("chat", "day", 30)
        self.assertEqual(self.started_count(), 30)

    def test_hour_window_slides(self):
        self.set_limits(total={"per_day": 100, "per_hour": 2}, chat=WIDE)
        self.assertEqual(self.run_claude()[0], 200)          # 12:00
        self.clock.advance(minutes=30)
        self.assertEqual(self.run_claude()[0], 200)          # 12:30
        self.clock.advance(minutes=29, seconds=59)           # 12:59:59 — 둘 다 60분 안
        self.assert_limit_reached("total", "hour", 2)
        self.clock.advance(seconds=1)                        # 13:00:00 — 12:00 의 것이 막 빠짐
        self.assertEqual(self.run_claude()[0], 200)
        self.clock.advance(minutes=1)                        # 13:01 — 12:30 · 13:00 이 안에 있음
        self.assert_limit_reached("total", "hour", 2)

    def test_day_limit_resets_at_seoul_midnight(self):
        self.set_limits(total={"per_day": 2, "per_hour": 100}, chat=WIDE)
        self.clock.set(datetime(2026, 11, 25, 22, 0, 0, tzinfo=SEOUL))
        self.assertEqual([self.run_claude()[0], self.run_claude()[0]], [200, 200])
        self.clock.set(datetime(2026, 11, 25, 23, 59, 59, tzinfo=SEOUL))
        self.assert_limit_reached("total", "day", 2)
        self.clock.set(datetime(2026, 11, 26, 0, 0, 0, tzinfo=SEOUL))
        self.assertEqual(self.run_claude()[0], 200, "서울 자정이 지났는데 하루 상한이 풀리지 않았다")

    def test_purpose_limit_applies_within_total(self):
        self.set_limits(total=WIDE, chat={"per_day": 1, "per_hour": 100})
        self.assertEqual(self.run_claude()[0], 200)
        self.assert_limit_reached("chat", "day", 1)
        self.set_limits(total=WIDE, chat={"per_day": 100, "per_hour": 1})
        self.assert_limit_reached("chat", "hour", 1)

    def test_total_limit_is_checked_before_purpose_limit(self):
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat={"per_day": 1, "per_hour": 1})
        self.run_claude()
        self.assert_limit_reached("total", "day", 1)

    def test_zero_means_no_calls(self):
        self.set_limits(total={"per_day": 0, "per_hour": 5}, chat=WIDE)
        self.assert_limit_reached("total", "day", 0)
        self.assertEqual(self.started_count(), 0)

    def test_failures_and_timeouts_are_counted(self):
        self.set_limits(total={"per_day": 100, "per_hour": 2}, chat=WIDE)
        self.set_mode("fail")
        self.assertEqual(self.run_claude()[0], 502)
        self.set_mode("sleep")
        self.assertEqual(self.run_claude()[0], 504)
        self.set_mode("json")
        self.assert_limit_reached("total", "hour", 2)

    def test_limit_rejections_are_not_counted(self):
        self.set_limits(total={"per_day": 100, "per_hour": 1}, chat=WIDE)
        self.assertEqual(self.run_claude()[0], 200)                 # 12:00:00
        for _ in range(3):
            self.clock.advance(seconds=10)
            self.assert_limit_reached("total", "hour", 1)           # 12:00:10 ~ 12:00:30 — 세면 아래가 막힌다
        self.clock.set(datetime(2026, 11, 25, 13, 0, 0, tzinfo=SEOUL))
        self.assertEqual(self.run_claude()[0], 200, "상한으로 거절된 것을 건수에 셌다")

    def test_disabled_rejects_every_call_without_claude(self):
        self.set_limits(total=WIDE, chat=WIDE, enabled=False)
        self.assert_error(self.run_claude(), 429, "disabled")
        self.assertEqual(self.started_count(), 0)
        self.set_limits(total=WIDE, chat=WIDE, enabled=True)
        self.assertEqual(self.run_claude()[0], 200)

    def test_disabled_calls_are_not_counted(self):
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat=WIDE, enabled=False)
        self.run_claude()
        self.run_claude()
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat=WIDE, enabled=True)
        self.assertEqual(self.run_claude()[0], 200, "꺼져서 거절된 것을 건수에 셌다")

    def test_lowered_limit_applies_immediately(self):
        self.assertEqual([self.run_claude()[0] for _ in range(3)], [200] * 3)
        self.set_limits(total={"per_day": 30, "per_hour": 3}, chat=WIDE)
        self.assert_limit_reached("total", "hour", 3)


class LimitSettingsTest(RunnerTestCase):
    raise_limits_in_setup = False

    def get_limits(self):
        status, payload = self.settings_request("GET", "/limits")
        self.assertEqual(status, 200, payload)
        self.assertIs(payload["success"], True)
        return payload["data"]

    def test_initial_limits_are_the_defaults(self):
        self.assertEqual(self.get_limits(), DEFAULT_LIMITS_VIEW)

    def test_put_replaces_limits_and_records_who_and_when(self):
        self.clock.set(datetime(2026, 11, 25, 15, 4, 5, tzinfo=SEOUL))
        status, payload = self.settings_request("PUT", "/limits", self.limits_document(
            {"per_day": 20, "per_hour": 5}, {"per_day": 12, "per_hour": 3}, enabled=False, changed_by="  admin:jun  "))
        self.assertEqual(status, 200, payload)
        expected = {"enabled": False, "total": {"per_day": 20, "per_hour": 5},
                    "purposes": {"chat": {"per_day": 12, "per_hour": 3}},
                    "changed_at": "2026-11-25T15:04:05+09:00", "changed_by": "admin:jun"}
        self.assertEqual(payload["data"], expected, "PUT 의 답이 바뀐 값을 그대로 보이지 않는다")
        self.assertEqual(self.get_limits(), expected)

    def test_changed_limits_survive_restart(self):
        self.set_limits(total={"per_day": 7, "per_hour": 2}, chat={"per_day": 6, "per_hour": 1}, changed_by="admin-a")
        self.restart_server()
        data = self.get_limits()
        self.assertEqual((data["total"], data["purposes"]["chat"], data["changed_by"]),
                         ({"per_day": 7, "per_hour": 2}, {"per_day": 6, "per_hour": 1}, "admin-a"))
        self.assertEqual(self.usage()["total"]["per_day"], 7)

    def test_boundary_values_are_accepted(self):
        for value in (0, 1000):
            with self.subTest(value=value):
                limits = {"per_day": value, "per_hour": value}
                self.set_limits(total=limits, chat=limits)
                self.assertEqual(self.get_limits()["total"], limits)

    def test_changed_by_at_length_limit_is_accepted(self):
        self.set_limits(total=WIDE, chat=WIDE, changed_by="가" * 200)
        self.assertEqual(self.get_limits()["changed_by"], "가" * 200)

    def assert_put_rejected(self, document, code):
        before = self.get_limits()
        status, payload = self.settings_request("PUT", "/limits", document)
        self.assert_error((status, payload), 422, code)
        self.assertEqual(self.get_limits(), before, "거절된 PUT 이 상한을 바꿨다")

    def test_out_of_range_or_non_integer_limits_are_rejected(self):
        for bad in (-1, 1001, 10**12, "10", 10.0, 2.5, True, None, [10], {"n": 1}):
            for place in ("total", "chat"):
                with self.subTest(bad=bad, place=place):
                    good = {"per_day": 5, "per_hour": 5}
                    broken = {"per_day": bad, "per_hour": 5}
                    document = self.limits_document(broken if place == "total" else good,
                                                    broken if place == "chat" else good)
                    self.assert_put_rejected(document, "invalid_limits")

    def test_missing_or_extra_limit_keys_are_rejected(self):
        good = {"per_day": 5, "per_hour": 5}
        cases = [
            ({"enabled": True, "purposes": {"chat": good}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": True, "total": good, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": True, "total": {"per_day": 5}, "purposes": {"chat": good}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": True, "total": dict(good, per_minute=1), "purposes": {"chat": good}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": True, "total": good, "purposes": {}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": True, "total": good, "purposes": {"chat": good, "study": good}, "changed_by": "a"}, "invalid_limits"),
            ({"total": good, "purposes": {"chat": good}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": "yes", "total": good, "purposes": {"chat": good}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": 1, "total": good, "purposes": {"chat": good}, "changed_by": "a"}, "invalid_limits"),
            ({"enabled": True, "total": good, "purposes": {"chat": good}, "changed_by": "a", "secret": "x"}, "unknown_field"),
        ]
        for document, code in cases:
            with self.subTest(document=document):
                self.assert_put_rejected(document, code)

    def test_bad_changed_by_is_rejected(self):
        good = {"per_day": 5, "per_hour": 5}
        for changed_by in ("", "   ", "가" * 201, "line\nbreak", "tab\there", 12, None):
            with self.subTest(changed_by=changed_by):
                document = self.limits_document(good, good, changed_by="placeholder")
                document["changed_by"] = changed_by
                self.assert_put_rejected(document, "invalid_changed_by")
        document = self.limits_document(good, good)
        del document["changed_by"]
        self.assert_put_rejected(document, "invalid_changed_by")

    def test_non_object_body_is_rejected(self):
        for body in (b"[1]", b"not json", b'"text"'):
            with self.subTest(body=body):
                status, data = self.raw_request("PUT", "/limits", body, {
                    SETTINGS_SECRET_HEADER: TEST_SETTINGS_SECRET, "Content-Length": str(len(body))})
                self.assert_error((status, json.loads(data)), 422, "invalid_body")
