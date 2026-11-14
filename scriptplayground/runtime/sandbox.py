"""Workspace sandbox isolation: recursive copy with token scrubbing.

Every textual file at every depth is scrubbed; symlinks are refused so a
workspace cannot pull files from outside itself into the sandbox; the
project's non-secret ``.env`` configuration is preserved while Discord
token values are guaranteed to hold only the simulator placeholder.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

PLACEHOLDER_TOKEN = "offline-simulated-token"
TOKEN_KEYS = ("DISCORD_TOKEN", "BOT_TOKEN", "DISCORD_BOT_TOKEN", "TOKEN")
SECRET_NAMES = {".env"}
# Source-ish text files get the token scrub; binaries (.db, images) copy as-is.
TEXT_SUFFIXES = {".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".json", ".txt", ".md",
                 ".yaml", ".yml", ".toml", ".cfg", ".ini", ".sh", ".bat", ".ps1",
                 ".html", ".css", ".env", ".example"}
SKIP_DIRS = {"__pycache__", ".git", "node_modules", "browser-profile", ".venv", "venv", "backups"}


class SandboxCopyError(RuntimeError):
    """A workspace cannot be copied safely (e.g. it contains symlinks)."""


def scrub_secret_text(text: str) -> str:
    """Neutralize token values while keeping the surrounding syntax valid."""
    keys = "|".join(TOKEN_KEYS)
    placeholder = PLACEHOLDER_TOKEN
    # 1) Whole-line `KEY: = "value"` — keep the quote style so Python/JSON/YAML stay parseable.
    text = re.sub(
        rf"(?m)^(\s*(?:{keys})\b\s*[:=]\s*)([\"'])[^\"']*\2",
        lambda m: m.group(1) + m.group(2) + placeholder + m.group(2),
        text,
    )
    # 2) Whole-line bare literal (.env style): KEY=value — but never rewrite
    # code like `TOKEN = os.getenv("DISCORD_TOKEN")`; only simple literals.
    text = re.sub(
        rf"(?m)^(\s*(?:{keys})\b\s*[:=])\s*[\w.\-+/]{{4,}}\s*$",
        r"\1 " + placeholder,
        text,
    )
    # 3) Inline quoted assignment anywhere: os.environ.setdefault("TOKEN", "…"), {"TOKEN": "…"}
    text = re.sub(
        rf"\b((?:{keys})\b)\s*([:=])\s*([\"'])[^\"']{{10,}}\3",
        lambda m: m.group(1) + m.group(2) + m.group(3) + placeholder + m.group(3),
        text,
    )
    return text


def _looks_textual(name: str) -> bool:
    return name in SECRET_NAMES or name.startswith(".") or Path(name).suffix.lower() in TEXT_SUFFIXES


def _copy_file(source: Path, target: Path) -> None:
    if _looks_textual(source.name):
        try:
            target.write_text(scrub_secret_text(source.read_text(encoding="utf-8")), encoding="utf-8")
            return
        except (OSError, UnicodeDecodeError):
            pass  # binary-ish despite the name: copy untouched below
    shutil.copy2(source, target, follow_symlinks=False)


def copy_workspace(source: Path, destination: Path) -> None:
    """Recursively copy a workspace into its sandbox.

    Skips cache/dependency directories, refuses symlinks (fail closed), and
    scrubs Discord token literals in every textual file at every depth.
    """
    destination.mkdir(parents=True, exist_ok=True)
    for root, dir_names, file_names in os.walk(source, topdown=True, followlinks=False):
        root_path = Path(root)
        relative = root_path.relative_to(source)
        target_root = destination / relative
        target_root.mkdir(parents=True, exist_ok=True)

        kept_dirs: list[str] = []
        for name in dir_names:
            if name in SKIP_DIRS:
                continue
            if (root_path / name).is_symlink():
                raise SandboxCopyError(
                    f"workspace contains an unsupported symlink directory: {relative / name}"
                )
            kept_dirs.append(name)
        dir_names[:] = kept_dirs

        for name in file_names:
            if name.endswith(".pyc"):
                continue
            if (root_path / name).is_symlink():
                raise SandboxCopyError(
                    f"workspace contains an unsupported symlink file: {relative / name}"
                )
            _copy_file(root_path / name, target_root / name)


_ENV_ASSIGNMENT = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*)$")


def ensure_placeholder_tokens(env_path: Path) -> None:
    """Preserve the project's .env configuration; pin token keys to the placeholder."""
    original = ""
    if env_path.is_file():
        original = env_path.read_text(encoding="utf-8")

    output: list[str] = []
    seen: set[str] = set()
    for line in original.splitlines():
        match = _ENV_ASSIGNMENT.match(line)
        if match and match.group(2) in TOKEN_KEYS:
            seen.add(match.group(2))
            output.append(f"{match.group(1)}{match.group(2)}={PLACEHOLDER_TOKEN}")
        else:
            output.append(line)
    for key in TOKEN_KEYS:
        if key not in seen:
            output.append(f"{key}={PLACEHOLDER_TOKEN}")
    env_path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
