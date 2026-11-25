"""실행 자리의 설정 — 환경 변수에서 읽는다."""
from dataclasses import dataclass, field

from runner.purposes import PURPOSES

DEFAULT_LEDGER_PATH = "/data/claude-runner.sqlite3"


@dataclass(frozen=True)
class RunnerConfig:
    claude_path: str
    # 설정 객체가 예외 · 로그에 찍혀도 비밀값이 드러나지 않게 repr 에서 뺀다
    call_secret: str = field(repr=False)
    settings_secret: str = field(repr=False)
    oauth_token: str = field(repr=False)
    ledger_path: str
    purposes: dict = field(default_factory=lambda: dict(PURPOSES))
    # 느린 연결이 스레드를 붙잡지 못하게 — 요청 하나(머리글 + 본문)를 받는 전체 기한 · 동시에 처리하는 연결 수
    request_deadline_seconds: float = 15
    max_connections: int = 32

    @classmethod
    def from_environment(cls, environment):
        # 없는 비밀값 · 토큰은 빈 글자 — 서버가 그것을 "닫힘"으로 읽는다
        return cls(
            claude_path=environment.get("CLAUDE_RUNNER_CLAUDE_PATH") or "claude",
            call_secret=environment.get("CLAUDE_RUNNER_SECRET", ""),
            settings_secret=environment.get("CLAUDE_RUNNER_SETTINGS_SECRET", ""),
            oauth_token=environment.get("CLAUDE_CODE_OAUTH_TOKEN", ""),
            ledger_path=environment.get("CLAUDE_RUNNER_LEDGER_PATH") or DEFAULT_LEDGER_PATH,
        )
