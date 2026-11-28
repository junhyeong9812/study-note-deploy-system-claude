"""root 로 뜬 서버가 포트를 열기 전에 일반 사용자로 내려간다 — 되돌릴 수 없게.

컨테이너와 1번 프로세스(init)는 root 로 둔다: init 이 일반 사용자로 돌면 같은 사용자의 claude 가 /proc/1/environ 에서
비밀값과 토큰을 읽는다. root 가 아니면(테스트 · 개발) 아무것도 바꾸지 않는다.
"""
import os
import pwd
import tempfile

LEDGER_FILE_SUFFIXES = ("", "-wal", "-shm", "-journal")


class PrivilegeDropFailed(Exception):
    pass


def refuse_root_identity(user_id, group_id):
    if user_id <= 0 or group_id <= 0:
        raise ValueError("내려갈 uid · gid 는 1 이상이어야 한다")


def drop_privileges(user_id, group_id):
    """보조 그룹 → 그룹 → 사용자의 차례로 내려간다(사용자를 먼저 바꾸면 그룹을 바꿀 권한이 없다). 실패는 그대로 올린다."""
    refuse_root_identity(user_id, group_id)
    if os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(group_id)
    os.setuid(user_id)       # root 가 부르면 실제 · 유효 · 저장 uid 를 모두 바꾼다 — 되돌릴 수 없다
    if os.getuid() == 0 or os.geteuid() == 0:
        raise PrivilegeDropFailed("setuid 뒤에도 root 다")


def own_ledger_directory(ledger_path, user_id, group_id):
    """장부 폴더를 만들고(없으면) 그 폴더와 있는 장부 파일의 소유를 내려갈 사용자로 — root 가 붙인 볼륨도 쓸 수 있게."""
    refuse_root_identity(user_id, group_id)
    if os.geteuid() != 0:
        return
    directory = os.path.dirname(os.path.abspath(ledger_path))
    # 경로에 링크가 있으면 root 가 링크 너머의 것을 내줄 수 있다 — 아무것도 바꾸지 않고 알린다(main 이 한 줄 찍고 뜬다)
    if os.path.realpath(directory) != directory:
        raise OSError("장부 폴더의 경로에 심볼릭 링크가 있다 — 소유를 맞추지 않는다")
    os.makedirs(directory, exist_ok=True)
    os.chown(directory, user_id, group_id, follow_symlinks=False)
    for suffix in LEDGER_FILE_SUFFIXES:
        path = ledger_path + suffix
        if os.path.lexists(path):
            os.chown(path, user_id, group_id, follow_symlinks=False)


def home_directory(user_id):
    """그 사용자의 홈(passwd) — 없거나 쓸 수 없으면 임시 폴더 뿌리 안에 새로 만든 0700 폴더.

    내려간 뒤에 부른다 — 새 폴더는 내려간 사용자의 것이다. claude 가 HOME 을 넘겨받는다.
    접두를 claude-runner- 로 하지 않는다(다시 뜰 때 남은 작업 폴더로 보고 지운다).
    """
    try:
        home = pwd.getpwuid(user_id).pw_dir
    except KeyError:
        home = None
    if home and os.path.isdir(home) and os.access(home, os.W_OK):
        return home
    return tempfile.mkdtemp(prefix="claude-home-")
