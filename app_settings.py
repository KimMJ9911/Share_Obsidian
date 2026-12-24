"""앱이 자동으로 관리하는 설정: vault별 프로필, 레포 저장 위치, 토큰 보관."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

KEYRING_SERVICE = "ObsidianShare"

PROFILE_DEFAULTS = {
    "repo_url": "",
    "branch": None,
    "share_key": "share",
    "flatten": False,
    "target_subdir": "",
    "commit_message": "Update shared notes ({count} changed)",
}


def _user_config_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def app_dir() -> Path:
    override = os.environ.get("OBSIDIAN_SHARE_HOME")
    return Path(override) if override else _user_config_dir() / "ObsidianShare"


def write_json(path: Path, data: dict) -> None:
    """쓰는 도중 종료돼도 기존 파일이 깨지지 않도록 임시 파일을 거쳐 교체."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------- vault별 설정 ----------


def settings_path() -> Path:
    return app_dir() / "settings.json"


def load_settings() -> dict:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (ValueError, OSError) as e:
        sys.exit(f"저장된 설정을 읽을 수 없습니다: {settings_path()}\n{e}")
    if not isinstance(data, dict):
        data = {}
    data.setdefault("last_vault", "")
    data.setdefault("profiles", {})
    return data


def save_settings(settings: dict) -> None:
    write_json(settings_path(), settings)


def vault_key(vault_path) -> str:
    return str(Path(vault_path).expanduser().resolve())


def get_profile(settings: dict, vault_path) -> dict:
    saved = settings["profiles"].get(vault_key(vault_path), {})
    return {**PROFILE_DEFAULTS, **saved}


def set_profile(settings: dict, vault_path, profile: dict) -> None:
    key = vault_key(vault_path)
    settings["profiles"][key] = {k: profile[k] for k in PROFILE_DEFAULTS}
    settings["last_vault"] = key


def managed_repo_path(repo_url: str, vault_path) -> Path:
    """vault마다 레포 사본을 따로 둬서 브랜치 전환이 서로 간섭하지 않게 한다."""
    name = re.sub(r"[^\w.-]", "_", repo_url.rstrip("/").removesuffix(".git"))
    name = name.rsplit("/", 1)[-1][-40:]
    digest = hashlib.sha256(f"{repo_url}\n{vault_key(vault_path)}".encode()).hexdigest()
    return app_dir() / "repos" / f"{name}-{digest[:10]}"


def build_config(settings: dict, vault_path=None) -> dict:
    """저장된 프로필을 동기화 함수가 쓰는 cfg로 변환."""
    vault = vault_path or settings["last_vault"]
    if not vault:
        sys.exit("저장된 설정이 없습니다. GUI에서 vault와 레포를 먼저 설정하세요.")
    cfg = get_profile(settings, vault)
    if not cfg["repo_url"]:
        sys.exit("GitHub 레포 주소를 입력하세요.")
    cfg["vault_path"] = Path(vault_key(vault))
    cfg["repo_path"] = managed_repo_path(cfg["repo_url"], vault)
    cfg["github_token"] = get_token(cfg["repo_url"])
    cfg["auto_push"] = True
    cfg["managed"] = True
    return cfg


# ---------- 입력값 정리 ----------


def normalize_repo_url(text: str) -> str:
    """'owner/repo', 브라우저 주소, clone 주소를 모두 받아 clone 주소로 통일."""
    text = text.strip()
    if not text:
        return ""
    if re.fullmatch(r"[\w.-]+/[\w.-]+", text):
        text = f"https://github.com/{text}"
    elif text.startswith(("github.com/", "www.github.com/")):
        text = f"https://{text}"
    if text.startswith("https://"):
        parts = urlsplit(text)
        if "@" in parts.netloc:
            sys.exit("레포 주소에 토큰이나 계정을 넣지 말고 '토큰 입력'을 사용하세요.")
        segments = [s for s in parts.path.split("/") if s]
        if parts.netloc.lower() in ("github.com", "www.github.com"):
            if len(segments) < 2:
                sys.exit("레포 주소는 https://github.com/계정/레포 형식이어야 합니다.")
            repo = segments[1].removesuffix(".git")
            return f"https://github.com/{segments[0]}/{repo}.git"
        return text
    if re.match(r"(git@[\w.-]+:|ssh://|file://)", text):
        return text
    sys.exit("레포 주소는 https://github.com/계정/레포 형식으로 입력하세요.")


def normalize_subdir(text: str) -> str:
    text = text.strip().replace("\\", "/").strip("/")
    if any(p.startswith(".") or ":" in p for p in PurePosixPath(text).parts):
        sys.exit("레포 안 저장 폴더에는 '..'나 숨김 폴더를 쓸 수 없습니다.")
    return text


# ---------- 옵시디언 vault 자동 감지 ----------


def detect_vaults() -> list:
    """옵시디언 앱에 등록된 vault 중 실제로 존재하는 폴더 (최근에 연 순서)."""
    path = _user_config_dir() / "obsidian" / "obsidian.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["vaults"].values()
        entries = sorted(entries, key=lambda v: v.get("ts", 0), reverse=True)
        return [vault_key(v["path"]) for v in entries if Path(v["path"]).is_dir()]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


# ---------- 토큰 (Windows 자격 증명 관리자 / macOS 키체인) ----------


def _keyring():
    try:
        import keyring

        # 빌드된 앱에서도 확실히 OS 보관소를 쓰도록 직접 지정한다.
        if sys.platform == "win32":
            from keyring.backends import Windows

            keyring.set_keyring(Windows.WinVaultKeyring())
        elif sys.platform == "darwin":
            from keyring.backends import macOS

            keyring.set_keyring(macOS.Keyring())
        return keyring
    except Exception as e:
        sys.exit(f"운영체제의 토큰 보관소를 사용할 수 없습니다: {e}")


def get_token(repo_url: str) -> str:
    try:
        return _keyring().get_password(KEYRING_SERVICE, repo_url) or ""
    except Exception as e:
        print(f"저장된 토큰을 읽지 못했습니다: {e}")
        return ""


def set_token(repo_url: str, token: str) -> None:
    keyring = _keyring()
    try:
        if token:
            keyring.set_password(KEYRING_SERVICE, repo_url, token)
        elif keyring.get_password(KEYRING_SERVICE, repo_url):
            keyring.delete_password(KEYRING_SERVICE, repo_url)
    except Exception as e:
        sys.exit(f"토큰을 저장하지 못했습니다: {e}")


# ---------- 기존 config.yaml 가져오기 ----------


def find_legacy_config():
    """실행 파일(또는 .app, 소스) 옆에 있는 기존 설정 파일."""
    if getattr(sys, "frozen", False):
        folder = Path(sys.executable).resolve().parent
        if sys.platform == "darwin" and folder.parent.name == "Contents":
            folder = folder.parents[2]
    else:
        folder = Path(__file__).resolve().parent
    for name in ("config.yaml", "config.yml"):
        if (folder / name).is_file():
            return folder / name
    return None


def import_legacy(settings: dict, legacy: dict, origin_url: str = "") -> bool:
    """기존 YAML 설정(load_config 결과)을 프로필로 저장. 토큰이 있었으면 True."""
    if not legacy["vault_path"].is_dir():
        sys.exit(f"설정 파일의 vault 폴더가 없습니다: {legacy['vault_path']}")
    profile = {k: legacy[k] for k in PROFILE_DEFAULTS}
    # repo_path가 이미 있으면 repo_url은 무시되던 값이므로 실제 원격 주소를 우선한다.
    profile["repo_url"] = normalize_repo_url(origin_url or legacy["repo_url"])
    profile["target_subdir"] = normalize_subdir(legacy["target_subdir"])
    token = legacy.get("github_token", "")
    if token and profile["repo_url"]:
        set_token(profile["repo_url"], token)
    set_profile(settings, legacy["vault_path"], profile)
    save_settings(settings)
    return bool(token)
