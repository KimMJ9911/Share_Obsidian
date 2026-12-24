"""공유 표시 편집과 선택 창 테스트."""

import tkinter as tk

import pytest

from test_share import app_settings, core, files, git, pcs, remote  # noqa: F401
from test_gui import dialogs, open_app, wait  # noqa: F401
import share_flags
import share_picker
from share_flags import NoteFormatError, set_share_flag


@pytest.mark.parametrize(
    "before, after",
    [
        ("본문\n", "---\nshare: true\n---\n본문\n"),
        ("", "---\nshare: true\n---\n"),
        ("---\n---\nx", "---\nshare: true\n---\nx"),
        ("---\ntags: [a]\n---\nx", "---\ntags: [a]\nshare: true\n---\nx"),
        ("---\nshare: false\nb: 1 # c\n---\nx", "---\nshare: true\nb: 1 # c\n---\nx"),
        ("---\nshare:\nb: 1\n---\n", "---\nshare: true\nb: 1\n---\n"),
        ("---\r\na: 1\r\n---\r\nx\r\n", "---\r\na: 1\r\nshare: true\r\n---\r\nx\r\n"),
        ("\ufeff본문", "\ufeff---\nshare: true\n---\n본문"),
        ("---\nshare: true\n---\nx", "---\nshare: true\n---\nx"),
        ("---\nlist:\n  - a\n---\nx", "---\nlist:\n  - a\nshare: true\n---\nx"),
        ("---\n가로줄로 시작하고 닫히지 않음", "---\nshare: true\n---\n---\n가로줄로 시작하고 닫히지 않음"),
        # 안쪽 속성의 share는 건드리지 않는다
        ("---\no:\n  share: false\n---\n", "---\no:\n  share: false\nshare: true\n---\n"),
    ],
)
def test_turn_on(before, after):
    assert set_share_flag(before, "share", True) == after
    assert core.is_shared(core.parse_frontmatter(after), "share")


def test_turn_off_keeps_rest():
    text = "---\ntitle: '제목'\nshare: \"yes\"\n---\n본문 share: true\n"
    off = set_share_flag(text, "share", False)
    assert off == "---\ntitle: '제목'\nshare: false\n---\n본문 share: true\n"
    assert set_share_flag("본문", "share", False) == "본문"


@pytest.mark.parametrize(
    "text",
    [
        "---\na: [1\n---\nx",
        "---\n그냥 글\n---\nx",
        "---\n{a: 1}\n---\nx",
        "---\nshare: false\nshare: false\n---\n",
        "---\nshare:\n  - a: 1\n    b: 2\n  \n---\n",
    ],
)
def test_unsafe_formats_are_refused_or_exact(text):
    want = not core.is_shared(core.parse_frontmatter(text), "share")
    with pytest.raises(NoteFormatError):
        set_share_flag(text, "share", want)


@pytest.mark.parametrize("key", ["공개", "my-share", "a b", "1x"])
def test_custom_share_key(key):
    text = set_share_flag("x", key, True)
    assert core.is_shared(core.parse_frontmatter(text), key)
    assert not core.is_shared(core.parse_frontmatter(set_share_flag(text, key, False)), key)


def test_apply_backs_up_and_skips_bad_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSIDIAN_SHARE_HOME", str(tmp_path / "app"))
    vault = tmp_path / "vault"
    (vault / "d").mkdir(parents=True)
    (vault / "d" / "한글.md").write_bytes("본문\r\n".encode())
    (vault / "cp949.md").write_bytes("한글".encode("cp949"))
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "x.md").write_text("x")
    notes = {n.key: n for n in share_flags.list_notes(vault, "share")}
    assert set(notes) == {"d/한글.md", "cp949.md"}
    assert notes["cp949.md"].error and not notes["d/한글.md"].error
    changes = {"d/한글.md": True, "cp949.md": True, "없음.md": True}
    assert share_flags.apply_flags(vault, "share", changes) == 1
    assert (vault / "d" / "한글.md").read_bytes() == (
        "---\r\nshare: true\r\n---\r\n본문\r\n".encode()
    )
    assert (vault / "cp949.md").read_bytes() == "한글".encode("cp949")
    backup = next((tmp_path / "app" / "backups").rglob("한글.md"))
    assert backup.read_bytes() == "본문\r\n".encode()


def test_picker_folder_search_and_save(monkeypatch):
    monkeypatch.setattr(share_picker.messagebox, "askyesno", lambda *a, **k: True)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("화면이 없는 환경")
    notes = [
        share_flags.Note("a/1.md", False),
        share_flags.Note("a/b/2.md", False),
        share_flags.Note("a/bad.md", False, "속성 형식 오류"),
        share_flags.Note("top.md", True),
    ]
    saved = []
    w = share_picker.SharePicker(root, notes, lambda c, u: saved.append((c, u)))
    assert str(w.save_btn["state"]) == "disabled"
    w.toggle("d:a")
    assert w.selected == {"a/1.md", "a/b/2.md", "top.md"}
    w.toggle("d:a")
    assert w.selected == {"top.md"}
    w.search_var.set("2")
    w.set_visible(True)
    w.search_var.set("")
    assert w.selected == {"a/b/2.md", "top.md"}
    w.toggle("n:top.md")
    w.toggle("n:a/bad.md")
    w.save(False)
    assert saved == [({"a/b/2.md": True, "top.md": False}, False)]
    root.destroy()


def test_pick_then_upload_end_to_end(pcs, remote, dialogs, monkeypatch):
    shown, _ = dialogs
    a, _ = pcs
    a.write("x/1.md", "one", shared=False)
    a.write("2.md", "two", shared=False)
    monkeypatch.setenv("OBSIDIAN_SHARE_HOME", str(a.home))
    monkeypatch.setattr(app_settings, "detect_vaults", lambda: [str(a.vault)])
    app = open_app()
    app.root.deiconify()
    wait(app, lambda: app.vault)
    app.url_var.set(a.url)
    app.on_connect()
    wait(app, lambda: app.branch_var.get() == "main")
    app.on_pick()
    wait(app, lambda: app.picker is not None and app.picker.winfo_exists())
    app.picker.toggle("d:x")
    app.picker.save(True)
    wait(app, lambda: ("showinfo", "GitHub에 올렸습니다.") in shown)
    assert files(remote) == {"x/1.md"}
    app.root.destroy()
