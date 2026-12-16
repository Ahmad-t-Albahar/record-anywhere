import ctypes, wx
app = wx.App(False)
f = wx.Frame(None, title="Helper foreground window"); p = wx.Panel(f); t = wx.TextCtrl(p, pos=(10, 10)); f.Show()
def grab():
    f.Raise(); ctypes.windll.user32.SetForegroundWindow(f.GetHandle()); t.SetFocus()
wx.CallLater(200, grab); wx.CallLater(14000, f.Destroy)
app.MainLoop()
