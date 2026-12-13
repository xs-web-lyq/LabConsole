"""Per-Windows-account conveniences: recently registered people and list hiding.

Stored under HKCU; nothing here touches the ledger, so monthly reports and the
registration gate are unaffected.
"""
import json
import time
import winreg

KEY = r"Software\LabConsole"
LIMIT = 10


def _read(name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_READ) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return None


def _write(name, value, kind=winreg.REG_SZ):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as handle:
        winreg.SetValueEx(handle, name, 0, kind, value)


def recent():
    """Most recent first: [{"student", "student_id", "purpose"}]."""
    try:
        people = json.loads(_read("RecentPeople") or "[]")
    except ValueError:
        return []
    return [p for p in people if isinstance(p, dict) and p.get("student") and p.get("student_id")][:LIMIT]


def remember(student, student_id, purpose=""):
    student, student_id, purpose = student.strip(), student_id.strip(), purpose.strip()
    if not student or not student_id:
        return
    people = [p for p in recent() if p["student_id"] != student_id]
    people.insert(0, {"student": student, "student_id": student_id, "purpose": purpose})
    try:
        _write("RecentPeople", json.dumps(people[:LIMIT], ensure_ascii=False))
    except OSError:
        pass  # A convenience only; registration already succeeded.


def forget(student_id):
    try:
        _write("RecentPeople", json.dumps([p for p in recent() if p["student_id"] != student_id], ensure_ascii=False))
    except OSError:
        pass


def cleared_at():
    value = _read("ListClearedAt")
    try:
        return float(value) if value else 0.0
    except ValueError:
        return 0.0


def clear_list(now=None):
    _write("ListClearedAt", str(time.time() if now is None else now))


def show_all():
    _write("ListClearedAt", "0")


def visible(rows, since):
    """Unfinished entries always stay; finished ones ended before `since` are hidden."""
    return [row for row in rows if row["ended"] is None or row["ended"] > since]
