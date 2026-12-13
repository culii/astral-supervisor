"""Offline Spawn connections and saved Savi handoffs."""

from collections import OrderedDict
import os
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import subprocess
from threading import Thread
import tkinter as tk
from tkinter import ttk

from .savi import PROMPT_SEPARATOR, available_prompt, handoff_image_paths, lock_in_balance, saved_handoffs
from .image_clipboard import open_image_preview, preview_image, windows_image
from .spawn import CREDENTIAL, saved_links
from .savi_assets import image_assignment, image_prompt_numbers, image_purpose
from .plans import get_plan


UNASSIGNED = "World not recorded"


class SpawnPanel(ttk.Frame):
    def __init__(self, parent, app, open_attempt, update_balance, copy, text_area, set_text,
                 *, copy_reference, selected_world=None, select_world=lambda world: None):
        super().__init__(parent, style="App.TFrame")
        self.app = app
        self.copy = copy
        self.copy_reference = copy_reference
        self.copying_image = False
        self.set_text = set_text
        self.world = tk.StringVar(self, selected_world or "")
        self.select_world = select_world
        self.links, self.handoffs = [], {}
        self.paths = []
        self.prompts = ()
        self.balance = tk.StringVar(self)
        self.link_status = tk.StringVar(self)
        self.brief_status = tk.StringVar(self)
        self.columnconfigure(0, weight=1, uniform="spawn")
        self.columnconfigure(1, weight=2, uniform="spawn")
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
        self.open_task.pack(anchor="e", pady=(4, 6))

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
        self.preview = ttk.Label(file_list, text="Select an image")
        self.preview.pack(side="right", padx=(8, 0))
        self.preview.bind("<Double-1>", self.open_preview)
        self.preview_photo = None
        self.preview_path = None
        self.preview_key = None
        self.preview_loading = None
        self.preview_cache = OrderedDict()
        self.preview_results = Queue()
        self.preview_job = None
        self.bind("<Destroy>", self.cancel_preview_poll, add="+")
        files = ttk.Frame(file_list)
        files.pack(side="left", fill="x", expand=True)
        self.references = ttk.Treeview(files, columns=("file", "status", "prompts"), show="headings",
                                       selectmode="browse", height=3)
        self.references.heading("file", text="File")
        self.references.heading("status", text="Availability")
        self.references.column("file", width=90, minwidth=60)
        self.references.column("status", width=74, stretch=False)
        self.references.heading("prompts", text="Attach to")
        self.references.column("prompts", width=80, minwidth=60, stretch=False)
        scroll = ttk.Scrollbar(files, orient="vertical", command=self.references.yview)
        scroll.pack(side="right", fill="y")
        self.references.configure(yscrollcommand=scroll.set)
        self.references.pack(fill="x")
        self.references.bind("<<TreeviewSelect>>", self.show_preview)
        self.references.bind("<Double-1>", self.open_preview)
        self.copy_image = ttk.Button(brief, text="Copy image", command=self.copy_selected_image)
        self.copy_image.pack(anchor="w")
        self.purpose = ttk.Label(brief, justify="left")
        self.purpose.pack(fill="x", pady=(2, 0))
        brief.bind("<Configure>", lambda event: self.purpose.configure(wraplength=max(1, event.width - 24)))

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

    def show_handoff(self, attempt, objective):
        """Open the requested saved brief even when the world has a newer handoff."""
        self.world.set(attempt["savi_world"] or UNASSIGNED)
        self.show_world(handoff={**dict(attempt), "prompt": objective})

    def show_world(self, _event=None, *, handoff=None):
        world = self.world.get()
        if _event is not None and world.startswith("@"):
            self.select_world(world)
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
        self.balance.set(f"@{balance.account} · {balance.remaining} last reported\n"
                         f"Source: {balance.source}\nUpdated: {balance.checked_at[:19].replace('T', ' ')} UTC"
                         + (" · Refresh before use" if balance.remaining and not balance.fresh else "")
                         if balance else "Remaining: Unknown\nSource: No creator report\nUpdated: Unknown")
        if handoff is None:
            handoff = self.handoffs.get(None if world == UNASSIGNED else world)
        self.handoff = handoff
        self.attachments = handoff["savi_attachments"] if handoff else None
        ready = handoff is not None and handoff["outcome"] == "handoff_recommended"
        self.brief_status.set("Draft ready to copy · Delivery unconfirmed" if ready else
                             "Brief generation failed · Open originating attempt" if handoff else
                             "No prepared brief for this world.")
        if ready and (plan := get_plan(self.app, handoff["task_id"])):
            build = next((p for p in plan.phases if p.handoff and p.handoff.attempt == handoff["number"]), None)
            if build and build.status == "completed":
                self.brief_status.set(build.handoff.message)
            elif build and build.handoff.started is not None:
                self.brief_status.set("Monitoring dev · Open task for details" if build.handoff.next_poll
                                      else "Monitoring off · Open task for details")
        self.set_text(self.objective, ("Objective: " + handoff["prompt"]) if handoff else "")
        self.open_task.configure(state="normal" if handoff else "disabled")
        self.prompts = tuple(handoff["final_answer"].split(PROMPT_SEPARATOR)) if ready else ()
        self.prompt_picker.configure(values=[f"Prompt {i}" for i in range(1, len(self.prompts) + 1)],
                                     state="readonly" if self.prompts else "disabled")
        if self.prompts:
            self.prompt_picker.current(0)
        else:
            self.prompt_picker.set("")
        self.show_prompt()
        try:
            self.paths = [Path(path) for path in handoff_image_paths(handoff)
                          if isinstance(path, str) and path and not CREDENTIAL.search(path)] if ready else []
        except (TypeError, ValueError):
            self.paths = []
        self.show_references()

    def show_prompt(self, _event=None):
        index = self.prompt_picker.current()
        self.set_text(self.prompt, self.prompt_text(index) if index >= 0 else "")
        self.copy_prompt.configure(state="normal" if index >= 0 else "disabled")
        if _event is not None:
            for image_index, path in enumerate(self.paths):
                if index + 1 in (image_prompt_numbers(self.attachments, path) or []):
                    self.references.selection_set(str(image_index))
                    self.references.see(str(image_index))
                    break

    def copy_selected_prompt(self):
        index = self.prompt_picker.current()
        if index >= 0:
            self.copy(self.prompt_text(index),
                      f"Savi prompt {index + 1} copied. Paste it in Savi chat.")

    def prompt_text(self, index):
        return available_prompt(self.app, self.prompts[index], self.world.get(), self.handoff["user_feedback"])

    def show_references(self):
        previous = self.preview_path
        self.references.delete(*self.references.get_children())
        for index, path in enumerate(self.paths):
            self.references.insert("", "end", iid=str(index),
                                   values=(path.name, "Available" if path.is_file() else "Missing",
                                           image_assignment(self.attachments, path).replace("Assignment unreported", "Unreported")))
        if not self.paths:
            self.references.insert("", "end", iid="empty", values=("No saved paths", ""))
        first = next((str(index) for index, path in enumerate(self.paths)
                      if path == previous and path.is_file()), None)
        if first is None:
            first = next((str(index) for index, path in enumerate(self.paths) if path.is_file()), None)
        if first is not None:
            self.references.selection_set(first)
        self.show_preview()

    def selected_path(self):
        selected = self.references.selection()
        return self.paths[int(selected[0])] if selected and selected[0] != "empty" else None

    def show_preview(self, _event=None):
        path = self.selected_path()
        self.purpose.configure(text=image_purpose(self.attachments, path) if path else "")
        try:
            info = path.stat() if path and path.is_file() else None
        except OSError:
            info = None
        self.preview_path = path if info else None
        self.copy_image.configure(state="normal" if info and not self.copying_image else "disabled")
        if info is None:
            self.preview_key = None
            if path:
                self.references.set(self.references.selection()[0], "status", "Missing")
            self.set_preview(None, "Image missing" if path else "Select an image")
            return
        key = self.preview_key = (path, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if key in self.preview_cache:
            self.preview_cache.move_to_end(key)
            self.set_preview(self.preview_cache[key])
        elif os.name == "nt":
            self.set_preview(None, "Loading preview…")
            self.load_preview()
        else:
            try:
                self.set_preview(preview_image(self, path, 104, 74))
            except (tk.TclError, OSError):
                self.set_preview(None)

    def set_preview(self, photo, message="Preview unavailable"):
        self.preview_photo = photo
        self.preview.configure(image=photo or "", text="" if photo else message)

    def load_preview(self):
        if self.preview_key is None or self.preview_loading is not None:
            return
        key = self.preview_loading = self.preview_key
        results = self.preview_results

        def decode():
            try:
                data = windows_image(key[0], "preview", 104, 74)
            except (OSError, subprocess.SubprocessError):
                data = None
            results.put((key, data))

        Thread(target=decode, daemon=True).start()
        self.preview_job = self.after(25, self.poll_preview)

    def poll_preview(self):
        try:
            key, data = self.preview_results.get_nowait()
        except Empty:
            self.preview_job = self.after(25, self.poll_preview)
            return
        self.preview_job = self.preview_loading = None
        if data:
            try:
                self.preview_cache[key] = tk.PhotoImage(master=self, data=data, format="png")
            except tk.TclError:
                pass
            if len(self.preview_cache) > 8:
                self.preview_cache.popitem(last=False)
        if key == self.preview_key:
            self.set_preview(self.preview_cache.get(key))
        elif self.preview_key is not None and self.preview_key not in self.preview_cache:
            self.load_preview()

    def cancel_preview_poll(self, event):
        if event.widget is self and self.preview_job is not None:
            self.after_cancel(self.preview_job)
            self.preview_job = None

    def open_preview(self, event=None):
        if event and event.widget is self.references:
            row = self.references.identify_row(event.y)
            if not row or row == "empty":
                return
            self.references.selection_set(row)
        path = self.selected_path() if event and event.widget is self.references else self.preview_path
        if path is None or not path.is_file():
            return
        try:
            return open_image_preview(self, path)
        except (tk.TclError, OSError, subprocess.SubprocessError):
            self.copy(None, "Could not open that image.")
            return

    def copy_selected_image(self):
        path = self.selected_path()
        if path and path.is_file():
            self.copy_reference(path, f"Copied {path.name}. {image_assignment(self.attachments, path)}.")
        else:
            self.copy(None, "Could not copy the selected image.")
            self.show_preview()

    def set_copying_image(self, copying):
        self.copying_image = copying
        path = self.selected_path()
        self.copy_image.configure(text="Copying…" if copying else "Copy image",
                                  state="normal" if not copying and path and path.is_file() else "disabled")
