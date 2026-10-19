# -*- coding: utf-8 -*-
"""
PixPin 配置与历史记录管理器 (对应逆向模块: PixConfiguration.dll & PixPinConfig.json)
完全兼容原版 PixPinConfig.json 的键值结构与默认参数。
"""

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List


DEFAULT_CONFIG: Dict[str, Any] = {
    "System": {
        "Version": "2.5.0.0-REA-Clone",
        "Language": "zh_CN",
        "ShowTrayIcon": True,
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
        # 与原版 PixPinConfig.json 完全一致的工具栏分组与顺序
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
            "#d84a2f",  # PixPin 经典朱红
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
}


class ConfigManager:
    """管理 PixPin 克隆版的 JSON 配置文件与历史截图记录 (_ScreenshotRecord)"""

    def __init__(self, base_dir: str | None = None):
        if base_dir is None:
            base_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "userdata")
        self.base_dir = Path(base_dir)
        self.config_dir = self.base_dir / "Config"
        self.history_dir = self.base_dir / "History" / "_ScreenshotRecord"
        self.config_path = self.config_dir / "PixPinConfig.json"

        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)

        self.data: Dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
        self.load()

    def load(self) -> None:
        """加载配置文件并合并默认值"""
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                self._deep_Merge(self.data, loaded)
            except Exception as e:
                print(f"[ConfigManager] 读取配置失败，使用默认配置: {e}")
        else:
            self.save()

    def save(self) -> None:
        """持久化保存配置到 PixPinConfig.json"""
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=4)
        except Exception as e:
            print(f"[ConfigManager] 保存配置失败: {e}")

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

    def save_history_record(self, qimage, rect_tuple: tuple) -> str:
        """保存截图记录到 History/_ScreenshotRecord 目录"""
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        ms = int((time.time() % 1) * 1000)
        filename = f"LumiPin_{timestamp}_{ms:03d}.png"
        filepath = self.history_dir / filename
        qimage.save(str(filepath), "PNG", 100)

        # 同时写入元数据索引
        meta_path = self.history_dir / f"LumiPin_{timestamp}_{ms:03d}.his.json"
        meta = {
            "timestamp": time.time(),
            "datetime": time.strftime("%Y-%m-%d %H:%M:%S"),
            "image_path": str(filepath),
            "rect": list(rect_tuple),
            "width": qimage.width(),
            "height": qimage.height(),
        }
        try:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

        self._cleanup_old_history()
        return str(filepath)

    def list_history_records(self) -> List[Dict[str, Any]]:
        """获取最近的历史截图记录列表（按时间倒序）"""
        records: List[Dict[str, Any]] = []
        for meta_file in sorted(self.history_dir.glob("*.his.json"), reverse=True):
            try:
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if os.path.exists(meta.get("image_path", "")):
                    records.append(meta)
            except Exception:
                continue
        return records

    def _cleanup_old_history(self) -> None:
        max_count = int(self.get("Pin.MaxHistoryCount", 25))
        metas = sorted(self.history_dir.glob("*.his.json"), reverse=True)
        for old_meta in metas[max_count:]:
            try:
                with open(old_meta, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                img_path = Path(meta.get("image_path", ""))
                if img_path.exists():
                    img_path.unlink()
                old_meta.unlink()
            except Exception:
                pass

    @staticmethod
    def _deep_Merge(target: dict, source: dict) -> None:
        for k, v in source.items():
            if k in target and isinstance(target[k], dict) and isinstance(v, dict):
                ConfigManager._deep_Merge(target[k], v)
            else:
                target[k] = v
