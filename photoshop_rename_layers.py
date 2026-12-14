"""Photoshop 图层批量命名。预览仅读取，确认后按图层 ID 原子应用。"""
import json
from urllib.parse import unquote

from task_control import check_cancelled


LAYER_HELPERS_JS = r'''
    var s = stringIDToTypeID;
    function getLayer(id) {
        var ref = new ActionReference();
        ref.putIdentifier(s("layer"), id);
        return executeActionGet(ref);
    }
    function selectedLayerIDs(doc) {
        var key = s("targetLayersIDs"), ref = new ActionReference();
        ref.putProperty(s("property"), key);
        ref.putEnumerated(s("document"), s("ordinal"), s("targetEnum"));
        var desc = executeActionGet(ref), ids = [];
        if (desc.hasKey(key)) {
            var targets = desc.getList(key);
            for (var i = 0; i < targets.count; i++) ids.push(targets.getReference(i).getIdentifier());
        } else if (doc.activeLayer) {
            ids.push(doc.activeLayer.id);
        }
        return ids;
    }
'''

RENAME_LAYER_PLAN_SCRIPT = r'''(function () {
    if (!app.documents.length) return "no_document";
    var doc = app.activeDocument;
    LAYER_HELPERS
    var ids = selectedLayerIDs(doc), layers = [];
    for (var i = 0; i < ids.length; i++) {
        var info = getLayer(ids[i]);
        if (info.hasKey(s("background")) && info.getBoolean(s("background"))) return "background_layer";
        layers.push({id: ids[i], name: info.getString(s("name")), index: info.getInteger(s("itemIndex"))});
    }
    if (!layers.length) return "no_selection";
    layers.sort(function (a, b) { return b.index - a.index; });

    var dlg = new Window("dialog", "LumiPin · 图层批量命名");
    dlg.alignChildren = "fill";
    dlg.add("statictext", undefined, "已选中 " + layers.length + " 个图层 · 预览按图层面板顺序显示");
    function field(row, label, value, size) {
        row.add("statictext", undefined, label);
        var editor = row.add("edittext", undefined, value);
        editor.characters = size;
        return editor;
    }
    var row = dlg.add("group"), base = field(row, "统一名称", "", 22);
    base.helpTip = "留空时，连续编号只生成数字；取消连续编号后保留各图层原名。";
    var numbered = row.add("checkbox", undefined, "连续编号");
    numbered.value = true;
    row = dlg.add("group");
    var start = field(row, "起始编号", "1", 5);
    var digits = field(row, "最小位数", "3", 3);
    var order = row.add("dropdownlist", undefined, ["从下到上", "从上到下"]);
    order.selection = 0;
    row = dlg.add("group");
    var prefix = field(row, "前缀", "", 16), suffix = field(row, "后缀", "", 16);
    row = dlg.add("group");
    var find = field(row, "查找", "", 16), replacement = field(row, "替换为", "", 16);
    var list = dlg.add("listbox", undefined, [], {
        numberOfColumns: 2, showHeaders: true, columnTitles: ["原名称", "新名称"], columnWidths: [230, 230]
    });
    list.preferredSize = [500, Math.min(320, Math.max(132, layers.length * 19 + 30))];
    for (i = 0; i < layers.length; i++) list.add("item", layers[i].name);
    var status = dlg.add("statictext", undefined, "");
    status.preferredSize.width = 480;
    row = dlg.add("group");
    row.alignment = "right";
    row.add("button", undefined, "取消", {name: "cancel"});
    var apply = row.add("button", undefined, "应用改名", {name: "ok"});
    var names = [];
    function preview() {
        start.enabled = digits.enabled = order.enabled = numbered.value;
        var first = Number(start.text), padding = Number(digits.text);
        var validNumber = /^\d{1,7}$/.test(start.text) && /^[1-8]$/.test(digits.text);
        var changes = 0, error = "", trimmedBase = base.text.replace(/^\s+|\s+$/g, "");
        if (numbered.value && !validNumber) error = "请填写非负起始编号，位数为 1～8。";
        for (var j = 0; j < layers.length; j++) {
            var original = layers[j].name;
            var name = trimmedBase || (numbered.value ? "" : original);
            if (find.text) name = name.split(find.text).join(replacement.text);
            if (numbered.value && validNumber) {
                var value = String(first + (order.selection.index === 0 ? layers.length - 1 - j : j));
                while (value.length < padding) value = "0" + value;
                name += (name ? " " : "") + value;
            }
            name = prefix.text + name + suffix.text;
            if (!name.replace(/^\s+|\s+$/g, "")) error = "图层名称不能为空。";
            names[j] = name;
            list.items[j].subItems[0].text = name;
            if (name !== original) changes++;
        }
        apply.enabled = !error && changes > 0;
        status.text = error || (changes ? "将改名 " + changes + " 项 · 可在 Photoshop 撤销" : "修改命名规则以查看预览");
    }
    var fields = [base, start, digits, prefix, suffix, find, replacement];
    for (i = 0; i < fields.length; i++) fields[i].onChanging = fields[i].onChange = preview;
    numbered.onClick = order.onChange = preview;
    preview();
    base.active = true;
    if (dlg.show() !== 1) return "cancelled";
    preview();
    if (!apply.enabled) return "cancelled";
    var result = ["ready:" + doc.id];
    for (i = 0; i < layers.length; i++) {
        result.push([layers[i].id, encodeURIComponent(layers[i].name), encodeURIComponent(names[i])].join("\t"));
    }
    return result.join("\n");
})()'''.replace('LAYER_HELPERS', LAYER_HELPERS_JS)


_APPLY = r'''var lumiPinRenameLayers;
(function () {
    if (!app.documents.length || app.activeDocument.id !== DOCUMENT_ID) return "changed";
    var doc = app.activeDocument, rows = RENAME_ROWS;
    LAYER_HELPERS
    var current = selectedLayerIDs(doc);
    if (current.length !== rows.length) return "changed";
    var selected = {};
    for (var i = 0; i < current.length; i++) selected[current[i]] = true;
    for (i = 0; i < rows.length; i++) {
        if (!selected[rows[i][0]] || getLayer(rows[i][0]).getString(s("name")) !== rows[i][1])
            return "changed";
    }
    var previous = doc.activeHistoryState, changed = 0, complete = false;
    try {
        lumiPinRenameLayers = function () {
            for (var j = 0; j < rows.length; j++) {
                var row = rows[j];
                if (row[1] === row[2]) continue;
                var ref = new ActionReference(), settings = new ActionDescriptor(), cmd = new ActionDescriptor();
                ref.putIdentifier(s("layer"), row[0]);
                cmd.putReference(s("null"), ref);
                settings.putString(s("name"), row[2]);
                cmd.putObject(s("to"), s("layer"), settings);
                executeAction(s("set"), cmd, DialogModes.NO);
                changed++;
            }
            for (var k = 0; k < rows.length; k++) {
                if (getLayer(rows[k][0]).getString(s("name")) !== rows[k][2])
                    throw new Error("Photoshop 返回的图层名称与预览不一致");
            }
            complete = true;
        };
        doc.suspendHistory("批量命名图层", "lumiPinRenameLayers()");
        if (!complete) throw new Error("批量命名未完成");
        return "renamed:" + changed;
    } catch (e) {
        try { doc.activeHistoryState = previous; }
        catch (rollback) { return "restore_failed"; }
        return "rename_failed:" + encodeURIComponent(e.message || String(e));
    } finally {
        lumiPinRenameLayers = null;
    }
})()'''.replace('LAYER_HELPERS', LAYER_HELPERS_JS)


def rename_layers(app, window, native, cancel):
    response = str(app.DoJavaScript(RENAME_LAYER_PLAN_SCRIPT))
    messages = {
        'no_document': 'Photoshop 没有打开文档',
        'no_selection': '请先在 Photoshop 图层面板选中要命名的图层',
        'background_layer': '选区中包含锁定的背景层，请取消选中背景层后重试',
    }
    if response == 'cancelled':
        return '已取消批量命名'
    if response in messages:
        raise ValueError(messages[response])
    try:
        header, *lines = response.split('\n')
        if not header.startswith('ready:') or not lines:
            raise ValueError()
        doc_id = int(header[6:])
        rows = []
        for line in lines:
            layer_id, old, new = line.split('\t')
            rows.append((int(layer_id), unquote(old), unquote(new)))
    except ValueError as exc:
        raise ValueError('未取得有效的图层命名预览，请重试') from exc

    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('原 Photoshop 窗口已切换，未修改图层名称')
    script = _APPLY.replace('DOCUMENT_ID', str(doc_id)).replace('RENAME_ROWS', json.dumps(rows))
    result = str(app.DoJavaScript(script))
    if result.startswith('renamed:') and result[8:].isdigit():
        return f'已命名 {result[8:]} 个图层 · 可在 Photoshop 中撤销'
    if result == 'changed':
        raise ValueError('文档、选区或图层名称已变化，未执行批量命名')
    if result.startswith('rename_failed:'):
        raise ValueError('批量命名失败，已恢复原名称：' + unquote(result.partition(':')[2])[:350])
    raise ValueError('Photoshop 未确认批量命名结果，请检查图层与历史记录')
