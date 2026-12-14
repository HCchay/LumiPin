"""将黑底上的光效还原为直通 Alpha，并在 Photoshop 中保留原图层。"""
import json
from pathlib import Path
import tempfile
from urllib.parse import unquote

from task_control import check_cancelled


_LAYER_STATE = r'''
    var s = stringIDToTypeID;
    function historyID() {
        var ref = new ActionReference();
        ref.putProperty(s("historyState"), s("currentHistoryState"));
        return executeActionGet(ref).getInteger(s("ID"));
    }
    function boundsInPixels(layer) {
        var b = layer.bounds;
        return [b[0].as("px"), b[1].as("px"), b[2].as("px"), b[3].as("px")];
    }
    function alignLayer(layer, bounds) {
        var here = boundsInPixels(layer);
        var x = bounds[0] - here[0], y = bounds[1] - here[1];
        if (Math.abs(x) > 0.01 || Math.abs(y) > 0.01)
            layer.translate(UnitValue(x, "px"), UnitValue(y, "px"));
    }
'''

# 临时文档保留原画布坐标和色彩配置，只渲染被选中的图层。
_READ_LAYER_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    var layer = doc.activeLayer;
    if (doc.mode !== DocumentMode.RGB || doc.bitsPerChannel !== BitsPerChannelType.EIGHT)
        return "unsupported_mode";
    if (layer.typename !== "ArtLayer" || (layer.kind !== LayerKind.NORMAL && layer.kind !== LayerKind.SMARTOBJECT))
        return "unsupported_layer";
    if (!layer.visible) return "hidden";
    if (layer.allLocked && !layer.isBackgroundLayer) return "locked";

    LAYER_STATE
    function layerInfo(id) {
        var ref = new ActionReference();
        ref.putIdentifier(s("layer"), id);
        return executeActionGet(ref);
    }
    function isClipped(item) {
        var info = layerInfo(item.id);
        return info.hasKey(s("group")) && info.getBoolean(s("group"));
    }
    var siblings = layer.parent.layers;
    if (isClipped(layer)) return "clipped";
    for (var i = 1; i < siblings.length; i++) {
        if (siblings[i].id === layer.id && isClipped(siblings[i - 1])) return "clipped";
    }
    var ref = new ActionReference();
    ref.putProperty(s("property"), s("targetLayersIDs"));
    ref.putEnumerated(s("document"), s("ordinal"), s("targetEnum"));
    var selected = executeActionGet(ref);
    if (selected.hasKey(s("targetLayersIDs")) && selected.getList(s("targetLayersIDs")).count !== 1)
        return "multiple_layers";

    var width = doc.width.as("px"), height = doc.height.as("px");
    if (width * height > 33554432) return "too_large";
    var bounds = boundsInPixels(layer);
    if (bounds[0] < 0 || bounds[1] < 0 || bounds[2] > width || bounds[3] > height)
        return "outside_canvas";
    var state = historyID(), dialogs = app.displayDialogs, temp = null;
    try {
        app.displayDialogs = DialogModes.NO;
        var profile = doc.colorProfileType === ColorProfile.NONE ? undefined : doc.colorProfileName;
        temp = app.documents.add(doc.width, doc.height, doc.resolution, "LumiPin 去黑临时图",
                                 NewDocumentMode.RGB, DocumentFill.TRANSPARENT, doc.pixelAspectRatio,
                                 BitsPerChannelType.EIGHT, profile);
        app.activeDocument = doc;
        var copy = layer.duplicate(temp, ElementPlacement.PLACEATBEGINNING);
        app.activeDocument = temp;
        temp.activeLayer = copy;
        alignLayer(copy, bounds);
        copy.blendMode = BlendMode.NORMAL;
        copy.opacity = 100;
        var options = new PNGSaveOptions();
        options.compression = 1;
        temp.saveAs(new File(OUTPUT_PATH), options, true, Extension.LOWERCASE);
        return "ready:" + [doc.id, layer.id, state, width, height].join(",");
    } catch (e) {
        return "prepare_failed:" + encodeURIComponent(e.message || String(e));
    } finally {
        try {
            if (temp) {
                app.activeDocument = temp;
                temp.close(SaveOptions.DONOTSAVECHANGES);
            }
        } finally {
            app.displayDialogs = dialogs;
            app.activeDocument = doc;
        }
    }
})()'''.replace('LAYER_STATE', _LAYER_STATE)

_WRITE_LAYER_SCRIPT = r'''var lumipinApplyBlackRemoval;
(function () {
    if (!app.documents.length) return "changed";
    var doc = app.activeDocument;
    LAYER_STATE
    if (doc.id !== DOCUMENT_ID || doc.activeLayer.id !== LAYER_ID || historyID() !== HISTORY_ID)
        return "changed";
    var layer = doc.activeLayer, imported = null, complete = false;
    var previous = doc.activeHistoryState, dialogs = app.displayDialogs;
    try {
        app.displayDialogs = DialogModes.NO;
        if (!EMPTY_RESULT) imported = app.open(new File(INPUT_PATH));
        app.activeDocument = doc;
        lumipinApplyBlackRemoval = function () {
            var result, bounds;
            if (imported) {
                app.activeDocument = imported;
                bounds = boundsInPixels(imported.activeLayer);
                result = imported.activeLayer.duplicate(doc, ElementPlacement.PLACEATBEGINNING);
                app.activeDocument = doc;
            } else {
                result = layer.parent.artLayers.add();
            }
            result.move(layer, ElementPlacement.PLACEBEFORE);
            doc.activeLayer = result;
            if (imported) alignLayer(result, bounds);
            var originalName = layer.name;
            result.name = originalName + " · 去黑";
            result.opacity = layer.opacity;
            // Photoshop 默认不记录可见性切换。隔离到随历史记录创建和撤销的组，
            // 原图层的可见性不变，撤销时能回到原位置并正常显示。
            if (layer.isBackgroundLayer) layer.isBackgroundLayer = false;
            var backup = layer.parent.layerSets.add();
            backup.name = originalName + " · 去黑备份";
            backup.move(layer, ElementPlacement.PLACEBEFORE);
            layer.move(backup, ElementPlacement.INSIDE);
            backup.visible = false;
            doc.activeLayer = result;
            complete = true;
        };
        doc.suspendHistory("图层去黑", "lumipinApplyBlackRemoval()");
        if (!complete) throw new Error("未生成去黑图层");
        return "done";
    } catch (e) {
        try {
            app.activeDocument = doc;
            doc.activeHistoryState = previous;
        } catch (restoreError) {
            return "restore_failed";
        }
        return "write_failed:" + encodeURIComponent(e.message || String(e));
    } finally {
        lumipinApplyBlackRemoval = null;
        try {
            if (imported) {
                app.activeDocument = imported;
                imported.close(SaveOptions.DONOTSAVECHANGES);
            }
        } finally {
            app.displayDialogs = dialogs;
            app.activeDocument = doc;
        }
    }
})()'''.replace('LAYER_STATE', _LAYER_STATE)


def _convert_black_to_alpha(source, destination, size, cancel):
    import numpy as np
    from PIL import Image

    with Image.open(source) as png:
        if png.format != 'PNG' or png.size != size:
            raise ValueError('Photoshop 未返回尺寸匹配的图层图像')
        profile = png.info.get('icc_profile')
        rgba = png.convert('RGBA')
    # 在去黑解算后降噪：清除 0～4 的残色，至 16 平滑恢复原透明度，避免切出硬边。
    noise_floor, fade_end = 4, 16
    alpha_levels = np.arange(256)
    transition = np.clip((alpha_levels - noise_floor) / (fade_end - noise_floor), 0, 1)
    fade = transition**2 * (3 - 2 * transition)
    alpha_curve = np.rint(np.maximum(alpha_levels - noise_floor * (1 - fade), 0)).astype(np.uint8)
    changed = has_pixels = False
    # 分块运算以限制大图层的额外内存。按 RGB 最大值解算透明度，再恢复直通颜色。
    for top in range(0, rgba.height, 128):
        check_cancelled(cancel)
        bottom = min(top + 128, rgba.height)
        pixels = np.asarray(rgba.crop((0, top, rgba.width, bottom)), dtype=np.uint16)
        rgb, old_alpha = pixels[..., :3], pixels[..., 3]
        strength = rgb.max(axis=2)
        new_alpha = alpha_curve[(old_alpha * strength + 127) // 255]
        changed |= bool(np.any(new_alpha != old_alpha))
        has_pixels |= bool(np.any(new_alpha))
        divisor = np.maximum(strength, 1)[..., None]
        rgb = (rgb * 255 + divisor // 2) // divisor
        result = np.dstack((rgb, new_alpha)).astype(np.uint8)
        result[new_alpha == 0] = 0
        rgba.paste(Image.fromarray(result), (0, top))
    if changed and has_pixels:
        check_cancelled(cancel)
        rgba.save(destination, format='PNG', icc_profile=profile, compress_level=1)
    return changed, has_pixels


def remove_black(app, window, native, cancel):
    with tempfile.TemporaryDirectory(prefix='LumiPin-remove-black-') as directory:
        source = Path(directory) / 'source.png'
        destination = Path(directory) / '去黑.png'
        response = str(app.DoJavaScript(_READ_LAYER_SCRIPT.replace('OUTPUT_PATH', json.dumps(str(source)))))
        messages = {
            'no_document': 'Photoshop 没有打开文档',
            'unsupported_mode': '图层去黑目前适用于 8 位 RGB 文档',
            'unsupported_layer': '请选择一个像素图层或智能对象',
            'multiple_layers': '请选择一个图层后再执行去黑',
            'hidden': '请先显示选中的图层',
            'locked': '请先解锁选中的图层',
            'clipped': '该图层属于剪贴蒙版，请先把要去黑的内容整理为独立图层',
            'outside_canvas': '选中图层超出画布范围，请先调整画布或图层范围',
            'too_large': '画布超过约 3300 万像素，请缩小工作区域后再去黑',
        }
        if response in messages:
            raise ValueError(messages[response])
        if response.startswith('prepare_failed:'):
            raise ValueError('无法读取 Photoshop 图层：' + unquote(response.partition(':')[2])[:350])
        try:
            if not response.startswith('ready:'):
                raise ValueError()
            document_id, layer_id, history_id, width, height = map(int, response[6:].split(','))
        except ValueError as exc:
            raise ValueError('Photoshop 未返回有效的图层信息') from exc
        try:
            changed, has_pixels = _convert_black_to_alpha(source, destination, (width, height), cancel)
        except OSError as exc:
            raise ValueError('Photoshop 图层图像读写失败，请重试') from exc
        if not changed:
            return '当前图层没有需要转成透明的黑底像素'
        check_cancelled(cancel)
        if not native.valid(window) or native.foreground() != window.hwnd:
            raise ValueError('窗口已切换，未写入去黑图层；请回到 Photoshop 重试')
        script = (_WRITE_LAYER_SCRIPT.replace('DOCUMENT_ID', str(document_id))
                  .replace('LAYER_ID', str(layer_id)).replace('HISTORY_ID', str(history_id))
                  .replace('EMPTY_RESULT', 'false' if has_pixels else 'true')
                  .replace('INPUT_PATH', json.dumps(str(destination))))
        response = str(app.DoJavaScript(script))
        if response == 'done':
            return '已生成去黑图层 · 原图层已隐藏 · 可撤销'
        if response == 'changed':
            raise ValueError('当前文档或图层已变化，未写入去黑结果')
        if response.startswith('write_failed:'):
            raise ValueError('去黑图层未生成，本次写入已撤回：' + unquote(response.partition(':')[2])[:350])
        raise ValueError('Photoshop 未确认去黑结果，请检查图层和历史记录')
