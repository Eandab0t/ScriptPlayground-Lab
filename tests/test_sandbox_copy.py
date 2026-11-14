"""Regression tests for sandbox copying: recursive scrubbing, symlink refusal, env preservation."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import bot_runtime
from scriptplayground.runtime.sandbox import (
    PLACEHOLDER_TOKEN,
    SandboxCopyError,
    copy_workspace,
    ensure_placeholder_tokens,
)

SECRET = "abcdefghijklmnopqrstuvwx.abcdef.abcdefghijklmnopqrstuvwxyz123"


def test_nested_source_files_are_scrubbed(tmp_path):
    nested = tmp_path / "bot" / "cogs"
    nested.mkdir(parents=True)
    (nested / "config.py").write_text(f'DISCORD_TOKEN = "{SECRET}"\n', encoding="utf-8")

    sandbox = tmp_path / "sandbox"
    copy_workspace(tmp_path / "bot", sandbox)

    copied = (sandbox / "cogs" / "config.py").read_text(encoding="utf-8")
    assert SECRET not in copied
    assert PLACEHOLDER_TOKEN in copied


def test_nested_env_files_are_scrubbed(tmp_path):
    nested = tmp_path / "bot" / "config"
    nested.mkdir(parents=True)
    (nested / ".env").write_text(f"TOKEN={SECRET}\nPORT=8123\n", encoding="utf-8")

    sandbox = tmp_path / "sandbox"
    copy_workspace(tmp_path / "bot", sandbox)

    copied = (sandbox / "config" / ".env").read_text(encoding="utf-8")
    assert SECRET not in copied
    assert PLACEHOLDER_TOKEN in copied
    assert "PORT=8123" in copied  # non-token configuration survives


def test_make_sandbox_preserves_non_token_configuration(tmp_path):
    workspace = tmp_path / "bot"
    workspace.mkdir()
    (workspace / "main.py").write_text("import discord\nprint('bot')\n", encoding="utf-8")
    (workspace / ".env").write_text(
        "DATABASE_URL=sqlite:///bot.db\nPORT=8080\nFEATURE_X=true\n"
        f"DISCORD_TOKEN={SECRET}\n",
        encoding="utf-8",
    )

    sandbox = bot_runtime._make_sandbox(workspace, "regr")

    env = (sandbox / ".env").read_text(encoding="utf-8")
    assert "DATABASE_URL=sqlite:///bot.db" in env
    assert "PORT=8080" in env
    assert "FEATURE_X=true" in env
    assert SECRET not in env
    assert f"DISCORD_TOKEN={PLACEHOLDER_TOKEN}" in env
    for key in bot_runtime._TOKEN_KEYS:  # every token key still pinned
        assert f"{key}={PLACEHOLDER_TOKEN}" in env
    assert (sandbox / "main.py").read_text(encoding="utf-8") == "import discord\nprint('bot')\n"


def test_workspace_symlink_is_rejected(tmp_path):
    workspace = tmp_path / "bot"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("do not copy me", encoding="utf-8")
    link = workspace / "outside-link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation unavailable on this platform")

    with pytest.raises(SandboxCopyError, match="symlink"):
        copy_workspace(workspace, tmp_path / "sandbox")
    assert not (tmp_path / "sandbox" / "outside-link.txt").exists()


def test_workspace_symlink_directory_is_rejected(tmp_path):
    workspace = tmp_path / "bot"
    workspace.mkdir()
    (workspace / "main.py").write_text("import discord\nprint('bot')\n", encoding="utf-8")
    outside = tmp_path / "outside-tree"
    outside.mkdir(parents=True)
    (outside / "secret.py").write_text("TOKEN = 'leak-me'\n", encoding="utf-8")
    link = workspace / "linked-dir"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation unavailable on this platform")

    with pytest.raises(SandboxCopyError, match="symlink"):
        copy_workspace(workspace, tmp_path / "sandbox")
    assert not (tmp_path / "sandbox" / "linked-dir").exists()
    assert not (tmp_path / "sandbox" / "linked-dir" / "secret.py").exists()


def test_third_party_credentials_remain_in_sandbox_env(tmp_path):
    """Trust model: only Discord token keys are neutralized. ScriptPlayground
    runs trusted project code and is not a credential sandbox, so unrelated
    secrets (e.g. an OpenAI key the bot genuinely uses) must keep working."""
    workspace = tmp_path / "bot"
    workspace.mkdir()
    (workspace / ".env").write_text(
        "DATABASE_URL=sqlite:///data.db\nPORT=8123\nFEATURE_EXPERIMENTAL=true\n"
        "OPENAI_API_KEY=example-third-party-secret\nDISCORD_TOKEN=live-discord-token\n"
        "BOT_TOKEN=live-second-token\n",
        encoding="utf-8",
    )

    sandbox = bot_runtime._make_sandbox(workspace, "trust")

    env = (sandbox / ".env").read_text(encoding="utf-8")
    assert "DATABASE_URL=sqlite:///data.db" in env
    assert "PORT=8123" in env
    assert "FEATURE_EXPERIMENTAL=true" in env
    assert "OPENAI_API_KEY=example-third-party-secret" in env
    assert "live-discord-token" not in env
    assert "live-second-token" not in env
    assert f"DISCORD_TOKEN={PLACEHOLDER_TOKEN}" in env
    assert f"BOT_TOKEN={PLACEHOLDER_TOKEN}" in env

def test_skipped_directories_are_not_copied(tmp_path):
    workspace = tmp_path / "bot"
    (workspace / ".git").mkdir(parents=True)
    (workspace / ".git" / "config").write_text("x", encoding="utf-8")
    (workspace / "node_modules").mkdir()
    (workspace / "node_modules" / "index.js").write_text("x", encoding="utf-8")
    (workspace / "__pycache__").mkdir()
    (workspace / "__pycache__" / "m.pyc").write_bytes(b"\x00")

    sandbox = tmp_path / "sandbox"
    copy_workspace(workspace, sandbox)

    assert not (sandbox / ".git").exists()
    assert not (sandbox / "node_modules").exists()
    assert not (sandbox / "__pycache__").exists()


def test_binary_files_copy_untouched(tmp_path):
    workspace = tmp_path / "bot"
    workspace.mkdir()
    payload = bytes(range(256)) + b"\xff\xfe not utf8 \x00"
    (workspace / "data.bin").write_bytes(payload)
    (workspace / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    sandbox = tmp_path / "sandbox"
    copy_workspace(workspace, sandbox)

    assert (sandbox / "data.bin").read_bytes() == payload
    assert (sandbox / "logo.png").read_bytes() == b"\x89PNG\r\n\x1a\n"


def test_ensure_placeholder_tokens_appends_missing_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("PORT=9000\n", encoding="utf-8")
    ensure_placeholder_tokens(env)
    text = env.read_text(encoding="utf-8")
    assert "PORT=9000" in text
    for key in ("DISCORD_TOKEN", "BOT_TOKEN", "DISCORD_BOT_TOKEN", "TOKEN"):
        assert f"{key}={PLACEHOLDER_TOKEN}" in text