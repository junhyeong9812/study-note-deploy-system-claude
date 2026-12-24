# study-note-deploy-system-claude

**Claude 실행 자리** — 용도 이름과 프롬프트를 받아 **도구 없는** `claude -p` 를 한 번 돌리고 답을 돌려주며, 호출마다 사용량을 장부에 적고 상한을 지킨다. 로컬 모델(llm)이 꺼졌을 때 주인의 채팅 질문에 대신 답하는 데(⑪), 그리고 공부 대화 · 채점(⑩) · 문제 분석(⑫) · 로드맵 에이전트 · 실습 제출의 의견 · 문제의 수정안에 쓴다.

```
backend ──POST /runs (호출용 비밀값)──────────▶ claude-runner :15200 ──표준 입력──▶ claude -p (도구 없음 · 빈 임시 폴더)
admin   ──GET /usage · GET/PUT /limits (설정용)─▶        │
                                                          └─ /data/claude-runner.sqlite3 (사용량 장부 · 상한)
```

- 호출하는 쪽은 **용도 이름 + 프롬프트**만 보낸다. `claude` 의 인자(모델 · 출력 꼴 · 시간 상한 · 크기 상한)는 이 서비스가 용도마다 고정한다(`runner/purposes.py`). 본문에 그 밖의 칸이 있으면 거절한다.
- 동시에 한 건 — 용도를 넘어 하나다. 둘째 요청은 기다리지 않고 `429 busy`(분석이 도는 동안의 채팅도).
- 구독 토큰(과 선택인 API 키)은 이 컨테이너의 환경에만 있고 `claude` 프로세스에게만 넘어간다. 응답 · 로그 · 헬스 · 장부 · 오류 글에 없다.
- API 키(`CLAUDE_RUNNER_API_KEY`)를 두면 호출마다 **API 키로 먼저** 부르고, 크레딧 · 키의 문제일 때만 구독 토큰으로 넘긴다(아래 "API 키를 먼저").
- 파이썬 표준 라이브러리만 쓴다.

## API

봉투는 이웃 서비스와 같다: 성공 `{"success": true, "data": …}`, 실패 `{"success": false, "error": {"code": …}}`.

| 메서드 · 경로 | 인증 머리글 | 성공 | 실패(코드) |
|---|---|---|---|
| `POST /runs` | `X-Claude-Runner-Secret` | 200 | 401 `unauthorized` · 411 `length_required` · 400/413 `bad_length` · 422 `invalid_body` · `unknown_field`(`detail`: 칸 이름) · `unknown_purpose` · `empty_prompt` · `prompt_too_long` · `unencodable_prompt` · `invalid_request_id` · 429 `busy` · `disabled` · `limit_reached` · 503 `token_missing` · `claude_unavailable` · `limits_unavailable` · `ledger_unavailable` · 502 `claude_failed` · `bad_output` · `invalid_answer`(분석 · 수정의 답의 꼴이 틀림) · 504 `timeout` · 500 `internal` |
| `GET /usage` | `X-Claude-Runner-Settings-Secret` | 200 | 401 · 503 `ledger_unavailable` |
| `GET /limits` | `X-Claude-Runner-Settings-Secret` | 200 | 401 · 503 `limits_unavailable` |
| `PUT /limits` | `X-Claude-Runner-Settings-Secret` | 200(바뀐 값) | 401 · 422 `invalid_body` · `unknown_field` · `invalid_limits` · `invalid_changed_by` · 503 `limits_unavailable` |
| `GET /health` | 없음 | 200 | 503(`status` 가 `ledger_unavailable` · `claude_unavailable` · `token_missing` · `claude_failing`) — 봉투 없음 |

그 밖의 경로 · 메서드는 404 `not_found`. 검사 순서: 경로 → 인증 → 본문의 길이 · 꼴 → 칸 → 토큰(API 의 길을 쓸 때는 보지 않는다) → `claude` 실행 파일 → 동시 한 건 → 상한 → `claude`.
아주 깊게 겹친 JSON 본문도 422 `invalid_body`(`POST /runs` · `PUT /limits`).

```jsonc
// POST /runs — request_id 는 선택(영문자 · 숫자 · . _ - 1~64자, 없으면 실행 자리가 만든다)
{ "purpose": "chat", "prompt": "…", "request_id": "req-123" }
// 200
{ "success": true, "data": { "text": "…", "purpose": "chat", "request_id": "req-123", "duration_ms": 8123,
  "usage": { "input_tokens": 11, "output_tokens": 22, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4 },
  "truncated": false } }
// 429 상한
{ "success": false, "error": { "code": "limit_reached", "scope": "total", "window": "hour", "limit": 10 } }

// PUT /limits — 칸 넷 모두 필요하고 purposes 에는 용도 표의 이름이 모두 있어야 한다(빠지거나 남으면 422 invalid_limits). 상한은 0~1000 의 정수, changed_by 는 앞뒤 공백을 뺀 1~200자(줄바꿈 · 탭 없음)
{ "enabled": true, "total": { "per_day": 435, "per_hour": 107 },
  "purposes": { "chat": { "per_day": 30, "per_hour": 10 }, "analysis": { "per_day": 30, "per_hour": 10 },
                "grading": { "per_day": 300, "per_hour": 60 }, "roadmap": { "per_day": 40, "per_hour": 15 },
                "practice_review": { "per_day": 30, "per_hour": 10 }, "fix": { "per_day": 5, "per_hour": 2 } },
  "changed_by": "admin:<계정>" }
// GET /limits · PUT /limits 의 data — 위 꼴 + "changed_at"(서울 시각) · "changed_by"(처음에는 둘 다 null)

// GET /usage 의 data
{ "now": "…+09:00", "day_started_at": "…T00:00:00+09:00", "enabled": true,
  "total": { "today": 3, "last_hour": 1, "per_day": 30, "per_hour": 10 },
  "purposes": { "chat": { "today": 3, "last_hour": 1, "per_day": 30, "per_hour": 10 } },
  "paths": { "api": { "today": 2, "last_hour": 1 }, "subscription": { "today": 1, "last_hour": 0 } },   // API 키가 있을 때만
  "recent": [ { "started_at": "…", "request_id": "…", "purpose": "chat", "result": "succeeded", "duration_ms": 8123, "usage": { … } } ] }

// GET /health
{ "status": "ok", "ledger_readable": true, "ledger_writable": true, "claude_available": true,
  "token_configured": true, "running": false, "enabled": true, "consecutive_failures": 0,
  "api_path": "active", "api_cooling_seconds": 0 }   // 이 두 칸은 API 키가 있을 때만
```

헬스의 `status` 는 이 차례로 정한다: `ledger_unavailable`(장부를 읽을 수 없거나 쓸 수 없다) → `claude_unavailable`(`claude` 실행 파일이 없거나 실행할 수 없다) → `token_missing` → `claude_failing`(이어지는 실패가 3 이상 — 아래) → `ok`. 쓰기는 값이 같은 `UPDATE` 를 실제로 해 본 뒤 되돌려 본다(장부의 내용은 바뀌지 않는다). 헬스는 `claude` 를 띄우지 않고, 도는 호출이나 느린 연결을 기다리지 않는다. `claude` 의 경로는 뜰 때 한 번 절대 경로로 정하고(이름은 `PATH` 에서, 상대 경로는 뜬 자리 기준) 헬스와 `POST /runs` 가 그 한 값을 쓴다.

**이어지는 실패**(`consecutive_failures`, 정수 — 늘 있다): 실제로 `claude` 를 띄운 호출이 `claude_failed`(종료 코드가 0 이 아님 · `is_error`) 또는 `bad_output` 으로 끝나면 1 늘고, 성공(잘린 답 포함) 한 번이면 0 이다. `claude` 를 띄우지 않은 거절 전부 · `timeout` · `invalid_answer` · `internal` · 다 받기 전에 닫은 연결은 수를 그대로 둔다(늘지도 0 이 되지도 않는다). 답을 쓰기 전에 호출하는 쪽이 떠나도 `claude` 가 끝난 결과대로 센다. 3 이상이면 헬스가 503 `claude_failing` — 토큰의 만료 · 인증 실패가 이것으로 알림의 감시에 드러난다. 503 인 동안에도 호출은 받는다(성공 한 번이 푼다). 앞의 까닭(`ledger_unavailable` 등)이 걸려 있어도 수는 칸에 보인다. 수는 메모리에만 있다(장부 · 파일에 적지 않는다).

### API 키를 먼저

`CLAUDE_RUNNER_API_KEY` 가 있으면(양끝 공백을 걷어 비지 않으면) 호출마다:

1. **API 의 길**: 같은 인자 · 같은 제한으로 `claude` 를 띄우되 환경에 `ANTHROPIC_API_KEY`=설정의 키만 주고 구독 토큰은 주지 않는다(크레딧으로 과금된다).
2. 그 출력(JSON 객체)의 `is_error` 가 참이고 `api_error_status` 가 정수이며 **401 · 403**(키가 거절됨 — `fallback=api_key_rejected`) 이거나 **402** 또는 **400 + `result` 에 "credit balance is too low"**(크레딧 소진 — `fallback=api_credit_exhausted`)일 때만 — 종료 코드와 상관없이 — **구독의 길**(지금의 환경: 토큰만, 키 없음)로 한 번 더 띄운다. 그 결과가 그 호출의 결과다. 그 밖의 실패(429 · 529 · 서버 오류 · 시간 초과 · 깨진 출력 · 출력 상한)는 넘기지 않고 지금의 판정 그대로.
3. 시간 상한은 **호출 전체**에 건다 — 둘째 자식은 첫 자식이 쓰고 남은 시간만 받고, 남은 시간이 없으면 띄우지 않고 504 `timeout`.
4. 넘기면 **10분 동안 식힌다** — 첫 시도를 건너뛰고 곧바로 구독의 길로 간다(구독의 길이 실패해도 식힌다). 메모리에만 있어 다시 뜨면 API 부터.
5. 구독 토큰이 없으면 API 의 길만 돈다 — 넘겨야 할 때 · 식히는 동안은 503 `token_missing`(넘겨야 했던 호출은 `failed` 로 센다).

넘긴 호출은 상한 · 장부에서 **한 번**이고, 이어지는 실패는 구독의 길의 결과로만 센다(넘김 자체는 실패가 아니다). 헬스의 `api_path` 는 `active` · `cooling`, `api_cooling_seconds` 는 남은 초(올림, `active` 면 0) — 키가 없으면 두 칸 모두 없다. 식히는 중이어도 `status` 는 바뀌지 않는다.

### 연결

- 요청 하나(머리글 + 본문)를 받는 **전체 기한 15초** — 조금씩 계속 보내는 연결도 기한이 지나면 응답 없이 닫는다. 다 받은 뒤의 `claude` 호출(용도의 시간 상한)은 이 기한에 들지 않는다.
- 동시에 처리하는 연결은 **출발지 주소마다 8개 · 전체 64개까지** — 넘는 연결은 읽지도 답하지도 않고 바로 닫는다. 한 주소가 자기 몫을 다 써도 다른 주소(배포의 헬스 체크 · backend · 어드민)는 받는다. 끝난 연결의 몫은 어느 갈래로 끝나든 돌아온다.
- 기한과 두 상한은 설정 `RunnerConfig` 의 `request_deadline_seconds` · `max_connections` · `max_connections_per_client` 이고 환경 변수로는 바꾸지 않는다.
- 라우트 안의 예기치 않은 예외는 500 `internal` 과 표준 출력 한 줄 `요청ID:claude-runner:internal_error path=<경로> type=<예외 종류>`(요청 ID 를 모르면 `-` · 예외의 글과 traceback 은 싣지 않는다).
- 응답을 받기 전에 클라이언트가 끊으면 표준 출력에 `요청ID:claude-runner:client_disconnected` 한 줄(요청 ID 를 모르면 `-`) — 표준 오류에 traceback 을 쓰지 않는다.

### 용도 표

| 용도 | 모델 | 시간 상한 | 프롬프트 상한 | 답의 상한 | 출력 꼴 |
|---|---|---|---|---|---|
| `chat` | `sonnet` | 120초 | 60,000자 | 20,000자 | `json` |
| `analysis` | `sonnet` | 240초 | 60,000자 | 칸마다(아래 스키마) | `json` + `--json-schema` |
| `grading` | `sonnet` | 120초 | 60,000자 | 20,000자 | `json` |
| `roadmap` | `sonnet` | 60초 | 30,000자 | 8,000자 | `json` |
| `practice_review` | `sonnet` | 50초 | 48,000자 | 20,000자 | `json` |
| `fix` | `sonnet` | 300초 | 60,000자 | 칸마다(아래 스키마) | `json` + `--json-schema` |

- 프롬프트가 상한을 넘으면 자르지 않고 422. 답이 상한을 넘으면 자르고 `truncated: true`.
- `json`: `claude` 의 출력 `{"type": "result", "is_error": …, "result": "…", "usage": {…}}` 에서 `result` 가 답이고, `usage` 의 네 수(정수가 아니면 `null`, 칸이 없으면 `usage: null`)를 장부에 적는다. 깨졌거나 `result` 가 글이 아니면 502 `bad_output`, `is_error` 가 거짓이 아니면 502 `claude_failed` — 답을 꾸며 내지 않는다. 표준 출력은 읽는 동안 재서 1MiB 를 **넘는 순간** `claude` 의 프로세스 그룹을 끝내고 502 `bad_output`(꼭 1MiB 는 받는다 · 그 호출은 `failed` 로 센다).
- `text`: 표준 출력 전체가 답이고 `usage` 는 `null`.
- `grading`(채점 제안)은 이름만 빼면 `chat` 과 같다 — 같은 인자 · 같은 `data` 꼴. 전체와 `grading` 의 몫에서 세고 `chat` 의 몫은 세지 않는다(한쪽의 몫이 다 차도 다른 쪽은 받는다 · 전체는 함께 쓴다).
- `roadmap`(학습 화면의 로드맵 에이전트)은 인자와 `data` 꼴이 `chat` 과 같고 시간 · 크기 상한만 다르다. 전체와 `roadmap` 의 몫에서 센다. 답은 뒤를 자르고 추천 줄이 마지막 줄이라, 답의 상한은 backend 가 본문을 자르는 4,000자보다 넓게 둔다.
- `practice_review`(채점된 실습 제출에 주는 의견)도 인자와 `data` 꼴이 `chat` 과 같다. 전체와 `practice_review` 의 몫에서 센다.
  - 시간 상한 50초는 backend 의 기한 55초보다 짧다 — backend 가 포기한 뒤에 자리를 붙잡지 않는다.
  - 프롬프트 상한은 backend 가 만드는 글의 전체 상한과 같은 48,000자다. 글자(유니코드 코드 포인트)로 재므로 모두 한글이어도 받는다 — 한글을 `\uXXXX` 로 적은 본문도 약 288KB 라 본문 상한 512KiB 안이다.
  - 답은 `text` 안의 JSON 객체 하나이고 뒤가 잘리면 통째로 못 쓴다. 가장 긴 꼴의 글 칸이 4,920자이고, 칸 이름 · 파일 경로 · 이스케이프를 더해도 들어가게 20,000자로 둔다. 답의 꼴은 backend 가 확인한다(실행 자리는 글로만 넘긴다).
- 용도를 더하는 것은 이 표(`runner/purposes.py`)와 상한(`PUT /limits` 의 `purposes` 에 그 이름)을 함께 바꾸는 일이다. 새 용도의 상한은 다음에 뜰 때 기본값으로 생긴다(앞 판의 장부로 떠도 그 줄만 한 번 더하고 기존 값 · 켬/끔 · 바꾼 사람 · 시각은 그대로).

### 분석(`analysis`)의 답

문제의 근거 묶음(48KB 까지)을 받아 정해진 꼴의 분석을 낸다. 인자는 `chat` 의 고정 인자(도구 차단 그대로)에 `--json-schema <답의 스키마>` 한 쌍만 더한다 — 프롬프트에 무엇이 심겨 있어도 인자는 바뀌지 않는다. 스키마는 `runner/analysis_answer.py` 의 `ANALYSIS_ANSWER_SCHEMA` 하나이고, claude 에 주는 것과 돌아온 답을 검증하는 것이 같다:

| 칸 | 꼴 |
|---|---|
| `cause` | 글 1~2,000자(보이는 글자가 하나라도 있어야 함) |
| `evidence` | 글의 배열 1~10개 · 각 1~500자 |
| `confidence` | `low` · `medium` · `high` |
| `remedy` | 글 1~4,000자 |
| `recommended_action` | `rollback` · `redeploy` · `none` |

- 다섯 모두 필수이고 모르는 칸은 받지 않는다.
- 답을 읽는 차례(`is_error` 검사 뒤):
  1. 봉투의 `structured_output` 이 있고 `null` 이 아니면 그것이 답이다 — 틀려도 `result` 로 구제하지 않는다.
  2. 없으면 `result` 의 글 전체(앞뒤 공백 제외)가 JSON 객체 하나이거나, 그것을 바깥에서 정확히 한 겹 싼 코드 울타리(```` ```json ```` 또는 ```` ``` ````)다. 울타리 앞뒤의 다른 글 · 울타리 둘 · 겹 울타리 · 닫히지 않은 울타리 · 객체 둘은 거절한다.
- 같은 칸이 두 번 나오면 거절한다.
- 글 칸(`cause` · `remedy` · `evidence` 의 항목)은 보이는 글자가 하나라도 있어야 한다 — 유니코드 범주 공백(Z*) · 제어(Cc) · 서식(Cf)만이면 거절한다(섞여 있으면 다듬지 않고 그대로). claude 에 주는 스키마(`pattern: \S`)는 그대로이고 실행 자리의 검증이 더 엄격할 뿐이다.
- UTF-8 로 쓸 수 없는 글(짝 없는 서로게이트)이 든 답은 거절한다 — 분석과 수정은 `invalid_answer`, 채팅의 `result` 글은 502 `bad_output`(둘 다 `failed` 로 센다). 아주 깊게 겹쳐 봉투를 읽지 못하는 출력은 분석 · 수정 · 채팅 모두 502 `bad_output` 이다.
- 꼴이 틀리면 고쳐 쓰지도 잘라 내지도 않고 502 `invalid_answer` — `claude` 는 이미 돌았으니 장부에는 `failed` 로 센다. 맞으면 `data` 는 `{answer, purpose, request_id, duration_ms, usage}` 이고(`text` · `truncated` 없음), `answer` 에는 검증된 다섯 칸만 싣는다(봉투의 `session_id` · 비용 · `result` 의 글은 싣지 않는다).
- 글의 내용(마크다운 · HTML · 제어 문자)은 그대로 넘긴다 — 이스케이프는 보이는 쪽의 일이다. 권하는 조치는 목록의 값일 뿐이고 실행 자리는 아무것도 실행하지 않는다.
- 사용량은 전체와 `analysis` 의 몫에서 함께 센다. `PUT /limits` 는 용도 표의 용도를 모두 보내야 한다.

### 수정(`fix`)의 답

어드민의 "수정하기"가 문제의 원인 · 대처법과 소스를 보내면 수정안을 낸다. 인자 · 환경 · 답을 읽는 차례 · 거절(502 `invalid_answer`)은 모두 분석과 같고 스키마만 다르다(`runner/fix_answer.py` 의 `FIX_ANSWER_SCHEMA`). `data` 의 꼴도 같다 — `answer` 에 아래 네 칸이 든다.

| 칸 | 꼴 |
|---|---|
| `decision` | `fix` · `no_fix` |
| `reason` | 글 1~2,000자(보이는 글자가 하나라도 있어야 함) |
| `edits` | `fix` 면 1~10개, `no_fix` 면 0개. 하나는 `path` 1~200자 · `old_text` 1~8,000자 · `new_text` 0~8,000자(공백뿐이어도 된다) |
| `new_test` | `fix` 면 1~12,000자이고 보이는 글자가 하나라도 있어야 함, `no_fix` 면 빈 글 |

- 네 칸과 고침의 세 칸 모두 필수이고 모르는 칸은 받지 않는다. 길이는 코드 포인트로 센다.
- `decision` 에 따라 달라지는 규칙은 claude 에 주는 스키마에 없고 실행 자리가 따로 본다(`fields_fit_decision`).
- 어드민의 `parseFixAnswer` 가 같은 규칙으로 한 번 더 본다 — 한쪽만 바꾸지 않는다. 경로와 내용의 판정(고쳐도 되는 파일인가 등)은 어드민만 한다. 실행 자리는 아무 파일도 고치지 않는다.

### 사용량과 상한

- 장부: SQLite 파일 하나(`CLAUDE_RUNNER_LEDGER_PATH`, 컨테이너에서는 볼륨의 `/data/claude-runner.sqlite3`) — 표 `calls`(호출마다 한 줄) · `limits`(전체와 용도별의 하루 · 한 시간) · `limit_settings`(켬/끔 · 바꾼 시각 · 사람). 프롬프트 · 답 · 비밀값은 적지 않는다. 표와 처음 상한(전체 하루 435 · 한 시간 107 — 용도별 몫의 합 이상, `grading` 300 · 60, `roadmap` 40 · 15, `fix` 5 · 2, 나머지 용도 30 · 10, 켬)은 뜰 때 한 번 만든다 — 이미 있는 줄은 그대로 두고 빠진 줄만 더한다. **이미 있는 장부의 전체 상한은 배포로 바뀌지 않는다**: `fix` 가 생기기 전의 장부로 뜨면 `fix` 의 줄(5 · 2)만 더해지고 전체는 옛 값(430 · 105 면 그대로)이다. 올리려면 `PUT /limits` 로 바꾼다(전체 435 · 107, `purposes` 에 여섯 모두). 올리지 않아도 `fix` 는 옛 전체 안에서 돌지만, 용도들이 몫을 다 쓰기 전에 전체가 먼저 막을 수 있다. 새 용도를 처음 배포하는 차례는 러너 → (전체를 올린다면) `PUT /limits` → 그 용도를 부르는 backend 다.
- 하루는 **서울 자정부터**, 한 시간은 **미끄러지는 60분**(꼭 60분 전의 것은 빠진다). 전체를 먼저, 그다음 용도의 몫을 본다(하루 → 한 시간 차례).
- 세는 결과: `running` · `succeeded` · `failed` · `timed_out` · `interrupted`(실패 · 시간 초과 · 끊긴 호출도 구독 한도를 쓴다). 목록에만 남고 세지 않는 결과: `limit_reached` · `disabled`. `busy` · `token_missing`(넘겨야 했던 호출 말고) · `claude_unavailable` · 인증 · 본문 거절은 장부에 남지 않는다.
- 길마다의 수(`paths` — API 키가 있을 때만 · 키가 없으면 칸이 없다): `claude` 를 띄운 줄을 **결과를 낸 길**(`api` · `subscription`)로 센다 — 넘긴 호출은 `subscription` 하나. 세는 결과 · 창은 위와 같다. 길의 칸(`calls.path`)이 없던 앞 판의 장부는 뜰 때 칸을 더하고, 옛 줄은 어느 길로도 세지 않는다. 뜰 때 더하지 못하면(예: 다른 연결이 잠금을 쥠) 시작 로그 `ledger=unavailable` 이 남고 `GET /usage` 는 503 `ledger_unavailable` 이며, 호출마다 줄을 적기 전에 다시 더해 본다 — 더하면 그때부터 낫고, 더하지 못하면 그 호출은 `claude` 를 부르지 않고 503 `ledger_unavailable`.
- 세는 창의 위쪽은 지금까지다 — 시계가 뒤로 가 미래 시각이 된 줄은 그 시각이 올 때까지 세지 않는다(`recent` 목록에는 보인다).
- `claude` 실행 파일(뜰 때 정한 경로)이 없거나 실행할 수 없으면 부르기 전에 503 `claude_unavailable` — 띄우지 못한 것은 호출이 아니라 세지 않는다. 그 확인을 지난 뒤의 띄우기 실패(그 사이에 파일이 사라진 경우 포함)는 500 `internal` 이고 `failed` 로 센다.
- `claude` 와 주고받는 도중 예기치 않은 예외가 나도 `claude` 의 프로세스 그룹을 끝낸다(500 `internal` · `failed` 로 센다).
- 상한을 읽지 못하면 503 `limits_unavailable`, 장부에 적지 못하면 503 `ledger_unavailable` — 어느 쪽이든 `claude` 를 부르지 않는다. `claude` 를 부르기 **전에** `running` 줄을 적고 끝나면 결과로 고친다.
- 상한 · 켬/끔은 어드민이 `PUT /limits` 로 바꾼다. 바꾼 값은 다시 떠도 남고, 다음 요청부터 바로 적용된다.
- **다시 뜰 때**: 장부에 남은 `running` 줄(앞서 죽은 서버의 것)을 `interrupted` 로 고치고(그대로 센다), 임시 폴더 뿌리(`tempfile.gettempdir()`) 바로 아래의 `claude-runner-*` 폴더(죽은 호출의 작업 폴더)를 지운다.

### 로그

호출 한 건에 표준 출력 한 줄 — `요청ID:claude-runner:run purpose=chat result=succeeded duration_ms=8123 input_tokens=11 …`. 실패면 `result=` 바로 뒤에 실패의 코드(응답의 오류 코드와 같은 고정 낱말)가 붙는다 — `… result=failed error=invalid_answer duration_ms=…`(`error=` 는 `bad_output` · `claude_failed` · `invalid_answer` · `timeout` · `internal` · `token_missing`(넘겨야 했는데 구독 토큰이 없을 때). 성공에는 없다). 운영자는 분석이나 수정에 `error=invalid_answer` 만 나오는지 로그로 판단해 스키마 인자를 끌 수 있다. 프롬프트 · 답 · `claude` 의 표준 오류 · 예외 글은 적지 않는다. 결과는 장부의 결과에 더해 `busy` · `token_missing` · `claude_unavailable` · `limits_unavailable` · `ledger_unavailable`. 칸의 차례는 `purpose=` · `result=` · `error=` · `duration_ms=` · 사용량의 수 · `path=` · `fallback=` · `ledger=unfinished` 다(없는 칸은 건너뛴다). API 키가 있으면 `claude` 를 띄운 호출의 줄에 `path=api|subscription`(결과를 낸 길)과, 그 호출에서 넘겼으면 `fallback=api_key_rejected|api_credit_exhausted` 가 붙는다 — 키가 없으면 두 칸 모두 없다. 부른 뒤 장부를 고치지 못하면 줄의 맨 끝에 `ledger=unfinished` 가 붙는다(그 줄은 장부에 `running` 으로 남아 계속 센다). `claude` 의 오류 칸 · 글은 적지 않는다.

헬스의 상태가 바뀔 때만 그 호출의 `run` 줄 뒤에 한 줄 — 이어지는 실패가 3 에 닿은 호출은 `요청ID:claude-runner:health claude_failing consecutive_failures=3`, 3 이상에서 성공한 호출은 `요청ID:claude-runner:health recovered after=<풀리기 전의 수>`. 4번째 이후의 실패 · 3 에 닿지 않은 채의 성공 · 헬스 요청은 줄을 쓰지 않는다.

`LOG_REDIS_URL` 이 있으면 위의 줄을 모두 같은 글자 그대로 Redis Stream 에도 넣는다 — `XADD <LOG_STREAM> MAXLEN ~ 10000 * level <수준> line <줄>`(수준: `run` 은 성공이면 `info` · 그 밖은 `warning`, `health claude_failing` · 시작의 `ledger_owner=unchanged` · `dumpable=unchanged` 는 `warning`, `internal_error` · `handler_error` · 시작의 `ledger=unavailable` 은 `error`, 나머지는 `info`). 표준 출력에 없는 것은 싣지 않는다. 주소는 `redis://host` 또는 `redis://host:port` 만 쓴다(포트가 없으면 6379) — 그 밖의 꼴(스킴이 없거나 `rediss://` · 인증 · DB 번호 · 호스트 없음 · 포트 0 이나 범위 밖)이면 보내지 않고 뜰 때 `-:claude-runner:startup log_stream=off reason=<scheme|credentials|database|host|port|unreadable>` 한 줄을 남긴다(주소의 값은 적지 않는다). 비었으면 아무 줄도 없다. 줄을 남기는 스레드(요청 처리 · run 자리)는 보내기를 기다리지 않는다 — 줄을 대기열(1000 줄)에 넣고 곧 돌아오고, 보내기는 일꾼 스레드 하나가 한다(이름 풀이도 그 스레드의 일). 대기열이 차면 그 줄은 스트림에 보내지 않는다. 보내기의 실패는 무해하다 — 연결 · 쓰기 · 응답 읽기마다 0.3초의 시간 제한, XADD 의 정상 응답(`$` 로 시작하는 스트림 ID)이 아니면 실패로 센다. 실패하면 30초 동안 보내지 않고(그동안의 줄은 버린다), 오류는 삼킨다(줄은 표준 출력에는 남는다). 프로세스가 정상으로 끝날 때(시작에 실패한 경우 포함) 대기열을 길어야 1초 비우고 끝난다 — 신호로 죽으면 남은 줄은 가지 않는다.

## 환경 변수

| 이름 | 기본 | 뜻 |
|---|---|---|
| `CLAUDE_RUNNER_SECRET` | (빈 글자) | 호출용 비밀값. 비우면 `POST /runs` 를 전부 401 |
| `CLAUDE_RUNNER_SETTINGS_SECRET` | (빈 글자) | 설정용 비밀값. 비우거나 호출용과 같으면 설정 경로를 전부 401 |
| `CLAUDE_CODE_OAUTH_TOKEN` | (빈 글자) | 구독 토큰. 비우면 헬스 503 · 호출 503 `token_missing`(API 키가 있으면 API 의 길은 돈다) |
| `CLAUDE_RUNNER_API_KEY` | (빈 글자) | 선택 — Anthropic API 키. 있으면 호출마다 먼저 이 키로 부르고 크레딧 · 키의 문제일 때만 구독 토큰으로 넘긴다(위 "API 키를 먼저"). 비었거나 공백뿐이면 구독의 길만. 실행 자리의 환경에 `ANTHROPIC_API_KEY` 라는 이름으로 두지 않는다(그 이름은 읽지 않는다) |
| `CLAUDE_RUNNER_LEDGER_PATH` | `/data/claude-runner.sqlite3` | 장부 파일 |
| `CLAUDE_RUNNER_CLAUDE_PATH` | `claude` | `claude` 실행 파일 |
| `CLAUDE_RUNNER_HOST` | `0.0.0.0` | 서버가 듣는 주소(컨테이너 안) |
| `CLAUDE_RUNNER_PORT` | `15200` | 서버가 듣는 포트 — `0` 이면 빈 포트(시작 로그 `-:claude-runner:startup listening port=<실제 포트>`) |
| `CLAUDE_RUNNER_USER_ID` · `CLAUDE_RUNNER_GROUP_ID` | `10001` | root 로 뜬 서버가 내려갈 uid · gid — 0 · 음수 · 정수가 아닌 값이면 뜨지 않는다 |
| `CLAUDE_RUNNER_ANALYSIS_SCHEMA_ARGUMENT` | `on` | `off` 면 분석과 수정에 `--json-schema` 를 주지 않는다(인자가 `chat` 과 같아지고 답은 `result` 글에서 읽는다 — 검증은 같다). 도구를 끈 채로 스키마 인자가 동작하지 않는 `claude` 판이면 끈다 — **실제 `claude` 로 확인하지 못한 가정이다**(토큰을 둔 뒤 실제 분석이나 수정에서 `invalid_answer` 만 나오면 끈다). 없거나 빈 값은 `on`, 그 밖의 값이면 뜨지 않는다. 요청의 몸으로는 바꾸지 못한다 |
| `LOG_REDIS_URL` | (빈 글자) | 로그 중앙 큐(`redis://host[:port]` — 인증 · TLS · DB 번호 없이). 있으면 로그 줄을 표준 출력에 더해 Redis Stream 에도 넣는다(아래 "로그"). 비우면 표준 출력에만 |
| `LOG_STREAM` | `logs` | 로그를 넣을 스트림 이름 |
| `SERVER_NAME` | `claude-runner` | 로그 줄의 가운데 칸(서비스 이름). compose 는 `claude-runner` 로 정해 넘긴다 — 서버의 `.env` 로는 바꾸지 못하고, compose 밖에서 띄울 때만 환경의 값을 읽는다 |
| `BIND_ADDR` | — | compose 만 읽는다 — 포트 15200 을 열 LAN 주소 |

## 실행 · 배포

**토큰은 사용자가 서버의 `.env` 에 직접 둔다** — `claude setup-token` 으로 만든 구독 토큰을 `CLAUDE_CODE_OAUTH_TOKEN=` 에. 저장소 · 문서 · 로그 · 다른 서비스의 설정에 적지 않는다.

```bash
cp .env.example .env   # 서버에서 값을 채운다(BIND_ADDR · 비밀값 둘 · 토큰)
docker compose up -d --build
curl -s http://<BIND_ADDR>:15200/health   # {"status": "ok", …}
```

- 헬스는 토큰이 없으면 503 이다 — **첫 배포 전에 토큰이 서버의 `.env` 에 있어야 한다**(ci-cd 의 배포는 헬스가 200 이어야 성공이다).
- 배포는 ci-cd 가 한다(`.github/workflows/deploy.yml` — main 에 push 하면 접수): `docker build --target test` 로 테스트를 돌린 뒤 `IMAGE_TAG=<sha> docker compose up -d --no-build --no-deps claude-runner` → 헬스. 한 컨테이너라 교체하는 몇 초 동안은 답하지 않는다(무중단 배포 아님 — 장부가 파일 하나이고 동시에 한 건이라 두 자리로 띄우지 않는다).
- 장부는 이름 있는 볼륨 `claude-runner-data` 에 있다.
- compose 의 `init: true` — 1번 프로세스가 init 이라 고아가 된 프로세스를 거두고 정지 신호를 서버에 전한다(`docker stop` 이 10초를 기다리지 않는다).
- PR 검사: `main` 을 향한 PR 을 열거나 새로 push 하거나 PR 의 대상 브랜치를 `main` 으로 바꾸면 `.github/workflows/pr-check.yml` 이 `docker build --target test .` 를 돈다 — 배포 때 ci-cd agent 가 도는 테스트와 같은 명령이다. 모든 PR 에서 돌고(경로 필터 없음), 같은 PR 의 새 push 는 앞선 실행을 취소한다. job 이름 `test` 가 `main` 보호 규칙의 필수 검사 이름이 되므로 바꾸면 규칙도 함께 바꾼다. 검사가 흔들려 빨강이면 그 실행의 "Re-run failed jobs" 로 다시 돌린다.
  - 한계: `pull_request` 는 PR 이 가져온 워크플로 파일로 돈다 — PR 이 `.github/workflows/` 를 바꿨으면 초록을 그대로 믿지 말고 그 변경을 사람이 읽는다(그 PR 이 검사 자체를 바꿨을 수 있다). 병합 뒤 서버의 배포도 같은 테스트를 다시 돌고 실패하면 배포하지 않는다 — 그 테스트가 잡는 결함은 `main` 에 들어가도 운영으로는 가지 않는다.
  - 명령은 배포 때와 같지만 기반 이미지(`python:3.12-slim`)는 러너에서 매번 새로 받는다(서버는 이미지 층의 캐시를 쓴다) — 테스트 단계는 꾸러미를 받지 않는다(표준 라이브러리의 `unittest`). 코드가 그대로인데 검사만 빨강이고 다시 돌려도 빨강이면 기반 이미지의 판이 바뀌었는지부터 본다.
- `main` 의 보호: 저장소의 ruleset `main 보호`가 걸려 있다 — `main` 에는 PR 을 거쳐야 들어가고, 검사 `test`(GitHub Actions 가 낸 것)가 통과해야 병합된다. 승인 리뷰는 요구하지 않고 "브랜치가 최신이어야 함"도 끈다. 검사가 도는 중이거나 빨강인 PR 은 `gh pr merge` 가 거절한다.
  - 저장소 관리자는 우회할 수 있다(`gh pr merge --admin` · 관리자의 직접 push 는 경고만 뜨고 들어간다) — 급할 때의 출구이지 평소의 길이 아니다.
  - 보기: `gh api repos/<owner>/<repo>/rulesets` · 끄기: `gh api -X DELETE repos/<owner>/<repo>/rulesets/<id>`(다시 켜려면 같은 꼴로 새로 만든다). 워크플로 파일을 지울 때는 **규칙을 먼저 끈다** — 반대로 하면 필수 검사가 보고되지 않아 병합이 막힌다.

### 권한의 흐름 — root 로 떠서 서버가 스스로 내려간다

이미지에는 `USER` 가 없다 — 컨테이너와 1번 프로세스(init)는 **root** 다. init 을 일반 사용자로 돌리면 그 init 이 컨테이너의 전체 환경(비밀값 둘 · 토큰)을 쥔 채 `claude` 와 같은 사용자가 되어, `claude` 가 `/proc/1/environ` 에서 그것을 읽는다(실행으로 재현했다). 그래서 서버(`python -m runner`)가 뜨자마자 이 차례로 간다:

1. 환경에서 설정을 읽는다.
2. 장부 폴더를 만들고(없으면) 그 폴더와 있는 장부 파일(`-wal` · `-shm` · `-journal` 포함)의 소유를 내려갈 사용자로 맞춘다 — root 소유로 붙은 볼륨도 쓸 수 있게. 장부 폴더의 경로에 심볼릭 링크가 있으면(실제 경로가 설정한 경로와 다르면) 링크 너머의 것을 내주지 않도록 아무것도 바꾸지 않는다. 맞추지 못하면(링크 포함) 시작 로그 `ledger_owner=unchanged` 한 줄을 내고 뜬다(쓸 수 없으면 헬스가 503).
3. **일반 사용자(`runner`, uid · gid 10001)로 내려간다** — `setgroups([])` → `setgid` → `setuid`(되돌릴 수 없다). 끝난 뒤에도 root 면, 또는 어느 단계든 실패하면 **뜨지 않는다**(포트를 열지 않는다). `HOME` 은 그 사용자의 홈(`/home/runner`)으로 바꾼다 — `claude` 가 넘겨받는다. passwd 에 없는 uid 이거나 홈에 쓸 수 없으면 임시 폴더 뿌리 안에 새로 만든 `claude-home-*` 폴더(0700 · 내려간 사용자의 것 — 다시 뜰 때의 정리가 지우는 `claude-runner-*` 와 다른 이름)를 쓴다.
4. 자기를 **덤프 불가**로 둔다(`prctl(PR_SET_DUMPABLE, 0)`) — 같은 사용자로 도는 `claude` 가 `/proc/<서버>/environ` 을 읽지 못한다(`claude` 는 자기 환경만 읽는다). 걸지 못하면(리눅스가 아님) 뜨되 시작 로그 `-:claude-runner:startup dumpable=unchanged` 한 줄.
5. 그제야 포트를 연다.

결과: init 은 root 라 `runner` 가 못 읽고, 서버는 덤프 불가라 못 읽는다 — 컨테이너 안에서 `claude` 가 읽을 수 있는 다른 프로세스의 환경은 0 이다. root 가 아닌 채로 띄우면(테스트 · 개발) 2 · 3 은 아무것도 하지 않는다.

이것은 단위 테스트가 볼 수 없어 **이미지 검사**로 확인한다(실제 `claude` · 실제 토큰을 쓰지 않는다):

```bash
bash scripts/container-check.sh            # 이 저장소로 이미지를 빌드해 검사하고 자기 것만 지운다
bash scripts/container-check.sh <이미지>    # 주어진 이미지를 검사한다(그 이미지는 지우지 않는다)
```

가짜 값의 환경 · 가짜 `claude` 로 `--init` 컨테이너를 띄우고 `POST /runs` 를 한 번 불러, 일곱 가지를 본다: 가짜 `claude` 가 자기 것 말고 읽을 수 있는 environ 0 · 서버의 uid 가 0 아님 · 1번이 root 소유의 init · `/health` 200 · root 소유 `/data`(tmpfs)에서도 장부를 쓴다 · 좀비 0 · `docker stop` 3초 안.
- `claude` 는 공식 npm 꾸러미 `@anthropic-ai/claude-code` 의 **고정한 판**(Dockerfile 의 `CLAUDE_CODE_VERSION`)을 설치한다.
- 테스트: `python3 -m unittest`(가짜 `claude` 로 돈다 — 실제 `claude` 를 부르지 않는다). 이미지의 test 단계는 일반 사용자(`runner`)로 돈다.

## 도구 없음

`claude` 는 이 고정 인자로 돈다: `-p --output-format <용도> --model <용도> --tools "" --strict-mcp-config --restricted --no-session-persistence --disable-slash-commands --safe-mode`. 옮겨 온 판(`tools/claude-bridge`)이 실제 `claude` 로 잰 방어를 하나도 빼지 않았다.

- 프롬프트는 **표준 입력**으로만 준다 — 인자로 주면 `-` 로 시작하는 글이 옵션으로 읽힌다.
- 프롬프트 앞에 **고정 머리말**(`runner/claude_process.py` 의 `PROMPT_LEAD`)을 붙인다 — 프롬프트의 첫 글자(`!` `/` `-` `#` `@`)가 입력의 첫 글자가 되지 않게. 프롬프트 글 자체는 바꾸지 않는다. 머리말의 문장은 **차단의 겹이 아니다**(글로 뒤집힐 수 있다) — 막는 것은 인자와 환경이다. 실측에 쓴 문장 그대로라 바꾸면 다시 잰다.
- `--tools ""` 는 내장 도구를, `--strict-mcp-config` 는 MCP 를 비운다. `--restricted` 는 사용자 · 프로젝트 · 로컬 설정 파일을 무시하고 작업 폴더 밖의 `@` 첨부를 막는다. `--no-session-persistence` 는 세션 기록을 남기지 않는다. `--disable-slash-commands` 는 `/` 로 시작하는 글을 명령으로 다루지 않는다. `--safe-mode` 는 지시 파일 · 스킬 · 플러그인 · 훅을 끈다.
- `claude` 의 환경은 **허용 목록만**: `PATH` · `HOME` · `LANG` · `LC_ALL`(있으면) + 자격 **하나** — 구독의 길은 설정의 토큰(`CLAUDE_CODE_OAUTH_TOKEN`), API 의 길은 설정의 키(`ANTHROPIC_API_KEY` 라는 이름으로) — + `CLAUDE_CODE_DISABLE_FILE_MENTIONS=1`(`@경로` 첨부를 끈다). 실행 자리의 비밀값 · 실행 자리 자신의 환경에 든 `ANTHROPIC_API_KEY` · `ANTHROPIC_BASE_URL` · `CLAUDE_CONFIG_DIR` 같은 이름은 넘기지 않는다.
- 요청마다 새로 만든 **빈 임시 폴더**에서 돌고 끝나면 지운다(지우기의 실패는 응답을 바꾸지 않는다).
- UTF-8 로 바꿀 수 없는 프롬프트(짝 없는 대리쌍)는 띄우기 전에 422.
- 시간 상한을 넘으면 `claude` 의 **프로세스 그룹**(그것이 띄운 자식 포함)을 끝내고 504. `claude` 의 표준 오류는 버린다(응답 · 로그에 싣지 않는다).

## 알려진 한계

- 응답의 직렬화가 실패하면(마지막 방어선 — 위의 검증이 앞에서 막는다) 500 `internal` 과 `internal_error` 로그 한 줄로 답하지만, 장부는 이미 쓴 뒤라 그 호출은 `succeeded` 로 남는다 — 장부를 고쳐 쓰지 않는다.
- **분석 한 번이 240초, 수정 한 번이 300초까지 채팅을 막는다** — 동시에 한 건이라 분석이 도는 동안의 채팅은 기다리지 않고 429 `busy` 다(대기열 · 우선순위는 두지 않는다). 로드맵은 60초, 실습의 의견은 50초까지 막는다. 채팅은 "잠시 후 다시"를 보고 다시 물으면 되지만, 그 사이에 낸 채점 제안은 backend 가 거절(`busy`)을 저장해 두어 그 시도에서는 다시 부르지 않는다(직접 확정으로 남는다).
- 분석 · 수정의 `--json-schema` 가 도구를 모두 끈 이 판(2.1.331)의 `claude` 에서 `structured_output` 을 채우는지는 실제로 재지 않았다 — 비어 오면 `result` 글에서 읽고, 그래도 안 되면 `CLAUDE_RUNNER_ANALYSIS_SCHEMA_ARGUMENT=off`.

- **실제 `claude` 로 아직 재지 않은 것**(사용자의 토큰이 필요하다): 토큰의 환경 변수 이름(`CLAUDE_CODE_OAUTH_TOKEN`)으로 컨테이너 안에서 로그인되는가 · `--model sonnet` · `--output-format json` 의 `usage` 칸 · 한도에 닿았을 때와 토큰이 만료됐을 때의 출력 · **API 크레딧이 바닥났을 때의 출력**(넘김의 400 + "credit balance is too low" · 402 는 문서의 꼴이다 — 틀린 키의 401 만 11-27 에 실측). 그 전까지의 계약은 가짜 `claude`(`tests/fake_claude.py`)로 고정했다. 도구 없음의 실측은 `tools/claude-bridge` 에서 같은 판(2.1.331)으로 PC 에서 한 것이다 — 컨테이너 안에서 다시 잰다.
- 관리(조직) 정책 설정과 관리 플러그인의 훅은 `--safe-mode` · `--restricted` 로 꺼지지 않는다(도움말). 이 컨테이너에는 둘 다 없다.
- 도구가 없는 모델은 파일 읽기 · 명령 실행을 요구하는 질문에 지어낸 내용을 답할 수 있다(옛 통로에서 관찰).
- 옛 통로에서 가끔 `claude` 가 끝나지 않아 시간 초과가 났다(원인 미확인). 이 서비스는 그 경우 120초 뒤 504 를 주고 자리를 놓는다 — 그 호출도 센다.
- 컨테이너를 멈추면(배포 포함) 도는 중인 호출은 끊긴다. 그 줄은 다시 뜰 때 `interrupted` 로 고쳐 계속 센다.
- `claude` 는 서버와 같은 사용자로 돈다 — 덤프 불가로 서버의 환경은 막지만, 도구 차단이 풀리면 장부 파일은 쓸 수 있다(다른 사용자로 띄우는 것은 다음 후보).
- 장부의 보관 정책이 없다 — 거절된 줄도 계속 쌓인다.
- 연결 상한은 출발지 주소로 센다 — 같은 주소(같은 NAT · 프록시 뒤)의 클라이언트들은 8개를 나눠 쓴다. 여러 주소를 가진 클라이언트는 전체 상한(64)까지 채울 수 있다.
- **주소마다의 상한 8 은 같은 호스트의 호출자를 가르지 못한다** — 호스트 포트(compose 의 `ports`)로 들어온 연결은 도커의 포트 중계 때문에 모두 게이트웨이 주소 하나로 보인다. backend · 어드민이 호스트 포트로 부르면 한 몫(8)을 나눠 쓴다. 같은 도커 네트워크에 붙여 컨테이너 이름으로 부르면 각자의 주소로 보인다 — 어느 쪽으로 부를지는 호출하는 쪽의 조각에서 정한다.
- 사전 검사(있고 실행할 수 있음)를 지난 뒤 띄우기에 실패한 호출(예: 해석기가 없는 실행 파일)은 500 `internal` · `failed` 로 센다 — 실제로 띄웠는지 알 수 없을 때 세는 쪽이 닫힌 쪽이다. 로그는 `요청ID:claude-runner:internal_error path=/runs type=<예외 종류>` 한 줄.
- 장부 폴더의 경로에 심볼릭 링크가 있으면 뜰 때 소유를 맞추지 않는다 — 그 폴더를 runner 가 쓸 수 없으면 헬스가 503 이다.
- 헬스의 쓰기 확인은 되돌리는 트랜잭션이라 디스크가 찬 것은 실제 호출에서야 드러날 수 있다.
- 토큰의 만료를 '만료'로 가르지는 못한다 — 실제 호출의 이어지는 실패(`claude_failing`)로 드러난다(실제 만료의 출력은 재지 않았다). 수는 메모리에만 있어 다시 뜨면 0 이다 — 만료된 채 다시 뜨면 세 번의 실패 뒤에 다시 드러난다. `timeout` 은 세지 않는다(끝나지 않는 `claude` 는 이것으로 드러나지 않는다).
- 사용량은 호출 한 번이 끝난 뒤의 수다 — 구독 자체의 남은 한도는 알 수 없다.
- 장부 파일이 깨졌거나 읽기 · 쓰기를 할 수 없으면 서비스는 뜨지만 헬스가 503 `ledger_unavailable` 이고 모든 호출이 503 이다(닫힌 쪽). 파일을 고치거나 치운 뒤 다시 띄워야 한다(표는 뜰 때만 만든다).
