import ctypes, os, subprocess, sys, tempfile, time
from pathlib import Path
ORIG_ENV = dict(os.environ)
tmp = Path(tempfile.mkdtemp()); os.environ["APPDATA"] = str(tmp / "appdata")
sys.path.insert(0, os.getcwd())
import wx
from recorder.app import MainFrame
from recorder.settings import Settings
u = ctypes.windll.user32
def cls(h):
    b = ctypes.create_unicode_buffer(64); u.GetClassNameW(h, b, 64); t = ctypes.create_unicode_buffer(64); u.GetWindowTextW(h, t, 64); return f"{b.value}:{t.value}"
def key(vk, up=False): u.keybd_event(vk, 0, 2 if up else 0, 0)
def combo(*vks):
    for v in vks: key(v)
    for v in reversed(vks): key(v, True)
app = wx.App(False)
f = MainFrame(Settings(destination=str(tmp / "rec")), register_hotkeys=True)
f.Show(); helper = None; log = []
def focus_report(tag):
    fw = wx.Window.FindFocus()
    log.append((tag, "wxFocus=" + (type(fw).__name__ + ":" + fw.GetLabel() if fw else "None"),
                "fg=" + cls(u.GetForegroundWindow())))
def spawn():
    global helper
    u.AllowSetForegroundWindow(-1)
    helper = subprocess.Popen([sys.executable, sys.argv[1]], env=ORIG_ENV)
steps = [(lambda: (u.SetForegroundWindow(f.GetHandle()), f.btn_start.SetFocus()), 800),
         (lambda: f.do_action("start"), 1500),
         (spawn, 2500),
         (lambda: focus_report("helper in front"), 200),
         (lambda: combo(0x11, 0x12, 0x10, ord("S")), 2000),   # global Stop hotkey
         (lambda: focus_report("save dialog up"), 200),
         (lambda: combo(0x0D), 1500),                          # Enter = Save
         (lambda: focus_report("after save +1.5s"), 1500),
         (lambda: focus_report("after save +3s"), 200),
         (lambda: (helper and helper.kill(), f.Close(force=True)), 0)]
def run(i=0):
    fn, delay = steps[i]; fn()
    if i + 1 < len(steps): wx.CallLater(max(delay, 1), run, i + 1)
wx.CallLater(500, run)
app.MainLoop()
for l in log: print(*l)
