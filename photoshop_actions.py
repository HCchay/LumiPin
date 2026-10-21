"""仅连接已运行的 Photoshop，在后台执行内置脚本，不修改用户快捷键。"""
from task_control import check_cancelled


CLEAR_GUIDES_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var count = doc.guides.length;
    if (!count) return "empty";
    doc.suspendHistory("清除参考线", "app.activeDocument.guides.removeAll()");
    return "cleared:" + count;
})()'''


def run_photoshop_action(action, window, native, cancel):
    if action != "clear_guides":
        raise ValueError("未注册的 Photoshop 动作")
    if window.executable != "photoshop.exe" or not native.valid(window):
        raise ValueError("原 Photoshop 窗口已关闭，请重新唤出轮盘")
    check_cancelled(cancel)
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise ValueError("Photoshop 动作需要安装 pywin32，请更新 LumiPin 依赖") from exc
    pythoncom.CoInitialize()
    app = None
    try:
        # GetActiveObject 不会启动另一个 Photoshop 实例。
        app = win32com.client.GetActiveObject("Photoshop.Application")
        check_cancelled(cancel)
        if not native.valid(window) or native.foreground() != window.hwnd:
            raise ValueError("窗口已切换，未清除参考线；请回到 Photoshop 重新唤出轮盘")
        result = str(app.DoJavaScript(CLEAR_GUIDES_SCRIPT))
    except pythoncom.com_error as exc:
        raise ValueError("Photoshop 暂时无法执行，请关闭其对话框后重试") from exc
    finally:
        app = None
        pythoncom.CoUninitialize()
    if result == "no_document":
        raise ValueError("Photoshop 没有打开文档")
    if result == "empty":
        return "当前文档没有参考线"
    if result.startswith("cleared:") and result[8:].isdigit():
        return f"已清除 {result[8:]} 条参考线 · 可在 Photoshop 中撤销"
    raise ValueError("Photoshop 未返回执行结果，请检查当前文档")
