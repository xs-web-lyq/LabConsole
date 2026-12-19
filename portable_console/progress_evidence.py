"""Read-only secondary evidence from Fluent's own PID-specific automatic transcript.

Never start a transcript. No historic replay, directory recursion, arbitrary input
names, solver calls or attribution from file contents. All text stays in memory.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import math
import os
from pathlib import Path
import re
import time

import psutil

LIMIT = 65536
MAX_STEP = 12.0
_NUMBER = rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_FLOW = re.compile(rb"^\s*Flow time\s*=\s*("+_NUMBER+rb")\s*s,\s*time step\s*=\s*(\d{1,16})\s*$",re.I)
_HEADER = re.compile(rb"^\s*iter\s+continuity\b.*\btime/iter\s*$",re.I)
_ROW = re.compile(rb"^\s*(\d{1,16})\s+((?:"+_NUMBER+rb"\s+){2,64})\d{1,6}:\d{2}:\d{2}\s+\d+\s*$")
_STOP = re.compile(rb"operation stopped|calculation (?:complete|interrupted|paused)|solution is converged|fatal error|interrupting|^\s*>",re.I)


def progress(tail):
    """Return only a counter from a complete Fluent output line, never echoed input."""
    point=None
    table=False
    for line in tail[:LIMIT].split(b"\n")[:-1]:
        if len(line)>2048:
            continue
        if _STOP.search(line):
            table=False
            point=None
        elif _HEADER.match(line):
            table=True
        elif flow:=_FLOW.match(line):
            if math.isfinite(float(flow[1])):
                point=("step",int(flow[2]))
        elif table and (row:=_ROW.match(line)):
            if all(math.isfinite(float(number)) for number in row[2].split()):
                point=("iteration",int(row[1]))
    return point


@dataclass(frozen=True)
class Sample:
    identity: tuple
    size: int
    point: tuple


def candidate(name, pid, created, born):
    match=re.fullmatch(r"fluent-(\d{8}-\d{6})-"+str(pid)+r"\.trn", name, re.I)
    if not match or not -2 <= born-created <= 300:
        return False
    try:
        return abs(datetime.datetime.strptime(match[1],"%Y%m%d-%H%M%S").timestamp()-born)<=10
    except (ValueError,OverflowError,OSError):
        return False


def _tail(path, fact, owner):
    import win32file
    import win32security
    # OPEN_EXISTING | OPEN_REPARSE_POINT with shared read/write/delete. Do not
    # acquire locks, retry a sharing violation, or hold a handle while parsing.
    h=win32file.CreateFile(str(path),0x80000000,7,None,3,0x00200000,None)
    try:
        flags,created,_,_,volume,high,low,links,ih,il=win32file.GetFileInformationByHandle(h)
        if flags & (0x400|0x10|0x1000) or links!=1 or not (ih or il):
            return None
        if not candidate(path.name,fact["pid"],fact["created"],created.timestamp()):
            return None
        if win32file.GetFinalPathNameByHandle(h,0).casefold()!=("\\\\?\\"+str(path)).casefold():
            return None
        sd=win32security.GetSecurityInfo(h,win32security.SE_FILE_OBJECT,win32security.OWNER_SECURITY_INFORMATION)
        sid=win32security.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())
        if sid!=owner:
            return None
        size=(high<<32)+low
        if size<=0:
            return None
        win32file.SetFilePointer(h,max(0,size-LIMIT),0)
        _,raw=win32file.ReadFile(h,min(size,LIMIT))
    finally:
        h.Close()
    if size>LIMIT:
        raw=raw.partition(b"\n")[2]
    point=progress(raw)
    if point:
        return Sample((fact["pid"],fact["created"],volume,ih,il),size,point)


class TranscriptReader:
    """Restrict lookups to the verified local working directory and exact PID."""
    def __init__(self):
        self.paths={}

    def _sample(self,fact,identity):
        import win32file
        import win32security
        proc=psutil.Process(fact["pid"])
        if proc.create_time()!=fact["created"]:
            return None
        key=(fact["pid"],fact["created"])
        now=time.monotonic()
        expires,path=self.paths.get(key,(0,None))
        if expires>now and path is None:
            return None
        cwd=Path(proc.cwd())
        if not re.fullmatch(r"[A-Za-z]:",cwd.drive) or not cwd.is_absolute() or win32file.GetDriveType(cwd.anchor)!=3:
            return None
        if any(p.lstat().st_file_attributes&0x400 for p in (*reversed(cwd.parents),cwd)):
            return None
        if expires<=now or path.parent!=cwd:
            if len(self.paths)>512:
                self.paths.clear()
            self.paths[key]=(now+15,None)
            pattern="fluent-????????-??????-"+str(fact["pid"])+".trn"
            files=win32file.FindFilesW(str(cwd/pattern))
            if len(files)!=1:
                return None
            path=cwd/files[0][8]
            if not candidate(path.name,fact["pid"],fact["created"],files[0][1].timestamp()):
                return None
            self.paths[key]=(now+15,path)
        sid=win32security.LookupAccountName(None,identity[0])[0]
        result=_tail(path,fact,win32security.ConvertSidToStringSid(sid))
        if result and psutil.Process(fact["pid"]).create_time()==fact["created"]:
            return result

    def sample(self,members,identity):
        evidence=[]
        for fact in members:
            if not re.fullmatch(r"(?:fluent\d*|cx\d*|fl\d*|cortex)\.exe",fact["name"],re.I):
                continue
            try:
                value=self._sample(fact,identity)
                if value:
                    evidence.append(value)
            except Exception:
                continue
        return evidence[0] if len(evidence)==1 else None
