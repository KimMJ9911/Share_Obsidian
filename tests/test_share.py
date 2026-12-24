"""로컬 bare 레포를 GitHub 대신 써서 여러 기기의 동기화를 재현하는 테스트."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app_settings
import obsidian_share as core

SHARED = "---\nshare: true\n---\n"


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, encoding="utf-8"
    ).stdout.strip()


class Device:
    """앱 데이터 폴더와 vault가 서로 다른 PC 한 대."""

    def __init__(self, tmp_path, name, url, monkeypatch, branch="main"):
        self.home = tmp_path / name / "app"
        self.vault = tmp_path / name / "vault"
        self.vault.mkdir(parents=True)
        self.url, self.mp, self.branch = url, monkeypatch, branch
        self.options = {}

    def cfg(self):
        self.mp.setenv("OBSIDIAN_SHARE_HOME", str(self.home))
        settings = app_settings.load_settings()
        profile = {
            **app_settings.PROFILE_DEFAULTS,
            "repo_url": self.url,
            "branch": self.branch,
            **self.options,
        }
        app_settings.set_profile(settings, self.vault, profile)
        app_settings.save_settings(settings)
        return app_settings.build_config(settings)

    def write(self, rel, body, shared=True):
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((SHARED if shared else "") + body, encoding="utf-8", newline="\n")

    def read(self, rel):
        return (self.vault / rel).read_text(encoding="utf-8").removeprefix(SHARED)

    def upload(self):
        cfg = self.cfg()
        plan = core.prepare_upload(cfg)
        core.finish_upload(cfg, plan)
        return plan

    def pull(self, overwrite=False):
        cfg = self.cfg()
        plan = core.prepare_pull(cfg)
        core.apply_pull(cfg, plan, overwrite)
        return plan


@pytest.fixture
def remote(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "get_token", lambda url: "")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    path = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(path))
    return path


@pytest.fixture
def pcs(tmp_path, remote, monkeypatch):
    url = remote.as_uri()
    return tuple(Device(tmp_path, n, url, monkeypatch) for n in ("a", "b"))


def files(remote, branch="main"):
    out = git(remote, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", branch)
    return set(out.splitlines()) - {core.MANIFEST_NAME}


def push_raw(tmp_path, remote, contents):
    work = tmp_path / "raw"
    git(tmp_path, "clone", str(remote), str(work))
    for rel, text in contents.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    git(work, "add", "-A")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "raw")
    git(work, "push", "origin", "HEAD:main")


# ---------- 올리기 / 불러오기 ----------


def test_empty_repo_roundtrip_without_git_identity(pcs, remote):
    a, b = pcs
    a.write("폴더/노트.md", "본문 ![[그림.png]]")
    a.write("비공개.md", "secret", shared=False)
    a.write(".trash/지운노트.md", "deleted")
    (a.vault / "img").mkdir()
    (a.vault / "img" / "그림.png").write_bytes(b"png\r\n\x00")
    a.upload()
    assert files(remote) == {"폴더/노트.md", "img/그림.png"}
    b.pull()
    assert b.read("폴더/노트.md").startswith("본문")
    assert (b.vault / "img" / "그림.png").read_bytes() == b"png\r\n\x00"
    assert not a.upload().has_work


def test_delete_and_unshare_propagate(pcs, remote):
    a, _ = pcs
    for name in ("x", "y", "z"):
        a.write(f"d/{name}.md", name)
    a.upload()
    (a.vault / "d/x.md").unlink()
    a.write("d/y.md", "y", shared=False)
    a.upload()
    assert files(remote) == {"d/z.md"}


@pytest.mark.parametrize("sep", ["/", "\\"])
def test_manifest_from_other_os_does_not_delete_notes(tmp_path, pcs, remote, sep):
    a, _ = pcs
    push_raw(
        tmp_path,
        remote,
        {
            "sub/n.md": SHARED + "hi",
            core.MANIFEST_NAME: json.dumps({f"sub{sep}n.md": f"sub{sep}n.md"}),
        },
    )
    a.pull()
    assert a.read("sub/n.md") == "hi"
    a.upload()
    assert files(remote) == {"sub/n.md"}
    a.write("sub/n.md", "edited")
    assert a.upload().deletes == []
    assert files(remote) == {"sub/n.md"}


def test_upload_never_deletes_notes_this_pc_has_not_seen(pcs, remote):
    a, b = pcs
    a.write("a.md", "a")
    a.upload()
    b.write("b.md", "b")
    plan = b.upload()
    assert list(plan.unknown) == ["a.md"]
    assert files(remote) == {"a.md", "b.md"}


def test_upload_refused_when_other_device_is_ahead(pcs):
    a, b = pcs
    a.write("n.md", "1")
    a.upload()
    b.pull()
    a.write("n.md", "2")
    a.upload()
    b.write("m.md", "m")
    with pytest.raises(SystemExit, match="불러오기"):
        b.upload()
    b.pull()
    assert b.read("n.md") == "2"
    b.upload()


def test_local_edit_and_delete_survive_pull(pcs, remote):
    a, b = pcs
    a.write("n.md", "1")
    a.write("gone.md", "x")
    a.upload()
    b.pull()
    b.write("n.md", "mine")
    (b.vault / "gone.md").unlink()
    assert b.pull().conflicts == []
    assert b.read("n.md") == "mine"
    assert not (b.vault / "gone.md").exists()
    b.upload()
    assert files(remote) == {"n.md"}


@pytest.mark.parametrize("overwrite", [True, False])
def test_conflict(pcs, overwrite):
    a, b = pcs
    a.write("n.md", "1")
    a.upload()
    b.pull()
    a.write("n.md", "from a")
    a.upload()
    b.write("n.md", "from b")
    plan = b.pull(overwrite)
    assert [c[0] for c in plan.conflicts] == ["n.md"]
    backups = list((b.home / "backups").rglob("n.md"))
    if overwrite:
        assert b.read("n.md") == "from a"
        assert "from b" in backups[0].read_text(encoding="utf-8")
    else:
        assert b.read("n.md") == "from b"
        assert backups == []
        b.upload()
        a.pull()
        assert a.read("n.md") == "from b"


def test_note_edited_while_dialog_open_is_not_overwritten(pcs):
    a, b = pcs
    a.write("n.md", "1")
    a.upload()
    b.pull()
    a.write("n.md", "2")
    a.upload()
    cfg = b.cfg()
    plan = core.prepare_pull(cfg)
    b.write("n.md", "typing...")
    core.apply_pull(cfg, plan, True)
    assert b.read("n.md") == "typing..."
    assert [c[0] for c in b.pull().conflicts] == ["n.md"]


def test_failed_push_is_retried_and_never_loses_edits(pcs, remote, monkeypatch):
    a, b = pcs
    a.write("n.md", "1")
    a.upload()
    b.pull()
    b.write("n.md", "b edit")
    real = core.run_git

    def broken(repo, args, token=None):
        if args[0] == "push":
            sys.exit("offline")
        return real(repo, args, token)

    monkeypatch.setattr(core, "run_git", broken)
    with pytest.raises(SystemExit, match="offline"):
        b.upload()
    monkeypatch.setattr(core, "run_git", real)

    # 그사이 다른 기기가 올려 이력이 갈라져도 b의 수정은 남아야 한다
    a.write("other.md", "o")
    a.upload()
    with pytest.raises(SystemExit, match="불러오기"):
        b.upload()
    b.pull()
    assert b.read("n.md") == "b edit"
    b.upload()
    assert git(remote, "show", "main:n.md").endswith("b edit")

    # 이력이 갈라지지 않았으면 다시 올리기만 해도 push된다
    b.write("n.md", "again")
    monkeypatch.setattr(core, "run_git", broken)
    with pytest.raises(SystemExit):
        b.upload()
    monkeypatch.setattr(core, "run_git", real)
    assert not b.upload().has_work
    assert git(remote, "show", "main:n.md").endswith("again")


def test_interrupted_upload_leftovers_are_cleaned(pcs, remote):
    a, _ = pcs
    a.write("n.md", "1")
    a.upload()
    repo = a.cfg()["repo_path"]
    (repo / "junk.md").write_text("junk", encoding="utf-8")
    (repo / "n.md").write_text("broken", encoding="utf-8")
    a.write("m.md", "m")
    a.upload()
    assert files(remote) == {"n.md", "m.md"}


def test_new_branch_contains_only_this_vault(pcs, remote):
    a, b = pcs
    a.write("work.md", "w")
    a.upload()
    b.branch = "personal/한글"
    with pytest.raises(SystemExit, match="브랜치가 없습니다"):
        b.pull()
    b.write("mine.md", "m")
    b.upload()
    assert files(remote, "personal/한글") == {"mine.md"}
    assert files(remote) == {"work.md"}


def test_new_branch_without_shared_notes_is_refused(pcs, remote):
    a, b = pcs
    a.write("work.md", "w")
    a.upload()
    b.branch = "new"
    b.write("private.md", "p", shared=False)
    with pytest.raises(SystemExit, match="공유 표시된 노트가 없습니다"):
        b.upload()
    assert git(remote, "branch", "--format=%(refname:short)") == "main"
    b.write("n.md", "n")
    assert b.upload().new_branch
    assert files(remote, "new") == {"n.md"}


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_github_accounts_from_either_stream(monkeypatch, stream):
    out = {"stdout": "", "stderr": "", stream: "me-1\nwarning: some text\n"}
    monkeypatch.setattr(
        core, "_run_git_raw",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, **out),
    )
    assert core.github_accounts() == ["me-1"]


def test_case_only_rename_keeps_note(pcs, remote):
    a, _ = pcs
    a.write("Note.md", "x")
    a.upload()
    (a.vault / "Note.md").rename(a.vault / "note.md")
    a.upload()
    assert {f.lower() for f in files(remote)} == {"note.md"}
    assert not a.upload().deletes


def test_changing_subdir_moves_files_and_flatten(pcs, remote):
    a, b = pcs
    a.write("d/n.md", "x")
    a.upload()
    a.options = {"target_subdir": "notes"}
    a.upload()
    assert files(remote) == {"notes/d/n.md"}
    a.options = {"flatten": True}
    a.upload()
    assert files(remote) == {"n.md"}
    b.options = {"flatten": True}
    b.pull()
    assert b.read("d/n.md") == "x"


def test_malicious_repo_paths_cannot_escape_vault(tmp_path, pcs, remote):
    a, _ = pcs
    evil = ["../evil.md", "..\\evil2.md", "C:/evil.md", "/evil.md", ".obsidian/x.md"]
    push_raw(
        tmp_path,
        remote,
        {"p.md": SHARED + "p", core.MANIFEST_NAME: json.dumps({e: "p.md" for e in evil})},
    )
    a.pull()
    assert [p.name for p in a.vault.rglob("*") if p.is_file()] == ["p.md"]
    assert not list(a.vault.parent.glob("evil*"))


def test_repo_readme_is_not_pulled(tmp_path, pcs, remote):
    a, _ = pcs
    push_raw(tmp_path, remote, {"README.md": "# repo", "n.md": SHARED + "n"})
    a.pull()
    assert [p.name for p in a.vault.iterdir()] == ["n.md"]


def test_cli_with_saved_settings_and_legacy_yaml(tmp_path, pcs, remote):
    a, _ = pcs
    a.write("n.md", "1")
    a.cfg()
    script = str(Path(core.__file__))
    env = dict(os.environ, OBSIDIAN_SHARE_HOME=str(a.home))

    def cli(*args):
        r = subprocess.run(
            [sys.executable, script, *args], cwd=tmp_path, env=env,
            capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout

    assert "변경 예정 파일 수: 1" in cli("--dry-run")
    cli("-y")
    assert files(remote) == {"n.md"}

    a.write("n.md", "2")
    config = tmp_path / "old.yaml"
    config.write_text(
        f"vault_path: '{a.vault.as_posix()}'\n"
        f"repo_path: '{(tmp_path / 'legacy').as_posix()}'\n"
        f"repo_url: '{a.url}'\n",
        encoding="utf-8",
    )
    cli("-c", str(config), "-y")
    assert git(remote, "show", "main:n.md").endswith("2")


# ---------- 설정 / 인증 ----------


@pytest.mark.parametrize(
    "text",
    [
        "me/notes",
        "github.com/me/notes",
        "https://github.com/me/notes",
        "https://github.com/me/notes.git",
        " https://github.com/me/notes/tree/main/x ",
    ],
)
def test_repo_url_forms(text):
    assert app_settings.normalize_repo_url(text) == "https://github.com/me/notes.git"


@pytest.mark.parametrize(
    "text", ["https://tok@github.com/me/n", "http://github.com/me/n", "--upload-pack=x", "abc"]
)
def test_bad_repo_url(text):
    with pytest.raises(SystemExit):
        app_settings.normalize_repo_url(text)


def test_token_is_passed_by_env_only(tmp_path):
    env = core._git_env("s3cret")
    assert "s3cret" not in "".join(env.values())
    out = core._run_git_raw(tmp_path, ["config", "--get-all", "http.extraheader"], "s3cret")
    assert out.stdout.startswith("AUTHORIZATION: basic")
    helpers = core._run_git_raw(
        tmp_path, ["config", "--get-all", "credential.helper"], "s3cret"
    ).stdout
    assert helpers.endswith("\n") and helpers.splitlines()[-1] == ""


def test_import_legacy_moves_token_out_of_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSIDIAN_SHARE_HOME", str(tmp_path / "app"))
    tokens = {}
    monkeypatch.setattr(app_settings, "set_token", tokens.__setitem__)
    (tmp_path / "vault").mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"vault_path: '{(tmp_path / 'vault').as_posix()}'\nrepo_path: /none\n"
        "repo_url: https://github.com/me/notes\ngithub_token: s3cret\n"
        "branch: work\ntarget_subdir: notes\n",
        encoding="utf-8",
    )
    settings = app_settings.load_settings()
    assert app_settings.import_legacy(settings, core.load_config(config))
    assert tokens == {"https://github.com/me/notes.git": "s3cret"}
    assert "s3cret" not in app_settings.settings_path().read_text(encoding="utf-8")
    profile = app_settings.get_profile(app_settings.load_settings(), tmp_path / "vault")
    assert (profile["branch"], profile["target_subdir"]) == ("work", "notes")


@pytest.mark.skipif(sys.platform not in ("win32", "darwin"), reason="OS 보관소 필요")
def test_real_os_keyring_roundtrip():
    url = f"https://example.invalid/pytest-{os.getpid()}.git"
    try:
        app_settings.set_token(url, "dummy-value")
        assert app_settings.get_token(url) == "dummy-value"
    finally:
        app_settings.set_token(url, "")
    assert app_settings.get_token(url) == ""
