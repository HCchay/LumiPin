"""在 Photoshop 中将当前选区复制到新文档，按原画布保存分层 PSD。"""
import json
import os
from pathlib import Path
import re
import struct
import tempfile
from urllib.parse import unquote

from photoshop_protocol import VerifiedPhotoshopFailure, is_export_temporary
from photoshop_rename_layers import LAYER_HELPERS_JS
from task_control import check_cancelled


PSD_DESTINATION_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    LAYER_HELPERS
    var doc = app.activeDocument, id = doc.id, ids = selectedLayerIDs(doc);
    if (!ids.length) return "no_selection";
    if (doc.width.as("px") > 30000 || doc.height.as("px") > 30000) return "too_large";
    var name = ids.length == 1 ? getLayer(ids[0]).getString(s("name"))
                               : doc.name.replace(/\.[^.]+$/, "") + "_选中图层";
    name = name.replace(/[<>:"\/\\|?*%\x00-\x1f]/g, "_").replace(/\.psd$/i, "")
               .replace(/^[. ]+|[. ]+$/g, "");
    if (!name || /^(con|prn|aux|nul|com\d|lpt\d)(\.|$)/i.test(name)) name = "选中图层";
    var folder = Folder.myDocuments;
    try { if (doc.path.exists) folder = doc.path; } catch (unsaved) {}
    var base = folder.fsName + "/" + name;
    var file = new File(base + ".psd");
    // 预填未占用的文件名，尽量避免弹出系统覆盖提示。正式写入时再原子防重名。
    for (var i = 2; i <= 100 && file.exists; i++) file = new File(base + "_" + i + ".psd");
    var dest = file.saveDlg("将选中图层另存为 PSD", "Photoshop 文档:*.psd");
    if (!dest) return "cancelled";
    return "ready:" + id + ":" + ids.join(",") + "\n" + encodeURIComponent(dest.fsName);
})()'''.replace('LAYER_HELPERS', LAYER_HELPERS_JS)


def _save_script(document_id, selection, output):
    # Photoshop 的“复制图层 → 新建文档”一次复制整个选区，保留顺序、组、蒙版与智能对象。
    return r'''(function () {
        LAYER_HELPERS
        if (!app.documents.length || app.activeDocument.id !== DOCUMENT_ID) return "document_changed";
        var source = app.activeDocument;
        if (selectedLayerIDs(source).join(",") !== SELECTION) return "selection_changed";
        var width = Math.round(source.width.as("px")), height = Math.round(source.height.as("px"));
        var dialogs = app.displayDialogs, count = app.documents.length, copy = null;
        try {
            app.displayDialogs = DialogModes.NO;
            var desc = new ActionDescriptor(), docRef = new ActionReference(), layers = new ActionReference();
            docRef.putClass(s("document"));
            desc.putReference(s("null"), docRef);
            layers.putEnumerated(s("layer"), s("ordinal"), s("targetEnum"));
            desc.putReference(s("using"), layers);
            executeAction(s("make"), desc, DialogModes.NO);
            if (app.documents.length !== count + 1 || app.activeDocument.id === source.id) return "copy_failed";
            copy = app.activeDocument;
            if (Math.round(copy.width.as("px")) !== width || Math.round(copy.height.as("px")) !== height)
                return "size_changed";
            var opts = new PhotoshopSaveOptions();
            opts.layers = true;
            opts.embedColorProfile = true;
            copy.saveAs(new File(OUTPUT_PATH), opts, true, Extension.LOWERCASE);
            return "written:" + width + "," + height;
        } catch (err) {
            return "failed:" + encodeURIComponent(err.message || String(err));
        } finally {
            try {
                if (copy) copy.close(SaveOptions.DONOTSAVECHANGES);
            } finally {
                app.displayDialogs = dialogs;
                if (app.activeDocument.id !== source.id) app.activeDocument = source;
            }
        }
    })()'''.replace('LAYER_HELPERS', LAYER_HELPERS_JS).replace('DOCUMENT_ID', str(int(document_id))).replace(
        'SELECTION', json.dumps(selection)).replace('OUTPUT_PATH', json.dumps(str(output)))


def _verify_psd(path, result):
    """核对标准 PSD 头、画布尺寸及三个变长区段，拒绝 PSB 和不完整的临时文件。"""
    with path.open('rb') as data:
        header = data.read(26)
        if len(header) == 26 and header[:6] == b'8BPS\x00\x01':
            height, width = struct.unpack_from('>II', header, 14)
            if width and height and result == f'written:{width},{height}':
                for _ in range(3):
                    length = data.read(4)
                    if len(length) != 4:
                        break
                    data.seek(int.from_bytes(length, 'big'), os.SEEK_CUR)
                else:
                    if len(data.read(3)) == 3:
                        return
    raise VerifiedPhotoshopFailure('PSD 文件或尺寸校验失败，未发布文件')


def _publish_new(temporary, destination):
    # 只新增文件，避免漏输扩展名、同名或并发保存时覆盖原稿。
    for index in range(1, 10001):
        target = destination if index == 1 else destination.with_name(f'{destination.stem}_{index}.psd')
        try:
            if os.name == 'nt':
                temporary.rename(target)  # Windows rename 不替换已存在的文件
            else:
                os.link(temporary, target)
            return target
        except FileExistsError:
            continue
    raise VerifiedPhotoshopFailure('同名文件过多，请换一个文件名')


def save_layers_psd(app, window, native, cancel, temporary_name=None, on_temporary=None):
    result = str(app.DoJavaScript(PSD_DESTINATION_SCRIPT))
    if result == 'cancelled':
        return '已取消图层另存 PSD'
    if result == 'no_document':
        raise ValueError('Photoshop 没有打开文档')
    if result == 'no_selection':
        raise ValueError('请先在 Photoshop 选中图层或组')
    if result == 'too_large':
        raise ValueError('原画布超过 PSD 的 30000 像素限制，请在 Photoshop 中另存为 PSB')
    header, _, encoded = result.partition('\n')
    match = re.fullmatch(r'ready:(\d+):(\d+(?:,\d+)*)', header)
    destination = Path(unquote(encoded))
    if not match or not destination.is_absolute() or not destination.name or not destination.parent.is_dir():
        raise ValueError('Photoshop 未返回有效选区或保存位置')
    if destination.suffix.lower() != '.psd':
        destination = destination.with_name(destination.name + '.psd')
    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('窗口已切换，未另存 PSD，请重新唤出轮盘')
    if temporary_name is None:
        fd, filename = tempfile.mkstemp(prefix='.lumipin-psd-', suffix='.psd', dir=destination.parent)
        os.close(fd)
        temporary = Path(filename)
    else:
        if not is_export_temporary(temporary_name, 'save_layers_psd'):
            raise ValueError('PSD 临时文件名无效')
        temporary = destination.parent / temporary_name
        temporary.touch(exist_ok=False)
    try:
        if on_temporary is not None:
            on_temporary(temporary)
        check_cancelled(cancel)
        result = str(app.DoJavaScript(_save_script(*match.groups(), temporary)))
        if result in ('document_changed', 'selection_changed'):
            raise VerifiedPhotoshopFailure('文档或选中图层已变化，未另存 PSD')
        if result in ('copy_failed', 'size_changed'):
            raise VerifiedPhotoshopFailure('无法按原画布尺寸复制所选图层，未另存 PSD')
        if result.startswith('failed:'):
            raise VerifiedPhotoshopFailure('Photoshop 无法另存 PSD：' + unquote(result[7:])[:300])
        try:
            _verify_psd(temporary, result)
            check_cancelled(cancel)
            return '已另存 PSD：' + str(_publish_new(temporary, destination))
        except OSError as exc:
            raise VerifiedPhotoshopFailure('无法写入 PSD，请检查目录权限和文件名') from exc
    finally:
        temporary.unlink(missing_ok=True)
