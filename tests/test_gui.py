"""실제 Tk 창을 띄워 버튼 동작을 처음부터 끝까지 확인하는 테스트."""

import time
import tkinter as tk

import pytest

from test_share import SHARED, app_settings, core, files, git, pcs, push_raw, remote  # noqa: F401
import obsidian_share_gui as gui


@pytest.fixture
def dialogs(monkeypatch):
    shown = []
    answers = {"askyesno": True, "askyesnocancel": True}
    for name in ("showinfo", "showwarning", "showerror", "askyesno", "askyesnocancel"):
        monkeypatch.setattr(
            gui.messagebox,
            name,
            lambda title, text="", _n=name, **k: (shown.append((_n, text)), answers.get(_n))[1],
        )
    monkeypatch.setattr(core, "github_accounts", lambda: [])
    monkeypatch.setattr(app_settings, "find_legacy_config", lambda: None)
    shown_answers = (shown, answers)
    return shown_answers


def open_app():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("화면이 없는 환경")
    root.withdraw()
    return gui.ObsidianShareGUI(root)


def wait(app, until, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        app.root.update()
        if not app.busy and until():
            return
        time.sleep(0.01)
    pytest.fail("시간 초과: " + app.log_widget.get("1.0", "end"))


def test_first_run_upload_then_restart_and_conflict(pcs, remote, dialogs, monkeypatch):
    shown, answers = dialogs
    a, b = pcs
    a.write("n.md", "1")
    monkeypatch.setenv("OBSIDIAN_SHARE_HOME", str(b.home))
    monkeypatch.setattr(app_settings, "detect_vaults", lambda: [str(b.vault)])
    b.write("mine.md", "hello")

    app = open_app()
    wait(app, lambda: app.vault)
    assert app.vault_var.get() == str(b.vault)
    app.url_var.set(b.url)
    app.on_connect()
    wait(app, lambda: app.branch_var.get() == "main")
    app.on_upload()
    wait(app, lambda: ("showinfo", "GitHub에 올렸습니다.") in shown)
    assert files(remote) == {"mine.md"}
    app.root.destroy()

    # 다른 기기가 수정하고 이쪽도 수정 → 충돌 질문 후 '취소'면 그대로 둔다
    a.pull()
    a.write("mine.md", "from a")
    a.upload()
    monkeypatch.setenv("OBSIDIAN_SHARE_HOME", str(b.home))
    b.write("mine.md", "from b")

    app = open_app()  # 재시작하면 저장된 설정으로 바로 연결된다
    wait(app, lambda: app.status_var.get() == "연결됨")
    assert app.url_var.get() == b.url
    answers["askyesnocancel"] = None
    app.on_pull()
    wait(app, lambda: "취소했습니다" in app.log_widget.get("1.0", "end"))
    assert b.read("mine.md") == "from b"
    answers["askyesnocancel"] = True
    app.on_pull()
    wait(app, lambda: app.status_var.get().startswith("불러오기 완료"))
    assert b.read("mine.md") == "from a"
    assert not [s for s in shown if s[0] == "showerror"]
    app.root.destroy()


def test_bad_url_and_unreachable_repo_are_reported(tmp_path, pcs, dialogs, monkeypatch):
    shown, _ = dialogs
    a, _ = pcs
    monkeypatch.setenv("OBSIDIAN_SHARE_HOME", str(a.home))
    monkeypatch.setattr(app_settings, "detect_vaults", lambda: [str(a.vault)])
    app = open_app()
    wait(app, lambda: app.vault)
    app.url_var.set("이상한 주소")
    app.on_connect()
    assert shown[-1][0] == "showwarning"
    app.url_var.set((tmp_path / "none.git").as_uri())
    app.on_connect()
    wait(app, lambda: shown[-1][0] == "showerror")
    assert str(app.vault_combo["state"]) == "readonly"
    app.root.destroy()
