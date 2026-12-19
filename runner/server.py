"""HTTP 입구 — POST /runs · GET /usage · GET/PUT /limits · GET /health.

봉투는 이웃 서비스와 같다: 성공 {"success": true, "data": …}, 실패 {"success": false, "error": {"code": …}}.
헬스만 봉투 없이 답한다(docker healthcheck · 배포의 헬스 판정).
"""
import atexit
import collections
import glob
import hmac
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from runner.claude_process import API_KEY_ENVIRONMENT_NAME, TOKEN_ENVIRONMENT_NAME, ClaudeResult, run_claude
from runner.usage_ledger import LedgerUnavailable, LimitsUnavailable, UsageLedger

SERVER_NAME = os.environ.get("SERVER_NAME") or "claude-runner"
CALL_SECRET_HEADER = "X-Claude-Runner-Secret"
SETTINGS_SECRET_HEADER = "X-Claude-Runner-Settings-Secret"
# 6만 자의 한글 프롬프트를 \u 꼴로 실은 본문(약 360KB)이 들어가는 크기
MAX_BODY_BYTES = 524_288
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
RUN_FIELDS = {"purpose", "prompt", "request_id"}
LIMITS_FIELDS = {"enabled", "total", "purposes", "changed_by"}
LIMIT_PAIR_KEYS = {"per_day", "per_hour"}
MAX_LIMIT = 1000
MAX_CHANGED_BY_CHARACTERS = 200
FAILURE_STATUS = {"claude_failed": 502, "bad_output": 502, "invalid_answer": 502, "timeout": 504, "internal": 500,
                  "token_missing": 503}
# 이어지는 실패로 세는 결과 — 토큰의 만료 · 인증 실패가 드러나는 꼴. timeout · invalid_answer · internal 은 수를 그대로 둔다
COUNTED_FAILURE_CODES = {"claude_failed", "bad_output"}
FAILING_THRESHOLD = 3
# API 의 길이 크레딧 · 키의 문제로 넘긴 뒤 첫 시도를 건너뛰는 시간 — 메모리에만(다시 뜨면 API 부터)
API_COOLDOWN_SECONDS = 600


class Rejection(Exception):
    def __init__(self, status, code, **details):
        super().__init__(code)
        self.status = status
        self.error = {"code": code, **details}


class ConnectionCut(Exception):
    """요청을 다 받기 전에 기한이 지나 연결을 닫았다 — 응답을 쓰지 않는다."""


def failure(code, **details):
    return {"success": False, "error": {"code": code, **details}}


def read_redis_url(raw_url):
    """LOG_REDIS_URL 을 읽는다 — (주소, 문제의 종류).
    redis://host 또는 redis://host:port 만 쓴다(포트가 없으면 6379) → ((host, port), None). 비었으면 (None, None).
    그 밖의 꼴(스킴 · 인증 · DB 번호 · 호스트 · 포트)은 보내지 않는다 → (None, 종류) — 종류는 닫힌 낱말이고 주소의 글자는 싣지 않는다."""
    if not raw_url:
        return None, None
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return None, "unreadable"
    if parts.scheme != "redis":
        return None, "scheme"
    if parts.username is not None or parts.password is not None:
        return None, "credentials"
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None, "database"
    if not parts.hostname:
        return None, "host"
    try:
        port = parts.port
    except ValueError:
        return None, "port"
    if port == 0:
        return None, "port"
    return (parts.hostname, 6379 if port is None else port), None


def resp_array(*parts):
    encoded = [part.encode("utf-8") for part in parts]
    return b"*%d\r\n" % len(encoded) + b"".join(b"$%d\r\n%s\r\n" % (len(part), part) for part in encoded)


class LogStream:
    """로그 줄을 Redis Stream 에 넣는다(XADD) — 외부 클라이언트 없이 RESP 를 직접 쓴다.
    로그를 남기는 스레드는 줄을 대기열에 넣고 곧 돌아온다(enqueue) — 보내기는 이 스트림의 일꾼 스레드 하나가 한다.
    그래서 Redis 가 없거나 느리거나 이름 풀이가 늦어도 요청을 처리하는 스레드 · run 자리는 기다리지 않는다.
    대기열이 차면 그 줄은 스트림에 보내지 않는다(표준 출력에는 남는다).
    보내기의 실패는 무해: 연결 · 쓰기 · 응답 읽기마다 짧은 시간 제한, 실패하면 한동안 쉬고(그동안 온 줄은 버린다), 오류는 모두 삼킨다."""

    timeout_seconds = 0.3
    pause_seconds = 30
    queue_size = 1000
    # 프로세스가 끝날 때 대기열을 비우며 기다리는 최대 초 — 시작에 실패해 곧 끝나는 길의 줄도 스트림에 닿게
    exit_flush_seconds = 1.0

    def __init__(self, address, stream, address_problem=None):
        self.address = address      # (host, port) — None 이면 보내지 않는다(일꾼 · 대기열도 없다)
        self.stream = stream
        # LOG_REDIS_URL 이 있는데 쓸 수 없는 꼴이면 그 종류(read_redis_url) — 뜰 때 한 줄로 알린다
        self.address_problem = address_problem
        self.paused_until = 0.0     # time.monotonic() 기준 — 일꾼 스레드만 읽고 쓴다
        self.condition = threading.Condition()
        self.pending = collections.deque()
        self.sending = False
        if address is not None:
            threading.Thread(target=self.send_pending, name="log-stream", daemon=True).start()
            atexit.register(self.flush, self.exit_flush_seconds)

    @classmethod
    def from_environment(cls, environment):
        address, address_problem = read_redis_url(environment.get("LOG_REDIS_URL", ""))
        return cls(address, environment.get("LOG_STREAM") or "logs", address_problem)

    def enqueue(self, level, line):
        if self.address is None:
            return
        with self.condition:
            if len(self.pending) >= self.queue_size:
                return
            self.pending.append((level, line))
            self.condition.notify_all()

    def flush(self, seconds):
        """대기열이 비고 보내는 중인 줄이 끝날 때까지 기다린다 — 길어야 seconds 초. 다 비웠으면 True."""
        with self.condition:
            return self.condition.wait_for(lambda: not self.pending and not self.sending, seconds)

    def send_pending(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending)
                level, line = self.pending.popleft()
                self.sending = True
            try:
                self.send(level, line)
            except Exception:
                pass                # send 는 오류를 삼킨다 — 그래도 일꾼이 죽어 그 뒤의 줄이 조용히 멈추지 않게 한 번 더
            finally:
                with self.condition:
                    self.sending = False
                    self.condition.notify_all()

    def send(self, level, line):
        """한 줄을 곧바로 보낸다 — 일꾼 스레드에서 부른다. 쉬는 중이면 버린다."""
        if self.address is None or time.monotonic() < self.paused_until:
            return
        try:
            with socket.create_connection(self.address, timeout=self.timeout_seconds) as connection:
                connection.sendall(resp_array("XADD", self.stream, "MAXLEN", "~", "10000", "*",
                                              "level", level, "line", line))
                reply = connection.recv(128)
            # XADD 의 정상 응답(스트림 ID 의 bulk string)만 성공 — 끊김 · 오류 응답 · Redis 가 아닌 답은 실패로 센다
            if not reply.startswith(b"$"):
                raise OSError("log stream rejected")
        except Exception:
            # 닿지 않음 · 느림 · 끊김 · 응답 없음 · 정상이 아닌 응답 — 쉬었다가 다시 해 본다
            self.paused_until = time.monotonic() + self.pause_seconds


log_stream = LogStream.from_environment(os.environ)


def log_line(request_id, message, level="info"):
    """로그 한 줄 — 표준 출력에 `요청ID:SERVER_NAME:내용` 그대로, 같은 줄을 로그 스트림의 대기열에도. level: info · warning · error."""
    line = f"{request_id}:{SERVER_NAME}:{message}"
    print(line, flush=True)
    log_stream.enqueue(level, line)


def log_run(request_id, purpose_name, result, duration_ms=None, usage=None, note=None, error_code=None,
            path=None, fallback=None):
    # 프롬프트 · 답 · 오류 글은 적지 않는다 — 요청 ID · 용도 · 결과 · 실패의 코드(고정 낱말) · 걸린 시간 · 사용량의 수 ·
    # 결과를 낸 길과 넘긴 까닭(둘 다 닫힌 낱말)만
    fields = [f"purpose={purpose_name}", f"result={result}"]
    if error_code is not None:
        fields.append(f"error={error_code}")
    if duration_ms is not None:
        fields.append(f"duration_ms={duration_ms}")
    if usage is not None:
        fields += [f"{key}={'null' if value is None else value}" for key, value in usage.items()]
    if path is not None:
        fields.append(f"path={path}")
    if fallback is not None:
        fields.append(f"fallback={fallback}")
    if note:
        fields.append(note)
    log_line(request_id, f"run {' '.join(fields)}", "info" if result == "succeeded" else "warning")


def log_internal_error(request_id, path, error):
    # 예외의 글에는 환경 · 경로가 섞일 수 있다 — 종류의 이름만
    log_line(request_id, f"internal_error path={path} type={type(error).__name__}", "error")


def resolve_claude_path(claude_path):
    """뜰 때 한 번 절대 경로로 — 이름은 PATH 에서, 상대 경로는 뜬 자리 기준. 헬스와 호출이 이 한 값을 쓴다.

    지금 실행할 수 없어도 경로로 준 것이면 그 절대 경로를 지켜본다(나중에 실행할 수 있게 되면 쓴다). 찾지 못한 이름은 None.
    """
    found = shutil.which(claude_path)
    if found is not None:
        return os.path.abspath(found)
    return os.path.abspath(claude_path) if os.path.dirname(claude_path) else None


def claude_available(claude_path):
    # 실행 파일이 있고 실행할 수 있는가 — 띄우지 않고 본다
    return claude_path is not None and shutil.which(claude_path) is not None


def limit_pair(value):
    if not isinstance(value, dict) or set(value) != LIMIT_PAIR_KEYS:
        raise Rejection(422, "invalid_limits")
    for number in value.values():
        # bool 은 int 의 하위형이라 type 으로 가른다
        if type(number) is not int or not 0 <= number <= MAX_LIMIT:
            raise Rejection(422, "invalid_limits")
    return {"per_day": value["per_day"], "per_hour": value["per_hour"]}


def read_limits_document(document, purpose_names):
    unknown = sorted(set(document) - LIMITS_FIELDS)
    if unknown:
        raise Rejection(422, "unknown_field", detail=unknown[0])
    enabled = document.get("enabled")
    if not isinstance(enabled, bool):
        raise Rejection(422, "invalid_limits")
    total = limit_pair(document.get("total"))
    purposes_document = document.get("purposes")
    if not isinstance(purposes_document, dict) or set(purposes_document) != set(purpose_names):
        raise Rejection(422, "invalid_limits")
    purposes = {name: limit_pair(purposes_document[name]) for name in purpose_names}
    changed_by = document.get("changed_by")
    if not isinstance(changed_by, str):
        raise Rejection(422, "invalid_changed_by")
    changed_by = changed_by.strip()
    if not changed_by or len(changed_by) > MAX_CHANGED_BY_CHARACTERS or not changed_by.isprintable():
        raise Rejection(422, "invalid_changed_by")
    return enabled, total, purposes, changed_by


class RunnerHandler(BaseHTTPRequestHandler):
    timeout = 30   # 읽기 · 쓰기 한 번의 상한 — 응답을 읽지 않는 클라이언트가 스레드를 붙잡지 않게

    def setup(self):
        super().setup()
        self.request_id = "-"
        # 요청 하나(머리글 + 본문)를 받는 전체 기한 — 조금씩 계속 보내는 연결도 기한이 지나면 닫는다
        self.reading_lock = threading.Lock()
        self.reading_state = "reading"      # reading → received(다 받음) | cut(기한이 먼저 닫음)
        self.reading_timer = threading.Timer(self.server.config.request_deadline_seconds, self.cut_slow_connection)
        self.reading_timer.daemon = True
        self.reading_timer.start()

    def finish(self):
        self.reading_timer.cancel()
        super().finish()

    def cut_slow_connection(self):
        with self.reading_lock:
            if self.reading_state != "reading":
                return
            self.reading_state = "cut"
        try:
            # 읽고 있는 스레드를 깨운다 — 소켓을 닫는 것은 그 스레드의 몫으로 둔다
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def finish_reading(self):
        """요청을 다 받았다 — 기한을 거둔다. 기한이 먼저 연결을 닫았으면 ConnectionCut."""
        with self.reading_lock:
            self.reading_timer.cancel()
            if self.reading_state == "cut":
                raise ConnectionCut()
            self.reading_state = "received"

    def handle_request(self):
        route = ROUTES.get((self.command, self.path))
        try:
            try:
                if route is None:
                    raise Rejection(404, "not_found")
                status, document = route(self)
            except Rejection as rejection:
                status, document = rejection.status, {"success": False, "error": rejection.error}
            except ConnectionCut:
                raise
            except Exception as error:
                # 예외 글에는 환경 · 경로가 섞일 수 있다 — 응답은 고정된 코드, 로그는 종류의 이름만
                log_internal_error(self.request_id, self.path, error)
                status, document = 500, failure("internal")
            self.finish_reading()
        except ConnectionCut:
            self.close_connection = True
            return
        self.send_json(status, document)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = handle_request

    def send_json(self, status, document):
        try:
            data = json.dumps(document, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as error:
            # 마지막 방어선 — 직렬화하지 못하는 문서(UnicodeEncodeError 는 ValueError)여도 연결을 끊지 않고 답한다
            log_internal_error(self.request_id, self.path, error)
            status, data = 500, json.dumps(failure("internal")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            # 응답을 받기 전에 클라이언트가 끊었다 — traceback 대신 한 줄
            self.close_connection = True
            log_line(self.request_id, "client_disconnected")

    def log_message(self, *arguments):
        pass

    # --- 공통 검사 ---
    def require_secret(self, header_name, expected):
        provided = self.headers.get(header_name, "")
        # 길이가 달라도 상수 시간 비교를 거친다 — 바이트로(ASCII 밖 글자도 500 이 아니라 401)
        if not expected or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            raise Rejection(401, "unauthorized")

    def require_settings_secret(self):
        config = self.server.config
        # 호출용과 같은 값이면 설정 경로를 닫는다 — 호출하는 쪽이 상한을 바꾸지 못하게
        expected = "" if config.settings_secret == config.call_secret else config.settings_secret
        self.require_secret(SETTINGS_SECRET_HEADER, expected)

    def read_json_object(self):
        if self.headers.get("Transfer-Encoding"):
            raise Rejection(411, "length_required")
        length_text = self.headers.get("Content-Length")
        if length_text is None:
            raise Rejection(411, "length_required")
        if not (length_text.isascii() and length_text.isdigit()):
            raise Rejection(400, "bad_length")
        length = int(length_text)
        if not 1 <= length <= MAX_BODY_BYTES:
            raise Rejection(413, "bad_length")
        body = self.rfile.read(length)
        self.finish_reading()
        try:
            document = json.loads(body)
        except (ValueError, RecursionError):     # 아주 깊게 겹친 본문은 RecursionError
            raise Rejection(422, "invalid_body") from None
        if not isinstance(document, dict):
            raise Rejection(422, "invalid_body")
        return document

    # --- POST /runs ---
    def post_runs(self):
        config = self.server.config
        self.require_secret(CALL_SECRET_HEADER, config.call_secret)
        document = self.read_json_object()
        unknown = sorted(set(document) - RUN_FIELDS)
        if unknown:
            raise Rejection(422, "unknown_field", detail=unknown[0])
        purpose_name = document.get("purpose")
        purpose = config.purposes.get(purpose_name) if isinstance(purpose_name, str) else None
        if purpose is None:
            raise Rejection(422, "unknown_purpose")
        prompt = document.get("prompt")
        if not isinstance(prompt, str):
            raise Rejection(422, "invalid_body")
        if not prompt.strip():
            raise Rejection(422, "empty_prompt")
        # 자르지 않고 거절한다 — 조용한 절단 금지
        if len(prompt) > purpose.max_prompt_characters:
            raise Rejection(422, "prompt_too_long")
        try:
            prompt.encode("utf-8")
        except UnicodeEncodeError:
            raise Rejection(422, "unencodable_prompt") from None
        if "request_id" in document:
            request_id = document["request_id"]
            if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(request_id):
                raise Rejection(422, "invalid_request_id")
        else:
            request_id = uuid.uuid4().hex
        self.request_id = request_id
        # 키가 있고 식히는 중이 아니면 API 의 길부터 — 그때는 구독 토큰이 없어도 부른다(넘길 때 token_missing)
        api_first = bool(config.api_key) and self.server.api_cooling_seconds() == 0
        if not config.oauth_token and not api_first:
            log_run(request_id, purpose.name, "token_missing")
            raise Rejection(503, "token_missing")
        if not claude_available(self.server.claude_path):
            log_run(request_id, purpose.name, "claude_unavailable")
            raise Rejection(503, "claude_unavailable")
        # 기다리지 않는다 — 채팅은 사람이 기다리는 화면이다
        if not self.server.run_lock.acquire(blocking=False):
            log_run(request_id, purpose.name, "busy")
            raise Rejection(429, "busy")
        # 자리는 응답을 쓰기 전에 놓는다 — 바로 이은 요청이 busy 를 받지 않게
        try:
            return self.run_admitted(purpose, prompt, request_id, api_first)
        finally:
            self.server.run_lock.release()

    def run_admitted(self, purpose, prompt, request_id, api_first):
        config, ledger = self.server.config, self.server.ledger
        try:
            call_id, rejection = ledger.admit_call(purpose.name, request_id, self.server.clock())
        except LimitsUnavailable:
            log_run(request_id, purpose.name, "limits_unavailable")
            raise Rejection(503, "limits_unavailable") from None
        except LedgerUnavailable:
            log_run(request_id, purpose.name, "ledger_unavailable")
            raise Rejection(503, "ledger_unavailable") from None
        if rejection is not None:
            log_run(request_id, purpose.name, rejection["code"])
            raise Rejection(429, **rejection)
        started = time.monotonic()
        # 시간 상한은 호출 전체에 — 넘긴 둘째 자식은 첫 자식이 쓰고 남은 시간만 받는다
        deadline = started + purpose.timeout_seconds
        path, fallback, subscription_turn = "api", None, not api_first
        try:
            if api_first:
                result = run_claude(self.server.claude_path, purpose, prompt, API_KEY_ENVIRONMENT_NAME,
                                    config.api_key, deadline, config.analysis_schema_argument)
                fallback = result.fallback
                if fallback is not None:
                    # 구독의 길이 어떻게 끝나든 식힌다 — 다음 질문이 실패할 시도를 되풀이하지 않게
                    self.server.start_api_cooling()
                    if not config.oauth_token:
                        result = ClaudeResult(result="failed", error_code="token_missing")
                    elif deadline - time.monotonic() <= 0:
                        result = ClaudeResult(result="timed_out", error_code="timeout")
                    else:
                        subscription_turn = True
            if subscription_turn:
                path = "subscription"
                result = run_claude(self.server.claude_path, purpose, prompt, TOKEN_ENVIRONMENT_NAME,
                                    config.oauth_token, deadline, config.analysis_schema_argument)
        except Exception as error:
            # 띄우다 실패한 것(사전 검사 뒤)도 여기 — 부른 쪽이 닫힌 쪽이라 failed 로 센다
            log_internal_error(request_id, self.path, error)
            result = ClaudeResult(result="failed", error_code="internal")
        duration_ms = int((time.monotonic() - started) * 1000)
        note = None
        try:
            ledger.finish_call(call_id, result.result, duration_ms, result.usage, path)
        except LedgerUnavailable:
            # 이미 부른 뒤다 — 답은 그대로 주고, 장부에 "running" 으로 남은 줄을 로그로 드러낸다
            note = "ledger=unfinished"
        # 키가 없으면 길의 칸을 적지 않는다(앞 판의 줄 그대로)
        log_run(request_id, purpose.name, result.result, duration_ms, result.usage, note, result.error_code,
                path if config.api_key else None, fallback)
        # 응답을 쓰기 전에 센다 — 호출하는 쪽이 떠나도 claude 가 끝난 결과대로
        self.server.record_claude_outcome(request_id, result.error_code)
        if result.error_code is not None:
            return FAILURE_STATUS[result.error_code], failure(result.error_code)
        if purpose.answer_schema is not None:
            # 검증된 칸만 — 봉투의 다른 칸(session_id · 비용 · result 의 글)은 싣지 않는다
            return 200, {"success": True, "data": {
                "answer": result.answer, "purpose": purpose.name, "request_id": request_id,
                "duration_ms": duration_ms, "usage": result.usage}}
        return 200, {"success": True, "data": {
            "text": result.text, "purpose": purpose.name, "request_id": request_id,
            "duration_ms": duration_ms, "usage": result.usage, "truncated": result.truncated}}

    # --- 설정 ---
    def get_usage(self):
        self.require_settings_secret()
        try:
            data = self.server.ledger.usage_view(self.server.clock())
        except LedgerUnavailable:
            raise Rejection(503, "ledger_unavailable") from None
        # 키가 없으면 길마다의 수를 내지 않는다(앞 판의 칸 그대로 — 헬스 · 로그와 같게)
        if not self.server.config.api_key:
            data.pop("paths", None)
        return 200, {"success": True, "data": data}

    def get_limits(self):
        self.require_settings_secret()
        try:
            return 200, {"success": True, "data": self.server.ledger.limits_view()}
        except LimitsUnavailable:
            raise Rejection(503, "limits_unavailable") from None

    def put_limits(self):
        self.require_settings_secret()
        enabled, total, purposes, changed_by = read_limits_document(
            self.read_json_object(), list(self.server.config.purposes))
        try:
            view = self.server.ledger.replace_limits(enabled, total, purposes, changed_by, self.server.clock())
        except LimitsUnavailable:
            raise Rejection(503, "limits_unavailable") from None
        return 200, {"success": True, "data": view}

    # --- GET /health ---
    def get_health(self):
        ledger, config = self.server.ledger, self.server.config
        try:
            enabled, ledger_readable = ledger.read_enabled(), True
        except LedgerUnavailable:
            enabled, ledger_readable = None, False
        ledger_writable = ledger_readable and ledger.can_write()
        available = claude_available(self.server.claude_path)
        # 토큰은 있다/없다만 — 길이 · 앞 글자도 내지 않는다
        token_configured = bool(config.oauth_token)
        # 잠금 아래에서 한 번만 읽는다 — 상태와 칸이 같은 수에서 나오게
        with self.server.failures_lock:
            consecutive_failures = self.server.consecutive_failures
        if not (ledger_readable and ledger_writable):
            status = "ledger_unavailable"
        elif not available:
            status = "claude_unavailable"
        elif not token_configured:
            status = "token_missing"
        elif consecutive_failures >= FAILING_THRESHOLD:
            status = "claude_failing"
        else:
            status = "ok"
        document = {
            "status": status, "ledger_readable": ledger_readable, "ledger_writable": ledger_writable,
            "claude_available": available, "token_configured": token_configured,
            "running": self.server.run_lock.locked(), "enabled": enabled,
            "consecutive_failures": consecutive_failures}
        # 키가 없으면 칸이 없다(= 키 없음). 키 자체는 있다/없다 말고는 내지 않는다
        if config.api_key:
            cooling_seconds = self.server.api_cooling_seconds()
            document["api_path"] = "cooling" if cooling_seconds else "active"
            document["api_cooling_seconds"] = cooling_seconds
        return (200 if status == "ok" else 503), document


ROUTES = {
    ("POST", "/runs"): RunnerHandler.post_runs,
    ("GET", "/usage"): RunnerHandler.get_usage,
    ("GET", "/limits"): RunnerHandler.get_limits,
    ("PUT", "/limits"): RunnerHandler.put_limits,
    ("GET", "/health"): RunnerHandler.get_health,
}


def utc_now():
    return datetime.now(timezone.utc)


class RunnerServer(ThreadingHTTPServer):
    """연결마다 스레드 하나 — 동시에 처리하는 연결 수에 전체 상한과 출발지 주소마다의 상한을 둔다
    (넘는 연결은 읽지도 답하지도 않고 닫는다). 인증 없는 클라이언트 하나가 다 채워 헬스와 호출을 막지 못하게."""

    def take_connection_share(self, client_host):
        with self.connection_lock:
            if (self.open_connections >= self.config.max_connections
                    or self.connections_by_client.get(client_host, 0) >= self.config.max_connections_per_client):
                return False
            self.open_connections += 1
            self.connections_by_client[client_host] = self.connections_by_client.get(client_host, 0) + 1
            return True

    def return_connection_share(self, client_host):
        with self.connection_lock:
            self.open_connections -= 1
            remaining = self.connections_by_client[client_host] - 1
            if remaining:
                self.connections_by_client[client_host] = remaining
            else:
                del self.connections_by_client[client_host]

    def process_request(self, request, client_address):
        if not self.take_connection_share(client_address[0]):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.return_connection_share(client_address[0])     # 스레드를 띄우지 못했다
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.return_connection_share(client_address[0])

    def record_claude_outcome(self, request_id, error_code):
        """claude 가 끝난 결과로 이어지는 실패의 수를 고친다 — 상태가 바뀔 때만 로그 한 줄."""
        if error_code in COUNTED_FAILURE_CODES:
            with self.failures_lock:
                self.consecutive_failures += 1
                reached = self.consecutive_failures == FAILING_THRESHOLD
            if reached:
                log_line(request_id, f"health claude_failing consecutive_failures={FAILING_THRESHOLD}", "warning")
        elif error_code is None:
            with self.failures_lock:
                previous, self.consecutive_failures = self.consecutive_failures, 0
            if previous >= FAILING_THRESHOLD:
                log_line(request_id, f"health recovered after={previous}")

    def start_api_cooling(self):
        with self.api_path_lock:
            self.api_cooling_started = self.clock()

    def api_cooling_seconds(self):
        """식히는 중이면 남은 초(올림 — 1 이상), 아니면 0."""
        with self.api_path_lock:
            started = self.api_cooling_started
        if started is None:
            return 0
        remaining = API_COOLDOWN_SECONDS - (self.clock() - started).total_seconds()
        # 단순화: 시계가 뒤로 가면 남은 초가 600 을 넘을 수 있다, 시계를 단조 시계로 바꿀 때 막는다
        return math.ceil(remaining) if remaining > 0 else 0

    def handle_error(self, request, client_address):
        # 기본은 표준 오류에 traceback 을 쓴다 — 예외 글에 경로 · 환경이 섞일 수 있어 종류만 한 줄로 남긴다
        error = sys.exc_info()[1]
        if isinstance(error, OSError):
            log_line("-", "client_disconnected")
        else:
            log_line("-", f"handler_error type={type(error).__name__}", "error")


def remove_leftover_directories():
    # 앞서 죽은 서버의 호출이 남긴 작업 폴더 — 임시 폴더 뿌리 바로 아래의 claude-runner-* 만 본다
    for path in glob.glob(os.path.join(tempfile.gettempdir(), "claude-runner-*")):
        shutil.rmtree(path, ignore_errors=True)


def create_server(address, config, clock=None):
    ledger = UsageLedger(config.ledger_path, config.purposes)
    try:
        ledger.prepare()
    except sqlite3.Error:
        # 뜨기는 뜬다 — 죽어서 재시작을 되풀이하는 대신, 헬스가 503 이고 모든 호출을 503 으로 닫는다
        log_line("-", "startup ledger=unavailable", "error")
    remove_leftover_directories()
    server = RunnerServer(address, RunnerHandler)
    server.connection_lock = threading.Lock()
    server.open_connections = 0
    server.connections_by_client = {}
    server.config = config
    server.claude_path = resolve_claude_path(config.claude_path)
    server.ledger = ledger
    server.clock = clock or utc_now
    server.run_lock = threading.Lock()
    # 이어지는 실패의 수 — 메모리에만(다시 뜨면 0)
    server.failures_lock = threading.Lock()
    server.consecutive_failures = 0
    # API 의 길을 식히기 시작한 시각(서버의 시계) — 메모리에만
    server.api_path_lock = threading.Lock()
    server.api_cooling_started = None
    return server
