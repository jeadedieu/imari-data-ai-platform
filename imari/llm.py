"""
Language models behind one small interface, so the rest of the code never depends on a vendor.

  claude      the Claude Code CLI in headless mode (`claude -p`), logged in with YOUR Claude plan:
              no API key, no extra cost. Runs with every tool disabled (`--tools ""`), so the model
              can only write text, from an empty temporary folder so no project settings load.
              (Not `--bare`: bare mode skips the subscription login and needs an API key.)
  ollama      a local open model through Ollama's HTTP API (http://localhost:11434)
  extractive  no model at all: returns the source sentences that best match the question. Used
              in tests and CI, and a useful baseline: an LLM must beat it to be worth its cost.

Every call returns text plus the facts needed for evaluation: model, latency, estimated cost.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from imari import config


class LLMError(RuntimeError):
    pass


@dataclass
class Completion:
    text: str
    model: str
    latency_ms: float
    cost_usd: float | None = None      # an estimate; on a subscription plan nothing is billed per call


def find_claude() -> str | None:
    """The Claude Code command: CLAUDE_BIN if set, else PATH, else the native installer's and npm's usual
    folders (a terminal opened before the installer changed PATH won't have it on PATH yet)."""
    if config.CLAUDE_BIN:
        return config.CLAUDE_BIN if Path(config.CLAUDE_BIN).is_file() else None
    found = shutil.which("claude")                  # finds claude.exe / claude.cmd on Windows too
    if found:
        return found
    home = Path.home()
    for c in (home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude",
              home / "AppData" / "Roaming" / "npm" / "claude.cmd", home / ".npm-global" / "bin" / "claude"):
        if c.is_file():
            return str(c)
    return None


class ClaudeCLI:
    name = "claude"

    def __init__(self, model: str | None = None, timeout: int = 180):
        self.model = model or config.CLAUDE_MODEL
        self.timeout = timeout
        self.exe = find_claude()

    def complete(self, system: str, prompt: str) -> Completion:
        if not self.exe:
            raise LLMError("the 'claude' command was not found (looked on PATH and in the usual install folders): "
                           "set CLAUDE_BIN in .env to the full path of claude.exe, or set LLM_PROVIDER=ollama or "
                           "extractive")
        cmd = [self.exe, "-p", "Answer using only the material provided on standard input.",
               "--output-format", "json", "--model", self.model, "--tools", "", "--max-turns", "1",
               "--system-prompt", system, "--no-session-persistence", "--strict-mcp-config"]
        started = time.perf_counter()
        with tempfile.TemporaryDirectory() as empty:
            try:
                run = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                                     timeout=self.timeout, cwd=empty)
            except subprocess.TimeoutExpired as exc:
                raise LLMError(f"claude did not answer within {self.timeout}s") from exc
        try:
            out = json.loads(run.stdout)
        except json.JSONDecodeError as exc:
            raise LLMError(f"claude failed (exit {run.returncode}): {(run.stderr or run.stdout)[:300]}") from exc
        if run.returncode != 0 or out.get("is_error"):
            raise LLMError(f"claude reported an error: {str(out.get('result'))[:300]}")
        return Completion(out.get("result", ""), f"claude:{self.model}",
                          (time.perf_counter() - started) * 1000, out.get("total_cost_usd"))


class Ollama:
    name = "ollama"

    def __init__(self, model: str | None = None, url: str | None = None, timeout: int = 300, json_mode: bool = False):
        self.model, self.url, self.timeout = model or config.OLLAMA_MODEL, url or config.OLLAMA_URL, timeout
        self.json_mode = json_mode          # the agent asks for JSON output (Ollama "format": "json")

    def complete(self, system: str, prompt: str) -> Completion:
        started = time.perf_counter()
        try:
            r = requests.post(f"{self.url}/api/chat", timeout=self.timeout, json={
                "model": self.model, "stream": False, "options": {"temperature": 0},
                **({"format": "json"} if self.json_mode else {}),
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]})
            r.raise_for_status()
        except requests.RequestException as exc:
            raise LLMError(f"Ollama not reachable at {self.url} ({type(exc).__name__}): is it running, and "
                           f"has 'ollama pull {self.model}' been done?") from exc
        return Completion(r.json()["message"]["content"], f"ollama:{self.model}",
                          (time.perf_counter() - started) * 1000, 0.0)


def get(provider: str | None = None):
    """The configured model. 'extractive' returns None: callers then answer without an LLM."""
    provider = provider or config.LLM_PROVIDER
    if provider == "claude":
        return ClaudeCLI()
    if provider == "ollama":
        return Ollama()
    if provider == "extractive":
        return None
    raise LLMError(f"unknown LLM_PROVIDER {provider!r}: use claude, ollama or extractive")
