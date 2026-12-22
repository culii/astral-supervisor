"""A scrollable, read-only Tk report with coalesced background refresh."""

from queue import Empty, Queue
import sqlite3
from threading import Thread
import tkinter as tk
from tkinter import ttk


class BackgroundText(ttk.Frame):
    def __init__(self, parent, *, text="", **options):
        super().__init__(parent, **options)
        self.body = tk.Text(self, wrap="word", width=1, height=1, padx=9, pady=6, state="disabled",
                            background="#101827", foreground="#e6e9f2", borderwidth=0)
        scroll = ttk.Scrollbar(self, command=self.body.yview)
        scroll.pack(side="right", fill="y")
        self.body.configure(yscrollcommand=scroll.set)
        self.body.pack(fill="both", expand=True)
        self._results = Queue()
        self._after = None
        self._pending = None
        self.set_text(text)

    def set_text(self, text):
        self.body.configure(state="normal")
        self.body.delete("1.0", "end")
        self.body.insert("1.0", text)
        self.body.configure(state="disabled")

    def refresh(self, report):
        if self._after is not None:
            self._pending = report
            return

        def work():
            try:
                self._results.put(report())
            except (OSError, ValueError, sqlite3.Error) as error:
                self._results.put(f"Could not load this report. {error}")

        Thread(target=work, daemon=True).start()
        self._after = self.after(60, self._poll)

    def _poll(self):
        self._after = None
        try:
            text = self._results.get_nowait()
        except Empty:
            self._after = self.after(60, self._poll)
            return
        if self._pending is not None:
            report, self._pending = self._pending, None
            self.refresh(report)
        else:
            self.set_text(text)

    def destroy(self):
        if self._after is not None:
            self.after_cancel(self._after)
        super().destroy()
