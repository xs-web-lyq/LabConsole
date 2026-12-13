"""Exclude duplicate monitoring hosts before any database migration."""
import hashlib
from pathlib import Path


class HostGuard:
    def __init__(self,folder,pipe,probe=None):
        self.folder,self.pipe,self.probe=Path(folder),pipe,probe
        self.handle=None

    def __enter__(self):
        import win32api
        import win32event
        key=hashlib.sha256(str(self.folder.resolve()).casefold().encode()).hexdigest()
        self.handle=win32event.CreateMutex(None,True,"Global\\LabConsole.Monitor."+key)
        if win32api.GetLastError()==183:
            self.handle.Close()
            self.handle=None
            raise RuntimeError("本机监控后台已运行；未迁移或修改登记库")
        try:
            if self.probe is None:
                from agent.ipc import call
                probe=lambda:call(self.pipe,{"action":"upgrade_status"},timeout_ms=1000)
            else:
                probe=self.probe
            try:
                probe()
            except Exception as error:
                if getattr(error,"winerror",None) not in (2,3,53) and not isinstance(error,FileNotFoundError):
                    raise RuntimeError("已有登记服务或状态无法核实；未迁移登记库，请通过修复/更新服务升级") from None
            else:
                raise RuntimeError("已有登记服务；未迁移登记库，请通过修复/更新服务升级")
            return self
        except Exception:
            self.__exit__(None,None,None)
            raise

    def __exit__(self,*args):
        if self.handle is not None:
            import win32event
            try:
                win32event.ReleaseMutex(self.handle)
            finally:
                self.handle.Close()
                self.handle=None
