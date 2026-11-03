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
    """用户已在 Photoshop 保存框中确认文件名（含覆盖提示），这里按所选路径原子替换写入。"""
    os.replace(temporary, destination)
    return destination


def _export_png(app, window, native, cancel, temporary_name=None, on_temporary=None):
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
    if temporary_name is None:
        fd, filename = tempfile.mkstemp(prefix='.lumipin-png-', suffix='.png', dir=destination.parent)
    else:
        # 临时文件名由父进程指定：执行状态未确认时，父进程据此延迟清理残留文件。
        if Path(temporary_name).name != temporary_name or not temporary_name.startswith('.lumipin-png-'):
            raise ValueError('PNG 临时文件名无效')
        filename = str(destination.parent / temporary_name)
        fd = os.open(filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
    os.close(fd)
    temporary = Path(filename)
    try:
        if on_temporary is not None:
            on_temporary(temporary)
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


PSD_SOURCE_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var documentId = doc.id;
    var source = File.openDialog("选择要置入为智能对象的 PSD", "Photoshop 文档:*.psd", false);
    if (!source) return "cancelled";
    return "ready:" + documentId + "\n" + encodeURIComponent(source.fsName);
})()'''


def _place_psd_script(document_id, source):
    path_literal = json.dumps(str(source), ensure_ascii=True)
    return r'''(function () {
        if (!app.documents.length) return "no_document";
        var doc = app.activeDocument;
        if (doc.id !== DOCUMENT_ID) return "document_changed";
        var file = new File(SOURCE_PATH);
        if (!file.exists || !/\.psd$/i.test(file.name)) return "invalid_source";
        var currentPath = "";
        try { currentPath = doc.fullName.fsName; } catch (e) {}
        if (currentPath && currentPath.toLowerCase() === file.fsName.toLowerCase()) return "same_document";
        var previousState = doc.activeHistoryState;
        try {
            var descriptor = new ActionDescriptor();
            descriptor.putPath(charIDToTypeID("null"), file);
            descriptor.putBoolean(stringIDToTypeID("linked"), false);
            descriptor.putEnumerated(charIDToTypeID("FTcs"), charIDToTypeID("QCSt"), charIDToTypeID("Qcsa"));
            executeAction(charIDToTypeID("Plc "), descriptor, DialogModes.NO);
            if (doc.activeLayer.kind !== LayerKind.SMARTOBJECT) {
                doc.activeHistoryState = previousState;
                return "not_smart_object";
            }
            return "placed:" + encodeURIComponent(doc.activeLayer.name);
        } catch (e) {
            // 本次同步置入失败时恢复其前置状态，不留下半成品图层。
            doc.activeHistoryState = previousState;
            throw e;
        }
    })()'''.replace('DOCUMENT_ID', str(int(document_id))).replace('SOURCE_PATH', path_literal)


def _place_psd(app, window, native, cancel):
    result = str(app.DoJavaScript(PSD_SOURCE_SCRIPT))
    if result == 'no_document':
        raise ValueError('Photoshop 没有打开文档，请先打开要放入智能对象的文档')
    if result == 'cancelled':
        return '已取消置入 PSD'
    try:
        header, encoded_path = result.split('\n', 1)
        if not header.startswith('ready:'):
            raise ValueError()
        document_id = int(header[6:])
        source = Path(unquote(encoded_path))
        if not source.is_absolute() or source.suffix.lower() != '.psd' or not source.is_file():
            raise ValueError()
    except (ValueError, OSError) as exc:
        raise ValueError('请选择存在的 PSD 文件') from exc
    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('窗口已切换，未置入 PSD；请回到 Photoshop 重新唤出轮盘')
    result = str(app.DoJavaScript(_place_psd_script(document_id, source)))
    if result in ('no_document', 'document_changed'):
        raise ValueError('当前文档已切换，未置入 PSD；请重新唤出轮盘')
    if result == 'same_document':
        raise ValueError('请选择其他 PSD，不能将当前文档置入自身')
    if result == 'invalid_source':
        raise ValueError('PSD 文件已移动或不可用，请重新选择')
    if result == 'not_smart_object':
        raise ValueError('Photoshop 未生成智能对象，本次置入已撤回')
    if result.startswith('placed:'):
        return '已置入智能对象：' + unquote(result[7:]) + ' · 可在 Photoshop 中撤销'
    raise ValueError('Photoshop 未返回置入结果，请检查当前文档')


class _ProgressApp:
    def __init__(self, app, progress):
        self.app, self.progress = app, progress

    def DoJavaScript(self, script):
        self.progress('selecting' if script in (PNG_DESTINATION_SCRIPT, PSD_SOURCE_SCRIPT) else 'executing')
        return self.app.DoJavaScript(script)


def run_photoshop_action(action, window, native, cancel, progress=None, temporary_name=None, on_temporary=None):
    if action not in ("clear_guides", "export_png", "place_psd"):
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
        if progress:
            app = _ProgressApp(app, progress)
        check_cancelled(cancel)
        if not native.valid(window) or native.foreground() != window.hwnd:
            raise ValueError("窗口已切换，未执行动作；请回到 Photoshop 重新唤出轮盘")
        if action == 'export_png':
            # 仅在调用方提供时才传临时文件参数，保持原有四参数调用不变。
            extra = {key: value for key, value in (('temporary_name', temporary_name), ('on_temporary', on_temporary))
                     if value is not None}
            return _export_png(app, window, native, cancel, **extra)
        if action == 'place_psd':
            return _place_psd(app, window, native, cancel)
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


def probe_photoshop():
    """只读探测：连接已运行的 Photoshop 并读取版本号，不执行脚本、不改文档。

    Photoshop 仍在执行脚本或停在对话框时，这次 COM 调用会被拒绝或一直等待，由父进程的短时限兜底。
    """
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise ValueError("Photoshop 动作需要安装 pywin32，请更新 LumiPin 依赖") from exc
    pythoncom.CoInitialize()
    app = None
    try:
        app = win32com.client.GetActiveObject("Photoshop.Application")
        return str(app.Version)
    except pythoncom.com_error as exc:
        raise ValueError("Photoshop 暂时无法响应") from exc
    finally:
        app = None
        pythoncom.CoUninitialize()
