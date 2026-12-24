"""노트 속성(frontmatter)의 공유 표시를 읽고 바꾸는 기능."""

import datetime
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

import app_settings
from obsidian_share import index_vault, is_shared, parse_frontmatter


class NoteFormatError(ValueError):
    """안전하게 고칠 수 없는 속성 형식."""


@dataclass
class Note:
    key: str  # vault 기준 상대경로
    shared: bool
    error: str = ""  # 비어 있지 않으면 앱에서 바꿀 수 없는 노트


def _split(text: str):
    """(속성 줄 목록, 닫는 '---'부터의 나머지). 속성이 없으면 (None, text)."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i], "".join(lines[i:])
    return None, text


def _load(block: list) -> dict:
    try:
        data = yaml.safe_load("".join(block))
    except (yaml.YAMLError, ValueError) as e:
        raise NoteFormatError("속성 형식 오류") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise NoteFormatError("속성 형식 오류")
    return data


def set_share_flag(text: str, share_key: str, value: bool) -> str:
    """공유 표시 한 줄만 바꾼 텍스트를 반환. 다른 속성이 달라지면 오류."""
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text[len(bom):]
    newline = "\r\n" if "\r\n" in body else "\n"
    # 특수문자가 든 키도 올바른 YAML이 되도록 필요할 때만 따옴표를 붙인다.
    name = share_key if re.fullmatch(r"[^\W\d][\w-]*", share_key) else json.dumps(
        share_key, ensure_ascii=False
    )
    new_line = f"{name}: {'true' if value else 'false'}"

    block, rest = _split(body)
    if block is None:
        if not value:
            return text
        return f"{bom}---{newline}{new_line}{newline}---{newline}{body}"

    before = _load(block)
    if is_shared(before, share_key) == value:
        return text
    k = re.escape(share_key)
    pattern = re.compile(rf"(?:{k}|\"{k}\"|'{k}')\s*:(?:\s|$)")
    hits = [i for i, line in enumerate(block) if pattern.match(line)]
    if len(hits) > 1:
        raise NoteFormatError(f"'{share_key}' 속성이 여러 개")
    new_block = list(block)
    if hits:
        new_block[hits[0]] = new_line + newline
    else:
        new_block.append(new_line + newline)

    after = _load(new_block)
    others = {key: v for key, v in before.items() if key != share_key}
    if after.pop(share_key, None) is not value or after != others:
        raise NoteFormatError("자동으로 고칠 수 없는 속성 형식")
    opening = body.splitlines(keepends=True)[0]
    return bom + opening + "".join(new_block) + rest


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise NoteFormatError("UTF-8이 아닌 파일") from e


def list_notes(vault_path: Path, share_key: str) -> list:
    notes = []
    for key, path in index_vault(vault_path).items():
        if path.suffix.lower() != ".md":
            continue
        shared, error = False, ""
        try:
            text = _read(path)
            shared = is_shared(parse_frontmatter(text), share_key)
            set_share_flag(text, share_key, not shared)
        except (NoteFormatError, OSError) as e:
            error = str(e)
        notes.append(Note(key, shared, error))
    return notes


def apply_flags(vault_path: Path, share_key: str, changes: dict) -> int:
    """changes: {노트 키: 공유 여부}. 원본을 백업한 뒤 고치고, 바꾼 개수를 반환."""
    index = index_vault(vault_path)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_root = app_settings.app_dir() / "backups" / f"{vault_path.name}-{stamp}-공유표시"
    changed = 0
    for key, value in changes.items():
        path = index.get(key)
        if path is None:
            print(f"[건너뜀] {key} (노트가 없어졌습니다)")
            continue
        try:
            # 창을 띄워둔 동안 수정됐을 수 있으므로 지금 내용을 다시 읽어서 고친다.
            text = _read(path)
            new_text = set_share_flag(text, share_key, value)
            if new_text == text:
                continue
            backup = backup_root / key
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
            path.write_bytes(new_text.encode("utf-8"))
        except (NoteFormatError, OSError) as e:
            print(f"[건너뜀] {key} ({e})")
            continue
        print(f"[공유 {'켬' if value else '끔'}] {key}")
        changed += 1
    if changed:
        print(f"노트 {changed}개의 공유 표시를 바꿨습니다. 원본 백업: {backup_root}")
    return changed
