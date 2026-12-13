"""Local gate password: salted scrypt, transactional retry limits, no plaintext storage."""
from contextlib import contextmanager
import hashlib
import hmac
import secrets
import sqlite3
import time
from pathlib import Path


class GatePassword:
    def __init__(self, folder, clock=time.time):
        self.path = Path(folder)/"gate-password.db"
        self.clock = clock
        with self.connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS credential(id INTEGER PRIMARY KEY CHECK(id=1),salt BLOB NOT NULL,digest BLOB NOT NULL,failures INTEGER NOT NULL DEFAULT 0,locked_until REAL NOT NULL DEFAULT 0)")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def derive(password, salt):
        if not isinstance(password, str) or len(password) > 256:
            raise ValueError("密码最长 256 个字符")
        return hashlib.scrypt(password.encode("utf-8"),salt=salt,n=16384,r=8,p=1,dklen=32)

    @staticmethod
    def validate(password):
        if not isinstance(password, str) or not 8 <= len(password) <= 256 or not password.strip():
            raise ValueError("门禁密码需为 8～256 个字符，不能全为空格")

    def configured(self):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM credential WHERE id=1").fetchone() is not None

    def initialize(self, password):
        self.validate(password)
        salt = secrets.token_bytes(16)
        digest = self.derive(password,salt)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM credential WHERE id=1").fetchone():
                raise ValueError("门禁密码已设置，请输入原密码验证")
            db.execute("INSERT INTO credential(id,salt,digest) VALUES(1,?,?)", (salt,digest))

    def verify(self, password):
        error = None
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT salt,digest,failures,locked_until FROM credential WHERE id=1").fetchone()
            if not row:
                raise ValueError("请先设置门禁密码")
            salt,digest,failures,locked = row
            now = self.clock()
            if locked > now:
                error = f"密码尝试过多，请在 {int(locked-now)+1} 秒后重试"
            elif not hmac.compare_digest(self.derive(password,salt),digest):
                failures = (0 if locked else failures)+1
                db.execute("UPDATE credential SET failures=?,locked_until=? WHERE id=1", (failures, now+60 if failures>=5 else 0))
                error = "密码错误；连续错误 5 次后需等待一分钟"
            else:
                db.execute("UPDATE credential SET failures=0,locked_until=0 WHERE id=1")
        # Raise after the transaction commits, so failures persist across restarts.
        if error:
            raise ValueError(error)
        return bytes(digest)

    def change(self, old_password, new_password):
        self.validate(new_password)
        previous = self.verify(old_password)
        salt = secrets.token_bytes(16)
        digest = self.derive(new_password,salt)
        with self.connection() as db:
            result = db.execute("UPDATE credential SET salt=?,digest=?,failures=0,locked_until=0 WHERE id=1 AND digest=?", (salt,digest,previous))
            if result.rowcount != 1:
                raise ValueError("密码已在另一窗口修改，请重新验证")


def prompt(root, store, new=False):
    from tkinter import simpledialog, messagebox
    if new:
        first = simpledialog.askstring("设置门禁密码", "请设置 8～256 个字符的门禁管理密码。\n学生登记不需要这个密码。", show="●", parent=root)
        if first is None:
            return None
        second = simpledialog.askstring("确认门禁密码", "请再次输入新密码：", show="●", parent=root)
        if second is None:
            return None
        if first != second:
            messagebox.showerror("未设置密码", "两次输入不一致。", parent=root)
            return None
        store.validate(first)
        return first
    password = simpledialog.askstring("验证门禁密码", "请输入门禁管理密码：", show="●", parent=root)
    if password is None:
        return None
    store.verify(password)
    return password


def unlock(root, store):
    from tkinter import messagebox
    while True:
        try:
            first = not store.configured()
            password = prompt(root, store, new=first)
            if password is None:
                return False
            if first:
                store.initialize(password)
            return True
        except ValueError as exc:
            messagebox.showerror("无法进入门禁设置", str(exc), parent=root)
