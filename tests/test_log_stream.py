"""로그 줄을 Redis Stream 에도 — 표준 출력의 줄 그대로를 `XADD <스트림> MAXLEN ~ 10000 * level <수준> line <줄>` 로.

- 줄의 꼴은 `요청ID:서비스이름:내용`(관측 서버의 파서 `LogLineParser` 가 받는 꼴) · 서비스 이름은 `SERVER_NAME`(없으면 claude-runner).
- 보내기의 실패는 무해하다: 닫힌 포트 · 받아들이지 않는 서버 · 답하지 않는 서버 · 읽지 않는 서버 · 오류 응답 —
  로그 호출은 시간 제한의 몇 배 안에 돌아오고 예외를 밖으로 내지 않는다. 실패하면 한동안 쉬고(그동안 연결하지 않는다),
  쉼이 끝나면 다시 보낸다.
- `LOG_REDIS_URL` 이 비면 연결을 시도하지 않고 표준 출력은 그대로다.
- 보내는 줄에는 프롬프트 · 답 · 토큰 · 인증 값이 없다(표준 출력에 남던 줄만 보낸다).

진짜 Redis 대신 테스트 안에서 여는 TCP 서버(가짜 Redis)가 받은 바이트를 본다.
"""
import contextlib
import io
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

import runner.server
from runner.server import LogStream, RunnerHandler, log_line, read_redis_url
from runner.usage_ledger import UsageLedger
from tests.runner_test_case import (
    CALL_SECRET_HEADER, FAKE_ANSWER, REPOSITORY_DIRECTORY, STDERR_MARKER, TEST_CALL_SECRET, TEST_SETTINGS_SECRET,
    TEST_TOKEN, WIDE_LIMITS, RunnerTestCase,
)

# 관측 서버 LogLineParser 의 꼴(study-note-deploy-system-observe origin/main — log/LogEntry.kt) 그대로
OBSERVE_LINE_SHAPE = re.compile(r"^([A-Za-z0-9_.-]{1,80}):([a-z0-9-]{1,40}):(.*)$", re.DOTALL)
# 운영의 시간 제한(LogStream.timeout_seconds) — 테스트는 이 값을 바꾸지 않고 그대로 잰다
TIMEOUT_SECONDS = 0.3
# 한 줄의 최악은 연결 · 쓰기 · 읽기의 시간 제한을 하나씩 다 쓰는 것 — 거기에 바쁜 기계의 스케줄링 여유.
# 시간 제한이 몇 초로 늘면(예: 4초) 일꾼이 실패를 알아채는 데 그만큼 걸려 이 상한을 넘는다
CALL_BOUND_SECONDS = 3 * TIMEOUT_SECONDS + 0.6
# 이 안에 돌아오지 않으면 걸린 것으로 본다(테스트가 멈추지 않게)
HANG_GUARD_SECONDS = 5
# XADD 의 정상 응답 — 스트림 ID 의 bulk string(RESP2)
FAKE_STREAM_ID = b"$15\r\n1765000000000-0\r\n"


def expected_xadd(stream, level, line):
    """계약의 명령을 손으로 RESP 배열로 — 길이는 UTF-8 바이트 수."""
    parts = [b"XADD", stream.encode(), b"MAXLEN", b"~", b"10000", b"*", b"level", level.encode(),
             b"line", line.encode("utf-8")]
    return b"*10\r\n" + b"".join(b"$" + str(len(part)).encode() + b"\r\n" + part + b"\r\n" for part in parts)


class FakeRedis:
    """테스트 안에서 여는 가짜 Redis — RESP 배열 명령을 읽어 모으고 정한 대로 답한다.

    behavior: "reply"(스트림 ID 로 답함) · "error"(-ERR) · "http"(Redis 가 아닌 서비스의 답) · "silent"(읽기만 하고 답하지 않음) ·
    "no_read"(연결만 받고 읽지 않음)
    before_reply: 명령을 다 읽은 뒤 답하기 전에 부르는 것(인자 목록을 받음) — 느린 Redis 를 흉내 낸다.
    """

    def __init__(self, behavior="reply", receive_buffer_bytes=None, backlog=64):
        self.behavior = behavior
        self.before_reply = None
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if receive_buffer_bytes:
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer_bytes)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(backlog)
        self.port = self.listener.getsockname()[1]
        self.condition = threading.Condition()
        self.connections = 0
        self.commands = []
        self.received = bytearray()
        self.accepted = []
        self.closed = False
        threading.Thread(target=self.accept_loop, daemon=True).start()

    @property
    def address(self):
        return ("127.0.0.1", self.port)

    def accept_loop(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            with self.condition:
                if self.closed:
                    connection.close()
                    return
                self.connections += 1
                self.accepted.append(connection)
                self.condition.notify_all()
            if self.behavior != "no_read":
                threading.Thread(target=self.serve, args=(connection,), daemon=True).start()

    def record(self, data):
        with self.condition:
            self.received += data

    def read_command(self, reader):
        header = reader.readline()
        if not header:
            return None
        self.record(header)
        if not header.startswith(b"*"):
            raise ValueError(f"RESP 배열이 아니다: {header[:40]!r}")
        arguments = []
        for _ in range(int(header[1:-2])):
            length_line = reader.readline()
            self.record(length_line)
            data = reader.read(int(length_line[1:-2]) + 2)
            self.record(data)
            arguments.append(data[:-2])
        return arguments

    def serve(self, connection):
        reader = connection.makefile("rb")
        try:
            while True:
                arguments = self.read_command(reader)
                if arguments is None:
                    return
                with self.condition:
                    self.commands.append(arguments)
                    self.condition.notify_all()
                if self.before_reply is not None:
                    self.before_reply(arguments)
                if self.behavior == "reply":
                    connection.sendall(FAKE_STREAM_ID)
                elif self.behavior == "error":
                    connection.sendall(b"-ERR fake failure\r\n")
                elif self.behavior == "http":
                    connection.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        except (OSError, ValueError):
            return
        finally:
            reader.close()

    def wait_for(self, predicate, seconds=5.0):
        with self.condition:
            return self.condition.wait_for(predicate, seconds)

    def connection_count(self):
        with self.condition:
            return self.connections

    def received_bytes(self):
        with self.condition:
            return bytes(self.received)

    def entries(self):
        """받은 XADD 마다 (수준, 줄) — 글로."""
        with self.condition:
            commands = list(self.commands)
        return [(arguments[7].decode("utf-8"), arguments[9].decode("utf-8")) for arguments in commands]

    def clear(self):
        with self.condition:
            self.commands.clear()
            self.received.clear()

    def close(self):
        with self.condition:
            self.closed = True
            accepted = list(self.accepted)
        self.listener.close()
        for connection in accepted:
            with contextlib.suppress(OSError):
                connection.close()


def closed_port():
    """방금 닫은 포트 — 연결하면 곧 거절된다."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class LogStreamTestMixin:
    """가짜 Redis 와 그곳에 보내는 스트림을 모듈 전역 runner.server.log_stream 에 끼운다."""

    def install_fake_redis(self, behavior="reply", **options):
        fake_redis = FakeRedis(behavior, **options)
        self.addCleanup(fake_redis.close)
        return fake_redis

    def install_stream(self, address, stream_name="logs"):
        stream = LogStream(address, stream_name)
        patcher = mock.patch.object(runner.server, "log_stream", stream)
        patcher.start()
        self.addCleanup(patcher.stop)
        return stream

    def timed_call(self, function):
        """function 을 부르고 걸린 초 — 걸리거나 예외를 밖으로 내면 실패."""
        outcome = {}

        def target():
            started = time.monotonic()
            try:
                function()
            except BaseException as error:      # 밖으로 나온 것은 무엇이든 실패로 센다
                outcome["error"] = error
            outcome["elapsed"] = time.monotonic() - started

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(HANG_GUARD_SECONDS)
        if thread.is_alive():
            self.fail(f"로그 호출이 {HANG_GUARD_SECONDS}초 안에 돌아오지 않았다 — 보내기가 앱을 멈춘다")
        if "error" in outcome:
            self.fail(f"로그 호출이 예외를 밖으로 냈다: {outcome['error']!r}")
        return outcome["elapsed"]

    def drain(self):
        """보내기는 일꾼 스레드가 한다 — 받은 것을 보기 전에 대기열이 비고 보내던 줄이 끝나기를 기다린다."""
        self.assertTrue(runner.server.log_stream.flush(HANG_GUARD_SECONDS),
                        f"로그 스트림의 대기열이 {HANG_GUARD_SECONDS}초 안에 비지 않았다")

    def assert_paused(self, stream, started=None):
        """쉬고 있다 — started(줄을 남긴 때)를 주면 일꾼이 실패를 알아채 쉼에 든 때가 시간 제한의 몇 배 안인지도 본다."""
        remaining = stream.paused_until - time.monotonic()
        self.assertGreater(remaining, stream.pause_seconds - 5,
                           f"실패 뒤 쉬지 않는다(남은 쉼 {remaining:.2f}초, 정한 쉼 {stream.pause_seconds}초)")
        if started is not None:
            noticed = stream.paused_until - stream.pause_seconds - started
            self.assertLess(noticed, CALL_BOUND_SECONDS,
                            f"일꾼이 실패를 알아채는 데 {noticed:.2f}초 — 보내기의 시간 제한이 너무 길다")


# (LOG_REDIS_URL, 보낼 주소, 문제의 종류) — 주소가 있는데 쓸 수 없으면 보내지 않고 종류를 남긴다
ADDRESS_TABLE = [
    ("redis://redis-host:6390", ("redis-host", 6390), None),
    ("redis://redis-host", ("redis-host", 6379), None),
    ("redis://redis-host:6390/", ("redis-host", 6390), None),
    ("", None, None),
    (None, None, None),
    ("redis-host:6379", None, "scheme"),
    ("rediss://redis-host:6379", None, "scheme"),
    ("redis://:PASSWORD-MARKER@redis-host:6379", None, "credentials"),
    ("redis://user-name:PASSWORD-MARKER@redis-host:6379", None, "credentials"),
    ("redis://redis-host:6379/2", None, "database"),
    ("redis://127.0.0.1:6379/0", None, "database"),
    ("redis://", None, "host"),
    ("redis://redis-host:0", None, "port"),
    ("redis://redis-host:not-a-port", None, "port"),
    ("redis://redis-host:99999", None, "port"),
]


class RedisAddressTest(unittest.TestCase):
    def test_redis_호스트_포트의_꼴만_쓰고_그_밖은_보내지_않고_종류를_남긴다(self):
        for raw_url, expected_address, expected_problem in ADDRESS_TABLE:
            with self.subTest(raw_url=raw_url):
                self.assertEqual(read_redis_url(raw_url), (expected_address, expected_problem))
                stream = LogStream.from_environment({} if raw_url is None else {"LOG_REDIS_URL": raw_url})
                self.assertEqual((stream.address, stream.address_problem), (expected_address, expected_problem))

    def test_환경에서_주소와_스트림_이름을_읽는다(self):
        self.assertIsNone(LogStream.from_environment({}).address, "LOG_REDIS_URL 이 없는데 보낼 주소가 있다")
        self.assertIsNone(LogStream.from_environment({"LOG_REDIS_URL": ""}).address,
                          "LOG_REDIS_URL 이 빈 글인데 보낼 주소가 있다")
        default = LogStream.from_environment({"LOG_REDIS_URL": "redis://redis-host:6379"})
        self.assertEqual((default.address, default.stream), (("redis-host", 6379), "logs"))
        custom = LogStream.from_environment({"LOG_REDIS_URL": "redis://redis-host:6379", "LOG_STREAM": "other-logs"})
        self.assertEqual(custom.stream, "other-logs")


class StartupAddressWarningTest(LogStreamTestMixin, unittest.TestCase):
    """쓸 수 없는 LOG_REDIS_URL 은 뜰 때 경고 한 줄 — 주소의 글자 없이 종류만. 비었으면 아무 줄도 없다."""

    def startup_lines(self, raw_url):
        import runner.__main__ as entry
        from runner.config import RunnerConfig
        stream = LogStream.from_environment({"LOG_REDIS_URL": raw_url})
        fake_server = types.SimpleNamespace(server_address=("127.0.0.1", 4321), serve_forever=lambda: None)
        standard_output = io.StringIO()
        with mock.patch.object(entry, "log_stream", stream), \
                mock.patch.object(entry.RunnerConfig, "from_environment", return_value=RunnerConfig.from_environment({})), \
                mock.patch.object(entry, "own_ledger_directory"), mock.patch.object(entry, "drop_privileges"), \
                mock.patch.object(entry, "make_undumpable", return_value=True), \
                mock.patch.object(entry, "create_server", return_value=fake_server), \
                contextlib.redirect_stdout(standard_output):
            entry.main()
        return standard_output.getvalue().splitlines()

    def test_꼴마다_경고_줄은_쓸_수_없을_때만_정확히_한_번이고_주소의_글자가_없다(self):
        for raw_url, expected_address, expected_problem in ADDRESS_TABLE:
            if raw_url is None:
                continue
            with self.subTest(raw_url=raw_url):
                lines = self.startup_lines(raw_url)
                warnings = [line for line in lines if "log_stream=" in line]
                if expected_problem is None:
                    self.assertEqual(warnings, [], "쓸 수 있거나 빈 주소인데 경고를 남겼다")
                else:
                    self.assertEqual(warnings, [f"-:claude-runner:startup log_stream=off reason={expected_problem}"])
                for line in lines:
                    self.assertNotIn("PASSWORD-MARKER", line, "경고 줄에 주소의 비밀번호가 실렸다")
                    self.assertNotIn("redis-host", line, "경고 줄에 주소의 글자가 실렸다")


class XaddContractTest(LogStreamTestMixin, unittest.TestCase):
    def test_보낸_바이트가_계약의_XADD_명령과_같고_한국어_줄의_길이는_바이트_수다(self):
        fake_redis = self.install_fake_redis()
        self.install_stream(fake_redis.address)
        message = "run 한국어가 든 줄 · 가나다"
        with contextlib.redirect_stdout(io.StringIO()) as standard_output:
            log_line("contract-1", message, "warning")
        self.drain()
        line = f"contract-1:claude-runner:{message}"
        self.assertNotEqual(len(line), len(line.encode("utf-8")), "한국어가 든 줄이어야 길이의 단위를 가린다")
        self.assertEqual(fake_redis.received_bytes(), expected_xadd("logs", "warning", line))
        self.assertEqual(standard_output.getvalue(), line + "\n", "표준 출력의 줄이 달라졌다")

    def test_줄바꿈이_든_줄과_긴_줄도_정상_경로로_원문_그대로_간다(self):
        fake_redis = self.install_fake_redis()
        self.install_stream(fake_redis.address)
        messages = ["run 첫 줄\n둘째 줄", "run 윈도 줄바꿈\r\n다음", "run 긴 줄 " + "가나다abc" * 8000]
        with contextlib.redirect_stdout(io.StringIO()):
            for index, message in enumerate(messages):
                log_line(f"special-{index}", message, "info")
        self.drain()
        expected = [("info", f"special-{index}:claude-runner:{message}") for index, message in enumerate(messages)]
        self.assertGreater(len(expected[2][1].encode("utf-8")), 60_000, "긴 줄이 수십 KB 가 아니다(준비가 틀렸다)")
        self.assertEqual(fake_redis.entries(), expected, "스트림에 간 line 칸이 원문과 다르다")
        self.assertEqual(fake_redis.connection_count(), 3, "정상 응답인데 쉬었다")

    def test_스트림_이름은_LOG_STREAM_을_따른다(self):
        fake_redis = self.install_fake_redis()
        stream = LogStream.from_environment({"LOG_REDIS_URL": f"redis://127.0.0.1:{fake_redis.port}",
                                             "LOG_STREAM": "other-logs"})
        stream.timeout_seconds = TIMEOUT_SECONDS
        stream.send("info", "a:claude-runner:b")
        self.assertEqual(fake_redis.received_bytes(), expected_xadd("other-logs", "info", "a:claude-runner:b"))


class FailureDoesNotBlockTest(LogStreamTestMixin, unittest.TestCase):
    """닿지 않음 · 느림 · 오류 — 로그 호출은 시간 제한의 몇 배 안에 돌아오고, 표준 출력의 줄은 그대로 남고, 쉰다."""

    def log_and_time(self, request_id="fail-1"):
        standard_output = io.StringIO()
        with contextlib.redirect_stdout(standard_output):
            elapsed = self.timed_call(lambda: log_line(request_id, "run purpose=chat result=succeeded", "info"))
        self.drain()
        self.assertEqual(standard_output.getvalue(), f"{request_id}:claude-runner:run purpose=chat result=succeeded\n",
                         "보내기가 실패하자 표준 출력의 줄이 달라졌다")
        return elapsed

    def test_닫힌_포트여도_곧_돌아오고_쉰다(self):
        stream = self.install_stream(("127.0.0.1", closed_port()))
        started = time.monotonic()
        elapsed = self.log_and_time()
        self.assertLess(elapsed, CALL_BOUND_SECONDS)
        self.assert_paused(stream, started)

    def test_연결을_받아들이지_않는_서버여도_연결의_시간_제한_안에_돌아온다(self):
        # 대기열이 0 인 듣는 소켓을 연결 하나로 채운다 — 그다음 연결은 받아들여지지 않고 SYN 이 버려진다
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(0)
        filler = socket.create_connection(listener.getsockname(), timeout=1)
        self.addCleanup(filler.close)
        # 준비 확인 — 다음 연결이 정말 받아들여지지 않는다(시간 제한으로 끝난다)
        with self.assertRaises(TimeoutError, msg="듣는 소켓이 연결을 받아들인다(준비가 틀렸다)"):
            socket.create_connection(listener.getsockname(), timeout=TIMEOUT_SECONDS).close()
        stream = self.install_stream(listener.getsockname())
        started = time.monotonic()
        elapsed = self.log_and_time()
        self.assertLess(elapsed, CALL_BOUND_SECONDS)
        self.assert_paused(stream, started)

    def test_답하지_않는_서버여도_읽기의_시간_제한_안에_돌아온다(self):
        fake_redis = self.install_fake_redis("silent")
        stream = self.install_stream(fake_redis.address)
        started = time.monotonic()
        elapsed = self.log_and_time()
        self.assertLess(elapsed, CALL_BOUND_SECONDS)
        self.assertEqual(len(fake_redis.commands), 1, "답하지 않는 서버에 명령이 닿지 않았다(준비가 틀렸다)")
        self.assert_paused(stream, started)

    def test_읽지_않는_서버에_큰_줄을_보내도_쓰기의_시간_제한_안에_돌아온다(self):
        fake_redis = self.install_fake_redis("no_read", receive_buffer_bytes=4096)
        stream = self.install_stream(fake_redis.address)
        big_line = "big:claude-runner:" + "가" * 3_000_000       # 약 9MB — 소켓의 버퍼를 넘는다
        elapsed = self.timed_call(lambda: stream.send("info", big_line))
        self.assertLess(elapsed, CALL_BOUND_SECONDS)
        self.assertEqual(fake_redis.connection_count(), 1, "읽지 않는 서버에 연결이 닿지 않았다(준비가 틀렸다)")
        self.assert_paused(stream)

    def test_오류_응답이어도_곧_돌아오고_쉰다(self):
        fake_redis = self.install_fake_redis("error")
        stream = self.install_stream(fake_redis.address)
        started = time.monotonic()
        elapsed = self.log_and_time()
        self.assertLess(elapsed, CALL_BOUND_SECONDS)
        self.assertEqual(len(fake_redis.commands), 1)
        self.assert_paused(stream, started)

    def test_Redis_가_아닌_답이면_실패로_세어_쉬고_그동안_다시_연결하지_않는다(self):
        fake_redis = self.install_fake_redis("http")
        stream = self.install_stream(fake_redis.address)
        started = time.monotonic()
        self.log_and_time("not-redis-1")
        self.assert_paused(stream, started)
        for index in range(3):
            self.log_and_time(f"not-redis-{index + 2}")
        self.assertEqual(fake_redis.connection_count(), 1, "Redis 가 아닌 답을 성공으로 세어 줄마다 연결했다")

    def test_쉬는_동안에는_다시_연결하지_않고_쉼이_끝나면_다시_보낸다(self):
        fake_redis = self.install_fake_redis("silent")
        stream = self.install_stream(fake_redis.address)
        self.log_and_time("first")
        self.assertEqual(fake_redis.connection_count(), 1)
        for index in range(5):
            elapsed = self.log_and_time(f"paused-{index}")
            self.assertLess(elapsed, TIMEOUT_SECONDS / 2, "쉬는 동안의 로그 호출이 보내기를 기다렸다")
        self.assertEqual(fake_redis.connection_count(), 1, "쉬는 동안에 다시 연결했다")
        # 쉼이 곧 끝나는 때로 당기고, 그사이 Redis 가 살아난다
        fake_redis.behavior = "reply"
        stream.paused_until = time.monotonic() + 0.2
        deadline = stream.paused_until
        while time.monotonic() <= deadline:
            time.sleep(0.02)
        self.log_and_time("resumed")
        self.assertEqual(fake_redis.connection_count(), 2, "쉼이 끝났는데 다시 보내지 않았다")
        self.assertEqual(fake_redis.entries()[-1], ("info", "resumed:claude-runner:run purpose=chat result=succeeded"))


class ConcurrentLinesTest(LogStreamTestMixin, unittest.TestCase):
    THREADS = 8
    LINES_PER_THREAD = 20

    def run_threads(self, work):
        barrier = threading.Barrier(self.THREADS)
        elapsed = [None] * self.THREADS
        errors = []

        def target(thread_index):
            barrier.wait()
            started = time.monotonic()
            try:
                work(thread_index)
            except BaseException as error:
                errors.append(repr(error))
            elapsed[thread_index] = time.monotonic() - started

        threads = [threading.Thread(target=target, args=(index,), daemon=True) for index in range(self.THREADS)]
        with contextlib.redirect_stdout(io.StringIO()):
            started = time.monotonic()
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(HANG_GUARD_SECONDS * 2)
            wall = time.monotonic() - started
        self.assertFalse(any(thread.is_alive() for thread in threads), "로그를 남기던 스레드가 돌아오지 않았다")
        self.assertEqual(errors, [], "로그 호출이 예외를 밖으로 냈다")
        return elapsed, wall

    def test_여러_스레드의_줄이_섞이거나_빠지지_않는다(self):
        fake_redis = self.install_fake_redis()
        self.install_stream(fake_redis.address)

        def work(thread_index):
            for line_index in range(self.LINES_PER_THREAD):
                log_line(f"thread-{thread_index}-{line_index}", f"run 줄 {thread_index} {line_index} " + "가" * 200)

        self.run_threads(work)
        self.drain()
        expected = sorted(f"thread-{thread_index}-{line_index}:claude-runner:run 줄 {thread_index} {line_index} "
                          + "가" * 200
                          for thread_index in range(self.THREADS) for line_index in range(self.LINES_PER_THREAD))
        self.assertEqual(sorted(line for _, line in fake_redis.entries()), expected,
                         "스트림에 간 줄이 빠지거나 섞이거나 두 번 갔다")
        with fake_redis.condition:
            commands = list(fake_redis.commands)
        for arguments in commands:
            self.assertEqual(arguments[:9], [b"XADD", b"logs", b"MAXLEN", b"~", b"10000", b"*", b"level", b"info",
                                             b"line"])

    def test_실패_중에_스레드들이_서로를_줄_세우지_않는다(self):
        fake_redis = self.install_fake_redis("silent")
        self.install_stream(fake_redis.address)
        elapsed, wall = self.run_threads(lambda thread_index: log_line(f"together-{thread_index}", "run x", "info"))
        self.assertLess(max(elapsed), CALL_BOUND_SECONDS, f"스레드마다 걸린 초: {elapsed}")
        self.assertLess(wall, CALL_BOUND_SECONDS,
                        f"함께 남긴 로그가 차례로 기다렸다(전체 {wall:.2f}초, 스레드마다 {elapsed})")
        self.drain()
        before = fake_redis.connection_count()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertLess(self.timed_call(lambda: log_line("after", "run x")), TIMEOUT_SECONDS / 2)
        self.assertEqual(fake_redis.connection_count(), before, "실패 뒤 쉬는 동안에 다시 연결했다")


class QueuedSendingTest(LogStreamTestMixin, unittest.TestCase):
    """로그를 남기는 스레드는 보내기를 기다리지 않는다 — 줄을 대기열에 넣고 곧 돌아오고, 보내기는 일꾼 스레드 하나가 한다."""

    def test_이름_풀이가_느려도_log_line_은_곧_돌아온다(self):
        original_getaddrinfo = socket.getaddrinfo
        resolving = threading.Event()

        def slow_getaddrinfo(*arguments, **keywords):
            resolving.set()
            time.sleep(2.0)
            return original_getaddrinfo(*arguments, **keywords)

        self.install_stream(("slow-name.invalid", 6379))
        with mock.patch.object(socket, "getaddrinfo", slow_getaddrinfo), contextlib.redirect_stdout(io.StringIO()):
            first = self.timed_call(lambda: log_line("slow-name-1", "run x", "info"))
            self.assertTrue(resolving.wait(HANG_GUARD_SECONDS), "이름 풀이를 거치지 않았다(준비가 틀렸다)")
            # 일꾼이 이름 풀이에 붙잡혀 있는 동안 남기는 줄
            second = self.timed_call(lambda: log_line("slow-name-2", "run x", "info"))
        self.assertLess(first, TIMEOUT_SECONDS / 2, "이름 풀이를 로그를 남기는 스레드가 기다렸다")
        self.assertLess(second, TIMEOUT_SECONDS / 2, "일꾼이 이름 풀이 중일 때 로그를 남기는 스레드가 기다렸다")

    def test_대기열이_차면_그_줄은_버리고_막지_않는다(self):
        fake_redis = self.install_fake_redis()
        release = threading.Event()
        self.addCleanup(release.set)
        fake_redis.before_reply = lambda arguments: release.wait(HANG_GUARD_SECONDS)
        stream = self.install_stream(fake_redis.address)
        stream.timeout_seconds = HANG_GUARD_SECONDS + 1     # 붙잡힌 일꾼이 시간 제한으로 먼저 풀리지 않게
        stream.queue_size = 2
        standard_output = io.StringIO()
        with contextlib.redirect_stdout(standard_output):
            log_line("queued-0", "run x")
            self.assertTrue(fake_redis.wait_for(lambda: len(fake_redis.commands) >= 1),
                            "첫 줄이 가짜 Redis 에 닿지 않았다(준비가 틀렸다)")
            # 일꾼은 첫 줄의 답을 기다린다 — 대기열에는 둘만 들어가고 나머지는 버린다
            elapsed = self.timed_call(lambda: [log_line(f"queued-{index}", "run x") for index in range(1, 11)])
        self.assertLess(elapsed, TIMEOUT_SECONDS / 2, "대기열이 찼을 때 로그를 남기는 스레드가 기다렸다")
        self.assertEqual(len(standard_output.getvalue().splitlines()), 11, "버린 줄이 표준 출력에서도 빠졌다")
        release.set()
        self.drain()
        self.assertEqual([line for _, line in fake_redis.entries()],
                         [f"queued-{index}:claude-runner:run x" for index in range(3)],
                         "대기열의 한도를 넘은 줄을 보냈거나, 한도 안의 줄을 보내지 않았다")

    def test_보내기가_예외를_내도_일꾼은_죽지_않고_다음_줄을_보낸다(self):
        fake_redis = self.install_fake_redis()
        stream = self.install_stream(fake_redis.address)
        original_send = stream.send
        sent_lines = []

        def send_raising_once(level, line):
            sent_lines.append(line)
            if len(sent_lines) == 1:
                raise RuntimeError("send failed")
            original_send(level, line)

        stream.send = send_raising_once
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            log_line("raise-1", "run x")
            self.drain()
            log_line("raise-2", "run x")
            self.drain()
        self.assertEqual(fake_redis.entries(), [("info", "raise-2:claude-runner:run x")],
                         "예외 뒤의 줄이 스트림에 가지 않았다 — 일꾼이 조용히 멈췄다")


class RunSlotNotHeldByLogTest(LogStreamTestMixin, RunnerTestCase):
    """run 줄은 run 자리를 쥔 채 남긴다 — Redis 가 느려도(시간 제한 안) 그 때문에 자리가 더 잡혀 있지 않다."""

    def test_claude_가_끝난_뒤_곧바로_온_다음_호출은_busy_를_받지_않는다(self):
        fake_redis = self.install_fake_redis()
        stream = self.install_stream(fake_redis.address)
        # 느리지만 실패하지 않는 Redis — 시간 제한을 넉넉히 두고, A 의 run 줄의 답을 테스트가 다 볼 때까지 붙잡는다
        stream.timeout_seconds = HANG_GUARD_SECONDS * 2
        run_line_arrived, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow_for_first_run_line(arguments):
            if b"slow-a:claude-runner:run " in arguments[9]:
                run_line_arrived.set()
                release.wait(HANG_GUARD_SECONDS * 2)

        fake_redis.before_reply = slow_for_first_run_line
        self.set_mode("json")
        outcome = {}
        with self.captured_output():
            first = threading.Thread(target=lambda: outcome.setdefault("a", self.run_claude(request_id="slow-a")),
                                     daemon=True)
            first.start()
            self.assertTrue(run_line_arrived.wait(HANG_GUARD_SECONDS), "A 의 run 줄이 스트림에 가지 않았다(준비가 틀렸다)")
            # A 의 run 줄이 느린 Redis 에 붙잡혀 있는 동안 — run 자리는 놓여야 한다(로그 때문에 잡혀 있다면 끝까지 풀리지 않는다)
            deadline = time.monotonic() + HANG_GUARD_SECONDS
            while self.http_server.run_lock.locked() and time.monotonic() < deadline:
                time.sleep(0.005)
            held = self.http_server.run_lock.locked()
            second = self.run_claude(request_id="slow-b")
            release.set()
            first.join(HANG_GUARD_SECONDS)
            self.drain()
        self.assertFalse(held, "run 줄을 느린 Redis 에 보내는 동안 run 자리가 잡혀 있다")
        self.assertEqual(second[0], 200, f"claude 가 끝난 뒤 곧바로 온 다음 호출이 성공하지 않았다: {second}")
        self.assertEqual(outcome["a"][0], 200)


class RequestPathLogStreamTest(LogStreamTestMixin, RunnerTestCase):
    """실제 요청 경로(POST /runs · 설정 경로)를 가짜 Redis 에 붙여 돌린다."""

    def setUp(self):
        super().setUp()
        self.fake_redis = self.install_fake_redis()
        self.stream = self.install_stream(self.fake_redis.address)

    def run_mixed_requests(self, prefix):
        self.set_mode("json")
        self.assertEqual(self.run_claude(request_id=f"{prefix}-ok")[0], 200)
        self.set_mode("fail")
        self.assert_error(self.run_claude(request_id=f"{prefix}-fail"), 502, "claude_failed")
        self.assert_error(self.run_claude(request_id=f"{prefix}-purpose", purpose="no-such-purpose"),
                          422, "unknown_purpose")

    def test_실제_요청의_줄이_표준_출력의_줄과_같게_스트림에_가고_파서의_꼴에_맞는다(self):
        with self.captured_output() as (standard_output, standard_error):
            self.run_mixed_requests("path")
        self.drain()
        printed = standard_output.getvalue().splitlines()
        sent = [line for _, line in self.fake_redis.entries()]
        self.assertEqual(sent, printed, "스트림에 간 줄이 표준 출력의 줄과 다르다")
        self.assertEqual(standard_error.getvalue(), "")
        self.assertEqual(len(sent), 2, f"run 줄 둘(성공 · 실패)이어야 한다: {sent}")
        for line, request_id in zip(sent, ("path-ok", "path-fail")):
            match = OBSERVE_LINE_SHAPE.fullmatch(line)
            self.assertIsNotNone(match, f"관측 서버의 파서가 나누지 못하는 줄: {line!r}")
            self.assertEqual(match.group(1), request_id)
            self.assertEqual(match.group(2), "claude-runner")
            self.assertTrue(match.group(3).startswith("run purpose=chat result="), line)

    def test_보내는_줄에_프롬프트_답_토큰_인증_값이_없다(self):
        api_key = "sk-ant-api03-API-KEY-MARKER-for-log-stream"
        self.restart_server(api_key=api_key)
        self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS)
        prompt = "PROMPT-MARKER-로그에-가면-안-되는-프롬프트 비밀 내용"
        authorization = "Bearer AUTHORIZATION-MARKER-for-log-stream"
        headers = {CALL_SECRET_HEADER: TEST_CALL_SECRET, "Authorization": authorization}
        with self.captured_output():
            for index, mode in enumerate(("json", "fail", "json_is_error", "fail_plain", "json")):
                self.set_mode(mode)
                self.json_request("POST", "/runs", {"purpose": "chat", "prompt": prompt,
                                                    "request_id": f"secret-{index}"}, headers, ensure_ascii=False)
            self.json_request("POST", "/runs", {"purpose": "chat", "prompt": prompt},
                              {CALL_SECRET_HEADER: "wrong-secret", "Authorization": authorization})
            self.set_limits(total=WIDE_LIMITS, chat=WIDE_LIMITS)
        self.drain()
        received = self.fake_redis.received_bytes()
        run_lines = [line for _, line in self.fake_redis.entries() if ":claude-runner:run " in line]
        self.assertGreaterEqual(len(run_lines), 5, f"요청의 run 줄이 스트림에 다 가지 않았다(대조가 비었다): {run_lines}")
        forbidden = {
            "프롬프트": prompt, "프롬프트의 표식": "PROMPT-MARKER", "답": FAKE_ANSWER.strip(), "답의 표식": "ANSWER-MARKER",
            "구독 토큰": TEST_TOKEN, "토큰의 표식": "TOKEN-MARKER", "API 키": api_key, "API 키의 표식": "API-KEY-MARKER",
            "호출 비밀": TEST_CALL_SECRET, "설정 비밀": TEST_SETTINGS_SECRET, "Authorization": "AUTHORIZATION-MARKER",
            "claude 의 표준 오류": STDERR_MARKER, "claude 의 오류 글": "failed with",
        }
        for name, text in forbidden.items():
            with self.subTest(name=name):
                self.assertNotIn(text.encode("utf-8"), received, f"스트림에 보낸 바이트에 {name} 이(가) 들어 있다")

    def test_주소가_비면_연결을_시도하지_않고_표준_출력은_켤_때와_같다(self):
        def normalized(output):
            return [re.sub(r"duration_ms=\d+", "duration_ms=N", line) for line in output.splitlines()]

        with self.captured_output() as (output_with_stream, _):
            self.run_mixed_requests("same")
        self.drain()
        self.install_stream(LogStream.from_environment({"LOG_REDIS_URL": ""}).address)
        self.assertIsNone(runner.server.log_stream.address)
        with mock.patch.object(runner.server.socket, "create_connection",
                               wraps=socket.create_connection) as create_connection:
            with self.captured_output() as (output_without_stream, standard_error):
                self.run_mixed_requests("same")
        # socket 모듈은 하나다 — 테스트의 HTTP 클라이언트가 실행 자리에 거는 연결은 빼고 센다
        stream_connections = [call for call in create_connection.call_args_list
                              if call.args[0] != ("127.0.0.1", self.port)]
        self.assertEqual(stream_connections, [], "주소가 비었는데 연결을 시도했다")
        self.assertEqual(self.fake_redis.connection_count(), 2, "켠 때의 줄이 가짜 Redis 에 닿지 않았다(대조가 비었다)")
        self.assertEqual(standard_error.getvalue(), "")
        self.assertEqual(len(normalized(output_without_stream.getvalue())), 2)
        self.assertEqual(normalized(output_with_stream.getvalue()), normalized(output_without_stream.getvalue()),
                         "보내기를 켜자 표준 출력의 줄이 달라졌다")


class LogLevelTableTest(LogStreamTestMixin, RunnerTestCase):
    """로그를 남기는 곳마다 스트림에 가는 수준 — 성공한 run 은 info, 실패한 run 과 상태의 경고는 warning,
    내부 오류 · 장부를 열지 못한 시작은 error, 끊김 · 회복 · 시작은 info."""

    def setUp(self):
        super().setUp()
        self.fake_redis = self.install_fake_redis()
        self.install_stream(self.fake_redis.address)

    def fail_three_times(self):
        # 앞선 줄의 실패가 세어져 있지 않게 성공 한 번으로 0 에서 시작한다
        self.set_mode("json")
        self.assertEqual(self.run_claude(request_id="lv-reset")[0], 200)
        self.set_mode("fail")
        for index in range(1, 4):
            self.assert_error(self.run_claude(request_id=f"lv-failing-{index}"), 502, "claude_failed")

    def recover(self):
        self.fail_three_times()
        self.set_mode("json")
        self.assertEqual(self.run_claude(request_id="lv-recovered")[0], 200)

    def internal_error(self):
        def raising_route(handler):
            raise RuntimeError("route failed")

        with mock.patch.dict(runner.server.ROUTES, {("GET", "/usage"): raising_route}):
            status, _ = self.raw_request("GET", "/usage")
        self.assertEqual(status, 500)

    def response_write_failed(self):
        def broken_pipe(*arguments):
            raise BrokenPipeError()

        handler = types.SimpleNamespace(request_id="lv-disconnect", path="/runs", close_connection=False,
                                        send_response=broken_pipe, send_header=broken_pipe,
                                        end_headers=broken_pipe, wfile=None)
        RunnerHandler.send_json(handler, 200, {"success": True})

    def handler_failed(self, error):
        try:
            raise error
        except type(error):
            self.http_server.handle_error(None, ("127.0.0.1", 0))

    def startup_without_ledger(self):
        self.http_server.stopped_by_test = True
        self.stop_server()
        with mock.patch.object(UsageLedger, "prepare", side_effect=sqlite3.OperationalError("database is locked")):
            self.start_server()

    def main_entry(self):
        import runner.__main__ as entry
        fake_server = types.SimpleNamespace(server_address=("127.0.0.1", 4321), serve_forever=lambda: None)
        with mock.patch.object(entry.RunnerConfig, "from_environment", return_value=self.config), \
                mock.patch.object(entry, "own_ledger_directory", side_effect=PermissionError("not owner")), \
                mock.patch.object(entry, "drop_privileges"), \
                mock.patch.object(entry, "make_undumpable", return_value=False), \
                mock.patch.object(entry, "create_server", return_value=fake_server):
            entry.main()

    def test_줄마다_정한_수준으로_보낸다(self):
        def succeed():
            self.set_mode("json")
            self.assertEqual(self.run_claude(request_id="lv-run-ok")[0], 200)

        def fail():
            self.set_mode("fail")
            self.assert_error(self.run_claude(request_id="lv-run-fail"), 502, "claude_failed")

        table = [
            # (곳, 일으키는 것, 줄의 머리, 수준)
            ("run 성공", succeed, "lv-run-ok:claude-runner:run purpose=chat result=succeeded", "info"),
            ("run 실패", fail, "lv-run-fail:claude-runner:run purpose=chat result=failed", "warning"),
            ("internal_error", self.internal_error, "-:claude-runner:internal_error path=/usage", "error"),
            ("응답을 쓰다 끊김", self.response_write_failed, "lv-disconnect:claude-runner:client_disconnected", "info"),
            ("health claude_failing", self.fail_three_times,
             "lv-failing-3:claude-runner:health claude_failing consecutive_failures=3", "warning"),
            ("health recovered", self.recover, "lv-recovered:claude-runner:health recovered after=3", "info"),
            ("처리 중 끊김", lambda: self.handler_failed(ConnectionResetError()),
             "-:claude-runner:client_disconnected", "info"),
            ("처리 중 오류", lambda: self.handler_failed(ValueError()),
             "-:claude-runner:handler_error type=ValueError", "error"),
            ("시작 — 장부를 열지 못함", self.startup_without_ledger, "-:claude-runner:startup ledger=unavailable", "error"),
            ("시작 — 장부 폴더의 소유", self.main_entry, "-:claude-runner:startup ledger_owner=unchanged", "warning"),
            ("시작 — 덤프 불가", self.main_entry, "-:claude-runner:startup dumpable=unchanged", "warning"),
            ("시작 — 포트", self.main_entry, "-:claude-runner:startup listening port=4321", "info"),
        ]
        for place, trigger, line_head, level in table:
            with self.subTest(place=place):
                self.fake_redis.clear()
                with self.captured_output():
                    trigger()
                self.drain()
                matching = [entry for entry in self.fake_redis.entries() if entry[1].startswith(line_head)]
                self.assertEqual(len(matching), 1,
                                 f"'{line_head}' 로 시작하는 줄이 하나가 아니다: {self.fake_redis.entries()}")
                self.assertEqual(matching[0][0], level, f"{place} 의 줄의 수준이 다르다: {matching[0][1]}")


class ServerNameEnvironmentTest(LogStreamTestMixin, unittest.TestCase):
    """SERVER_NAME 은 모듈을 읽을 때 정해진다 — 따로 띄운 파이썬에서 본다."""

    def log_in_fresh_process(self, fake_redis, server_name):
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": REPOSITORY_DIRECTORY,
                       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "LANG": "C.UTF-8",
                       "LOG_REDIS_URL": f"redis://127.0.0.1:{fake_redis.port}"}
        if server_name is not None:
            environment["SERVER_NAME"] = server_name
        completed = subprocess.run(
            [sys.executable, "-c", "from runner.server import log_line; log_line('name-probe', 'probe 한글', 'warning')"],
            env=environment, cwd=REPOSITORY_DIRECTORY, capture_output=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))
        return completed.stdout.decode("utf-8")

    def test_서비스_이름은_SERVER_NAME_이고_없거나_비면_claude_runner_다(self):
        for server_name, expected_name in (("practice-name", "practice-name"), (None, "claude-runner"),
                                           ("", "claude-runner")):
            with self.subTest(server_name=server_name):
                fake_redis = self.install_fake_redis()
                printed = self.log_in_fresh_process(fake_redis, server_name)
                expected_line = f"name-probe:{expected_name}:probe 한글"
                self.assertEqual(printed, expected_line + "\n")
                self.assertEqual(fake_redis.received_bytes(), expected_xadd("logs", "warning", expected_line))
                self.assertEqual(OBSERVE_LINE_SHAPE.fullmatch(expected_line).group(2), expected_name)


class RunnerProcessLogStreamTest(RunnerTestCase):
    """`python -m runner` 가 환경의 LOG_REDIS_URL 로 시작 줄을 스트림에 보낸다."""

    def setUp(self):
        super().setUp()
        self.fake_redis = FakeRedis()
        self.addCleanup(self.fake_redis.close)

    def runner_process_environment(self):
        environment = super().runner_process_environment()
        environment["LOG_REDIS_URL"] = f"redis://127.0.0.1:{self.fake_redis.port}"
        return environment

    def test_시작_줄이_스트림에_간다(self):
        process = self.use_runner_process()
        expected_line = f"-:claude-runner:startup listening port={process.port}"
        self.assertTrue(self.fake_redis.wait_for(lambda: len(self.fake_redis.commands) >= 1),
                        "python -m runner 가 스트림에 아무것도 보내지 않았다")
        self.assertIn(("info", expected_line), self.fake_redis.entries())
        self.assertIn(expected_line, process.lines())


if __name__ == "__main__":
    unittest.main()
