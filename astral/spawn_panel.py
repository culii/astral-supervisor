"""Offline Spawn connections and saved Savi handoffs."""

import json
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import ttk

from .savi import PROMPT_SEPARATOR, lock_in_balance, saved_handoffs
from .spawn import CREDENTIAL, saved_links


UNASSIGNED = "World not recorded"


class SpawnPanel(ttk.Frame):
    def __init__(self, parent, app, open_attempt, update_balance, copy, text_area, set_text):
        super().__init__(parent, style="App.TFrame")
        self.app = app
        self.copy = copy
        self.set_text = set_text
        self.world = tk.StringVar(self)
        self.links, self.handoffs = [], {}
        self.paths = []
        self.prompts = ()
        self.balance = tk.StringVar(self)
        self.link_status = tk.StringVar(self)
        self.brief_status = tk.StringVar(self)
        self.columnconfigure(0, weight=2, uniform="spawn")
        self.columnconfigure(1, weight=3, uniform="spawn")
        self.rowconfigure(1, weight=1)

        header = ttk.Frame(self, padding=12)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        ttk.Label(header, text="World").pack(side="left", padx=(0, 8))
        self.world_picker = ttk.Combobox(header, textvariable=self.world, state="readonly", width=29)
        self.world_picker.pack(side="left")
        self.world_picker.bind("<<ComboboxSelected>>", self.show_world)
        ttk.Button(header, text="Refresh", command=self.refresh).pack(side="right")

        left = ttk.Frame(self, style="App.TFrame")
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 6))
        connections = ttk.Frame(left, padding=12)
        connections.pack(fill="x")
        ttk.Label(connections, text="Spawn connections", style="Heading.TLabel").pack(anchor="w")
        self.connection_list = ttk.Frame(connections)
        self.connection_list.pack(fill="x")
        note = ttk.Label(connections, textvariable=self.link_status, justify="left")
        note.pack(fill="x", pady=(7, 0))
        self.connection_list.bind("<Configure>", lambda event: note.configure(wraplength=event.width))

        resources = ttk.Frame(left, padding=12)
        resources.pack(fill="x", pady=(10, 0))
        ttk.Label(resources, text="Lock-in resources", style="Heading.TLabel").pack(anchor="w")
        balance = ttk.Label(resources, textvariable=self.balance, justify="left")
        balance.pack(fill="x", pady=6)
        resources.bind("<Configure>", lambda event: balance.configure(wraplength=max(1, event.width - 24)))
        ttk.Button(resources, text="Update Lock-ins…", command=lambda: update_balance(self.creator)).pack(anchor="w")

        brief = ttk.Frame(self, padding=12)
        brief.grid(row=1, column=1, sticky="nsew", padx=(6, 0))
        ttk.Label(brief, text="Latest Savi brief", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(brief, textvariable=self.brief_status).pack(anchor="w", pady=(4, 2))
        objective_frame, self.objective = text_area(brief, height=2)
        objective_frame.pack(fill="x")
        self.open_task = ttk.Button(brief, text="Open originating attempt",
                                    command=lambda: open_attempt(self.handoff["task_id"], self.handoff["number"]))
        self.open_task.pack(anchor="w", pady=(4, 6))

        actions = ttk.Frame(brief)
        actions.pack(fill="x")
        self.prompt_picker = ttk.Combobox(actions, state="readonly", width=14)
        self.prompt_picker.pack(side="left")
        self.prompt_picker.bind("<<ComboboxSelected>>", self.show_prompt)
        self.copy_prompt = ttk.Button(actions, text="Copy prompt", command=self.copy_selected_prompt)
        self.copy_prompt.pack(side="left", padx=6)
        prompt_frame, self.prompt = text_area(brief, height=3)
        prompt_frame.pack(fill="both", expand=True, pady=(4, 6))

        ttk.Label(brief, text="Reference images").pack(anchor="w")
        file_list = ttk.Frame(brief)
        file_list.pack(fill="x", pady=(2, 4))
        self.references = ttk.Treeview(file_list, columns=("file", "status"), show="headings",
                                       selectmode="extended", height=2)
        self.references.heading("file", text="File")
        self.references.heading("status", text="Availability")
        self.references.column("file", width=130)
        self.references.column("status", width=98, stretch=False)
        scroll = ttk.Scrollbar(file_list, orient="vertical", command=self.references.yview)
        scroll.pack(side="right", fill="y")
        self.references.configure(yscrollcommand=scroll.set)
        self.references.pack(fill="x")
        self.copy_paths = ttk.Button(brief, text="Copy selected paths", command=self.copy_selected_paths)
        self.copy_paths.pack(anchor="w")

    @property
    def creator(self):
        world = self.world.get()
        return world[1:].split("/", 1)[0] if world.startswith("@") else None

    def refresh(self):
        try:
            self.links = saved_links()
            self.handoffs = saved_handoffs(self.app)
            worlds = list(dict.fromkeys([world for world in self.handoffs if world]
                                        + [link[0] for link in self.links]))
            if None in self.handoffs:
                worlds.append(UNASSIGNED)
            self.world_picker.configure(values=worlds)
            if self.world.get() not in worlds:
                self.world.set(worlds[0] if worlds else "")
            self.show_world()
        except (OSError, sqlite3.Error):
            self.brief_status.set("Could not read saved Spawn or Savi records.")

    def show_world(self, _event=None):
        world = self.world.get()
        for child in self.connection_list.winfo_children():
            child.destroy()
        links = [entry for entry in self.links if entry[0] == world]
        for _, provider, handle, permission, checked in links:
            ttk.Label(self.connection_list, text=f"{provider} · {handle or 'Unknown handle'}").pack(anchor="w", pady=(7, 0))
            timestamp = checked[:19].replace("T", " ") + " UTC" if checked else "Unknown"
            ttk.Label(self.connection_list, text=f"Permission: {permission or 'Unknown'}\n"
                                                f"Last verified: {timestamp}").pack(anchor="w")
        self.link_status.set("Previously verified · Saved offline" if links else
                             "No saved link. Paste a Spawn invite in Overview to connect.")
        balance = lock_in_balance(self.app, self.creator) if self.creator else None
        self.balance.set(f"@{balance.account} · {balance.remaining} remaining\n"
                         f"Source: Creator report\nUpdated: {balance.checked_at[:19].replace('T', ' ')} UTC"
                         if balance else "Remaining: Unknown\nSource: No creator report\nUpdated: Unknown")
        handoff = self.handoff = self.handoffs.get(None if world == UNASSIGNED else world)
        self.brief_status.set("Ready to copy" if handoff else "No prepared brief for this world.")
        self.set_text(self.objective, ("Objective: " + handoff["prompt"]) if handoff else "")
        self.open_task.configure(state="normal" if handoff else "disabled")
        self.prompts = tuple(handoff["final_answer"].split(PROMPT_SEPARATOR)) if handoff else ()
        self.prompt_picker.configure(values=[f"Prompt {i}" for i in range(1, len(self.prompts) + 1)],
                                     state="readonly" if self.prompts else "disabled")
        if self.prompts:
            self.prompt_picker.current(0)
        else:
            self.prompt_picker.set("")
        self.show_prompt()
        raw = handoff["savi_references"] if handoff else None
        try:
            self.paths = [Path(path) for path in json.loads(raw) if isinstance(path, str)
                          and path and not CREDENTIAL.search(path)] if raw else []
        except (TypeError, ValueError):
            self.paths = []
        self.show_references()

    def show_prompt(self, _event=None):
        index = self.prompt_picker.current()
        self.set_text(self.prompt, self.prompts[index] if index >= 0 else "")
        self.copy_prompt.configure(state="normal" if index >= 0 else "disabled")

    def copy_selected_prompt(self):
        index = self.prompt_picker.current()
        if index >= 0:
            self.copy(self.prompts[index], f"Savi prompt {index + 1} copied. Paste it in Savi chat.")

    def show_references(self):
        self.references.delete(*self.references.get_children())
        for index, path in enumerate(self.paths):
            self.references.insert("", "end", iid=str(index),
                                   values=(path.name, "Available" if path.is_file() else "Missing"))
        if not self.paths:
            self.references.insert("", "end", iid="empty", values=("No saved paths", ""))
        self.copy_paths.configure(state="normal" if self.paths else "disabled")

    def copy_selected_paths(self):
        paths = [self.paths[int(item)] for item in self.references.selection() if item != "empty"]
        available = [path for path in paths if path.is_file()]
        if available:
            self.copy(" ".join(f'"{path}"' for path in available), "Available reference paths copied.")
        elif paths:
            self.copy(None, "The selected reference files are missing.")
        else:
            self.copy(None, "Select the reference images to copy.")
        self.show_references()
