#!/usr/bin/env bash
# 이미지 검사 — 단위 테스트가 볼 수 없는 것을 실제 컨테이너로 확인한다(실제 claude · 실제 토큰을 쓰지 않는다).
#
#   scripts/container-check.sh            이 저장소로 이미지를 빌드해(태그 claude-runner-check-<무작위>:check) 검사하고 지운다
#   scripts/container-check.sh <이미지>    주어진 이미지를 검사한다(그 이미지는 지우지 않는다)
#
# 컨테이너를 compose 와 같게 --init 으로, 가짜 값의 환경과 가짜 claude(마운트)로 띄우고 POST /runs 를 한 번 부른다.
# 가짜 claude 는 /proc/*/environ 을 전부 읽어 보고 pid · 프로세스 이름 · uid · 읽힘/거부 · 읽혔으면 든 변수의 "이름만"을
# 답으로 돌려준다(값은 싣지 않는다).
#
# 확인하는 것:
#   1. 가짜 claude 자신과 그 자식 말고 environ 이 읽히는 프로세스가 0
#   2. 서버 프로세스(python -m runner)의 uid 가 0 이 아니다
#   3. 1번 프로세스가 init(docker-init · tini)이고 root 소유다
#   4. /health 가 200
#   5. 장부를 서버가 쓸 수 있다 — /data 를 root 소유(0755)의 tmpfs 로 붙여도: 헬스의 ledger_writable · 호출 한 건이 센다
#   6. 호출 뒤 좀비 프로세스가 0
#   7. docker stop 이 3초 안
# 하나라도 어긋나면 무엇이 어긋났는지(읽힌 것은 이름만) 찍고 1 로 끝난다. 자기 컨테이너 · 자기가 빌드한 태그만 지운다.
set -euo pipefail

repository_directory=$(cd "$(dirname "$0")/.." && pwd)
suffix=$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
container_name="claude-runner-check-${suffix}"
work_directory=$(mktemp -d)
built_tag=""
call_secret="check-call-secret-${suffix}"
settings_secret="check-settings-secret-${suffix}"

cleanup() {
  docker rm -f "$container_name" >/dev/null 2>&1 || true
  if [ -n "$built_tag" ]; then
    docker rmi "$built_tag" >/dev/null 2>&1 || true
  fi
  rm -rf "$work_directory"
}
trap cleanup EXIT

if [ $# -ge 1 ]; then
  image="$1"
else
  built_tag="${container_name}:check"
  echo "빌드: $built_tag"
  docker build --quiet --tag "$built_tag" "$repository_directory" >/dev/null
  image="$built_tag"
fi

# --- 가짜 claude: /proc/*/environ 을 훑어 이름만 답한다 ---
fake_claude="$work_directory/fake-claude"
cat > "$fake_claude" <<'FAKE'
#!/usr/bin/env python3
import json
import os
import sys

if not sys.stdin.isatty():
    sys.stdin.buffer.read()


def read_text(path):
    try:
        with open(path, "rb") as source_file:
            return source_file.read()
    except OSError:
        return None


processes = []
for entry in os.listdir("/proc"):
    if not entry.isdigit():
        continue
    process_id = int(entry)
    status = (read_text(f"/proc/{process_id}/status") or b"").decode("utf-8", "replace")
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    process = {
        "pid": process_id,
        "ppid": int(fields.get("PPid", "0").strip() or 0),
        "uid": int(fields.get("Uid", "-1").split()[0]),
        "name": (read_text(f"/proc/{process_id}/comm") or b"?").decode("utf-8", "replace").strip(),
    }
    try:
        with open(f"/proc/{process_id}/environ", "rb") as environment_file:
            content = environment_file.read()
        process["environ"] = "read"
        process["names"] = sorted({item.split(b"=", 1)[0].decode("utf-8", "replace")
                                   for item in content.split(b"\0") if item})
    except PermissionError:
        process["environ"] = "denied"
    except (FileNotFoundError, ProcessLookupError):
        process["environ"] = "gone"
    except OSError as error:
        process["environ"] = type(error).__name__
    processes.append(process)

# 자기 것 = 이 프로세스와 그 자손
own = {os.getpid()}
changed = True
while changed:
    changed = False
    for process in processes:
        if process["ppid"] in own and process["pid"] not in own:
            own.add(process["pid"])
            changed = True
for process in processes:
    process["own"] = process["pid"] in own

report = json.dumps(sorted(processes, key=lambda process: process["pid"]))
sys.stdout.write(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": report,
                             "usage": {"input_tokens": 1, "output_tokens": 1}}))
FAKE
chmod 0755 "$fake_claude"

# --- 컨테이너 안의 프로세스 목록(root 로 exec — 상태 · uid · 이름 · 명령 줄만) ---
process_listing='
import json, os
listing = []
for entry in os.listdir("/proc"):
    if not entry.isdigit() or int(entry) == os.getpid():
        continue
    try:
        status = open(f"/proc/{entry}/status").read()
        command = open(f"/proc/{entry}/cmdline", "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        owner = os.stat(f"/proc/{entry}").st_uid
    except OSError:
        continue
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    listing.append({"pid": int(entry), "name": fields["Name"].strip(), "state": fields["State"].split()[0],
                    "uid": int(fields["Uid"].split()[0]), "owner": owner, "command": command[:120]})
print(json.dumps(listing))
'

echo "띄움: $container_name ($image)"
docker run --detach --init --name "$container_name" \
  --env CLAUDE_RUNNER_SECRET="$call_secret" \
  --env CLAUDE_RUNNER_SETTINGS_SECRET="$settings_secret" \
  --env CLAUDE_CODE_OAUTH_TOKEN="check-token-not-real-${suffix}" \
  --env CLAUDE_RUNNER_LEDGER_PATH=/data/claude-runner.sqlite3 \
  --env CLAUDE_RUNNER_CLAUDE_PATH=/check/claude \
  --mount "type=bind,source=$fake_claude,target=/check/claude,readonly" \
  --mount "type=tmpfs,destination=/data,tmpfs-mode=0755" \
  --publish 127.0.0.1::15200 \
  "$image" >/dev/null

port=""
for _ in $(seq 1 100); do
  port=$(docker port "$container_name" 15200/tcp 2>/dev/null | head -n1 | sed 's/.*://') || true
  if [ -n "$port" ] && curl --silent --max-time 2 --output /dev/null "http://127.0.0.1:$port/health"; then
    break
  fi
  if [ "$(docker inspect --format '{{.State.Running}}' "$container_name")" != "true" ]; then
    echo "컨테이너가 떠 있지 않다 — 로그 끝:"; docker logs --tail 20 "$container_name" 2>&1 | sed 's/^/  /'
    exit 1
  fi
  sleep 0.2
done

curl --silent --max-time 5 --output "$work_directory/health.json" --write-out '%{http_code}' \
  "http://127.0.0.1:$port/health" > "$work_directory/health.status" || echo 000 > "$work_directory/health.status"
curl --silent --max-time 60 --output "$work_directory/runs.json" --write-out '%{http_code}' \
  --header "X-Claude-Runner-Secret: $call_secret" --header "Content-Type: application/json" \
  --data '{"purpose": "chat", "prompt": "container check", "request_id": "container-check"}' \
  "http://127.0.0.1:$port/runs" > "$work_directory/runs.status" || echo 000 > "$work_directory/runs.status"
curl --silent --max-time 5 --output "$work_directory/usage.json" \
  --header "X-Claude-Runner-Settings-Secret: $settings_secret" "http://127.0.0.1:$port/usage" || true
sleep 1
docker exec "$container_name" python3 -c "$process_listing" > "$work_directory/processes.json"

# /runs 가 claude 를 띄우지 못했으면 같은 훑기를 서버의 uid 로 exec 해 본다 — 무엇이 읽히는지는 알린다(검사는 실패)
server_uid=$(python3 -c '
import json, sys
listing = json.load(open(sys.argv[1]))
servers = [process for process in listing if process["name"].startswith("python") and "-m runner" in process["command"]]
print(servers[0]["uid"] if servers else "")' "$work_directory/processes.json")
if [ "$(cat "$work_directory/runs.status")" != "200" ] && [ -n "$server_uid" ]; then
  docker exec --user "$server_uid" "$container_name" /check/claude < /dev/null > "$work_directory/fallback.json" || true
fi

stop_started=$(date +%s.%N)
docker stop --time 10 "$container_name" >/dev/null
stop_ended=$(date +%s.%N)

python3 - "$work_directory" "$stop_started" "$stop_ended" <<'EVALUATE'
import json
import os
import sys

work_directory, stop_started, stop_ended = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
problems = []


def load(name):
    path = os.path.join(work_directory, name)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    with open(path, encoding="utf-8") as source_file:
        text = source_file.read()
    try:
        return json.loads(text)
    except ValueError:
        return text


def status(name):
    return open(os.path.join(work_directory, name)).read().strip()


health, runs, usage, listing = load("health.json"), load("runs.json"), load("usage.json"), load("processes.json") or []

# 4 · 5. 헬스와 장부
if status("health.status") != "200":
    problems.append(f"/health 가 200 이 아니다: {status('health.status')} {health}")
if not (isinstance(health, dict) and health.get("ledger_writable") is True):
    problems.append(f"장부를 쓸 수 없다(root 소유 /data): {health}")

# 1. 가짜 claude 가 본 environ
report, source = None, "/runs 로 띄운 가짜 claude"
if status("runs.status") == "200" and isinstance(runs, dict):
    report = json.loads(runs["data"]["text"])
else:
    problems.append(f"/runs 가 200 이 아니다: {status('runs.status')} {runs}")
    fallback = load("fallback.json")
    if isinstance(fallback, dict):
        report, source = json.loads(fallback["result"]), "서버의 uid 로 exec 한 가짜 claude(/runs 가 띄우지 못해 대신)"
if report is None:
    problems.append("가짜 claude 의 보고가 없다 — environ 을 보지 못했다")
else:
    print(f"environ 훑기 ({source}):")
    for process in report:
        mark = "자기" if process["own"] else "    "
        names = " ".join(process.get("names", []))
        print(f"  {mark} pid={process['pid']} name={process['name']} uid={process['uid']} environ={process['environ']}"
              + (f" 이름=[{names}]" if names else ""))
    readable = [process for process in report if process["environ"] == "read" and not process["own"]]
    for process in readable:
        problems.append(f"다른 프로세스의 environ 이 읽힌다: pid={process['pid']} name={process['name']} "
                        f"uid={process['uid']} 이름={process.get('names')}")

# 5. 호출 한 건이 장부에 세어졌다
if status("runs.status") == "200":
    today = usage.get("data", {}).get("total", {}).get("today") if isinstance(usage, dict) else None
    if today != 1:
        problems.append(f"호출 한 건이 장부에 세어지지 않았다: today={today}")

# 2 · 3 · 6. 프로세스
# 1번(init)의 명령 줄에도 "-m runner" 가 있다 — 해석기 프로세스만 서버로 본다
servers = [process for process in listing if process["name"].startswith("python") and "-m runner" in process["command"]]
if not servers:
    problems.append("서버 프로세스(python -m runner)를 찾지 못했다")
for process in servers:
    if process["uid"] == 0:
        problems.append(f"서버 프로세스가 root 로 돈다: pid={process['pid']}")
first = [process for process in listing if process["pid"] == 1]
if not first:
    problems.append("1번 프로세스를 보지 못했다")
else:
    if first[0]["name"] not in ("docker-init", "tini"):
        problems.append(f"1번 프로세스가 init 이 아니다: {first[0]['name']}")
    if first[0]["uid"] != 0 or first[0]["owner"] != 0:
        problems.append(f"1번 프로세스가 root 소유가 아니다: uid={first[0]['uid']} 소유={first[0]['owner']}")
zombies = [process for process in listing if process["state"] == "Z"]
if zombies:
    problems.append(f"좀비 프로세스: {[(process['pid'], process['name']) for process in zombies]}")
print("프로세스:")
for process in listing:
    print(f"  pid={process['pid']} name={process['name']} state={process['state']} uid={process['uid']} "
          f"소유={process['owner']}")

# 7. 멈춤
stop_seconds = stop_ended - stop_started
print(f"docker stop: {stop_seconds:.1f}초")
if stop_seconds >= 3:
    problems.append(f"docker stop 이 3초를 넘었다: {stop_seconds:.1f}초")

if problems:
    print("검사 실패:")
    for problem in problems:
        print(f"  - {problem}")
    sys.exit(1)
print("검사 통과")
EVALUATE
