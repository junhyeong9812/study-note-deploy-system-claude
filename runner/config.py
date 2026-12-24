"""실행 자리의 설정 — 환경 변수에서 읽는다."""
from dataclasses import dataclass, field

from runner.purposes import PURPOSES

DEFAULT_LEDGER_PATH = "/data/claude-runner.sqlite3"
DEFAULT_RUN_AS_ID = 10001      # 이미지의 사용자 runner


def switch(environment, name):
    """on | off — 없거나 빈 값은 on. 그 밖의 값은 ValueError(뜨지 않는다 — 잘못 쓴 값을 조용히 on 으로 읽지 않게)."""
    text = environment.get(name) or "on"
    if text not in ("on", "off"):
        raise ValueError(f"{name} 는 on 또는 off 여야 한다")
    return text == "on"


def positive_id(environment, name):
    """uid · gid — 없으면 기본값. 0(root) · 음수 · 정수가 아닌 값은 ValueError(뜨지 않는다)."""
    text = environment.get(name)
    if not text:
        return DEFAULT_RUN_AS_ID
    if not (text.isascii() and text.isdigit()) or int(text) == 0:
        raise ValueError(f"{name} 는 1 이상의 정수여야 한다")
    return int(text)


@dataclass(frozen=True)
class RunnerConfig:
    claude_path: str
    # 설정 객체가 예외 · 로그에 찍혀도 비밀값이 드러나지 않게 repr 에서 뺀다
    call_secret: str = field(repr=False)
    settings_secret: str = field(repr=False)
    oauth_token: str = field(repr=False)
    ledger_path: str
    # 있으면 호출마다 먼저 이 키로(API 의 길) 부르고, 크레딧 · 키의 문제일 때만 구독 토큰으로 넘긴다. 빈 글자면 구독의 길만
    api_key: str = field(default="", repr=False)
    purposes: dict = field(default_factory=lambda: dict(PURPOSES))
    # 느린 연결이 스레드를 붙잡지 못하게 — 요청 하나(머리글 + 본문)를 받는 전체 기한 · 동시에 처리하는 연결 수
    # (전체 · 출발지 주소마다 — 한 주소가 자기 몫을 다 써도 다른 주소는 받는다)
    request_deadline_seconds: float = 15
    max_connections: int = 64
    max_connections_per_client: int = 8
    # root 로 뜬 서버가 포트를 열기 전에 내려갈 사용자 · 그룹
    run_as_user_id: int = DEFAULT_RUN_AS_ID
    run_as_group_id: int = DEFAULT_RUN_AS_ID
    # 답의 꼴이 정해진 용도(분석 · 수정)에 --json-schema 를 주는가 — 도구를 끈 채로 스키마 인자가 동작하지 않는 claude 판이면 운영자가 끈다
    analysis_schema_argument: bool = True

    @classmethod
    def from_environment(cls, environment):
        # 없는 비밀값 · 토큰은 빈 글자 — 서버가 그것을 "닫힘"으로 읽는다
        return cls(
            claude_path=environment.get("CLAUDE_RUNNER_CLAUDE_PATH") or "claude",
            call_secret=environment.get("CLAUDE_RUNNER_SECRET", ""),
            settings_secret=environment.get("CLAUDE_RUNNER_SETTINGS_SECRET", ""),
            oauth_token=environment.get("CLAUDE_CODE_OAUTH_TOKEN", ""),
            # 자기 이름으로만 읽는다 — ANTHROPIC_API_KEY 는 설정이 아니다. 공백뿐이면 없음
            api_key=(environment.get("CLAUDE_RUNNER_API_KEY") or "").strip(),
            ledger_path=environment.get("CLAUDE_RUNNER_LEDGER_PATH") or DEFAULT_LEDGER_PATH,
            run_as_user_id=positive_id(environment, "CLAUDE_RUNNER_USER_ID"),
            run_as_group_id=positive_id(environment, "CLAUDE_RUNNER_GROUP_ID"),
            analysis_schema_argument=switch(environment, "CLAUDE_RUNNER_ANALYSIS_SCHEMA_ARGUMENT"),
        )
