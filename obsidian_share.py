#!/usr/bin/env python3
"""Sync Obsidian notes flagged with `share: true` in frontmatter to a GitHub repo.

동기화 판단 기준
----------------
이 PC가 마지막으로 동기화한 파일 해시(base)를 레포의 .git 안에 기록해 두고
vault / 레포 / base 세 가지를 비교한다. 그래서 "나만 고침", "상대만 고침",
"둘 다 고침(충돌)", "내가 지움", "아직 받은 적 없음"을 구분할 수 있다.
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath

import yaml

import app_settings

MANIFEST_NAME = ".obsidian_share_manifest.json"
STATE_NAME = "obsidian_share_state.json"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp"}
WIKI_EMBED_RE = re.compile(r"!\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")

GIT_MISSING_MESSAGE = (
    "git 실행 파일을 찾을 수 없습니다. Git을 설치한 뒤 프로그램을 다시 실행하세요 "
    "(Windows: https://git-scm.com/download/win)."
)

# False면 로그인 창을 띄우지 않는다 (프로그램 시작 시 자동 새로고침 등).
_interactive = True


def set_interactive(value: bool) -> None:
    global _interactive
    _interactive = value


# ---------- 설정 (기존 YAML 방식) ----------


def load_config(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"설정 파일을 찾을 수 없습니다: {path}")
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        sys.exit(f"설정 파일을 읽을 수 없습니다: {path}\n{e}")
    if not isinstance(cfg, dict):
        sys.exit(f"설정 파일 형식이 올바르지 않습니다: {path}")
    for key in ("vault_path", "repo_path"):
        if not cfg.get(key):
            sys.exit(f"설정 파일에 '{key}' 값이 필요합니다.")
    for key, default in app_settings.PROFILE_DEFAULTS.items():
        if cfg.get(key) is None:
            cfg[key] = default
    cfg["github_token"] = cfg.get("github_token") or ""
    cfg.setdefault("auto_push", True)
    cfg["managed"] = False
    cfg["vault_path"] = Path(cfg["vault_path"]).expanduser().resolve()
    cfg["repo_path"] = Path(cfg["repo_path"]).expanduser().resolve()
    return cfg


# ---------- 노트 분석 ----------


def parse_frontmatter(text: str) -> dict:
    text = text.removeprefix("\ufeff")
    if not text.startswith("---"):
        return {}
    lines = text.splitlines()
    if lines[0].strip() != "---":
        return {}
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            block = "\n".join(lines[1:i])
            try:
                data = yaml.safe_load(block)
            except yaml.YAMLError:
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def is_shared(frontmatter: dict, share_key: str) -> bool:
    value = frontmatter.get(share_key)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


def normalize_rel(rel) -> str:
    """OS와 무관하게 같은 파일이 같은 키를 갖도록 '/' 구분자 + NFC로 통일."""
    return unicodedata.normalize("NFC", str(rel).replace("\\", "/"))


def is_safe_rel(rel: str) -> bool:
    """레포에서 온 경로가 vault/레포 밖이나 숨김 폴더를 가리키지 않는지 확인."""
    if not rel or PureWindowsPath(rel).drive or rel.startswith("/"):
        return False
    parts = PurePosixPath(rel).parts
    return bool(parts) and not any(p.startswith(".") or ":" in p for p in parts)


def index_vault(vault_path: Path) -> dict:
    """{정규화된 상대경로: 실제 Path}. .obsidian / .trash 같은 숨김 폴더는 제외."""
    index = {}
    for root, dirs, files in os.walk(vault_path):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            path = Path(root) / name
            index[normalize_rel(path.relative_to(vault_path))] = path
    return index


def resolve_embedded_images(text: str, index: dict, note_key: str) -> list:
    """본문의 ![[이미지]] / ![alt](경로) 참조를 찾아 vault 기준 키 목록으로 해석."""
    from urllib.parse import unquote

    refs = [m.group(1).strip() for m in WIKI_EMBED_RE.finditer(text)]
    for m in MD_IMAGE_RE.finditer(text):
        path = m.group(1).strip()
        if not path.startswith(("http://", "https://")):
            refs.append(unquote(path))

    by_name = {}
    for key in index:
        by_name.setdefault(PurePosixPath(key).name, key)

    resolved = []
    for ref in refs:
        ref = normalize_rel(ref.split("#", 1)[0].strip())
        if PurePosixPath(ref).suffix.lower() not in IMAGE_EXTS:
            continue
        note_relative = os.path.normpath(
            str(PurePosixPath(note_key).parent / ref)
        ).replace("\\", "/")
        vault_relative = os.path.normpath(ref).replace("\\", "/")
        for candidate in (
            note_relative,
            vault_relative,
            by_name.get(PurePosixPath(ref).name),
        ):
            if candidate in index:
                if candidate not in resolved:
                    resolved.append(candidate)
                break
    return resolved


def scan_vault(cfg: dict) -> tuple:
    """공유할 노트와 이미지를 찾아 ({vault 키: 레포 상대경로}, {vault 키: 실제 Path}) 반환."""
    vault_path = cfg["vault_path"]
    if not vault_path.is_dir():
        sys.exit(f"Vault 폴더를 찾을 수 없습니다: {vault_path}")
    subdir = PurePosixPath(normalize_rel(cfg["target_subdir"] or "."))
    index = index_vault(vault_path)

    selected, sources, flat_names = {}, {}, {}

    def add(key: str):
        if key in selected:
            return
        if cfg["flatten"]:
            name = PurePosixPath(key).name
            if name in flat_names:
                sys.exit(
                    f"'폴더 구조 없이 저장'을 켰는데 파일명이 중복됩니다: '{name}' "
                    f"({flat_names[name]} / {key}). 옵션을 끄거나 파일명을 바꿔주세요."
                )
            flat_names[name] = key
            selected[key] = str(subdir / name)
        else:
            selected[key] = str(subdir / key)
        sources[key] = index[key]

    notes = []
    for key, path in index.items():
        if path.suffix.lower() != ".md":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if is_shared(parse_frontmatter(text), cfg["share_key"]):
            add(key)
            notes.append((key, text))
    for key, text in notes:
        for image_key in resolve_embedded_images(text, index, key):
            add(image_key)
    return selected, sources


def file_hash(path: Path) -> str:
    data = path.read_bytes()
    if path.suffix.lower() == ".md":
        # git의 줄바꿈 변환(autocrlf) 때문에 다른 파일로 오인하지 않도록 통일
        data = data.replace(b"\r\n", b"\n")
    return hashlib.md5(data).hexdigest()


# ---------- 매니페스트 / 동기화 기록 ----------


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        sys.exit(f"파일을 읽을 수 없습니다: {path}\n{e}")
    return data if isinstance(data, dict) else {}


def read_manifest(repo_path: Path) -> dict:
    """1.2.0 이하가 Windows에서 기록한 '\\' 경로도 '/'로 통일해서 읽는다."""
    raw = _read_json(repo_path / MANIFEST_NAME)
    manifest = {normalize_rel(k): normalize_rel(v) for k, v in raw.items()}
    return {k: v for k, v in manifest.items() if is_safe_rel(k) and is_safe_rel(v)}


def write_manifest(repo_path: Path, manifest: dict) -> None:
    (repo_path / MANIFEST_NAME).write_text(
        json.dumps(dict(sorted(manifest.items())), ensure_ascii=False, indent=2),
        encoding="utf-8",
        newline="\n",
    )


def _state_key(cfg: dict) -> str:
    return f"{cfg['vault_path']}|{current_branch(cfg['repo_path'])}"


def read_state(cfg: dict) -> dict:
    states = _read_json(cfg["repo_path"] / ".git" / STATE_NAME)
    return dict(states.get(_state_key(cfg), {}))


def write_state(cfg: dict, state: dict) -> None:
    path = cfg["repo_path"] / ".git" / STATE_NAME
    states = _read_json(path)
    states[_state_key(cfg)] = state
    app_settings.write_json(path, states)


# ---------- 올리기 (vault -> 레포) ----------


@dataclass
class UploadPlan:
    selected: dict
    sources: dict
    copies: list = field(default_factory=list)  # [(key, repo_rel)]
    deletes: list = field(default_factory=list)  # [repo_rel]
    conflicts: list = field(default_factory=list)  # copies 중 레포 쪽 수정을 덮어쓰는 키
    newer: list = field(default_factory=list)  # 레포가 더 최신이라 올리지 않는 키
    unknown: dict = field(default_factory=dict)  # 이 PC가 받은 적 없는 레포 노트
    manifest_changed: bool = False
    new_branch: bool = False  # 아직 GitHub에 없는 브랜치

    @property
    def changed(self) -> int:
        return len(self.copies) + len(self.deletes)

    @property
    def has_work(self) -> bool:
        return bool(self.changed or self.manifest_changed)


def plan_upload(cfg: dict) -> UploadPlan:
    repo_path = cfg["repo_path"]
    base = read_state(cfg)
    manifest = read_manifest(repo_path)
    selected, sources = scan_vault(cfg)
    plan = UploadPlan(selected, sources)
    branch = current_branch(repo_path)
    plan.new_branch = not has_ref(repo_path, f"refs/remotes/origin/{branch}")
    if plan.new_branch and not selected:
        sys.exit(
            "이 vault에 공유 표시된 노트가 없습니다.\n"
            "'공유 노트 선택'에서 고르거나, 노트 맨 위 속성에 "
            f"'{cfg['share_key']}: true'를 추가해 주세요."
        )
    live = set(selected.values())

    for key, repo_rel in manifest.items():
        if repo_rel in live or not (repo_path / repo_rel).exists():
            continue
        if key in selected or key in base:
            plan.deletes.append(repo_rel)
            if plan.new_branch:
                print(f"[제외] {repo_rel} (이 vault에 없어 새 브랜치에 넣지 않음)")
            else:
                print(f"[삭제] {repo_rel}")
        else:
            plan.unknown[key] = repo_rel
            print(f"[유지] {repo_rel} (이 PC로 불러온 적이 없는 노트라 지우지 않음)")

    # Windows/macOS에서는 Note.md를 지우면 note.md도 사라지므로 다시 복사해야 한다.
    deleting = {rel.casefold() for rel in plan.deletes}
    for key, repo_rel in selected.items():
        dst = repo_path / repo_rel
        if not dst.exists() or repo_rel.casefold() in deleting:
            plan.copies.append((key, repo_rel))
            print(f"[추가] {repo_rel}")
            continue
        vault_hash, repo_hash = file_hash(sources[key]), file_hash(dst)
        if vault_hash == repo_hash:
            continue
        known = base.get(key)
        if known == vault_hash:
            plan.newer.append(key)
            print(f"[건너뜀] {key} (레포 쪽이 더 최신입니다. 불러오기를 해주세요)")
            continue
        plan.copies.append((key, repo_rel))
        if known == repo_hash:
            print(f"[수정] {repo_rel}")
        else:
            plan.conflicts.append(key)
            print(f"[충돌] {repo_rel} (레포에 있는 다른 내용을 덮어씁니다)")

    plan.manifest_changed = _read_json(repo_path / MANIFEST_NAME) != {
        **plan.unknown,
        **selected,
    }
    return plan


def apply_upload(cfg: dict, plan: UploadPlan) -> None:
    """계획을 레포 작업 폴더에 반영. 대소문자만 바뀐 파일이 지워지지 않게 삭제를 먼저 한다."""
    repo_path = cfg["repo_path"]
    for repo_rel in plan.deletes:
        (repo_path / repo_rel).unlink(missing_ok=True)
    for key, repo_rel in plan.copies:
        dst = repo_path / repo_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(plan.sources[key], dst)
    if plan.manifest_changed:
        write_manifest(repo_path, {**plan.unknown, **plan.selected})


def record_upload(cfg: dict, plan: UploadPlan) -> None:
    """push까지 끝난 뒤에만 호출. 실패한 업로드를 '동기화됨'으로 기록하지 않기 위함."""
    old = read_state(cfg)
    state = {}
    for key, repo_rel in plan.selected.items():
        if key in plan.newer:
            state[key] = old[key]
        else:
            state[key] = file_hash(cfg["repo_path"] / repo_rel)
    write_state(cfg, state)


# ---------- 불러오기 (레포 -> vault) ----------


@dataclass
class PullPlan:
    copies: list = field(default_factory=list)  # [(key, repo_rel, 계획 시점의 vault 해시)]
    conflicts: list = field(default_factory=list)  # 같은 형식. 양쪽이 모두 수정됨
    state: dict = field(default_factory=dict)


def scan_repo_notes(cfg: dict) -> dict:
    """매니페스트에 없어도 레포에 실제로 있는 공유 노트/이미지를 찾는다.

    flatten이면 레포의 파일명만으로 원래 vault 폴더를 알 수 없어서 사용하지 않는다.
    """
    if cfg["flatten"]:
        return {}
    repo_path = cfg["repo_path"]
    root = repo_path / (cfg["target_subdir"] or ".")
    if not root.is_dir():
        if cfg["target_subdir"]:
            print(
                f"[경고] 레포에 '{cfg['target_subdir']}' 폴더가 없습니다. 같은 "
                "레포/브랜치를 쓰는 다른 기기와 '레포 안 저장 폴더' 값이 같은지 확인하세요."
            )
        return {}
    found = {}
    for key, path in index_vault(root).items():
        ext = path.suffix.lower()
        if ext == ".md":
            text = path.read_text(encoding="utf-8", errors="ignore")
            if not is_shared(parse_frontmatter(text), cfg["share_key"]):
                continue  # 레포 자체의 README.md 등
        elif ext not in IMAGE_EXTS:
            continue
        found[key] = normalize_rel(path.relative_to(repo_path))
    return found


def plan_pull(cfg: dict) -> PullPlan:
    repo_path, vault_path = cfg["repo_path"], cfg["vault_path"]
    if not vault_path.is_dir():
        sys.exit(f"Vault 폴더를 찾을 수 없습니다: {vault_path}")
    base = read_state(cfg)
    index = index_vault(vault_path)
    mapping = {**read_manifest(repo_path), **scan_repo_notes(cfg)}
    plan = PullPlan()

    for key, repo_rel in mapping.items():
        src = repo_path / repo_rel
        if src.is_symlink() or not src.is_file():
            continue
        repo_hash = file_hash(src)
        plan.state[key] = repo_hash
        known = base.get(key)
        dst = index.get(key, vault_path / key)
        if not dst.exists():
            if known == repo_hash:
                print(f"[유지] {key} (vault에서 지운 노트라 되살리지 않음)")
            else:
                plan.copies.append((key, repo_rel, None))
                print(f"[가져오기] {key}")
            continue
        vault_hash = file_hash(dst)
        if vault_hash == repo_hash:
            continue
        if known == repo_hash:
            print(f"[유지] {key} (vault에서 수정한 내용이 아직 올라가지 않음)")
        elif known == vault_hash:
            plan.copies.append((key, repo_rel, vault_hash))
            print(f"[갱신] {key}")
        else:
            plan.conflicts.append((key, repo_rel, vault_hash))
            print(f"[충돌] {key} (vault와 레포의 내용이 서로 다름)")

    for key in base:
        if key not in plan.state and key in index:
            print(
                f"[알림] {key}: 레포에서 삭제됐지만 vault에는 남겨둡니다. "
                "다시 올리지 않으려면 노트의 공유 표시를 끄세요."
            )
    return plan


def apply_pull(cfg: dict, plan: PullPlan, overwrite_conflicts: bool) -> int:
    """덮어쓰는 vault 파일은 항상 백업한다. 반환값은 vault에 쓴 파일 수."""
    vault_path = cfg["vault_path"]
    index = index_vault(vault_path)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_root = app_settings.app_dir() / "backups" / f"{vault_path.name}-{stamp}"
    old = read_state(cfg)
    state = dict(plan.state)
    written = backed_up = 0

    for key, repo_rel, planned_hash in plan.copies + (
        plan.conflicts if overwrite_conflicts else []
    ):
        dst = index.get(key, vault_path / key)
        current = file_hash(dst) if dst.exists() else None
        if current != planned_hash:
            print(f"[건너뜀] {key} (작업 중에 노트가 바뀌었습니다. 다시 불러와 주세요)")
            state.pop(key)
            if key in old:
                state[key] = old[key]
            continue
        if current is not None:
            backup = backup_root / key
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, backup)
            backed_up += 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cfg["repo_path"] / repo_rel, dst)
        written += 1

    write_state(cfg, state)
    if backed_up:
        print(f"덮어쓰기 전 노트 {backed_up}개를 백업했습니다: {backup_root}")
    if plan.conflicts and not overwrite_conflicts:
        print(f"충돌한 노트 {len(plan.conflicts)}개는 vault 내용을 유지했습니다.")
    print(f"{written}개 파일을 vault로 가져왔습니다." if written else "가져온 파일이 없습니다.")
    return written


# ---------- git ----------


def _git_env(token: str = None) -> dict:
    """토큰은 명령줄이나 디스크에 남지 않도록 환경 변수로만 git에 전달한다."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if not _interactive:
        env["GCM_INTERACTIVE"] = "never"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
        for key, value in (
            ("http.extraheader", f"AUTHORIZATION: basic {basic}"),
            ("credential.helper", ""),
        ):
            env[f"GIT_CONFIG_KEY_{count}"] = key
            env[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1
        env["GIT_CONFIG_COUNT"] = str(count)
    return env


def _run_git_raw(
    cwd, args: list, token: str = None, timeout: int = None
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=_git_env(token),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        if cwd and not Path(cwd).exists():
            sys.exit(f"폴더를 찾을 수 없습니다: {cwd}")
        sys.exit(GIT_MISSING_MESSAGE)
    except subprocess.TimeoutExpired:
        sys.exit("시간이 초과되었습니다. 다시 시도해 주세요.")


def _git_error(action: str, stderr: str) -> str:
    message = f"{action} 실패:\n{stderr.strip()}"
    lowered = stderr.lower()
    if any(
        s in lowered
        for s in (
            "authentication failed",
            "could not read username",
            "repository not found",
            "error: 403",
            "error: 401",
            "cannot prompt",
            "interactivity has been disabled",
        )
    ):
        message += (
            "\n→ 레포 주소가 맞는지, GitHub에 로그인했거나 이 레포 권한이 있는 "
            "토큰을 저장했는지 확인하세요."
        )
    return message


def run_git(repo_path, args: list, token: str = None) -> str:
    result = _run_git_raw(repo_path, args, token)
    if result.returncode != 0:
        sys.exit(_git_error(f"git {args[0]}", result.stderr))
    return result.stdout.strip()


def _git_ok(repo_path: Path, args: list) -> bool:
    return _run_git_raw(repo_path, args).returncode == 0


def github_login() -> None:
    """Git Credential Manager로 브라우저 로그인. 자격 증명은 OS 보관소에 저장된다."""
    if not _git_ok(None, ["credential-manager", "--version"]):
        sys.exit(
            "브라우저 로그인에 필요한 Git Credential Manager가 없습니다. "
            "'토큰 입력'을 사용하거나 https://aka.ms/gcm/latest 에서 설치하세요."
        )
    result = _run_git_raw(
        None, ["credential-manager", "github", "login", "--browser"], timeout=300
    )
    if result.returncode != 0:
        sys.exit(_git_error("GitHub 로그인", result.stderr or result.stdout))
    print("GitHub 로그인 완료.")


def github_accounts() -> list:
    """브라우저 로그인으로 저장된 GitHub 계정 이름 목록."""
    if shutil.which("git") is None:
        return []
    result = _run_git_raw(None, ["credential-manager", "github", "list"], timeout=20)
    if result.returncode != 0:
        return []
    # GCM은 출력이 터미널이 아니면 계정 이름을 stderr에 쓴다.
    lines = (result.stdout + "\n" + result.stderr).splitlines()
    return [s for s in map(str.strip, lines) if re.fullmatch(r"[A-Za-z0-9][\w-]*", s)]


def clone_repo(repo_url: str, repo_path: Path, token: str = None) -> None:
    """임시 폴더에 clone한 뒤 옮겨서, 중간에 끊겨도 불완전한 레포가 남지 않게 한다."""
    if repo_path.exists() and any(repo_path.iterdir()):
        sys.exit(f"레포 폴더가 비어 있지 않아 clone할 수 없습니다: {repo_path}")
    repo_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".clone-", dir=repo_path.parent))
    print("레포를 처음 내려받는 중입니다...")
    result = _run_git_raw(
        None,
        [
            "clone",
            "-c", "core.autocrlf=false",
            "-c", "core.longpaths=true",
            "-c", "core.quotepath=false",
            "--", repo_url, str(tmp),
        ],
        token,
    )
    if result.returncode != 0:
        try:
            tmp.rmdir()
        except OSError:
            pass
        sys.exit(_git_error("레포 내려받기", result.stderr))
    if repo_path.exists():
        repo_path.rmdir()
    for attempt in range(10):
        try:
            tmp.rename(repo_path)
            break
        except PermissionError:  # 백신 등이 잠시 파일을 잡고 있는 경우
            if attempt == 9:
                raise
            time.sleep(0.3)
    print("레포 준비 완료.")


def ensure_repo(cfg: dict) -> None:
    repo_path = cfg["repo_path"]
    if (repo_path / ".git").exists():
        return
    if not cfg.get("repo_url"):
        sys.exit("GitHub 레포 주소가 필요합니다.")
    clone_repo(cfg["repo_url"], repo_path, cfg.get("github_token"))


def current_branch(repo_path: Path) -> str:
    return run_git(repo_path, ["symbolic-ref", "--short", "HEAD"])


def has_commits(repo_path: Path) -> bool:
    return _git_ok(repo_path, ["rev-parse", "--verify", "--quiet", "HEAD"])


def has_ref(repo_path: Path, ref: str) -> bool:
    return _git_ok(repo_path, ["show-ref", "--verify", "--quiet", ref])


def list_branches(repo_path: Path, fetch: bool = True, token: str = None) -> list:
    """로컬 + 원격(origin) 브랜치 이름 목록."""
    if fetch:
        run_git(repo_path, ["fetch", "origin", "--prune"], token)
    refs = run_git(
        repo_path,
        ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes/origin"],
    ).splitlines()
    names = {
        r.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/") for r in refs
    }
    return sorted(names - {"HEAD"})


def _discard_leftovers(repo_path: Path) -> None:
    """앱이 관리하는 레포에서 중단된 작업의 흔적을 지운다. 원본 노트는 vault에 있다."""
    if has_commits(repo_path):
        run_git(repo_path, ["reset", "--hard", "--quiet"])
    else:
        run_git(repo_path, ["read-tree", "--empty"])
    run_git(repo_path, ["clean", "-fdq"])


def _adopt_manifest(cfg: dict) -> None:
    """새 브랜치는 이 vault 전용이므로, 갈라져 나온 브랜치의 노트를 정리 대상으로 삼는다."""
    repo_path = cfg["repo_path"]
    write_state(
        cfg,
        {
            key: file_hash(repo_path / rel)
            for key, rel in read_manifest(repo_path).items()
            if (repo_path / rel).is_file()
        },
    )


def ensure_branch(cfg: dict, branch: str, create: bool) -> None:
    """branch로 전환. 원격에 없으면 create=True일 때만 새로 만든다."""
    repo_path = cfg["repo_path"]
    if not _git_ok(repo_path, ["check-ref-format", "--branch", branch]):
        sys.exit(f"사용할 수 없는 브랜치 이름입니다: {branch}")
    if cfg["managed"]:
        _discard_leftovers(repo_path)
    run_git(repo_path, ["fetch", "origin", "--prune"], cfg.get("github_token"))

    local = has_ref(repo_path, f"refs/heads/{branch}")
    remote = has_ref(repo_path, f"refs/remotes/origin/{branch}")
    if not remote and not create:
        sys.exit(f"레포에 '{branch}' 브랜치가 없습니다. 먼저 올리기를 해주세요.")
    if current_branch(repo_path) == branch:
        return

    if run_git(repo_path, ["status", "--porcelain"]):
        sys.exit(
            f"'{repo_path}'에 커밋되지 않은 변경 사항이 있어 '{branch}' 브랜치로 "
            "전환할 수 없습니다. 먼저 정리하거나 커밋해주세요."
        )
    if local:
        run_git(repo_path, ["checkout", branch, "--"])
    elif remote:
        run_git(repo_path, ["checkout", "-b", branch, f"origin/{branch}"])
    else:
        start = []
        if cfg["managed"] and has_ref(repo_path, "refs/remotes/origin/HEAD"):
            start = ["--no-track", "origin/HEAD"]
        run_git(repo_path, ["checkout", "-b", branch, *start])
        _adopt_manifest(cfg)
        print(f"'{branch}' 브랜치를 새로 만듭니다.")


def _count(repo_path: Path, *revs: str) -> int:
    return int(run_git(repo_path, ["rev-list", "--count", *revs]))


def commits_behind(repo_path: Path, branch: str) -> int:
    if not has_ref(repo_path, f"refs/remotes/origin/{branch}"):
        return 0
    if not has_commits(repo_path):
        return _count(repo_path, f"origin/{branch}")
    return _count(repo_path, f"HEAD..origin/{branch}")


def has_unpushed(repo_path: Path) -> bool:
    return has_commits(repo_path) and _count(repo_path, "HEAD", "--not", "--remotes") > 0


def commit(cfg: dict, changed: int) -> None:
    repo_path = cfg["repo_path"]
    run_git(repo_path, ["add", "-A"])
    if not run_git(repo_path, ["status", "--porcelain"]):
        return
    identity = []
    for key, fallback in (
        ("user.name", "Obsidian Share"),
        ("user.email", "obsidian-share@localhost"),
    ):
        if not _git_ok(repo_path, ["config", key]):
            identity += ["-c", f"{key}={fallback}"]
    message = cfg["commit_message"].replace("{count}", str(changed))
    result = _run_git_raw(repo_path, [*identity, "commit", "-m", message])
    if result.returncode != 0:
        sys.exit(_git_error("git commit", result.stderr or result.stdout))
    print(f"커밋 완료: {message}")


# ---------- 전체 흐름 (GUI / CLI 공용) ----------


def _target_branch(cfg: dict) -> str:
    return cfg.get("branch") or current_branch(cfg["repo_path"])


def prepare_upload(cfg: dict) -> UploadPlan:
    ensure_repo(cfg)
    branch = _target_branch(cfg)
    ensure_branch(cfg, branch, create=True)
    if commits_behind(cfg["repo_path"], branch):
        sys.exit(
            "다른 기기에서 올린 변경 사항이 있습니다. 먼저 불러오기를 한 뒤 올려주세요."
        )
    return plan_upload(cfg)


def finish_upload(cfg: dict, plan: UploadPlan) -> bool:
    """계획 반영 + commit + push. 지난번에 실패한 push도 이어서 처리한다."""
    repo_path = cfg["repo_path"]
    if plan.has_work:
        apply_upload(cfg, plan)
        commit(cfg, plan.changed)
    pushed = False
    if has_unpushed(repo_path):
        if not cfg["auto_push"]:
            print("auto_push가 꺼져 있어 push하지 않았습니다.")
            return False
        branch = current_branch(repo_path)
        run_git(repo_path, ["push", "-u", "origin", branch], cfg.get("github_token"))
        print("GitHub에 올렸습니다.")
        pushed = True
    record_upload(cfg, plan)
    return pushed


def prepare_pull(cfg: dict) -> PullPlan:
    ensure_repo(cfg)
    repo_path = cfg["repo_path"]
    branch = _target_branch(cfg)
    ensure_branch(cfg, branch, create=False)
    if cfg["managed"]:
        # push에 실패한 커밋이 있어도 원본은 vault에 있으므로 원격 상태로 맞춘다.
        run_git(repo_path, ["reset", "--hard", "--quiet", f"origin/{branch}"])
    else:
        run_git(repo_path, ["merge", "--ff-only", f"origin/{branch}"])
    return plan_pull(cfg)


# ---------- CLI ----------


def _ask(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() == "y"
    except EOFError:
        return False


def _cli_config(args) -> dict:
    if args.config:
        return load_config(Path(args.config))
    if not args.vault and Path("config.yaml").exists():
        return load_config(Path("config.yaml"))
    return app_settings.build_config(app_settings.load_settings(), args.vault)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="share: true 노트를 GitHub 레포와 동기화합니다. "
        "옵션이 없으면 GUI에서 저장한 설정을 사용합니다."
    )
    parser.add_argument("-c", "--config", help="YAML 설정 파일 경로 (기존 방식)")
    parser.add_argument("--vault", help="GUI에 저장된 설정 중 사용할 vault 경로")
    parser.add_argument(
        "--dry-run", action="store_true", help="파일을 바꾸지 않고 변경 예정 목록만 출력"
    )
    parser.add_argument("-y", "--yes", action="store_true", help="올리기 확인 질문 생략")
    parser.add_argument("--pull", action="store_true", help="레포 내용을 vault로 가져오기")
    parser.add_argument(
        "--on-conflict",
        choices=("ask", "repo", "vault"),
        default="ask",
        help="--pull에서 양쪽이 모두 수정된 노트 처리: 레포 내용 사용(백업) / vault 유지",
    )
    args = parser.parse_args()
    cfg = _cli_config(args)

    if args.pull:
        plan = prepare_pull(cfg)
        if args.dry_run:
            return
        overwrite = args.on_conflict == "repo"
        if plan.conflicts and args.on_conflict == "ask":
            overwrite = _ask(
                f"충돌한 노트 {len(plan.conflicts)}개를 백업하고 레포 내용으로 바꿀까요?"
            )
        apply_pull(cfg, plan, overwrite)
        return

    plan = prepare_upload(cfg)
    if args.dry_run:
        print(f"\n(dry-run) 변경 예정 파일 수: {plan.changed}")
        return
    if plan.has_work and not args.yes:
        if not _ask(f"\n{plan.changed}개 파일 변경 사항을 commit 및 push 할까요?"):
            print("취소했습니다.")
            return
    if not finish_upload(cfg, plan) and not plan.has_work:
        print("올릴 변경 사항이 없습니다.")


if __name__ == "__main__":
    main()
