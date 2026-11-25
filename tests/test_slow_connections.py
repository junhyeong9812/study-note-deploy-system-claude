"""느린 연결이 스레드를 붙잡지 못한다 — 요청 하나(머리글 + 본문)를 받는 전체 기한 · 동시에 처리하는 연결 수의 상한.

기한(기본 15초) · 전체 상한(기본 64) · 출발지 주소마다의 상한(기본 8)은 설정 `request_deadline_seconds` ·
`max_connections` · `max_connections_per_client` 로 바꿀 수 있다 — 테스트는 줄여서 쓴다.
기한은 읽기 한 번의 제한이 아니라 요청 하나 전체의 것이다: 조금씩 계속 보내는 연결도 기한이 지나면 닫힌다.
상한을 넘는 연결은 읽지도 답하지도 않고 바로 닫는다. 한 주소가 자기 몫을 다 써도 다른 주소의 연결은 받는다.
출발지를 여럿 만드는 법: 리눅스의 루프백 대역(127.0.0.0/8)의 127.0.0.2 · 127.0.0.3 으로 바인드한 소켓.
"""
import http.client
import json
import select
import socket
import threading
import time

from tests.runner_test_case import CALL_SECRET_HEADER, TEST_CALL_SECRET, RunnerTestCase

DEADLINE_SECONDS = 1.5
MAX_CONNECTIONS = 4
TRICKLE_INTERVAL_SECONDS = 0.25
# 기한이 지나고 이만큼 안에 닫혀야 한다 — 이보다 오래 붙잡으면 기한이 없는 것으로 본다
CLOSE_GRACE_SECONDS = 2.0


def closed_by_peer(connection):
    """상대가 연결을 닫았는가 — 받을 것이 없으면 False, EOF · 재설정이면 True(닫기 전에 보낸 응답은 읽어 버린다)."""
    while True:
        readable, _, _ = select.select([connection], [], [], 0)
        if not readable:
            return False
        try:
            data = connection.recv(65536)
        except OSError:
            return True
        if not data:
            return True


class SlowConnectionTest(RunnerTestCase):
    def setUp(self):
        super().setUp()
        # 이 클래스는 전체 상한만 본다 — 주소마다의 상한은 전체와 같게 둔다
        self.restart_server(request_deadline_seconds=DEADLINE_SECONDS, max_connections=MAX_CONNECTIONS,
                            max_connections_per_client=MAX_CONNECTIONS)
        self.connections = []
        self.addCleanup(self.close_connections)

    def close_connections(self):
        for connection in self.connections:
            connection.close()

    def open_connection(self, first_bytes=b"", source="127.0.0.1"):
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=5, source_address=(source, 0))
        self.connections.append(connection)
        if first_bytes:
            connection.sendall(first_bytes)
        return connection

    def seconds_until_closed_while_trickling(self, connection, piece, limit_seconds):
        """piece 를 조금씩 계속 보내며 서버가 닫을 때까지의 시간 — limit_seconds 안에 닫지 않으면 None."""
        started = time.monotonic()
        while time.monotonic() - started < limit_seconds:
            try:
                connection.sendall(piece)
            except OSError:
                return time.monotonic() - started
            if closed_by_peer(connection):
                return time.monotonic() - started
            time.sleep(TRICKLE_INTERVAL_SECONDS)
        return None

    def assert_closed_after_deadline(self, seconds):
        self.assertIsNotNone(seconds, f"조금씩 보내는 연결을 {DEADLINE_SECONDS + CLOSE_GRACE_SECONDS + 2}초가 지나도 "
                                      "닫지 않았다(전체 기한이 없다)")
        self.assertGreaterEqual(seconds, DEADLINE_SECONDS - 0.4, f"기한({DEADLINE_SECONDS}초)보다 일찍 닫았다: {seconds:.2f}초")
        self.assertLessEqual(seconds, DEADLINE_SECONDS + CLOSE_GRACE_SECONDS,
                             f"기한({DEADLINE_SECONDS}초)이 지나고도 오래 붙잡았다: {seconds:.2f}초")

    def test_headers_sent_line_by_line_are_cut_at_the_deadline(self):
        connection = self.open_connection(b"GET /health HTTP/1.1\r\nHost: runner\r\n")
        seconds = self.seconds_until_closed_while_trickling(
            connection, b"X-Slow: y\r\n", DEADLINE_SECONDS + CLOSE_GRACE_SECONDS + 2)
        self.assert_closed_after_deadline(seconds)

    def test_authenticated_body_sent_slowly_is_cut_at_the_deadline(self):
        connection = self.open_connection(
            b"POST /runs HTTP/1.1\r\nHost: runner\r\n" + f"{CALL_SECRET_HEADER}: {TEST_CALL_SECRET}\r\n".encode()
            + b"Content-Type: application/json\r\nContent-Length: 400\r\n\r\n{")
        seconds = self.seconds_until_closed_while_trickling(connection, b" ", DEADLINE_SECONDS + CLOSE_GRACE_SECONDS + 2)
        self.assert_closed_after_deadline(seconds)
        self.assertEqual(self.started_count(), 0, "다 받지 못한 요청이 claude 를 띄웠다")
        self.assertEqual(self.usage()["recent"], [], "다 받지 못한 요청이 장부에 남았다")

    def test_connection_over_the_limit_is_closed_at_once(self):
        for _ in range(MAX_CONNECTIONS):
            self.open_connection(b"GET /health HTTP/1.1\r\n")
        time.sleep(0.3)      # 서버가 넷을 모두 받아들일 틈
        extra = self.open_connection(b"GET /health HTTP/1.1\r\nHost: runner\r\n\r\n")
        extra.settimeout(1.0)
        started = time.monotonic()
        try:
            data = extra.recv(65536)
        except socket.timeout:
            self.fail("상한을 넘은 연결을 바로 닫지 않았다(1초 안에 닫히지 않음)")
        except OSError:
            data = b""
        self.assertFalse(data.startswith(b"HTTP/1.0 200") or data.startswith(b"HTTP/1.1 200"),
                         "상한을 넘은 연결에 헬스가 답했다(상한이 없다)")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_health_answers_while_slow_connections_are_held(self):
        for _ in range(MAX_CONNECTIONS - 1):
            self.open_connection(b"GET /health HTTP/1.1\r\n")
        time.sleep(0.3)
        started = time.monotonic()
        status, payload = self.health()
        self.assertEqual(status, 200, payload)
        self.assertLess(time.monotonic() - started, 1.0, "느린 연결들이 있는 동안 헬스가 늦었다")

    def test_slots_come_back_after_slow_connections_are_cut(self):
        for _ in range(MAX_CONNECTIONS):
            self.open_connection(b"GET /health HTTP/1.1\r\n")
        # 시간이 아니라 사건을 — 서버가 느린 연결들을 모두 닫은 뒤에 헬스를 본다
        self.wait_until(lambda: all(closed_by_peer(connection) for connection in self.connections),
                        DEADLINE_SECONDS + CLOSE_GRACE_SECONDS + 5, "기한이 지나도 서버가 느린 연결들을 닫지 않았다")
        status, payload = self.health()
        self.assertEqual(status, 200, f"기한이 지난 느린 연결들이 자리를 놓지 않았다: {payload}")

    def test_thread_count_returns_after_slow_connections_are_cut(self):
        time.sleep(0.2)      # 준비 단계의 요청을 처리한 스레드가 끝날 틈 — 기준을 부풀리지 않게
        baseline = threading.active_count()
        for _ in range(MAX_CONNECTIONS - 1):
            self.open_connection(b"GET /health HTTP/1.1\r\n")
        time.sleep(0.3)
        # 클라이언트는 소켓을 닫지 않고 쥐고 있다 — 스레드를 놓는 것은 서버의 기한이어야 한다
        self.wait_until(lambda: threading.active_count() <= baseline, DEADLINE_SECONDS + CLOSE_GRACE_SECONDS + 1,
                        f"느린 연결들의 기한이 지나도 스레드 수가 돌아오지 않았다(처음 {baseline} → 지금 "
                        f"{threading.active_count()})")
        for connection in self.connections:
            self.assertTrue(closed_by_peer(connection), "기한이 지났는데 서버가 연결을 닫지 않았다")


def assert_closed_at_once(test_case, connection, message):
    """보낸 요청에 답하지 않고 1초 안에 닫혔는가."""
    connection.settimeout(1.0)
    started = time.monotonic()
    try:
        data = connection.recv(65536)
    except socket.timeout:
        test_case.fail(f"{message}: 1초 안에 닫히지 않았다")
    except OSError:
        data = b""
    test_case.assertFalse(data.startswith(b"HTTP/1.0 200") or data.startswith(b"HTTP/1.1 200"), f"{message}: 헬스가 답했다")
    test_case.assertLess(time.monotonic() - started, 1.0)


PER_CLIENT_LIMIT = 3
TOTAL_LIMIT = 6


class PerClientConnectionLimitTest(RunnerTestCase):
    """출발지 주소마다 상한 — 인증 없는 클라이언트 하나가 연결을 다 채워 헬스와 호출을 막지 못한다."""

    open_connection = SlowConnectionTest.open_connection
    close_connections = SlowConnectionTest.close_connections

    def setUp(self):
        super().setUp()
        self.restart_server(request_deadline_seconds=DEADLINE_SECONDS, max_connections=TOTAL_LIMIT,
                            max_connections_per_client=PER_CLIENT_LIMIT)
        self.connections = []
        self.addCleanup(self.close_connections)

    def fill(self, source, count):
        for _ in range(count):
            self.open_connection(b"GET /health HTTP/1.1\r\n", source=source)
        time.sleep(0.3)      # 서버가 모두 받아들일 틈

    def health_from(self, source):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3, source_address=(source, 0))
        try:
            connection.request("GET", "/health")
            return connection.getresponse().status
        except OSError:
            return None
        finally:
            connection.close()

    def test_connection_over_the_share_of_one_address_is_closed_at_once(self):
        self.fill("127.0.0.1", PER_CLIENT_LIMIT)
        extra = self.open_connection(b"GET /health HTTP/1.1\r\nHost: runner\r\n\r\n", source="127.0.0.1")
        assert_closed_at_once(self, extra, "같은 주소의 몫을 넘은 연결")

    def test_other_address_is_served_while_one_address_is_full(self):
        # 한 주소가 전체 상한만큼 열려 해도 자기 몫까지만 받는다 — 나머지는 다른 주소의 몫이다
        self.fill("127.0.0.1", TOTAL_LIMIT)
        started = time.monotonic()
        self.assertEqual(self.health_from("127.0.0.2"), 200, "한 주소가 몫을 다 쓰자 다른 주소의 헬스가 막혔다")
        self.assertLess(time.monotonic() - started, 1.0)
        body = json.dumps({"purpose": "chat", "prompt": "hello"}).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10, source_address=("127.0.0.2", 0))
        try:
            connection.request("POST", "/runs", body, {CALL_SECRET_HEADER: TEST_CALL_SECRET,
                                                      "Content-Type": "application/json"})
            response = connection.getresponse()
            status, payload = response.status, response.read()
        finally:
            connection.close()
        self.assertEqual(status, 200, f"한 주소가 몫을 다 쓰자 다른 주소의 호출이 막혔다: {payload[:200]!r}")

    def test_total_limit_still_holds_across_addresses(self):
        self.fill("127.0.0.1", PER_CLIENT_LIMIT)
        self.fill("127.0.0.2", PER_CLIENT_LIMIT)
        extra = self.open_connection(b"GET /health HTTP/1.1\r\nHost: runner\r\n\r\n", source="127.0.0.3")
        assert_closed_at_once(self, extra, "전체 상한을 넘은 연결")

    def test_share_comes_back_after_many_disconnecting_clients(self):
        # 끊는 클라이언트 100번 — 바로 끊기 · 머리글 반쯤 보내고 끊기 · 요청을 다 보내고 응답 전에 끊기
        for index in range(100):
            connection = socket.create_connection(("127.0.0.1", self.port), timeout=5, source_address=("127.0.0.1", 0))
            if index % 3 == 1:
                connection.sendall(b"GET /health HTTP/1.1\r\n")
            elif index % 3 == 2:
                connection.sendall(b"GET /health HTTP/1.1\r\nHost: runner\r\n\r\n")
            connection.close()
        # 같은 주소가 몫의 하나만 남기고 채운 뒤에도 그 주소의 헬스가 답해야 한다 — 셈이 새면 막힌다
        self.wait_until(lambda: self.health_from("127.0.0.1") == 200, 3,
                        "끊긴 연결들 뒤 같은 주소의 헬스가 답하지 않는다(주소별 셈이 샜다)")
        self.fill("127.0.0.1", PER_CLIENT_LIMIT - 1)
        self.assertEqual(self.health_from("127.0.0.1"), 200, "끊긴 연결 100번 뒤 같은 주소의 몫이 돌아오지 않았다")
