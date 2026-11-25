"""`claude` 를 띄울 수 없을 때 — 실행 파일이 없거나 실행 권한이 없으면 헬스 503 · 호출 503 `claude_unavailable`.

띄우지 못한 것은 호출이 아니다(구독 한도를 쓰지 않았다) — 건수에 세지 않는다. 장부에 줄을 남긴다면 그 결과는
`claude_unavailable`(세지 않는 결과)이다. 로그 한 줄의 결과도 `claude_unavailable`.
"""
import os
import re

from tests.runner_test_case import RunnerTestCase

COUNTED_RESULTS = {"running", "succeeded", "failed", "timed_out", "interrupted"}


class UnavailableClaudeMixin:
    def missing_claude_path(self):
        return os.path.join(self.work_root, "bin", "claude-that-does-not-exist")

    def make_fake_not_executable(self):
        os.chmod(self.fake_claude_path, 0o644)


class ClaudeUnavailableInHealthTest(UnavailableClaudeMixin, RunnerTestCase):
    def assert_health_claude_unavailable(self):
        status, payload = self.health()
        self.assertEqual(status, 503, f"claude 를 띄울 수 없는데 헬스가 503 이 아니다: {payload}")
        self.assertEqual(payload["status"], "claude_unavailable")
        self.assertIs(payload["claude_available"], False)
        self.assertEqual(self.started_count(), 0, "헬스가 claude 를 띄웠다")

    def test_missing_executable_is_503_in_health(self):
        self.restart_server(claude_path=self.missing_claude_path())
        self.assert_health_claude_unavailable()

    def test_executable_without_permission_is_503_in_health(self):
        self.make_fake_not_executable()
        self.assert_health_claude_unavailable()

    def test_health_recovers_when_executable_becomes_runnable(self):
        self.make_fake_not_executable()
        self.assertEqual(self.health()[0], 503)
        os.chmod(self.fake_claude_path, 0o755)
        status, payload = self.health()
        self.assertEqual(status, 200, f"다시 실행할 수 있게 됐는데 헬스가 그대로다: {payload}")
        self.assertIs(payload["claude_available"], True)


class ClaudeUnavailableRunTest(UnavailableClaudeMixin, RunnerTestCase):
    def run_and_capture(self, request_id):
        with self.captured_output() as (standard_output, _):
            result = self.run_claude(request_id=request_id)
        return result, standard_output.getvalue()

    def assert_not_a_call(self, request_id):
        result, output = self.run_and_capture(request_id)
        self.assert_error(result, 503, "claude_unavailable")
        usage = self.usage()
        self.assertEqual(usage["total"]["today"], 0, "띄우지 못한 호출을 하루 건수에 셌다")
        self.assertEqual(usage["total"]["last_hour"], 0, "띄우지 못한 호출을 한 시간 건수에 셌다")
        self.assertEqual(usage["purposes"]["chat"]["today"], 0, "띄우지 못한 호출을 용도의 건수에 셌다")
        counted_rows = [row for row in usage["recent"] if row["result"] in COUNTED_RESULTS]
        self.assertEqual(counted_rows, [], f"장부에 건수로 세는 줄이 남았다: {counted_rows}")
        self.assertEqual({row["result"] for row in usage["recent"]} - {"claude_unavailable"}, set(),
                         f"장부에 남긴 줄의 결과가 claude_unavailable 이 아니다: {usage['recent']}")
        lines = [line for line in output.splitlines() if line.startswith(request_id + ":")]
        self.assertEqual(len(lines), 1, f"요청 한 건의 로그 줄이 하나가 아니다: {lines}")
        self.assertRegex(lines[0], rf"^{re.escape(request_id)}:claude-runner:run ")
        self.assertIn("result=claude_unavailable", lines[0])

    def test_missing_executable_is_503_and_not_counted(self):
        self.restart_server(claude_path=self.missing_claude_path())
        self.assert_not_a_call("unavailable-missing")

    def test_executable_without_permission_is_503_and_not_counted(self):
        self.make_fake_not_executable()
        self.assert_not_a_call("unavailable-permission")
        self.assertEqual(self.started_count(), 0)

    def test_unavailable_claude_does_not_use_up_the_limit(self):
        self.set_limits(total={"per_day": 1, "per_hour": 1}, chat={"per_day": 1, "per_hour": 1})
        self.make_fake_not_executable()
        for _ in range(3):
            self.assert_error(self.run_claude(), 503, "claude_unavailable")
        os.chmod(self.fake_claude_path, 0o755)
        status, payload = self.run_claude()
        self.assertEqual(status, 200, f"띄우지 못한 호출이 상한을 썼다: {payload}")
