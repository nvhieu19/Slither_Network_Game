# ==============================================================================
# Neon Slither - CSDL và bảo mật
# Phụ trách: Phạm Quang (Thành viên 5)
# Chức năng: Connection Pool, PBKDF2, lưu kết quả trận và thống kê
# ==============================================================================
# ------------------------------------------------------------------------------
# [Nhiệm vụ T5.2 - Phụ trách: Phạm Quang]
# - Tạo repository và MySQL Connection Pool phục vụ truy vấn CSDL.
# ------------------------------------------------------------------------------
# ------------------------------------------------------------------------------
# [Nhiệm vụ T5.3 - Phụ trách: Phạm Quang]
# - Tạo salt riêng và băm mật khẩu bằng PBKDF2-HMAC-SHA256.
# ------------------------------------------------------------------------------
# ------------------------------------------------------------------------------
# [Nhiệm vụ T5.4 - Phụ trách: Phạm Quang]
# - Lưu kết quả trận trong transaction, chống ghi trùng bằng unique run_id.
# ------------------------------------------------------------------------------
# ------------------------------------------------------------------------------
# [Nhiệm vụ T5.5 - Phụ trách: Phạm Quang]
# - Truy vấn bảng xếp hạng Top 50 và lịch sử 20 trận gần nhất.
# ------------------------------------------------------------------------------
"""Repository: MySQL connection pool in deployment, SQLite for zero-setup demos.

Only the server imports this module; clients never receive DB credentials.
SQL parameters are always bound. Passwords use salted PBKDF2-HMAC-SHA256.
"""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from common.config import SKINS

ITERATIONS = 210000


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"


def verify_password(password, encoded):
    if not isinstance(password, str) or not isinstance(encoded, str):
        return False
    try:
        scheme, count, salt, expected = encoded.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(count)).hex()
        return hmac.compare_digest(expected, actual)
    except (ValueError, TypeError):
        return False


def clean_text(value, maximum):
    if not isinstance(value, str):
        raise ValueError("Nội dung phải là văn bản.")
    value = " ".join(value.split())
    if not value or len(value) > maximum or not all(c.isprintable() for c in value):
        raise ValueError(f"Nội dung cần từ 1 đến {maximum} ký tự.")
    return value


class Database:
    def __init__(self, mode="sqlite", path="data/slither.db"):
        self.mode, self.path = mode, str(path)
        self.pool = None
        if mode == "mysql":
            from mysql.connector.pooling import MySQLConnectionPool
            self.pool = MySQLConnectionPool(
                pool_name="slither_pool_"+secrets.token_hex(3), pool_size=8,
                host=os.getenv("MYSQL_HOST", "127.0.0.1"), port=int(os.getenv("MYSQL_PORT", "3306")),
                user=os.getenv("MYSQL_USER", "slither_app"), password=os.getenv("MYSQL_PASSWORD", ""),
                database=os.getenv("MYSQL_DATABASE", "slither_network"),
                charset="utf8mb4", autocommit=False, connection_timeout=5)
            with self.cursor() as cur:
                cur.execute("SELECT id FROM users LIMIT 1")
                cur.fetchall()
        elif mode == "sqlite":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._init_sqlite()
        else:
            raise ValueError("Unknown database mode")

    @contextmanager
    def cursor(self):
        conn = self.pool.get_connection() if self.pool else sqlite3.connect(self.path, timeout=10)
        cur = None
        try:
            if not self.pool:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
            cur = conn.cursor(dictionary=True) if self.pool else conn.cursor()
            yield cur
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            try:
                if cur is not None:
                    cur.close()
            finally:
                conn.close()

    def sql(self, query):
        return query.replace("?", "%s") if self.pool else query

    def _init_sqlite(self):
        conn = sqlite3.connect(self.path)
        try:
            with conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
                  display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
                  skin_color TEXT NOT NULL DEFAULT '#54E8B0', highest_score INTEGER NOT NULL DEFAULT 0,
                  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE IF NOT EXISTS rooms (
                  id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_id INTEGER NOT NULL REFERENCES users(id),
                  capacity INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'WAITING',
                  created_at TEXT DEFAULT CURRENT_TIMESTAMP, closed_at TEXT);
                CREATE TABLE IF NOT EXISTS match_history (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL UNIQUE,
                  user_id INTEGER NOT NULL REFERENCES users(id), room_id TEXT NOT NULL REFERENCES rooms(id),
                  score INTEGER NOT NULL, final_score INTEGER NOT NULL, max_length INTEGER NOT NULL,
                  duration_seconds REAL NOT NULL, death_reason TEXT NOT NULL,
                  played_at TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE INDEX IF NOT EXISTS idx_score ON users(highest_score);
                CREATE INDEX IF NOT EXISTS idx_history_user ON match_history(user_id, played_at);
                """)
        finally:
            conn.close()

    @staticmethod
    def public(row):
        return {key: row[key] for key in ("id", "username", "display_name", "skin_color", "highest_score")}

    def register(self, username, password, display_name):
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{3,24}", username):
            raise ValueError("Tài khoản gồm 3–24 chữ cái, số hoặc dấu gạch dưới.")
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ValueError("Mật khẩu cần từ 8 đến 128 ký tự.")
        name = clean_text(display_name, 20)
        username = username.lower()
        encoded = hash_password(password)
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT id FROM users WHERE username=?"), (username,))
            if cur.fetchone():
                raise ValueError("Tên tài khoản đã được sử dụng.")
            try:
                cur.execute(self.sql("INSERT INTO users(username,display_name,password_hash) VALUES(?,?,?)"),
                            (username, name, encoded))
            except Exception as exc:
                is_sqlite_duplicate = (
                    isinstance(exc, sqlite3.IntegrityError)
                    and "unique constraint failed" in str(exc).lower()
                )
                is_mysql_duplicate = getattr(exc, "errno", None) == 1062
                if is_sqlite_duplicate or is_mysql_duplicate:
                    raise ValueError("Tên tài khoản đã được sử dụng.") from exc
                raise
        return self.login(username, password)

    def login(self, username, password):
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > 128:
            raise ValueError("Sai tài khoản hoặc mật khẩu.")
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT * FROM users WHERE username=?"), (username.lower(),))
            row = cur.fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            raise ValueError("Sai tài khoản hoặc mật khẩu.")
        return self.public(row)

    def profile(self, uid):
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT * FROM users WHERE id=?"), (uid,))
            row = cur.fetchone()
            return self.public(row) if row else None

    def update_profile(self, uid, name, skin):
        name = clean_text(name, 20)
        if skin not in SKINS:
            raise ValueError("Màu không nằm trong bảng skin.")
        with self.cursor() as cur:
            cur.execute(self.sql("UPDATE users SET display_name=?, skin_color=? WHERE id=?"), (name, skin, uid))
        return self.profile(uid)

    def create_room(self, rid, name, owner, capacity):
        with self.cursor() as cur:
            cur.execute(self.sql("INSERT INTO rooms(id,name,owner_id,capacity,status) VALUES(?,?,?,?,'WAITING')"),
                        (rid, name, owner, capacity))

    def room_status(self, rid, status):
        with self.cursor() as cur:
            cur.execute(self.sql("UPDATE rooms SET status=?, closed_at=CASE WHEN ?='CLOSED' THEN CURRENT_TIMESTAMP ELSE NULL END WHERE id=?"),
                        (status, status, rid))

    def close_old_rooms(self):
        with self.cursor() as cur:
            cur.execute("UPDATE rooms SET status='CLOSED', closed_at=CURRENT_TIMESTAMP WHERE status <> 'CLOSED'")

    def save_match(self, uid, rid, event):
        with self.cursor() as cur:
            # UNIQUE run_id plus INSERT IGNORE makes retries idempotent.
            prefix = "INSERT IGNORE" if self.pool else "INSERT OR IGNORE"
            cur.execute(self.sql(prefix + " INTO match_history(run_id,user_id,room_id,score,final_score,max_length,duration_seconds,death_reason) VALUES(?,?,?,?,?,?,?,?)"),
                        (event["run_id"], uid, rid, event["score"], event["final_score"],
                         event["max_length"], event["duration"], event["reason"]))
            cur.execute(self.sql("UPDATE users SET highest_score=CASE WHEN highest_score < ? THEN ? ELSE highest_score END WHERE id=?"),
                        (event["score"], event["score"], uid))

    def leaderboard(self):
        with self.cursor() as cur:
            cur.execute("SELECT display_name,highest_score,skin_color FROM users ORDER BY highest_score DESC,username ASC LIMIT 50")
            return [dict(row) for row in cur.fetchall()]

    def history(self, uid):
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT score,final_score,max_length,duration_seconds,death_reason,played_at FROM match_history WHERE user_id=? ORDER BY id DESC LIMIT 20"), (uid,))
            return [{**dict(r), "duration_seconds": float(r["duration_seconds"]), "played_at": str(r["played_at"])} for r in cur.fetchall()]

    # --------------------------------------------------------------------------
    # Admin CRUD & Database Table Viewer helpers (Server GUI)
    # --------------------------------------------------------------------------
    def connection_summary(self):
        if self.pool:
            host = os.getenv("MYSQL_HOST", "127.0.0.1")
            port = os.getenv("MYSQL_PORT", "3306")
            dbname = os.getenv("MYSQL_DATABASE", "slither_network")
            return f"MySQL · {host}:{port} / {dbname}"
        return f"SQLite · {Path(self.path).name}"

    @staticmethod
    def _admin_user_row(row):
        return {
            "id": int(row["id"]),
            "username": row["username"],
            "display_name": row["display_name"],
            "skin_color": row["skin_color"],
            "highest_score": int(row["highest_score"]),
            "created_at": "" if row["created_at"] is None else str(row["created_at"]),
        }

    def list_users(self, search=""):
        with self.cursor() as cur:
            cur.execute("SELECT id, username, display_name, skin_color, highest_score, created_at FROM users ORDER BY id ASC")
            rows = [self._admin_user_row(r) for r in cur.fetchall()]
        keyword = (search or "").strip().lower()
        if not keyword:
            return rows
        return [
            r for r in rows
            if keyword in str(r["id"])
            or keyword in r["username"].lower()
            or keyword in r["display_name"].lower()
            or keyword in r["skin_color"].lower()
        ]

    def admin_create_user(self, username, password, display_name, skin_color=None, highest_score=0):
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{3,24}", username.strip()):
            raise ValueError("Tài khoản gồm 3–24 chữ cái, số hoặc dấu gạch dưới.")
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ValueError("Mật khẩu cần từ 8 đến 128 ký tự.")
        name = clean_text(display_name, 20)
        skin = skin_color or SKINS[0]
        if skin not in SKINS:
            raise ValueError("Màu không nằm trong bảng skin.")
        try:
            score = int(highest_score)
        except (TypeError, ValueError) as exc:
            raise ValueError("Điểm cao nhất phải là số nguyên không âm.") from exc
        if not 0 <= score <= 2_000_000_000:
            raise ValueError("Điểm cao nhất phải từ 0 đến 2.000.000.000.")
        uname = username.strip().lower()
        encoded = hash_password(password)
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT id FROM users WHERE username=?"), (uname,))
            if cur.fetchone():
                raise ValueError("Tên tài khoản đã được sử dụng.")
            try:
                cur.execute(
                    self.sql("INSERT INTO users(username,display_name,password_hash,skin_color,highest_score) VALUES(?,?,?,?,?)"),
                    (uname, name, encoded, skin, score),
                )
            except Exception as exc:
                is_sqlite_duplicate = (
                    isinstance(exc, sqlite3.IntegrityError)
                    and "unique constraint failed" in str(exc).lower()
                )
                is_mysql_duplicate = getattr(exc, "errno", None) == 1062
                if is_sqlite_duplicate or is_mysql_duplicate:
                    raise ValueError("Tên tài khoản đã được sử dụng.") from exc
                raise
            cur.execute(
                self.sql("SELECT id, username, display_name, skin_color, highest_score, created_at FROM users WHERE username=?"),
                (uname,),
            )
            return self._admin_user_row(cur.fetchone())

    def admin_update_user(self, uid, username=None, display_name=None, skin_color=None, highest_score=None, new_password=None):
        with self.cursor() as cur:
            cur.execute(
                self.sql("SELECT id, username, display_name, skin_color, highest_score, created_at FROM users WHERE id=?"),
                (uid,),
            )
            existing = cur.fetchone()
            if not existing:
                raise ValueError("Không tìm thấy người chơi.")

            uname = existing["username"]
            if username is not None:
                if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{3,24}", username.strip()):
                    raise ValueError("Tài khoản gồm 3–24 chữ cái, số hoặc dấu gạch dưới.")
                uname = username.strip().lower()
                if uname != existing["username"]:
                    cur.execute(self.sql("SELECT id FROM users WHERE username=? AND id<>?"), (uname, uid))
                    if cur.fetchone():
                        raise ValueError("Tên tài khoản đã được sử dụng.")

            name = existing["display_name"] if display_name is None else clean_text(display_name, 20)

            skin = existing["skin_color"] if skin_color is None else skin_color
            if skin not in SKINS:
                raise ValueError("Màu không nằm trong bảng skin.")

            score = int(existing["highest_score"])
            if highest_score is not None:
                try:
                    score = int(highest_score)
                except (TypeError, ValueError) as exc:
                    raise ValueError("Điểm cao nhất phải là số nguyên không âm.") from exc
                if not 0 <= score <= 2_000_000_000:
                    raise ValueError("Điểm cao nhất phải từ 0 đến 2.000.000.000.")

            try:
                if new_password is not None and new_password != "":
                    if not isinstance(new_password, str) or not 8 <= len(new_password) <= 128:
                        raise ValueError("Mật khẩu mới cần từ 8 đến 128 ký tự.")
                    encoded = hash_password(new_password)
                    cur.execute(
                        self.sql("UPDATE users SET username=?, display_name=?, skin_color=?, highest_score=?, password_hash=? WHERE id=?"),
                        (uname, name, skin, score, encoded, uid),
                    )
                else:
                    cur.execute(
                        self.sql("UPDATE users SET username=?, display_name=?, skin_color=?, highest_score=? WHERE id=?"),
                        (uname, name, skin, score, uid),
                    )
            except Exception as exc:
                is_sqlite_duplicate = (
                    isinstance(exc, sqlite3.IntegrityError)
                    and "unique constraint failed" in str(exc).lower()
                )
                is_mysql_duplicate = getattr(exc, "errno", None) == 1062
                if is_sqlite_duplicate or is_mysql_duplicate:
                    raise ValueError("Tên tài khoản đã được sử dụng.") from exc
                raise

            cur.execute(
                self.sql("SELECT id, username, display_name, skin_color, highest_score, created_at FROM users WHERE id=?"),
                (uid,),
            )
            return self._admin_user_row(cur.fetchone())

    def get_user_delete_impact(self, uid):
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT COUNT(*) AS cnt FROM rooms WHERE owner_id=?"), (uid,))
            rooms = int(cur.fetchone()["cnt"])
            cur.execute(
                self.sql("SELECT COUNT(*) AS cnt FROM match_history WHERE user_id=? OR room_id IN (SELECT id FROM rooms WHERE owner_id=?)"),
                (uid, uid),
            )
            matches = int(cur.fetchone()["cnt"])
        return {"rooms": rooms, "matches": matches}

    def admin_delete_user(self, uid):
        with self.cursor() as cur:
            cur.execute(self.sql("SELECT id, username FROM users WHERE id=?"), (uid,))
            row = cur.fetchone()
            if not row:
                raise ValueError("Không tìm thấy người chơi.")
            username = row["username"]
            cur.execute(
                self.sql("DELETE FROM match_history WHERE user_id=? OR room_id IN (SELECT id FROM rooms WHERE owner_id=?)"),
                (uid, uid),
            )
            deleted_matches = max(0, cur.rowcount)
            cur.execute(self.sql("DELETE FROM rooms WHERE owner_id=?"), (uid,))
            deleted_rooms = max(0, cur.rowcount)
            cur.execute(self.sql("DELETE FROM users WHERE id=?"), (uid,))
        return {
            "id": int(uid),
            "username": username,
            "deleted_rooms": deleted_rooms,
            "deleted_matches": deleted_matches,
        }

    def _quote_ident(self, name):
        return f"`{name}`" if self.pool else f'"{name}"'

    def _discover_table_names(self, cur):
        if self.pool:
            cur.execute("SHOW TABLES")
            names = [next(iter(row.values())) for row in cur.fetchall()]
        else:
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
            names = [row["name"] for row in cur.fetchall()]
        priority = {"users": 0, "rooms": 1, "match_history": 2}
        return sorted(names, key=lambda t: (priority.get(t, 99), t))

    def list_tables(self):
        with self.cursor() as cur:
            names = self._discover_table_names(cur)
            result = []
            for name in names:
                quoted = self._quote_ident(name)
                cur.execute(f"SELECT COUNT(*) AS cnt FROM {quoted}")
                result.append((name, int(cur.fetchone()["cnt"])))
            return result

    def read_table(self, table_name):
        with self.cursor() as cur:
            valid = set(self._discover_table_names(cur))
            if table_name not in valid:
                raise ValueError(f"Bảng '{table_name}' không tồn tại trong cơ sở dữ liệu.")
            quoted = self._quote_ident(table_name)
            cur.execute(f"SELECT * FROM {quoted}")
            columns = [desc[0] for desc in (cur.description or [])]
            raw_rows = cur.fetchall()
            rows = [[row[col] for col in columns] for row in raw_rows]
            return columns, rows
