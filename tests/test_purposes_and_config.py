"""용도 표 · 설정(환경 변수) · 저장소의 틀.

용도는 닫힌 목록이고 용도마다 모델 · 시간 상한 · 프롬프트 · 답의 크기 상한 · 출력 꼴이 표 하나에 있다.
"""
import dataclasses
import os
import re
import unittest

from runner.config import RunnerConfig
from runner.purposes import PURPOSES, Purpose
from tests.runner_test_case import REPOSITORY_DIRECTORY


class PurposeTableTest(unittest.TestCase):
    def test_purposes_start_with_chat_only(self):
        self.assertEqual(set(PURPOSES), {"chat"}, "처음 용도는 chat 하나다(⑩ · ⑫ 은 그 조각이 더한다)")

    def test_chat_purpose_values(self):
        self.assertIn("chat", PURPOSES)
        self.assertEqual(PURPOSES["chat"], Purpose(name="chat", model="sonnet", timeout_seconds=120,
                                                   max_prompt_characters=60_000, max_answer_characters=20_000,
                                                   output_format="json"))

    def test_every_purpose_has_all_fixed_values(self):
        self.assertTrue(PURPOSES, "용도 표가 비어 있다")
        for name, purpose in PURPOSES.items():
            with self.subTest(purpose=name):
                self.assertEqual(purpose.name, name)
                self.assertIsInstance(purpose.model, str)
                self.assertTrue(purpose.model)
                self.assertGreater(purpose.timeout_seconds, 0)
                self.assertGreater(purpose.max_prompt_characters, 0)
                self.assertGreater(purpose.max_answer_characters, 0)
                self.assertIn(purpose.output_format, ("json", "text"))

    def test_purpose_is_immutable(self):
        self.assertIn("chat", PURPOSES)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            PURPOSES["chat"].model = "opus"


class RunnerConfigTest(unittest.TestCase):
    def test_from_environment_reads_names(self):
        config = RunnerConfig.from_environment({
            "CLAUDE_RUNNER_SECRET": "call-value", "CLAUDE_RUNNER_SETTINGS_SECRET": "settings-value",
            "CLAUDE_CODE_OAUTH_TOKEN": "token-value", "CLAUDE_RUNNER_LEDGER_PATH": "/data/x.sqlite3",
            "CLAUDE_RUNNER_CLAUDE_PATH": "/usr/local/bin/claude",
        })
        self.assertEqual((config.call_secret, config.settings_secret, config.oauth_token,
                          config.ledger_path, config.claude_path),
                         ("call-value", "settings-value", "token-value", "/data/x.sqlite3", "/usr/local/bin/claude"))
        self.assertEqual(config.purposes, PURPOSES)

    def test_from_environment_defaults(self):
        config = RunnerConfig.from_environment({})
        self.assertEqual((config.call_secret, config.settings_secret, config.oauth_token),
                         ("", "", ""), "없는 비밀값 · 토큰은 빈 글자다(닫힌 쪽)")
        self.assertEqual(config.ledger_path, "/data/claude-runner.sqlite3")
        self.assertEqual(config.claude_path, "claude")

    def test_connection_limits_default_to_fifteen_seconds_and_thirty_two_connections(self):
        # 요청 하나(머리글 + 본문)를 받는 전체 기한과 동시에 처리하는 연결 수의 상한 — 테스트는 설정으로 줄인다
        config = RunnerConfig.from_environment({})
        self.assertEqual(config.request_deadline_seconds, 15)
        self.assertEqual(config.max_connections, 32)

    def test_from_environment_does_not_read_process_environment(self):
        os.environ["CLAUDE_RUNNER_SECRET"] = "from-process"
        self.addCleanup(os.environ.pop, "CLAUDE_RUNNER_SECRET", None)
        self.assertEqual(RunnerConfig.from_environment({}).call_secret, "")


class RepositoryLayoutTest(unittest.TestCase):
    """배포 전에 테스트가 돈다 — Dockerfile 의 test 단계(이웃 llm 래퍼의 관례: ci-cd 가 --target test 로 빌드)."""

    def read(self, name):
        path = os.path.join(REPOSITORY_DIRECTORY, name)
        self.assertTrue(os.path.exists(path), f"{name} 가 없다")
        with open(path, encoding="utf-8") as repository_file:
            return repository_file.read()

    def test_dockerfile_has_test_stage_running_unittest(self):
        dockerfile = self.read("Dockerfile")
        self.assertRegex(dockerfile, r"(?im)^FROM\s+\S+\s+AS\s+test\s*$")
        test_stage = re.split(r"(?im)^FROM\s+\S+\s+AS\s+test\s*$", dockerfile, maxsplit=1)[1]
        test_stage = re.split(r"(?im)^FROM\s", test_stage, maxsplit=1)[0]
        self.assertRegex(test_stage, r"(?m)^RUN\s.*python3?\s+-m\s+unittest", "test 단계가 unittest 를 돌리지 않는다")

    def test_final_stage_runs_as_non_root(self):
        dockerfile = self.read("Dockerfile")
        final_stage = re.split(r"(?im)^FROM\s", dockerfile)[-1]
        users = re.findall(r"(?im)^USER\s+(\S+)", final_stage)
        self.assertTrue(users, "마지막 단계에 USER 가 없다(root 로 돈다)")
        self.assertNotIn(users[-1], ("root", "0"))

    def test_env_example_lists_names_without_values(self):
        example = self.read(".env.example")
        for name in ("CLAUDE_RUNNER_SECRET", "CLAUDE_RUNNER_SETTINGS_SECRET", "CLAUDE_CODE_OAUTH_TOKEN"):
            match = re.search(rf"(?m)^{name}=(.*)$", example)
            self.assertIsNotNone(match, f".env.example 에 {name} 가 없다")
            self.assertEqual(match.group(1).split("#")[0].strip(), "", f".env.example 의 {name} 에 값이 있다")

    def test_compose_runs_the_service_with_init(self):
        # 컨테이너의 1번 프로세스가 init 이어야 고아가 된 프로세스를 거두고 정지 신호를 전한다
        compose = self.read("docker-compose.yml")
        service_block = re.split(r"(?m)^  claude-runner:\s*$", compose, maxsplit=1)
        self.assertEqual(len(service_block), 2, "docker-compose.yml 에 claude-runner 서비스가 없다")
        service_block = re.split(r"(?m)^\S", service_block[1], maxsplit=1)[0]
        match = re.search(r"(?m)^    init:\s*(\S+)\s*(#.*)?$", service_block)
        self.assertIsNotNone(match, "claude-runner 서비스에 init 이 없다")
        self.assertEqual(match.group(1), "true", f"claude-runner 서비스의 init 이 true 가 아니다: {match.group(1)}")
