"""공유할 노트를 체크해서 고르는 창."""

import tkinter as tk
from pathlib import PurePosixPath
from tkinter import messagebox, ttk

CHECKED, UNCHECKED, PARTIAL = "☑", "☐", "◪"


class SharePicker(tk.Toplevel):
    """on_save(changes, upload)를 호출한다. changes는 {노트 키: 공유 여부}."""

    def __init__(self, parent, notes: list, on_save):
        super().__init__(parent)
        self.title("공유 노트 선택")
        self.geometry("640x560")
        self.minsize(520, 360)
        self.transient(parent)
        self.on_save = on_save
        self.notes = {n.key: n for n in notes}
        self.original = {n.key for n in notes if n.shared}
        self.selected = set(self.original)
        self.closed_folders = set()
        self._build()
        self._fill()
        self.protocol("WM_DELETE_WINDOW", self.on_cancel)
        self.bind("<Escape>", lambda e: self.on_cancel())
        self.wait_visibility()
        self.grab_set()
        self.search_entry.focus_set()

    # ---------- UI ----------

    def _build(self):
        top = ttk.Frame(self, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="검색").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._fill())
        self.search_entry = ttk.Entry(top, textvariable=self.search_var)
        self.search_entry.pack(side="left", fill="x", expand=True, padx=6)
        self.shared_only_var = tk.BooleanVar()
        ttk.Checkbutton(
            top, text="선택한 노트만", variable=self.shared_only_var, command=self._fill
        ).pack(side="left")

        bulk = ttk.Frame(self, padding=(10, 0, 10, 4))
        bulk.pack(fill="x")
        ttk.Button(
            bulk, text="보이는 노트 모두 선택", command=lambda: self.set_visible(True)
        ).pack(side="left")
        ttk.Button(
            bulk, text="모두 해제", command=lambda: self.set_visible(False)
        ).pack(side="left", padx=6)
        ttk.Label(bulk, text="폴더를 누르면 안의 노트가 함께 바뀝니다.", foreground="gray").pack(
            side="right"
        )

        # 창이 작아져도 저장 버튼이 가려지지 않도록 목록보다 먼저 배치한다.
        bottom = ttk.Frame(self, padding=(10, 6, 10, 10))
        bottom.pack(side="bottom", fill="x")
        self.count_var = tk.StringVar()
        ttk.Label(bottom, textvariable=self.count_var).pack(side="left")
        ttk.Button(bottom, text="취소", command=self.on_cancel).pack(side="right")
        self.save_btn = ttk.Button(bottom, text="저장", command=lambda: self.save(False))
        self.save_btn.pack(side="right", padx=6)
        self.upload_btn = ttk.Button(
            bottom, text="저장하고 올리기", command=lambda: self.save(True)
        )
        self.upload_btn.pack(side="right")

        middle = ttk.Frame(self, padding=(10, 0))
        middle.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(middle, show="tree", selectmode="browse")
        scroll = ttk.Scrollbar(middle, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.tag_configure("changed", foreground="#1a5fb4")
        self.tree.tag_configure("error", foreground="gray")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._on_click)
        self.tree.bind("<space>", self._on_space)
        self.tree.bind("<<TreeviewOpen>>", lambda e: self._remember_open(True))
        self.tree.bind("<<TreeviewClose>>", lambda e: self._remember_open(False))

    def _fill(self):
        """검색 조건에 맞는 노트로 트리를 다시 만든다. 체크 상태는 유지된다."""
        self.tree.delete(*self.tree.get_children())
        query = self.search_var.get().strip().casefold()
        self.visible = [
            key
            for key in self.notes
            if query in key.casefold()
            and (not self.shared_only_var.get() or key in self.selected)
        ]
        self.folder_notes = {}  # 폴더 iid -> 화면에 보이는 하위 노트 키
        # 폴더를 먼저, 그다음 노트를 이름순으로 보여준다.
        def order(key):
            parts = key.casefold().split("/")
            return [(0, p) for p in parts[:-1]] + [(1, parts[-1])]

        for key in sorted(self.visible, key=order):
            parent = ""
            for folder in reversed(PurePosixPath(key).parents[:-1]):
                iid = f"d:{folder}"
                if not self.tree.exists(iid):
                    is_open = bool(query) or iid not in self.closed_folders
                    self.tree.insert(parent, "end", iid=iid, open=is_open)
                    self.folder_notes[iid] = []
                self.folder_notes[iid].append(key)
                parent = iid
            self.tree.insert(parent, "end", iid=f"n:{key}")
        self._refresh()

    def _refresh(self):
        for key in self.visible:
            note = self.notes[key]
            mark = CHECKED if key in self.selected else UNCHECKED
            text = f"{mark} {PurePosixPath(key).stem}"
            tags = ()
            if note.error:
                text += f"  ({note.error}: 옵시디언에서 직접 수정)"
                tags = ("error",)
            elif (key in self.selected) != (key in self.original):
                tags = ("changed",)
            self.tree.item(f"n:{key}", text=text, tags=tags)
        for iid, keys in self.folder_notes.items():
            on = sum(k in self.selected for k in keys)
            mark = CHECKED if on == len(keys) else PARTIAL if on else UNCHECKED
            name = PurePosixPath(iid[2:]).name
            self.tree.item(iid, text=f"{mark} {name}  ({on}/{len(keys)})")
        changes = self.changes()
        self.count_var.set(
            f"공유 {len(self.selected)}개 / 전체 {len(self.notes)}개 · 변경 {len(changes)}개"
        )
        self.save_btn.configure(state="normal" if changes else "disabled")
        self.upload_btn.configure(state="normal" if self.selected or changes else "disabled")

    def _remember_open(self, is_open: bool):
        iid = self.tree.focus()
        (self.closed_folders.discard if is_open else self.closed_folders.add)(iid)

    # ---------- 선택 ----------

    def _on_click(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid or "indicator" in self.tree.identify_element(event.x, event.y):
            return None  # 폴더 펼치기/접기는 기본 동작에 맡긴다
        self.tree.focus(iid)
        self.tree.selection_set(iid)
        self.tree.focus_set()
        self.toggle(iid)
        return "break"

    def _on_space(self, _event):
        if self.tree.focus():
            self.toggle(self.tree.focus())
        return "break"

    def toggle(self, iid: str):
        keys = self.folder_notes[iid] if iid.startswith("d:") else [iid[2:]]
        editable = [k for k in keys if not self.notes[k].error]
        self._set(editable, not all(k in self.selected for k in editable))

    def set_visible(self, value: bool):
        self._set([k for k in self.visible if not self.notes[k].error], value)

    def _set(self, keys: list, value: bool):
        (self.selected.update if value else self.selected.difference_update)(keys)
        self._refresh()

    # ---------- 저장 ----------

    def changes(self) -> dict:
        return {
            key: key in self.selected
            for key in self.notes
            if (key in self.selected) != (key in self.original)
        }

    def save(self, upload: bool):
        changes = self.changes()
        if changes:
            on = sum(changes.values())
            off = len(changes) - on
            text = f"공유 켜기 {on}개, 공유 끄기 {off}개\n\n노트 맨 위의 공유 속성을 바꿉니다."
            if off:
                text += "\n공유를 끈 노트는 다음에 올릴 때 레포에서 삭제됩니다."
            if not messagebox.askyesno("공유 표시 변경", text, parent=self):
                return
        self.destroy()
        self.on_save(changes, upload)

    def on_cancel(self):
        if self.changes() and not messagebox.askyesno(
            "공유 노트 선택", "바꾼 내용을 저장하지 않고 닫을까요?", parent=self
        ):
            return
        self.destroy()
