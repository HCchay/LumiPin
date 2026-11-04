"""旧数据读取兼容；旧名称仅在此处用于定位已有文件，不作为产品标识。"""
from pathlib import Path

import app_paths

LEGACY_CONFIG_NAME = "PixPinConfig.json"
LEGACY_SEARCH_DIRECTORY = "listary_replica"
LEGACY_SEARCH_DATABASE = "listary_index.db"
LEGACY_VERSION = "2.5.0.0-REA-Clone"
LEGACY_WATERMARK = "PixPin 保密水印"


def config_source(directory, current):
    """新版配置优先；迁移只读取旧文件，不删除或覆盖它。"""
    return current if current.exists() else Path(directory) / LEGACY_CONFIG_NAME


def search_source(legacy=None):
    if legacy:
        directory = Path(legacy)
    elif app_paths.is_frozen():
        # 打包版不迁移旧版搜索数据：同事电脑上没有旧目录，指向数据目录内一个不会创建的位置。
        directory = app_paths.data_dir() / LEGACY_SEARCH_DIRECTORY
    else:
        directory = Path(__file__).parent.parent / LEGACY_SEARCH_DIRECTORY
    return directory, directory / "data" / LEGACY_SEARCH_DATABASE


def migrate_brand_defaults(data):
    """仅替换历史默认值，保留用户自己的水印和其他设置。"""
    if data.get("System", {}).get("Version") == LEGACY_VERSION:
        data["System"]["Version"] = "2.5.0.0"
    watermark = data.get("Mark", {}).get("Watermark", {})
    if watermark.get("Text") == LEGACY_WATERMARK:
        watermark["Text"] = "LumiPin 保密水印"
