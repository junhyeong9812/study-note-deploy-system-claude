"""용도 표 — 용도마다 claude 를 부르는 값(모델 · 시간 상한 · 크기 상한 · 출력 꼴)을 고정한다.

뼈대: 테스트가 불러올 수 있게 꼴만 두었다. 표의 내용은 구현에서 채운다.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Purpose:
    name: str
    model: str
    timeout_seconds: float
    max_prompt_characters: int
    max_answer_characters: int
    output_format: str          # "json" | "text"


PURPOSES: dict = {}
