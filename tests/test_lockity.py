"""Unit tests for the Lockity bot's storage and password logic."""

import base64
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("lockity_bot", ROOT / "bots" / "lockity" / "bot.py")
lockity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lockity)


class FakeClock:
    def __init__(self, start=1_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_lock_id_shape_and_uniqueness():
    assert len(lockity.ID_ALPHABET) == 31
    for ch in "0O1IL":
        assert ch not in lockity.ID_ALPHABET
    seen = set()
    for _ in range(200):
        lock_id = lockity.generate_lock_id(seen)
        assert len(lock_id) == lockity.ID_LENGTH
        assert lock_id not in seen
        assert all(ch in lockity.ID_ALPHABET for ch in lock_id)
        seen.add(lock_id)
    assert lockity.generate_lock_id(existing={"ABCDEF"}) != "ABCDEF"


def test_password_hash_and_verify(tmp_path):
    salt_a, digest_a = lockity.hash_password("correct horse")
    salt_b, digest_b = lockity.hash_password("correct horse")
    assert salt_a != salt_b
    assert digest_a != digest_b
    assert b"correct horse" not in digest_a
    assert lockity.verify_password("correct horse", salt_a.hex(), digest_a.hex())
    assert not lockity.verify_password("wrong horse", salt_a.hex(), digest_a.hex())
    assert not lockity.verify_password("correct horse", "zz", digest_a.hex())

    store = lockity.LockStore(tmp_path, ttl=600, clock=FakeClock())
    store.create("note.png", b"hello", "secret-password")
    saved = (tmp_path / "records.json").read_text(encoding="utf-8")
    assert "secret-password" not in saved
    record = next(iter(json.loads(saved).values()))
    assert set(record) >= {"filename", "salt", "hash", "created_at", "expires_at"}
    assert "secret-password" not in record["salt"] + record["hash"]
    assert not hasattr(store.records, "password")


def test_upload_download_roundtrip_and_safe_on_disk_name(tmp_path):
    clock = FakeClock()
    store = lockity.LockStore(tmp_path, ttl=600, clock=clock)
    payload = b"\x89PNG\r\n\x1a\nreal-bytes"
    record = store.create("../../evil/notes.png", payload, "pw-1")
    lock_id = record["id"]

    assert record["filename"] == "notes.png"
    stored_path = tmp_path / "files" / f"{lock_id}.bin"
    assert stored_path.read_bytes() == payload
    assert not (tmp_path.parent / "evil").exists()

    result = store.download(lock_id, "pw-1")
    assert result is not None
    assert result["filename"] == "notes.png"
    assert result["data"] == payload
    assert result["remaining"] == 600
    # ids are case-insensitive on input
    assert store.download(lock_id.lower(), "pw-1")["data"] == payload


def test_wrong_password_and_wrong_id_get_no_file(tmp_path):
    store = lockity.LockStore(tmp_path, ttl=600, clock=FakeClock())
    record = store.create("a.png", b"data-a", "pw-a")
    assert store.download(record["id"], "pw-b") is None
    assert store.download("ZZZZZZ", "pw-a") is None
    assert store.download("", "pw-a") is None
    # a failed attempt must not delete or damage the lock
    assert store.download(record["id"], "pw-a")["data"] == b"data-a"


def test_expired_lock_is_refused_before_cleanup(tmp_path):
    clock = FakeClock()
    store = lockity.LockStore(tmp_path, ttl=600, clock=clock)
    record = store.create("a.png", b"data-a", "pw-a")
    lock_id = record["id"]
    clock.advance(599)
    assert store.download(lock_id, "pw-a")["remaining"] == 1
    clock.advance(1)
    assert store.download(lock_id, "pw-a") is None
    assert lock_id not in store.records
    assert not (tmp_path / "files" / f"{lock_id}.bin").exists()


def test_cleanup_sweep_deletes_files_and_records(tmp_path):
    clock = FakeClock()
    store = lockity.LockStore(tmp_path, ttl=10, clock=clock)
    keep = store.create("keep.png", b"keep", "pw-1")
    drop = store.create("drop.png", b"drop", "pw-2")
    clock.advance(9)
    assert store.purge_expired() == 0
    assert (tmp_path / "files" / f"{drop['id']}.bin").exists()

    clock.advance(1)
    assert store.purge_expired() == 2
    assert store.records == {}
    assert list((tmp_path / "files").iterdir()) == []
    saved = json.loads((tmp_path / "records.json").read_text(encoding="utf-8"))
    assert saved == {}
    assert keep["id"] != drop["id"]


def test_restart_drops_expired_and_keeps_live_lock(tmp_path):
    clock = FakeClock()
    store = lockity.LockStore(tmp_path, ttl=600, clock=clock)
    stale = store.create("stale.png", b"stale-bytes", "pw-stale")
    clock.advance(100)
    live = store.create("live.png", b"live-bytes", "pw-live")
    clock.advance(500)  # stale is exactly at its expiry, live still has 100s

    restarted = lockity.LockStore(tmp_path, ttl=600, clock=clock)
    assert restarted.load() == 1
    assert set(restarted.records) == {live["id"]}
    assert not (tmp_path / "files" / f"{stale['id']}.bin").exists()
    assert (tmp_path / "files" / f"{live['id']}.bin").exists()
    result = restarted.download(live["id"], "pw-live")
    assert result is not None
    assert result["data"] == b"live-bytes"
    assert result["remaining"] == 100
    assert restarted.download(stale["id"], "pw-stale") is None
    assert live["expires_at"] - live["created_at"] == 600


def test_restart_preserves_original_expiry_time(tmp_path):
    clock = FakeClock()
    store = lockity.LockStore(tmp_path, ttl=600, clock=clock)
    record = store.create("a.png", b"data-a", "pw-a")
    clock.advance(300)

    restarted = lockity.LockStore(tmp_path, ttl=600, clock=clock)
    assert restarted.load() == 0
    result = restarted.download(record["id"], "pw-a")
    assert result is not None
    assert result["remaining"] == 300
    clock.advance(300)
    assert restarted.download(record["id"], "pw-a") is None
    assert not (tmp_path / "files" / f"{record['id']}.bin").exists()


def test_startup_removes_already_expired_file(tmp_path):
    clock = FakeClock()
    store = lockity.LockStore(tmp_path, ttl=30, clock=clock)
    record = store.create("old.png", b"old", "pw-old")
    clock.advance(31)
    restarted = lockity.LockStore(tmp_path, ttl=30, clock=clock)
    assert restarted.load() == 1
    assert restarted.records == {}
    assert not (tmp_path / "files" / f"{record['id']}.bin").exists()


def test_ttl_env_override():
    assert lockity.ttl_from_env({}) == 600.0
    assert lockity.ttl_from_env({"LOCKITY_TTL_SECONDS": "8"}) == 8.0
    assert lockity.ttl_from_env({"LOCKITY_TTL_SECONDS": "0"}) == 600.0
    assert lockity.ttl_from_env({"LOCKITY_TTL_SECONDS": "nope"}) == 600.0
    assert lockity.DEFAULT_TTL_SECONDS == 600
    assert lockity.cleanup_interval(8) <= 2.0
    assert lockity.cleanup_interval(600) == 2.0


def test_upload_size_limit_and_receipt(tmp_path):
    assert lockity.MAX_UPLOAD_BYTES == 25 * 1024 * 1024
    assert lockity.upload_refusal(0) == lockity.EMPTY_UPLOAD_REFUSAL
    assert lockity.upload_refusal(-5) == lockity.EMPTY_UPLOAD_REFUSAL
    assert "empty" in lockity.upload_refusal(0)
    assert lockity.upload_refusal(1) is None
    assert lockity.upload_refusal(lockity.MAX_UPLOAD_BYTES) is None
    oversize = lockity.upload_refusal(lockity.MAX_UPLOAD_BYTES + 1)
    assert oversize == lockity.OVERSIZE_UPLOAD_REFUSAL
    assert "25 MB" in oversize

    # Refused sizes never reach storage: a store with a refused file stays empty.
    store = lockity.LockStore(tmp_path, ttl=600, clock=FakeClock())
    assert store.records == {}
    for size in (0, lockity.MAX_UPLOAD_BYTES + 1):
        refusal = lockity.upload_refusal(size)
        assert refusal is not None
        assert store.records == {}

    record = store.create("note.png", b"x", "pw")
    receipt = lockity.upload_receipt(record, 600)
    assert record["id"] in receipt and "note.png" in receipt
    assert "10 minutes" in receipt and "pw" not in receipt


def test_sanitize_filename_and_attachment_bytes():
    assert lockity.sanitize_filename("../secret.txt") == "secret.txt"
    assert lockity.sanitize_filename("C:\\Users\\me\\notes.png") == "notes.png"
    assert lockity.sanitize_filename("  ...  ") == "file"
    assert lockity.sanitize_filename("a\x00b\nc.png") == "abc.png"

    raw = b"hello lockity"
    uri = "data:image/png;base64," + base64.b64encode(raw).decode()
    assert lockity.attachment_bytes({"name": "x.png", "data_uri": uri}) == raw
    assert lockity.attachment_bytes({"name": "x.png", "data_uri": None}) is None
    assert lockity.attachment_bytes({"name": "x.png"}) is None
    assert lockity.attachment_bytes({"name": "x.png", "data_uri": "data:text/plain,hi"}) is None
    assert lockity.attachment_bytes("not a dict") is None
