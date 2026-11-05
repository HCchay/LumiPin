"""动作声明与纯数据处理。新动作在此注册，不依赖面板布局或原窗口状态。"""
from dataclasses import dataclass, replace
import json
from task_control import check_cancelled

DEFAULT_ACTION_SETTINGS = {
    "hotkey": "Ctrl+Alt+Q", "mouse_button": "x1", "right_drag": False,
    "drag_distance": 24, "release_to_run": False,
    "drag_exclude": ["unity.exe", "photoshop.exe", "blender.exe"],
    "order": [], "favorites": [],
    "background_mode": None, "background_image": "", "background_gaps": True, "background_opacity": 60,
}


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    icon: str
    kind: str
    value: str = ""
    input: str = "none"
    profile: str = "general"
    hint: str = ""
    keywords: str = ""


PROFILES = {"general": "通用", "explorer": "资源管理器", "photoshop": "Photoshop", "unity": "Unity"}
EXECUTABLES = {"explorer.exe": "explorer", "photoshop.exe": "photoshop", "unity.exe": "unity"}

ACTIONS = (
    Action("capture", "截图标注", "capture", "command", "capture", keywords="screenshot jietu"),
    Action("ocr", "截图识字", "ocr", "command", "ocr", keywords="OCR shizi"),
    Action("translate.selection", "翻译选中文字", "translate", "translate", input="selection_text", hint="当前选区", keywords="fanyi"),
    Action("translate.capture", "截图翻译", "translate", "command", "capture-translate", hint="框选后自动翻译", keywords="jietu fanyi screenshot"),
    Action("pin", "剪贴板贴图", "paste_pin", "pin", input="clipboard", keywords="tietu jiantieban"),
    Action("search", "搜索文件", "magnifier", "search", input="selection_optional_text", hint="选中文字时直接搜索", keywords="search sousuo"),
    Action("history", "截图历史", "history", "command", "history", keywords="jietu lishi"),
    Action("reference.board", "参考画布", "paste_pin", "command", "reference-board", hint="整理参考图 · 自由缩放 · 保存恢复", keywords="cankao huabu PureRef"),
    Action("text.clean", "整理文本空行", "text", "transform", "clean", input="clipboard_text", hint="结果复制到剪贴板", keywords="zhengli wenben konghang"),
    Action("explorer.paths", "复制文件路径", "copy", "paths", "paths", "selection_files", "explorer", "当前选中文件"),
    Action("explorer.names", "复制文件名称", "copy", "paths", "names", "selection_files", "explorer", "当前选中文件"),
    Action("explorer.pin", "选中图片贴图", "pin", "pin_file", input="selection_files", profile="explorer", hint="一次处理一张图片"),
    Action("explorer.photoshop", "用 Photoshop 打开", "palette", "open_photoshop", input="selection_files", profile="explorer", hint="支持多选文件", keywords="ps dakai"),
    Action("explorer.rename", "批量重命名", "text", "rename_files", input="selection_files", profile="explorer", hint="预览后应用 · 可撤销", keywords="piliang chongmingming"),
    Action("explorer.video_gif", "视频转 GIF", "gif", "video_gif", input="selection_files", profile="explorer", hint="支持多选 · 后台转换", keywords="shipin dongtu gif"),
    Action("explorer.spine_export", "Spine 单页导出", "save", "spine_export", input="selection_files", profile="explorer", hint="Spine 3.8.84 · 多骨架共用单页", keywords="spine daochu atlas"),
    Action("explorer.spine_bake", "Spine 烘焙 / 精简", "play", "spine_bake", input="selection_optional_files", profile="explorer", hint="物理骨骼烘焙 · 3.8 关键帧精简 · 多选", keywords="spine hongbei bake physics jingjian keyframe skel json youhua"),
    Action("photoshop.save", "保存文档", "save", "keys", "Ctrl+S", profile="photoshop", hint="Ctrl+S", keywords="baocun wendang"),
    Action("photoshop.undo", "撤销一步", "undo", "keys", "Ctrl+Z", profile="photoshop", hint="Ctrl+Z", keywords="chexiao"),
    Action("photoshop.transform", "自由变换", "rect", "keys", "Ctrl+T", profile="photoshop", hint="Ctrl+T", keywords="ziyou bianhuan"),
    Action("photoshop.clear_guides", "清除参考线", "eraser", "photoshop", "clear_guides", profile="photoshop", hint="当前文档 · 可撤销", keywords="qingchu cankaoxian guides"),
    Action("photoshop.export_png", "导出 PNG", "save", "photoshop", "export_png", profile="photoshop", hint="当前画布 · 透明背景 · 自动编号", keywords="daochu png huabu export"),
    Action("photoshop.place_psd", "置入 PSD", "paste_pin", "photoshop", "place_psd", profile="photoshop", hint="选择 PSD · 嵌入智能对象 · 可撤销", keywords="zhiru psd zhineng duixiang place smart object"),
    Action("unity.save", "保存场景", "save", "keys", "Ctrl+S", profile="unity", hint="Ctrl+S", keywords="baocun changjing"),
    Action("unity.undo", "撤销一步", "undo", "keys", "Ctrl+Z", profile="unity", hint="Ctrl+Z", keywords="chexiao"),
    Action("unity.duplicate", "复制选中对象", "copy", "keys", "Ctrl+D", profile="unity", hint="Ctrl+D", keywords="fuzhi duixiang"),
    Action("unity.paths", "复制资源路径", "copy", "unity_paths", input="selection_unity_paths", profile="unity", hint="Project 选中资源 · 支持多选", keywords="Unity ziyuan lujing"),
)


class ActionRegistry:
    def __init__(self, actions=ACTIONS):
        self.actions = {a.id: a for a in actions}
        if len(self.actions) != len(actions):
            raise ValueError("动作标识重复")

    def resolve(self, action_id, profile):
        action = self.actions[action_id]
        if action_id == 'search' and profile == 'unity':
            return replace(action, title='定位文件', icon='redo', kind='unity_reveal', input='none',
                           hint='Project 中选中的资源', keywords='unity ziyuan wenjianjia folder')
        return action

    def applicable(self, profile, order=(), favorites=(), query=""):
        rank = {key: i for i, key in enumerate(order)}
        original = {key: i for i, key in enumerate(self.actions)}
        terms = query.casefold().split()
        items = [a for a in (self.resolve(key, profile) for key in self.actions) if a.profile in ("general", profile)
                 and all(t in f"{a.title} {a.hint} {a.keywords} {a.id}".casefold() for t in terms)]
        return sorted(items, key=lambda a: (a.profile != "general", a.id not in favorites,
                                            rank.get(a.id, len(rank) + original[a.id])))


def transform_text(kind, text, cancel):
    check_cancelled(cancel)
    if len(text) > 2_000_000:
        raise ValueError("文本超过 200 万字符，请分段处理")
    if kind == "json":
        try:
            result = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except (ValueError, RecursionError) as exc:
            raise ValueError("JSON 格式不正确，请检查后重试") from exc
    elif kind == "clean":
        result = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    else:
        raise ValueError("未注册的文本处理方式")
    check_cancelled(cancel)
    return result
