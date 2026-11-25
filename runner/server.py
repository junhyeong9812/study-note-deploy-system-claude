"""HTTP 입구 — POST /runs · GET /usage · GET/PUT /limits · GET /health.

뼈대: 테스트가 서버를 띄울 수 있게 모든 요청에 501 을 답한다. 구현에서 채운다.
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class NotImplementedHandler(BaseHTTPRequestHandler):
    def respond_not_implemented(self):
        data = json.dumps({"success": False, "error": {"code": "not_implemented"}}).encode()
        self.send_response(501)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = respond_not_implemented

    def log_message(self, *arguments):
        pass


def create_server(address, config, clock=None):
    return ThreadingHTTPServer(address, NotImplementedHandler)
