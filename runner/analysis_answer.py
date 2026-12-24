"""분석의 답 — 정해진 꼴(스키마)과 그것을 claude 의 출력 봉투에서 읽어 검증하는 일(수정의 답도 같은 길로 읽는다).

실행 자리는 검증만 한다: 꼴이 틀리면 고쳐 쓰지도 잘라 내지도 않고 None(→ 502 invalid_answer).
글의 내용(마크다운 · HTML · 제어 문자)은 그대로 둔다 — 이스케이프는 보이는 쪽의 일이다.
권하는 조치는 목록의 값일 뿐이다 — 실행 자리는 아무것도 실행하지 않는다.
"""
import json
import re
import unicodedata

# claude 에 --json-schema 로 주는 것과 돌아온 답을 검증하는 것이 이 하나다
ANALYSIS_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "cause": {"type": "string", "minLength": 1, "maxLength": 2000, "pattern": "\\S"},
        "evidence": {"type": "array", "minItems": 1, "maxItems": 10,
                     "items": {"type": "string", "minLength": 1, "maxLength": 500, "pattern": "\\S"}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "remedy": {"type": "string", "minLength": 1, "maxLength": 4000, "pattern": "\\S"},
        "recommended_action": {"type": "string", "enum": ["rollback", "redeploy", "none"]},
    },
    "required": ["cause", "evidence", "confidence", "remedy", "recommended_action"],
    "additionalProperties": False,
}
# 보이지 않는 글자의 유니코드 범주 — 공백(Z*) · 제어(Cc) · 서식(Cf). 파이썬 re 의 \S 는 U+200B · U+FEFF · NUL 을 보이는 글자로 센다
INVISIBLE_CATEGORIES = ("Zs", "Zl", "Zp", "Cc", "Cf")
# 결과 글을 바깥에서 정확히 한 겹 싼 코드 울타리(```json 또는 ```) — 앞뒤에 다른 글이 있으면 맞지 않는다
OUTER_CODE_FENCE = re.compile(r"\A```(?:json)?\s(.*)```\Z", re.DOTALL)


class DuplicateField(ValueError):
    pass


def object_without_duplicates(pairs):
    # 그냥 json.loads 는 같은 칸이 두 번이면 뒤의 값을 조용히 고른다 — 거절한다
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        raise DuplicateField("같은 칸이 두 번 나온다")
    return dict(pairs)


def parse_json(text):
    """같은 칸이 두 번이면 DuplicateField(ValueError) — 그 밖에는 json.loads 와 같다."""
    return json.loads(text, object_pairs_hook=object_without_duplicates)


def writable(text):
    """UTF-8 로 쓸 수 있는 글인가 — 짝 없는 서로게이트는 검증을 지나도 응답을 쓸 때 깨진다."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def has_visible_character(text):
    return any(unicodedata.category(character) not in INVISIBLE_CATEGORIES for character in text)


def matches(schema, value):
    """이 저장소의 스키마가 쓰는 낱말(type · enum · 길이 · pattern · 항목 수 · 필수 칸)만 본다."""
    if schema["type"] == "object":
        # 필수 칸이 곧 모든 칸이다(additionalProperties: false) — 빠진 칸 · 모르는 칸 모두 거절
        return (type(value) is dict and set(value) == set(schema["required"])
                and all(matches(schema["properties"][name], item) for name, item in value.items()))
    if schema["type"] == "array":
        return (type(value) is list and schema["minItems"] <= len(value) <= schema["maxItems"]
                and all(matches(schema["items"], item) for item in value))
    # 글 — bool 이 통과하지 않게 type 으로 가른다
    if type(value) is not str or not writable(value):
        return False
    if "enum" in schema:
        return value in schema["enum"]
    # pattern("\\S" — 빈칸만은 안 됨)은 claude 에 주는 꼴이고, 여기서는 그보다 엄격하게 보이는 글자가 하나라도 있는지 본다
    return (schema["minLength"] <= len(value) <= schema["maxLength"]
            and ("pattern" not in schema or has_visible_character(value)))


def read_answer(document, schema):
    """봉투(dict)에서 답을 읽어 스키마로 검증한다 — 맞으면 그 칸들의 dict, 틀리면 None.

    structured_output 이 있고 null 이 아니면 그것이 답이다(틀려도 result 로 구제하지 않는다).
    없으면 result 의 글 전체(앞뒤 공백 제외)가 JSON 객체 하나이거나, 그것을 한 겹 싼 코드 울타리.
    """
    answer = document.get("structured_output")
    if answer is None:
        text = document.get("result")
        if type(text) is not str:
            return None
        text = text.strip()
        fence = OUTER_CODE_FENCE.match(text)
        try:
            answer = parse_json(fence.group(1) if fence else text)
        except (ValueError, RecursionError):
            return None
    if not matches(schema, answer):
        return None
    return {name: answer[name] for name in schema["required"]}
