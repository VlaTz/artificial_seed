"""Settings: defaults < .env file < environment variables < explicit overrides."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

# Old main.py names are accepted too, so the same .env works for both.
_ALIASES = {"LLM_BASE_URL": "base_url", "LLM_API_KEY": "api_key", "LLM_MODEL": "model"}

# model/messages/tools define the cached prefix; max_tokens is part of the window budget (compaction math).
RESERVED_BODY_KEYS = frozenset({"model", "messages", "tools", "tool_choice", "max_tokens", "max_completion_tokens", "stream"})


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env reader (KEY=VALUE lines). Real env vars win."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Settings:
    # --- LLM endpoint (OpenAI-compatible /chat/completions) ---
    base_url: str = "http://localhost:8000/v1"
    api_key: str = "EMPTY"
    model: str = ""
    temperature: float = 0.1
    max_tokens: int = 4096            # completion budget per call (reserved inside the window)
    request_timeout: float = 600.0
    max_retries: int = 5
    extra_body: str = ""              # JSON merged into every request, e.g. {"reasoning": {"effort": "low"}}

    # --- context management ---
    context_window: int = 32768
    compaction: bool = True
    compact_trigger: float = 0.80     # compact when prompt > trigger * (window - max_tokens)
    compact_keep: float = 0.25        # max recent tail kept verbatim (outputs unmasked), fraction of the window
    compact_target: float = 0.5       # after compaction: fixed part + this share of the room up to the threshold
    compaction_strategy: str = "hybrid"  # hybrid: masking, then state + LLM summary if needed | masking: never
                                         # calls the LLM | summary: LLM summary every time (no masking)
    tool_output_max_tokens: int = 2500  # bigger tool outputs are cut, full text goes to a file

    # --- tools ---
    tool_mode: str = "dynamic"        # "dynamic" (catalog + call_tool) | "static" (everything native)
    pinned_tools: str = "bash,read_file,write_file,edit_file"  # always native in dynamic mode
    prefetch_k: int = 5               # tools pre-selected from the user message
    search_k: int = 6
    keep_tools_steps: int = 25        # at compaction, keep schemas of tools used in the last N steps
    embed_base_url: str = ""          # OpenAI-compatible /embeddings; empty = BM25 only
    embed_model: str = ""
    embed_api_key: str = ""

    # --- environment ---
    workdir: str = "."
    skills_dir: str = ""              # default: <repo>/skills
    mcp_config: str = ""              # JSON: {"servers": {"name": {"command": ..., "args": [...]}}}
    shell: str = ""                   # bash executable; auto-detected when empty (host mode only)
    command_timeout: int = 120
    sandbox: str = "docker"           # docker: commands run in an isolated container | none: on this machine
    sandbox_image: str = "harness-sandbox:1"
    sandbox_network: str = "none"     # none = no network inside the sandbox; "bridge" to allow it
    sandbox_memory: str = "2g"
    sandbox_cpus: str = "2"

    # --- budgets / output ---
    max_steps: int = 150
    max_total_tokens: int = 5_000_000
    log_dir: str = "runs"
    verbose: bool = True

    def __post_init__(self) -> None:
        self.extra  # fail at startup, not at the first LLM call
        if self.compaction_strategy not in ("hybrid", "masking", "summary"):
            raise ValueError(f"HARNESS_COMPACTION_STRATEGY должен быть hybrid, masking или summary, а не {self.compaction_strategy!r}")
        if self.sandbox not in ("docker", "none"):
            raise ValueError(f"HARNESS_SANDBOX должен быть docker или none, а не {self.sandbox!r}")

    @property
    def extra(self) -> dict:
        """Provider-specific request fields (reasoning, provider routing...). Cannot replace what the harness controls."""
        if not self.extra_body.strip():
            return {}
        try:
            data = json.loads(self.extra_body)
        except ValueError as e:
            raise ValueError(f"HARNESS_EXTRA_BODY: некорректный JSON: {e}") from None
        if not isinstance(data, dict):
            raise ValueError("HARNESS_EXTRA_BODY должен быть JSON-объектом")
        reserved = sorted(RESERVED_BODY_KEYS & data.keys())
        if reserved:
            raise ValueError(f"HARNESS_EXTRA_BODY не может задавать {reserved}: ими управляет харнесс")
        return data

    @property
    def pinned(self) -> list[str]:
        return [t.strip() for t in self.pinned_tools.split(",") if t.strip()]

    @property
    def compact_threshold(self) -> int:
        return int((self.context_window - self.max_tokens) * self.compact_trigger)

    @classmethod
    def from_env(cls, dotenv: str | Path | None = ".env", **overrides) -> "Settings":
        if dotenv:
            load_dotenv(dotenv)
        values: dict = {}
        for f in fields(cls):
            raw = os.environ.get(f"HARNESS_{f.name.upper()}")
            if raw is None:
                raw = next((os.environ[k] for k, v in _ALIASES.items() if v == f.name and k in os.environ), None)
            if raw is not None:
                values[f.name] = _cast(raw, type(f.default))
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)


def _cast(raw: str, typ: type):
    if typ is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return typ(raw)
