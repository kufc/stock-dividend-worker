"""讀取圖片與影片：掃描資料夾、載入圖片、從影片平均擷取畫面、取得拍攝日期、產生縮圖。"""

from __future__ import annotations

import io
import os
import re
import stat
import sys
import threading
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from PIL import Image, ImageFile, ImageOps

from .config import IMAGE_EXTS, VIDEO_EXTS

try:  # iPhone 的 HEIC 照片
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover - 選用功能
    pass

# 單一張圖的像素上限：3 億（涵蓋 200MP 手機照片、全景照）。這是「硬上限」：超過就不解碼。
# 注意 Pillow 自己的 MAX_IMAGE_PIXELS 不是硬上限——超過只是警告，要超過「兩倍」（6 億）才丟錯誤；
# 6 億像素的 RGB 圖解開要 1.8 GB。所以每一條讀圖的路徑都在解碼前自己檢查寬×高（check_pixels），
# Pillow 的設定只當第二道防線（open_checked 開檔時把它的警告當成錯誤）。
MAX_PIXELS = 300_000_000
Image.MAX_IMAGE_PIXELS = MAX_PIXELS
# 傳輸中斷而不完整的 JPEG 仍讀出可用的部分（缺的部分補灰色），而不是整張當成讀取失敗
ImageFile.LOAD_TRUNCATED_IMAGES = True

THUMB_SIZE = 480
ANALYSIS_SIZE = 640
# 超過這麼多像素、又不是 JPEG／MPO（無法用 draft 縮小解碼）的圖片，同一時間只解碼一張，
# 避免好幾個執行緒同時把好幾張巨圖整張攤開在記憶體裡
LARGE_DECODE_PIXELS = 50_000_000
_decode_semaphore = threading.Semaphore(1)
EXIF_IFD = 0x8769
EXIF_DATE_TAGS = [(EXIF_IFD, 36867), (EXIF_IFD, 36868), (None, 306)]  # 拍攝時間、數位化時間、修改時間
DATE_RE = re.compile(r"(\d{4})[:\-/](\d{2})[:\-/](\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?")
MIN_YEAR = 1990

# 掃描時跳過的系統／NAS 資料夾（不分大小寫）
SKIP_DIRS = {"$recycle.bin", "recycler", "system volume information", "@eadir", "#recycle", "#snapshot",
             ".@__thumb", "found.000"}
FILE_ATTRIBUTE_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x4)
FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
# 雲端同步資料夾（OneDrive「檔案隨選」等）裡「只在雲端」的檔案：本機只有一個佔位項目，一讀內容 Windows 就會把整個檔案下載回來。
# 屬性：OFFLINE、RECALL_ON_OPEN、RECALL_ON_DATA_ACCESS（Windows 文件記載的檔案屬性）。
CLOUD_ONLY_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000


def is_cloud_only(path: Path) -> bool:
    """這個檔案的內容是不是還在雲端（讀它會觸發下載）。只有 Windows 有這種屬性；其他系統一律 False。"""
    try:
        return bool(getattr(os.stat(path), "st_file_attributes", 0) & CLOUD_ONLY_ATTRIBUTES)
    except OSError:
        return False


def media_kind(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def _skip_entry(entry: os.DirEntry, is_dir: bool) -> bool:
    name = entry.name
    if name.startswith((".", "$")) or (is_dir and name.casefold() in SKIP_DIRS):
        return True
    if sys.platform == "win32":
        try:
            attrs = entry.stat(follow_symlinks=False).st_file_attributes
        except OSError:
            return True
        if attrs & FILE_ATTRIBUTE_SYSTEM:  # 系統檔（如 Folder.jpg、回收筒）
            return True
        if is_dir and attrs & FILE_ATTRIBUTE_REPARSE_POINT:  # 目錄連接點，避免重複掃描或無限迴圈
            return True
    return False


def _iter_files(folder: Path, recursive: bool, exclude: Path | None):
    """走訪資料夾，逐一產生（沒有被跳過的）檔案路徑。跳過：輸出資料夾、系統資料夾、隱藏與系統檔。"""
    exclude_resolved = os.path.normcase(str(Path(exclude).resolve())) if exclude else None
    stack = [Path(folder)]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:  # 沒有權限的資料夾直接略過
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file()
            except OSError:
                continue
            if _skip_entry(entry, is_dir):
                continue
            path = Path(entry.path)
            if is_dir:
                if recursive and os.path.normcase(str(path.resolve())) != exclude_resolved:
                    stack.append(path)
            elif is_file:
                yield path


def scan_folder(folder: Path, recursive: bool = True, exclude: Path | None = None, *, skip_cloud_only: bool = False,
                stop_event=None) -> list[Path]:
    """找出資料夾內所有支援的圖片與影片（依路徑排序）。

    exclude 資料夾（例如輸出資料夾）、系統資料夾（資源回收筒、NAS 縮圖）、隱藏與系統檔都會被跳過。
    skip_cloud_only：跳過「只在雲端」的檔案（不然辨識會把它們全部下載回來）。
    stop_event 被設定時提早結束（回傳目前找到的）。
    """
    found = []
    for path in _iter_files(folder, recursive, exclude):
        if stop_event is not None and stop_event.is_set():
            break
        if media_kind(path) and not (skip_cloud_only and is_cloud_only(path)):
            found.append(path)
    return sorted(found, key=lambda p: str(p).lower())


@dataclass
class FolderStats:
    """選好資料夾後顯示給使用者看的數量。"""

    images: int = 0
    videos: int = 0
    other: int = 0  # 不支援而會被略過的檔案
    cached: int = 0  # 之前辨識過、結果還存著的（由介面填入，見 workdb）
    cloud_only: int = 0  # 支援的檔案裡「只在雲端」的（辨識會把它們下載回來）

    @property
    def supported(self) -> int:
        return self.images + self.videos


def folder_stats(folder: Path, recursive: bool = True, exclude: Path | None = None) -> FolderStats:
    stats = FolderStats()
    for path in _iter_files(folder, recursive, exclude):
        kind = media_kind(path)
        if kind == "image":
            stats.images += 1
        elif kind == "video":
            stats.videos += 1
        else:
            stats.other += 1
        if kind and is_cloud_only(path):
            stats.cloud_only += 1
    return stats


def _parse_date(raw) -> datetime | None:
    """解析各種日期格式，並排除明顯錯誤的日期（例如 0000:00:00 或未來時間）。"""
    match = DATE_RE.search(str(raw))
    if not match:
        return None
    y, mo, d, h, mi, s = (int(g) if g else 0 for g in match.groups())
    try:
        parsed = datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None
    if parsed.year < MIN_YEAR or parsed > datetime.now() + timedelta(days=2):
        return None
    return parsed


def _exif_date(img: Image.Image) -> datetime | None:
    try:
        exif = img.getexif()
        ifd = exif.get_ifd(EXIF_IFD)
    except Exception:  # noqa: BLE001 - 損壞的 EXIF 不影響讀圖
        return None
    for group, tag in EXIF_DATE_TAGS:
        raw = (ifd if group else exif).get(tag)
        parsed = _parse_date(raw) if raw else None
        if parsed:
            return parsed
    return None


def file_date(path: Path) -> datetime:
    return datetime.fromtimestamp(os.path.getmtime(path))


def to_rgb(img: Image.Image) -> Image.Image:
    """轉成 RGB：16 位元灰階正確縮放、透明背景鋪白色（而不是變成全白或全黑）。"""
    if img.mode.startswith("I") or img.mode == "F":
        arr = np.asarray(img).astype(np.float32)
        top = 65535.0 if img.mode.startswith("I;16") else float(arr.max() or 1.0)
        return Image.fromarray((arr * (255.0 / top)).clip(0, 255).astype(np.uint8)).convert("RGB")
    if img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img if img.mode == "RGB" else img.convert("RGB")


class TooLargeError(ValueError):
    """畫面的像素數超過上限：沒有解碼，直接拒絕。"""


def pixel_limit() -> int:
    return int(Image.MAX_IMAGE_PIXELS or MAX_PIXELS)


def too_large_message(pixels: int | None, what: str = "圖片") -> str:
    limit = f"上限是 {pixel_limit() / 1_000_000:.0f} 百萬像素"
    if pixels:
        return f"{what}太大（約 {pixels / 1_000_000:.0f} 百萬像素，{limit}），為避免記憶體不足沒有讀取"
    return f"{what}太大（{limit}），為避免記憶體不足沒有讀取"


def check_pixels(width: int, height: int, what: str = "圖片") -> None:
    """解碼前的硬上限：寬×高超過上限就拒絕（只需要檔頭的尺寸，不用解開任何像素）。"""
    pixels = int(width) * int(height)
    if pixels > pixel_limit():
        raise TooLargeError(too_large_message(pixels, what))


def _bomb_message(exc: Exception) -> str:
    match = re.search(r"\((\d+) pixels\)", str(exc)) or re.search(r"(\d+) pixels", str(exc))
    return too_large_message(int(match.group(1)) if match else None)


def open_checked(source) -> Image.Image:
    """Image.open，加上像素硬上限。所有讀圖的地方（原檔、縮圖快取）都從這裡開。"""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(source)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise TooLargeError(_bomb_message(exc)) from exc
    try:
        check_pixels(*img.size)
    except TooLargeError:
        img.close()
        raise
    return img


def load_image(path: Path, max_side: int | None = None) -> tuple[Image.Image, datetime | None]:
    """載入圖片並依 EXIF 轉正，回傳 (RGB 圖片, EXIF 拍攝日期)。

    先縮小再轉正與轉色彩，避免在全尺寸影像上做多次複製（省記憶體也快很多）。
    超過像素上限的圖片在解碼前就拒絕（open_checked），訊息是易懂的中文，而不是整包 Pillow 的例外訊息。
    """
    with open_checked(path) as img:
        # 很大張又不是 JPEG／MPO（draft 對它們無效，只能整張解碼）：同一時間只讓一張在解碼，避免併發時記憶體暴增。
        # 尺寸只需要讀檔頭就知道，所以在做任何可能解碼的事之前就先上鎖——
        # 讀 EXIF 也可能觸發解碼（例如 eXIf 區塊放在影像資料之後的 PNG），轉正、轉色彩也會複製整張圖。
        needs_lock = img.size[0] * img.size[1] > LARGE_DECODE_PIXELS and img.format not in ("JPEG", "MPO")
        if needs_lock:
            _decode_semaphore.acquire()
        try:
            date = _exif_date(img)
            if max_side:
                img.draft("RGB", (max_side, max_side))  # JPEG／MPO 直接以縮小比例解碼；其他格式無作用
                img.thumbnail((max_side, max_side))
            else:
                img.load()
            img = to_rgb(ImageOps.exif_transpose(img))
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise TooLargeError(_bomb_message(exc)) from exc  # 例如動圖／多頁圖裡比第一頁大的畫格
        finally:
            if needs_lock:
                _decode_semaphore.release()
    return img, date


def _video_date(container) -> datetime | None:
    raw = (container.metadata or {}).get("creation_time")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).astimezone().replace(tzinfo=None)
    if parsed.year < MIN_YEAR or parsed > datetime.now() + timedelta(days=2):  # 例如 QuickTime 的 1904 年
        return None
    return parsed


def _video_stream(container):
    import av

    for stream in container.streams.video:
        if not stream.disposition & av.stream.Disposition.attached_pic:  # 跳過封面圖
            return stream
    raise ValueError("這個檔案沒有影像（可能是純錄音檔）")


def _stream_sar(stream):
    for owner in (stream, getattr(stream, "codec_context", None)):
        sar = getattr(owner, "sample_aspect_ratio", None)
        if sar:
            return sar
    return None


def _frame_to_image(frame, max_side: int, sar=None) -> Image.Image:
    """依像素長寬比（SAR）與旋轉資訊，把影片畫面轉成正確方向、比例的縮小圖片。"""
    check_pixels(frame.width, frame.height, "影片畫面")  # 檔頭沒寫或中途變大的畫格
    width = frame.width
    if sar and sar.numerator and sar.denominator and sar != 1:
        width = round(width * sar.numerator / sar.denominator)
    scale = min(1.0, max_side / max(width, frame.height))
    w, h = max(2, round(width * scale)), max(2, round(frame.height * scale))
    img = frame.reformat(width=w, height=h, format="rgb24").to_image()
    rotation = getattr(frame, "rotation", 0) or 0  # 手機直式影片
    if rotation % 90 == 0 and rotation % 360:
        img = img.rotate(rotation, expand=True)
    return img


def sample_video_frames(path: Path, count: int = 8, max_side: int = ANALYSIS_SIZE) -> tuple[list[Image.Image], datetime | None]:
    """從影片中平均取 count 張畫面（避開頭尾），回傳 (畫面清單, 影片建立日期)。

    跳轉後會往後解碼到目標時間（而不是直接用前一個關鍵畫格），並略過重複的畫格。
    """
    import av

    frames: list[Image.Image] = []
    with av.open(str(path)) as container:
        date = _video_date(container)
        stream = _video_stream(container)
        context = stream.codec_context
        check_pixels(context.width or 0, context.height or 0, "影片畫面")  # 解碼前先看檔頭宣告的尺寸
        stream.thread_type = "AUTO"
        sar = _stream_sar(stream)
        time_base = stream.time_base
        start = stream.start_time or 0
        end = None
        if stream.duration:
            end = start + stream.duration
        elif container.duration and time_base:
            end = start + int(container.duration / av.time_base / time_base)
        if end is None and time_base:  # 沒有長度資訊（例如直播錄下的 WebM）：只讀封包找出最後時間，不解碼
            last = None
            for packet in container.demux(stream):
                if packet.pts is not None:
                    last = packet.pts if last is None else max(last, packet.pts)
            end = last
            container.seek(0)

        if end is not None and time_base and end > start:
            span = end - start
            targets = [start + int(span * (0.05 + 0.9 * (i + 0.5) / count)) for i in range(count)]
            reseek_gap = int(2 / time_base)  # 下一個目標超過 2 秒遠才重新跳轉，否則繼續往後解碼
            decoder = None
            position = None
            previous_pts = None
            for target in targets:
                try:
                    if decoder is None or position is None or target - position > reseek_gap:
                        container.seek(target, stream=stream, backward=True, any_frame=False)
                        decoder = container.decode(stream)
                    frame = None
                    for candidate in decoder:
                        position = candidate.pts
                        if candidate.pts is None or candidate.pts >= target:
                            frame = candidate
                            break
                except av.error.FFmpegError:
                    decoder, frame = None, None
                if frame is None:
                    continue
                if frame.pts is None or frame.pts != previous_pts:
                    frames.append(_frame_to_image(frame, max_side, sar))
                    previous_pts = frame.pts

        if not frames:  # 無法跳轉：從頭依序解碼，平均保留畫面
            container.seek(0)
            kept: list = []
            for i, frame in enumerate(container.decode(stream)):
                if i % 15 == 0:
                    kept.append(_frame_to_image(frame, max_side, sar))
                    if len(kept) > count * 2:
                        kept = kept[::2]
            step = max(1, len(kept) // count)
            frames = kept[::step][:count]
    if not frames:
        raise ValueError("影片中讀不到任何畫面")
    return drop_blank_frames(frames), date


BLANK_FRAME_MAX_BRIGHTNESS = 16   # 0～255；整張平均比這個暗
BLANK_FRAME_MAX_CONTRAST = 6      # 而且幾乎沒有明暗變化 → 視為黑畫面（淡入淡出、片頭片尾的黑幕）


def is_blank_frame(img: Image.Image) -> bool:
    """幾乎全黑、沒有內容的畫面。這種畫面跟任何分類都不像，卻會被平均進整支影片的分數，還可能被選成縮圖。"""
    small = np.asarray(img.convert("L").resize((32, 32)), dtype=np.float32)
    return float(small.mean()) < BLANK_FRAME_MAX_BRIGHTNESS and float(small.std()) < BLANK_FRAME_MAX_CONTRAST


def drop_blank_frames(frames: list[Image.Image]) -> list[Image.Image]:
    """拿掉黑畫面；全部都是黑畫面（例如整支都很暗的影片）就原樣保留，不能讓影片變成「沒有畫面」。"""
    kept = [frame for frame in frames if not is_blank_frame(frame)]
    return kept or frames


def thumbnail_bytes(img: Image.Image, size: int = THUMB_SIZE) -> bytes:
    thumb = img.copy()
    thumb.thumbnail((size, size))
    buf = io.BytesIO()
    thumb.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


@dataclass
class LoadedMedia:
    frames: list[Image.Image]
    date: datetime
    thumbnail: bytes  # 預覽用縮圖（避免預覽時再讀原檔，HEIC 尤其慢）
    incomplete: bool = False  # 檔案看起來沒傳完（缺結尾）：讀得出來的部分照常辨識，但要請使用者看一下


PNG_END = b"IEND\xaeB`\x82"  # 最後一個區塊的名稱加上固定的檢查碼；只找 IEND 四個字會被說明文字或壓縮資料裡碰巧的內容騙過


def looks_incomplete(path: Path) -> bool:
    """JPEG／PNG 的檔尾標記不見了 → 檔案多半是傳到一半、複製中斷。

    這種圖 Pillow 仍讀得出上半部（缺的部分補灰色，見 LOAD_TRUNCATED_IMAGES），AI 會照樣給它一個分類，
    使用者卻不知道圖是壞的。只找結尾標記，不解碼；判斷不出來（其他格式、讀不到）一律當成完整。

    先看檔尾 64 KB（大部分的檔案這樣就有答案）；沒有才從影像資料開始處往後找：手機的「動態照片」在 JPEG 結尾
    之後還接著一段影片，結尾標記離檔尾好幾 MB。JPEG 只在「影像資料開始之後」找，嵌在 EXIF 裡的小縮圖自己也有
    結尾標記，不能算。
    """
    ext = path.suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png"):
        return False
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            marker, start = (PNG_END, 0) if ext == ".png" else (b"\xff\xd9", _jpeg_scan_start(f, size))
            if start is None:
                return False
            f.seek(max(start, size - 65536))
            if marker in f.read():
                return False
            f.seek(start)
            previous = b""
            while block := f.read(1 << 20):
                if marker in previous + block:
                    return False
                previous = block[-(len(marker) - 1):]
    except OSError:
        return False
    return True


def _jpeg_scan_start(f, size: int) -> int | None:
    """JPEG 第一段影像資料（SOS）開始的位置。開頭的標頭就不完整時回傳檔尾（＝找不到結尾）；不是 JPEG 回傳 None。"""
    f.seek(0)
    if f.read(2) != b"\xff\xd8":
        return None
    position = 2
    while position + 4 <= size:
        f.seek(position)
        head = f.read(4)
        if head[0] != 0xFF:  # 區塊之間夾了多餘的資料（不標準，但看圖程式都會略過）：往後找下一個標記
            f.seek(position)
            skip = f.read(1 << 16).find(b"\xff")
            position += skip if skip >= 0 else 1 << 16
            continue
        if head[1] == 0x00:  # 多餘的資料裡碰巧有 FF：不是標記
            position += 2
            continue
        if head[1] == 0xFF:  # 填充位元組
            position += 1
            continue
        if head[1] == 0xDA:
            return position
        if head[1] == 0x01 or 0xD0 <= head[1] <= 0xD8:  # 沒有長度欄位的標記
            position += 2
            continue
        position += 2 + int.from_bytes(head[2:4], "big")
    return size


def load_media(path: Path, kind: str, video_frames: int = 8) -> LoadedMedia:
    if kind == "video":
        frames, date = sample_video_frames(path, video_frames)
        return LoadedMedia(frames, date or file_date(path), thumbnail_bytes(frames[len(frames) // 2]))
    img, date = load_image(path, max_side=ANALYSIS_SIZE)
    return LoadedMedia([img], date or file_date(path), thumbnail_bytes(img), looks_incomplete(path))


def open_thumbnail(data: bytes, draft_size: int | None = None) -> Image.Image:
    """打開縮圖快取（我們自己存的小 JPEG）。一樣走像素檢查：快取檔萬一被換成別的東西也不會整張解開。"""
    with open_checked(io.BytesIO(data)) as img:
        if draft_size:
            img.draft("RGB", (draft_size, draft_size))
        return img.convert("RGB")


def load_preview(path: Path, kind: str, cached: bytes | None, size: int = THUMB_SIZE) -> Image.Image:
    if cached:
        return open_thumbnail(cached)
    if kind == "video":
        frames, _ = sample_video_frames(path, 1, max_side=size)
        return frames[0]
    img, _ = load_image(path, max_side=size)
    return img
