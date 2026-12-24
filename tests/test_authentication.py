"""인증 — 호출용 비밀값(POST /runs)과 설정용 비밀값(GET /usage · GET/PUT /limits)은 따로다.

없거나 틀리면 401 이고 claude 를 부르지 않고 세지도 않는다. 비밀값이 설정되지 않았으면 전부 닫는다.
설정용 비밀값이 호출용과 같으면 설정 경로를 닫는다(알림 서버의 ALERT_SETTINGS_SECRET 관례).
"""
import hmac
from unittest import mock

from tests.runner_test_case import (
    CALL_SECRET_HEADER, SETTINGS_SECRET_HEADER, TEST_CALL_SECRET, TEST_SETTINGS_SECRET, RunnerTestCase,
)

SETTINGS_ROUTES = (("GET", "/usage", None), ("GET", "/limits", None))


class CallAuthenticationTest(RunnerTestCase):
    def assert_rejected_without_effect(self, result):
        self.assert_error(result, 401, "unauthorized")
        self.assertEqual(self.started_count(), 0, "인증에 실패했는데 claude 를 띄웠다")
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 0, "인증에 실패한 요청이 건수에 들어갔다")
        self.assertEqual(usage["recent"], [], "인증에 실패한 요청이 장부에 남았다")

    def test_missing_secret_header_is_401(self):
        self.assert_rejected_without_effect(self.run_claude(secret=None))

    def test_wrong_secret_is_401(self):
        self.assert_rejected_without_effect(self.run_claude(secret="wrong"))

    def test_settings_secret_does_not_open_runs(self):
        self.assert_rejected_without_effect(self.run_claude(secret=TEST_SETTINGS_SECRET))

    def test_secret_prefix_is_401(self):
        self.assert_rejected_without_effect(self.run_claude(secret=TEST_CALL_SECRET[:-1]))

    def test_non_ascii_secret_header_is_401_not_500(self):
        self.assert_rejected_without_effect(self.run_claude(secret="café-secret"))

    def test_unconfigured_call_secret_rejects_everything(self):
        self.restart_server(call_secret="")
        for secret in ("", None, TEST_CALL_SECRET, TEST_SETTINGS_SECRET):
            with self.subTest(secret=secret):
                self.assert_error(self.run_claude(secret=secret), 401, "unauthorized")
        self.assertEqual(self.started_count(), 0)

    def test_authentication_comes_before_body_validation(self):
        # 인증 없이는 본문의 꼴에 대한 어떤 답도 주지 않는다
        self.assert_error(self.run_claude(secret=None, extra_fields={"model": "opus"}), 401, "unauthorized")

    def test_comparison_uses_constant_time_function_for_any_length(self):
        compared = []
        original = hmac.compare_digest

        def recording_compare(provided, expected):
            compared.append((provided, expected))
            return original(provided, expected)

        with mock.patch.object(hmac, "compare_digest", side_effect=recording_compare):
            self.assert_error(self.run_claude(secret="x"), 401, "unauthorized")
        self.assertTrue(compared, "비밀값 비교가 hmac.compare_digest 를 거치지 않았다(길이가 다른 값도 거쳐야 한다)")
        provided_values = [value.decode() if isinstance(value, bytes) else value for value, _ in compared]
        self.assertIn("x", provided_values)


class SettingsAuthenticationTest(RunnerTestCase):
    raise_limits_in_setup = False

    def assert_all_settings_routes_rejected(self, secret):
        for method, path, document in SETTINGS_ROUTES + (("PUT", "/limits", self.limits_document(
                {"per_day": 5, "per_hour": 5}, {"per_day": 5, "per_hour": 5})),):
            with self.subTest(method=method, path=path, secret=secret):
                self.assert_error(self.settings_request(method, path, document, secret=secret), 401, "unauthorized")

    def test_missing_or_wrong_settings_secret_is_401(self):
        for secret in (None, "", "wrong", TEST_SETTINGS_SECRET[:-1]):
            self.assert_all_settings_routes_rejected(secret)

    def test_call_secret_does_not_open_settings(self):
        self.assert_all_settings_routes_rejected(TEST_CALL_SECRET)

    def test_rejected_put_does_not_change_limits(self):
        self.assert_all_settings_routes_rejected("wrong")
        status, payload = self.settings_request("GET", "/limits")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], {"per_day": 430, "per_hour": 105})

    def test_unconfigured_settings_secret_closes_settings(self):
        self.restart_server(settings_secret="")
        for secret in ("", TEST_SETTINGS_SECRET, TEST_CALL_SECRET):
            self.assert_all_settings_routes_rejected(secret)

    def test_settings_secret_equal_to_call_secret_closes_settings(self):
        self.restart_server(settings_secret=TEST_CALL_SECRET)
        self.assert_all_settings_routes_rejected(TEST_CALL_SECRET)

    def test_settings_secret_equal_to_call_secret_keeps_runs_open(self):
        # 설정 경로만 닫힌다 — 호출 경로는 호출용 비밀값으로 그대로 열린다
        self.restart_server(settings_secret=TEST_CALL_SECRET)
        self.assertEqual(self.run_claude()[0], 200)

    def test_settings_comparison_uses_constant_time_function(self):
        compared = []
        original = hmac.compare_digest

        def recording_compare(provided, expected):
            compared.append(provided)
            return original(provided, expected)

        with mock.patch.object(hmac, "compare_digest", side_effect=recording_compare):
            self.assert_error(self.settings_request("GET", "/limits", secret="y"), 401, "unauthorized")
        provided_values = [value.decode() if isinstance(value, bytes) else value for value in compared]
        self.assertIn("y", provided_values, "설정용 비밀값 비교가 hmac.compare_digest 를 거치지 않았다")

    def test_settings_header_name(self):
        status, _ = self.json_request("GET", "/limits", None, {SETTINGS_SECRET_HEADER: TEST_SETTINGS_SECRET})
        self.assertEqual(status, 200)
        status, _ = self.json_request("GET", "/limits", None, {CALL_SECRET_HEADER: TEST_SETTINGS_SECRET})
        self.assertEqual(status, 401)
