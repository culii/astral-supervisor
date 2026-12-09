"""Execution preferences and their saved routing behavior."""

import tkinter as tk
from tkinter import ttk

from .codex_catalog import cached_models
from .providers import PROVIDERS
from .settings import execution_preview, load_execution, save_execution


class SettingsPanel(ttk.Frame):
    def __init__(self, parent, app, changed, refresh_catalog=None):
        super().__init__(parent, style="App.TFrame")
        self.app, self.changed = app, changed
        self.provider = tk.StringVar(self)
        self.supervisor_model = tk.StringVar(self)
        self.everyday = tk.StringVar(self)
        self.stronger = tk.StringVar(self)
        self.effective = tk.StringVar(self)
        self.message = tk.StringVar(self)
        self.columnconfigure(0, weight=1, uniform="settings")
        self.columnconfigure(1, weight=1, uniform="settings")
        self.rowconfigure(0, weight=1)
        form = ttk.Frame(self, padding=16)
        form.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        form.columnconfigure(0, weight=1)
        self.pickers = {}
        ttk.Label(form, text="Supervisor", style="Heading.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(form, text="Codex workers", style="Heading.TLabel").grid(row=6, column=0, sticky="w", pady=(10, 0))
        for row, label, variable, choices in (
            (2, "Provider", self.provider, tuple(PROVIDERS)),
            (4, "Model (blank for provider default)", self.supervisor_model, None),
            (7, "Everyday worker", self.everyday, None),
            (9, "Stronger worker", self.stronger, None),
        ):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=(5, 2))
            picker = ttk.Combobox(form, textvariable=variable, values=choices or (),
                                  state="readonly" if choices else "normal")
            picker.grid(row=row + 1, column=0, sticky="ew")
            self.pickers[str(variable)] = picker
        for row, detail in (
            (1, "Handles review and difficult inspection. Focused Codex inspection can use the everyday worker when the supervisor model is blank."),
            (11, "Everyday covers direct edits and brief drafting. Stronger applies to CLI run --complex."),
        ):
            label = ttk.Label(form, text=detail, wraplength=260, justify="left")
            label.grid(row=row, column=0, sticky="ew", pady=(4, 0))
            label.bind("<Configure>", lambda event, widget=label: widget.configure(wraplength=event.width))
        self.everyday_picker = self.pickers[str(self.everyday)]
        self.stronger_picker = self.pickers[str(self.stronger)]
        self.provider.trace_add("write", lambda *_: self.refresh_choices())
        self.catalog_status = tk.StringVar(self)
        ttk.Label(form, textvariable=self.catalog_status, wraplength=260).grid(row=12, column=0, sticky="w", pady=(8, 4))
        ttk.Button(form, text="Refresh available models", command=refresh_catalog,
                   state="normal" if refresh_catalog else "disabled").grid(row=13, column=0, sticky="w")
        saved = ttk.Frame(self, padding=16)
        saved.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        ttk.Label(saved, text="What Astral would choose", style="Heading.TLabel").pack(anchor="w")
        explanation = ttk.Label(saved, textvariable=self.effective, justify="left")
        explanation.pack(fill="x", pady=(10, 0))
        saved.bind("<Configure>", lambda event: explanation.configure(wraplength=max(1, event.width - 32)))
        actions = ttk.Frame(self, padding=12)
        actions.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.save_button = ttk.Button(actions, text="Save changes", style="Submit.TButton", command=self.save)
        self.save_button.pack(side="left")
        ttk.Button(actions, text="Discard unsaved edits", command=self.discard).pack(side="left", padx=8)
        feedback = ttk.Label(self, textvariable=self.message, justify="left")
        feedback.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.bind("<Configure>", lambda event: feedback.configure(wraplength=max(1, event.width - 16)))
        self.discard()

    def refresh(self):
        self.refresh_choices()
        try:
            supervisor, models = load_execution(self.app)
        except (OSError, ValueError) as error:
            self.effective.set(f"Could not read saved settings. {error}")
            return None
        self.effective.set(execution_preview(supervisor, models, cached_models()))
        return supervisor, models

    def refresh_choices(self):
        models = cached_models()
        for variable in (self.supervisor_model, self.everyday, self.stronger):
            choices = models if variable is not self.supervisor_model or self.provider.get() == "codex" else ()
            self.pickers[str(variable)].configure(values=tuple(dict.fromkeys(("", *choices, *([variable.get()] if variable.get() else [])))))
        if hasattr(self, "catalog_status"):
            self.catalog_status.set(f"{len(models)} discovered Codex models. Blank clears a preference."
                                    if models else "No model catalog loaded. Refresh discovery or type a verified model ID. Blank clears a preference.")

    def discard(self):
        saved = self.refresh()
        if saved:
            supervisor, models = saved
            self.provider.set(supervisor.provider)
            self.supervisor_model.set(supervisor.model or "")
            self.everyday.set(models[0] or "")
            self.stronger.set(models[1] or "")
            self.message.set("Showing saved preferences.")

    def save(self):
        try:
            save_execution(self.app, self.provider.get(), self.supervisor_model.get(),
                           self.everyday.get(), self.stronger.get())
        except (OSError, ValueError) as error:
            self.message.set(f"Could not save settings. {error}")
            self.refresh()
            return
        self.changed()
        self.discard()
        self.message.set("Saved for future tasks. A retry normally reuses the saved attempt’s model.")
