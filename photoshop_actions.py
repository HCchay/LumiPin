"""仅连接已运行的 Photoshop，在后台执行内置脚本，不修改用户快捷键。"""
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import unquote

from task_control import check_cancelled


CLEAR_GUIDES_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var count = doc.guides.length;
    if (!count) return "empty";
    doc.suspendHistory("清除参考线", "app.activeDocument.guides.removeAll()");
    return "cleared:" + count;
})()'''


PNG_DESTINATION_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var name = doc.name.replace(/\.[^.]+$/, "").replace(/[<>:"\/\\|?*\x00-\x1f]/g, "_");
    if (!name) name = "画布";
    var folder = null;
    try { folder = doc.path; } catch (e) {}
    var destination;
    if (folder && folder.exists) {
        destination = new File(folder.fsName + "/" + name + ".png").saveDlg("导出当前画布为 PNG", "PNG 图片:*.png");
    } else {
        destination = File.saveDialog("导出当前画布为 PNG", "PNG 图片:*.png");
    }
    if (!destination) return "cancelled";
    return "ready:" + doc.id + "\n" + encodeURIComponent(destination.fsName);
})()'''


def _png_export_script(document_id, output):
    # 路径通过 JSON 编码为字符串，不能作为脚本拼接执行。
    path_literal = json.dumps(str(output), ensure_ascii=True)
    return r'''(function () {
        if (!app.documents.length) return "no_document";
        var source = app.activeDocument;
        if (source.id !== DOCUMENT_ID) return "document_changed";
        var copy = null;
        var dialogs = app.displayDialogs;
        try {
            app.displayDialogs = DialogModes.NO;
            var width = source.width.as("px"), height = source.height.as("px");
            copy = source.duplicate("LumiPin PNG 临时副本", true);
            copy.selection.deselect();
            if (copy.mode === DocumentMode.BITMAP) copy.changeMode(ChangeMode.GRAYSCALE);
            if (copy.mode !== DocumentMode.RGB) copy.changeMode(ChangeMode.RGB);
            copy.bitsPerChannel = BitsPerChannelType.EIGHT;
            var options = new PNGSaveOptions();
            options.compression = 6;
            options.interlaced = false;
            copy.saveAs(new File(OUTPUT_PATH), options, true, Extension.LOWERCASE);
            return "written:" + width + "," + height;
        } finally {
            try {
                if (copy) copy.close(SaveOptions.DONOTSAVECHANGES);
            } finally {
                app.displayDialogs = dialogs;
                app.activeDocument = source;
            }
        }
    })()'''.replace('DOCUMENT_ID', str(int(document_id))).replace('OUTPUT_PATH', path_literal)


def _publish_png(temporary, destination):
    """Windows rename 原子提交且拒绝覆盖；编号在提交时检查，避免竞争覆盖。"""
    for number in range(1, 10001):
        target = destination if number == 1 else destination.with_name(f'{destination.stem}-{number}.png')
        try:
            if os.name == 'nt':
                os.rename(temporary, target)
            else:
                os.link(temporary, target)
                temporary.unlink()
            return target
        except FileExistsError:
            continue
    raise ValueError('同名 PNG 过多，请换一个文件名或保存位置')


def _export_png(app, window, native, cancel):
    result = str(app.DoJavaScript(PNG_DESTINATION_SCRIPT))
    if result == 'no_document':
        raise ValueError('Photoshop 没有打开文档')
    if result == 'cancelled':
        return '已取消导出 PNG'
    try:
        header, encoded_path = result.split('\n', 1)
        if not header.startswith('ready:'):
            raise ValueError()
        document_id = int(header[6:])
        destination = Path(unquote(encoded_path)).with_suffix('.png')
        if not destination.is_absolute() or not destination.parent.is_dir():
            raise ValueError()
    except (ValueError, OSError) as exc:
        raise ValueError('Photoshop 未返回有效保存位置，请重试') from exc
    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('窗口已切换，未导出 PNG；请回到 Photoshop 重新唤出轮盘')
    fd, filename = tempfile.mkstemp(prefix='.lumipin-png-', suffix='.png', dir=destination.parent)
    os.close(fd)
    temporary = Path(filename)
    try:
        result = str(app.DoJavaScript(_png_export_script(document_id, temporary)))
        if result in ('no_document', 'document_changed'):
            raise ValueError('当前文档已切换，未导出 PNG；请重新唤出轮盘')
        try:
            if not result.startswith('written:'):
                raise ValueError()
            expected = tuple(float(v) for v in result[8:].split(','))
            from PIL import Image
            with Image.open(temporary) as image:
                if image.format != 'PNG' or image.size != expected:
                    raise ValueError()
                image.verify()
            with Image.open(temporary) as image:
                image.load()
        except (ValueError, OSError) as exc:
            raise ValueError('PNG 输出验证失败，没有发布文件；请检查当前文档') from exc
        check_cancelled(cancel)
        published = _publish_png(temporary, destination)
        return '已导出 PNG：' + str(published)
    finally:
        temporary.unlink(missing_ok=True)


def run_photoshop_action(action, window, native, cancel):
    if action not in ("clear_guides", "export_png"):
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
            raise ValueError("窗口已切换，未执行动作；请回到 Photoshop 重新唤出轮盘")
        if action == 'export_png':
            return _export_png(app, window, native, cancel)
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
