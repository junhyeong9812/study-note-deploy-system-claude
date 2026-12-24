# 용도 `grading` — 기대하는 꼴 (테스트: `tests/test_grading_purpose.py`)

계약: 조각 3b 의 계약 — 고침 1 의 12(한도). 구현 전에는 새 테스트 22개가 모두 빨강이다(용도 표에 `grading` 이 없어 18개는 `KeyError` 로 ERROR, 4개는 FAIL).

## 용도 표 (`runner/purposes.py`)

- `PURPOSES["grading"] == Purpose(name="grading", model="sonnet", timeout_seconds=120, max_prompt_characters=60_000, max_answer_characters=20_000, output_format="json")` — 이름만 빼면 `chat` 과 같다(답의 스키마 없음).
- `POST /runs {"purpose": "grading", …}` 는 `chat` 과 같은 인자(`EXPECTED_CHAT_ARGUMENTS`, `--json-schema` 없음)로 부르고, `data` 의 칸은 `chat` 과 같다: `text` · `purpose`(`"grading"`) · `request_id` · `duration_ms` · `usage` · `truncated`.
- 프롬프트 60,000자는 받고 60,001자는 422 `prompt_too_long`(claude 를 띄우지 않는다). 답이 20,000자를 넘으면 자르고 `truncated: true`.
- 동시에 한 건은 용도를 넘어 하나다 — chat 이 도는 동안 grading 은 429 `busy`(세지 않는다).
- 로그 줄은 `…:claude-runner:run purpose=grading result=succeeded duration_ms=…`(프롬프트 없음).

## 처음 상한 (`runner/usage_ledger.py` 의 `prepare`)

- 새 장부: 전체 하루 **435** · 시간당 **107**, `chat` 30 · 10, `analysis` 30 · 10, `grading` **300** · **60**, `roadmap` 40 · 15, `practice_review` 30 · 10, `fix` 5 · 2, 켬, 바꾼 사람 · 시각 `null`.
- 전체의 기본값은 서버가 아는 용도와 상관없이 435 · 107 다(테스트가 띄우는 `chat` 하나뿐인 서버도 같다 — 아래 "고친 기존 단언").
- 전체의 기본값은 몫의 합(300 + 30 + 30 + 40 + 30 + 5 · 60 + 10 + 10 + 15 + 10 + 2) 이상이다 — grading 이 자기 몫을 다 써도 chat · analysis 는 자기 몫을 다 쓴다(합계에 막히지 않는다).
- 기본값만으로 grading 61번째(한 시간 안)는 429 `limit_reached`(`scope: grading` · `window: hour` · `limit: 60`), 그 뒤 chat 10건은 받고 11번째는 `scope: chat` · `limit: 10`, analysis 10건도 받고 그다음은 `scope: analysis` · `limit: 10`(전체는 80/107 — 여섯 용도가 몫을 다 쓴 뒤 `scope: total` · `limit: 107` 은 `tests/test_fix_purpose.py`).

## 이미 있는 장부 (grading 의 줄이 없는 — 지금 운영의 꼴)

- 뜰 때 `grading` 의 줄만 기본값(300 · 60)으로 **한 번** 더한다(`INSERT OR IGNORE` 와 같은 뜻 — 다시 떠도 줄이 늘지 않고, 사람이 바꾼 grading 의 값도 되돌리지 않는다).
- 이미 있는 줄은 그대로 — 전체(바꾼 값 50 · 15 도, 옛 기본값 30 · 10 도 435 · 107 로 덮어쓰지 않는다) · `chat` · `analysis` · 켬/끔 · 바꾼 사람 · 시각.
- 옮긴 장부로 `GET /limits` 200(503 `limits_unavailable` 아님) · `GET /health` 200 `ok` · `GET /usage` 에 grading · `POST /runs` grading 200.

## 세는 자리

- grading 의 호출은 전체와 `grading` 의 몫에서 센다 — `chat` · `analysis` 의 몫은 세지 않는다.
- `chat` 의 몫이 다 차도 grading 은 받고, `grading` 의 몫이 다 차도 chat 은 받는다. 전체는 둘이 함께 쓴다.

## 설정 경로

- `PUT /limits` 의 `purposes` 는 그 서버가 아는 용도 모두여야 한다(이 테스트의 서버는 `chat` · `analysis` · `grading` 셋, 실제 용도 표는 `roadmap` · `practice_review` · `fix` 까지 여섯) — grading 이 빠지면 422 `invalid_limits`(상한은 그대로).
- `GET /limits` · `GET /usage` 의 `purposes` 에 `grading` 이 있다(이름의 꼴 `^[a-z][a-z0-9_]{0,31}$` · 용도 1~8개 — 어드민이 읽는 꼴).

## 고친 기존 단언 (새 기본값 때문에 — 구현 전에는 빨강)

| 파일 | 바꾼 것 | 까닭 |
|---|---|---|
| `tests/test_purposes_and_config.py` | 용도 목록 `{chat, analysis}` → `{chat, analysis, grading}`(테스트 이름도) | 용도가 늘었다 |
| `tests/test_limits.py` | `DEFAULT_LIMITS_VIEW` 의 전체 30 · 10 → 360 · 80 | 전체의 기본값이 바뀌었다 |
| `tests/test_limits.py` | `test_default_hour_limit_is_ten` · `test_default_day_limit_is_thirty` 가 닿는 상한 `total` → `chat` | 기본값만으로는 이제 chat 의 몫(10 · 30)이 전체(80 · 360)보다 먼저 막는다 |
| `tests/test_authentication.py` | 거절된 PUT 뒤 전체 30 · 10 → 360 · 80 | 같은 까닭(처음 값을 본다) |
| `tests/test_usage_ledger.py` | 처음 `/usage` 의 전체 30 · 10 → 360 · 80 | 같은 까닭 |
| `tests/test_analysis_purpose.py` | 새 장부의 전체 30 · 10 → 360 · 80(테스트 이름 `…same_default_as_total` → `…same_default_as_chat`) | 같은 까닭 — analysis 는 30 · 10 그대로 |

## 구현이 함께 고칠 것 (테스트 밖)

- README 의 용도 표(grading 줄) · "처음 상한(전체 · 용도별 모두 하루 30 · 한 시간 10)" 문장 · `PUT /limits` 예 · analysis 절의 "두 용도를 모두 보내야 한다".
