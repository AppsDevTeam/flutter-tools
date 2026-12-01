# src/ui/changelog_tickets_dialog.py
import os
import platform
import re
import shutil
import subprocess
import tkinter as tk
import webbrowser
from tkinter import ttk, messagebox

from ..logic.release_notes import REVIEW_CONTINUE, REVIEW_CANCEL

# `code` z PATH chybí, když GUI nespustil terminál ani tlačítko ve VS Code.
_VSCODE_FALLBACK = "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"


class ChangelogTicketsDialog(tk.Toplevel):
    """
    Odkazy na tikety v záznamu changelogu od Clauda, které nástroj neopravil sám
    (release_notes.find_ticket_problems). U Trello karty bez slugu jde zadat klíč Jira,
    ostatní nálezy se opravují v editoru. Build mezitím čeká před flutter build.
    Zavření okna = pokračovat bez zadaných klíčů, build se nezruší omylem.
    """

    def __init__(self, parent, problems):
        super().__init__(parent)
        self.transient(parent)
        self.title("ADT flutter tools - Odkazy na tikety v changelogu")
        self.resizable(False, False)

        self.problems = problems
        self.result = REVIEW_CONTINUE
        self.card_keys = {}
        self._vars = {}
        self._key_re = re.compile(
            rf"^({'|'.join(re.escape(k) for k in problems['keys'])})-\d+$", re.IGNORECASE
        )

        frame = ttk.Frame(self, padding=12)
        frame.pack(expand=True, fill='both')
        frame.grid_columnconfigure(0, weight=1)

        ttk.Label(
            frame,
            text="Claude dopsal changelog, ale některé odkazy na tikety je dobré opravit, "
                 "než se commitnou. Build počká.",
            wraplength=460, justify="left"
        ).grid(row=0, column=0, sticky="w", pady=(0, 10))

        row = 1
        first_entry = None
        if problems["cards"]:
            ttk.Label(frame, text="Trello karty bez klíče Jira").grid(
                row=row, column=0, sticky="w"
            )
            row += 1
        for card in problems["cards"]:
            ttk.Label(frame, text=f"Řádek {card['line']}: {_shorten(card['bullet'])}", wraplength=460,
                      justify="left").grid(row=row, column=0, sticky="w", pady=(4, 0))
            link = ttk.Label(frame, text=card["url"], foreground="#1A73E8", cursor="hand2")
            link.grid(row=row + 1, column=0, sticky="w")
            link.bind("<Button-1>", lambda event, url=card["url"]: webbrowser.open(url))
            var = tk.StringVar()
            self._vars[card["card_id"]] = var
            entry = ttk.Entry(frame, textvariable=var, width=60)
            entry.grid(row=row + 2, column=0, sticky="ew", pady=(2, 0))
            first_entry = first_entry or entry
            help_text = "Klíč Jira z karty, např. TAPY-450. Prázdné = nechat odkaz na Trello."
            if not card["in_commits"]:
                help_text = "Karta není v žádném commitu verze — možná k záznamu nepatří. " + help_text
            ttk.Label(frame, text=help_text, wraplength=460, justify="left", foreground="#666666").grid(
                row=row + 3, column=0, sticky="w", pady=(2, 10)
            )
            row += 4

        if problems["findings"]:
            ttk.Label(frame, text="Další nálezy (opravit v editoru)").grid(
                row=row, column=0, sticky="w"
            )
            row += 1
            for finding in problems["findings"]:
                ttk.Label(frame, text=f"• Řádek {finding['line']}: {finding['text']}", wraplength=460,
                          justify="left").grid(row=row, column=0, sticky="w")
                row += 1
            ttk.Label(
                frame,
                text="Úpravy uložené v editoru zůstanou, klíče z polí výše se doplní až po Pokračovat.",
                wraplength=460, justify="left", foreground="#666666"
            ).grid(row=row, column=0, sticky="w", pady=(4, 10))
            row += 1

        buttons = ttk.Frame(frame)
        buttons.grid(row=row, column=0, sticky="e")
        ttk.Button(buttons, text="Pokračovat v buildu", command=self._continue).pack(side="right")
        ttk.Button(buttons, text="Otevřít v editoru", command=self._open_in_editor).pack(side="right", padx=(0, 5))
        ttk.Button(buttons, text="Zrušit build", command=self._cancel).pack(side="right", padx=(0, 5))

        self.bind("<Return>", lambda event: self._continue())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        if first_entry:
            first_entry.focus_set()

        self.grab_set()

    @classmethod
    def ask(cls, parent, problems):
        """Modálně: (REVIEW_CONTINUE | REVIEW_CANCEL, {id Trello karty: klíč Jira})."""
        dialog = cls(parent, problems)
        parent.wait_window(dialog)
        return dialog.result, dialog.card_keys

    def _continue(self):
        values = {card_id: var.get().strip().upper() for card_id, var in self._vars.items()}
        invalid = [value for value in values.values() if value and not self._key_re.match(value)]
        if invalid:
            allowed = ", ".join(k.upper() for k in self.problems["keys"])
            messagebox.showwarning(
                "Neplatný klíč", f"{', '.join(invalid)} není klíč Jira projektu {allowed} (např. TAPY-450).",
                parent=self
            )
            return

        self.card_keys = {card_id: value for card_id, value in values.items() if value}
        self.result = REVIEW_CONTINUE
        self.destroy()

    def _cancel(self):
        if messagebox.askyesno(
            "Zrušit build?", "Build skončí a verze i changelog se vrátí do stavu před buildem.",
            icon='warning', parent=self
        ):
            self.result = REVIEW_CANCEL
            self.destroy()

    def _open_in_editor(self):
        lines = [c["line"] for c in self.problems["cards"]] + [f["line"] for f in self.problems["findings"]]
        _open_file(self.problems["path"], min(lines) if lines else 1)


def _shorten(text, limit=120):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _open_file(path, line):
    """Otevře soubor na řádku ve VS Code; bez něj v aplikaci, kterou má systém pro .md."""
    code = shutil.which("code") or (_VSCODE_FALLBACK if os.path.isfile(_VSCODE_FALLBACK) else None)
    try:
        if code:
            subprocess.Popen([code, "--goto", f"{path}:{line}"])
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", path])
        elif platform.system() == "Windows":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        messagebox.showerror("Editor", f"Soubor se nepodařilo otevřít: {e}\n{path}")
