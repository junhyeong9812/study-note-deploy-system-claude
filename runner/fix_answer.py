"""수정의 답(용도 fix) — 정해진 꼴(스키마)과, 스키마가 말하지 못하는 결정과 칸의 조합.

읽고 검증하는 일은 분석의 답과 같다(analysis_answer.read_answer). 어드민의 parseFixAnswer 와 판정이 같아야 한다 —
한쪽만 바꾸지 않는다. 꼴만 본다: 경로와 내용의 판정은 어드민이 한다.
"""
from runner.analysis_answer import has_visible_character

FIX_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["fix", "no_fix"]},
        "reason": {"type": "string", "minLength": 1, "maxLength": 2000, "pattern": "\\S"},
        "edits": {"type": "array", "minItems": 0, "maxItems": 10, "items": {
            "type": "object",
            # 옛 글과 새 글은 공백뿐이어도 된다(들여쓰기의 고침) — pattern 이 없다
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 200},
                "old_text": {"type": "string", "minLength": 1, "maxLength": 8000},
                "new_text": {"type": "string", "minLength": 0, "maxLength": 8000},
            },
            "required": ["path", "old_text", "new_text"],
            "additionalProperties": False,
        }},
        "new_test": {"type": "string", "minLength": 0, "maxLength": 12000},
    },
    "required": ["decision", "reason", "edits", "new_test"],
    "additionalProperties": False,
}


def fields_fit_decision(answer):
    """fix 면 고침이 하나 이상이고 새 테스트에 보이는 글자가 있다. no_fix 면 둘 다 비어 있다."""
    if answer["decision"] == "fix":
        return len(answer["edits"]) >= 1 and has_visible_character(answer["new_test"])
    return not answer["edits"] and not answer["new_test"]
