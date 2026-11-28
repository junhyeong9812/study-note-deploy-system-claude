"""테스트용 가짜 `claude` — API 의 길(환경에 ANTHROPIC_API_KEY)과 구독의 길(CLAUDE_CODE_OAUTH_TOKEN)을 따로 흉내 낸다.

실제 claude 를 부르지 않는다. 테스트가 이 파일을 임시 폴더로 복사하면서 첫 줄(해석기)과 CONFIG_PATH 줄을 채운다.
제어 파일(JSON)의 `api` · `subscription` 칸이 그 길의 자식이 할 일을 정한다(없으면 성공):
  {"stdout": 표준 출력에 낼 글, "exit": 종료 코드, "stderr": 표준 오류에 낼 글, "sleep": 초,
   "block": 풀림 파일이 생길 때까지 멈춤, "huge": 낼 바이트 수,
   "grandchild": 초 — 같은 프로세스 그룹에 그만큼 사는 손자를 남긴다(표준 입출력은 쥐지 않는다 · pid 는 grandchild_path)}
기록의 `grandchild_alive_at_start` 는 이 자식이 뜬 때 앞서 남은 손자(grandchild_path)가 살아 있었는가다.
글 안의 `{KEY}` · `{TOKEN}` 은 그 자식의 환경에 든 실제 값으로 바뀐다(나쁜 자식이 자격을 되뱉는 흉내).
환경 변수의 값은 기록하지 않는다 — 이름 · 해시 · 어느 이름에 키/토큰의 값이 들었는지만.
"""
import os
import sys

CONFIG_PATH = None  # 복사할 때 채운다

import fcntl  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import select  # noqa: E402
import time  # noqa: E402

with open(CONFIG_PATH, encoding="utf-8") as config_file:
    CONFIG = json.load(config_file)

with open(CONFIG["started_path"], "a", encoding="utf-8") as started_file:
    started_file.write(f"{os.getpid()}\n")

API_KEY_NAME = "ANTHROPIC_API_KEY"
TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
key_value = os.environ.get(API_KEY_NAME)
token_value = os.environ.get(TOKEN_NAME)
if key_value is not None and token_value is not None:
    path = "both"
elif key_value is not None:
    path = "api"
elif token_value is not None:
    path = "subscription"
else:
    path = "none"

control = {}
if os.path.exists(CONFIG["control_path"]):
    with open(CONFIG["control_path"], encoding="utf-8") as control_file:
        control = json.load(control_file)
# 둘 다 든 자식은 API 의 길로 다룬다 — 테스트는 path 가 both 인 기록이 없음을 본다
behaviour = control.get("api" if path in ("api", "both") else "subscription") or {}


def change_running_count(delta):
    with open(CONFIG["running_lock_path"], "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            count = 0
            if os.path.exists(CONFIG["running_count_path"]):
                with open(CONFIG["running_count_path"], encoding="utf-8") as count_file:
                    count = int(count_file.read().strip() or "0")
            count += delta
            with open(CONFIG["running_count_path"], "w", encoding="utf-8") as count_file:
                count_file.write(str(count))
            return count
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


running_at_start = change_running_count(+1)


def read_standard_input():
    chunks = []
    wait_seconds = 0.3
    while True:
        readable, _, _ = select.select([0], [], [], wait_seconds)
        if not readable:
            return None if not chunks else b"".join(chunks)
        chunk = os.read(0, 65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        wait_seconds = 3


def sha256_or_none(value):
    return None if value is None else hashlib.sha256(value.encode("utf-8")).hexdigest()


def names_holding(value):
    # 그 값이 어느 이름의 값 안에 들었는가 — 이름을 바꿔 넘긴 것도 잡는다
    return sorted(name for name, environment_value in os.environ.items() if value and value in environment_value)


def grandchild_alive():
    # 앞서 뜬 자식이 남긴 손자가 아직 사는가 — 끝났거나 거두기만 남은(Z) 것은 살아 있지 않다
    try:
        with open(CONFIG["grandchild_path"], encoding="utf-8") as grandchild_file:
            grandchild_id = int(grandchild_file.read())
        with open(f"/proc/{grandchild_id}/stat", encoding="utf-8") as stat_file:
            return stat_file.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, ValueError):
        return False


grandchild_alive_at_start = grandchild_alive()
standard_input = read_standard_input()
entry = {
    "pid": os.getpid(),
    "path": path,
    "argv": sys.argv[1:],
    "cwd": os.path.realpath(os.getcwd()),
    "listing": sorted(os.listdir(os.getcwd())),
    "environment_names": sorted(os.environ),
    "api_key_sha256": sha256_or_none(key_value),
    "token_sha256": sha256_or_none(token_value),
    "names_holding_configured_key": names_holding(CONFIG["api_key"]),
    "names_holding_configured_token": names_holding(CONFIG["token"]),
    "secret_value_in_environment": any(
        secret and secret in environment_value
        for environment_value in os.environ.values() for secret in (CONFIG["call_secret"], CONFIG["settings_secret"])),
    "stdin_sha256": None if standard_input is None else hashlib.sha256(standard_input).hexdigest(),
    "file_mentions_setting": os.environ.get("CLAUDE_CODE_DISABLE_FILE_MENTIONS"),
    "running_at_start": running_at_start,
    "grandchild_alive_at_start": grandchild_alive_at_start,
}
with open(CONFIG["record_path"], "a", encoding="utf-8") as record_file:
    record_file.write(json.dumps(entry) + "\n")


def fill(text):
    return text.replace("{KEY}", key_value or "").replace("{TOKEN}", token_value or "")


def success_document():
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": CONFIG["answers"].get(path, "answer from " + path),
                       "session_id": "fake-session", "total_cost_usd": 0.003, "usage": CONFIG["usage"]},
                      ensure_ascii=False)


if behaviour.get("grandchild"):
    import subprocess  # noqa: E402
    grandchild = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({behaviour['grandchild']})"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  close_fds=True)
    with open(CONFIG["grandchild_path"], "w", encoding="utf-8") as grandchild_file:
        grandchild_file.write(str(grandchild.pid))
if behaviour.get("block"):
    deadline = time.time() + 10
    while not os.path.exists(CONFIG["release_path"]) and time.time() < deadline:
        time.sleep(0.02)
if behaviour.get("sleep"):
    time.sleep(behaviour["sleep"])
if behaviour.get("stderr"):
    sys.stderr.write(fill(behaviour["stderr"]))
    sys.stderr.flush()
sys.stdout.flush()
if behaviour.get("huge"):
    sys.stdout.buffer.write(b"y" * behaviour["huge"])
elif "stdout" in behaviour:
    sys.stdout.buffer.write(fill(behaviour["stdout"]).encode("utf-8"))
else:
    sys.stdout.buffer.write(success_document().encode("utf-8"))
sys.stdout.flush()
change_running_count(-1)
sys.exit(behaviour.get("exit", 0))
