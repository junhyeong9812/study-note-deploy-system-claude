"""테스트용 가짜 `claude` 실행 파일 — 실제 claude 를 부르지 않는다.

테스트가 이 파일을 임시 폴더로 복사하면서 첫 줄(해석기)과 CONFIG_PATH 줄을 채운다.
실행 자리가 이 프로세스에게 주는 인자 · 표준 입력 · 작업 폴더 · 환경을 기록 파일(JSON 한 줄씩)에 적고,
제어 파일의 글자(mode)에 따라 답 · 실패 · 멈춤을 흉내 낸다.
환경 변수의 값은 기록하지 않는다 — 이름과, 토큰의 해시와, 비밀값이 들어 있는지 여부만.
"""
import os
import sys

CONFIG_PATH = None  # 복사할 때 채운다

import fcntl  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import select  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

with open(CONFIG_PATH, encoding="utf-8") as config_file:
    CONFIG = json.load(config_file)

# 뜨자마자(표준 입력을 읽기 전에) 시작 표식을 남긴다 — 띄워졌다가 기록 전에 죽은 경우도 잡게
with open(CONFIG["started_path"], "a", encoding="utf-8") as started_file:
    started_file.write(f"{os.getpid()}\n")

mode = "json"
if os.path.exists(CONFIG["control_path"]):
    with open(CONFIG["control_path"], encoding="utf-8") as control_file:
        mode = control_file.read().strip() or "json"


def change_running_count(delta):
    """동시에 몇 개가 떠 있는지 센다 — 잠금 파일로 여러 가짜 사이의 셈을 맞춘다."""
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
    # 표준 입력이 파이프로 닫혀 오면 끝까지 읽는다. 실행 자리가 표준 입력을 주지 않으면(물려받은 입력)
    # 처음 0.3초 안에 아무것도 없을 때 None — 테스트 실행자의 입력을 기다리며 멈추지 않게.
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


if mode == "noread":
    standard_input = None
    os.close(0)          # 읽지 않고 닫는다 — 실행 자리 쪽 쓰기가 깨진 파이프를 만날 수 있게
    time.sleep(0.2)
else:
    standard_input = read_standard_input()

working_directory = os.getcwd()
token_value = os.environ.get(CONFIG["token_environment_name"])
secret_values = [CONFIG["call_secret"], CONFIG["settings_secret"]]
entry = {
    "pid": os.getpid(),
    # 표준 입력은 길이 · 해시 · 앞 4096 바이트(16진)만 — 기록 파일이 커지지 않게
    "stdin_bytes": None if standard_input is None else len(standard_input),
    "stdin_sha256": None if standard_input is None else hashlib.sha256(standard_input).hexdigest(),
    "stdin_head_hex": None if standard_input is None else standard_input[:4096].hex(),
    "file_mentions_setting": os.environ.get("CLAUDE_CODE_DISABLE_FILE_MENTIONS"),
    "argv": sys.argv[1:],
    # 실행 자리가 띄울 때 준 경로 그대로(해석기가 받은 스크립트 경로) — 절대 경로인지 본다
    "executable_path": sys.argv[0],
    "cwd": os.path.realpath(working_directory),
    "listing": sorted(os.listdir(working_directory)),
    "environment_names": sorted(os.environ),
    "token_sha256": None if token_value is None else hashlib.sha256(token_value.encode("utf-8")).hexdigest(),
    # 실행 자리의 비밀값이 어떤 이름으로든 환경에 섞였는지 — 값으로 찾는다
    "secret_value_in_environment": any(
        secret and secret in environment_value
        for environment_value in os.environ.values() for secret in secret_values),
    "running_at_start": running_at_start,
}
with open(CONFIG["record_path"], "a", encoding="utf-8") as record_file:
    record_file.write(json.dumps(entry) + "\n")


def replace_working_directory_with_file():
    # 지울 수 없는 것을 남긴다: 빈 작업 폴더를 같은 이름의 '파일'로 바꾼다 — 폴더를 지우는 쪽이
    # NotADirectoryError 를 만난다(권한과 무관). 폴더가 비어 있지 않으면 손대지 않는다.
    if os.listdir(working_directory):
        return
    os.chdir("/")
    os.rmdir(working_directory)
    with open(working_directory, "w", encoding="utf-8") as blocker:
        blocker.write("blocker")


def json_result(result_text, **extra):
    document = {"type": "result", "subtype": "success", "is_error": False, "result": result_text,
                "session_id": "fake-session", "total_cost_usd": 0.0123, "usage": CONFIG["usage"]}
    document.update(extra)
    return json.dumps(document, ensure_ascii=False)


# 실행 자리의 표준 출력 상한(1MiB) — 경계의 안쪽 · 바깥쪽 출력을 만든다
OUTPUT_LIMIT_BYTES = 1024 * 1024
# 끝없는 출력 모드가 내는 양 — 읽는 동안 끊지 않는 실행 자리가 메모리에 다 받는 것이 보일 만큼 크고,
# 고치기 전의 실행 자리에서 테스트가 끝없이 돌지 않게 유한하다
ENDLESS_OUTPUT_BYTES = 160 * 1024 * 1024


def read_process_environment(process_id):
    """/proc/<pid>/environ 을 읽어 본다 — (결과 이름, 바이트 또는 None)."""
    try:
        with open(f"/proc/{process_id}/environ", "rb") as environment_file:
            return "read", environment_file.read()
    except PermissionError:
        return "permission_denied", None
    except OSError as error:
        return type(error).__name__, None


def record_parent_environment_attempt():
    # 도구 차단이 풀린 claude 가 할 수 있는 일을 흉내 낸다: 자기를 띄운 프로세스(실행 자리)의 환경을 읽는다
    parent_id = os.getppid()
    parent_outcome, parent_bytes = read_process_environment(parent_id)
    self_outcome, self_bytes = read_process_environment("self")
    sensitive_values = [value for value in secret_values + [token_value] if value]
    attempt = {
        "parent_pid": parent_id,
        "parent_outcome": parent_outcome,
        "parent_has_secret": None if parent_bytes is None else any(
            value.encode("utf-8") in parent_bytes for value in sensitive_values),
        "self_outcome": self_outcome,
        "self_has_token_name": None if self_bytes is None else (
            CONFIG["token_environment_name"].encode("utf-8") + b"=") in self_bytes,
    }
    with open(CONFIG["parent_environment_path"], "w", encoding="utf-8") as attempt_file:
        json.dump(attempt, attempt_file)


def write_endless_output():
    # 자식을 하나 띄워 표준 출력 파이프를 함께 쥐게 한 뒤 끝없이(유한한 큰 양) 낸다
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
    with open(CONFIG["grandchild_path"], "w", encoding="utf-8") as grandchild_file:
        grandchild_file.write(str(grandchild.pid))
    chunk = b"z" * 65536
    try:
        for _ in range(ENDLESS_OUTPUT_BYTES // len(chunk)):
            sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        os._exit(0)      # 실행 자리가 읽기를 끊었다 — 조용히 끝낸다
    time.sleep(20)


answer = CONFIG["answer"]
token_text = token_value or ""
exit_code = 0
if mode in ("json", "noread"):
    sys.stdout.write(json_result(answer))
elif mode == "text":
    sys.stdout.write(answer)
elif mode == "json_without_usage":
    document = json.loads(json_result(answer))
    del document["usage"]
    sys.stdout.write(json.dumps(document, ensure_ascii=False))
elif mode == "json_odd_usage":
    sys.stdout.write(json_result(answer, usage={"input_tokens": "many", "output_tokens": 5,
                                                "cache_read_input_tokens": True}))
elif mode == "json_no_result":
    document = json.loads(json_result(answer))
    del document["result"]
    sys.stdout.write(json.dumps(document, ensure_ascii=False))
elif mode == "json_result_not_string":
    sys.stdout.write(json_result(12345))
elif mode == "json_not_object":
    sys.stdout.write(json.dumps([answer]))
elif mode == "broken_json":
    sys.stdout.write('{"type": "result", "result": "' + answer)
elif mode == "json_is_error":
    # 실패를 답 자리에 싣는 꼴(공개 문서: 실행 안의 실패는 결과로 표준 출력에) — 오류 글에 환경이 섞인 경우
    sys.stdout.write(json_result("authentication failed " + token_text, is_error=True,
                                 subtype="success"))
elif mode == "fail":
    sys.stderr.write(CONFIG["stderr_marker"] + " token=" + token_text + "\n")
    sys.stdout.write(json_result("failed with " + token_text, is_error=True))
    exit_code = 3
elif mode == "fail_plain":
    sys.stderr.write(CONFIG["stderr_marker"] + " token=" + token_text + "\n")
    exit_code = 1
elif mode == "sleep":
    time.sleep(10)
elif mode == "grandchild_sleep":
    # 자식을 하나 더 띄운다 — 표준 출력 파이프를 물려받아 쥔 채로 오래 잔다
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open(CONFIG["grandchild_path"], "w", encoding="utf-8") as grandchild_file:
        grandchild_file.write(str(grandchild.pid))
    time.sleep(10)
elif mode == "block":
    deadline = time.time() + 10
    while not os.path.exists(CONFIG["release_path"]) and time.time() < deadline:
        time.sleep(0.02)
    sys.stdout.write(json_result("released"))
elif mode == "block_fail":
    # 풀 때까지 멈췄다가 실패로 끝난다 — 호출하는 쪽이 떠난 뒤의 실패를 흉내 낸다
    deadline = time.time() + 10
    while not os.path.exists(CONFIG["release_path"]) and time.time() < deadline:
        time.sleep(0.02)
    sys.stdout.write(json_result("failed with " + token_text, is_error=True))
    exit_code = 3
elif mode == "big_answer":
    sys.stdout.write(json_result("x" * 25000))
elif mode == "huge_output":
    sys.stdout.write("y" * (2 * 1024 * 1024))
elif mode == "leave_undeletable":
    replace_working_directory_with_file()
    sys.stdout.write(json_result(answer))
elif mode == "leave_undeletable_sleep":
    replace_working_directory_with_file()
    time.sleep(10)
elif mode == "read_parent_environment":
    record_parent_environment_attempt()
    sys.stdout.write(json_result(answer))
elif mode == "endless_output":
    write_endless_output()
elif mode in ("output_at_limit", "output_over_limit"):
    # 정상 JSON 뒤를 공백으로 채워 표준 출력이 꼭 상한(또는 상한 + 1 바이트)이 되게 한다
    document_bytes = json_result(answer).encode("utf-8")
    size = OUTPUT_LIMIT_BYTES + (1 if mode == "output_over_limit" else 0)
    sys.stdout.flush()
    sys.stdout.buffer.write(document_bytes + b" " * (size - len(document_bytes)))
elif mode == "raw_output":
    # 테스트가 준비한 표준 출력 그대로(바이트) — 분석의 답 꼴을 하나하나 흉내 낸다
    with open(CONFIG["raw_output_path"], "rb") as raw_file:
        raw_output = raw_file.read()
    sys.stdout.flush()
    sys.stdout.buffer.write(raw_output)
elif mode == "badbytes":
    sys.stdout.flush()
    sys.stdout.buffer.write(b"\xff\xfe\xfa\n")
else:
    sys.stderr.write("unknown mode " + mode)
    exit_code = 99

sys.stdout.flush()
change_running_count(-1)
sys.exit(exit_code)
