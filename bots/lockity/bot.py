"""Lockity: temporary password-protected file drops.

ScriptPlayground Script Mode bot. Run it from the editor or connect bots/lockity.

Commands:
    /upload <file>            opens a password modal, then replies ephemerally
    /download <id> <password> ephemeral reply with the file attached when it matches
    !upload <password>       Script Mode fallback with one composer upload attached

Files are deleted 600 seconds after upload (override with LOCKITY_TTL_SECONDS).
Nothing here logs or repeats the password.
"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import discord

DATA_DIR = Path(__file__).resolve().parent / "data"

DEFAULT_TTL_SECONDS = 600
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # Discord's normal attachment limit
ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L lookalikes
ID_LENGTH = 6
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
HASH_BYTES = 32

REFUSAL = "Refused. That lock id and password do not open a file."
UPLOAD_USAGE = "Usage: `!upload <password>` with one uploaded file attached."
EMPTY_UPLOAD_REFUSAL = "Refused. The file is empty. Nothing was stored."
OVERSIZE_UPLOAD_REFUSAL = (
    f"Refused. The file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB. Nothing was stored."
)


def ttl_from_env(environ=None) -> float:
    """Expiry interval in seconds: LOCKITY_TTL_SECONDS if valid, else 600."""
    env = os.environ if environ is None else environ
    raw = str(env.get("LOCKITY_TTL_SECONDS", "")).strip()
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_TTL_SECONDS)
    if not math.isfinite(value) or value <= 0:
        return float(DEFAULT_TTL_SECONDS)
    return value


def cleanup_interval(ttl: float) -> float:
    """How often the sweep runs: fast enough for short test intervals."""
    return max(0.2, min(2.0, ttl / 4))


def generate_lock_id(existing=()) -> str:
    """Six uppercase letters/digits without lookalike characters."""
    taken = set(existing)
    for _ in range(1000):
        candidate = "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))
        if candidate not in taken:
            return candidate
    raise RuntimeError("could not allocate a free lock id")


def hash_password(password: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    """Return (salt, digest) using scrypt with a random salt."""
    if salt is None:
        salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=HASH_BYTES
    )
    return salt, digest


def verify_password(password: str, salt_hex: str, digest_hex: str) -> bool:
    """Constant-time check of a password against the stored salt and hash."""
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    _, actual = hash_password(password, salt)
    return hmac.compare_digest(actual, expected)


def sanitize_filename(name) -> str:
    """Keep only a safe display name; never a path."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch.isprintable()).strip().strip(".").strip()
    base = re.sub(r"\s+", " ", base)[:100]
    return base or "file"


def normalize_lock_id(value) -> str:
    return str(value or "").strip().upper()


def attachment_bytes(attachment) -> bytes | None:
    """Bytes of a ScriptPlayground composer attachment, or None if not inlined."""
    if not isinstance(attachment, dict):
        return None
    data_uri = attachment.get("data_uri")
    if not isinstance(data_uri, str) or "," not in data_uri:
        return None
    header, payload = data_uri.split(",", 1)
    if ";base64" not in header:
        return None
    try:
        return base64.b64decode(payload, validate=True)
    except ValueError:
        return None


def format_expiry(expires_at: float) -> str:
    return datetime.fromtimestamp(expires_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def upload_refusal(size: int) -> str | None:
    """Return a clear refusal for empty or oversized content, else None."""
    if size <= 0:
        return EMPTY_UPLOAD_REFUSAL
    if size > MAX_UPLOAD_BYTES:
        return OVERSIZE_UPLOAD_REFUSAL
    return None


def upload_receipt(record: dict, ttl: float) -> str:
    minutes = max(1, math.ceil(ttl / 60))
    return (
        f"Lock `{record['id']}` created for `{record['filename']}`.\n"
        f"Expires at {format_expiry(record['expires_at'])} "
        f"(in {minutes} minute{'s' if minutes != 1 else ''})."
    )


async def load_upload(file) -> tuple[str, bytes | None, str | None]:
    """Return (filename, bytes, refusal) for a real attachment or a Script Mode filename."""
    if isinstance(file, discord.Attachment):
        name = sanitize_filename(getattr(file, "filename", "file"))
        size = getattr(file, "size", None)
        if isinstance(size, int):
            refusal = upload_refusal(size)
            if refusal:
                return name, None, refusal
        try:
            data = await file.read()
        except Exception:  # noqa: BLE001 - attachment download failure becomes a refusal
            return name, None, "Refused. The file could not be read. Nothing was stored."
        refusal = upload_refusal(len(data))
        if refusal:
            return name, None, refusal
        return name, data, None
    if isinstance(file, str):
        # Script Mode passes an attachment option as its raw filename string.
        # Resolve it against the playground's staged uploads so the slash command
        # and modal can be walked in the UI; real Discord never enters this branch.
        session = globals().get("Session")
        uploads = getattr(session, "uploads", None) or []
        entry = next((item for item in uploads if item.get("name") == file), None)
        name = sanitize_filename(file)
        if entry is None:
            return name, None, f"Refused. `{name}` is not a staged playground upload. Nothing was stored."
        size = entry.get("size")
        if isinstance(size, int):
            refusal = upload_refusal(size)
            if refusal:
                return name, None, refusal
        data = attachment_bytes(entry)
        if data is None:
            return name, None, (
                f"Refused. `{name}` has no inline bytes in this playground. Nothing was stored."
            )
        refusal = upload_refusal(len(data))
        if refusal:
            return name, None, refusal
        return name, data, None
    return "file", None, "Refused. No file was attached. Nothing was stored."


class LockStore:
    """Records and files under ``data_dir``; on-disk name is derived from the lock id."""

    def __init__(self, data_dir=DATA_DIR, ttl: float | None = None, clock=time.time):
        self.data_dir = Path(data_dir)
        self.files_dir = self.data_dir / "files"
        self.records_file = self.data_dir / "records.json"
        self.ttl = ttl_from_env() if ttl is None else float(ttl)
        self.clock = clock
        self.records: dict[str, dict] = {}

    def _file_path(self, lock_id: str) -> Path:
        return self.files_dir / f"{lock_id}.bin"

    def _remove(self, lock_id: str) -> None:
        self.records.pop(lock_id, None)
        self._file_path(lock_id).unlink(missing_ok=True)

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.records_file.with_name(self.records_file.name + ".tmp")
        tmp.write_text(json.dumps(self.records, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.records_file)

    def purge_expired(self) -> int:
        """Delete every expired record and file. Returns how many were removed."""
        now = self.clock()
        expired = [lid for lid, rec in self.records.items() if rec["expires_at"] <= now]
        for lock_id in expired:
            self._remove(lock_id)
        if expired:
            self.save()
        return len(expired)

    def load(self) -> int:
        """Load saved records, delete anything expired, and return the removed count."""
        self.records = {}
        if self.records_file.is_file():
            try:
                data = json.loads(self.records_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if isinstance(data, dict):
                for lock_id, rec in data.items():
                    if (
                        isinstance(rec, dict)
                        and all(k in rec for k in ("filename", "salt", "hash", "expires_at"))
                        and isinstance(rec.get("salt"), str)
                        and isinstance(rec.get("hash"), str)
                    ):
                        self.records[str(lock_id)] = rec
        return self.purge_expired()

    def create(self, filename: str, data: bytes, password: str) -> dict:
        if not password:
            raise ValueError("password is required")
        lock_id = generate_lock_id(self.records)
        salt, digest = hash_password(password)
        now = self.clock()
        record = {
            "filename": sanitize_filename(filename),
            "salt": salt.hex(),
            "hash": digest.hex(),
            "created_at": now,
            "expires_at": now + self.ttl,
        }
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._file_path(lock_id).write_bytes(data)
        self.records[lock_id] = record
        try:
            self.save()
        except OSError:
            self._remove(lock_id)
            raise
        return {"id": lock_id, **record}

    def download(self, lock_id, password: str) -> dict | None:
        """Return file bytes and time left, or None for any failure. Never leaks which part failed."""
        key = normalize_lock_id(lock_id)
        record = self.records.get(key)
        if record is None:
            return None
        now = self.clock()
        if record["expires_at"] <= now:
            # Expired even if the cleanup sweep has not reached it yet.
            self._remove(key)
            self.save()
            return None
        if not password or not verify_password(password, record["salt"], record["hash"]):
            return None
        path = self._file_path(key)
        try:
            data = path.read_bytes()
        except OSError:
            return None
        return {
            "id": key,
            "filename": record["filename"],
            "data": data,
            "remaining": max(0.0, record["expires_at"] - now),
        }


store = LockStore(ttl=ttl_from_env())


async def _reply_private(message, content: str, **kwargs):
    # ScriptPlayground's mock channel honours ephemeral_user_id; a prefix reply has
    # no interaction, so real Discord would show this publicly instead.
    return await message.channel.send(
        content, ephemeral=True, ephemeral_user_id=message.author.id, **kwargs
    )


async def main():
    removed = store.load()
    interval = cleanup_interval(store.ttl)
    print(
        f"Lockity ready: {len(store.records)} active lock(s), "
        f"TTL {store.ttl:g}s, cleanup every {interval:g}s."
    )
    if removed:
        print(f"Removed {removed} expired lock(s) on startup.")
    while True:
        await asyncio.sleep(interval)
        store.purge_expired()


async def on_message(message):
    content = (message.content or "").strip()
    parts = content.split(None, 1)
    if not parts or parts[0].lower() != "!upload":
        return
    password = parts[1].strip() if len(parts) > 1 else ""
    attachments = list(message.attachments or [])
    if not password or len(attachments) != 1:
        await _reply_private(message, UPLOAD_USAGE)
        return
    attachment = attachments[0]
    data = attachment_bytes(attachment)
    refusal = upload_refusal(len(data)) if data is not None else None
    if data is None or refusal is not None:
        name = sanitize_filename(attachment.get("name") if isinstance(attachment, dict) else "file")
        await _reply_private(
            message,
            refusal
            or f"Refused. `{name}` arrived without file bytes. This playground only sends real "
            "bytes for image files up to 256 KB. Nothing was stored.",
        )
        return
    try:
        record = store.create(attachment.get("name"), data, password)
    except OSError as error:
        print(f"Lockity upload failed: {type(error).__name__}")
        await _reply_private(message, "Refused. The file could not be stored.")
        return
    await _reply_private(message, upload_receipt(record, store.ttl))


class PasswordModal(discord.ui.Modal, title="Lock password"):
    password = discord.ui.TextInput(label="Password", required=True)

    def __init__(self, filename: str, data: bytes):
        super().__init__()
        self._filename = filename
        self._data: bytes | None = data

    async def on_submit(self, interaction: discord.Interaction):
        if self._data is None:
            await interaction.response.send_message(
                "Refused. This upload was already handled. Nothing was stored.", ephemeral=True
            )
            return
        refusal = upload_refusal(len(self._data))
        if refusal:
            self._data = None
            await interaction.response.send_message(refusal, ephemeral=True)
            return
        password = str(self.password.value or "")
        if not password:
            await interaction.response.send_message(
                "Refused. A password is required. Nothing was stored.", ephemeral=True
            )
            return
        try:
            record = store.create(self._filename, self._data, password)
        except OSError as error:
            print(f"Lockity upload failed: {type(error).__name__}")
            await interaction.response.send_message(
                "Refused. The file could not be stored.", ephemeral=True
            )
            return
        self._data = None
        await interaction.response.send_message(upload_receipt(record, store.ttl), ephemeral=True)


# Real-Discord check later: /upload with a real discord.Attachment, the modal
# opening from the slash command, and the ephemeral receipt after modal submit.
# Script Mode cannot produce a real discord.Attachment; it passes a staged
# filename, which load_upload resolves from the playground upload list.
@discord.app_commands.command(
    name="upload", description="Upload a file for a temporary password-protected lock"
)
@discord.app_commands.describe(file="The file to drop (empty or larger than 25 MB is refused)")
async def upload(interaction: discord.Interaction, file: discord.Attachment):
    filename, data, refusal = await load_upload(file)
    if refusal is not None or data is None:
        await interaction.response.send_message(
            refusal or "Refused. Nothing was stored.", ephemeral=True
        )
        return
    await interaction.response.send_modal(PasswordModal(filename, data))


@discord.app_commands.command(
    name="download", description="Download a Lockity file with its lock id and password"
)
@discord.app_commands.describe(lock_id="The lock id from the upload", password="The file password")
async def download(interaction: discord.Interaction, lock_id: str, password: str):
    result = store.download(lock_id, password)
    if result is None:
        await interaction.response.send_message(REFUSAL, ephemeral=True)
        return
    minutes = max(1, math.ceil(result["remaining"] / 60))
    file = discord.File(io.BytesIO(result["data"]), filename=result["filename"])
    await interaction.response.send_message(
        f"Unlocked `{result['filename']}`. "
        f"{minutes} minute{'s' if minutes != 1 else ''} left before it is deleted.",
        file=file,
        ephemeral=True,
    )
