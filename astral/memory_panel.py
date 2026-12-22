"""Offline Memory sidebar page with background SQLite search."""

from queue import SimpleQueue
import sqlite3
from threading import Thread
import tkinter as tk
from tkinter import ttk

from .memory import CATEGORIES, RESULT_LIMIT, search_memory


class MemoryPanel(ttk.Frame):
    def __init__(self, parent, app, open_attempt, text_area, set_text):
        super().__init__(parent, style="App.TFrame")
        self.app, self.open_attempt, self.set_text = app, open_attempt, set_text
        self.project = self.world = None
        self.entries = []
        self.revision = 0
        self.debounce = None
        self.searching = False
        self.responses = SimpleQueue()
        self.query = tk.StringVar(self)
        self.category = tk.StringVar(self, CATEGORIES[0])
        self.scope = tk.StringVar(self)
        self.status = tk.StringVar(self)
        self.columnconfigure(0, weight=1, uniform="memory")
        self.columnconfigure(1, weight=1, uniform="memory")
        self.rowconfigure(1, weight=1)

        controls = ttk.Frame(self, padding=12)
        controls.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        controls.columnconfigure(0, weight=1)
        scope = ttk.Label(controls, textvariable=self.scope, justify="left")
        scope.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        controls.bind("<Configure>", lambda event: scope.configure(wraplength=max(1, event.width - 24)))
        ttk.Label(controls, text="Search memory").grid(row=1, column=0, sticky="w")
        ttk.Label(controls, text="Category").grid(row=1, column=1, sticky="w", padx=8)
        self.search = ttk.Entry(controls, textvariable=self.query, width=15)
        self.search.grid(row=2, column=0, sticky="ew")
        ttk.Combobox(controls, textvariable=self.category, values=CATEGORIES, state="readonly",
                     width=17).grid(row=2, column=1, padx=8)
        ttk.Button(controls, text="Refresh", command=self.refresh).grid(row=2, column=2)
        self.query.trace_add("write", self.schedule)
        self.category.trace_add("write", self.schedule)

        listing = ttk.Frame(self, padding=10)
        listing.grid(row=1, column=0, sticky="nsew", padx=(0, 5))
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(2, weight=1)
        ttk.Label(listing, text="Matching attempts", style="Heading.TLabel").grid(sticky="w")
        status = ttk.Label(listing, textvariable=self.status)
        status.grid(sticky="ew", pady=(3, 6))
        listing.bind("<Configure>", lambda event: status.configure(wraplength=max(1, event.width - 20)))
        self.results = ttk.Treeview(listing, columns=("excerpt", "attempt", "date"), show="headings",
                                    selectmode="browse", height=5)
        self.results.heading("excerpt", text="Evidence excerpt")
        self.results.heading("attempt", text="Task · #")
        self.results.heading("date", text="Date (UTC)")
        self.results.column("excerpt", width=160, minwidth=85)
        self.results.column("attempt", width=94, minwidth=80, stretch=False)
        self.results.column("date", width=92, minwidth=80, stretch=False)
        self.results.grid(row=2, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(listing, orient="vertical", command=self.results.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        self.results.configure(yscrollcommand=scroll.set)
        self.results.bind("<<TreeviewSelect>>", self.show_selection)
        self.results.bind("<Return>", lambda _: self.open_selection())

        detail = ttk.Frame(self, padding=10)
        detail.grid(row=1, column=1, sticky="nsew", padx=(5, 0))
        detail.columnconfigure(0, weight=1)
        detail.rowconfigure(1, weight=1)
        ttk.Label(detail, text="Saved evidence", style="Heading.TLabel").grid(sticky="w")
        frame, self.detail = text_area(detail, height=5)
        frame.grid(row=1, column=0, sticky="nsew", pady=8)
        self.open_button = ttk.Button(detail, text="Open attempt", command=self.open_selection, state="disabled")
        self.open_button.grid(row=2, column=0, sticky="w")

    def set_scope(self, project, world):
        self.project, self.world = project, world if not project else None
        self.scope.set(f"Project · {project}" if project else f"Spawn world · {world}" if world
                       else "Select a project in Overview or a world in Spawn & Savi.")
        self.refresh()

    def schedule(self, *_):
        self.revision += 1
        if self.debounce is not None:
            self.after_cancel(self.debounce)
        self.debounce = self.after(180, self.refresh)

    def refresh(self):
        if self.debounce is not None:
            self.after_cancel(self.debounce)
            self.debounce = None
        self.revision += 1
        self.render([], "Searching saved history…" if self.project or self.world else "No scope selected")
        if not self.searching and (self.project or self.world):
            self.start_search()

    def start_search(self):
        revision = self.revision
        args = (self.app, self.project, self.world, self.query.get(), self.category.get())
        self.searching = True

        def worker():
            try:
                self.responses.put((revision, search_memory(*args), None))
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                self.responses.put((revision, [], str(error)))

        Thread(target=worker, daemon=True).start()
        self.after(40, self.poll_search)

    def poll_search(self):
        if self.responses.empty():
            self.after(40, self.poll_search)
            return
        self.searching = False
        revision, entries, error = self.responses.get_nowait()
        if revision != self.revision:
            if self.debounce is None and (self.project or self.world):
                self.start_search()
            return
        if error:
            self.render([], f"Could not search saved history. {error}")
        elif len(entries) > RESULT_LIMIT:
            self.render(entries[:RESULT_LIMIT], "Showing the latest 100 matches. Refine your search for older results.")
        else:
            self.render(entries, f"{len(entries)} matching attempts" if entries else "No matching attempts")

    def render(self, entries, status):
        self.entries = entries
        self.results.delete(*self.results.get_children())
        for index, entry in enumerate(entries):
            self.results.insert("", "end", iid=str(index),
                                values=(entry.excerpt, f"{entry.task_id[:8]} · {entry.number}", entry.date[:10]))
        self.status.set(status)
        if entries:
            self.results.selection_set("0")
        self.show_selection()

    def selected(self):
        selected = self.results.selection()
        return self.entries[int(selected[0])] if selected else None

    def show_selection(self, _event=None):
        entry = self.selected()
        self.open_button.configure(state="normal" if entry else "disabled")
        if entry is None:
            self.set_text(self.detail, "Select a matching attempt to inspect its saved evidence.")
            return
        header = (f"Task {entry.task_id}\nAttempt {entry.number} · {entry.stage} · {entry.outcome}\n"
                  f"{entry.date} (UTC)\n\n{entry.excerpt}")
        self.set_text(self.detail, "\n\n".join([header, *(f"{label}\n{value}" for label, value in entry.details)]))

    def open_selection(self):
        entry = self.selected()
        if entry:
            self.open_attempt(entry.task_id, entry.number)
