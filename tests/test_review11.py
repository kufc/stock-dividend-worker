"""第十一輪檢查找到的 8 個問題（每一個都先重現過）。"""

import errno
import json
import os
import random
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from conftest import copy_all, pump, run_analysis
from fakes import FakeClassifier
from helpers import make_image
from media_sorter import organizer
from media_sorter.analysis import CONFIRMED, PENDING, SKIPPED, analyze
from media_sorter.config import Category, load_categories, load_settings
from media_sorter.media import looks_incomplete
from media_sorter.workdb import WorkStore
from test_app import pytestmark as needs_display

CATS = [Category("紅"), Category("綠"), Category("藍")]
D = datetime(2024, 5, 3)


def organize(files, src, out, logs, category="貓", **kwargs):
    ops = organizer.plan_operations([(f, category, D) for f in files], out, rename=kwargs.pop("rename", False))
    return ops, organizer.execute(ops, logs, source_dir=src, output_dir=out, **kwargs)


# ------------------------------------------------------------------ 1 紀錄檔寫到一半
class FullDisk:
    """假的檔案：寫到第 limit 個位元組就像磁碟滿了（先寫進一部分才失敗，跟真的一樣）。"""

    def __init__(self, real, limit):
        self.real, self.limit = real, limit

    def write(self, data):
        room = self.limit - self.real.seek(0, os.SEEK_END)
        if room <= 0:
            raise OSError(errno.ENOSPC, "No space left on device")
        return self.real.write(bytes(data[:room]))

    def __getattr__(self, name):
        return getattr(self.real, name)


def test_full_disk_leaves_a_usable_log(tmp_path, monkeypatch):
    src, out, logs = tmp_path / "src", tmp_path / "out, 輸出", tmp_path / "logs"
    files = [make_image(src / f"旅行, {i:02d}.png", (i, 10, 10)) for i in range(20)]
    real = organizer._open_new_log
    for limit in range(900, 1300, 23):  # 斷在一列的各種位置，包含最後一欄中間
        with monkeypatch.context() as m:
            m.setattr(organizer, "_open_new_log", lambda d, limit=limit: (lambda p, f: (p, FullDisk(f, limit)))(*real(d)))
            target = out / str(limit)
            _, result = organize(files, src, target, logs / str(limit))
        assert result.aborted and result.done >= 1 and "紀錄檔寫入失敗" in result.errors[-1][1]
        rows, skipped = organizer.read_log_rows(result.log_path)
        assert len(rows) == result.done and skipped == 0
        rest = [f for f in files if f not in result.done_sources]
        _, again = organize(rest, src, target, logs / str(limit), append_to=result.log_path)  # 清出空間後接著做
        assert not again.errors and len(organizer.read_log_rows(result.log_path)[0]) == result.done + again.done
        undone = organizer.undo(result.log_path) if limit == 900 else None
        assert undone is None or undone.done == result.done + again.done


def test_log_cut_in_the_last_field_keeps_the_other_rows(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    files = [make_image(src / f"{i}.png", (i, 10, 10)) for i in range(4)]
    _, result = organize(files, src, out, tmp_path / "logs")
    raw = result.log_path.read_bytes()
    last_row = raw.rstrip(b"\r\n").rfind(b"\n") + 1
    for cut in range(last_row + 1, len(raw) - 2):  # 斷電留下的半列，切在任何位置都一樣
        rows, _ = organizer._parse_log_bytes(raw[:cut])
        assert len(rows) == 3, cut
    assert len(organizer._parse_log_bytes(raw[:-2])[0]) == 4  # 只少了換行：最後一列是完整的
    tampered = raw.replace(str(out).encode(), str(tmp_path / "elsewhere").encode(), 1)  # 中間的列不一致仍然整份拒絕
    if tampered != raw:
        middle = raw.split(b"\r\n")
        middle[1] = middle[1].rsplit(b",", 1)[0] + b",/somewhere/else"
        with pytest.raises(ValueError, match="不一致"):
            organizer._parse_log_bytes(b"\r\n".join(middle))


# ------------------------------------------------------------------ 2 同一個資料夾整理第二次
@pytest.mark.parametrize("rename", [False, True])
def test_organizing_twice_does_not_duplicate(tmp_path, rename):
    src, out, logs = tmp_path / "src", tmp_path / "out", tmp_path / "logs"
    files = [make_image(src / f"{i}.png", (i * 20, 10, 10)) for i in range(3)]
    _, first = organize(files, src, out, logs, rename=rename)
    before = {p: p.read_bytes() for p in out.rglob("*.png")}
    files.append(make_image(src / "0_new.png", (200, 10, 10)))
    ops, second = organize(files, src, out, logs, rename=rename)
    assert first.done == 3 and second.done == 1 and len(second.already) == 3
    assert len(list(out.rglob("*.png"))) == 4 and all(p.read_bytes() == data for p, data in before.items())
    assert [op.dst.name for op in ops if op.existing is None] == (["貓_004.png"] if rename else ["0_new.png"])  # 編號不跳號
    assert len(organizer.read_log_rows(second.log_path)[0]) == 1  # 舊的複本不算這次建立的：復原這次不會動到它們
    assert organizer.undo(second.log_path).done == 1 and all(p.exists() for p in before)


def test_same_size_and_time_but_different_content_is_still_copied(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    a = make_image(src / "a.png", (10, 10, 10))
    organize([a], src, out, tmp_path / "logs")
    copy = out / "貓" / "a.png"
    data, times = bytearray(copy.read_bytes()), (copy.stat().st_atime_ns, copy.stat().st_mtime_ns)
    data[-1] ^= 1
    copy.write_bytes(data)
    os.utime(copy, ns=times)
    ops, result = organize([a], src, out, tmp_path / "logs")
    assert ops[0].existing == copy and result.done == 1 and not result.already  # 候選要逐位元組核對過才算
    assert (out / "貓" / "a (2).png").read_bytes() == a.read_bytes() and copy.read_bytes() == bytes(data)


def test_two_identical_originals_do_not_share_one_copy(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    a = make_image(src / "a.png", (10, 10, 10))
    organize([a], src, out, tmp_path / "logs")
    b = src / "b.png"
    b.write_bytes(a.read_bytes())
    os.utime(b, ns=(a.stat().st_atime_ns, a.stat().st_mtime_ns))
    ops, result = organize([b, a], src, out, tmp_path / "logs")
    assert result.already == [a] and result.done_sources == [b]
    _, other = organize([a], src, out, tmp_path / "logs", category="狗")  # 改到別的分類：照常複製過去
    assert other.done == 1 and (out / "狗" / "a.png").exists()


@needs_display
def test_second_run_in_the_app_says_nothing_to_copy(app, tmp_path):
    src = tmp_path / "photos"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    run_analysis(app, src)
    copy_all(app)
    assert app.run_info.done == 3
    run_analysis(app, src)
    assert app.show_step(3)
    assert app.page3.copy_btn.cget("text") == "核對 3 個已整理的檔案" and app.plan.total_bytes == 0
    assert "會複製 0 個檔案" in app.page3.summary_var.get() and "3 個以前已經整理過" in app.page3.summary_var.get()
    app.start_copy()
    pump(app.root, lambda: not app.organizing and app.step == 4)
    assert "沒有需要複製的檔案" in app.page4.banner_title.get() and not app.items
    assert app.page4.remove_btn.instate(["disabled"]) and len(list((src / "已分類").rglob("*.png"))) == 3


# ------------------------------------------------------------------ 3 分類改名
def test_renaming_updates_saved_decisions_everywhere(tmp_path):
    store = WorkStore(tmp_path / "w")
    files = [make_image(tmp_path / f"{i}.png", (i, 1, 1)) for i in range(3)]
    for path, chosen in zip(files, ("甲", "乙", "丙"), strict=True):
        store.save_decision(path, CONFIRMED, chosen)
    store.rename_decisions({"甲": "乙", "乙": "甲"})  # 互換名稱
    assert [store.load_decision(p)[1] for p in files] == ["乙", "甲", "丙"]
    store.close()


@needs_display
def test_rename_applies_to_folders_that_are_not_open(app, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    for folder in (one, two):
        make_image(folder / "a.png", (250, 10, 10))
    app.store = app.store or WorkStore(tmp_path / "w")
    run_analysis(app, one)
    app.tree.select_all()
    app.assign("綠")
    run_analysis(app, two)
    app.set_categories([Category("紅"), Category("綠色系"), Category("藍")], {"綠": "綠色系"})
    run_analysis(app, one)
    assert (app.items[0].status, app.items[0].chosen) == (CONFIRMED, "綠色系")


@needs_display
def test_rename_while_analysing_maps_restored_decisions(app, tmp_path):
    from media_sorter.analysis import Item

    make_image(tmp_path / "p" / "a.png", (250, 10, 10))
    run_analysis(app, tmp_path / "p")
    app._analysis_active = True
    app.set_categories([Category("紅"), Category("B"), Category("藍")], {"綠": "B"})
    app.set_categories([Category("紅"), Category("C"), Category("藍")], {"B": "C"})
    result = Item(app.items[0].path, "image", status=CONFIRMED, chosen="綠")  # 背景帶著開始時的名稱回來
    app._handle_message("item", 0, result)
    app._analysis_active = False
    assert app.items[0].chosen == "C"


# ------------------------------------------------------------------ 4、5 工作資料庫
def test_decisions_survive_a_model_change(tmp_path):
    store = WorkStore(tmp_path / "w")
    files = [make_image(tmp_path / f"{i}.png", (250, 10, i)) for i in range(3)]
    first = FakeClassifier()
    first.model_name = "A"
    analyze(files, first, CATS, store=store)
    store.save_decision(files[0], CONFIRMED, "綠")
    store.save_decision(files[1], SKIPPED, None)
    store.save_decision(files[2], CONFIRMED, "已刪除的分類")
    second = FakeClassifier()
    second.model_name = "B"
    items = analyze(files, second, CATS, store=store)
    assert not any(it.cached for it in items) and second.encoded_images == 3  # 真的用新模型重算
    assert [(it.status, it.chosen) for it in items] == [(CONFIRMED, "綠"), (SKIPPED, None), (PENDING, None)]
    make_image(files[0], (10, 10, 250), size=(80, 80))  # 內容換過：舊的決定不再適用
    assert analyze(files[:1], second, CATS, store=store)[0].status == PENDING
    store.close()


def test_analysis_continues_when_results_cannot_be_saved(tmp_path, monkeypatch):
    store = WorkStore(tmp_path / "w")
    files = [make_image(tmp_path / f"{i:02d}.png", (250, 10, 10)) for i in range(10)]

    def full():
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(store, "commit", full)
    delivered = []
    items = analyze(files, FakeClassifier(), CATS, batch_size=4, store=store, on_item=lambda i, it: delivered.append(i))
    assert len(delivered) == 10 and all(it.analyzed for it in items) and "disk is full" in store.write_problem
    monkeypatch.undo()
    analyze(files, FakeClassifier(), CATS, store=store)
    assert store.write_problem == ""
    store.close()


# ------------------------------------------------------------------ 6 動態照片
def test_motion_photos_are_complete_and_truncated_ones_are_not(tmp_path):
    from PIL import Image

    noisy = Image.frombytes("RGB", (400, 300), random.Random(1).randbytes(400 * 300 * 3))
    thumb = make_image(tmp_path / "t.jpg", (1, 2, 3)).read_bytes()
    exif = Image.Exif()
    exif[0x010E] = "x"
    path = tmp_path / "m.jpg"
    noisy.save(path, quality=95, exif=exif.tobytes() + thumb)  # EXIF 區塊裡有一張自己帶結尾標記的小縮圖
    whole = path.read_bytes()
    trailer = random.Random(2).randbytes(300_000).replace(b"\xff\xd9", b"\x00\x00")
    path.write_bytes(whole + trailer)
    assert not looks_incomplete(path)
    for size in (30, len(thumb) + 200, 20_000, len(whole) // 2, len(whole) - 2):
        path.write_bytes(whole[:size])
        assert looks_incomplete(path), size
    path.write_bytes(b"not a jpeg at all")
    assert not looks_incomplete(path)
    png = make_image(tmp_path / "p.png", (1, 2, 3))
    png.write_bytes(png.read_bytes() + bytes(200_000))
    assert not looks_incomplete(png)


# ------------------------------------------------------------------ 7 設定檔裡的怪值
@pytest.mark.parametrize("value", [None, [], {}, 5, "x", True, float("inf"), -1])
def test_odd_values_in_settings_never_stop_the_app(tmp_path, value):
    from media_sorter.config import DEFAULT_SETTINGS

    path = tmp_path / "settings.json"
    for key in DEFAULT_SETTINGS:
        path.write_text(json.dumps({key: value}), encoding="utf-8")
        loaded = load_settings(path)
        assert isinstance(loaded["last_folder"], str) and isinstance(loaded["output_dir"], str)
        assert type(loaded["include_subfolders"]) is bool and loaded["thumb_size"] in ("small", "medium", "large")


def test_odd_values_in_categories_never_stop_the_app(tmp_path):
    path = tmp_path / "categories.json"

    def load(entries):
        path.write_text(json.dumps({"categories": entries}), encoding="utf-8")
        return [(c.name, c.prompts) for c in load_categories(path)]

    assert load([{"name": "我家貓", "prompts": None}]) == [("我家貓", [])]
    assert load([{"name": "我家貓", "prompts": "橘貓\n 睡覺的貓 "}]) == [("我家貓", ["橘貓", "睡覺的貓"])]
    assert load([{"name": "我家貓", "prompts": 3}, 7, None]) == [("我家貓", [])]
    assert len(load([{"name": ""}])) > 5  # 一個能用的都沒有：用預設分類


# ------------------------------------------------------------------ 8 第 3 步的數字
@needs_display
def test_summary_numbers_add_up_in_every_mode(app, tmp_path):
    src = tmp_path / "photos"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    make_image(src / "gray.png", (128, 128, 128))
    run_analysis(app, src)
    app.tree.selection_set(app._iid(0))
    app.assign("綠")
    app.items[-1].neighbor_hint = None
    assert app.show_step(3)
    expected = {"leave": (3, "AI 分好的 2 個、你指定的 1 個。"),
                "unsorted": (4, "AI 分好的 2 個、你指定的 1 個、AI 沒把握而放到「未分類」的 1 個。"),
                "suggest": (4, "AI 分好的 3 個、你指定的 1 個。")}
    for mode, (count, text) in expected.items():
        for item in app.items:
            item.neighbor_hint = None
        app.low_mode_var.set(mode)
        app.refresh_plan()
        assert len(app.plan.ops) == count
        assert app.page3.summary_var.get() == f"會複製 {count} 個檔案到分類資料夾：{text}", mode
    assert Path(app.plan.ops[0].src).exists()


# ------------------------------------------------------------------ 失敗後改了輸出資料夾再重試
def _partial_run(app, tmp_path, monkeypatch):
    src = tmp_path / "photos"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    real = organizer._copy_no_clobber

    def flaky(a, b):
        if a.name == "1.png":
            raise PermissionError(13, "Permission denied", str(a))
        return real(a, b)

    run_analysis(app, src)
    with monkeypatch.context() as m:
        m.setattr(organizer, "_copy_no_clobber", flaky)
        copy_all(app)
    assert app.run_info.done == 2 and len(app.run_info.failures) == 1
    return src


@needs_display
def test_retry_into_another_output_folder_gets_its_own_log(app, tmp_path, monkeypatch):
    src = _partial_run(app, tmp_path, monkeypatch)
    old, other = app.run_info, tmp_path / "other"
    app.output_var.set(str(other))
    app.retry_remaining()
    pump(app.root, lambda: not app.organizing and app.run_info.done == 1)
    assert app.run_info.log_path != old.log_path and app.run_info.output == other and not app.items
    assert "之前已複製的 2 個" in app.page4.result_var.get()
    second = organizer.undo(app.run_info.log_path)
    assert second.done == 1 and not list(other.rglob("*.png"))  # 新資料夾裡的那一份移得掉
    assert organizer.undo(old.log_path).done == 2 and not list((src / "已分類").rglob("*.png"))
    assert len(list(src.glob("*.png"))) == 3


@needs_display
def test_retry_with_an_unusable_new_output_explains_instead_of_using_the_old_one(app, tmp_path, monkeypatch):
    src = _partial_run(app, tmp_path, monkeypatch)
    before = app.run_info
    app.output_var.set(str(src))
    app.retry_remaining()
    assert not app.organizing and app.step == 3 and "不能就是來源資料夾" in app.plan.problem
    assert app.run_info is before and before.done == 2
