"""조각 8 — API 키를 먼저 쓰고, 크레딧 · 키의 문제일 때만 구독으로 넘긴다(명세 §28).

정한 계약(이 파일의 글자가 정본):
- 설정: `RunnerConfig.api_key`(repr 에 없다 · 기본 "") ← 환경 변수 `CLAUDE_RUNNER_API_KEY`. 비면 지금 그대로.
- 첫 자식(API 의 길): 환경에 `ANTHROPIC_API_KEY`=설정의 키 · `CLAUDE_CODE_OAUTH_TOKEN` 없음 · 인자 · 작업 폴더 · 표준 입력은
  구독의 길과 같다. 둘째 자식(구독의 길): `ANTHROPIC_API_KEY` 없음 · 토큰 있음(지금의 환경 그대로).
- 넘기는 닫힌 목록 — 첫 자식의 표준 출력이 JSON 객체이고 `is_error` 가 참(True)이며 `api_error_status` 가 정수(bool 아님)일 때만:
    401 · 403                                       → fallback=api_key_rejected
    402                                             → fallback=api_credit_exhausted
    400 이고 `result` 글에 "credit balance is too low"(대소문자 무시) → fallback=api_credit_exhausted
  종료 코드는 0 이든 아니든 같다(실측의 꼴은 1). 그 밖은 넘기지 않고 지금의 판정.
- 식히기: 넘긴 때(서버의 주입 시계 `clock`)부터 600초 동안 첫 시도를 건너뛴다 — 지난 시간 < 600 이면 식히는 중, = 600 이면 API 부터.
  메모리에만(다시 뜨면 API 부터). 넘긴 뒤 구독의 길이 실패해도 식힌다.
- 로그: 호출 한 건에 run 줄 하나. 키가 있으면 claude 를 띄운 호출의 줄에 `path=api|subscription`(결과를 낸 자식의 길) ·
  그 호출에서 넘겼으면 `fallback=api_key_rejected|api_credit_exhausted`. 키가 없으면 두 칸 모두 없다(앞 판의 줄 그대로).
- 장부: `GET /usage` 의 `paths` = {"api": {"today", "last_hour"}, "subscription": {"today", "last_hour"}} — 세는 결과의 줄을
  결과를 낸 길로 센다(넘긴 호출은 subscription 하나). 최근 목록(`recent`)의 칸은 그대로. 키가 없으면 `paths` 칸이 없다.
- 헬스: 키가 있으면 `api_path`("active" | "cooling") · `api_cooling_seconds`(정수 — active 면 0, cooling 이면 남은 초의 올림)를
  더한다. 키가 없으면 칸이 없다(= "키 없음" · 앞 판의 칸 그대로). 식히는 중이어도 status 는 바뀌지 않는다.
- 상한 · 장부의 건수: 넘긴 호출은 한 번. 이어지는 실패: 넘긴 뒤 구독의 길이 성공하면 0, 실패하면 +1(한 번).
- 키는 있고 구독 토큰이 없으면: API 의 길은 돈다 · 넘겨야 할 때 둘째 자식을 띄우지 않고 503 token_missing.
"""
import contextlib
import hashlib
import http.client
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from unittest import mock

from runner import server as runner_server
from runner.config import RunnerConfig
from runner.usage_ledger import UsageLedger
from tests.runner_test_case import (
    CALL_SECRET_HEADER, EXPECTED_CHAT_ARGUMENTS, FAKE_USAGE, TEST_CALL_SECRET, TEST_SETTINGS_SECRET, TEST_TOKEN,
    TESTS_DIRECTORY, TOKEN_ENVIRONMENT_NAME, RunnerTestCase, analysis_purpose_for_tests, chat_purpose_for_tests,
    process_state,
)

TEST_API_KEY = "fake-api-key-KEYMARKER-7a3c"
API_KEY_NAME = "ANTHROPIC_API_KEY"
API_ANSWER = "answer through the API path APIANSWER-1f"
SUBSCRIPTION_ANSWER = "answer through the subscription path SUBANSWER-2e"
COOLDOWN_SECONDS = 600
FAILING_THRESHOLD = 3

OLD_HEALTH_KEYS = {"status", "ledger_readable", "ledger_writable", "claude_available", "token_configured",
                   "running", "enabled", "consecutive_failures"}
NEW_HEALTH_KEYS = OLD_HEALTH_KEYS | {"api_path", "api_cooling_seconds"}
SUBSCRIPTION_ENVIRONMENT_NAMES = {"PATH", "HOME", "LANG", "LC_ALL", TOKEN_ENVIRONMENT_NAME,
                                  "CLAUDE_CODE_DISABLE_FILE_MENTIONS"}
API_ENVIRONMENT_NAMES = {"PATH", "HOME", "LANG", "LC_ALL", API_KEY_NAME, "CLAUDE_CODE_DISABLE_FILE_MENTIONS"}
FALLBACK_WORDS = {"api_key_rejected", "api_credit_exhausted"}
PATH_WORDS = {"api", "subscription"}
CREDIT_MESSAGE = ("Your credit balance is too low to access the Anthropic API. "
                  "Please go to Plans & Billing to upgrade or purchase credits.")


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def api_error_output(status, message="Invalid API key · Fix external API key", **overrides):
    """11-27 의 실측 꼴(틀린 키의 claude -p --output-format json) — 바꿀 칸만 덮는다."""
    document = {"type": "result", "subtype": "success", "is_error": True, "duration_ms": 120,
                "duration_api_ms": 0, "num_turns": 1, "result": message, "session_id": "fake-session",
                "total_cost_usd": 0, "terminal_reason": "api_error", "api_error_status": status,
                "api_error_type": "authentication_error", "api_error_origin": "api",
                "usage": {"input_tokens": 0, "output_tokens": 0,
                          "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
    document.update(overrides)
    return json.dumps(document, ensure_ascii=False)


def success_output(text):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                       "session_id": "fake-session", "total_cost_usd": 0.003, "usage": FAKE_USAGE},
                      ensure_ascii=False)


# 첫 자식이 이것으로 끝나면 둘째(구독의 길)가 뜬다 — (이름, 행동, 까닭)
FALLBACK_CASES = (
    ("401_exit_1", {"stdout": api_error_output(401), "exit": 1}, "api_key_rejected"),
    ("401_exit_0", {"stdout": api_error_output(401), "exit": 0}, "api_key_rejected"),
    ("403", {"stdout": api_error_output(403, "Forbidden", api_error_type="permission_error"), "exit": 1},
     "api_key_rejected"),
    ("402", {"stdout": api_error_output(402, "Billing problem", api_error_type="billing_error"), "exit": 1},
     "api_credit_exhausted"),
    ("400_credit", {"stdout": api_error_output(400, CREDIT_MESSAGE, api_error_type="invalid_request_error"),
                    "exit": 1}, "api_credit_exhausted"),
    ("400_credit_lowercase", {"stdout": api_error_output(400, "credit balance is too low",
                                                         api_error_type="invalid_request_error"), "exit": 1},
     "api_credit_exhausted"),
)

# 첫 자식이 이것으로 끝나면 둘째는 뜨지 않는다 — (이름, 행동, 기대 상태, 기대 코드)
NO_FALLBACK_CASES = (
    ("429", {"stdout": api_error_output(429, "Rate limited", api_error_type="rate_limit_error"), "exit": 1},
     502, "claude_failed"),
    ("529", {"stdout": api_error_output(529, "Overloaded", api_error_type="overloaded_error"), "exit": 1},
     502, "claude_failed"),
    ("500", {"stdout": api_error_output(500, "Internal", api_error_type="api_error"), "exit": 1},
     502, "claude_failed"),
    ("404", {"stdout": api_error_output(404, "Not found", api_error_type="not_found_error"), "exit": 1},
     502, "claude_failed"),
    ("400_other", {"stdout": api_error_output(400, "prompt is too long", api_error_type="invalid_request_error"),
                   "exit": 1}, 502, "claude_failed"),
    ("is_error_without_status", {"stdout": json.dumps({"type": "result", "is_error": True,
                                                       "result": "Invalid API key"}), "exit": 1},
     502, "claude_failed"),
    ("exit_only_no_output", {"stdout": "", "exit": 1}, 502, "claude_failed"),
    ("plain_text_401", {"stdout": "Error: 401 Invalid API key credit balance is too low", "exit": 1},
     502, "claude_failed"),
    ("status_as_text", {"stdout": api_error_output("401"), "exit": 1}, 502, "claude_failed"),
    ("status_as_bool", {"stdout": api_error_output(True), "exit": 1}, 502, "claude_failed"),
    ("status_as_float", {"stdout": api_error_output(401.0), "exit": 1}, 502, "claude_failed"),
    ("status_as_list", {"stdout": api_error_output([401]), "exit": 1}, 502, "claude_failed"),
    ("status_null", {"stdout": api_error_output(None), "exit": 1}, 502, "claude_failed"),
    ("is_error_text", {"stdout": api_error_output(401, is_error="true"), "exit": 1}, 502, "claude_failed"),
    ("json_array", {"stdout": json.dumps([{"is_error": True, "api_error_status": 401}]), "exit": 1},
     502, "claude_failed"),
    ("broken_json", {"stdout": '{"is_error": true, "api_error_status": 401', "exit": 0}, 502, "bad_output"),
    ("huge_output", {"huge": 2 * 1024 * 1024, "exit": 0}, 502, "bad_output"),
)


class ApiKeyTestCase(RunnerTestCase):
    """가짜 claude 를 두 길의 가짜로 바꾸고 설정에 키를 둔다(api_key = "" 인 갈래는 하위 클래스가 바꾼다)."""
    api_key = TEST_API_KEY

    def install_fake_claude(self):
        config_path = os.path.join(self.work_root, "fake-claude-two-paths-config.json")
        with open(config_path, "w", encoding="utf-8") as config_file:
            json.dump({
                "record_path": self.record_path, "control_path": self.control_path,
                "release_path": self.release_path, "started_path": self.started_path,
                "grandchild_path": self.grandchild_path,
                "running_lock_path": os.path.join(self.work_root, "running.lock"),
                "running_count_path": os.path.join(self.work_root, "running.count"),
                "call_secret": TEST_CALL_SECRET, "settings_secret": TEST_SETTINGS_SECRET,
                "api_key": TEST_API_KEY, "token": TEST_TOKEN,
                "answers": {"api": API_ANSWER, "subscription": SUBSCRIPTION_ANSWER},
                "usage": FAKE_USAGE,
            }, config_file)
        with open(os.path.join(TESTS_DIRECTORY, "fake_claude_two_paths.py"), encoding="utf-8") as source_file:
            source = source_file.read()
        source = source.replace("CONFIG_PATH = None  # 복사할 때 채운다", f"CONFIG_PATH = {config_path!r}", 1)
        fake_path = os.path.join(self.work_root, "bin", "claude")
        os.mkdir(os.path.dirname(fake_path))
        with open(fake_path, "w", encoding="utf-8") as fake_file:
            fake_file.write(f"#!{sys.executable} -I\n" + source)
        os.chmod(fake_path, 0o755)
        return fake_path

    def make_config(self, **overrides):
        overrides.setdefault("api_key", self.api_key)
        return super().make_config(**overrides)

    # --- 가짜의 행동 ---
    def set_paths(self, api=None, subscription=None):
        with open(self.control_path, "w", encoding="utf-8") as control_file:
            json.dump({"api": api or {}, "subscription": subscription or {}}, control_file)

    def reject_api_key(self, subscription=None):
        self.set_paths(api={"stdout": api_error_output(401), "exit": 1}, subscription=subscription)

    # --- 기록 ---
    def paths_started(self):
        return [entry["path"] for entry in self.records()]

    def run_lines(self, output, request_id):
        return [line for line in output.splitlines() if line.startswith(f"{request_id}:claude-runner:run ")]

    def run_and_capture(self, request_id, prompt="hello", purpose="chat"):
        with self.captured_output() as (standard_output, standard_error):
            result = self.run_claude(prompt=prompt, purpose=purpose, request_id=request_id)
        lines = self.run_lines(standard_output.getvalue(), request_id)
        self.assertEqual(len(lines), 1, f"호출 한 건의 run 줄이 하나가 아니다: {standard_output.getvalue().splitlines()}")
        return result, lines[0], standard_output.getvalue() + standard_error.getvalue()

    def log_fields(self, line):
        return dict(re.findall(r"(?:^|\s)(path|fallback)=(\S+)", line))

    def fallback_and_reset_records(self):
        """한 번 넘겨 식히기를 시작하고 기록을 비운다."""
        self.reject_api_key()
        status, payload = self.run_claude(request_id="start-cooling")
        self.assertEqual(status, 200, f"넘긴 호출이 구독의 길로 답하지 못했다: {payload}")
        self.assertEqual(self.paths_started(), ["api", "subscription"])
        self.clear_records()


# ---------------------------------------------------------------- 1. 키가 없으면 지금 그대로
class NoApiKeyTest(ApiKeyTestCase):
    api_key = ""

    def test_one_child_on_the_subscription_path(self):
        status, payload = self.run_claude(request_id="no-key-1")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], SUBSCRIPTION_ANSWER)
        entries = self.records()
        self.assertEqual([entry["path"] for entry in entries], ["subscription"])
        self.assertEqual(set(entries[0]["environment_names"]) - SUBSCRIPTION_ENVIRONMENT_NAMES, set())
        self.assertEqual(entries[0]["argv"], EXPECTED_CHAT_ARGUMENTS)

    def test_key_shaped_failure_is_not_retried_without_a_key(self):
        # 구독의 길이 401 의 꼴로 끝나도 다른 길이 없다 — 지금의 판정 하나
        self.set_paths(subscription={"stdout": api_error_output(401), "exit": 1})
        self.assert_error(self.run_claude(request_id="no-key-401"), 502, "claude_failed")
        self.assertEqual(self.started_count(), 1, "키가 없는데 자식을 둘 띄웠다")

    def test_log_line_has_no_path_fields(self):
        _, line, _ = self.run_and_capture("no-key-log")
        self.assertNotIn("path=", line, "키가 없는데 run 줄이 바뀌었다")
        self.assertNotIn("fallback=", line)
        self.assertRegex(line, r"^no-key-log:claude-runner:run purpose=chat result=succeeded duration_ms=\d+")

    def test_health_keeps_the_old_fields(self):
        status, payload = self.health()
        self.assertEqual(status, 200, payload)
        self.assertEqual(set(payload), OLD_HEALTH_KEYS, "키가 없는데 헬스의 칸이 바뀌었다(= 키 없음은 칸이 없음)")

    def test_process_environment_key_does_not_turn_on_the_api_path(self):
        # 실행 자리 자신의 환경에 ANTHROPIC_API_KEY 가 있어도 설정의 키가 아니다 — 자식에게 가지 않는다
        with mock.patch.dict(os.environ, {API_KEY_NAME: "fake-api-key-from-process-env-9d"}):
            status, payload = self.run_claude(request_id="no-key-env")
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.paths_started(), ["subscription"])
        self.assertNotIn(API_KEY_NAME, self.records()[0]["environment_names"])


class ApiKeyConfigTest(ApiKeyTestCase):
    def test_config_reads_the_key_from_its_own_name(self):
        config = RunnerConfig.from_environment({"CLAUDE_RUNNER_API_KEY": TEST_API_KEY})
        self.assertEqual(config.api_key, TEST_API_KEY)

    def test_missing_or_empty_key_is_empty(self):
        self.assertEqual(RunnerConfig.from_environment({}).api_key, "")
        self.assertEqual(RunnerConfig.from_environment({"CLAUDE_RUNNER_API_KEY": ""}).api_key, "")

    def test_anthropic_api_key_in_runner_environment_is_not_the_setting(self):
        # 실행 자리의 환경에 ANTHROPIC_API_KEY 라는 이름으로 두는 것은 설정이 아니다(명세 §28)
        self.assertEqual(RunnerConfig.from_environment({API_KEY_NAME: TEST_API_KEY}).api_key, "")

    def test_config_text_form_does_not_show_the_key(self):
        config = self.make_config()
        self.assertNotIn(TEST_API_KEY, repr(config) + str(config))
        self.assertNotIn("KEYMARKER", repr(config) + str(config))


# ---------------------------------------------------------------- 2. 첫 시도는 API 의 길
class ApiPathFirstTest(ApiKeyTestCase):
    def test_success_runs_one_child_on_the_api_path(self):
        status, payload = self.run_claude(request_id="api-ok")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], API_ANSWER)
        self.assertEqual(self.paths_started(), ["api"], "성공했는데 자식이 하나가 아니거나 API 의 길이 아니다")

    def test_api_child_has_the_key_and_no_token(self):
        self.run_claude(request_id="api-env")
        entry = self.records()[0]
        self.assertEqual(entry["api_key_sha256"], sha256(TEST_API_KEY), "첫 자식의 ANTHROPIC_API_KEY 가 설정의 키가 아니다")
        self.assertIsNone(entry["token_sha256"], "첫 자식의 환경에 구독 토큰이 함께 있다")
        self.assertEqual(entry["names_holding_configured_token"], [], "첫 자식의 환경 어딘가에 토큰의 값이 있다")
        self.assertEqual(entry["names_holding_configured_key"], [API_KEY_NAME], "키가 다른 이름으로도 넘어갔다")
        self.assertEqual(set(entry["environment_names"]) - API_ENVIRONMENT_NAMES, set(),
                         "첫 자식의 환경에 허용 밖의 이름이 있다")
        self.assertEqual(entry["file_mentions_setting"], "1")
        self.assertFalse(entry["secret_value_in_environment"])

    def test_both_children_get_the_same_arguments_directory_and_input(self):
        self.reject_api_key()
        status, payload = self.run_claude(prompt="같은 프롬프트 SAMEPROMPT", request_id="same-args")
        self.assertEqual(status, 200, payload)
        api_entry, subscription_entry = self.records()
        self.assertEqual(api_entry["argv"], EXPECTED_CHAT_ARGUMENTS)
        self.assertEqual(subscription_entry["argv"], EXPECTED_CHAT_ARGUMENTS)
        self.assertEqual(api_entry["stdin_sha256"], subscription_entry["stdin_sha256"], "두 자식의 표준 입력이 다르다")
        self.assertEqual((api_entry["listing"], subscription_entry["listing"]), ([], []), "작업 폴더가 비어 있지 않다")
        self.assertNotEqual(api_entry["cwd"], os.path.realpath(self.launch_directory))
        self.assertNotEqual(subscription_entry["cwd"], os.path.realpath(self.launch_directory))
        self.assert_temp_root_empty()

    def test_process_environment_key_does_not_replace_the_configured_key(self):
        with mock.patch.dict(os.environ, {API_KEY_NAME: "fake-api-key-from-process-env-9d",
                                          "CLAUDE_RUNNER_API_KEY": "fake-api-key-runner-env-4c"}):
            self.reject_api_key()
            self.run_claude(request_id="env-key")
        api_entry, subscription_entry = self.records()
        self.assertEqual(api_entry["api_key_sha256"], sha256(TEST_API_KEY))
        self.assertNotIn(API_KEY_NAME, subscription_entry["environment_names"])
        self.assertNotIn("CLAUDE_RUNNER_API_KEY", api_entry["environment_names"])
        self.assertNotIn("CLAUDE_RUNNER_API_KEY", subscription_entry["environment_names"])

    def test_no_child_ever_gets_both_or_neither(self):
        self.reject_api_key()
        self.run_claude(request_id="both-1")
        self.run_claude(request_id="both-2")
        self.clock.advance(seconds=COOLDOWN_SECONDS)
        self.set_paths()
        self.run_claude(request_id="both-3")
        self.assertEqual(set(self.paths_started()) - PATH_WORDS, set(), f"두 자격을 함께 · 하나도 없이 받은 자식: {self.paths_started()}")

    def test_api_path_runs_without_a_subscription_token(self):
        self.restart_server(oauth_token="")
        status, payload = self.run_claude(request_id="api-no-token")
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.paths_started(), ["api"])

    def test_fallback_without_a_subscription_token_is_token_missing(self):
        self.restart_server(oauth_token="")
        self.reject_api_key()
        self.assert_error(self.run_claude(request_id="fallback-no-token"), 503, "token_missing")
        self.assertEqual(self.paths_started(), ["api"], "토큰이 없는데 둘째 자식을 띄웠다")


class ApiKeyThroughRunnerProcessTest(ApiKeyTestCase):
    """`python -m runner` 가 환경 변수 CLAUDE_RUNNER_API_KEY 를 읽어 첫 자식에게만 준다(설정의 실제 길)."""

    def runner_process_environment(self):
        environment = super().runner_process_environment()
        environment["CLAUDE_RUNNER_API_KEY"] = TEST_API_KEY
        return environment

    def test_key_from_the_environment_reaches_only_the_first_child(self):
        self.use_runner_process()
        wide = {"per_day": 1000, "per_hour": 1000}
        # 별도 프로세스는 실행 자리의 용도 표 그대로다 — PUT /limits 는 그 용도 전부를 보내야 한다
        from runner.purposes import PURPOSES
        self.set_limits(total=wide, chat=wide, purposes={name: wide for name in PURPOSES})
        self.reject_api_key()
        status, payload = self.run_claude(request_id="process-1")
        self.assertEqual(status, 200, payload)
        api_entry, subscription_entry = self.records()
        self.assertEqual(api_entry["api_key_sha256"], sha256(TEST_API_KEY))
        self.assertIsNone(api_entry["token_sha256"])
        self.assertIsNone(subscription_entry["api_key_sha256"])
        self.assertEqual(subscription_entry["token_sha256"], sha256(TEST_TOKEN))
        self.assertEqual(subscription_entry["names_holding_configured_key"], [])
        for line in self.runner_process.lines():
            self.assertNotIn("KEYMARKER", line)
        self.assertNotIn("KEYMARKER", self.runner_process.standard_error())


# ---------------------------------------------------------------- 3. 넘기는 조건(닫힌 목록)
class FallbackConditionTest(ApiKeyTestCase):
    def test_each_listed_failure_falls_back_to_the_subscription(self):
        for name, behaviour, reason in FALLBACK_CASES:
            with self.subTest(case=name):
                self.restart_server()      # 식히기는 메모리 — 사례마다 API 부터
                self.clear_records()
                self.set_paths(api=behaviour)
                (status, payload), line, _ = self.run_and_capture(f"fallback-{name.replace('_', '-')}")
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["data"]["text"], SUBSCRIPTION_ANSWER, "넘긴 호출의 답이 구독의 길의 답이 아니다")
                self.assertEqual(self.paths_started(), ["api", "subscription"])
                self.assertEqual(self.log_fields(line), {"path": "subscription", "fallback": reason})

    def test_subscription_child_has_the_token_and_no_key(self):
        self.reject_api_key()
        self.run_claude(request_id="sub-env")
        entry = self.records()[1]
        self.assertEqual(entry["token_sha256"], sha256(TEST_TOKEN))
        self.assertIsNone(entry["api_key_sha256"], "구독의 길의 자식에 ANTHROPIC_API_KEY 가 있다")
        self.assertEqual(entry["names_holding_configured_key"], [], "구독의 길의 자식 환경 어딘가에 키의 값이 있다")
        self.assertEqual(set(entry["environment_names"]) - SUBSCRIPTION_ENVIRONMENT_NAMES, set())

    def test_subscription_failure_after_fallback_is_the_call_result(self):
        for name, subscription, status, code in (
                ("failed", {"stdout": api_error_output(401), "exit": 1}, 502, "claude_failed"),
                ("bad_output", {"stdout": "not json", "exit": 0}, 502, "bad_output"),
                ("timeout", {"sleep": 5}, 504, "timeout")):
            with self.subTest(case=name):
                self.restart_server()
                self.clear_records()
                self.reject_api_key(subscription=subscription)
                self.assert_error(self.run_claude(request_id=f"sub-fails-{name.replace('_', '-')}"), status, code)
                self.assertEqual(self.paths_started(), ["api", "subscription"], "구독의 길의 실패 뒤에 또 띄웠다")

    def test_listed_failures_never_start_a_third_child(self):
        self.reject_api_key(subscription={"stdout": api_error_output(401), "exit": 1})
        self.run_claude(request_id="no-third")
        self.assertEqual(self.started_count(), 2)

    def test_analysis_purpose_falls_back_too(self):
        self.purposes = {"chat": chat_purpose_for_tests(), "analysis": analysis_purpose_for_tests()}
        self.restart_server()
        self.set_limits(total={"per_day": 1000, "per_hour": 1000}, chat={"per_day": 1000, "per_hour": 1000})
        self.reject_api_key()
        self.run_claude(purpose="analysis", request_id="analysis-fallback")
        self.assertEqual(self.paths_started(), ["api", "subscription"])
        self.assertIn("--json-schema", self.records()[1]["argv"])
        self.assertEqual(self.records()[0]["argv"], self.records()[1]["argv"])


# ---------------------------------------------------------------- 4. 넘기지 않는 것
class NoFallbackTest(ApiKeyTestCase):
    def test_other_failures_do_not_fall_back(self):
        for name, behaviour, status, code in NO_FALLBACK_CASES:
            with self.subTest(case=name):
                self.restart_server()
                self.clear_records()
                self.set_paths(api=behaviour)
                result, line, _ = self.run_and_capture(f"no-fallback-{name.replace('_', '-')}")
                self.assert_error(result, status, code)
                self.assertEqual(self.paths_started(), ["api"], f"{name} 에 둘째 자식을 띄웠다")
                self.assertEqual(self.log_fields(line), {"path": "api"}, f"{name} 의 줄: {line}")

    def test_timeout_does_not_fall_back(self):
        self.set_paths(api={"sleep": 5})
        self.assert_error(self.run_claude(request_id="api-timeout"), 504, "timeout")
        self.assertEqual(self.paths_started(), ["api"])

    def test_success_answer_mentioning_401_or_credit_is_the_answer(self):
        for name, text in (("401", "HTTP 401 means unauthorized; 403 forbidden; 402 payment"),
                           ("credit", "Your credit balance is too low — 사용자가 물은 글"),
                           ("fields", '{"is_error": true, "api_error_status": 401}')):
            with self.subTest(case=name):
                self.restart_server()
                self.clear_records()
                self.set_paths(api={"stdout": success_output(text), "exit": 0})
                status, payload = self.run_claude(prompt="what does 401 credit mean", request_id=f"text-{name}")
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["data"]["text"], text.strip())
                self.assertEqual(self.paths_started(), ["api"], "답의 글자로 넘김을 판정했다")

    def test_status_field_on_a_success_is_not_a_fallback(self):
        # is_error 가 거짓이면 상태 칸이 있어도 답이다
        self.set_paths(api={"stdout": api_error_output(401, "a real answer", is_error=False), "exit": 0})
        status, payload = self.run_claude(request_id="status-on-success")
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.paths_started(), ["api"])

    def test_non_listed_failure_does_not_start_cooling(self):
        self.set_paths(api={"stdout": api_error_output(429, "Rate limited"), "exit": 1})
        self.run_claude(request_id="rate-1")
        self.set_paths()
        self.run_claude(request_id="rate-2")
        self.assertEqual(self.paths_started(), ["api", "api"], "넘기지 않는 실패가 식히기를 시작했다")
        self.assertEqual(self.health()[1]["api_path"], "active")


# ---------------------------------------------------------------- 5. 식히기 10분
class CoolingTest(ApiKeyTestCase):
    def test_calls_right_after_fallback_go_straight_to_the_subscription(self):
        self.fallback_and_reset_records()
        status, payload = self.run_claude(request_id="cooling-1")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], SUBSCRIPTION_ANSWER)
        self.assertEqual(self.paths_started(), ["subscription"], "식히는 중에 API 의 길을 다시 띄웠다")

    def test_cooling_ends_at_exactly_ten_minutes(self):
        self.fallback_and_reset_records()
        self.set_paths()   # 이제 API 의 길도 성공한다 — 식히는 동안에는 부르지 않으니 보이지 않아야 한다
        self.clock.advance(minutes=9, seconds=59)
        self.run_claude(request_id="at-9-59")
        self.assertEqual(self.paths_started(), ["subscription"], "9분 59초에 API 의 길을 띄웠다")
        self.clock.advance(seconds=1)
        self.clear_records()
        status, payload = self.run_claude(request_id="at-10-00")
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], API_ANSWER)
        self.assertEqual(self.paths_started(), ["api"], "10분이 지났는데 API 부터 하지 않았다")

    def test_health_shows_cooling_and_remaining_seconds(self):
        self.assertEqual(self.health()[1]["api_path"], "active")
        self.assertEqual(self.health()[1]["api_cooling_seconds"], 0)
        self.fallback_and_reset_records()
        status, payload = self.health()
        self.assertEqual(status, 200, f"식히는 중에 헬스의 상태가 바뀌었다: {payload}")
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(set(payload), NEW_HEALTH_KEYS)
        self.assertEqual((payload["api_path"], payload["api_cooling_seconds"]), ("cooling", COOLDOWN_SECONDS))
        self.clock.advance(minutes=9, seconds=59)
        self.assertEqual((self.health()[1]["api_path"], self.health()[1]["api_cooling_seconds"]), ("cooling", 1))
        self.clock.advance(seconds=0.5)
        self.assertEqual((self.health()[1]["api_path"], self.health()[1]["api_cooling_seconds"]), ("cooling", 1),
                         "남은 0.5초를 올림으로 내지 않았다")
        self.clock.advance(seconds=0.5)
        self.assertEqual((self.health()[1]["api_path"], self.health()[1]["api_cooling_seconds"]), ("active", 0))

    def test_cooling_starts_even_when_the_subscription_also_fails(self):
        self.reject_api_key(subscription={"stdout": "not json", "exit": 0})
        self.assert_error(self.run_claude(request_id="both-fail"), 502, "bad_output")
        self.clear_records()
        self.set_paths()
        self.run_claude(request_id="after-both-fail")
        self.assertEqual(self.paths_started(), ["subscription"])

    def test_failure_while_cooling_does_not_try_the_api(self):
        self.fallback_and_reset_records()
        self.set_paths(subscription={"stdout": api_error_output(401), "exit": 1})
        self.assert_error(self.run_claude(request_id="cooling-fail"), 502, "claude_failed")
        self.assertEqual(self.paths_started(), ["subscription"])

    def test_rejected_again_after_cooling_starts_a_new_cooling(self):
        self.fallback_and_reset_records()
        self.clock.advance(seconds=COOLDOWN_SECONDS)
        self.reject_api_key()
        self.run_claude(request_id="again-1")
        self.assertEqual(self.paths_started(), ["api", "subscription"])
        self.assertEqual(self.health()[1]["api_cooling_seconds"], COOLDOWN_SECONDS, "새 식히기가 넘긴 때부터가 아니다")
        self.clear_records()
        self.clock.advance(seconds=COOLDOWN_SECONDS - 1)
        self.run_claude(request_id="again-2")
        self.assertEqual(self.paths_started(), ["subscription"])

    def test_restart_forgets_the_cooling(self):
        self.fallback_and_reset_records()
        self.restart_server()
        self.set_paths()
        self.run_claude(request_id="after-restart")
        self.assertEqual(self.paths_started(), ["api"], "다시 뜬 뒤에도 식히기가 남았다(메모리에만 둔다)")
        self.assertEqual(self.health()[1]["api_path"], "active")

    def test_cooling_log_line_has_no_fallback_word(self):
        self.fallback_and_reset_records()
        _, line, _ = self.run_and_capture("cooling-log")
        self.assertEqual(self.log_fields(line), {"path": "subscription"})


# ---------------------------------------------------------------- 6. 드러내기 — 로그 · 장부 · 상한
class ExposureTest(ApiKeyTestCase):
    def test_api_success_line(self):
        (status, _), line, _ = self.run_and_capture("line-api")
        self.assertEqual(status, 200)
        self.assertEqual(self.log_fields(line), {"path": "api"})
        self.assertRegex(line, r"^line-api:claude-runner:run purpose=chat result=succeeded .*\bpath=api\b")

    def test_fallback_line_has_only_closed_words(self):
        self.set_paths(api={"stdout": api_error_output(401, "Invalid key ODDTEXT", api_error_type="weird_TYPE_word",
                                                       api_error_origin="ORIGIN_word"), "exit": 1})
        _, line, all_output = self.run_and_capture("line-closed")
        fields = self.log_fields(line)
        self.assertIn(fields.get("fallback"), FALLBACK_WORDS)
        self.assertIn(fields.get("path"), PATH_WORDS)
        for outside in ("ODDTEXT", "weird_TYPE_word", "ORIGIN_word", "authentication_error", "Invalid key"):
            self.assertNotIn(outside, all_output, "claude 의 오류 칸 · 글이 로그에 실렸다")

    def test_failed_fallback_line_carries_the_subscription_code(self):
        self.reject_api_key(subscription={"stdout": "not json", "exit": 0})
        _, line, _ = self.run_and_capture("line-sub-fail")
        self.assertIn("result=failed", line)
        self.assertIn("error=bad_output", line)
        self.assertEqual(self.log_fields(line), {"path": "subscription", "fallback": "api_key_rejected"})

    def test_rejections_before_claude_have_no_path(self):
        self.set_limits(total={"per_day": 0, "per_hour": 0}, chat={"per_day": 0, "per_hour": 0})
        result, line, _ = self.run_and_capture("line-limit")
        self.assert_error(result, 429, "limit_reached")
        self.assertNotIn("path=", line)

    def test_fallback_counts_once_against_the_limits(self):
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat={"per_day": 1, "per_hour": 1})
        self.reject_api_key()
        status, payload = self.run_claude(request_id="limit-1")
        self.assertEqual(status, 200, payload)
        usage = self.usage()
        self.assertEqual((usage["total"]["today"], usage["total"]["last_hour"]), (1, 1), "넘긴 호출을 두 번 셌다")
        self.assertEqual(usage["purposes"]["chat"]["today"], 1)
        self.assertEqual([row["request_id"] for row in usage["recent"]], ["limit-1"], "장부의 줄이 하나가 아니다")
        self.assertEqual(usage["recent"][0]["result"], "succeeded")
        self.assert_error(self.run_claude(request_id="limit-2"), 429, "limit_reached")

    def test_two_fallbacks_fit_a_limit_of_two(self):
        self.set_limits(total={"per_day": 2, "per_hour": 2}, chat={"per_day": 2, "per_hour": 2})
        self.reject_api_key()
        self.assertEqual(self.run_claude(request_id="two-1")[0], 200)
        self.clock.advance(seconds=COOLDOWN_SECONDS)
        self.assertEqual(self.run_claude(request_id="two-2")[0], 200)
        self.assertEqual(self.started_count(), 4)

    def test_ledger_counts_by_the_path_that_answered(self):
        self.run_claude(request_id="paths-api")                  # api
        self.reject_api_key()
        self.run_claude(request_id="paths-fallback")             # subscription(넘김)
        self.run_claude(request_id="paths-cooling")              # subscription(식히는 중)
        paths = self.usage()["paths"]
        self.assertEqual(paths, {"api": {"today": 1, "last_hour": 1},
                                 "subscription": {"today": 2, "last_hour": 2}})
        self.clock.advance(minutes=61)
        paths = self.usage()["paths"]
        self.assertEqual((paths["api"]["last_hour"], paths["subscription"]["last_hour"]), (0, 0))
        self.assertEqual((paths["api"]["today"], paths["subscription"]["today"]), (1, 2))

    def test_failed_calls_are_counted_by_their_path(self):
        self.set_paths(api={"stdout": api_error_output(429, "Rate"), "exit": 1})
        self.run_claude(request_id="paths-api-fail")
        self.reject_api_key(subscription={"stdout": "not json", "exit": 0})
        self.run_claude(request_id="paths-sub-fail")
        self.assertEqual(self.usage()["paths"], {"api": {"today": 1, "last_hour": 1},
                                                 "subscription": {"today": 1, "last_hour": 1}})

    def test_recent_rows_keep_their_fields(self):
        self.reject_api_key()
        self.run_claude(request_id="recent-1")
        row = self.usage()["recent"][0]
        self.assertEqual(set(row), {"started_at", "request_id", "purpose", "result", "duration_ms", "usage"})


# ---------------------------------------------------------------- 7. 이어지는 실패(6b)
class ConsecutiveFailuresWithFallbackTest(ApiKeyTestCase):
    def failures(self):
        return self.health()[1]["consecutive_failures"]

    def test_fallback_that_succeeds_is_not_a_failure(self):
        self.set_paths(api={"stdout": api_error_output(500, "x"), "exit": 1})
        self.run_claude(request_id="pre-fail")
        self.assertEqual(self.failures(), 1)
        self.reject_api_key()
        self.assertEqual(self.run_claude(request_id="fallback-ok")[0], 200)
        self.assertEqual(self.failures(), 0, "넘긴 뒤 구독의 길이 성공했는데 실패의 수가 0 이 아니다")

    def test_many_fallbacks_never_make_health_failing(self):
        self.reject_api_key()
        for index in range(FAILING_THRESHOLD + 1):
            self.assertEqual(self.run_claude(request_id=f"many-{index}")[0], 200)
            self.clock.advance(seconds=COOLDOWN_SECONDS)
        status, payload = self.health()
        self.assertEqual((status, payload["status"], payload["consecutive_failures"]), (200, "ok", 0))

    def test_fallback_that_fails_counts_once(self):
        self.reject_api_key(subscription={"stdout": api_error_output(401), "exit": 1})
        self.assert_error(self.run_claude(request_id="fallback-fail-1"), 502, "claude_failed")
        self.assertEqual(self.failures(), 1, "넘긴 호출의 실패를 한 번으로 세지 않았다")
        self.assert_error(self.run_claude(request_id="fallback-fail-2"), 502, "claude_failed")   # 식히는 중
        self.assert_error(self.run_claude(request_id="fallback-fail-3"), 502, "claude_failed")
        status, payload = self.health()
        self.assertEqual((status, payload["status"], payload["consecutive_failures"]), (503, "claude_failing", 3))

    def test_non_listed_api_failure_counts_as_now(self):
        self.set_paths(api={"stdout": api_error_output(429, "Rate"), "exit": 1})
        self.run_claude(request_id="rate-a")
        self.run_claude(request_id="rate-b")
        self.assertEqual(self.failures(), 2)


# ---------------------------------------------------------------- 8. 비밀값이 새지 않는다
class KeyLeakTest(ApiKeyTestCase):
    SENSITIVE = (TEST_API_KEY, "KEYMARKER", TEST_TOKEN, "TOKEN-MARKER")

    def request_with_headers(self, request_id):
        body = json.dumps({"purpose": "chat", "prompt": "hello", "request_id": request_id}).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            connection.request("POST", "/runs", body, {CALL_SECRET_HEADER: TEST_CALL_SECRET,
                                                       "Content-Type": "application/json",
                                                       "Content-Length": str(len(body))})
            response = connection.getresponse()
            headers = "\n".join(f"{name}: {value}" for name, value in response.getheaders())
            return response.status, headers, response.read().decode("utf-8", "replace")
        finally:
            connection.close()

    def surfaces(self, request_id):
        with self.captured_output() as (standard_output, standard_error):
            status, headers, body = self.request_with_headers(request_id)
            texts = {"응답 머리글": headers, "응답 본문": body,
                     "헬스": json.dumps(self.health()[1], ensure_ascii=False),
                     "사용량": json.dumps(self.settings_request("GET", "/usage")[1], ensure_ascii=False),
                     "상한": json.dumps(self.settings_request("GET", "/limits")[1], ensure_ascii=False)}
        texts["로그"] = standard_output.getvalue()
        texts["표준 오류"] = standard_error.getvalue()
        texts["장부 파일"] = self.ledger_bytes().decode("utf-8", "replace")
        return status, body, texts

    def assert_no_secret(self, texts, skip=()):
        for where, text in texts.items():
            if where in skip:
                continue
            for sensitive in self.SENSITIVE:
                self.assertEqual(text.count(sensitive), 0, f"{where} 에 키 · 토큰({sensitive[:12]}…)이 있다")

    def test_rejected_child_echoing_the_key_does_not_leak(self):
        self.set_paths(api={"stdout": api_error_output(401, "Invalid API key {KEY}", api_error_type="{KEY}"),
                            "stderr": "stderr key={KEY}\n", "exit": 1},
                       subscription={"stderr": "stderr token={TOKEN}\n"})
        status, _, texts = self.surfaces("leak-rejected")
        self.assertEqual(status, 200)
        self.assertEqual(self.paths_started(), ["api", "subscription"])
        self.assert_no_secret(texts)

    def test_non_listed_failure_echoing_the_key_does_not_leak(self):
        self.set_paths(api={"stdout": api_error_output(429, "Rate limited for {KEY}"), "exit": 1})
        status, _, texts = self.surfaces("leak-429")
        self.assertEqual(status, 502)
        self.assert_no_secret(texts)

    def test_plain_output_echoing_the_key_does_not_leak(self):
        self.set_paths(api={"stdout": "key is {KEY}", "exit": 0})
        status, _, texts = self.surfaces("leak-plain")
        self.assertEqual(status, 502)
        self.assert_no_secret(texts)

    def test_answer_echoing_the_key_stays_out_of_logs_and_ledger(self):
        # 답이 키를 품으면 답으로는 나간다(그것이 답이다) — 로그 · 장부 · 헬스에는 없다
        self.set_paths(api={"stdout": success_output("echo {KEY}"), "exit": 0})
        status, body, texts = self.surfaces("leak-answer")
        self.assertEqual(status, 200)
        self.assert_no_secret(texts, skip=("응답 본문",))

    def test_spawn_exception_carrying_the_key_does_not_leak(self):
        with self.captured_output() as (standard_output, standard_error):
            with mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed " + TEST_API_KEY)):
                status, payload = self.run_claude(request_id="leak-spawn")
        self.assert_error((status, payload), 500, "internal")
        self.assert_no_secret({"응답": json.dumps(payload), "로그": standard_output.getvalue(),
                               "표준 오류": standard_error.getvalue()})

    def test_health_does_not_show_the_key_in_any_form(self):
        text = json.dumps(self.health()[1])
        self.assertNotIn(TEST_API_KEY[:10], text)
        self.assertNotIn(str(len(TEST_API_KEY)), text, "헬스에 키의 길이로 읽히는 수가 있다")


# ---------------------------------------------------------------- 9. 동시성
class ConcurrencyWithFallbackTest(ApiKeyTestCase):
    def test_other_calls_and_health_during_a_fallback(self):
        self.set_paths(api={"block": True, "stdout": api_error_output(401), "exit": 1})
        first = {}
        first_thread = threading.Thread(target=lambda: first.setdefault("result", self.run_claude(request_id="slow")))
        first_thread.start()
        self.wait_until(lambda: len(self.records()) == 1, 5, "첫 자식이 뜨지 않았다")

        # 같은 주소의 연결 상한(8) 안에서: 첫 호출 1 + 헬스 1 + 다른 호출 4. 스레드 안의 예외도 모은다
        health_payloads, errors, stop = [], [], threading.Event()

        def watch_health():
            while not stop.is_set():
                try:
                    health_payloads.append(self.health())
                except Exception as error:
                    errors.append(f"헬스: {type(error).__name__} {error}")

        def other_request(index):
            try:
                others.append(self.run_claude(request_id=f"other-{index}"))
            except Exception as error:
                errors.append(f"다른 호출: {type(error).__name__} {error}")

        watchers = [threading.Thread(target=watch_health)]
        for watcher in watchers:
            watcher.start()
        others = []
        other_threads = [threading.Thread(target=other_request, args=(index,)) for index in range(4)]
        for thread in other_threads:
            thread.start()
        for thread in other_threads:
            thread.join(10)
        open(self.release_path, "w").close()
        first_thread.join(15)
        after = [self.run_claude(request_id=f"after-{index}") for index in range(3)]
        stop.set()
        for watcher in watchers:
            watcher.join(10)

        self.assertEqual(errors, [], "스레드 안에서 요청이 실패했다")
        self.assertEqual(sorted(status for status, _ in others), [429] * 4, "도는 동안의 다른 호출이 busy 가 아니다")
        self.assertEqual(first["result"][0], 200, first["result"])
        self.assertEqual([status for status, _ in after], [200] * 3)
        self.assertEqual(self.paths_started(), ["api", "subscription", "subscription", "subscription", "subscription"])
        self.assertTrue(all(entry["running_at_start"] == 1 for entry in self.records()), "자식이 동시에 둘 떴다")
        self.assertGreater(len(health_payloads), 0)
        for status, payload in health_payloads:
            self.assertEqual(status, 200, payload)
            self.assertIn(payload["api_path"], ("active", "cooling"))
            if payload["api_path"] == "active":
                self.assertEqual(payload["api_cooling_seconds"], 0, payload)
            else:
                self.assertTrue(1 <= payload["api_cooling_seconds"] <= COOLDOWN_SECONDS, payload)
        self.assertEqual(self.usage()["total"]["today"], 4)


# ---------------------------------------------------------------- 10. 리뷰 반영 — 넘김의 정리 · 기한 · 키 없는 /usage · 장부의 칸
class FallbackCleanupTest(ApiKeyTestCase):
    def grandchild_id(self):
        with open(self.grandchild_path, encoding="utf-8") as grandchild_file:
            return int(grandchild_file.read())

    def end_grandchild_if_left(self):
        # 이 테스트의 가짜가 남긴 손자만 — 그 pid 로
        if os.path.exists(self.grandchild_path):
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.grandchild_id(), signal.SIGKILL)

    def test_first_child_group_is_ended_before_the_subscription_child_starts(self):
        # 첫 자식이 키를 품은 손자를 남기고 401 로 정상 종료해도, 둘째 자식이 뜰 때 그 손자는 없다
        self.addCleanup(self.end_grandchild_if_left)
        self.set_paths(api={"stdout": api_error_output(401), "exit": 1, "grandchild": 20})
        status, payload = self.run_claude(request_id="group-cleanup")
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.paths_started(), ["api", "subscription"])
        self.assertFalse(self.records()[1]["grandchild_alive_at_start"],
                         "둘째(구독) 자식이 뜰 때 첫 자식이 남긴 손자(키를 품은)가 살아 있었다")
        self.assertIn(process_state(self.grandchild_id()), (None, "Z"), "넘긴 뒤에도 첫 자식의 손자가 살아 있다")


class WholeCallDeadlineTest(ApiKeyTestCase):
    """시간 상한은 호출 전체에 — 넘긴 둘째 자식은 첫 자식이 쓰고 남은 시간만 받는다(chat 의 상한은 2초)."""

    def test_subscription_child_gets_only_the_remaining_time(self):
        self.set_paths(api={"stdout": api_error_output(401), "exit": 1, "sleep": 1.4}, subscription={"sleep": 1.5})
        started = time.monotonic()
        self.assert_error(self.run_claude(request_id="whole-deadline"), 504, "timeout")
        elapsed = time.monotonic() - started
        self.assertEqual(self.paths_started(), ["api", "subscription"])
        self.assertLess(elapsed, 2.8, f"호출 전체의 상한(2초)을 넘겨 기다렸다: {elapsed:.2f}초")

    def test_no_time_left_after_the_first_child_means_timeout_without_a_second_child(self):
        real_run_claude = runner_server.run_claude
        started_paths = []

        def run_then_use_up_the_time(claude_path, purpose, prompt, credential_name, credential, deadline,
                                     schema_argument=True):
            started_paths.append(credential_name)
            result = real_run_claude(claude_path, purpose, prompt, credential_name, credential, deadline,
                                     schema_argument)
            if credential_name == API_KEY_NAME:
                time.sleep(max(0.0, deadline - time.monotonic()) + 0.05)     # 첫 자식이 기한을 다 쓴 꼴
            return result

        self.reject_api_key()
        with mock.patch.object(runner_server, "run_claude", run_then_use_up_the_time):
            self.assert_error(self.run_claude(request_id="no-time-left"), 504, "timeout")
        self.assertEqual(started_paths, [API_KEY_NAME], "남은 시간이 없는데 둘째 자식을 띄웠다")


class KeylessUsageTest(ApiKeyTestCase):
    api_key = ""

    def test_usage_has_no_paths_without_a_key(self):
        self.run_claude(request_id="keyless-usage")
        self.assertEqual(set(self.usage()), {"now", "day_started_at", "enabled", "total", "purposes", "recent"},
                         "키가 없는데 /usage 의 칸이 앞 판과 다르다")

    def test_usage_has_paths_with_a_key(self):
        self.restart_server(api_key=TEST_API_KEY)
        self.run_claude(request_id="keyed-usage")
        self.assertEqual(self.usage()["paths"]["api"]["today"], 1)


OLD_LEDGER_SCHEMA = """
CREATE TABLE calls (id INTEGER PRIMARY KEY, started_epoch REAL NOT NULL, started_at TEXT NOT NULL,
    request_id TEXT NOT NULL, purpose TEXT NOT NULL, result TEXT NOT NULL, duration_ms INTEGER NOT NULL, usage TEXT);
CREATE INDEX calls_by_time ON calls (started_epoch);
CREATE TABLE limits (scope TEXT PRIMARY KEY, per_day INTEGER NOT NULL, per_hour INTEGER NOT NULL);
CREATE TABLE limit_settings (id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL,
    changed_at TEXT, changed_by TEXT);
INSERT INTO limits VALUES ('total', 1000, 1000), ('chat', 1000, 1000);
INSERT INTO limit_settings (id, enabled) VALUES (1, 1);
"""


class RacingConnection:
    """칸을 확인한 바로 뒤에 다른 프로세스(다른 연결)가 같은 칸을 더하는 꼴 — 확인의 결과는 더하기 전의 것."""

    def __init__(self, connection, ledger_path):
        self.connection, self.ledger_path = connection, ledger_path

    def execute(self, statement, *arguments):
        cursor = self.connection.execute(statement, *arguments)
        if statement.startswith("PRAGMA table_info(calls)"):
            rows = cursor.fetchall()
            other = sqlite3.connect(self.ledger_path)
            try:
                other.execute("ALTER TABLE calls ADD COLUMN path TEXT")
            finally:
                other.close()
            return iter(rows)
        return cursor

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, *details):
        return self.connection.__exit__(*details)


class OldLedgerPathColumnTest(ApiKeyTestCase):
    """길의 칸(calls.path)이 없는 앞 판의 장부 — 뜰 때 칸 더하기가 실패해도 뒤의 호출에서 다시 더해 낫는다."""
    raise_limits_in_setup = False

    def make_old_ledger(self):
        os.remove(self.ledger_path)
        connection = sqlite3.connect(self.ledger_path)
        try:
            connection.executescript(OLD_LEDGER_SCHEMA)
            connection.commit()
        finally:
            connection.close()

    def columns(self):
        connection = sqlite3.connect(self.ledger_path)
        try:
            return [row[1] for row in connection.execute("PRAGMA table_info(calls)")]
        finally:
            connection.close()

    def test_failed_startup_migration_heals_on_the_next_call(self):
        self.http_server.stopped_by_test = True
        self.stop_server()
        self.make_old_ledger()
        with self.captured_output() as (startup_output, _):
            # 뜰 때 다른 연결이 쓰기 잠금을 쥔 꼴 — prepare 가 잠금으로 실패한다
            with mock.patch.object(UsageLedger, "prepare", side_effect=sqlite3.OperationalError("database is locked")):
                self.start_server()
        self.assertIn("startup ledger=unavailable", startup_output.getvalue(), "칸을 더하지 못한 시작이 조용하다")
        self.assert_error(self.settings_request("GET", "/usage"), 503, "ledger_unavailable")
        (status, payload), line, _ = self.run_and_capture("heal-1")
        self.assertEqual(status, 200, payload)
        self.assertNotIn("ledger=unfinished", line, "칸이 없어 장부의 줄을 끝내지 못했다")
        self.assertIn("path", self.columns())
        usage = self.usage()
        self.assertEqual([(row["request_id"], row["result"]) for row in usage["recent"]], [("heal-1", "succeeded")])
        self.assertEqual(usage["paths"]["api"]["today"], 1)

    def test_column_added_by_another_process_at_the_same_time_is_not_a_failure(self):
        self.http_server.stopped_by_test = True
        self.stop_server()
        self.make_old_ledger()
        ledger = UsageLedger(self.ledger_path, ["chat"])

        def racing_connect():
            return contextlib.closing(RacingConnection(sqlite3.connect(self.ledger_path, timeout=5), self.ledger_path))

        with mock.patch.object(ledger, "connect", racing_connect):
            ledger.prepare()
        self.assertEqual(self.columns().count("path"), 1)
