"""Read picker-visible models from the signed-in Codex CLI."""

from dataclasses import dataclass
import json
import os
from queue import Empty, Queue
import subprocess
from threading import Lock, Thread
from time import monotonic

from .models import model_id
from .runner import resolve_codex


_guard = Lock()
_expires = 0.0
_models = ()
_efforts = {}
_modalities = {}


@dataclass(frozen=True)
class CatalogModel:
    identifier: str
    efforts: tuple[str, ...]
    capabilities: tuple[str, ...] = ("text",)

    def __post_init__(self):
        model_id(self.identifier)


def cached_catalog():
    """Capture one discovery generation for offline decisions. Never refresh."""
    with _guard:
        return tuple(CatalogModel(name, tuple(x for x in supported_efforts(name) if isinstance(x, str)),
                                  _modalities.get(name, ()))
                     for name in cached_models())


def cached_models():
    return _models


def supported_efforts(model):
    # A delegated CLI model may come from the user's own config.
    return _efforts.get(model, ())


def available_models(*, refresh=False):
    global _expires, _models, _efforts, _modalities
    with _guard:
        if refresh or monotonic() >= _expires:
            try:
                _models = read_catalog()
            except (OSError, ValueError, TypeError, Empty, RuntimeError):
                _models = ()
                _efforts = {}
                _modalities = {}
            _expires = monotonic() + (300 if _models else 30)
        return _models


def read_catalog():
    global _efforts, _modalities
    messages = Queue()

    def read_output(stream):
        try:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and "id" in event:
                    messages.put(event)
        finally:
            messages.put(None)

    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("SPAWN_")}
    with subprocess.Popen(
        [resolve_codex(), "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace", env=env,
    ) as process:
        reader = Thread(target=read_output, args=(process.stdout,), daemon=True)
        reader.start()
        deadline = monotonic() + 12

        def send(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        def request(number, method, params):
            send({"id": number, "method": method, "params": params})
            while True:
                event = messages.get(timeout=max(0, deadline - monotonic()))
                if event is None:
                    raise RuntimeError("Codex closed its model catalog.")
                if event.get("id") == number:
                    result = event.get("result")
                    if not isinstance(result, dict):
                        raise ValueError("Codex did not return a model catalog.")
                    return result

        try:
            request(1, "initialize", {"clientInfo": {"name": "astral", "title": "Astral", "version": "1"}})
            send({"method": "initialized", "params": {}})
            models, efforts, modalities, cursor = [], {}, {}, None
            for number in range(2, 12):
                params = {"includeHidden": False, "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                result = request(number, "model/list", params)
                for item in result.get("data", []):
                    if isinstance(item, dict) and not item.get("hidden") and "text" in item.get("inputModalities", ["text"]):
                        identifier = model_id(item.get("model") or item.get("id"))
                        models.append(identifier)
                        inputs = item.get("inputModalities", ["text"])
                        modalities[identifier] = tuple(x for x in inputs if isinstance(x, str))
                        options = item.get("supportedReasoningEfforts") or []
                        efforts[identifier] = tuple(option.get("reasoningEffort") for option in options
                                                    if isinstance(option, dict))
                cursor = result.get("nextCursor")
                if not cursor:
                    _efforts = efforts
                    _modalities = modalities
                    return tuple(dict.fromkeys(models))
            raise ValueError("The Codex model catalog did not finish paging.")
        finally:
            process.kill()
            process.wait()
            reader.join(timeout=1)
