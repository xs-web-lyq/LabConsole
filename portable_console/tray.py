"""System-tray icon so closing the window hides it instead of quitting.

The tray runs its own Win32 message loop on a background thread and only
passes plain events ("show", "exit") back through a queue; all Tk calls stay
on the Tk thread.
"""
import queue
import threading

import win32api
import win32con
import win32gui

from portable_console.version import VERSION
CLASS_NAME = "LabConsoleTray."+VERSION
WM_TRAY = win32con.WM_USER + 20
WM_SHOW_REQUEST = win32con.WM_APP + 1  # Sent by a second launch of the console.
MENU_SHOW, MENU_EXIT, MENU_TASKS = 1001, 1002, 1003


class Tray:
    def __init__(self, icon_path, tip):
        self.events = queue.Queue()
        self.icon_path, self.tip = str(icon_path), tip
        self.hwnd = None
        self.ready = threading.Event()
        self.error = None
        threading.Thread(target=self.loop, daemon=True).start()
        self.ready.wait(5)
        if self.error or not self.hwnd:
            raise RuntimeError(self.error or "托盘图标未就绪")

    def loop(self):
        try:
            instance = win32api.GetModuleHandle(None)
            wc = win32gui.WNDCLASS()
            wc.hInstance = instance
            wc.lpszClassName = CLASS_NAME
            wc.lpfnWndProc = self.proc
            try:
                win32gui.RegisterClass(wc)
            except win32gui.error:
                pass  # Already registered in this process.
            self.taskbar_created = win32gui.RegisterWindowMessage("TaskbarCreated")
            self.hwnd = win32gui.CreateWindow(CLASS_NAME, CLASS_NAME, 0, 0, 0, 0, 0, 0, 0, instance, None)
            size = win32api.GetSystemMetrics(win32con.SM_CXSMICON)
            try:
                self.icon = win32gui.LoadImage(0, self.icon_path, win32con.IMAGE_ICON, size, size, win32con.LR_LOADFROMFILE)
            except win32gui.error:
                self.icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            self.add()
        except Exception as exc:
            self.error = str(exc)
            self.ready.set()
            return
        self.ready.set()
        win32gui.PumpMessages()

    def add(self):
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (self.hwnd, 0, flags, WM_TRAY, self.icon, self.tip))

    def proc(self, hwnd, message, wparam, lparam):
        if message == WM_TRAY:
            if lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
                self.events.put("show")
            elif lparam == win32con.WM_RBUTTONUP:
                self.menu()
            return 0
        if message == WM_SHOW_REQUEST:
            self.events.put("show")
            return 0
        if message == win32con.WM_COMMAND:
            self.events.put({MENU_SHOW: "show", MENU_EXIT: "exit", MENU_TASKS: "tasks"}.get(win32api.LOWORD(wparam), ""))
            return 0
        if message == getattr(self, "taskbar_created", None):
            self.add()  # Explorer restarted; the icon must be added again.
            return 0
        if message == win32con.WM_DESTROY:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
            except win32gui.error:
                pass
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def menu(self):
        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_SHOW, "打开控制台")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_TASKS, "本机任务明细")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_EXIT, "退出控制台")
        win32gui.SetMenuDefaultItem(menu, MENU_SHOW, False)
        x, y = win32gui.GetCursorPos()
        win32gui.SetForegroundWindow(self.hwnd)  # Required so the menu closes when clicking elsewhere.
        win32gui.TrackPopupMenu(menu, win32con.TPM_LEFTALIGN | win32con.TPM_RIGHTBUTTON, x, y, 0, self.hwnd, None)
        win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
        win32gui.DestroyMenu(menu)

    def notify(self, title, text):
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, (self.hwnd, 0, win32gui.NIF_INFO, WM_TRAY, self.icon, self.tip, text, 10000, title, win32gui.NIIF_INFO))
        except win32gui.error:
            pass

    def stop(self):
        if self.hwnd:
            win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)


def request_show():
    """Ask an already running console (possibly hidden in the tray) to show itself."""
    hwnd = win32gui.FindWindow(CLASS_NAME, None)
    if hwnd:
        win32gui.PostMessage(hwnd, WM_SHOW_REQUEST, 0, 0)
        return True
    return False
