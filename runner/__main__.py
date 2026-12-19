"""python -m runner — 환경 변수로 설정을 만들고, 일반 사용자로 내려간 뒤 CLAUDE_RUNNER_HOST:CLAUDE_RUNNER_PORT
(기본 0.0.0.0:15200)에 띄운다."""
import ctypes
import os

from runner.config import RunnerConfig
from runner.privileges import drop_privileges, home_directory, own_ledger_directory
from runner.server import create_server, log_line, log_stream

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
    # 차례: 설정 → 장부 폴더의 소유 → 내려가기 → 덤프 불가 → 서버(포트). root 로 남은 채 요청을 받지 않는다 —
    # 내려가지 못하면 예외로 끝난다(포트를 열지 않는다). 테스트가 프로세스 안에서 쓰는 create_server 에는 두지 않는다.
    config = RunnerConfig.from_environment(os.environ)
    if log_stream.address_problem is not None:
        # 주소의 값은 적지 않는다(비밀번호가 들어 있을 수 있다) — 쓸 수 없는 까닭의 종류만. 보내기가 꺼져 스트림으로 가지 않는다
        log_line("-", f"startup log_stream=off reason={log_stream.address_problem}", "warning")
    started_as_root = os.geteuid() == 0
    try:
        own_ledger_directory(config.ledger_path, config.run_as_user_id, config.run_as_group_id)
    except OSError:
        # 뜨기는 뜬다 — 장부를 쓸 수 없으면 헬스가 503 이고 모든 호출을 503 으로 닫는다
        log_line("-", "startup ledger_owner=unchanged", "warning")
    drop_privileges(config.run_as_user_id, config.run_as_group_id)
    if started_as_root:
        # 이미지에 USER 가 없어 HOME 이 /root 로 남는다 — claude 가 넘겨받을 HOME 을 내려간 사용자의 것으로
        os.environ["HOME"] = home_directory(config.run_as_user_id)
    if not make_undumpable():
        log_line("-", "startup dumpable=unchanged", "warning")
    host = os.environ.get("CLAUDE_RUNNER_HOST") or DEFAULT_HOST
    port = int(os.environ.get("CLAUDE_RUNNER_PORT") or DEFAULT_PORT)
    server = create_server((host, port), config)
    # 포트 0 이면 운영 체제가 고른 빈 포트 — 실제로 연 포트를 적는다
    log_line("-", f"startup listening port={server.server_address[1]}")
    server.serve_forever()


if __name__ == "__main__":
    main()
