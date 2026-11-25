"""python -m runner — 환경 변수로 설정을 만들고 CLAUDE_RUNNER_HOST:CLAUDE_RUNNER_PORT(기본 0.0.0.0:15200)에 띄운다."""
import ctypes
import os

from runner.config import RunnerConfig
from runner.server import SERVER_NAME, create_server

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 15200
PR_SET_DUMPABLE = 4


def make_undumpable():
    """이 프로세스를 덤프 불가로 둔다 — 같은 사용자로 도는 claude 가 /proc/<이 프로세스>/environ 에서
    비밀값과 토큰을 읽지 못하게. claude 는 exec 하면서 덤프 가능으로 돌아가 자기 환경은 그대로 읽는다.
    걸었으면 True, 걸지 못했으면(리눅스가 아님 · 호출 실패) False."""
    try:
        return ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def main():
    # 서버를 만들기 전에 — 되도록 일찍 건다. 테스트가 프로세스 안에서 쓰는 create_server 에는 두지 않는다.
    if not make_undumpable():
        print(f"-:{SERVER_NAME}:startup dumpable=unchanged", flush=True)
    host = os.environ.get("CLAUDE_RUNNER_HOST") or DEFAULT_HOST
    port = int(os.environ.get("CLAUDE_RUNNER_PORT") or DEFAULT_PORT)
    server = create_server((host, port), RunnerConfig.from_environment(os.environ))
    # 포트 0 이면 운영 체제가 고른 빈 포트 — 실제로 연 포트를 적는다
    print(f"-:{SERVER_NAME}:startup listening port={server.server_address[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
