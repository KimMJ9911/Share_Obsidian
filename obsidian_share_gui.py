#!/usr/bin/env python3
"""obsidian_share의 GUI.

Vault와 GitHub 레포 주소만 고르면 나머지(레포 사본, 설정 저장, 토큰 보관)는
앱이 알아서 관리한다.
"""

import contextlib
import io
import queue
import shutil
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

import app_settings
import obsidian_share as core
import share_flags
from share_picker import SharePicker


class AdvancedDialog(simpledialog.Dialog):
    """자주 바꾸지 않는 설정. 확인을 누르면 result에 바뀐 값이 담긴다."""

    def __init__(self, parent, profile: dict):
        self.profile = profile
        super().__init__(parent, "고급 설정")

    def body(self, master):
        self.vars = {}
        rows = (
            ("share_key", "공유 표시 키", "노트 맨 위 속성에서 이 키가 true인 노트만 공유합니다."),
            ("target_subdir", "레포 안 저장 폴더", "비우면 레포 최상단. 다른 기기와 같은 값이어야 합니다."),
            ("commit_message", "커밋 메시지", "{count}는 변경된 파일 수로 바뀝니다."),
        )
        for i, (key, label, hint) in enumerate(rows):
            self.vars[key] = tk.StringVar(value=self.profile[key])
            ttk.Label(master, text=label).grid(row=i * 2, column=0, sticky="w", padx=4)
            ttk.Entry(master, textvariable=self.vars[key], width=46).grid(
                row=i * 2, column=1, padx=4, pady=(6, 0)
            )
            ttk.Label(master, text=hint, foreground="gray").grid(
                row=i * 2 + 1, column=1, sticky="w", padx=4
            )
        self.flatten_var = tk.BooleanVar(value=self.profile["flatten"])
        ttk.Checkbutton(
            master, text="폴더 구조 없이 파일명만으로 저장", variable=self.flatten_var
        ).grid(row=6, column=1, sticky="w", padx=4, pady=6)

    def validate(self):
        values = {key: var.get().strip() for key, var in self.vars.items()}
        if not values["share_key"] or not values["commit_message"]:
            messagebox.showwarning(
                "알림", "공유 표시 키와 커밋 메시지는 비울 수 없습니다.", parent=self
            )
            return False
        try:
            values["target_subdir"] = app_settings.normalize_subdir(
                values["target_subdir"]
            )
        except SystemExit as e:
            messagebox.showwarning("알림", str(e), parent=self)
            return False
        self.values = {**values, "flatten": self.flatten_var.get()}
        return True

    def apply(self):
        self.result = self.values


class ObsidianShareGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Obsidian Share")
        self.settings = {"last_vault": "", "profiles": {}}
        self.profile = dict(app_settings.PROFILE_DEFAULTS)
        self.vault = ""
        self.busy = False
        self.picker = None
        self._callback_queue = queue.Queue()

        self._build_widgets()
        self.root.after(50, self._poll_callback_queue)
        self.root.after(100, self._startup)

    def _poll_callback_queue(self):
        """메인 스레드에서만 실행됨. 워커 스레드는 여기로 콜백을 넘기기만 한다.

        Tkinter(특히 macOS의 Tcl/Tk)는 메인 스레드가 아닌 곳에서 위젯을 건드리면
        조용히 크래시할 수 있다."""
        try:
            while True:
                self._callback_queue.get_nowait()()
        except queue.Empty:
            pass
        finally:
            self.root.after(50, self._poll_callback_queue)

    # ---------- UI ----------

    def _build_widgets(self):
        form = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        self.vault_var = tk.StringVar()
        self.url_var = tk.StringVar()
        self.branch_var = tk.StringVar()
        self.auth_var = tk.StringVar(value="확인 중...")

        ttk.Label(form, text="Vault").grid(row=0, column=0, sticky="w")
        self.vault_combo = ttk.Combobox(
            form, textvariable=self.vault_var, state="readonly", width=56
        )
        self.vault_combo.grid(row=0, column=1, sticky="ew", padx=6, pady=3)
        self.vault_combo.bind(
            "<<ComboboxSelected>>", lambda e: self.select_vault(self.vault_var.get())
        )
        vault_btn = ttk.Button(form, text="폴더 선택", command=self.on_browse_vault)
        vault_btn.grid(row=0, column=2, sticky="ew")

        ttk.Label(form, text="GitHub 레포").grid(row=1, column=0, sticky="w")
        self.url_entry = ttk.Entry(form, textvariable=self.url_var)
        self.url_entry.grid(row=1, column=1, sticky="ew", padx=6, pady=3)
        self.url_entry.bind("<Return>", lambda e: self.on_connect())
        connect_btn = ttk.Button(form, text="연결", command=self.on_connect)
        connect_btn.grid(row=1, column=2, sticky="ew")

        ttk.Label(form, text="브랜치").grid(row=2, column=0, sticky="w")
        self.branch_combo = ttk.Combobox(form, textvariable=self.branch_var)
        self.branch_combo.grid(row=2, column=1, sticky="ew", padx=6, pady=3)
        ttk.Label(form, text="새 이름 입력 가능", foreground="gray").grid(row=2, column=2)

        ttk.Label(form, text="로그인").grid(row=3, column=0, sticky="w")
        auth = ttk.Frame(form)
        auth.grid(row=3, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=3)
        ttk.Label(auth, textvariable=self.auth_var).pack(side="left")
        token_btn = ttk.Button(auth, text="토큰 입력", command=self.on_token)
        token_btn.pack(side="right")
        login_btn = ttk.Button(auth, text="GitHub 로그인", command=self.on_login)
        login_btn.pack(side="right", padx=6)

        actions = ttk.Frame(self.root, padding=(10, 4))
        actions.pack(fill="x")
        pull_btn = ttk.Button(actions, text="레포에서 불러오기", command=self.on_pull)
        pull_btn.pack(side="left")
        pick_btn = ttk.Button(actions, text="공유 노트 선택", command=self.on_pick)
        pick_btn.pack(side="left", padx=(6, 0))
        upload_btn = ttk.Button(actions, text="공유 노트 올리기", command=self.on_upload)
        upload_btn.pack(side="left", padx=6)
        advanced_btn = ttk.Button(actions, text="고급 설정", command=self.on_advanced)
        advanced_btn.pack(side="right")
        import_btn = ttk.Button(actions, text="yml 가져오기", command=self.on_import)
        import_btn.pack(side="right", padx=6)

        self.status_var = tk.StringVar(value="준비됨")
        ttk.Label(self.root, textvariable=self.status_var).pack(anchor="w", padx=10)
        self.log_widget = scrolledtext.ScrolledText(self.root, height=16, width=84)
        self.log_widget.pack(fill="both", expand=True, padx=10, pady=(2, 10))
        self.log_widget.configure(state="disabled")

        self._busy_widgets = [
            (self.vault_combo, "readonly"),
            *(
                (w, "normal")
                for w in (
                    vault_btn, self.url_entry, connect_btn, self.branch_combo,
                    token_btn, login_btn, pull_btn, pick_btn, upload_btn, advanced_btn, import_btn,
                )
            ),
        ]

    # ---------- helpers ----------

    def log(self, text: str):
        if not text:
            return
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", text if text.endswith("\n") else text + "\n")
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def set_busy(self, message: str = ""):
        self.busy = bool(message)
        for widget, normal in self._busy_widgets:
            widget.configure(state="disabled" if message else normal)
        self.status_var.set(message or "준비됨")

    @staticmethod
    def run_captured(func, *args):
        """(성공 여부, 반환값, 출력, 오류 메시지)"""
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                result = func(*args)
            return True, result, buf.getvalue(), ""
        except SystemExit as e:
            return False, None, buf.getvalue(), str(e)
        except Exception as e:
            return False, None, buf.getvalue(), f"{type(e).__name__}: {e}"

    def try_call(self, func, *args):
        """메인 스레드에서 바로 끝나는 작업용. 실패하면 안내 후 (False, None)."""
        ok, result, out, error = self.run_captured(func, *args)
        self.log(out)
        if not ok:
            messagebox.showwarning("알림", error)
        return ok, result

    def run_task(self, message, func, on_done, quiet=False):
        """func를 워커 스레드에서 실행하고 결과로 on_done(result)를 메인에서 호출.

        quiet: 로그인 창과 오류 팝업을 띄우지 않고 로그만 남긴다."""
        self.set_busy(message)
        core.set_interactive(not quiet)

        def finish(ok, result, out, error):
            self.set_busy()
            self.log(out)
            if ok:
                on_done(result)
                return
            self.log(f"오류: {error}")
            self.status_var.set("작업을 완료하지 못했습니다. 로그를 확인하세요.")
            if not quiet:
                messagebox.showerror("오류", error)

        def worker():
            outcome = self.run_captured(func)
            self._callback_queue.put(lambda: finish(*outcome))

        threading.Thread(target=worker, daemon=True).start()

    # ---------- 설정 ----------

    def _startup(self):
        if shutil.which("git") is None:
            self.log(core.GIT_MISSING_MESSAGE)
            messagebox.showwarning("Git 필요", core.GIT_MISSING_MESSAGE)
        ok, settings = self.try_call(app_settings.load_settings)
        if not ok:
            # 읽지 못한 설정 파일을 빈 값으로 덮어쓰지 않도록 종료한다.
            self.root.destroy()
            return
        self.settings = settings

        if not settings["profiles"]:
            legacy = app_settings.find_legacy_config()
            if legacy and self._offer_legacy(legacy):
                return
        vaults = self._refresh_vaults()
        vault = settings["last_vault"]
        if vault not in vaults:
            vault = vaults[0] if vaults else ""
        if vault:
            self.select_vault(vault, quiet=True)
        else:
            self.auth_var.set("-")
            self.log("'폴더 선택'으로 옵시디언 vault 폴더를 골라주세요.")

    def _refresh_vaults(self) -> list:
        saved = [v for v in self.settings["profiles"] if Path(v).is_dir()]
        vaults = list(dict.fromkeys(saved + app_settings.detect_vaults()))
        self.vault_combo["values"] = vaults
        return vaults

    def on_browse_vault(self):
        path = filedialog.askdirectory(title="옵시디언 vault 폴더 선택")
        if path:
            self.select_vault(app_settings.vault_key(path))

    def select_vault(self, vault: str, quiet: bool = False):
        self.vault = vault
        self.vault_var.set(vault)
        if vault not in self.vault_combo["values"]:
            self.vault_combo["values"] = (*self.vault_combo["values"], vault)
        self.profile = app_settings.get_profile(self.settings, vault)
        self.url_var.set(self.profile["repo_url"])
        self.branch_var.set(self.profile["branch"] or "")
        self.branch_combo["values"] = ()
        if self.profile["repo_url"]:
            self.connect(quiet)
        else:
            self.log("GitHub 레포 주소를 입력하고 '연결'을 눌러주세요.")
            self.refresh_auth()

    def save_profile(self) -> bool:
        """화면의 값을 저장. 별도의 저장 버튼 없이 모든 동작 전에 호출된다."""
        if not self.vault:
            messagebox.showwarning("알림", "Vault를 먼저 선택하세요.")
            return False
        ok, url = self.try_call(app_settings.normalize_repo_url, self.url_var.get())
        if not ok:
            return False
        if not url:
            messagebox.showwarning("알림", "GitHub 레포 주소를 입력하세요.")
            return False
        if url != self.profile["repo_url"] and self.profile["repo_url"]:
            self.branch_var.set("")  # 이전 레포의 브랜치 이름을 새 레포에 쓰지 않는다
        self.url_var.set(url)
        self.profile["repo_url"] = url
        self.profile["branch"] = self.branch_var.get().strip() or None
        app_settings.set_profile(self.settings, self.vault, self.profile)
        return self.try_call(app_settings.save_settings, self.settings)[0]

    def on_advanced(self):
        if not self.save_profile():
            return
        result = AdvancedDialog(self.root, self.profile).result
        if result:
            self.profile.update(result)
            if self.save_profile():
                self.log("고급 설정을 저장했습니다.")

    # ---------- 기존 yml ----------

    def _offer_legacy(self, path: Path) -> bool:
        ok, legacy, _, _ = self.run_captured(core.load_config, path)
        if not ok or not legacy["vault_path"].is_dir():
            return False  # 예시 파일이거나 다른 PC의 설정
        if not messagebox.askyesno(
            "기존 설정 가져오기", f"기존 설정 파일을 찾았습니다. 가져올까요?\n\n{path}"
        ):
            return False
        return self._import(path, legacy)

    def on_import(self):
        path = filedialog.askopenfilename(
            title="기존 설정 파일 선택",
            filetypes=[("YAML", "*.yaml *.yml"), ("모든 파일", "*.*")],
        )
        if path:
            ok, legacy = self.try_call(core.load_config, Path(path))
            if ok:
                self._import(Path(path), legacy)

    def _import(self, path: Path, legacy: dict) -> bool:
        def work():
            origin = ""
            if (legacy["repo_path"] / ".git").exists():
                result = core._run_git_raw(
                    legacy["repo_path"], ["remote", "get-url", "origin"]
                )
                origin = result.stdout.strip() if result.returncode == 0 else ""
            return app_settings.import_legacy(self.settings, legacy, origin)

        ok, had_token = self.try_call(work)
        if not ok:
            return False
        self.log(f"설정을 가져왔습니다: {path}")
        if had_token:
            messagebox.showinfo(
                "토큰을 옮겼습니다",
                "토큰을 운영체제의 안전한 보관소에 저장했습니다.\n\n"
                f"아래 파일에는 토큰이 아직 평문으로 남아 있으니 파일을 지우거나 "
                f"github_token 값을 비워주세요.\n{path}",
            )
        self._refresh_vaults()
        self.select_vault(self.settings["last_vault"])
        return True

    # ---------- 로그인 ----------

    def refresh_auth(self):
        """git 실행이 필요한 확인이라 화면을 막지 않고 뒤에서 처리한다."""
        url = self.profile["repo_url"]

        def worker():
            try:
                if url and app_settings.get_token(url):
                    text = "이 레포용 토큰이 저장되어 있습니다"
                else:
                    accounts = core.github_accounts()
                    text = (
                        f"GitHub 계정: {', '.join(accounts)}"
                        if accounts
                        else "로그인 안 됨 (공개 레포 불러오기만 가능)"
                    )
            except (SystemExit, Exception):
                text = "로그인 상태를 확인할 수 없습니다"
            self._callback_queue.put(lambda: self.auth_var.set(text))

        threading.Thread(target=worker, daemon=True).start()

    def on_login(self):
        self.log(
            "브라우저에서 GitHub 로그인을 완료해 주세요. "
            "승인 후 빈 화면이 나오면 그 창은 닫아도 됩니다."
        )
        self.run_task(
            "브라우저 로그인을 기다리는 중...", core.github_login, lambda _: self._login_done()
        )

    def _login_done(self):
        if self.vault and self.profile["repo_url"]:
            self.connect()
        else:
            self.refresh_auth()

    def on_token(self):
        if not self.save_profile():
            return
        token = simpledialog.askstring(
            "토큰 입력",
            "이 레포에 사용할 GitHub 토큰을 붙여넣으세요.\n"
            "운영체제의 안전한 보관소에 저장됩니다. 비워두고 확인하면 저장된 토큰을 지웁니다.",
            show="*",
            parent=self.root,
        )
        if token is None:
            return
        token = token.strip()
        ok, _ = self.try_call(app_settings.set_token, self.profile["repo_url"], token)
        if ok:
            self.log("토큰을 저장했습니다." if token else "저장된 토큰을 지웠습니다.")
            self.connect()

    # ---------- 연결 / 브랜치 ----------

    def on_connect(self):
        if not self.busy:
            self.connect()

    def connect(self, quiet: bool = False):
        if not self.save_profile():
            return
        self.refresh_auth()

        def work():
            cfg = app_settings.build_config(self.settings, self.vault)
            core.ensure_repo(cfg)
            branches = core.list_branches(cfg["repo_path"], True, cfg["github_token"])
            return branches, core.current_branch(cfg["repo_path"])

        def done(result):
            branches, current = result
            self.branch_combo["values"] = branches
            if not self.branch_var.get().strip():
                self.branch_var.set(current)
                self.save_profile()
            self.status_var.set("연결됨")

        self.run_task("레포에 연결하는 중...", work, done, quiet)

    def _start(self):
        """동작에 쓸 cfg 생성. 화면 값이 부족하면 None."""
        if not self.save_profile():
            return None
        if not self.profile["branch"]:
            messagebox.showwarning("알림", "브랜치를 선택하거나 입력하세요.")
            return None
        ok, cfg = self.try_call(app_settings.build_config, self.settings, self.vault)
        return cfg if ok else None

    # ---------- 불러오기 ----------

    def on_pull(self):
        cfg = self._start()
        if cfg is None:
            return

        def planned(plan):
            overwrite = False
            if plan.conflicts:
                names = "\n".join(f"· {key}" for key, _, _ in plan.conflicts[:10])
                more = len(plan.conflicts) - 10
                names += f"\n외 {more}개" if more > 0 else ""
                overwrite = messagebox.askyesnocancel(
                    "내용이 서로 다른 노트",
                    f"vault와 레포의 내용이 서로 다른 노트가 있습니다.\n\n{names}\n\n"
                    "예: 레포 내용으로 바꾸기 (지금 노트는 백업)\n"
                    "아니요: 내 vault 내용 유지\n"
                    "취소: 불러오기 중단",
                )
                if overwrite is None:
                    self.log("불러오기를 취소했습니다.")
                    return
            self.run_task(
                "vault에 저장하는 중...",
                lambda: core.apply_pull(cfg, plan, overwrite),
                lambda n: self.status_var.set(f"불러오기 완료 ({n}개 파일)"),
            )

        self.run_task("레포 확인 중...", lambda: core.prepare_pull(cfg), planned)

    # ---------- 공유 노트 선택 ----------

    def on_pick(self):
        """레포 연결 없이도 쓸 수 있도록 vault와 공유 표시 키만 사용한다."""
        if not self.vault:
            messagebox.showwarning("알림", "Vault를 먼저 선택하세요.")
            return
        vault, share_key = Path(self.vault), self.profile["share_key"]

        def save(changes, upload):
            def done(count):
                self.status_var.set(f"공유 표시 변경 완료 ({count}개 노트)")
                if count < len(changes):
                    messagebox.showwarning(
                        "알림", "바꾸지 못한 노트가 있습니다. 로그를 확인하세요."
                    )
                elif upload:
                    self.on_upload()

            self.run_task(
                "공유 표시를 바꾸는 중...",
                lambda: share_flags.apply_flags(vault, share_key, changes),
                done,
            )

        def listed(notes):
            if not notes:
                messagebox.showinfo("알림", "이 vault에 노트가 없습니다.")
                return
            self.picker = SharePicker(self.root, notes, save)

        self.run_task(
            "노트 목록을 읽는 중...",
            lambda: share_flags.list_notes(vault, share_key),
            listed,
        )

    # ---------- 올리기 ----------

    def on_upload(self):
        cfg = self._start()
        if cfg is None:
            return

        def planned(plan):
            if plan.has_work:
                if plan.new_branch:
                    text = (
                        f"새 브랜치 '{cfg['branch']}'을(를) 만들어 올릴까요?\n\n"
                        f"이 vault의 공유 파일 {len(plan.selected)}개만 담깁니다. "
                        "다른 브랜치는 바뀌지 않습니다."
                    )
                else:
                    text = (
                        f"'{cfg['branch']}' 브랜치에 올릴까요?\n\n"
                        f"추가·수정 {len(plan.copies)}개, 삭제 {len(plan.deletes)}개"
                    )
                    if plan.deletes and not plan.selected:
                        text += (
                            "\n\n주의: 이 vault에 공유 표시된 노트가 하나도 없습니다. "
                            "vault를 맞게 골랐는지 확인하세요."
                        )
                if plan.conflicts:
                    text += (
                        f"\n\n주의: {len(plan.conflicts)}개는 레포에 있는 다른 내용을 "
                        "덮어씁니다."
                    )
                if plan.unknown:
                    text += (
                        f"\n\n레포의 노트 {len(plan.unknown)}개는 이 PC로 불러온 적이 "
                        "없어 그대로 둡니다."
                    )
                text += "\n\n자세한 목록은 로그에 있습니다."
                if not messagebox.askyesno("올리기 확인", text):
                    self.log("올리기를 취소했습니다.")
                    return
            self.run_task(
                "올리는 중...",
                lambda: core.finish_upload(cfg, plan),
                lambda pushed: uploaded(plan, pushed),
            )

        def uploaded(plan, pushed):
            if pushed:
                self.status_var.set("올리기 완료")
                if cfg["branch"] not in self.branch_combo["values"]:
                    self.branch_combo["values"] = (
                        *self.branch_combo["values"],
                        cfg["branch"],
                    )
                messagebox.showinfo("완료", "GitHub에 올렸습니다.")
            elif plan.newer:
                messagebox.showinfo(
                    "알림", "레포 쪽이 더 최신인 노트가 있습니다. 먼저 불러오기를 해주세요."
                )
            else:
                messagebox.showinfo("알림", "올릴 변경 사항이 없습니다.")

        self.run_task("변경 사항 확인 중...", lambda: core.prepare_upload(cfg), planned)


def main():
    root = tk.Tk()
    ObsidianShareGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
