"""對抗性驗證（兩個獨立的審查者）找到的問題；每一個都先重現過。"""

import errno
import json
import os
import random
import sqlite3
import threading
from datetime import datetime

import pytest

from conftest import copy_all, pump, run_analysis
from fakes import FakeClassifier
from helpers import make_image
from media_sorter import media, organizer
from media_sorter.analysis import CONFIRMED, PENDING, analyze
from media_sorter.config import Category, load_categories, load_settings
from media_sorter.workdb import WorkStore
from test_app import pytestmark as needs_display
from test_review11 import CATS, FullDisk, organize

NO_SPACE = "database or disk is full"


# ------------------------------------------------------------------ 辨識進行中改分類名稱
class Gated(FakeClassifier):
    gate = threading.Event()

    def encode_prepared(self, tensors):
        assert self.gate.wait(30)
        return super().encode_prepared(tensors)


@needs_display
@pytest.mark.parametrize("new,renames,expected", [
    (["紅", "C", "藍"], {"綠": "C"}, "C"),
    (["綠", "紅", "藍"], {"紅": "綠", "綠": "紅"}, "紅"),
    (["紅", "藍"], {}, None),  # 辨識途中把那個分類刪掉
])
def test_category_changes_during_analysis_reach_every_file(app, tmp_path, new, renames, expected):
    src = tmp_path / "p"
    for i in range(60):
        make_image(src / f"{i:02d}.png", (250, 10, i))
    app.classifier_factory, app.classifier = Gated, None
    Gated.gate.set()
    run_analysis(app, src)
    app.tree.select_all()
    app.assign("綠")
    app.classifier.model_name = "another-model"  # 全部要重算：一部分的決定在改名之前讀，一部分在之後
    Gated.gate.clear()
    app.start_analysis()
    pump(app.root, lambda: len(app.items) == 60)
    import time

    time.sleep(0.3)
    app.set_categories([Category(n) for n in new], renames)
    Gated.gate.set()
    pump(app.root, lambda: not app.analysis_running())
    assert {(it.status, it.chosen) for it in app.items} == {(CONFIRMED, expected) if expected else (PENDING, None)}
    if expected:
        assert {app.store.load_decision(it.path) for it in app.items} == {(CONFIRMED, expected)}


def test_rename_history(tmp_path):
    store = WorkStore(tmp_path / "w")
    start = store.rename_epoch
    store.rename_decisions({"a": "b", "b": "a"})
    store.rename_decisions({"a": "c"})
    assert store.renamed("b", start) == "c" and store.renamed("a", start, start + 1) == "b"
    assert store.renamed("a", start + 1) == "c" and store.renamed(None, start) is None
    store.close()


# ------------------------------------------------------------------ 整理紀錄
def odd_name(folder):
    """檔名裡有殘缺的字元。Windows 上是只有一半的表情符號，其他系統是不合 UTF-8 的位元組。"""
    path = folder / ("trip_\ud83d.png" if os.name == "nt" else os.fsdecode(b"trip_\xff.png"))
    path.write_bytes(make_image(folder / "tmp.png", (9, 9, 9)).read_bytes() + b"x")
    (folder / "tmp.png").unlink()
    return path


def test_a_broken_character_in_a_name_does_not_spoil_the_record(tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    files = [make_image(src / f"{i}.png", (i, 1, 1)) for i in range(2)]
    files.insert(1, odd_name(src))
    _, result = organize(files, src, out, tmp_path / "logs")
    assert result.done == 3 and not result.errors
    rows, _ = organizer.read_log_rows(result.log_path)
    assert {r["原始路徑"] for r in rows} == {str(f) for f in files}
    assert organizer.undo(result.log_path).done == 3 and all(f.exists() for f in files)


@needs_display
def test_a_broken_character_in_a_name_works_in_the_app(app, tmp_path):
    from media_sorter.dialogs import RecordsDialog

    src = tmp_path / "p"
    make_image(src / "a.png", (250, 10, 10))
    odd = odd_name(src)
    run_analysis(app, src)
    assert not app.store.write_problem and len(app.items) == 2
    app.tree.selection_set(app._iid(next(i for i, it in enumerate(app.items) if it.path == odd)))
    app.root.update()
    app.assign("綠")
    assert app.store.load_decision(odd) == (CONFIRMED, "綠")
    copy_all(app)
    assert app.run_info.done == 2
    dialog = RecordsDialog(app.root, app.log_dir, *[lambda *_: None] * 4)
    assert [i.kind for i in dialog.infos.values()] == ["active"]
    dialog.destroy()


@needs_display
@pytest.mark.parametrize("withdraw_works", [True, False])
def test_retry_after_a_log_failure_records_every_copy(app, tmp_path, monkeypatch, withdraw_works):
    src = tmp_path / "p"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    real = organizer._LogWriter.row

    def row(self, values, sync=True):
        if values[1].endswith("1.png"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, values, sync)

    run_analysis(app, src)
    with monkeypatch.context() as m:
        m.setattr(organizer._LogWriter, "row", row)
        if not withdraw_works:
            m.setattr(organizer, "_withdraw_copy", lambda *_: False)
        copy_all(app)
    assert app.run_info.aborted
    app.retry_remaining()
    pump(app.root, lambda: not app.organizing)
    assert app.run_info.done == 3 and app.run_info.already == 0 and "以前已經整理過" not in app.page4.result_var.get()
    rows, _ = organizer.read_log_rows(app.run_info.log_path)
    copies = {str(p) for p in (src / "已分類").rglob("*.png")}
    assert {os.path.normcase(r["新路徑"]) for r in rows} <= {os.path.normcase(c) for c in copies}
    assert len(rows) == 3 and len(copies) == (3 if withdraw_works else 4)


def test_withdraw_only_removes_an_identical_copy(tmp_path):
    a, b = make_image(tmp_path / "a.png", (1, 1, 1)), make_image(tmp_path / "b.png", (2, 2, 2))
    assert not organizer._withdraw_copy(a, b) and b.exists()
    b.write_bytes(a.read_bytes())
    b.chmod(0o444)
    assert organizer._withdraw_copy(a, b) and not b.exists() and a.exists()
    assert not organizer._withdraw_copy(tmp_path / "gone.png", a) and a.exists()


def test_append_after_outside_edits(tmp_path):
    src, out, logs = tmp_path / "src", tmp_path / "out", tmp_path / "logs"
    files = [make_image(src / f"照片{i}.png", (i, 1, 1)) for i in range(4)]
    _, first = organize(files[:3], src, out, logs)
    whole = first.log_path.read_bytes()

    first.log_path.write_bytes(whole[:-2])  # 最後一列是完整的，只少了換行：不能丟
    _, again = organize(files[3:], src, out, logs, append_to=first.log_path)
    assert len(organizer.read_log_rows(first.log_path)[0]) == 4

    organizer.undo(first.log_path)
    _, first = organize(files[:3], src, out, logs)
    cut = first.log_path.read_bytes()[:-40]  # 真的只寫到一半：去掉那半列，其他的留著
    first.log_path.write_bytes(cut)
    organize(files[3:], src, out, logs, append_to=first.log_path)
    assert len(organizer.read_log_rows(first.log_path)[0]) == 3

    first.log_path.write_bytes(first.log_path.read_bytes().decode("utf-8-sig").encode("cp950"))  # 被 Excel 改存成 Big5
    before = first.log_path.read_bytes()
    five = make_image(src / "五.png", (5, 1, 1))
    _, other = organize([five], src, out, logs, append_to=first.log_path)
    assert other.log_path != first.log_path and other.warnings and first.log_path.read_bytes() == before
    assert len(organizer.read_log_rows(other.log_path)[0]) == 1


def test_no_empty_record_when_even_the_header_cannot_be_written(tmp_path, monkeypatch):
    real = organizer._open_new_log
    monkeypatch.setattr(organizer, "_open_new_log", lambda d: (lambda p, f: (p, FullDisk(f, 10)))(*real(d)))
    a = make_image(tmp_path / "src" / "a.png", (1, 1, 1))
    with pytest.raises(OSError):
        organize([a], tmp_path / "src", tmp_path / "out", tmp_path / "logs")
    assert not list((tmp_path / "logs").iterdir()) and not (tmp_path / "out").exists()


# ------------------------------------------------------------------ 已經整理過的檔案
@pytest.mark.parametrize("rename", [False, True])
def test_same_name_size_and_time_but_different_content(tmp_path, rename):
    src, out = tmp_path / "src", tmp_path / "out"
    files = [make_image(src / str(i) / "IMG_0001.bmp", (i * 50, 10, 10)) for i in range(5)]
    for f in files:
        os.utime(f, ns=(10**18, 10**18))
    assert len({f.stat().st_size for f in files}) == 1
    for _run in range(3):
        _, result = organize(files, src, out, tmp_path / "logs", rename=rename)
        assert len(list(out.rglob("*.bmp"))) == 5
        random.Random(_run).shuffle(files)
    assert result.done == 0 and len(result.already) == len(set(result.matched)) == 5


def test_candidates_need_the_same_extension_and_time(tmp_path):
    src, folder = tmp_path / "src", tmp_path / "out" / "貓"
    a = make_image(src / "a.png", (1, 1, 1))
    st = a.stat()

    def plan(name, offset):
        for old in folder.glob("*"):
            old.unlink()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(a.read_bytes())
        os.utime(folder / name, ns=(st.st_atime_ns, st.st_mtime_ns + offset))
        return organizer.plan_operations([(a, "貓", datetime(2024, 1, 1))], tmp_path / "out", rename=False)

    assert plan("x.png", 0)[0].existing and plan("x.png", 1_500_000_000)[0].existing  # FAT 只精確到 2 秒
    assert plan("x.png", 60 * 10**9)[0].existing is None and plan("a.jpg", 0)[0].existing is None


def test_free_space_ignores_files_that_are_already_there(tmp_path, monkeypatch):
    import shutil

    src, out = tmp_path / "src", tmp_path / "out"
    a = make_image(src / "a.png", (1, 1, 1))
    organize([a], src, out, tmp_path / "logs")
    monkeypatch.setattr(organizer.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10, 10, 10))
    ops = organizer.plan_operations([(a, "貓", datetime(2024, 1, 1))], out, rename=False)
    assert organizer.free_space_problem(ops) is None


# ------------------------------------------------------------------ 完成頁的數字
def _fail(monkeypatch, *names):
    real = organizer._copy_no_clobber

    def flaky(a, b):
        if a.name in names:
            raise PermissionError(13, "Permission denied", str(a))
        return real(a, b)

    monkeypatch.setattr(organizer, "_copy_no_clobber", flaky)


@needs_display
def test_counts_with_files_that_were_organized_before(app, tmp_path, monkeypatch):
    src = tmp_path / "p"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    run_analysis(app, src)
    copy_all(app)
    for i in range(3, 6):
        make_image(src / f"{i}.png", (250, i, 10))
    run_analysis(app, src)
    real = organizer._copy_no_clobber
    with monkeypatch.context() as m:
        m.setattr(organizer, "_copy_no_clobber", lambda a, b: (real(a, b), app.copy_stop.set()))
        copy_all(app)
    p = app.page4
    assert "已停止：已複製 1／3 個" in p.banner_title.get() and p.retry_btn.cget("text") == "繼續複製剩下的 2 個"
    assert "還沒複製：2 個" in p.result_var.get() and "還沒核對：3 個" in p.result_var.get()
    with monkeypatch.context() as m:
        _fail(m, "5.png")
        app.retry_remaining()
        pump(app.root, lambda: not app.organizing)
    assert "部分完成：已複製 2／3 個，1 個失敗" in p.banner_title.get() and "沒有再複製：3 個" in p.result_var.get()
    assert p.retry_btn.cget("text") == "重試失敗的 1 個"


@needs_display
def test_files_skipped_after_failing_are_not_failures(app, tmp_path, monkeypatch):
    src = tmp_path / "p"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    run_analysis(app, src)
    _fail(monkeypatch, "1.png", "2.png")
    copy_all(app)
    app.items[0].status = "skipped"
    app.retry_remaining()
    pump(app.root, lambda: not app.organizing)
    assert "已複製 1／2 個，1 個失敗" in app.page4.banner_title.get()
    assert len(app.page4.fail_tree.get_children()) == 1
    app.items[-1].status = "skipped"
    app.retry_remaining()
    assert not app.organizing and "完成：已複製 1 個檔案" in app.page4.banner_title.get()


@needs_display
def test_moving_the_output_twice_keeps_every_note(app, tmp_path, monkeypatch):
    src = tmp_path / "p"
    same = make_image(src / "0.png", (250, 1, 10))
    for i in (1, 2):
        (src / f"{i}.png").write_bytes(same.read_bytes())
        os.utime(src / f"{i}.png", ns=(same.stat().st_atime_ns, same.stat().st_mtime_ns))
    run_analysis(app, src)
    with monkeypatch.context() as m:
        _fail(m, "2.png")
        copy_all(app)
        app.output_var.set(str(tmp_path / "B"))
        app.retry_remaining()
        pump(app.root, lambda: not app.organizing)
    app.output_var.set(str(src / "已分類"))  # 改回第一個：那裡相同內容的複本屬於別的原檔，不能算成這個檔案的
    app.retry_remaining()
    pump(app.root, lambda: not app.organizing)
    assert app.run_info.done == 1 and app.run_info.already == 0 and len(list((src / "已分類").rglob("*.png"))) == 3
    assert "之前已複製的 2 個" in app.page4.result_var.get()


@needs_display
def test_step3_does_not_promise_what_is_not_checked_yet(app, tmp_path):
    src = tmp_path / "p"
    make_image(src / "a.png", (250, 1, 10))
    run_analysis(app, src)
    copy_all(app)
    run_analysis(app, src)
    app.show_step(3)
    assert "看起來" in app.page3.summary_var.get() and "不同的才複製" in app.page3.summary_var.get()


# ------------------------------------------------------------------ 存不進磁碟
def _full(*_args, **_kwargs):
    raise sqlite3.OperationalError(NO_SPACE)


def fill_disk(m, store):
    """資料庫的寫入一律失敗（讀取照常），跟磁碟滿了一樣：失敗在真正執行 SQL 的地方。"""
    real = store._db

    class Full:
        def execute(self, sql, *args):
            return real.execute(sql, *args) if sql.lstrip().startswith("SELECT") else _full()

        def __getattr__(self, name):
            return _full if name == "commit" else getattr(real, name)

    m.setattr(store, "_db", Full())


@needs_display
@pytest.mark.parametrize("stop", [False, True])
def test_the_user_is_told_when_results_are_not_saved(app, tmp_path, monkeypatch, stop):
    src = tmp_path / "p"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))

    class Stopping(FakeClassifier):
        def encode_prepared(self, tensors):
            if stop:
                app.stop_event.set()
            return super().encode_prepared(tensors)

    app.classifier_factory = Stopping
    monkeypatch.setattr(app.store, "save_analysis", _full)
    app.folder_var.set(str(src))
    app.root.update()
    app.start_analysis()
    pump(app.root, lambda: not app.analysis_running())
    text = app.status_var.get()
    assert "沒能存到磁碟" in text and "結果已保存" not in text and text.startswith("已停止") == stop


@needs_display
def test_unsaved_choices_are_reported_and_saved_later(app, tmp_path, monkeypatch):
    from tkinter import messagebox

    src = tmp_path / "p"
    for i in range(3):
        make_image(src / f"{i}.png", (250, i, 10))
    run_analysis(app, src)
    shown = []
    monkeypatch.setattr(messagebox, "showwarning", lambda title, text, **k: shown.append(text))
    with monkeypatch.context() as m:
        fill_disk(m, app.store)
        app.tree.select_all()
        app.assign("綠")
        pump(app.root, lambda: shown)
    assert len(shown) == 1 and "沒能存到磁碟" in shown[0]
    app._warn_unsaved()  # 空間清出來之後
    assert not app.store.has_unsaved() and all(app.store.load_decision(it.path) == (CONFIRMED, "綠") for it in app.items)


def test_saved_choices_come_back_even_when_nothing_can_be_written(tmp_path, monkeypatch):
    store = WorkStore(tmp_path / "w")
    a = make_image(tmp_path / "a.png", (250, 1, 1))
    analyze([a], FakeClassifier(), CATS, store=store)
    store.save_decision(a, CONFIRMED, "綠")
    monkeypatch.setattr(store, "lookup", _full)
    monkeypatch.setattr(store, "save_analysis", _full)
    item = analyze([a], FakeClassifier(), CATS, store=store)[0]
    assert (item.status, item.chosen) == (CONFIRMED, "綠") and NO_SPACE in store.write_problem
    store.close()


def test_decision_is_not_applied_to_a_file_replaced_during_analysis(tmp_path):
    store = WorkStore(tmp_path / "w")
    a = make_image(tmp_path / "a.png", (250, 1, 1))
    store.save_decision(a, CONFIRMED, "綠")

    class Replacing(FakeClassifier):
        def encode_prepared(self, tensors):
            make_image(a, (1, 1, 250), size=(90, 70))
            return super().encode_prepared(tensors)

    assert analyze([a], Replacing(), CATS, store=store)[0].status == PENDING
    store.close()


# ------------------------------------------------------------------ 檔案完整與否
def test_flag_saved_by_an_older_version_is_checked_again(tmp_path):
    store = WorkStore(tmp_path / "w")
    good, cut = make_image(tmp_path / "a.jpg", (250, 1, 1)), make_image(tmp_path / "b.jpg", (250, 1, 1), size=(300, 300))
    cut.write_bytes(cut.read_bytes()[:-30])
    analyze([good, cut], FakeClassifier(), CATS, store=store)
    store._db.execute("UPDATE files SET incomplete=1")
    items = analyze([good, cut], FakeClassifier(), CATS, store=store)
    assert [(it.cached, it.incomplete) for it in items] == [(True, False), (True, True)]
    store.close()


def test_truncated_jpeg_with_stray_bytes_in_the_header(tmp_path):
    path = make_image(tmp_path / "a.jpg", (250, 1, 1), size=(300, 300))
    whole = path.read_bytes()
    first = 4 + int.from_bytes(whole[4:6], "big")
    for junk in (b"\x00\x00", b"\x00\xff\x00", bytes(70_000)):
        odd = whole[:first] + junk + whole[first:]
        path.write_bytes(odd)
        assert not media.looks_incomplete(path)
        for size in range(first, len(odd) - 1, 37):
            path.write_bytes(odd[:size])
            assert media.looks_incomplete(path), (junk[:4], size)


def test_end_marker_on_a_block_boundary_and_lookalikes(tmp_path):
    jpg = make_image(tmp_path / "a.jpg", (250, 1, 1))
    whole = jpg.read_bytes()
    start = whole.index(b"\xff\xda")
    for split in (1, 0, -1):  # 結尾標記正好跨在兩次讀取之間
        filler = (1 << 20) - (len(whole) - 2 - start) - split
        jpg.write_bytes(whole[:-2] + b"\x00" * filler + b"\xff\xd9" + bytes(200_000))
        assert not media.looks_incomplete(jpg), split
    png = make_image(tmp_path / "a.png", (1, 2, 3))
    body = png.read_bytes()
    png.write_bytes(body[:33] + b"\x00\x00\x00\x06tEXtFRIEND" + body[33:-12])  # 沒有結尾，但文字裡有 IEND
    assert media.looks_incomplete(png)


# ------------------------------------------------------------------ 設定檔
def test_duplicate_category_names_are_merged(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"categories": [{"name": "我家貓", "prompts": ["橘貓", None]}, {"name": "狗"},
                                               {"name": " 我家貓 ", "prompts": ["橘貓", "睡覺"]}]}), encoding="utf-8")
    loaded = load_categories(path)
    assert [c.name for c in loaded] == ["我家貓", "狗"] and loaded[0].prompts == ["橘貓", "睡覺"]


@needs_display
def test_startup_with_damaged_text_and_numbers(tmp_path, monkeypatch):
    import media_sorter.app as app_module
    from conftest import _close_app
    from media_sorter import config

    settings, categories = tmp_path / "s.json", tmp_path / "c.json"
    settings.write_text('{"output_dir": "x\\ud83d", "rename_pattern": "a\\ud800", "last_folder": "\\ud83d",'
                        '"confidence_threshold": 1' + "0" * 400 + "}", encoding="utf-8")
    categories.write_text('{"categories": [{"name": "貓\\ud83d\\ude00"}, {"name": "狗\\ud83d", "prompts": ["\\ud83d"]}]}',
                          encoding="utf-8")
    loaded = load_settings(settings), load_categories(categories)
    assert loaded[1][0].name == "貓\U0001f600"  # 完整的表情符號不受影響
    config.save_categories(loaded[1], categories)
    monkeypatch.setattr(app_module, "load_settings", lambda: loaded[0])
    monkeypatch.setattr(app_module, "load_categories", lambda: loaded[1])
    monkeypatch.setattr(app_module, "WORK_DIR", tmp_path / "work")
    root = app_module.make_root()
    instance = app_module.App(root, classifier_factory=FakeClassifier, model_status_func=lambda choice: None)
    root.update()
    _close_app(instance)


def test_absurdly_nested_json_uses_defaults(tmp_path):
    from media_sorter import config

    path = tmp_path / "s.json"
    path.write_text("[" * 200_000, encoding="utf-8")
    assert load_settings(path)["batch_size"] == config.DEFAULT_SETTINGS["batch_size"]
    config.LOAD_PROBLEMS.clear()


@needs_display
def test_a_full_disk_does_not_break_changing_categories(app, tmp_path, monkeypatch):
    import media_sorter.app as app_module
    from tkinter import messagebox

    shown = []
    monkeypatch.setattr(messagebox, "showwarning", lambda title, text, **k: shown.append(text))
    monkeypatch.setattr(app_module, "save_categories", lambda c: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    app.set_categories([Category("甲"), Category("乙"), Category("丙")])
    assert [c.name for c in app.categories] == ["甲", "乙", "丙"] and "分類清單沒能存到磁碟" in shown[0]


# ------------------------------------------------------------------ 存不進去時改分類、改名、重新辨識（第二輪驗證）
SWAPPED = [Category("綠"), Category("紅"), Category("藍")], {"紅": "綠", "綠": "紅"}


@needs_display
def test_choices_made_on_a_full_disk_follow_renames_and_restarts(app, tmp_path, monkeypatch):
    from tkinter import messagebox

    monkeypatch.setattr(messagebox, "showwarning", lambda *a, **k: None)
    one, two = tmp_path / "one", tmp_path / "two"
    for folder in (one, two):
        for i in range(2):
            make_image(folder / f"{i}.png", (250, i, 10))

    def shown():
        return {(it.status, it.chosen) for it in app.items}

    run_analysis(app, two)
    app.tree.select_all()
    app.assign("綠")  # 這時還存得進去
    run_analysis(app, one)
    with monkeypatch.context() as m:
        fill_disk(m, app.store)
        app.tree.select_all()
        app.assign("綠")
        run_analysis(app, one)  # 還沒存就重新辨識：決定還在
        assert shown() == {(CONFIRMED, "綠")}
        app.set_categories(*SWAPPED)
        assert shown() == {(CONFIRMED, "紅")}
        for folder in (two, one):  # 另一個資料夾裡早就存好的也跟著改
            run_analysis(app, folder)
            assert shown() == {(CONFIRMED, "紅")}, folder
        assert not app.store.save_unsaved()
    app.tree.select_all()
    app.assign("藍")  # 有空間之後的新決定，不能被之後的補存蓋掉
    assert app.store.save_unsaved() and app.store.save_unsaved()
    for folder, name in ((one, "藍"), (two, "紅")):
        run_analysis(app, folder)
        assert shown() == {(CONFIRMED, name)}
    app.store.close()
    app.store = WorkStore(tmp_path / "analysis-cache")
    assert app.store.load_decision(one / "0.png")[1] == "藍" and app.store.load_decision(two / "0.png")[1] == "紅"


def test_store_matches_a_model_when_the_disk_comes_and_goes(tmp_path, monkeypatch):
    for seed in range(40):
        rng = random.Random(seed)
        store = WorkStore(tmp_path / str(seed))
        files = [make_image(tmp_path / f"{i}.png", (i, 1, 1)) for i in range(5)]
        names, expected = ["a", "b", "c"], {}
        context = None
        for _step in range(40):
            action = rng.random()
            try:
                if action < 0.15:
                    if context is None:
                        context = pytest.MonkeyPatch()
                        fill_disk(context, store)
                    else:
                        context.undo()
                        context = None
                elif action < 0.7:
                    path = rng.choice(files)
                    choice = rng.choice([(CONFIRMED, rng.choice(names)), ("skipped", None), (PENDING, None)])
                    expected[path] = None if choice[0] == PENDING else choice
                    store.save_decision(path, *choice)
                elif action < 0.9:  # 改名：互換、改成新的、改成刪掉的分類用過的名稱
                    new = rng.sample("abcdef", 3)
                    renames = {o: n for o, n in zip(names, new, strict=True) if o != n}
                    for path, choice in expected.items():
                        if choice and choice[1]:
                            expected[path] = (CONFIRMED, renames.get(choice[1], choice[1]))
                    names = new
                    store.rename_decisions(renames)
                else:
                    store.save_unsaved()
            except sqlite3.OperationalError:
                assert context is not None
            assert {p: store.load_decision(p) for p in files} == {p: expected.get(p) for p in files}, seed
        if context is not None:
            context.undo()
        assert store.save_unsaved() and not store.has_unsaved()
        store.close()
        store = WorkStore(tmp_path / str(seed))
        assert {p: store.load_decision(p) for p in files} == {p: expected.get(p) for p in files}, seed
        store.close()


@needs_display
@pytest.mark.parametrize("at_once", [False, True])
def test_a_deleted_category_does_not_come_back_as_another(app, tmp_path, at_once):
    one, two = tmp_path / "one", tmp_path / "two"
    for folder in (one, two):
        make_image(folder / "a.png", (250, 1, 10))
        run_analysis(app, folder)
        app.tree.select_all()
        app.assign("綠")
    if not at_once:
        app.set_categories([Category("紅"), Category("藍")])
    app.set_categories([Category("紅"), Category("綠")], {"藍": "綠"})
    for folder in (None, one, two):
        if folder:
            run_analysis(app, folder)
        assert (app.items[0].status, app.items[0].chosen) == (PENDING, None)


def test_record_cut_inside_any_character_is_readable(tmp_path):
    src = tmp_path / "src"
    files = [make_image(src / "a.png", (1, 1, 1)), odd_name(src)]
    _, result = organize(files, src, tmp_path / "out", tmp_path / "logs")
    raw = result.log_path.read_bytes()
    for cut in range(raw[:-2].rfind(b"\n") + 1, len(raw)):
        assert len(organizer._parse_log_bytes(raw[:cut])[0]) >= 1, cut


@needs_display
def test_unsaved_choices_are_saved_when_closing(app, tmp_path, monkeypatch):
    src = tmp_path / "p"
    a = make_image(src / "a.png", (250, 1, 10))
    run_analysis(app, src)
    with monkeypatch.context() as m:
        fill_disk(m, app.store)
        app.tree.select_all()
        app.assign("綠")
    app.shutdown()
    store = WorkStore(tmp_path / "analysis-cache")
    assert store.load_decision(a) == (CONFIRMED, "綠")
    store.close()


@needs_display
def test_retry_does_not_share_a_copy_that_was_already_counted(app, tmp_path, monkeypatch):
    src = tmp_path / "p"
    a = make_image(src / "a.png", (250, 1, 10))
    run_analysis(app, src)
    copy_all(app)
    b = src / "b.png"  # 內容、大小、時間都跟 a 一樣，但還沒有自己的複本
    b.write_bytes(a.read_bytes())
    os.utime(b, ns=(a.stat().st_atime_ns, a.stat().st_mtime_ns))
    run_analysis(app, src)
    with monkeypatch.context() as m:
        _fail(m, "b.png")
        copy_all(app)
    assert app.run_info.already == 1 and len(app.run_info.failures) == 1
    app.retry_remaining()
    pump(app.root, lambda: not app.organizing)
    assert app.run_info.done == 1 and app.run_info.already == 1
    assert len(list((src / "已分類").rglob("*.png"))) == 2


def fail_commit(m, store):
    """每一句 SQL 都成功，最後 COMMIT 才失敗：前面做的必須全部收回。"""
    real = store._db

    class NoCommit:
        commit = staticmethod(_full)

        def __getattr__(self, name):
            return getattr(real, name)

    m.setattr(store, "_db", NoCommit())


def test_a_failed_write_leaves_nothing_half_done(tmp_path, monkeypatch):
    store = WorkStore(tmp_path / "w")
    a, b = make_image(tmp_path / "a.png", (1, 1, 1)), make_image(tmp_path / "b.png", (2, 2, 2))
    store.save_decision(a, CONFIRMED, "紅")
    store.save_decision(b, CONFIRMED, "綠")
    with monkeypatch.context() as m:
        fail_commit(m, store)
        with pytest.raises(sqlite3.OperationalError):
            store.rename_decisions({"紅": "綠", "綠": "紅"})
        for _again in range(3):  # 每次失敗後都要看：互換重複套用偶數次剛好會變回原樣，只看最後會漏掉
            assert (store.load_decision(a)[1], store.load_decision(b)[1]) == ("綠", "紅")
            assert not store.save_unsaved()
    assert store.save_unsaved()
    store.close()
    store = WorkStore(tmp_path / "w")
    assert (store.load_decision(a)[1], store.load_decision(b)[1]) == ("綠", "紅")
    store.close()


def test_discarded_analysis_results_are_reported(tmp_path, monkeypatch):
    store = WorkStore(tmp_path / "w")
    a = make_image(tmp_path / "a.png", (1, 1, 1))
    assert not store.write_problem
    with monkeypatch.context() as m:
        fail_commit(m, store)
        with pytest.raises(sqlite3.OperationalError):
            store.save_decision(a, CONFIRMED, "綠")
    assert NO_SPACE in store.write_problem  # 同一筆交易裡的辨識結果一起收回了，使用者要知道
    store.close()


def test_clearing_also_forgets_what_was_not_saved_yet(tmp_path, monkeypatch):
    store = WorkStore(tmp_path / "w")
    a = make_image(tmp_path / "a.png", (1, 1, 1))
    with monkeypatch.context() as m:
        fill_disk(m, store)
        with pytest.raises(sqlite3.OperationalError):
            store.save_decision(a, CONFIRMED, "綠")
    store.clear()
    assert not store.has_unsaved() and store.save_unsaved() and store.load_decision(a) is None
    store.close()


@needs_display
def test_a_rename_that_was_not_saved_is_reported_and_retried(app, tmp_path, monkeypatch):
    from tkinter import messagebox

    src = tmp_path / "p"
    a = make_image(src / "a.png", (250, 1, 10))
    run_analysis(app, src)
    app.tree.select_all()
    app.assign("綠")
    app.items = []  # 清單裡沒有要存的決定：只剩改名這件事
    shown = []
    monkeypatch.setattr(messagebox, "showwarning", lambda title, text, **k: shown.append(text))
    with monkeypatch.context() as m:
        fill_disk(m, app.store)
        app.set_categories(*SWAPPED)
        pump(app.root, lambda: shown)
    app._warn_unsaved()
    assert not app.store.has_unsaved() and app.store.load_decision(a) == (CONFIRMED, "紅")


@needs_display
def test_closing_asks_first_when_choices_are_still_not_saved(app, tmp_path, monkeypatch):
    import media_sorter.app as app_module
    from tkinter import messagebox

    src = tmp_path / "p"
    a = make_image(src / "a.png", (250, 1, 10))
    run_analysis(app, src)
    asked, closed = [], []
    monkeypatch.setattr(app_module, "save_settings", lambda s: None)
    answer = {"close": False}
    monkeypatch.setattr(messagebox, "askyesno", lambda title, text, **k: asked.append(text) or answer["close"])
    with monkeypatch.context() as stay, monkeypatch.context() as m:  # 離開時要還原：沒真的關掉的視窗會影響後面的測試
        stay.setattr(app, "shutdown", lambda: closed.append(1))
        stay.setattr(app.root, "destroy", lambda: None)
        fill_disk(m, app.store)
        app.tree.select_all()
        app.assign("綠")
        app.on_close()
        assert len(asked) == 1 and "還沒能存到磁碟" in asked[0] and not closed and not app.stop_event.is_set()
        answer["close"] = True
        app.on_close()
        assert len(asked) == 2 and len(closed) == 1
        m.undo()
        app.on_close()  # 有空間了：存好直接關，不再問
        assert len(asked) == 2 and len(closed) == 2 and app.store.load_decision(a) == (CONFIRMED, "綠")
