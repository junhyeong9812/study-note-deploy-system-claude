"""사용량 장부(SQLite 파일) — 호출마다 한 줄 · 상한 · 켬/끔. 프롬프트 · 답 · 비밀값은 저장하지 않는다.

하루는 서울 자정부터, 한 시간은 미끄러지는 60분 — 둘 다 지금까지(미래 시각의 줄은 그 시각이 올 때까지 세지 않는다).
세는 결과는 COUNTED_RESULTS 뿐이다.
요청마다 연결을 새로 연다 — 파일이 바뀌거나 깨지면 다음 요청이 바로 그것을 본다.
"""
import json
import sqlite3
from contextlib import closing
from datetime import timedelta, timezone

SEOUL = timezone(timedelta(hours=9))
TOTAL_SCOPE = "total"
# 처음 상한(하루 · 시간당) — 표에 없는 용도는 DEFAULT_LIMIT. 전체는 서버가 아는 용도와 상관없이 같은 값이고
# 몫의 합(300 + 30 + 30 + 40 + 30 + 5 · 60 + 10 + 10 + 15 + 10 + 2) 이상이다
DEFAULT_LIMIT = (30, 10)
DEFAULT_LIMITS = {TOTAL_SCOPE: (435, 107), "grading": (300, 60), "roadmap": (40, 15), "fix": (5, 2)}
# running 도 센다 — 끝나기 전에 서버가 죽어도 그 호출은 구독 한도를 썼다(다시 뜨면 interrupted 로 고쳐 그대로 센다)
COUNTED_RESULTS = ("running", "succeeded", "failed", "timed_out", "interrupted")
RECENT_ROWS = 50
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
# 결과를 낸 자식의 길 — claude 를 띄운 줄에만 적는다(거절의 줄은 NULL)
PATHS = ("api", "subscription")

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    started_epoch REAL NOT NULL,
    started_at TEXT NOT NULL,
    request_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    result TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    usage TEXT,
    path TEXT
);
CREATE INDEX IF NOT EXISTS calls_by_time ON calls (started_epoch);
CREATE TABLE IF NOT EXISTS limits (
    scope TEXT PRIMARY KEY,
    per_day INTEGER NOT NULL,
    per_hour INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS limit_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL,
    changed_at TEXT,
    changed_by TEXT
);
"""


class LedgerUnavailable(Exception):
    pass


class LimitsUnavailable(Exception):
    pass


def seoul_text(moment):
    return moment.astimezone(SEOUL).isoformat(timespec="seconds")


def day_start(moment):
    return moment.astimezone(SEOUL).replace(hour=0, minute=0, second=0, microsecond=0)


class UsageLedger:
    def __init__(self, path, purpose_names):
        self.path = path
        self.purpose_names = list(purpose_names)

    def connect(self):
        return closing(sqlite3.connect(self.path, timeout=5))

    def prepare(self):
        """표를 만들고 처음 상한을 넣는다 — 뜰 때 한 번만(요청마다 하면 바꾼 상한 위에 기본값을 다시 얹을 수 있다).

        이미 있는 줄은 덮어쓰지 않는다(INSERT OR IGNORE) — 용도가 늘면 그 용도의 줄만 더해지고
        이미 있는 장부의 전체 상한은 옛 값 그대로 남는다(올리려면 PUT /limits).

        동시에 한 건이고 장부를 쓰는 자리는 하나라, 뜰 때 남은 running 줄은 앞서 죽은 서버의 것이다 — interrupted 로 고친다.
        """
        with self.connect() as connection, connection:
            connection.executescript(SCHEMA)
            self.add_path_column(connection)
            for scope in [TOTAL_SCOPE, *self.purpose_names]:
                connection.execute("INSERT OR IGNORE INTO limits (scope, per_day, per_hour) VALUES (?, ?, ?)",
                                   (scope, *DEFAULT_LIMITS.get(scope, DEFAULT_LIMIT)))
            connection.execute("INSERT OR IGNORE INTO limit_settings (id, enabled) VALUES (1, 1)")
            connection.execute("UPDATE calls SET result = 'interrupted' WHERE result = 'running'")

    def add_path_column(self, connection):
        """길의 칸이 생기기 전의 장부 파일 — 칸을 더한다(옛 줄은 NULL 로 남아 길마다의 수에 들지 않는다).

        뜰 때(prepare)와 호출마다 줄을 적기 전(admit_call)에 본다 — 뜰 때 잠금 등으로 실패해도 뒤의 호출에서 낫게.
        다른 프로세스가 그 사이에 먼저 더했으면(duplicate column) 이미 된 것이다.
        """
        if "path" in [row[1] for row in connection.execute("PRAGMA table_info(calls)")]:
            return
        try:
            connection.execute("ALTER TABLE calls ADD COLUMN path TEXT")
        except sqlite3.OperationalError as error:
            if "duplicate column" not in str(error):
                raise

    # --- 읽기 ---
    def read_limits(self, connection):
        try:
            rows = connection.execute("SELECT scope, per_day, per_hour FROM limits").fetchall()
            settings = connection.execute(
                "SELECT enabled, changed_at, changed_by FROM limit_settings WHERE id = 1").fetchone()
        except sqlite3.Error as error:
            raise LimitsUnavailable() from error
        pairs = {scope: {"per_day": per_day, "per_hour": per_hour} for scope, per_day, per_hour in rows}
        if settings is None or any(scope not in pairs for scope in [TOTAL_SCOPE, *self.purpose_names]):
            raise LimitsUnavailable()
        enabled, changed_at, changed_by = settings
        return {"enabled": bool(enabled), "total": pairs[TOTAL_SCOPE],
                "purposes": {name: pairs[name] for name in self.purpose_names},
                "changed_at": changed_at, "changed_by": changed_by}

    def count(self, connection, comparison, since, moment, purpose=None, path=None):
        statement = (f"SELECT COUNT(*) FROM calls WHERE started_epoch {comparison} ? AND started_epoch <= ? "
                     f"AND result IN ({', '.join('?' * len(COUNTED_RESULTS))})")
        parameters = [since.timestamp(), moment.timestamp(), *COUNTED_RESULTS]
        if purpose is not None:
            statement += " AND purpose = ?"
            parameters.append(purpose)
        if path is not None:
            statement += " AND path = ?"
            parameters.append(path)
        return connection.execute(statement, parameters).fetchone()[0]

    def counts(self, connection, moment, purpose=None, path=None):
        # 하루는 자정 그 순간의 것을 넣고(>=), 한 시간은 꼭 60분 전의 것을 뺀다(>) — 위쪽은 둘 다 지금까지(<=)
        return {"today": self.count(connection, ">=", day_start(moment), moment, purpose, path),
                "last_hour": self.count(connection, ">", moment - timedelta(hours=1), moment, purpose, path)}

    def limits_view(self):
        try:
            with self.connect() as connection:
                return self.read_limits(connection)
        except sqlite3.Error as error:
            raise LimitsUnavailable() from error

    def read_enabled(self):
        """헬스용 — 장부를 읽을 수 있는지와 켬/끔. 쓰지 않는다."""
        try:
            with self.connect() as connection:
                connection.execute("SELECT COUNT(*) FROM calls WHERE id = 0").fetchone()
                return self.read_limits(connection)["enabled"]
        except (sqlite3.Error, LimitsUnavailable) as error:
            raise LedgerUnavailable() from error

    def can_write(self):
        """헬스용 — 장부에 실제로 써 보고 되돌린다(내용은 바뀌지 않는다).

        BEGIN IMMEDIATE 만으로는 읽기 전용 표시가 된 파일에서도 성공할 수 있다(같은 연결이 앞서 읽었을 때) —
        값이 같은 UPDATE 를 실제로 해 본다.
        """
        try:
            with self.connect() as connection:
                connection.isolation_level = None     # 트랜잭션을 여기서 직접 열고 닫는다
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute("UPDATE limit_settings SET enabled = enabled WHERE id = 1")
                finally:
                    connection.execute("ROLLBACK")
        except sqlite3.Error:
            return False
        return True

    def usage_view(self, moment):
        try:
            with self.connect() as connection:
                limits = self.read_limits(connection)
                total = dict(self.counts(connection, moment), **limits["total"])
                purposes = {name: dict(self.counts(connection, moment, name), **limits["purposes"][name])
                            for name in self.purpose_names}
                paths = {path: self.counts(connection, moment, path=path) for path in PATHS}
                rows = connection.execute(
                    "SELECT started_at, request_id, purpose, result, duration_ms, usage FROM calls "
                    "ORDER BY id DESC LIMIT ?", (RECENT_ROWS,)).fetchall()
        except (sqlite3.Error, LimitsUnavailable) as error:
            raise LedgerUnavailable() from error
        recent = [{"started_at": started_at, "request_id": request_id, "purpose": purpose, "result": result,
                   "duration_ms": duration_ms, "usage": None if usage is None else json.loads(usage)}
                  for started_at, request_id, purpose, result, duration_ms, usage in rows]
        return {"now": seoul_text(moment), "day_started_at": day_start(moment).isoformat(timespec="seconds"),
                "enabled": limits["enabled"], "total": total, "purposes": purposes, "paths": paths,
                "recent": recent}

    # --- 쓰기 ---
    def admit_call(self, purpose, request_id, moment):
        """상한을 보고 한 줄을 적는다. 부를 수 있으면 (줄 번호, None), 아니면 (None, 거절의 내용).

        상한을 읽지 못하면 LimitsUnavailable, 세거나 적지 못하면 LedgerUnavailable — 둘 다 부르지 않는다.
        """
        try:
            with self.connect() as connection:
                # 더하지 못하면 LedgerUnavailable — 부르지 않는다(끝낼 때 칸이 없어 줄이 running 으로 남지 않게)
                self.add_path_column(connection)
                limits = self.read_limits(connection)
                rejection = self.rejection(connection, limits, purpose, moment)
                with connection:
                    cursor = connection.execute(
                        "INSERT INTO calls (started_epoch, started_at, request_id, purpose, result, duration_ms) "
                        "VALUES (?, ?, ?, ?, ?, 0)",
                        (moment.timestamp(), seoul_text(moment), request_id, purpose,
                         "running" if rejection is None else rejection["code"]))
        except sqlite3.Error as error:
            raise LedgerUnavailable() from error
        return (cursor.lastrowid, None) if rejection is None else (None, rejection)

    def rejection(self, connection, limits, purpose, moment):
        if not limits["enabled"]:
            return {"code": "disabled"}
        for scope, pair, counts in ((TOTAL_SCOPE, limits["total"], self.counts(connection, moment)),
                                    (purpose, limits["purposes"][purpose], self.counts(connection, moment, purpose))):
            for window, count_name, limit_name in (("day", "today", "per_day"), ("hour", "last_hour", "per_hour")):
                if counts[count_name] >= pair[limit_name]:
                    return {"code": "limit_reached", "scope": scope, "window": window, "limit": pair[limit_name]}
        return None

    def finish_call(self, call_id, result, duration_ms, usage, path):
        try:
            with self.connect() as connection, connection:
                connection.execute("UPDATE calls SET result = ?, duration_ms = ?, usage = ?, path = ? WHERE id = ?",
                                   (result, duration_ms, None if usage is None else json.dumps(usage), path, call_id))
        except sqlite3.Error as error:
            raise LedgerUnavailable() from error

    def replace_limits(self, enabled, total, purposes, changed_by, moment):
        try:
            with self.connect() as connection, connection:
                for scope, pair in [(TOTAL_SCOPE, total), *purposes.items()]:
                    connection.execute("UPDATE limits SET per_day = ?, per_hour = ? WHERE scope = ?",
                                       (pair["per_day"], pair["per_hour"], scope))
                connection.execute("UPDATE limit_settings SET enabled = ?, changed_at = ?, changed_by = ? WHERE id = 1",
                                   (int(enabled), seoul_text(moment), changed_by))
        except sqlite3.Error as error:
            raise LimitsUnavailable() from error
        return self.limits_view()
