"""자격의 격리 — 구독 토큰은 claude 프로세스에게만 가고, 어떤 응답 · 헬스 · 로그 · 장부 · 예외 글에도 없다.

claude 의 환경은 실행 자리가 정한 이름만 받는다(물려받은 환경에서 위험한 이름이 새지 않게).
"""
import hashlib
import json
import os
import subprocess
import sys
from unittest import mock

from tests.runner_test_case import (
    STDERR_MARKER, TEST_CALL_SECRET, TEST_SETTINGS_SECRET, TEST_TOKEN, TOKEN_ENVIRONMENT_NAME, RunnerTestCase,
)

# claude 의 환경에 있어도 되는 이름 — 이 밖의 이름은 하나도 넘기지 않는다
ALLOWED_ENVIRONMENT_NAMES = {"PATH", "HOME", "LANG", "LC_ALL", TOKEN_ENVIRONMENT_NAME, "CLAUDE_CODE_DISABLE_FILE_MENTIONS"}
# 실행 자리의 환경에 있어도 claude 에게 가면 차단이 풀리거나 과금 · 자격이 바뀌는 이름들
DANGEROUS_RUNNER_ENVIRONMENT = {
    "ANTHROPIC_API_KEY": "api-key-should-not-pass",
    "ANTHROPIC_BASE_URL": "http://attacker.invalid",
    "CLAUDE_CONFIG_DIR": "/somewhere/else",
    "CLAUDE_CODE_MANAGED_SETTINGS_PATH": "/managed.json",
    "CLAUDE_CODE_PLUGIN_DIRS": "/plugins",
    "CLAUDE_RUNNER_SECRET": TEST_CALL_SECRET,
    "CLAUDE_RUNNER_SETTINGS_SECRET": TEST_SETTINGS_SECRET,
    "RUNNER_TEST_PLANTED_KEY": "planted-value",
}


class ClaudeEnvironmentTest(RunnerTestCase):
    def run_with_runner_environment(self, extra=None):
        environment = dict(DANGEROUS_RUNNER_ENVIRONMENT)
        environment.update(extra or {})
        with mock.patch.dict(os.environ, environment):
            self.assertIn("HOME", os.environ)
            self.assertIn("PATH", os.environ)
            _, _, entry = self.run_and_get_record()
        return entry

    def test_token_is_passed_to_claude_under_its_name(self):
        entry = self.run_with_runner_environment()
        self.assertEqual(entry["token_sha256"], hashlib.sha256(TEST_TOKEN.encode("utf-8")).hexdigest(),
                         f"claude 의 환경에 {TOKEN_ENVIRONMENT_NAME} 가 설정의 토큰 값으로 없다")

    def test_token_is_not_in_arguments(self):
        entry = self.run_with_runner_environment()
        self.assertFalse(any(TEST_TOKEN in argument for argument in entry["argv"]), "토큰이 인자에 있다")

    def test_runner_secrets_are_not_in_claude_environment(self):
        entry = self.run_with_runner_environment()
        self.assertFalse(entry["secret_value_in_environment"], "실행 자리의 비밀값이 claude 의 환경에 있다(이름과 무관하게 값으로 찾음)")

    def test_only_allowed_environment_names_reach_claude(self):
        entry = self.run_with_runner_environment()
        unexpected = set(entry["environment_names"]) - ALLOWED_ENVIRONMENT_NAMES
        self.assertEqual(unexpected, set(), f"claude 의 환경에 허용 밖의 이름이 있다: {sorted(unexpected)}")

    def test_home_and_path_reach_claude(self):
        entry = self.run_with_runner_environment()
        self.assertIn("HOME", entry["environment_names"])
        self.assertIn("PATH", entry["environment_names"])

    def test_file_mentions_are_disabled_even_if_runner_environment_enables_them(self):
        entry = self.run_with_runner_environment({"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "0"})
        self.assertEqual(entry["file_mentions_setting"], "1", "CLAUDE_CODE_DISABLE_FILE_MENTIONS 가 1 로 덮이지 않았다")

    def test_runner_environment_token_does_not_replace_configured_token(self):
        # 실행 자리는 설정에서 읽은 토큰만 넘긴다 — 프로세스 환경에 다른 값이 있어도 그것을 넘기지 않는다
        entry = self.run_with_runner_environment({TOKEN_ENVIRONMENT_NAME: "other-token-from-process-environment"})
        self.assertEqual(entry["token_sha256"], hashlib.sha256(TEST_TOKEN.encode("utf-8")).hexdigest())


class TokenLeakTest(RunnerTestCase):
    """토큰 · 비밀값이 응답 본문 · 헬스 · 로그 · 장부 · 예외 글에 나가지 않는다 — 표시 글자로 찾는다."""

    SENSITIVE_TEXTS = (TEST_TOKEN, TEST_CALL_SECRET, TEST_SETTINGS_SECRET)

    def assert_no_sensitive_text(self, where, text):
        for sensitive in self.SENSITIVE_TEXTS + ("TOKEN-MARKER",):
            self.assertNotIn(sensitive, text, f"{where} 에 토큰 · 비밀값이 있다")

    def assert_nothing_leaked(self, response_texts, standard_output, standard_error):
        for index, text in enumerate(response_texts):
            self.assert_no_sensitive_text(f"응답 {index}", text)
        self.assert_no_sensitive_text("표준 출력(로그)", standard_output.getvalue())
        self.assert_no_sensitive_text("표준 오류", standard_error.getvalue())
        self.assertNotIn(STDERR_MARKER, standard_output.getvalue() + standard_error.getvalue(),
                         "claude 의 표준 오류가 로그로 나갔다")
        self.assertNotIn(TEST_TOKEN.encode("utf-8"), self.ledger_bytes(), "장부 파일에 토큰이 있다")

    def exchange_texts(self, mode):
        self.set_mode(mode)
        status, payload = self.run_claude(request_id=f"leak-{mode}")
        texts = [json.dumps(payload, ensure_ascii=False)]
        texts.append(json.dumps(self.health()[1], ensure_ascii=False))
        texts.append(json.dumps(self.settings_request("GET", "/usage")[1], ensure_ascii=False))
        texts.append(json.dumps(self.settings_request("GET", "/limits")[1], ensure_ascii=False))
        return status, payload, texts

    def test_claude_failure_printing_token_to_stderr_does_not_leak(self):
        with self.captured_output() as (standard_output, standard_error):
            status, payload, texts = self.exchange_texts("fail")
        self.assert_error((status, payload), 502, "claude_failed")
        self.assertNotIn(STDERR_MARKER, texts[0], "claude 의 표준 오류가 응답에 실렸다")
        self.assert_nothing_leaked(texts, standard_output, standard_error)

    def test_plain_failure_printing_token_to_stderr_does_not_leak(self):
        with self.captured_output() as (standard_output, standard_error):
            status, payload, texts = self.exchange_texts("fail_plain")
        self.assert_error((status, payload), 502, "claude_failed")
        self.assert_nothing_leaked(texts, standard_output, standard_error)

    def test_error_result_carrying_token_is_not_passed_on(self):
        with self.captured_output() as (standard_output, standard_error):
            status, payload, texts = self.exchange_texts("json_is_error")
        self.assert_error((status, payload), 502, "claude_failed")
        self.assert_nothing_leaked(texts, standard_output, standard_error)

    def test_success_does_not_leak(self):
        with self.captured_output() as (standard_output, standard_error):
            status, payload, texts = self.exchange_texts("json")
        self.assertEqual(status, 200, payload)
        self.assert_nothing_leaked(texts, standard_output, standard_error)

    def test_exception_text_carrying_token_does_not_leak(self):
        # 띄우는 단계의 예외 글에 토큰이 섞인 경우 — 응답은 고정된 코드, 로그에도 예외 글이 없다
        with self.captured_output() as (standard_output, standard_error):
            with mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed " + TEST_TOKEN)):
                status, payload = self.run_claude(request_id="leak-exception")
            texts = [json.dumps(payload, ensure_ascii=False),
                     json.dumps(self.settings_request("GET", "/usage")[1], ensure_ascii=False)]
        self.assert_error((status, payload), 500, "internal")
        self.assert_nothing_leaked(texts, standard_output, standard_error)

    def test_config_text_form_does_not_show_secrets(self):
        # 설정 객체가 예외 · 로그에 찍혀도 값이 드러나지 않는다
        text = repr(self.config) + str(self.config)
        self.assert_no_sensitive_text("설정 객체의 글", text)


class RunnerEnvironmentIsNotReadableTest(RunnerTestCase):
    """실행 자리는 뜰 때 자기를 덤프 불가로 둔다 — 같은 사용자로 도는 claude 가 /proc/<실행 자리>/environ 에서
    호출용 · 설정용 비밀값과 토큰을 읽지 못한다(도구 차단이 풀렸을 때의 심층 방어).

    테스트 프로세스 자신은 덤프 가능한 채로 두려고 실행 자리를 `python -m runner` 별도 프로세스로 띄운다.
    """

    def setUp(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("리눅스가 아니다 — /proc/<pid>/environ 과 prctl(PR_SET_DUMPABLE) 이 없어 "
                          "claude 가 실행 자리의 환경을 읽지 못하는지 보지 못했다(이 서비스는 리눅스 컨테이너에서만 돈다)")
        super().setUp()
        self.server_process = self.use_runner_process()

    def read_attempt(self):
        with open(self.parent_environment_path, encoding="utf-8") as attempt_file:
            return json.load(attempt_file)

    def test_claude_cannot_read_runner_environment(self):
        self.set_mode("read_parent_environment")
        status, payload = self.run_claude(request_id="read-parent-1")
        self.assertEqual(status, 200, f"가짜 claude 가 평소대로 돌지 못했다: {payload}")
        attempt = self.read_attempt()
        self.assertEqual(attempt["parent_pid"], self.server_process.pid,
                         "가짜 claude 의 부모가 실행 자리가 아니다(무엇을 읽어 봤는지 모른다)")
        self.assertEqual(attempt["parent_outcome"], "permission_denied",
                         f"claude 가 실행 자리의 /proc/<pid>/environ 을 읽었다(덤프 불가가 아니다): {attempt}")
        self.assertIsNot(attempt["parent_has_secret"], True, "claude 가 실행 자리의 비밀값 · 토큰을 읽었다")

    def test_claude_can_still_read_its_own_environment(self):
        self.set_mode("read_parent_environment")
        status, payload = self.run_claude(request_id="read-self-1")
        self.assertEqual(status, 200, payload)
        attempt = self.read_attempt()
        self.assertEqual(attempt["self_outcome"], "read", f"claude 가 자기 환경을 읽지 못한다: {attempt}")
        self.assertIs(attempt["self_has_token_name"], True, "claude 의 환경에 토큰 이름이 없다")

    def test_runner_process_environment_file_is_owned_by_root(self):
        # 덤프 불가인 프로세스의 /proc/<pid>/ 파일은 root 의 것으로 보인다 — 바깥에서 본 덤프 불가의 표시
        owner = os.stat(f"/proc/{self.server_process.pid}/environ").st_uid
        self.assertEqual(owner, 0, f"실행 자리의 /proc/<pid>/environ 소유자가 root 가 아니다(uid {owner}) — 덤프 가능하다")
