"""HTTP 입구 — POST /runs · GET /usage · GET/PUT /limits · GET /health.

봉투는 이웃 서비스와 같다: 성공 {"success": true, "data": …}, 실패 {"success": false, "error": {"code": …}}.
헬스만 봉투 없이 답한다(docker healthcheck · 배포의 헬스 판정).
"""
import hmac
import json
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from runner.claude_process import ClaudeResult, run_claude
from runner.usage_ledger import LedgerUnavailable, LimitsUnavailable, UsageLedger

SERVER_NAME = "claude-runner"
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
FAILURE_STATUS = {"claude_failed": 502, "bad_output": 502, "timeout": 504, "internal": 500}


class Rejection(Exception):
    def __init__(self, status, code, **details):
        super().__init__(code)
        self.status = status
        self.error = {"code": code, **details}


def failure(code, **details):
    return {"success": False, "error": {"code": code, **details}}


def log_run(request_id, purpose_name, result, duration_ms=None, usage=None, note=None):
    # 프롬프트 · 답 · 오류 글은 적지 않는다 — 요청 ID · 용도 · 결과 · 걸린 시간 · 사용량의 수만
    fields = [f"purpose={purpose_name}", f"result={result}"]
    if duration_ms is not None:
        fields.append(f"duration_ms={duration_ms}")
    if usage is not None:
        fields += [f"{key}={'null' if value is None else value}" for key, value in usage.items()]
    if note:
        fields.append(note)
    print(f"{request_id}:{SERVER_NAME}:run {' '.join(fields)}", flush=True)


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
    timeout = 30   # 본문을 덜 보내고 멈춘 연결이 스레드를 붙잡지 않게

    def handle_request(self):
        route = ROUTES.get((self.command, self.path))
        try:
            if route is None:
                raise Rejection(404, "not_found")
            status, document = route(self)
        except Rejection as rejection:
            status, document = rejection.status, {"success": False, "error": rejection.error}
        except Exception:
            # 예외 글에는 환경 · 경로가 섞일 수 있다 — 고정된 코드만 낸다
            status, document = 500, failure("internal")
        self.send_json(status, document)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = handle_request

    def send_json(self, status, document):
        data = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
        try:
            document = json.loads(self.rfile.read(length))
        except ValueError:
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
        if not config.oauth_token:
            log_run(request_id, purpose.name, "token_missing")
            raise Rejection(503, "token_missing")
        # 기다리지 않는다 — 채팅은 사람이 기다리는 화면이다
        if not self.server.run_lock.acquire(blocking=False):
            log_run(request_id, purpose.name, "busy")
            raise Rejection(429, "busy")
        # 자리는 응답을 쓰기 전에 놓는다 — 바로 이은 요청이 busy 를 받지 않게
        try:
            return self.run_admitted(purpose, prompt, request_id)
        finally:
            self.server.run_lock.release()

    def run_admitted(self, purpose, prompt, request_id):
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
        try:
            result = run_claude(config.claude_path, purpose, prompt, config.oauth_token)
        except Exception:
            result = ClaudeResult(result="failed", error_code="internal")
        duration_ms = int((time.monotonic() - started) * 1000)
        note = None
        try:
            ledger.finish_call(call_id, result.result, duration_ms, result.usage)
        except LedgerUnavailable:
            # 이미 부른 뒤다 — 답은 그대로 주고, 장부에 "running" 으로 남은 줄을 로그로 드러낸다
            note = "ledger=unfinished"
        log_run(request_id, purpose.name, result.result, duration_ms, result.usage, note)
        if result.error_code is not None:
            return FAILURE_STATUS[result.error_code], failure(result.error_code)
        return 200, {"success": True, "data": {
            "text": result.text, "purpose": purpose.name, "request_id": request_id,
            "duration_ms": duration_ms, "usage": result.usage, "truncated": result.truncated}}

    # --- 설정 ---
    def get_usage(self):
        self.require_settings_secret()
        try:
            return 200, {"success": True, "data": self.server.ledger.usage_view(self.server.clock())}
        except LedgerUnavailable:
            raise Rejection(503, "ledger_unavailable") from None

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
        try:
            enabled, ledger_readable = self.server.ledger.read_enabled(), True
        except LedgerUnavailable:
            enabled, ledger_readable = None, False
        # 토큰은 있다/없다만 — 길이 · 앞 글자도 내지 않는다
        token_configured = bool(self.server.config.oauth_token)
        if not ledger_readable:
            status = "ledger_unavailable"
        elif not token_configured:
            status = "token_missing"
        else:
            status = "ok"
        return (200 if status == "ok" else 503), {
            "status": status, "ledger_readable": ledger_readable, "token_configured": token_configured,
            "running": self.server.run_lock.locked(), "enabled": enabled}


ROUTES = {
    ("POST", "/runs"): RunnerHandler.post_runs,
    ("GET", "/usage"): RunnerHandler.get_usage,
    ("GET", "/limits"): RunnerHandler.get_limits,
    ("PUT", "/limits"): RunnerHandler.put_limits,
    ("GET", "/health"): RunnerHandler.get_health,
}


def utc_now():
    return datetime.now(timezone.utc)


def create_server(address, config, clock=None):
    ledger = UsageLedger(config.ledger_path, config.purposes)
    try:
        ledger.prepare()
    except sqlite3.Error:
        # 뜨기는 뜬다 — 죽어서 재시작을 되풀이하는 대신, 헬스가 503 이고 모든 호출을 503 으로 닫는다
        print(f"-:{SERVER_NAME}:startup ledger=unavailable", flush=True)
    server = ThreadingHTTPServer(address, RunnerHandler)
    server.config = config
    server.ledger = ledger
    server.clock = clock or utc_now
    server.run_lock = threading.Lock()
    return server
