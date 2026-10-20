"""仅用本进程创建的屏幕外测试窗口验证 Win32 焦点与按键；不读取剪贴板。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import json
import os
import tempfile
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import QApplication, QWidget, QShortcut
from PyQt5.QtTest import QTest
from action_context import WindowsInput, WindowContext

app = QApplication.instance() or QApplication([])
app.setQuitOnLastWindowClosed(False)
native = WindowsInput()
original = native.snapshot()
if native.modifiers_down():
    raise RuntimeError("检测到用户仍按着修饰键，跳过真实按键探测")
target, panel = QWidget(None, Qt.Tool), QWidget(None, Qt.Tool)
events = []
shortcut = QShortcut(QKeySequence("Ctrl+S"), target)
shortcut.activated.connect(lambda: events.append("save"))
report = {}
try:
    for widget in (target, panel):
        widget.setAttribute(Qt.WA_ShowWithoutActivating)
        widget.setGeometry(-30000, -30000, 100, 60)
        widget.show()
    app.processEvents()
    source = WindowContext(int(target.winId()), os.getpid(), "native-test.exe")
    popup = WindowContext(int(panel.winId()), os.getpid(), "native-test.exe")
    report["source_activated"] = native.restore(source)
    assert report["source_activated"], "系统未授予测试窗口前台焦点"
    QTest.qWait(30)
    report["panel_activated"] = native.restore(popup)
    assert report["panel_activated"]
    try:
        native.send_shortcut(source, "Ctrl+S")
    except ValueError:
        report["wrong_foreground_blocked"] = True
    else:
        raise AssertionError("错误前台未阻止按键")
    assert native.restore(source)
    QTest.qWait(30)
    native.send_shortcut(source, "Ctrl+S")
    QTest.qWait(80)
    report["source_shortcut_received_once"] = events == ["save"]
    assert report["source_shortcut_received_once"], events
finally:
    target.close()
    panel.close()
    report["original_foreground_restored"] = native.restore(original) if original.hwnd else True
    output = Path(os.environ.get("LUMIPIN_ACTION_ARTIFACTS", str(Path(tempfile.gettempdir()) / "LumiPin-action-checks")))
    output.mkdir(parents=True, exist_ok=True)
    (output / "native-focus-probe.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))
