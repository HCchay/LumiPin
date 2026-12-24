"""动作声明与纯数据处理。新动作在此注册，不依赖面板布局或原窗口状态。"""
from dataclasses import dataclass, replace
import json
from task_control import check_cancelled

DEFAULT_ACTION_SETTINGS = {
    "hotkey": "Ctrl+Alt+Q", "mouse_button": "x1", "right_drag": False,
    "drag_distance": 24, "release_to_run": False,
    "drag_exclude": ["unity.exe", "photoshop.exe", "blender.exe"],
    "order": [], "favorites": [],
    "background_mode": "glass", "background_image": "", "background_gaps": True, "background_opacity": 60,
    "glass_style": "liquid",
}
# 轮盘「玻璃材质」的三档风格；键名与 wheel_glass.STYLES 一致。
GLASS_STYLES = (("liquid", "液态玻璃"), ("balanced", "折中"), ("frosted", "经典毛玻璃"))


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
    Action("ai.capture", "截图问 AI", "ask_ai", "command", "capture-ai", hint="框选后提问 · 支持追问", keywords="ai jietu wen jieshi fenxi"),
    Action("ai.selection", "选中文字问 AI", "ask_ai", "ask_ai", input="selection_text", hint="解释 · 总结 · 翻译 · 支持追问", keywords="ai xuanzhong wenzi wen jieshi zongjie"),
    Action("explorer.paths", "复制文件路径", "copy", "paths", "paths", "selection_files", "explorer", "当前选中文件"),
    Action("explorer.names", "复制文件名称", "copy", "paths", "names", "selection_files", "explorer", "当前选中文件"),
    Action("explorer.rename", "批量重命名", "text", "rename_files", input="selection_files", profile="explorer", hint="预览后应用 · 可撤销", keywords="piliang chongmingming"),
    Action("explorer.group", "移入新文件夹", "save", "group_files", input="selection_files", profile="explorer", hint="将选中项移入同目录下的新文件夹"),
    Action("explorer.pin", "选中图片贴图", "pin", "pin_file", input="selection_files", profile="explorer", hint="多选图片自动排开"),
    Action("explorer.photoshop", "用 Photoshop 打开", "palette", "open_photoshop", input="selection_files", profile="explorer", hint="支持多选文件", keywords="ps dakai"),
    Action("explorer.photoshop_place", "置入当前 PS", "paste_pin", "place_photoshop", input="selection_files", profile="explorer", hint="选中图片 → 当前文档 · 嵌入智能对象 · 支持多选", keywords="ps zhiru tupian zhineng duixiang place"),
    Action("explorer.video_compress", "压缩视频", "video_compress", "video_compress", input="selection_files", profile="explorer", hint="按画质或体积压缩 · 支持多选 · 保留原片", keywords="视频压缩 yasuo shipin compress mp4"),
    Action("explorer.video_gif", "视频转 GIF", "gif", "video_gif", input="selection_files", profile="explorer", hint="支持多选 · 后台转换", keywords="shipin dongtu gif"),
    Action("explorer.video_merge", "视频拼接", "video_merge", "video_merge", input="selection_optional_files", profile="explorer", hint="首尾无缝合成 · 同屏对比 · 支持调序", keywords="shipin pinjie hebing hecheng concat merge"),
    Action("explorer.spine_export", "Spine 单页导出", "save", "spine_export", input="selection_files", profile="explorer", hint="Spine 3.8.84 · 多骨架共用单页", keywords="spine daochu atlas"),
    Action("explorer.spine_bake", "Spine 烘焙 / 精简", "play", "spine_bake", input="selection_optional_files", profile="explorer", hint="物理骨骼烘焙 · 3.8 关键帧精简 · 多选", keywords="spine hongbei bake physics jingjian keyframe skel json youhua"),
    Action("photoshop.save", "保存文档", "save", "keys", "Ctrl+S", profile="photoshop", hint="Ctrl+S", keywords="baocun wendang"),
    Action("photoshop.undo", "撤销一步", "undo", "keys", "Ctrl+Z", profile="photoshop", hint="Ctrl+Z", keywords="chexiao"),
    Action("photoshop.transform", "自由变换", "rect", "keys", "Ctrl+T", profile="photoshop", hint="Ctrl+T", keywords="ziyou bianhuan"),
    Action("photoshop.clear_guides", "清除参考线", "eraser", "photoshop", "clear_guides", profile="photoshop", hint="当前文档 · 可撤销", keywords="qingchu cankaoxian guides"),
    Action("photoshop.convert_smart_object", "转为智能对象", "copy", "photoshop", "convert_smart_object", profile="photoshop", hint="选中图层逐个转换 · 整批可撤销", keywords="zhuanwei zhineng duixiang convert smart object"),
    Action("photoshop.rasterize_layers", "栅格化图层", "rect", "photoshop", "rasterize_layers", profile="photoshop", hint="选中图层分别栅格化 · 整批可撤销", keywords="格栅化 shangehua zhagehua geshanhua rasterize pixel layer"),
    Action("photoshop.toggle_backdrop", "切换深灰/透明底", "ps_backdrop", "photoshop", "toggle_backdrop", profile="photoshop", hint="深灰 #333333 ↔ 透明棋盘格 · 不改图层", keywords="beijing shenhui touming qipange background dark gray transparent backdrop"),
    Action("photoshop.remove_black", "图层去黑", "eraser", "photoshop", "remove_black", profile="photoshop", hint="黑底转透明 · 保留原图层 · 可撤销", keywords="quhei heidi touming unmult black to alpha"),
    Action("photoshop.rename_layers", "批量命名", "text", "photoshop", "rename_layers", profile="photoshop", hint="选中图层 · 编号、前后缀和替换 · 可撤销", keywords="piliang mingming chongmingming layer rename"),
    Action("photoshop.export_png", "导出 PNG", "save", "photoshop", "export_png", profile="photoshop", hint="当前画布 · 透明背景 · 自动编号", keywords="daochu png huabu export"),
    Action("photoshop.save_layers_psd", "图层另存 PSD", "save", "photoshop", "save_layers_psd", profile="photoshop", hint="选中图层和组另存为一份 PSD · 保留画布尺寸", keywords="tuceng lingcun daochu 另存为 导出图层 save selected layers psd"),
    Action("photoshop.place_psd", "置入文件", "paste_pin", "photoshop", "place_psd", profile="photoshop", hint="PSD / PSB / PNG 等 · 嵌入智能对象 · 可撤销", keywords="zhiru wenjian psd psb png jpg jpeg tif tiff zhineng duixiang place smart object"),
    Action("photoshop.import_shortcuts", "导入快捷键预设", "ps_shortcuts_import", "photoshop", "import_shortcuts", profile="photoshop", hint="一键应用软件内置预设 · 自动备份原键位", keywords="kys kuaijiejian daoru yushe shortcut import preset"),
    Action("photoshop.export_shortcuts", "获取快捷键预设", "ps_shortcuts_export", "photoshop", "export_shortcuts", profile="photoshop", hint="提取当前 PS 快捷键 · 更新内置默认预设", keywords="kys kuaijiejian huoqu daochu beifen shortcut export preset"),
    Action("unity.save", "保存场景", "save", "keys", "Ctrl+S", profile="unity", hint="Ctrl+S", keywords="baocun changjing"),
    Action("unity.undo", "撤销一步", "undo", "keys", "Ctrl+Z", profile="unity", hint="Ctrl+Z", keywords="chexiao"),
    Action("unity.duplicate", "复制选中对象", "copy", "keys", "Ctrl+D", profile="unity", hint="Ctrl+D", keywords="fuzhi duixiang"),
    Action("unity.paths", "复制资源路径", "copy", "unity_paths", input="selection_unity_paths", profile="unity", hint="Project 选中资源 · 支持多选", keywords="Unity ziyuan lujing"),
)


@dataclass(frozen=True)
class SelectionTraits:
    """资源管理器选区的类型摘要，后台读取选区后生成，决定轮盘显示哪些资源管理器入口。"""
    count: int = 0              # 选中项数量（含文件夹）
    only_images: bool = False  # 仅选中了 Qt 支持的图片文件
    photoshop: bool = False     # 全部是文件，且至少一项是 Photoshop 能打开的格式
    video: bool = False         # 至少一项是视频文件
    spine: bool = False         # 至少一项是 .spine 工程文件
    spine_data: bool = False    # 至少一项是 3.8 导出的 .skel / .skel.bytes / 骨架 .json
    pending: bool = False       # 唤出后选区还在读取中


# 唤出轮盘后、选区读完之前使用；None 表示读不到选区，入口全部显示。
PENDING_SELECTION = SelectionTraits(pending=True)

# 资源管理器入口的显示条件，按动作 kind 登记；没有登记的动作不受选区影响。
SELECTION_RULES = {
    "paths": lambda s: s.count > 0,
    "rename_files": lambda s: s.count > 0,
    "group_files": lambda s: s.count > 1,
    "pin_file": lambda s: s.only_images,
    "open_photoshop": lambda s: s.photoshop,
    "place_photoshop": lambda s: s.photoshop,
    "video_compress": lambda s: s.video,
    "video_gif": lambda s: s.video,
    "video_merge": lambda s: s.video,
    "spine_export": lambda s: s.spine,
    "spine_bake": lambda s: s.spine or s.spine_data,
}
# 读取选区期间先显示的通用文件入口；其余入口等类型读出后再追加到末尾。
PENDING_KINDS = frozenset({"paths", "rename_files"})


def selection_allows(action, selection):
    """判断资源管理器入口在当前选区下是否显示 / 可执行；selection 为 None 时全部放行。"""
    rule = SELECTION_RULES.get(action.kind)
    if action.profile != "explorer" or selection is None or rule is None:
        return True
    if selection.pending:
        return action.kind in PENDING_KINDS
    return rule(selection)


def needs_selection_type(action):
    """需要等选区类型读出后才显示的资源管理器入口（贴图、Photoshop、视频、Spine 等）。"""
    return (action.profile == "explorer" and action.kind in SELECTION_RULES
            and action.kind not in PENDING_KINDS)


def order_group(action, favorites):
    """排序分组：软件分组 → 是否依赖选区类型 → 是否收藏；右键移动只在同一组内进行。"""
    return action.profile, needs_selection_type(action), action.id in favorites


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
        # 通用动作在前；资源管理器里依赖选区类型的入口排在通用文件入口之后，收藏只在各组内靠前。
        return sorted(items, key=lambda a: (a.profile != "general", needs_selection_type(a), a.id not in favorites,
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
