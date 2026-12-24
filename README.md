# Share Obsidian

**Obsidian 문서를 깃허브로 공유/관리하기 편하게 하기 위한 프로그램입니다. python으로 간단하게 만들어본 프로그램입니다.**
개인 Obsidian vault에서 `share: true`로 표시한 노트만 골라 GitHub 레포로 동기화하는 작은 도구입니다. CLI와 Tkinter GUI를 둘 다 제공합니다.

![GUI demo](docs/screenshot.png)

## 특징

- 프론트매터 `share: true` 태그가 붙은 노트만 선택적으로 공유
- 위키링크(`[[노트]]`)·임베드(`![[이미지]]`) 문법을 변환 없이 그대로 유지
- 노트에서 참조하는 이미지도 자동으로 함께 동기화
- 태그를 떼거나 vault에서 노트를 지우면 레포에서도 자동 제거 (매니페스트 기반 동기화)
- vault별로 브랜치를 분리해서 여러 vault를 하나의 레포로 관리 가능
- 레포 → vault 역방향 가져오기 지원 (다른 기기에서 이어서 작업)
- Windows용 단일 exe, macOS용 .app/.dmg로 빌드 가능 (PyInstaller)

## 다운로드

빌드 없이 바로 쓰고 싶다면 [Releases](https://github.com/KimMJ9911/Share_Obsidian/releases)에서 Windows용 `ObsidianShare.exe`를 받으세요. 서명하지 않은 파일이라 경고가 나오면 **추가 정보 → 실행**을 누르세요.

macOS용 1.3.0 이상 `.dmg`가 Releases에 없다면 아래 [빌드](#빌드) 방법으로 직접 만들어 주세요. 1.2.0 이하 버전은 Windows와 함께 쓰면 하위 폴더의 노트가 레포에서 삭제될 수 있습니다.

## 요구 사항

- [Git](https://git-scm.com/) (PATH에 등록되어 있어야 함)
- 소스로 실행할 때만: Python 3.9+, `pip install pyyaml keyring`

## 사용법

1. GitHub에 공유용 레포를 만듭니다. 직접 `git clone`할 필요는 없습니다.
2. 앱을 실행합니다. 소스로 실행하려면 `python3 obsidian_share_gui.py`를 사용하세요.
3. **Vault**를 고릅니다. 옵시디언에 등록된 vault는 목록에 자동으로 나옵니다.
4. **GitHub 레포** 주소(`계정/레포`도 가능)를 입력하고 **연결**을 누릅니다.
5. 비공개 레포이거나 노트를 올리려면 **GitHub 로그인** 또는 **토큰 입력**을 한 번 해둡니다.
6. **공유 노트 선택**에서 노트나 폴더를 체크하고 **저장하고 올리기**를 누릅니다.
   체크하면 노트 맨 위에 아래 속성이 추가됩니다. 옵시디언에서 직접 써도 됩니다.
   ```yaml
   ---
   share: true
   ---
   ```

설정은 vault별로 자동 저장되고, 레포 사본은 앱이 알아서 관리합니다.

### 로그인

- **GitHub 로그인**: 브라우저로 로그인합니다. Git for Windows에 포함된 [Git Credential Manager](https://aka.ms/gcm/latest)를 사용하며, macOS에서는 따로 설치해야 합니다.
- **토큰 입력**: GitHub Personal Access Token을 Windows 자격 증명 관리자 또는 macOS 키체인에 저장합니다. 설정 파일에는 저장하지 않습니다.

### 여러 기기에서 쓸 때

- 다른 기기에서 올린 내용이 있으면 먼저 **레포에서 불러오기**를 해야 올릴 수 있습니다.
- 나만 고친 노트는 불러와도 그대로 유지됩니다. 양쪽에서 모두 고친 노트는 어느 쪽을 쓸지 물어봅니다.
- 덮어쓰는 노트는 아래 저장 위치의 `backups` 폴더에 백업합니다.
- 이 기기로 불러온 적이 없는 노트는 레포에서 지우지 않습니다.
- 1.2.0 이하 버전과 함께 쓰지 말고 모든 기기를 같은 버전으로 업데이트하세요.

### 여러 vault, 하나의 레포

vault마다 같은 레포 주소를 넣고 **브랜치** 이름만 다르게 지정하세요. 없는 이름을 입력하면 올릴 때 새로 만듭니다.

### 저장 위치

| OS | 경로 |
|---|---|
| Windows | `%APPDATA%\ObsidianShare` |
| macOS | `~/Library/Application Support/ObsidianShare` |

## 기존 config.yaml 사용자

실행 파일 옆에 `config.yaml`이 있으면 처음 실행할 때 가져올지 물어봅니다. **yml 가져오기** 버튼으로 직접 고를 수도 있습니다. 토큰은 운영체제 보관소로 옮겨지지만 기존 파일은 수정하지 않으므로, 가져온 뒤 파일을 지우거나 `github_token` 값을 비워주세요.

## CLI

```bash
python3 obsidian_share.py --dry-run          # 변경 사항 미리보기
python3 obsidian_share.py                    # 복사 + commit + push
python3 obsidian_share.py --pull             # 레포 -> vault 가져오기
python3 obsidian_share.py --vault <경로>      # GUI에 저장된 다른 vault 사용
python3 obsidian_share.py -c config.yaml     # 기존 YAML 설정 사용
```

YAML 항목은 `config.example.yml`의 주석을 참고하세요.

## 빌드

- Windows: `build_exe.bat` → `dist\ObsidianShare.exe`
- macOS: `./build_macos.sh` → `dist/ObsidianShare.app`, `ObsidianShare.dmg` (미서명 빌드라 처음 열 때 우클릭 → "열기" 필요)

## 테스트

```bash
pip install pytest pytest-xdist
python3 -m pytest tests -n auto
```
## License

MIT License — see [LICENSE](LICENSE).
