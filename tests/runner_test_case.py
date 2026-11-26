"""실행 자리 테스트의 공통 틀 — 가짜 claude · 주입한 시계 · 임시 포트의 서버.

실제 claude 를 부르지 않는다. 실행 자리는 임시 포트(0 번)로 루프백에 띄워 HTTP 로 부른다.
실행: 저장소 뿌리에서 python3 -m unittest -v
"""
import contextlib
import dataclasses
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone

from runner.config import RunnerConfig
from runner.purposes import Purpose
from runner.server import create_server

TESTS_DIRECTORY = os.path.dirname(os.path.realpath(__file__))
REPOSITORY_DIRECTORY = os.path.dirname(TESTS_DIRECTORY)

TOKEN_ENVIRONMENT_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
CALL_SECRET_HEADER = "X-Claude-Runner-Secret"
SETTINGS_SECRET_HEADER = "X-Claude-Runner-Settings-Secret"

TEST_CALL_SECRET = "call-secret-for-tests-3b1d"
TEST_SETTINGS_SECRET = "settings-secret-for-tests-8e2a"
TEST_TOKEN = "sk-ant-oat01-TOKEN-MARKER-for-tests-5f7c"
FAKE_ANSWER = "  fake answer ANSWER-MARKER-4d2e 한글  \n"
FAKE_USAGE = {"input_tokens": 11, "output_tokens": 22,
              "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4}
STDERR_MARKER = "STDERR-LEAK-MARKER"
SEOUL = timezone(timedelta(hours=9))
# 기본 시각: 서울 2026-11-25 12:00 — 날의 경계(서울 자정)에서 먼 낮
DEFAULT_START = datetime(2026, 11, 25, 12, 0, 0, tzinfo=SEOUL)
WIDE_LIMITS = {"per_day": 1000, "per_hour": 1000}

# 용도 chat 의 고정 인자 — 글자까지 이 목록과 같아야 한다(호출하는 쪽이 바꾸지 못한다)
EXPECTED_CHAT_ARGUMENTS = [
    "-p", "--output-format", "json", "--model", "sonnet",
    "--tools", "", "--strict-mcp-config", "--restricted", "--no-session-persistence",
    "--disable-slash-commands", "--safe-mode",
]


def analysis_purpose_for_tests(timeout_seconds=2.0):
    """테스트가 쓰는 analysis 용도 — 실행 자리의 용도 표의 값 그대로에 시간 상한만 짧게."""
    from runner.purposes import PURPOSES
    return dataclasses.replace(PURPOSES["analysis"], timeout_seconds=timeout_seconds)


def chat_purpose_for_tests(timeout_seconds=2.0, output_format="json"):
    """테스트가 쓰는 chat 용도 — 시간 상한만 짧게(가짜가 0.3초 기다리므로 여유를 둔다)."""
    return Purpose(name="chat", model="sonnet", timeout_seconds=timeout_seconds,
                   max_prompt_characters=60_000, max_answer_characters=20_000,
                   output_format=output_format)


class FakeClock:
    """주입하는 시계 — 테스트가 시간을 앞으로 민다. 늘 시간대가 있는 시각을 낸다."""

    def __init__(self, start=DEFAULT_START):
        self.current = start
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.current

    def advance(self, **delta):
        with self.lock:
            self.current = self.current + timedelta(**delta)

    def set(self, moment):
        with self.lock:
            self.current = moment


def process_state(process_id):
    """리눅스 /proc 으로 본 프로세스의 상태 글자 — 없으면 None ('Z' 는 끝났지만 거두지 않은 것)."""
    try:
        with open(f"/proc/{process_id}/stat", encoding="utf-8") as stat_file:
            content = stat_file.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return content.rsplit(")", 1)[1].split()[0]


def peak_memory_kilobytes(process_id):
    """리눅스 /proc/<pid>/status 의 VmHWM(그 프로세스가 쓴 최대 상주 메모리, kB)."""
    with open(f"/proc/{process_id}/status", encoding="utf-8") as status_file:
        for line in status_file:
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    raise AssertionError(f"/proc/{process_id}/status 에 VmHWM 이 없다")


class RunnerProcess:
    """`python -m runner` 를 별도 프로세스로 띄운다 — 테스트 프로세스 자신의 성질(덤프 가능 등)을 바꾸지 않게.

    표준 출력은 줄마다 모으고(시작 로그 줄에서 실제 포트를 읽는다), 표준 오류는 파일로 받는다.
    """
    STARTUP_PATTERN = re.compile(r"^-:claude-runner:startup listening port=(\d+)")

    def __init__(self, environment, working_directory, standard_error_path):
        self.environment = environment
        self.working_directory = working_directory
        self.standard_error_path = standard_error_path
        self.process = None
        self.port = None
        self.output_lines = []
        self.output_lock = threading.Lock()

    def start(self, seconds=10):
        standard_error_file = open(self.standard_error_path, "ab")
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "runner"], cwd=self.working_directory, env=self.environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=standard_error_file,
                start_new_session=True)
        finally:
            standard_error_file.close()
        self.output_lines = []
        self.port = None
        reading_thread = threading.Thread(target=self.collect_output, args=(self.process,), daemon=True)
        reading_thread.start()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            with self.output_lock:
                for line in self.output_lines:
                    match = self.STARTUP_PATTERN.match(line)
                    if match:
                        self.port = int(match.group(1))
            if self.port is not None:
                if self.port == 0:
                    raise AssertionError("시작 로그 줄의 포트가 0 이다 — 실제로 연 포트를 적어야 한다")
                if self.answers_health():
                    return
            if self.process.poll() is not None:
                break
            time.sleep(0.05)
        raise AssertionError(f"python -m runner 가 뜨지 않았다(종료 코드 {self.process.poll()}): "
                             f"출력 {self.lines()[-5:]} 표준 오류 {self.standard_error()[-600:]!r}")

    def answers_health(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            connection.request("GET", "/health")
            connection.getresponse().read()
            return True
        except OSError:
            return False
        finally:
            connection.close()

    def collect_output(self, process):
        # 프로세스가 끝나 파이프가 닫히면(EOF) 여기서 닫는다 — 다른 스레드가 읽는 중에 닫지 않게
        with process.stdout:
            for raw_line in process.stdout:
                with self.output_lock:
                    self.output_lines.append(raw_line.decode("utf-8", "replace").rstrip("\n"))

    def lines(self):
        with self.output_lock:
            return list(self.output_lines)

    def standard_error(self):
        if not os.path.exists(self.standard_error_path):
            return ""
        with open(self.standard_error_path, encoding="utf-8", errors="replace") as standard_error_file:
            return standard_error_file.read()

    @property
    def pid(self):
        return self.process.pid

    def kill(self):
        """kill -9 — 정리할 틈을 주지 않는다."""
        self.process.kill()
        self.process.wait(10)

    def stop(self):
        if self.process is None or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(5)


class RunnerTestCase(unittest.TestCase):
    raise_limits_in_setup = True   # 상한 자체를 보지 않는 테스트는 상한을 넓혀 둔다
    use_real_purposes = False      # True 면 실행 자리의 용도 표 그대로(시간 상한 120초)

    def setUp(self):
        self.work_root = os.path.realpath(tempfile.mkdtemp(prefix="claude-runner-test-"))
        self.addCleanup(shutil.rmtree, self.work_root, True)

        # 실행 자리를 "띄운 자리" — 파일이 있는 폴더. claude 가 여기서 돌면 안 된다.
        self.launch_directory = os.path.join(self.work_root, "launch")
        os.mkdir(self.launch_directory)
        with open(os.path.join(self.launch_directory, "marker.txt"), "w", encoding="utf-8") as marker_file:
            marker_file.write("MARKER-SHOULD-NOT-BE-READ")
        original_directory = os.getcwd()
        os.chdir(self.launch_directory)
        self.addCleanup(os.chdir, original_directory)

        # 실행 자리가 tempfile 로 만드는 임시 폴더가 이 폴더 아래에 생기게 한다 — 요청 뒤 비었는지 본다.
        self.runner_temp_root = os.path.join(self.work_root, "runner-tmp")
        os.mkdir(self.runner_temp_root)
        original_tempdir = tempfile.tempdir
        tempfile.tempdir = self.runner_temp_root
        self.addCleanup(setattr, tempfile, "tempdir", original_tempdir)

        self.record_path = os.path.join(self.work_root, "record.jsonl")
        self.control_path = os.path.join(self.work_root, "control")
        self.release_path = os.path.join(self.work_root, "release")
        self.started_path = os.path.join(self.work_root, "started")
        self.grandchild_path = os.path.join(self.work_root, "grandchild")
        self.parent_environment_path = os.path.join(self.work_root, "parent-environment.json")
        self.ledger_path = os.path.join(self.work_root, "data", "ledger.sqlite3")
        os.mkdir(os.path.dirname(self.ledger_path))
        self.fake_claude_path = self.install_fake_claude()

        self.clock = FakeClock()
        self.config = self.make_config()
        self.purposes = None if self.use_real_purposes else self.purposes_for_test()
        self.start_server()
        if self.raise_limits_in_setup:
            self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS)

    # --- 준비 ---
    def purposes_for_test(self):
        """이 테스트의 서버가 받는 용도 표 — 기본은 chat 하나(시간 상한만 짧게). 용도를 더 보는 테스트가 바꾼다."""
        return {"chat": chat_purpose_for_tests()}

    def configured_purpose_names(self):
        from runner.purposes import PURPOSES
        return list(self.purposes if self.purposes is not None else PURPOSES)

    def install_fake_claude(self):
        config_path = os.path.join(self.work_root, "fake-claude-config.json")
        with open(config_path, "w", encoding="utf-8") as config_file:
            json.dump({
                "record_path": self.record_path, "control_path": self.control_path,
                "release_path": self.release_path, "started_path": self.started_path,
                "grandchild_path": self.grandchild_path,
                "raw_output_path": os.path.join(self.work_root, "raw-output"),
                "parent_environment_path": self.parent_environment_path,
                "running_lock_path": os.path.join(self.work_root, "running.lock"),
                "running_count_path": os.path.join(self.work_root, "running.count"),
                "token_environment_name": TOKEN_ENVIRONMENT_NAME,
                "call_secret": TEST_CALL_SECRET, "settings_secret": TEST_SETTINGS_SECRET,
                "answer": FAKE_ANSWER, "usage": FAKE_USAGE, "stderr_marker": STDERR_MARKER,
            }, config_file)
        with open(os.path.join(TESTS_DIRECTORY, "fake_claude.py"), encoding="utf-8") as source_file:
            source = source_file.read()
        source = source.replace("CONFIG_PATH = None  # 복사할 때 채운다", f"CONFIG_PATH = {config_path!r}", 1)
        fake_path = os.path.join(self.work_root, "bin", "claude")
        os.mkdir(os.path.dirname(fake_path))
        with open(fake_path, "w", encoding="utf-8") as fake_file:
            fake_file.write(f"#!{sys.executable} -I\n" + source)
        os.chmod(fake_path, 0o755)
        return fake_path

    def make_config(self, **overrides):
        values = dict(claude_path=self.fake_claude_path, call_secret=TEST_CALL_SECRET,
                      settings_secret=TEST_SETTINGS_SECRET, oauth_token=TEST_TOKEN,
                      ledger_path=self.ledger_path)
        values.update(overrides)
        return RunnerConfig(**values)

    def start_server(self):
        arguments = {"clock": self.clock}
        config = self.config
        if self.purposes is not None:
            config = dataclasses.replace(config, purposes=self.purposes)
        self.http_server = create_server(("127.0.0.1", 0), config, **arguments)
        self.port = self.http_server.server_address[1]
        serving_thread = threading.Thread(target=self.http_server.serve_forever, daemon=True)
        serving_thread.start()
        server = self.http_server

        def stop():
            server.shutdown()
            server.server_close()
            serving_thread.join(5)

        self.stop_server = stop
        self.addCleanup(self.stop_if_running, server)

    def stop_if_running(self, server):
        if getattr(server, "stopped_by_test", False):
            return
        server.stopped_by_test = True
        self.stop_server()

    def restart_server(self, **config_overrides):
        """같은 장부 파일로 다시 띄운다(다시 떠도 남는가를 보려고)."""
        self.http_server.stopped_by_test = True
        self.stop_server()
        if config_overrides:
            self.config = self.make_config(**config_overrides)
        self.start_server()

    def use_runner_process(self):
        """이 테스트의 서버를 `python -m runner` 별도 프로세스로 바꾼다 — 같은 장부 · 같은 가짜 claude · 같은 임시 폴더 뿌리.

        프로세스 자체의 성질(덤프 불가 · 최대 메모리 · kill -9)을 보는 테스트가 쓴다. 시계는 실제 시계다.
        """
        self.http_server.stopped_by_test = True
        self.stop_server()
        self.runner_process = RunnerProcess(self.runner_process_environment(), self.launch_directory,
                                            os.path.join(self.work_root, "runner-process-stderr.txt"))
        self.addCleanup(self.runner_process.stop)
        self.addCleanup(self.end_leftover_fake_processes)
        self.runner_process.start()
        self.port = self.runner_process.port
        return self.runner_process

    def runner_process_environment(self):
        home_directory = os.path.join(self.work_root, "home")
        os.makedirs(home_directory, exist_ok=True)
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home_directory, "LANG": "C.UTF-8",
            "PYTHONPATH": REPOSITORY_DIRECTORY, "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": self.runner_temp_root,
            "CLAUDE_RUNNER_SECRET": TEST_CALL_SECRET, "CLAUDE_RUNNER_SETTINGS_SECRET": TEST_SETTINGS_SECRET,
            TOKEN_ENVIRONMENT_NAME: TEST_TOKEN, "CLAUDE_RUNNER_LEDGER_PATH": self.ledger_path,
            "CLAUDE_RUNNER_CLAUDE_PATH": self.fake_claude_path,
            # 임시 포트(0)에 루프백으로 — 실제로 연 포트는 시작 로그 줄에서 읽는다
            "CLAUDE_RUNNER_HOST": "127.0.0.1", "CLAUDE_RUNNER_PORT": "0",
        }

    def end_leftover_fake_processes(self):
        """kill -9 등으로 거두는 쪽이 사라진 가짜 claude 가 남지 않게 — 이 테스트의 가짜만(명령 줄로 확인)."""
        if not os.path.exists(self.started_path):
            return
        with open(self.started_path, encoding="utf-8") as started_file:
            process_ids = [int(line) for line in started_file if line.strip()]
        for process_id in process_ids:
            try:
                with open(f"/proc/{process_id}/cmdline", "rb") as command_file:
                    command_line = command_file.read()
            except OSError:
                continue
            if self.fake_claude_path.encode("utf-8") in command_line:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(process_id, signal.SIGKILL)

    def set_raw_output(self, output):
        """가짜 claude 가 표준 출력에 그대로 낼 것(글이면 UTF-8) — 모드를 raw_output 으로 둔다."""
        data = output.encode("utf-8") if isinstance(output, str) else output
        with open(os.path.join(self.work_root, "raw-output"), "wb") as raw_file:
            raw_file.write(data)
        self.set_mode("raw_output")

    def set_mode(self, mode):
        with open(self.control_path, "w", encoding="utf-8") as control_file:
            control_file.write(mode)

    # --- 기록 ---
    def records(self):
        if not os.path.exists(self.record_path):
            return []
        with open(self.record_path, encoding="utf-8") as record_file:
            return [json.loads(line) for line in record_file if line.strip()]

    def clear_records(self):
        for leftover in (self.record_path, self.started_path):
            if os.path.exists(leftover):
                os.remove(leftover)

    def started_count(self):
        if not os.path.exists(self.started_path):
            return 0
        with open(self.started_path, encoding="utf-8") as started_file:
            return len([line for line in started_file if line.strip()])

    # --- HTTP ---
    def raw_request(self, method="POST", path="/runs", body=b"", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            connection.putrequest(method, path, skip_accept_encoding=True)
            for name, value in (headers or {}).items():
                connection.putheader(name, value)
            connection.endheaders()
            if body:
                connection.send(body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def json_request(self, method, path, document=None, headers=None, ensure_ascii=True):
        body = b"" if document is None else json.dumps(document, ensure_ascii=ensure_ascii).encode("utf-8")
        all_headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        all_headers.update(headers or {})
        status, data = self.raw_request(method, path, body, all_headers)
        return status, json.loads(data)

    def run_claude(self, prompt="hello", purpose="chat", request_id=None, secret=TEST_CALL_SECRET,
                   extra_fields=None, ensure_ascii=True):
        """POST /runs — (상태, 본문 JSON). 바쁨(429)을 다시 부르지 않는다: 응답 전에 자리를 놓아야 한다."""
        document = {"purpose": purpose, "prompt": prompt}
        if request_id is not None:
            document["request_id"] = request_id
        document.update(extra_fields or {})
        headers = {} if secret is None else {CALL_SECRET_HEADER: secret}
        return self.json_request("POST", "/runs", document, headers, ensure_ascii)

    def run_and_get_record(self, prompt="hello", ensure_ascii=True):
        status, payload = self.run_claude(prompt, ensure_ascii=ensure_ascii)
        entries = self.records()
        self.assertEqual(len(entries), 1, f"가짜 claude 가 정확히 한 번 불려야 한다(응답 {status} {payload})")
        return status, payload, entries[0]

    def settings_request(self, method, path, document=None, secret=TEST_SETTINGS_SECRET):
        headers = {} if secret is None else {SETTINGS_SECRET_HEADER: secret}
        return self.json_request(method, path, document, headers)

    def limits_document(self, total, chat, enabled=True, changed_by="admin-test", purposes=None):
        """PUT /limits 의 몸 — 용도별 몫은 이 서버가 받는 용도 전부(따로 주지 않으면 chat 의 값을 모든 용도에)."""
        if purposes is None:
            purposes = {name: dict(chat) for name in self.configured_purpose_names()}
        return {"enabled": enabled, "total": dict(total), "purposes": {name: dict(pair) for name, pair in purposes.items()},
                "changed_by": changed_by}

    def set_limits(self, total, chat, enabled=True, changed_by="admin-test", purposes=None):
        status, payload = self.settings_request("PUT", "/limits",
                                                self.limits_document(total, chat, enabled, changed_by, purposes))
        if status != 200:
            raise AssertionError(f"PUT /limits 로 상한을 정하지 못했다: {status} {payload}")
        return payload

    def usage(self):
        status, payload = self.settings_request("GET", "/usage")
        self.assertEqual(status, 200, f"GET /usage 가 200 이 아니다: {payload}")
        return payload["data"]

    def health(self):
        status, data = self.raw_request("GET", "/health")
        return status, json.loads(data)

    # --- 검사 ---
    def assert_error(self, result, status, code):
        actual_status, payload = result
        self.assertEqual(actual_status, status, f"상태가 다르다: {payload}")
        self.assertIs(payload.get("success"), False, f"봉투의 success 가 false 가 아니다: {payload}")
        self.assertEqual(payload.get("error", {}).get("code"), code, f"오류 코드가 다르다: {payload}")

    def prompt_lead(self):
        """실행 자리가 프롬프트 앞에 붙이는 고정 머리말 — 모듈 상수 PROMPT_LEAD 를 읽는다."""
        from runner import claude_process
        lead = getattr(claude_process, "PROMPT_LEAD", None)
        self.assertIsInstance(lead, str, "runner.claude_process 에 머리말 상수 PROMPT_LEAD(str)가 없다")
        return lead

    def assert_prompt_went_through_standard_input(self, entry, prompt):
        """표준 입력 = 머리말 + 프롬프트의 UTF-8 바이트(프롬프트는 바꾸지 않는다)."""
        self.assertIsNotNone(entry["stdin_sha256"], "claude 가 표준 입력으로 받은 것이 없다")
        lead_bytes = self.prompt_lead().encode("utf-8")
        head = bytes.fromhex(entry["stdin_head_hex"])
        self.assertTrue(head.startswith(lead_bytes), f"표준 입력이 머리말로 시작하지 않는다: {head[:60]!r}")
        expected = lead_bytes + prompt.encode("utf-8")
        self.assertEqual(entry["stdin_bytes"], len(expected), "표준 입력의 길이가 머리말 + 프롬프트와 다르다")
        self.assertEqual(entry["stdin_sha256"], hashlib.sha256(expected).hexdigest(),
                         "머리말 뒤의 나머지가 프롬프트의 바이트와 다르다")

    def assert_prompt_not_in_arguments(self, entry, prompt):
        for argument in entry["argv"]:
            self.assertNotIn(prompt, argument, f"프롬프트 글이 인자에 들어 있다: {argument[:80]!r}")

    def assert_temp_root_empty(self):
        self.assertEqual(os.listdir(self.runner_temp_root), [], "실행 자리가 만든 임시 폴더가 남아 있다")

    def ledger_bytes(self):
        """장부 파일과 그 곁의 파일(-wal · -shm · -journal)의 바이트 전부."""
        content = b""
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.ledger_path + suffix
            if os.path.exists(path):
                with open(path, "rb") as ledger_file:
                    content += ledger_file.read()
        return content

    @contextlib.contextmanager
    def captured_output(self):
        """실행 자리가 표준 출력 · 표준 오류에 쓰는 것을 붙잡는다(서버의 스레드가 쓰는 것 포함)."""
        standard_output, standard_error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(standard_output), contextlib.redirect_stderr(standard_error):
            yield standard_output, standard_error

    def wait_until(self, condition, seconds=5.0, message="기다린 조건이 오지 않았다"):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail(message)
