"""실행 자리의 설정 — 환경 변수에서 읽는다.

뼈대: 테스트가 불러올 수 있게 꼴만 두었다. 구현에서 채운다.
"""
from dataclasses import dataclass, field

from runner.purposes import PURPOSES


@dataclass(frozen=True)
class RunnerConfig:
    claude_path: str
    call_secret: str
    settings_secret: str
    oauth_token: str
    ledger_path: str
    purposes: dict = field(default_factory=lambda: dict(PURPOSES))

    @classmethod
    def from_environment(cls, environment):
        raise NotImplementedError
