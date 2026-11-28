"""용도 표 — 용도마다 claude 를 부르는 값(모델 · 시간 상한 · 크기 상한 · 출력 꼴)을 고정한다.

호출하는 쪽은 용도 이름만 고른다 — 이 값들을 요청으로 바꾸는 길은 없다.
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


PURPOSES: dict = {
    "chat": Purpose(name="chat", model="sonnet", timeout_seconds=120,
                    max_prompt_characters=60_000, max_answer_characters=20_000, output_format="json"),
}
