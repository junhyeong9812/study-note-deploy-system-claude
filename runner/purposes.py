"""용도 표 — 용도마다 claude 를 부르는 값(모델 · 시간 상한 · 크기 상한 · 출력 꼴)을 고정한다.

호출하는 쪽은 용도 이름만 고른다 — 이 값들을 요청으로 바꾸는 길은 없다.
"""
from collections.abc import Callable
from dataclasses import dataclass

from runner.analysis_answer import ANALYSIS_ANSWER_SCHEMA
from runner.fix_answer import FIX_ANSWER_SCHEMA, fields_fit_decision


@dataclass(frozen=True)
class Purpose:
    name: str
    model: str
    timeout_seconds: float
    max_prompt_characters: int
    max_answer_characters: int
    output_format: str          # "json" | "text"
    # 답의 꼴(스키마) — 있으면 claude 에 --json-schema 로 주고(설정으로 끌 수 있다) 돌아온 답을 검증해 돌려준다
    answer_schema: dict = None
    # 스키마가 말하지 못하는 칸끼리의 규칙 — 스키마를 지난 답을 받아 맞으면 참
    answer_check: Callable = None


PURPOSES: dict = {
    "chat": Purpose(name="chat", model="sonnet", timeout_seconds=120,
                    max_prompt_characters=60_000, max_answer_characters=20_000, output_format="json"),
    # 문제의 근거 묶음(48KB 까지)을 받아 정해진 꼴의 분석을 낸다 — 답의 칸마다의 상한은 스키마가 정한다
    "analysis": Purpose(name="analysis", model="sonnet", timeout_seconds=240,
                        max_prompt_characters=60_000, max_answer_characters=20_000, output_format="json",
                        answer_schema=ANALYSIS_ANSWER_SCHEMA),
    # 채점 제안 — 값은 chat 과 같고 이름만 다르다(한도를 chat 과 따로 세려고)
    "grading": Purpose(name="grading", model="sonnet", timeout_seconds=120,
                       max_prompt_characters=60_000, max_answer_characters=20_000, output_format="json"),
    # 로드맵 에이전트 — 크기 상한은 backend 의 것(프롬프트 24,000 · 본문 4,000자)보다 넓다. 답은 뒤를 자르는데
    # 추천 줄이 마지막 줄이라, 같은 값으로 두면 긴 답에서 추천이 사라진다
    "roadmap": Purpose(name="roadmap", model="sonnet", timeout_seconds=60,
                       max_prompt_characters=30_000, max_answer_characters=8_000, output_format="json"),
    # 채점된 실습 제출에 주는 의견 — backend 의 기한(55초)보다 먼저 끝나 자리를 놓는다. 답은 JSON 객체 하나라
    # 뒤가 잘리면 통째로 못 쓴다: 가장 긴 꼴(글 칸 4,920자 + 칸 이름 · 경로 · 이스케이프)보다 넉넉히 둔다
    "practice_review": Purpose(name="practice_review", model="sonnet", timeout_seconds=50,
                               max_prompt_characters=48_000, max_answer_characters=20_000, output_format="json"),
    # 문제의 수정안(어드민의 "수정하기") — analysis 와 같은 길. 답은 자르지 않고 스키마가 칸마다 막는다
    # (max_answer_characters 는 쓰이지 않는다 — 글 칸의 상한의 합을 적어 둔다)
    "fix": Purpose(name="fix", model="sonnet", timeout_seconds=300,
                   max_prompt_characters=60_000, max_answer_characters=176_000, output_format="json",
                   answer_schema=FIX_ANSWER_SCHEMA, answer_check=fields_fit_decision),
}
