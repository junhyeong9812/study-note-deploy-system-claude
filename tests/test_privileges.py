"""컨테이너는 root 로 뜨고, 서버가 스스로 일반 사용자로 내려간다 — 포트를 열기 전에, 되돌릴 수 없게.

`runner.privileges`:
- `drop_privileges(user_id, group_id)` — root 이면 `os.setgroups([])` → `os.setgid(group_id)` → `os.setuid(user_id)` 의
  차례로 부르고, 끝난 뒤 uid · euid 가 0 이면 `PrivilegeDropFailed`. root 가 아니면(테스트 · 개발) 아무것도 바꾸지 않는다.
  0 은 받지 않는다(ValueError — 아무것도 부르지 않고).
- `own_ledger_directory(ledger_path, user_id, group_id)` — root 이면 장부 폴더를 만들고(없으면) 그 폴더와 장부 파일
  (곁의 -wal · -shm · -journal 포함, 있는 것만)의 소유를 내려갈 사용자로 바꾼다. root 가 아니면 아무것도 하지 않는다.

`runner.__main__.main()` 의 차례: 설정 읽기 → 장부 폴더의 소유 맞추기 → 내려놓기 → 덤프 불가 → 서버 만들기(포트를 엶).
내려갈 uid/gid 는 설정 `run_as_user_id` · `run_as_group_id`(환경 `CLAUDE_RUNNER_USER_ID` · `CLAUDE_RUNNER_GROUP_ID`,
기본 10001 — 0 · 정수가 아닌 값은 ValueError).

root 로 실제로 내려가 보는 일은 단위 테스트가 하지 않는다 — os 의 함수를 가짜로 바꿔 부른 차례를 기록한다.
실제 컨테이너에서의 확인은 scripts/container-check.sh.
"""
import importlib
import os
import shutil
import tempfile
import unittest
from unittest import mock

from runner.config import RunnerConfig

RUN_AS_ID = 10001


def privileges_module():
    # 모듈이 없으면 테스트마다 분명한 ModuleNotFoundError 로 — 다른 테스트 모듈의 적재를 막지 않게 안에서 부른다
    return importlib.import_module("runner.privileges")


class FakeIdentity:
    """os 의 사용자 · 그룹 함수를 대신한다 — 부른 차례를 기록하고, setuid/setgid 가 '지금의 id' 를 바꾼다."""

    def __init__(self, user_id, group_id=None, setuid_changes_identity=True, failing_call=None):
        self.user_id = user_id
        self.group_id = user_id if group_id is None else group_id
        self.setuid_changes_identity = setuid_changes_identity
        self.failing_call = failing_call
        self.calls = []

    def record(self, name, argument):
        self.calls.append((name, argument))
        if name == self.failing_call:
            raise PermissionError(f"{name} refused by test")

    def setgroups(self, groups):
        self.record("setgroups", list(groups))

    def setgid(self, group_id):
        self.record("setgid", group_id)
        self.group_id = group_id

    def setuid(self, user_id):
        self.record("setuid", user_id)
        if self.setuid_changes_identity:
            self.user_id = user_id

    def patches(self):
        return [
            mock.patch.object(os, "setgroups", self.setgroups),
            mock.patch.object(os, "setgid", self.setgid),
            mock.patch.object(os, "setuid", self.setuid),
            mock.patch.object(os, "setresgid", lambda real, effective, saved: self.setgid(real), create=True),
            mock.patch.object(os, "setresuid", lambda real, effective, saved: self.setuid(real), create=True),
            mock.patch.object(os, "getuid", lambda: self.user_id),
            mock.patch.object(os, "geteuid", lambda: self.user_id),
            mock.patch.object(os, "getgid", lambda: self.group_id),
            mock.patch.object(os, "getegid", lambda: self.group_id),
        ]

    def __enter__(self):
        self.active = self.patches()
        for patch in self.active:
            patch.start()
        return self

    def __exit__(self, *exception_information):
        for patch in reversed(self.active):
            patch.stop()

    def identity_calls(self):
        # setresuid/setresgid 로 불렀어도 같은 이름으로 기록된다
        return [name for name, _ in self.calls]


class DropPrivilegesTest(unittest.TestCase):
    def test_root_drops_supplementary_groups_then_group_then_user(self):
        with FakeIdentity(user_id=0) as identity:
            privileges_module().drop_privileges(RUN_AS_ID, RUN_AS_ID)
        self.assertEqual(identity.calls, [("setgroups", []), ("setgid", RUN_AS_ID), ("setuid", RUN_AS_ID)],
                         "내려놓는 차례가 setgroups([]) → setgid → setuid 가 아니다(setuid 를 먼저 하면 그룹을 못 바꾼다)")
        self.assertEqual((identity.user_id, identity.group_id), (RUN_AS_ID, RUN_AS_ID))

    def test_still_root_after_dropping_is_an_error(self):
        module = privileges_module()
        with FakeIdentity(user_id=0, setuid_changes_identity=False):
            with self.assertRaises(module.PrivilegeDropFailed, msg="내려가지 못했는데 그대로 진행했다"):
                module.drop_privileges(RUN_AS_ID, RUN_AS_ID)

    def test_failure_of_an_earlier_step_stops_before_setuid(self):
        for failing_call in ("setgroups", "setgid"):
            with self.subTest(failing_call=failing_call):
                with FakeIdentity(user_id=0, failing_call=failing_call) as identity:
                    with self.assertRaises(PermissionError, msg=f"{failing_call} 의 실패를 삼켰다"):
                        privileges_module().drop_privileges(RUN_AS_ID, RUN_AS_ID)
                self.assertNotIn("setuid", identity.identity_calls(), f"{failing_call} 가 실패했는데 setuid 까지 갔다")

    def test_non_root_start_changes_nothing(self):
        with FakeIdentity(user_id=1000) as identity:
            privileges_module().drop_privileges(RUN_AS_ID, RUN_AS_ID)
        self.assertEqual(identity.calls, [], "root 가 아닌데 사용자 · 그룹을 바꾸려 했다")

    def test_zero_is_refused_without_any_call(self):
        for user_id, group_id in ((0, RUN_AS_ID), (RUN_AS_ID, 0)):
            with self.subTest(user_id=user_id, group_id=group_id):
                with FakeIdentity(user_id=0) as identity:
                    with self.assertRaises(ValueError):
                        privileges_module().drop_privileges(user_id, group_id)
                self.assertEqual(identity.calls, [], "0 으로 내려가려 했다")


class OwnLedgerDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="ledger-owner-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.ledger_directory = os.path.join(self.root, "data")
        self.ledger_path = os.path.join(self.ledger_directory, "claude-runner.sqlite3")
        self.chown_calls = []

    def run_as(self, user_id):
        with mock.patch.object(os, "geteuid", lambda: user_id), mock.patch.object(os, "getuid", lambda: user_id), \
                mock.patch.object(os, "chown", lambda path, owner, group, **keywords:
                                  self.chown_calls.append((os.path.realpath(path), owner, group))):
            privileges_module().own_ledger_directory(self.ledger_path, RUN_AS_ID, RUN_AS_ID)

    def test_root_creates_the_directory_and_gives_it_to_the_run_user(self):
        self.run_as(0)
        self.assertTrue(os.path.isdir(self.ledger_directory), "장부 폴더를 만들지 않았다")
        self.assertIn((self.ledger_directory, RUN_AS_ID, RUN_AS_ID), self.chown_calls,
                      f"장부 폴더의 소유를 내려갈 사용자로 바꾸지 않았다: {self.chown_calls}")

    def test_root_gives_existing_ledger_files_to_the_run_user(self):
        os.mkdir(self.ledger_directory)
        existing = [self.ledger_path, self.ledger_path + "-wal", self.ledger_path + "-journal"]
        for path in existing:
            open(path, "w").close()
        self.run_as(0)
        owned = {path for path, owner, group in self.chown_calls if (owner, group) == (RUN_AS_ID, RUN_AS_ID)}
        for path in [self.ledger_directory, *existing]:
            self.assertIn(path, owned, f"{os.path.basename(path)} 의 소유를 바꾸지 않았다(root 가 만든 장부를 못 쓴다)")
        self.assertNotIn(self.ledger_path + "-shm", owned, "없는 파일의 소유를 바꾸려 했다")

    def test_non_root_changes_no_owner(self):
        os.mkdir(self.ledger_directory)
        self.run_as(1000)
        self.assertEqual(self.chown_calls, [], "root 가 아닌데 소유를 바꾸려 했다")


class OwnLedgerDirectoryThroughSymlinkTest(unittest.TestCase):
    """장부 폴더의 실제 경로(realpath)가 설정한 경로와 다르면(중간 또는 폴더 자신이 링크) 아무것도 chown 하지 않고
    OSError(의 하위형)를 낸다 — main 은 그것을 `-:claude-runner:startup ledger_owner=unchanged` 한 줄로 알리고 뜬다."""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="ledger-link-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.real_directory = os.path.join(self.root, "real")
        os.makedirs(os.path.join(self.real_directory, "inner"))
        open(os.path.join(self.real_directory, "claude-runner.sqlite3"), "w").close()
        open(os.path.join(self.real_directory, "inner", "claude-runner.sqlite3"), "w").close()
        self.link = os.path.join(self.root, "link")
        os.symlink(self.real_directory, self.link)
        self.chown_calls = []

    def own_as_root(self, ledger_path):
        with mock.patch.object(os, "geteuid", lambda: 0), mock.patch.object(os, "getuid", lambda: 0), \
                mock.patch.object(os, "chown", lambda path, *arguments, **keywords: self.chown_calls.append(path)):
            privileges_module().own_ledger_directory(ledger_path, RUN_AS_ID, RUN_AS_ID)

    def test_directory_that_is_a_link_is_not_owned(self):
        with self.assertRaises(OSError, msg="장부 폴더가 링크인데 그대로 진행했다"):
            self.own_as_root(os.path.join(self.link, "claude-runner.sqlite3"))
        self.assertEqual(self.chown_calls, [], f"링크를 따라 소유를 바꿨다: {self.chown_calls}")

    def test_link_in_the_middle_of_the_path_is_not_owned(self):
        with self.assertRaises(OSError, msg="장부 경로 중간에 링크가 있는데 그대로 진행했다"):
            self.own_as_root(os.path.join(self.link, "inner", "claude-runner.sqlite3"))
        self.assertEqual(self.chown_calls, [], f"링크를 따라 소유를 바꿨다: {self.chown_calls}")

    def test_path_without_links_is_owned_as_before(self):
        self.own_as_root(os.path.join(self.real_directory, "inner", "claude-runner.sqlite3"))
        self.assertEqual(sorted(self.chown_calls), sorted([os.path.join(self.real_directory, "inner"),
                                                          os.path.join(self.real_directory, "inner", "claude-runner.sqlite3")]))

    def test_main_reports_unchanged_owner_and_still_starts(self):
        entry = importlib.import_module("runner.__main__")
        printed, created = [], []
        config = RunnerConfig.from_environment({"CLAUDE_RUNNER_LEDGER_PATH": os.path.join(self.link, "claude-runner.sqlite3")})

        def fake_create_server(address, server_config, *rest, **keywords):
            created.append(address)
            server = mock.Mock()
            server.server_address = ("127.0.0.1", 15299)
            return server

        with mock.patch.object(entry.RunnerConfig, "from_environment", staticmethod(lambda environment: config)), \
                mock.patch.object(entry, "drop_privileges", lambda user_id, group_id: None), \
                mock.patch.object(entry, "make_undumpable", lambda: True), \
                mock.patch.object(entry, "create_server", fake_create_server), \
                mock.patch.object(os, "geteuid", lambda: 0), mock.patch.object(os, "getuid", lambda: 0), \
                mock.patch.object(os, "chown", lambda path, *arguments, **keywords: self.chown_calls.append(path)), \
                mock.patch.object(entry, "home_directory", lambda user_id: self.root, create=True), \
                mock.patch.dict(os.environ, {}), \
                mock.patch("builtins.print", lambda *arguments, **keywords: printed.append(" ".join(map(str, arguments)))):
            entry.main()
        self.assertEqual(self.chown_calls, [])
        self.assertIn("-:claude-runner:startup ledger_owner=unchanged", printed)
        self.assertEqual(len(created), 1, "장부 소유를 못 맞췄다고 뜨지 않았다")


class HomeDirectoryTest(unittest.TestCase):
    """내려간 뒤(main 은 drop_privileges 다음에 부른다 — 그래서 새 폴더는 내려간 사용자 자신이 만들고 그의 것이다)
    claude 가 넘겨받을 HOME. passwd 에 없는 id(또는 홈을 쓸 수 없음)면 공용 임시 폴더 자체가 아니라
    그 안에 새로 만든 0700 폴더를 돌려준다."""

    def setUp(self):
        self.temporary_root = os.path.realpath(tempfile.mkdtemp(prefix="home-directory-test-"))
        self.addCleanup(shutil.rmtree, self.temporary_root, True)
        patch = mock.patch.object(tempfile, "tempdir", self.temporary_root)
        patch.start()
        self.addCleanup(patch.stop)

    def unknown_user(self):
        def missing(user_id):
            raise KeyError(f"getpwuid(): uid not found: {user_id}")
        return mock.patch("pwd.getpwuid", missing)

    def test_unknown_user_gets_a_new_private_directory_inside_the_temporary_root(self):
        with self.unknown_user():
            home = privileges_module().home_directory(424242)
        self.assertNotEqual(os.path.realpath(home), self.temporary_root, "공용 임시 폴더 자체를 HOME 으로 줬다")
        self.assertEqual(os.path.dirname(os.path.realpath(home)), self.temporary_root, "임시 폴더 뿌리 안의 폴더가 아니다")
        self.assertTrue(os.path.isdir(home))
        self.assertEqual(os.stat(home).st_mode & 0o777, 0o700, f"HOME 의 권한이 0700 이 아니다: {oct(os.stat(home).st_mode)}")
        self.assertEqual(os.stat(home).st_uid, os.geteuid(), "HOME 이 지금(내려간) 사용자의 것이 아니다")
        self.assertFalse(os.path.islink(home))

    def test_new_home_for_unknown_user_starts_empty(self):
        with self.unknown_user():
            first = privileges_module().home_directory(424242)
        self.assertEqual(os.listdir(first), [], "새 HOME 이 비어 있지 않다")

    def test_known_user_with_writable_home_keeps_that_home(self):
        own_home = os.path.join(self.temporary_root, "existing-home")
        os.mkdir(own_home)
        entry = mock.Mock(pw_dir=own_home)
        with mock.patch("pwd.getpwuid", lambda user_id: entry):
            self.assertEqual(privileges_module().home_directory(424242), own_home)


class RunAsConfigTest(unittest.TestCase):
    def test_run_as_ids_default_to_10001(self):
        config = RunnerConfig.from_environment({})
        self.assertEqual((config.run_as_user_id, config.run_as_group_id), (RUN_AS_ID, RUN_AS_ID))

    def test_run_as_ids_are_read_from_environment(self):
        config = RunnerConfig.from_environment({"CLAUDE_RUNNER_USER_ID": "20002", "CLAUDE_RUNNER_GROUP_ID": "30003"})
        self.assertEqual((config.run_as_user_id, config.run_as_group_id), (20002, 30003))

    def test_zero_or_non_integer_ids_are_refused(self):
        for name in ("CLAUDE_RUNNER_USER_ID", "CLAUDE_RUNNER_GROUP_ID"):
            for value in ("0", "-1", "abc", "1.5"):
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ValueError, msg=f"{name}={value} 을 받았다"):
                        RunnerConfig.from_environment({name: value})


class FakeServer:
    server_address = ("127.0.0.1", 15299)

    def __init__(self, order):
        self.order = order

    def serve_forever(self):
        self.order.append("serve_forever")


class MainOrderTest(unittest.TestCase):
    """main 은 포트를 열기(create_server) 전에 내려간다 — 모듈 안의 이름을 가짜로 바꿔 부른 차례를 기록한다."""

    def run_main(self, drop_error=None):
        entry = importlib.import_module("runner.__main__")
        order = []
        config = RunnerConfig.from_environment({"CLAUDE_RUNNER_USER_ID": "20002", "CLAUDE_RUNNER_GROUP_ID": "30003",
                                                "CLAUDE_RUNNER_LEDGER_PATH": "/nonexistent-for-test/ledger.sqlite3"})
        arguments = {}

        def from_environment(environment):
            order.append("read_config")
            return config

        def own_ledger_directory(ledger_path, user_id, group_id):
            order.append("own_ledger_directory")
            arguments["own_ledger_directory"] = (ledger_path, user_id, group_id)

        def drop_privileges(user_id, group_id):
            order.append("drop_privileges")
            arguments["drop_privileges"] = (user_id, group_id)
            if drop_error is not None:
                raise drop_error

        def make_undumpable():
            order.append("make_undumpable")
            return True

        def create_server(address, server_config, *rest, **keywords):
            order.append("create_server")
            return FakeServer(order)

        patches = [
            mock.patch.object(entry.RunnerConfig, "from_environment", staticmethod(from_environment)),
            mock.patch.object(entry, "own_ledger_directory", own_ledger_directory, create=True),
            mock.patch.object(entry, "drop_privileges", drop_privileges, create=True),
            mock.patch.object(entry, "make_undumpable", make_undumpable),
            mock.patch.object(entry, "create_server", create_server),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        error = None
        with mock.patch("builtins.print"):
            try:
                entry.main()
            except Exception as raised:
                error = raised
        return order, arguments, error

    def test_privileges_are_dropped_before_the_port_is_opened(self):
        order, arguments, error = self.run_main()
        self.assertIsNone(error, f"main 이 예외로 끝났다: {error!r}")
        self.assertEqual(order, ["read_config", "own_ledger_directory", "drop_privileges", "make_undumpable",
                                 "create_server", "serve_forever"],
                         "main 의 차례가 설정 → 장부 폴더 소유 → 내려놓기 → 덤프 불가 → 서버(포트) 가 아니다")
        self.assertEqual(arguments["drop_privileges"], (20002, 30003), "설정의 uid/gid 로 내려가지 않았다")
        self.assertEqual(arguments["own_ledger_directory"], ("/nonexistent-for-test/ledger.sqlite3", 20002, 30003))

    def test_failed_drop_means_the_server_is_never_created(self):
        order, _, error = self.run_main(drop_error=PermissionError("setuid refused by test"))
        self.assertIsNotNone(error, "내려가지 못했는데 main 이 그대로 진행했다")
        self.assertNotIn("create_server", order, "내려가지 못했는데 포트를 열었다(root 로 요청을 받는다)")
