"""設定檔與分類清單的讀寫。

使用者資料的位置：
- 用安裝程式（setup.exe）安裝時：程式在安裝資料夾，使用者資料放在 %LOCALAPPDATA%\\AI Media Sorter
- 免安裝（ZIP＋install.bat）時：放在程式資料夾（start.bat 旁邊），方便找到與備份
內容：
- categories.json：分類清單（可在程式內「分類設定」編輯）
- settings.json：其他設定（模型、影片取樣張數、上次使用的資料夾⋯）
- logs/：每次整理的紀錄（可用來復原）與錯誤紀錄
- analysis-cache/：辨識結果、你改過的分類與縮圖（程式關掉後可以接續；刪掉只是要重新辨識）
- model-verified.json、model-config/：模型檔的核對紀錄與給 AI 元件的本機設定（可以刪，會自動重建）
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .prompts import BUILTIN_PROMPTS, DEFAULT_CATEGORY_NAMES, upgrade_prompts

ROOT = Path(__file__).resolve().parent.parent
INSTALLED = (ROOT / "installed.flag").is_file()  # 由安裝程式（setup.exe）安裝的版本
DATA_DIR_NAME = "AI Media Sorter"
DATA_MARKER = ".media-sorter-data"  # 資料資料夾裡的標記檔；解除安裝程式只會清理有這個標記的資料夾


def default_data_dir() -> Path:
    # MEDIA_SORTER_HOME 只給開發與測試用。安裝版一律用固定位置：解除安裝程式只認得那裡，
    # 讓環境變數把資料帶到別處的話，解除安裝時會找不到（也就清不掉）。
    override = os.environ.get("MEDIA_SORTER_HOME")
    if override and not INSTALLED:
        return Path(override)
    if INSTALLED:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / DATA_DIR_NAME
    return ROOT


APP_DIR = default_data_dir()
CATEGORIES_FILE = APP_DIR / "categories.json"
SETTINGS_FILE = APP_DIR / "settings.json"
LOG_DIR = APP_DIR / "logs"
WORK_DIR = APP_DIR / "analysis-cache"  # 工作資料庫與縮圖快取（見 workdb）：辨識結果與你的修改，可以接續
MODEL_STAMP_FILE = APP_DIR / "model-verified.json"  # 哪些模型檔已經核對過雜湊（見 netpolicy）
MODEL_CONFIG_DIR = APP_DIR / "model-config"          # 給 open_clip 的本機模型設定（指向核對過的檔案）

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".m4v", ".webm", ".flv", ".3gp", ".mts", ".m2ts", ".mpg", ".mpeg"}

# 多語言 CLIP 模型，分類名稱可以直接用中文。
#
# 版本是固定的：每個模型記著 Hugging Face 上的 commit（*_revision）與每個檔案的大小、SHA-256（*_files）。
# 程式只下載、只載入這些檔案，載入前會核對（見 netpolicy）；上游就算更新了 main，這裡的結果也不會變。
# 要換版本：改 revision → 執行 python tools/update_model_pins.py 重新產生檔案清單 → 重跑
# tests/manual/dump_embeddings.py 與評測（docs/evaluation.md），因為向量與門檻都跟著模型走。
_XLMR_TOKENIZER_FILES = {
    "sentencepiece.bpe.model": (5069051, "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865"),
    "tokenizer.json": (9096718, "a898ea75433890f6610f4e470b8ebeb0c21dce5c8dd61f892eb09eb5919d2e2c"),
    "tokenizer_config.json": (25, "994f46754c5bf4014f1aa92d34b1374319c3a6b3f702105cd5b742beaecd18ce"),
}
MODEL_PRESETS = {
    "standard": {
        "label": "標準（速度快，首次下載約 1.5 GB）",
        "arch": "xlm-roberta-base-ViT-B-32",
        "pretrained": "laion5b_s13b_b90k",
        # 在 Hugging Face 上的位置（下載、判斷「已下載」與解除安裝時使用；要跟 open_clip 的設定一致，見 tests）
        "hf_repo": "laion/CLIP-ViT-B-32-xlm-roberta-base-laion5B-s13B-b90k",
        "hf_revision": "506d40eb551f4801a1c27fc20a31c7b8f590deda",
        "hf_files": {
            "open_clip_pytorch_model.bin":
                (1464635263, "a5412f19cca70db8d434f68361f7254bd322a553455a63dbb709bd6a650cf378"),
        },
        "tokenizer_repo": "xlm-roberta-base",
        "tokenizer_revision": "e73636d4f797dec63c3081bb6ed5c7b0bb3f2089",
        "tokenizer_files": {
            "config.json": (615, "d66ed8cd4f2a93b358c245e50736fa389ed4f35c0bae7aad0b32abb20c62b579"),
            **_XLMR_TOKENIZER_FILES,
        },
    },
    "accurate": {
        "label": "高精準（首次下載約 5 GB，建議顯示卡記憶體 6 GB 以上）",
        "arch": "xlm-roberta-large-ViT-H-14",
        "pretrained": "frozen_laion5b_s13b_b90k",
        "hf_repo": "laion/CLIP-ViT-H-14-frozen-xlm-roberta-large-laion5B-s13B-b90k",
        "hf_revision": "f9ab955287d06ac45c7654f26fecd29301c70a1f",
        "hf_files": {
            "open_clip_pytorch_model.bin":
                (4772387963, "ee81ce53c8591d48ee5e7b390b2f10d502c721df5920c3096c6bdb54d1459881"),
        },
        "tokenizer_repo": "xlm-roberta-large",
        "tokenizer_revision": "c23d21b0620b635a76227c604d44e43a9f0ee389",
        "tokenizer_files": {
            "config.json": (616, "ec7c3a99c58a38ebb702a2297f1c4586944e841b5eb29d201ff87e0f9c9abe0e"),
            **_XLMR_TOKENIZER_FILES,
        },
    },
}
WEIGHTS_FILE = "open_clip_pytorch_model.bin"
MODEL_CHOICES = {
    # 「auto」這個值保留給舊的設定檔；現在一律是標準模型（高精準模型在獨立測試集上沒有比較準，見 docs/evaluation.md）
    "auto": "建議：標準模型（速度快，約 1.5 GB）",
    **{key: preset["label"] for key, preset in MODEL_PRESETS.items()},
}

RENAME_PATTERN_PRESETS = [
    "{分類}_{序號}",
    "{分類}_{日期}_{序號}",
    "{日期}_{分類}_{序號}",
    "{分類}_{原檔名}",
]

# 整理時的命名方式：(顯示名稱, 樣式)；樣式是 None 代表保留原檔名
RENAME_MODES = {
    "keep": ("保留原檔名", None),
    "category_seq": ("分類＋序號　例：貓_001.jpg", "{分類}_{序號}"),
    "date_category_seq": ("日期＋分類＋序號　例：20240503_貓_001.jpg", "{日期}_{分類}_{序號}"),
    "custom": ("自訂格式", None),
}
THUMB_SIZE_CHOICES = ("small", "medium", "large")  # 「檢查分類」縮圖格的縮圖大小

DEFAULT_SETTINGS = {
    "model": "auto",
    "video_frames": 8,
    "batch_size": 16,
    # 「需檢查」門檻。0.7：依開發集的門檻表選的（docs/evaluation.md）——比 0.5 多攔下約四分之一「不屬於任何分類」的檔案，
    # 代價是分對的檔案約 4% 會被多標一次。使用者可以在「設定」調整。
    "confidence_threshold": 0.7,
    "defaults_version": 2,  # 預設值改版時用來升級舊設定檔（見 load_settings）
    "include_subfolders": True,
    "rename_mode": "keep",
    "rename_pattern": RENAME_PATTERN_PRESETS[0],
    "thumb_size": "medium",
    "output_dir": "",
    "last_folder": "",
}


@dataclass
class Category:
    """一個分類。name 會用來當資料夾名稱與檔名；prompts 是給 AI 看的描述（中英文皆可，多寫幾種說法比較準）。"""

    name: str
    prompts: list[str] = field(default_factory=list)

    def texts(self) -> list[str]:
        texts = [p.strip() for p in self.prompts if p.strip()]
        texts.append(self.name)
        texts.append(f"一張{self.name}的照片")
        return list(dict.fromkeys(texts))

    def to_dict(self) -> dict:
        return {"name": self.name, "prompts": self.prompts}


DEFAULT_CATEGORIES = [Category(name, list(BUILTIN_PROMPTS[name])) for name in DEFAULT_CATEGORY_NAMES]


def ensure_data_dir(path: Path | None = None) -> None:
    """建立使用者資料夾並放入標記檔（資料夾就是程式資料夾本身時不需要）。失敗不影響使用。"""
    path = Path(path) if path is not None else APP_DIR
    if path == ROOT:
        return
    try:
        path.mkdir(parents=True, exist_ok=True)
        marker = path / DATA_MARKER
        if not marker.exists():
            marker.write_text("AI Media Sorter user data. Do not delete this file.\n", encoding="utf-8")
    except OSError:
        pass


LOAD_PROBLEMS: list[str] = []  # 讀設定時發現的問題（給介面在啟動後顯示一次）


def _read_json(path: Path):
    """讀 JSON 設定檔。檔案壞掉（斷電留下的空檔、被改壞、編碼不對）時不能讓程式開不起來：
    把壞的那份改名留在旁邊（內容不丟），這次用預設值，並記下來讓介面告訴使用者。"""
    try:
        with open(path, encoding="utf-8") as f:
            return _clean_text(json.load(f))
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError) as exc:  # ValueError 含 JSON 格式錯誤與編碼錯誤
        aside = None
        try:
            from datetime import datetime

            aside = path.with_name(f"{path.name}.壞掉_{datetime.now():%Y%m%d_%H%M%S}")
            os.replace(path, aside)
        except OSError:
            aside = None
        LOAD_PROBLEMS.append(
            f"「{path.name}」讀不出來（{type(exc).__name__}），這次改用預設值。"
            + (f"原本的檔案已改名保留：{aside}" if aside else "原本的檔案還在原位，請檢查它是否被其他程式使用。"))
        return None


def _clean_text(value):
    """把文字裡殘缺的字元（只有一半的表情符號）換成「�」：這種字存不進檔案，也顯示不出來，會讓程式開不起來。"""
    if isinstance(value, str):
        return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    if isinstance(value, list):
        return [_clean_text(v) for v in value]
    if isinstance(value, dict):
        return {_clean_text(k): _clean_text(v) for k, v in value.items()}
    return value


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == APP_DIR:
        ensure_data_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())  # 先確實寫進磁碟再換檔：斷電時不會留下一個空的設定檔
    os.replace(tmp, path)


def load_categories(path: Path = CATEGORIES_FILE) -> list[Category]:
    data = _read_json(path)
    defaults = [Category(c.name, list(c.prompts)) for c in DEFAULT_CATEGORIES]
    if not isinstance(data, dict) or not isinstance(data.get("categories"), list) or not data["categories"]:
        return defaults
    categories = []
    seen: dict[str, Category] = {}
    for entry in data["categories"]:
        if not isinstance(entry, dict):
            continue
        name = " ".join(str(entry.get("name", "")).split())  # 名稱中的換行、定位字元一律換成空白
        if not name:
            continue
        prompts = upgrade_prompts(name, _prompt_list(entry.get("prompts")))
        if name in seen:  # 同名的分類（手動改過、兩份清單貼在一起）：合併成一個，補充說明都留著
            seen[name].prompts.extend(p for p in prompts if p not in seen[name].prompts)
            continue
        seen[name] = Category(name, prompts)
        categories.append(seen[name])
    return categories or defaults


def _prompt_list(value) -> list[str]:
    """補充說明應該是清單；別人分享或手動改過的檔案可能是一段文字（一行一句）或空值，都要讀得進來。"""
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, (list, tuple)):
        return [str(p) for p in value if p is not None]
    return []


def save_categories(categories: list[Category], path: Path = CATEGORIES_FILE) -> None:
    _write_json(path, {"categories": [c.to_dict() for c in categories]})


def _clamped_int(value, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError, OverflowError):  # OverflowError：Infinity
        return default


def _clamped_float(value, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def load_settings(path: Path = SETTINGS_FILE) -> dict:
    """讀取設定；數值會夾在合理範圍內，型別不對或壞掉的值一律用預設值（避免例如 batch_size=0 讓辨識空轉）。"""
    settings = dict(DEFAULT_SETTINGS)
    data = _read_json(path)
    if isinstance(data, dict):
        settings.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        # 舊版的預設門檻是 0.5。設定檔裡的 0.5 分不出是「沒改過」還是「特地選的」；因為新預設比較保守
        # （多一些檔案進「需檢查」，不會讓任何檔案被分錯），所以舊設定檔的 0.5 一律升級成新預設，只做這一次。
        if _clamped_int(data.get("defaults_version", 1), 0, 1000, 1) < 2 and settings.get("confidence_threshold") == 0.5:
            settings["confidence_threshold"] = DEFAULT_SETTINGS["confidence_threshold"]
    settings["defaults_version"] = DEFAULT_SETTINGS["defaults_version"]
    settings["batch_size"] = _clamped_int(settings.get("batch_size"), 1, 256, DEFAULT_SETTINGS["batch_size"])
    settings["video_frames"] = _clamped_int(settings.get("video_frames"), 1, 32, DEFAULT_SETTINGS["video_frames"])
    settings["confidence_threshold"] = _clamped_float(
        settings.get("confidence_threshold"), 0.05, 0.95, DEFAULT_SETTINGS["confidence_threshold"])
    for key in ("model", "rename_mode", "thumb_size", "output_dir", "last_folder"):  # 這些一定是文字
        if not isinstance(settings.get(key), str):
            settings[key] = DEFAULT_SETTINGS[key]
    if settings.get("model") not in MODEL_CHOICES:
        settings["model"] = DEFAULT_SETTINGS["model"]
    if settings.get("rename_mode") not in RENAME_MODES:
        settings["rename_mode"] = DEFAULT_SETTINGS["rename_mode"]
    if not isinstance(settings.get("rename_pattern"), str) or not settings["rename_pattern"].strip():
        settings["rename_pattern"] = DEFAULT_SETTINGS["rename_pattern"]
    if settings.get("thumb_size") not in THUMB_SIZE_CHOICES:
        settings["thumb_size"] = DEFAULT_SETTINGS["thumb_size"]
    for key in ("include_subfolders",):
        if not isinstance(settings.get(key), bool):
            settings[key] = DEFAULT_SETTINGS[key]
    return settings


def save_settings(settings: dict, path: Path = SETTINGS_FILE) -> None:
    _write_json(path, settings)


def acquire_app_lock(lock_dir: Path | None = None):
    """取得「程式執行中」的鎖；已被另一個視窗（或安裝程式）持有時回傳 None。

    回傳的檔案物件要一直保留到程式結束（關閉就會釋放鎖）。
    """
    lock_dir = lock_dir or LOG_DIR
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        if lock_dir == LOG_DIR:
            ensure_data_dir()
        handle = open(lock_dir / "app.lock", "a+")
    except OSError:
        return None
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle
