"""仅连接已运行的 Photoshop，在后台执行内置动作脚本。"""
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import unquote
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr

import app_paths
from photoshop_rename_layers import LAYER_HELPERS_JS, RENAME_LAYER_PLAN_SCRIPT, rename_layers
from photoshop_save_layers import PSD_DESTINATION_SCRIPT, save_layers_psd
from photoshop_protocol import ACTIONS, UNCERTAIN, VerifiedPhotoshopFailure
from task_control import check_cancelled


CLEAR_GUIDES_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var count = doc.guides.length;
    if (!count) return "empty";
    doc.suspendHistory("清除参考线", "app.activeDocument.guides.removeAll()");
    return "cleared:" + count;
})()'''


CONVERT_SMART_OBJECT_SCRIPT = r'''var lumiPinConvertSmartObjects;
(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    LAYER_HELPERS
    var ids = selectedLayerIDs(doc);
    if (!ids.length) return "no_selection";

    function selectLayer(id, add) {
        var ref = new ActionReference(), desc = new ActionDescriptor();
        ref.putIdentifier(s("layer"), id);
        desc.putReference(s("null"), ref);
        desc.putBoolean(s("makeVisible"), false);
        if (add) desc.putEnumerated(s("selectionModifier"), s("selectionModifierType"), s("addToSelection"));
        executeAction(s("select"), desc, DialogModes.NO);
    }

    var smart = s("smartObject"), userMask = s("hasUserMask"), vectorMask = s("hasVectorMask");
    function hasLayerMask(layer) {
        return (layer.hasKey(userMask) && layer.getBoolean(userMask)) ||
               (layer.hasKey(vectorMask) && layer.getBoolean(vectorMask));
    }

    // 只重新封装仍带外部图层蒙版的智能对象，避免重复调用时继续套层。
    var targets = {}, remaining = 0;
    for (var i = 0; i < ids.length; i++) {
        var info = getLayer(ids[i]), isSmart = info.hasKey(smart);
        if (isSmart && !hasLayerMask(info)) continue;
        targets[ids[i]] = isSmart ? "rewrap" : "convert";
        remaining++;
    }
    if (!remaining) return "already_smart";

    var previous = doc.activeHistoryState, primary = doc.activeLayer.id, complete = false;
    try {
        lumiPinConvertSmartObjects = function () {
            var resultIDs = [], activeResult = null;
            for (var j = 0; j < ids.length; j++) {
                var id = ids[j], resultID = id;
                if (targets[id]) {
                    // 原生命令会合并当前选区，因此每次只选一个图层再执行。
                    selectLayer(id, false);
                    var visible = doc.activeLayer.visible;
                    executeAction(s("newPlacedLayer"), undefined, DialogModes.NO);
                    var converted = doc.activeLayer;
                    if (converted.kind !== LayerKind.SMARTOBJECT) throw new Error("未生成智能对象");
                    if (targets[id] === "rewrap" && hasLayerMask(getLayer(converted.id)))
                        throw new Error("蒙版仍在智能对象外部");
                    if (converted.visible !== visible) converted.visible = visible;
                    resultID = converted.id;
                }
                if (id === primary) activeResult = resultID;
                else resultIDs.push(resultID);
            }
            // 重新选中每个结果，并最后选原主选图层对应的对象。
            if (activeResult !== null) resultIDs.push(activeResult);
            for (var k = 0; k < resultIDs.length; k++) selectLayer(resultIDs[k], k > 0);
            complete = true;
        };
        doc.suspendHistory("逐个转为智能对象", "lumiPinConvertSmartObjects()");
        if (!complete) throw new Error("智能对象转换未完成");
        return "converted:" + remaining;
    } catch (error) {
        try { doc.activeHistoryState = previous; }
        catch (rollback) { return "restore_failed"; }
        return "convert_failed";
    } finally {
        lumiPinConvertSmartObjects = null;
    }
})()'''.replace('LAYER_HELPERS', LAYER_HELPERS_JS)


RASTERIZE_LAYERS_SCRIPT = r'''var lumiPinRasterizeLayers;
(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    LAYER_HELPERS
    var ids = selectedLayerIDs(doc);
    if (!ids.length) return "no_selection";

    var kindKey = s("layerKind"), vectorKey = s("hasVectorMask"), pixel = 1;
    // Action Manager 的文字、形状、智能对象、视频、3D 和填充图层类型。
    var rasterizable = {3: true, 4: true, 5: true, 6: true, 8: true, 9: true, 10: true, 11: true};
    function hasVectorMask(info) {
        return info.hasKey(vectorKey) && info.getBoolean(vectorKey);
    }
    var targets = [];
    for (var i = 0; i < ids.length; i++) {
        var info = getLayer(ids[i]), kind = info.getInteger(kindKey);
        if (rasterizable[kind] || (kind === pixel && hasVectorMask(info))) {
            targets.push({id: ids[i], maskOnly: kind === pixel});
        }
    }
    if (!targets.length) return "nothing_to_rasterize";

    var previous = doc.activeHistoryState, complete = false;
    try {
        lumiPinRasterizeLayers = function () {
            var ref = new ActionReference(), desc = new ActionDescriptor();
            ref.putEnumerated(s("layer"), s("ordinal"), s("targetEnum"));
            desc.putReference(s("null"), ref);
            // Photoshop 原生命令按选区分别转换，保留图层 ID，不合并图层。
            executeAction(s("rasterizeLayer"), desc, DialogModes.NO);
            for (var j = 0; j < targets.length; j++) {
                var target = targets[j], result = getLayer(target.id);
                if (result.getInteger(kindKey) !== pixel || (target.maskOnly && hasVectorMask(result)))
                    throw new Error("选中图层未完成栅格化");
            }
            complete = true;
        };
        doc.suspendHistory("栅格化选中图层", "lumiPinRasterizeLayers()");
        if (!complete) throw new Error("栅格化未完成");
        return "rasterized:" + targets.length;
    } catch (error) {
        try { doc.activeHistoryState = previous; }
        catch (rollback) { return "restore_failed"; }
        return "rasterize_failed";
    } finally {
        lumiPinRasterizeLayers = null;
    }
})()'''.replace('LAYER_HELPERS', LAYER_HELPERS_JS)


# Photoshop 首选项「透明度与色域」中的自定义纯深灰底（#333333）：
# 双格颜色（FrgC / BckC）均设为同一深灰，使透明区域呈现无格子的纯深灰底，不改动文档图层与导出透明度。
TOGGLE_BACKDROP_SCRIPT = r'''(function () {
    var c = charIDToTypeID, s = stringIDToTypeID;
    function readPrefs() {
        var r = new ActionReference();
        r.putProperty(c("Prpr"), c("TrnP"));
        r.putEnumerated(c("capp"), c("Ordn"), c("Trgt"));
        return executeActionGet(r).getObjectValue(c("TrnP"));
    }
    function rgbOf(desc, key) {
        if (!desc.hasKey(key)) return null;
        var col = desc.getObjectValue(key);
        return [
            Math.round(col.getDouble(c("Rd  "))),
            Math.round(col.getDouble(c("Grn "))),
            Math.round(col.getDouble(c("Bl  ")))
        ];
    }
    function isSolidDarkGray(prefs) {
        if (!prefs.hasKey(c("TrnG")) || prefs.getEnumerationValue(c("TrnG")) === s("none")) return false;
        if (!prefs.hasKey(c("TrnC")) || prefs.getEnumerationValue(c("TrnC")) !== c("Cst ")) return false;
        var fg = rgbOf(prefs, c("FrgC")), bg = rgbOf(prefs, c("BckC"));
        if (!fg || !bg) return false;
        return Math.abs(fg[0] - bg[0]) <= 2 && Math.abs(fg[1] - bg[1]) <= 2 && Math.abs(fg[2] - bg[2]) <= 2
            && Math.abs(fg[0] - fg[1]) <= 6 && Math.abs(fg[1] - fg[2]) <= 6
            && fg[0] >= 12 && fg[0] <= 96;
    }
    var current = readPrefs();
    var toTransparent = isSolidDarkGray(current);
    var ref = new ActionReference();
    ref.putProperty(c("Prpr"), c("TrnP"));
    ref.putEnumerated(c("capp"), c("Ordn"), c("Trgt"));
    var nextPrefs = new ActionDescriptor();
    nextPrefs.putEnumerated(s("transparencyGamutPreferences"), s("transparencyGamutPreferences"), s("medium"));
    if (toTransparent) {
        nextPrefs.putEnumerated(s("transparencyGridColors"), s("transparencyGridColorsType"), s("light"));
    } else {
        nextPrefs.putEnumerated(s("transparencyGridColors"), s("transparencyGridColorsType"), c("Cst "));
        var c1 = new ActionDescriptor();
        c1.putDouble(c("Rd  "), 51);
        c1.putDouble(c("Grn "), 51);
        c1.putDouble(c("Bl  "), 51);
        nextPrefs.putObject(c("FrgC"), c("RGBC"), c1);
        var c2 = new ActionDescriptor();
        c2.putDouble(c("Rd  "), 51);
        c2.putDouble(c("Grn "), 51);
        c2.putDouble(c("Bl  "), 51);
        nextPrefs.putObject(c("BckC"), c("RGBC"), c2);
    }
    var cmd = new ActionDescriptor();
    cmd.putReference(c("null"), ref);
    cmd.putObject(c("T   "), c("TrnP"), nextPrefs);
    executeAction(c("setd"), cmd, DialogModes.NO);
    var updated = readPrefs();
    if (toTransparent) {
        if (!updated.hasKey(c("TrnC")) || updated.getEnumerationValue(c("TrnC")) !== s("light")) return "verify_failed";
    } else {
        if (!isSolidDarkGray(updated)) return "verify_failed";
    }
    var opaqueBg = false;
    if (app.documents.length > 0) {
        try {
            var bgLayer = app.activeDocument.backgroundLayer;
            if (bgLayer && bgLayer.visible) opaqueBg = true;
        } catch (e) {}
    }
    var state = toTransparent ? "transparent" : "dark_gray";
    return opaqueBg ? (state + ":opaque_bg") : state;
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


# 保留内部动作标识，兼容已有收藏、排序和工作进程协议；文件类型由 Photoshop 判断。
PSD_SOURCE_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var documentId = doc.id;
    var source = File.openDialog("选择要置入为智能对象的文件", "所有文件:*.*", false);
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
        if (!file.exists) return "invalid_source";
        var currentPath = "";
        try { currentPath = doc.fullName.fsName; } catch (e) {}
        if (currentPath && currentPath.toLowerCase() === file.fsName.toLowerCase()) return "same_document";
        var previousState = doc.activeHistoryState, documentChanged = false;
        try {
            var descriptor = new ActionDescriptor();
            descriptor.putPath(charIDToTypeID("null"), file);
            descriptor.putBoolean(stringIDToTypeID("linked"), false);
            descriptor.putEnumerated(charIDToTypeID("FTcs"), charIDToTypeID("QCSt"), charIDToTypeID("Qcsa"));
            if (!app.documents.length || app.activeDocument.id !== DOCUMENT_ID) return "document_changed";
            executeAction(charIDToTypeID("Plc "), descriptor, DialogModes.NO);
            documentChanged = !app.documents.length || app.activeDocument.id !== DOCUMENT_ID;
            if (documentChanged) throw new Error("置入期间当前文档已切换");
            if (doc.activeLayer.kind !== LayerKind.SMARTOBJECT) {
                doc.activeHistoryState = previousState;
                return "not_smart_object";
            }
            return "placed:" + encodeURIComponent(doc.activeLayer.name);
        } catch (e) {
            documentChanged = documentChanged || !app.documents.length || app.activeDocument.id !== DOCUMENT_ID;
            // 原文档的历史回滚失败，或者命令期间文档切换时，不能告诉用户已完整撤回。
            try {
                doc.activeHistoryState = previousState;
            } catch (rollback) {
                return "place_uncertain:" + encodeURIComponent("无法恢复原文档状态");
            }
            return (documentChanged ? "place_uncertain:" : "place_failed:") + encodeURIComponent(e.message || String(e));
        }
    })()'''.replace('DOCUMENT_ID', str(int(document_id))).replace('SOURCE_PATH', path_literal)


def _place_psd(app, window, native, cancel):
    result = str(app.DoJavaScript(PSD_SOURCE_SCRIPT))
    if result == 'no_document':
        raise ValueError('Photoshop 没有打开文档，请先打开要放入智能对象的文档')
    if result == 'cancelled':
        return '已取消置入文件'
    try:
        header, encoded_path = result.split('\n', 1)
        if not header.startswith('ready:'):
            raise ValueError()
        document_id = int(header[6:])
        source = Path(unquote(encoded_path))
        if not source.is_absolute() or not source.is_file():
            raise ValueError()
    except (ValueError, OSError) as exc:
        raise ValueError('请选择存在的文件') from exc
    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('窗口已切换，未置入文件；请回到 Photoshop 重新唤出轮盘')
    result = str(app.DoJavaScript(_place_psd_script(document_id, source)))
    if result in ('no_document', 'document_changed'):
        raise VerifiedPhotoshopFailure('当前文档已切换，未置入文件；请重新唤出轮盘')
    if result == 'same_document':
        raise VerifiedPhotoshopFailure('请选择其他文件，不能将当前文档置入自身')
    if result == 'invalid_source':
        raise VerifiedPhotoshopFailure('文件已移动或不可用，请重新选择')
    if result.startswith('place_failed:'):
        detail = unquote(result[len('place_failed:'):])[:400]
        raise VerifiedPhotoshopFailure('Photoshop 无法置入此文件，请检查格式是否支持、文件是否完整；本次置入已撤回。'
                                       + ('\n' + detail if detail else ''))
    if result.startswith('place_uncertain:'):
        detail = unquote(result[len('place_uncertain:'):])[:400]
        raise ValueError('无法确认 Photoshop 置入结果：' + detail + '。' + UNCERTAIN)
    if result == 'not_smart_object':
        raise VerifiedPhotoshopFailure('Photoshop 未生成智能对象，本次置入已撤回')
    if result.startswith('placed:'):
        return '已置入智能对象：' + unquote(result[7:]) + ' · 可在 Photoshop 中撤销'
    raise ValueError('Photoshop 未返回置入结果，请检查当前文档')


def _place_files_script(sources):
    paths = json.dumps(list(sources), ensure_ascii=True)
    return r'''(function () {
        if (!app.documents.length) return "no_document";
        var doc = app.activeDocument, documentId = doc.id;
        var paths = SOURCE_PATHS, files = [], currentPath = "";
        try { currentPath = doc.fullName.fsName; } catch (e) {}
        // 整批预检完成后才创建图层，不会把当前 PSD 置入自身。
        for (var i = 0; i < paths.length; i++) {
            var file = new File(paths[i]);
            if (!file.exists) return "invalid_source";
            if (currentPath && currentPath.toLowerCase() === file.fsName.toLowerCase()) return "same_document";
            files.push(file);
        }
        var previousState = doc.activeHistoryState, documentChanged = false, attempted = false;
        function verifyDocument() {
            if (!app.documents.length || app.activeDocument.id !== documentId) {
                documentChanged = true;
                throw new Error("置入期间当前文档已切换");
            }
        }
        try {
            for (var i = 0; i < files.length; i++) {
                var descriptor = new ActionDescriptor();
                descriptor.putPath(charIDToTypeID("null"), files[i]);
                descriptor.putBoolean(stringIDToTypeID("linked"), false);
                descriptor.putEnumerated(charIDToTypeID("FTcs"), charIDToTypeID("QCSt"), charIDToTypeID("Qcsa"));
                verifyDocument();
                attempted = true;
                executeAction(charIDToTypeID("Plc "), descriptor, DialogModes.NO);
                verifyDocument();
                if (doc.activeLayer.kind !== LayerKind.SMARTOBJECT) throw new Error("未生成智能对象");
            }
            return "placed_files:" + files.length;
        } catch (e) {
            if (!attempted) return "place_rejected:" + encodeURIComponent(e.message || String(e));
            documentChanged = documentChanged || !app.documents.length || app.activeDocument.id !== documentId;
            try {
                doc.activeHistoryState = previousState;
            } catch (rollback) {
                return "place_uncertain:" + encodeURIComponent("无法恢复原文档状态");
            }
            return (documentChanged ? "place_uncertain:" : "place_failed:") + encodeURIComponent(e.message || String(e));
        }
    })()'''.replace('SOURCE_PATHS', paths)


def _check_place_target(window, native):
    # 资源管理器动作没有焦点依赖，但不能越过 Photoshop 的模态弹窗。
    if not native.valid(window):
        raise ValueError('Photoshop 窗口已关闭，未置入图片')
    if not native.enabled(window):
        raise ValueError('Photoshop 有打开的对话框，请关闭后重试')


def _place_files(app, window, native, cancel, sources):
    from photoshop_protocol import validate_place_sources
    from explorer_actions import PHOTOSHOP_EXTENSIONS
    sources = validate_place_sources(sources)
    for source in sources:
        check_cancelled(cancel)
        path = Path(source)
        if not path.is_file() or path.suffix.lower() not in PHOTOSHOP_EXTENSIONS:
            raise ValueError('选区包含不存在或不支持置入的文件，请只选择图片、PSD、PSB 等素材')
    _check_place_target(window, native)
    check_cancelled(cancel)
    result = str(app.DoJavaScript(_place_files_script(sources)))
    if result == 'no_document':
        raise VerifiedPhotoshopFailure('Photoshop 没有打开文档，请先打开要置入图片的文档')
    if result == 'same_document':
        raise VerifiedPhotoshopFailure('选区包含当前 Photoshop 文档，不能将文档置入自身')
    if result == 'invalid_source':
        raise VerifiedPhotoshopFailure('选中的文件已移动或不可用，未置入图片')
    if result.startswith('place_rejected:'):
        raise VerifiedPhotoshopFailure('未置入图片：' + unquote(result[len('place_rejected:'):])[:400])
    if result.startswith('place_failed:'):
        raise VerifiedPhotoshopFailure('置入失败，本批新增图层已撤回：' + unquote(result[len('place_failed:'):])[:400])
    if result.startswith('place_uncertain:'):
        detail = unquote(result[len('place_uncertain:'):])[:400]
        raise ValueError('无法确认 Photoshop 置入结果：' + detail + '。' + UNCERTAIN)
    if result == 'placed_files:' + str(len(sources)):
        return f'已向当前 PS 文档置入 {len(sources)} 个智能对象 · 可在 Photoshop 中撤销'
    raise ValueError('Photoshop 未返回置入结果，请检查当前文档')


PRESET_PATH_ENV = "LUMIPIN_PS_PRESET_PATH"
DEFAULT_PRESET_FILENAME = "Photoshop快捷键预设.kys"
DEFAULT_PRESET_STEM = "Photoshop快捷键预设"
AUTO_BACKUP_PRESET_NAME = "导入前自动备份"
MAX_KYS_BYTES = 5 * 1024 * 1024
MAX_SHORTCUT_BACKUPS = 10
_UNSAFE_XML_DECL = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)
_ROOT_TAG_PATTERN = re.compile(r"<photoshop-keyboard-shortcuts\b([^>]*)>")
_FILENAME_ATTR_PATTERN = re.compile(r'\bfilename\s*=\s*(?:"[^"]*"|\'[^\']*\')')
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

PS_ENV_QUERY_SCRIPT = r'''(function () {
    var prefs = "", appDir = "", loc = "";
    try { prefs = app.preferencesFolder.fsName; } catch (e) {}
    try { appDir = app.path.fsName; } catch (e) {}
    try { loc = String(app.locale || ""); } catch (e) {}
    return [
        "env",
        encodeURIComponent(prefs),
        encodeURIComponent(appDir),
        encodeURIComponent(loc)
    ].join("\n");
})()'''


def _shortcuts_storage_dir() -> Path:
    return app_paths.data_dir() / "PhotoshopShortcuts"


def _software_preset_file() -> Path:
    """软件目录下的默认快捷键预设文件路径（源码版与打包版均位于软件目录 presets/photoshop 下）。"""
    override = os.environ.get(PRESET_PATH_ENV, "").strip().strip('"')
    if override:
        return Path(os.path.abspath(os.path.expanduser(os.path.expandvars(override))))
    return app_paths.app_dir() / "presets" / "photoshop" / DEFAULT_PRESET_FILENAME


def _fallback_preset_file() -> Path:
    """仅当软件被放入只读受限目录（如 Program Files）无法写入时，回退至用户数据目录。"""
    return _shortcuts_storage_dir() / DEFAULT_PRESET_FILENAME


def _resolve_import_preset_file() -> Path:
    """定位待导入的默认预设文件；软件目录文件缺失时自动从随包只读模板恢复。"""
    primary = _software_preset_file()
    fallback = _fallback_preset_file()
    if fallback.is_file():
        if not primary.is_file():
            return fallback
        try:
            if fallback.stat().st_mtime_ns > primary.stat().st_mtime_ns:
                return fallback
        except OSError:
            pass
    if primary.is_file():
        return primary
    bundled = app_paths.bundled_ps_shortcuts_dir() / DEFAULT_PRESET_FILENAME
    if bundled.is_file():
        try:
            primary.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bundled, primary)
            return primary
        except OSError:
            return bundled
    raise ValueError(f"未找到默认快捷键预设文件：{primary}；请先执行一次“获取快捷键预设”")


def _write_default_preset_file(xml_text: str) -> Path:
    """优先保存到软件目录 presets/photoshop/Photoshop快捷键预设.kys；目录只读时回退用户数据目录。"""
    primary = _software_preset_file()
    try:
        _atomic_write_text(primary, xml_text)
        return primary
    except OSError:
        if os.environ.get(PRESET_PATH_ENV, "").strip():
            raise ValueError(f"无法写入快捷键预设文件：{primary}")
    fallback = _fallback_preset_file()
    try:
        _atomic_write_text(fallback, xml_text)
        return fallback
    except OSError as exc:
        raise ValueError(f"无法保存快捷键预设文件：{primary}") from exc


def _sanitize_preset_name(name: str, fallback: str = DEFAULT_PRESET_STEM) -> str:
    cleaned = _INVALID_FILENAME_CHARS.sub("_", (name or "").strip()).strip(" .")
    return cleaned[:120] if cleaned else fallback


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".lumipin-kys-", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _read_and_validate_kys(path: Path) -> str:
    """读取并校验 Photoshop 快捷键 XML（兼容 .kys 与 Primary.psp），无效时抛出 ValueError。"""
    try:
        size = path.stat().st_size
        if size <= 0 or size > MAX_KYS_BYTES:
            raise ValueError("快捷键预设文件大小异常")
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError("无法读取快捷键预设文件") from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("快捷键预设文件不是 UTF-8 编码") from exc
    return _validate_kys_text(text)


def _validate_kys_text(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError("快捷键预设不是有效的 Photoshop 预设格式（.kys）")
    text = text.lstrip("\ufeff")
    if _UNSAFE_XML_DECL.search(text):
        raise ValueError("快捷键预设不是有效的 Photoshop 预设格式（.kys）")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("快捷键预设不是有效的 Photoshop 预设格式（.kys）") from exc
    if root.tag != "photoshop-keyboard-shortcuts":
        raise ValueError("快捷键预设不是有效的 Photoshop 预设格式（.kys）")
    if not any(child.tag in ("command", "tool", "taskspace") for child in root):
        raise ValueError("快捷键预设文件中没有找到任何键位配置")
    return text


def _rewrite_kys_filename(xml_text: str, preset_stem: str, force: bool = False) -> str:
    """保持原 XML 缩进与键位条目不变，仅在需要时同步根节点的 filename 属性。"""
    validated = _validate_kys_text(xml_text)
    root = ET.fromstring(validated)
    current = root.attrib.get("filename", "")
    safe_stem = _sanitize_preset_name(preset_stem)
    need_update = force or not current or current.startswith("$$$/")
    if not need_update:
        output = validated
    else:
        quoted = quoteattr(safe_stem)

        def _replace_root(match):
            attrs = match.group(1)
            if _FILENAME_ATTR_PATTERN.search(attrs):
                attrs = _FILENAME_ATTR_PATTERN.sub(f"filename={quoted}", attrs, count=1)
            else:
                attrs = f" filename={quoted}" + attrs
            return f"<photoshop-keyboard-shortcuts{attrs}>"

        output = _ROOT_TAG_PATTERN.sub(_replace_root, validated, count=1)
    if not output.lstrip().startswith("<?xml"):
        output = '<?xml version="1.0" encoding="UTF-8"?>\n' + output.lstrip()
    _validate_kys_text(output)
    return output


def _read_active_photoshop_kys(prefs_folder_str: str, app_path_str: str, locale: str):
    """按优先级提取当前 Photoshop 正在生效的快捷键 XML，返回 (xml_text, source_kind, source_path)。"""
    prefs_folder = Path(prefs_folder_str) if prefs_folder_str else None
    app_path = Path(app_path_str) if app_path_str else None
    if prefs_folder and prefs_folder.is_dir():
        for name in ("Keyboard Shortcuts Primary.psp", "Keyboard Shortcuts.psp"):
            candidate = prefs_folder / name
            if candidate.is_file():
                try:
                    return _read_and_validate_kys(candidate), "custom", candidate
                except ValueError:
                    continue
    if app_path and app_path.is_dir():
        default_candidates = []
        if locale:
            default_candidates.append(
                app_path / "Locales" / locale / "Support Files" / "Shortcuts" / "Win" / "Default Keyboard Shortcuts.kys"
            )
        default_candidates.extend(
            sorted(app_path.glob("Locales/*/Support Files/Shortcuts/Win/Default Keyboard Shortcuts.kys"))
        )
        seen = set()
        for candidate in default_candidates:
            key = str(candidate).lower()
            if key in seen or not candidate.is_file():
                continue
            seen.add(key)
            try:
                return _read_and_validate_kys(candidate), "default", candidate
            except ValueError:
                continue
    raise ValueError("未能读取当前 Photoshop 的快捷键配置，请确认 Photoshop 已正常就绪")


def _backup_current_shortcuts(prefs_folder_str: str, app_path_str: str, locale: str) -> bool:
    """导入覆盖前自动备份当前快捷键到本地数据目录及 PS 预设目录，返回是否成功创建备份。"""
    try:
        current_xml, source_kind, _ = _read_active_photoshop_kys(prefs_folder_str, app_path_str, locale)
    except ValueError:
        return False
    backed_up = False
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups_dir = _shortcuts_storage_dir() / "Backups"
    try:
        backup_xml = _rewrite_kys_filename(current_xml, f"{AUTO_BACKUP_PRESET_NAME}_{stamp}", force=True)
        _atomic_write_text(backups_dir / f"backup_{stamp}_{source_kind}.kys", backup_xml)
        backed_up = True
        old_files = sorted(backups_dir.glob("backup_*.kys"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in old_files[MAX_SHORTCUT_BACKUPS:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass
    if prefs_folder_str:
        ps_presets = Path(prefs_folder_str).parent / "Presets" / "Keyboard Shortcuts"
        try:
            preset_backup = _rewrite_kys_filename(current_xml, AUTO_BACKUP_PRESET_NAME, force=True)
            _atomic_write_text(ps_presets / f"{AUTO_BACKUP_PRESET_NAME}.kys", preset_backup)
            backed_up = True
        except OSError:
            pass
    return backed_up


def _shortcuts_apply_script(kys_path: Path) -> str:
    path_literal = json.dumps(str(kys_path), ensure_ascii=True)
    return r'''(function () {
        var file = new File(KYS_PATH);
        if (!file.exists) return "missing_file";
        var dialogs = app.displayDialogs;
        try {
            app.displayDialogs = DialogModes.NO;
            app.load(file);
            return "loaded";
        } finally {
            app.displayDialogs = dialogs;
        }
    })()'''.replace("KYS_PATH", path_literal)


def _query_ps_env(app):
    result = str(app.DoJavaScript(PS_ENV_QUERY_SCRIPT))
    parts = result.split("\n")
    if len(parts) != 4 or parts[0] != "env":
        raise ValueError("Photoshop 未返回有效的环境路径")
    _, prefs, app_dir, loc = (unquote(item) for item in parts)
    return prefs, app_dir, loc


def _import_shortcuts(app, window, native, cancel):
    source = _resolve_import_preset_file()
    raw_xml = _read_and_validate_kys(source)
    preset_stem = _sanitize_preset_name(source.stem)
    prepared_xml = _rewrite_kys_filename(raw_xml, preset_stem, force=True)
    check_cancelled(cancel)
    prefs_str, app_dir_str, locale = _query_ps_env(app)
    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError("窗口已切换，未导入快捷键预设；请回到 Photoshop 重新唤出轮盘")
    backed_up = _backup_current_shortcuts(prefs_str, app_dir_str, locale)
    load_target = source
    archived_to_ps = False
    if prefs_str and Path(prefs_str).is_dir():
        ps_presets_dir = Path(prefs_str).parent / "Presets" / "Keyboard Shortcuts"
        installed = ps_presets_dir / f"{preset_stem}.kys"
        try:
            same = installed.exists() and os.path.samefile(source, installed)
            if not same:
                _atomic_write_text(installed, prepared_xml)
            load_target = installed
            archived_to_ps = True
        except OSError:
            load_target = source
    apply_result = str(app.DoJavaScript(_shortcuts_apply_script(load_target)))
    if apply_result != "loaded":
        raise ValueError("Photoshop 未能加载默认快捷键预设，请检查预设文件")
    suffix = []
    if archived_to_ps:
        suffix.append("已加入 PS 预设列表")
    if backed_up:
        suffix.append("已自动备份原键位")
    detail = (" · " + "，".join(suffix)) if suffix else ""
    return f"已导入默认快捷键预设（{source.name}）{detail}"


def _export_shortcuts(app, window, native, cancel):
    prefs_str, app_dir_str, locale = _query_ps_env(app)
    check_cancelled(cancel)
    if not native.valid(window):
        raise ValueError("原 Photoshop 窗口已关闭，未获取快捷键预设")
    active_xml, source_kind, _ = _read_active_photoshop_kys(prefs_str, app_dir_str, locale)
    export_xml = _rewrite_kys_filename(active_xml, DEFAULT_PRESET_STEM, force=True)
    check_cancelled(cancel)
    saved_path = _write_default_preset_file(export_xml)
    if source_kind == "default":
        return f"已获取当前快捷键（PS 默认键位）并更新默认预设：{saved_path}"
    return f"已获取当前快捷键并更新默认预设：{saved_path}"


class _ProgressApp:
    def __init__(self, app, progress):
        self.app, self.progress = app, progress
        self._last_phase = None

    def DoJavaScript(self, script):
        phase = 'selecting' if script in (PNG_DESTINATION_SCRIPT, PSD_DESTINATION_SCRIPT, PSD_SOURCE_SCRIPT,
                                          RENAME_LAYER_PLAN_SCRIPT) else 'executing'
        if phase != self._last_phase:
            self._last_phase = phase
            self.progress(phase)
        return self.app.DoJavaScript(script)


def _toggle_backdrop_message(result):
    messages = {
        "dark_gray": "已切换为深灰背景（#333333）· 导出仍保持透明",
        "dark_gray:opaque_bg": "已切换为深灰背景（#333333）· 当前文档含实心“背景”图层，隐藏后可见",
        "transparent": "已恢复默认透明棋盘格背景",
        "transparent:opaque_bg": "已恢复默认透明棋盘格背景 · 当前文档含实心“背景”图层，隐藏后可见",
    }
    if result in messages:
        return messages[result]
    raise ValueError("Photoshop 未能切换透明度显示，请重试")


def run_photoshop_action(action, window, native, cancel, progress=None, temporary_name=None, on_temporary=None, sources=()):
    if action not in ACTIONS:
        raise ValueError("未注册的 Photoshop 动作")
    if window.executable != "photoshop.exe" or not native.valid(window):
        raise ValueError("原 Photoshop 窗口已关闭，请重新唤出轮盘")
    if action == 'place_files':
        _check_place_target(window, native)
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
        if not native.valid(window) or (action != 'place_files' and native.foreground() != window.hwnd):
            raise ValueError("窗口已切换，未执行动作；请回到 Photoshop 重新唤出轮盘")
        if action in ('export_png', 'save_layers_psd'):
            # 仅在调用方提供时才传临时文件参数，保持原有四参数调用不变。
            extra = {key: value for key, value in (('temporary_name', temporary_name), ('on_temporary', on_temporary))
                     if value is not None}
            export = _export_png if action == 'export_png' else save_layers_psd
            return export(app, window, native, cancel, **extra)
        if action == 'place_psd':
            return _place_psd(app, window, native, cancel)
        if action == 'place_files':
            return _place_files(app, window, native, cancel, sources)
        if action == 'toggle_backdrop':
            return _toggle_backdrop_message(str(app.DoJavaScript(TOGGLE_BACKDROP_SCRIPT)))
        if action == 'remove_black':
            from photoshop_remove_black import remove_black
            return remove_black(app, window, native, cancel)
        if action == 'rename_layers':
            return rename_layers(app, window, native, cancel)
        if action == 'convert_smart_object':
            result = str(app.DoJavaScript(CONVERT_SMART_OBJECT_SCRIPT))
            if result.startswith("converted:") and result[10:].isdigit():
                return f"已逐个转换 {result[10:]} 个智能对象 · 可在 Photoshop 中撤销"
            if result == "already_smart":
                return "选中图层已经是智能对象"
            if result == "no_document":
                raise ValueError("Photoshop 没有打开文档")
            if result == "no_selection":
                raise ValueError("请先在 Photoshop 图层面板选中要转换的图层")
            if result == "convert_failed":
                raise ValueError("选区中的图层无法逐个转为智能对象，已恢复转换前的状态")
            if result == "restore_failed":
                raise ValueError("转换未完成且未能恢复历史状态，请检查 Photoshop 图层")
            raise ValueError("Photoshop 未确认智能对象转换，请检查当前文档")
        if action == 'rasterize_layers':
            result = str(app.DoJavaScript(RASTERIZE_LAYERS_SCRIPT))
            if result.startswith("rasterized:") and result[11:].isdigit():
                return f"已栅格化 {result[11:]} 个图层 · 可在 Photoshop 中撤销"
            if result == "nothing_to_rasterize":
                return "当前选区没有需要栅格化的图层"
            if result == "no_document":
                raise ValueError("Photoshop 没有打开文档")
            if result == "no_selection":
                raise ValueError("请先在 Photoshop 图层面板选中要栅格化的图层")
            if result == "rasterize_failed":
                raise ValueError("栅格化未完成，已恢复操作前的状态")
            if result == "restore_failed":
                raise ValueError("栅格化未完成且未能恢复历史状态，请检查 Photoshop 图层")
            raise ValueError("Photoshop 未确认栅格化结果，请检查当前文档")
        if action == 'import_shortcuts':
            return _import_shortcuts(app, window, native, cancel)
        if action == 'export_shortcuts':
            return _export_shortcuts(app, window, native, cancel)
        if action != 'clear_guides':
            raise ValueError("未实现的 Photoshop 动作")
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
