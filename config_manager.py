# -*- coding: utf-8 -*-
"""
LumiPin 配置与历史记录管理。
配置使用 LumiPinConfig.json，旧版数据由迁移模块兼容读取。
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List
import app_paths
from history_store import HistoryStore
from action_registry import DEFAULT_ACTION_SETTINGS
from legacy_import import config_source, migrate_brand_defaults
import tempfile
from contextlib import suppress


DEFAULT_CONFIG: Dict[str, Any] = {
    "Actions": DEFAULT_ACTION_SETTINGS,
    "System": {
        "Version": "2.6.2.0",
        "AutoCheckUpdates": True,
        "Language": "zh_CN",
        "ShowTrayIcon": True,
        "AutoStart": True,  # 当前用户登录 Windows 时自动启动
        "ShowFloatingDock": True,
        "DockCloseAction": "ask",  # "ask" | "hide_dock" | "quit_app"
        "ThemeMode": "system",     # "system" (跟随系统) | "dark" (深色) | "light" (浅色)
    },
    "Hotkeys": {
        "Capture": "F1",
        "CaptureAlt": "Ctrl+1",
        "PinClipboard": "F2",
        "PinClipboardAlt": "Ctrl+2",
        "RestoreLastCapture": "Ctrl+Shift+T",
        "TogglePinThrough": "Ctrl+Shift+M",
    },
    "Mark": {
        # 工具栏分组与顺序
        "EditItemOrder": [
            ["Geometry", "HighLight"],
            ["Pencil", "Marker"],
            ["Arrow", "BrokenLine", "Magnifier"],
            ["Text", "Watermark"],
            ["Serial"],
            ["Mosaic", "AutoMosaic"],
            ["Eraser"],
        ],
        "DefaultColor": "#d84a2f",
        "PaletteColors": [
            "#d84a2f",  # 朱红
            "#f5a623",  # 琥珀橙
            "#f8e71c",  # 明黄
            "#52c41a",  # 翠绿
            "#1890ff",  # 科技蓝
            "#722ed1",  # 酱紫
            "#eb2f96",  # 洋红
            "#ffffff",  # 纯白
            "#8c8c8c",  # 中灰
            "#1f1f1f",  # 深黑
        ],
        "Geometry": {
            "Shape": "rect",  # "rect" | "ellipse"
            "PenWidth": 3,
            "RoundRadius": 0,
            "Fill": False,
        },
        "HighLight": {
            "Color": "#fadb14",
            "Alpha": 110,
        },
        "Pencil": {
            "PenWidth": 4,
        },
        "Marker": {
            "PenWidth": 18,
            "Alpha": 115,
        },
        "Arrow": {
            "PenWidth": 5,
            "Style": "arrow",  # "arrow" | "broken_line"
        },
        "Magnifier": {
            "Zoom": 2.5,
            "Radius": 65,
        },
        "Text": {
            "FontSize": 18,
            "Bold": True,
            "Outline": False,
        },
        "Watermark": {
            "Text": "LumiPin 保密水印",
            "FontSize": 20,
            "Alpha": 45,
            "Angle": -25,
        },
        "Serial": {
            "Radius": 14,
            "FontSize": 12,
        },
        "Mosaic": {
            "BlockSize": 12,
            "BrushWidth": 28,
            "Mode": "pixelate",  # "pixelate" | "blur"
        },
        "Eraser": {
            "BrushWidth": 24,
        },
    },
    "Pin": {
        "ShadowEnabled": True,
        "BorderEnabled": True,
        "BorderColor": "#1890ff",
        "DefaultOpacity": 100,
        "MaxHistoryCount": 25,
    },
    "Capture": {
        "AutoDetectWindow": True,
        "ShowMagnifier": True,
        "ColorFormat": "HEX",  # "HEX" | "RGB"
        "SaveQuality": 100,
        "CopyAndCloseOnDoubleClick": True,
    },
    "AI": {
        "Provider": "auto",  # "auto" (内置有道/多语种神经网络优先，配了Key则自动走大模型) | "llm" | "neural"
        "BaseUrl": "https://api.deepseek.com/v1",
        "ApiKey": "",
        "Model": "deepseek-chat",
    },
    "OCR": {
        # 识字工作进程空闲多久后回收（秒，有效范围 30～3600）：连续识字时保持热进程，空闲后释放内存。
        "IdleSeconds": 300,
    },
}


# 使用随程序发布的版本，旧配置里的 System.Version 不能决定是否升级。
APP_VERSION = DEFAULT_CONFIG["System"]["Version"].rsplit(".", 1)[0]


class ConfigManager:
    """管理 LumiPin 配置与历史截图记录"""

    def __init__(self, base_dir: str | None = None):
        if base_dir is None:
            # 源码版为仓库内 userdata；打包版为 %LOCALAPPDATA%\LumiPin；可用 LUMIPIN_DATA_DIR 指定。
            base_dir = str(app_paths.data_dir())
        self.base_dir = Path(base_dir)
        self.config_dir = self.base_dir / "Config"
        self.history_dir = self.base_dir / "History" / "_ScreenshotRecord"
        self.config_path = self.config_dir / "LumiPinConfig.json"

        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)

        self.history_store = HistoryStore(self.history_dir)

        self.data: Dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
        self.load()

    def load(self) -> None:
        """加载配置文件并合并默认值"""
        source = config_source(self.config_dir, self.config_path)
        if source.exists():
            try:
                with open(source, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    raise ValueError("配置根节点需要是对象")
                migrate_brand_defaults(loaded)
                # 在合并默认值前识别旧版固定背景。显式选择过玻璃或纯色时，不重新启用旧图片。
                actions = loaded.setdefault("Actions", {})
                if isinstance(actions, dict):
                    legacy = "Assets/action-wheel-background.png"
                    if actions.get("background_mode") is None and (self.base_dir / legacy).is_file():
                        actions.update(background_mode="image", background_image=legacy)
                    elif actions.get("background_mode") not in ("glass", "image"):
                        actions["background_mode"] = DEFAULT_ACTION_SETTINGS["background_mode"]
                self._deep_Merge(self.data, loaded)
                if source != self.config_path:
                    self.save()
            except Exception as e:
                print(f"[ConfigManager] 读取配置失败，使用默认配置: {e}")
        else:
            self.save()

    def save(self) -> bool:
        """原子保存到 LumiPinConfig.json，返回是否写入成功。"""
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.config_dir,
                                             prefix="LumiPinConfig-", suffix=".tmp", delete=False) as f:
                temporary = f.name
                json.dump(self.data, f, ensure_ascii=False, indent=4)
            os.replace(temporary, self.config_path)
            return True
        except Exception as e:
            print(f"[ConfigManager] 保存配置失败: {e}")
            return False
        finally:
            if temporary and os.path.exists(temporary):
                with suppress(OSError):
                    os.unlink(temporary)

    def get(self, key_path: str, default: Any = None) -> Any:
        """支持点分路径读取，例如 'Mark.DefaultColor'"""
        parts = key_path.split(".")
        curr: Any = self.data
        for part in parts:
            if isinstance(curr, dict) and part in curr:
                curr = curr[part]
            else:
                return default
        return curr

    def set(self, key_path: str, value: Any, auto_save: bool = True) -> None:
        """支持点分路径写入"""
        parts = key_path.split(".")
        curr = self.data
        for part in parts[:-1]:
            if part not in curr or not isinstance(curr[part], dict):
                curr[part] = {}
            curr = curr[part]
        curr[parts[-1]] = value
        if auto_save:
            self.save()

    def save_history_record(self, qimage, rect_tuple: tuple, *, background=False, on_changed=None) -> str:
        max_count = self.get("Pin.MaxHistoryCount", 25)
        if background:
            return self.history_store.enqueue(qimage, rect_tuple, max_count, on_changed)
        return self.history_store.save(qimage, rect_tuple, max_count)

    def list_history_records(self, *, include_pending=False) -> List[Dict[str, Any]]:
        return self.history_store.records(include_pending=include_pending)

    def _cleanup_old_history(self) -> None:
        self.history_store.cleanup(self.get("Pin.MaxHistoryCount", 25))

    @staticmethod
    def _deep_Merge(target: dict, source: dict) -> None:
        for k, v in source.items():
            if k in target and isinstance(target[k], dict) and isinstance(v, dict):
                ConfigManager._deep_Merge(target[k], v)
            else:
                target[k] = v
