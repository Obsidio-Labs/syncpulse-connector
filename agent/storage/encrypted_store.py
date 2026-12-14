"""Encrypted local key/value store — the foundation for §11 local persistence.

The platform auth slots and the feed API key are persisted through this store, never in
plaintext. (Engine state — windows, mappings, the feed cursor — lives in the local SQLite
database, ``agent/db``, not here.) Symmetric encryption
uses ``cryptography.fernet`` (AES-128-CBC + HMAC-SHA256, authenticated, with audited
defaults); the Fernet key is derived from an **auto-generated machine-local keyfile** via
PBKDF2HMAC-SHA256 with a per-install random salt.

The keyfile replaces the former operator-entered store passphrase. **Honest framing: this
is a UX change, not a security upgrade.** It removes the passphrase foot-guns (a lost
passphrase meant re-pasting every credential; the "back up your .env or lose everything"
warning; the wizard passphrase step) while keeping the store encrypted at rest. The keyfile
lives on the same disk/volume as the ciphertext, so against an attacker who has the whole
volume it protects nothing new. What at-rest encryption still buys: a stray *store-only*
copy (a backup that grabbed ``*.enc`` but not the keyfile), casual inspection of the files,
and accidental disclosure of the store without the keyfile — none of those reveal secrets.

Layout (all under ``store_dir``, default ``config/store/``, gitignored)::

    config/store/.salt              # 16 random bytes, generated on first run
    config/store/.keyfile           # 32 random bytes, generated on first run (SECRET)
    config/store/<enckey>.enc       # one Fernet token per logical key

The logical key (e.g. ``auth_slot:3f9c1a7e20b4`` or ``config:feed_api_key``) is
percent-encoded for the filename so the ``:`` separator is filesystem-safe on Windows and
the mapping is reversible for ``keys()``.

Values may be a ``dict`` (JSON-encoded) or raw ``bytes``; a one-byte type tag is prepended
to the plaintext before encryption so ``read`` restores the original type without a schema.
Writes are atomic and durable (write a ``.tmp`` sibling, fsync it, ``os.replace``, then
fsync the directory on POSIX) so an interrupted write or a power cut never leaves a
half-written ``.enc``.

The keyfile is **machine-local secret material**: it is gitignored, never baked into the
Docker image, never logged, persisted on the same volume as the store (so a restart needs
no re-entry), and ``chmod 600`` on POSIX. Losing the keyfile while encrypted data exists is
unrecoverable — handled loudly via :class:`StoreKeyfileMissingError` rather than silently
generating a fresh keyfile that would orphan the data.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from urllib.parse import quote, unquote

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

logger = logging.getLogger(__name__)

DEFAULT_STORE_DIR = "config/store"
SALT_FILENAME = ".salt"
SALT_BYTES = 16

#: Auto-generated keyfile: 256 bits of random key material, the input to the KDF.
KEYFILE_FILENAME = ".keyfile"
KEYFILE_BYTES = 32

#: PBKDF2 iteration count — the OWASP 2023 recommendation for PBKDF2-HMAC-SHA256.
#: ~500ms key derivation on a typical machine; paid once per process start. (For a random
#: 256-bit keyfile the KDF stretching is not strictly necessary, but we keep the existing
#: salt+PBKDF2 construction so a legacy passphrase store can be re-keyed with the same salt.)
PBKDF2_ITERATIONS = 600_000

#: One-byte plaintext type tags (prepended before encryption).
_TAG_JSON = b"J"
_TAG_BYTES = b"R"

_ENC_SUFFIX = ".enc"
_TMP_SUFFIX = ".enc.tmp"


class StoreError(RuntimeError):
    """Base class for encrypted-store failures."""


class StoreDecryptionError(StoreError):
    """A stored token could not be decrypted — keyfile mismatch or corrupted store.

    Raised loudly rather than returning ``None`` so a broken store can never be silently
    mistaken for an empty one (which would, e.g., drop stored auth on the floor).
    """


class StoreKeyfileMissingError(StoreError):
    """The keyfile is gone but an encrypted store still exists — unrecoverable.

    Raised at open time rather than silently generating a new keyfile (which would orphan
    the existing ``*.enc`` data). The keyfile is now the equivalent of the old passphrase:
    losing it means the store cannot be decrypted. Restore the volume/keyfile from backup,
    or remove the store directory to start fresh (discarding stored auth and the feed key).
    """


#: Directory fsync is POSIX-only: Windows can't open a directory as a file, and NTFS
#: journals the rename itself. Module-level so tests can exercise both branches.
_FSYNC_DIRECTORIES = os.name != "nt"


def _fsync_directory(directory: Path) -> None:
    """Flush a directory entry (the rename that just happened) to disk, POSIX only."""
    if not _FSYNC_DIRECTORIES:
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _durable_replace(path: Path, tmp: Path, data: bytes, *, restrict: bool = False) -> None:
    """Write ``data`` to ``tmp``, fsync it, ``os.replace`` it onto ``path``, fsync the dir.

    Without the fsync of ``tmp`` a power cut after the rename can leave ``path`` pointing at
    an empty or partial file (the rename reaches disk before the data). The value then fails
    to decrypt and the agent cannot start. Order matters: data on disk, then the rename,
    then the directory entry. Any failure before the rename removes ``tmp`` and leaves the
    previous ``path`` untouched.

    ``restrict`` tightens permissions to owner-only on POSIX for secret material (the
    keyfile); it is a best effort on Windows, where chmod only toggles read-only.
    """
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if restrict:
            try:
                os.chmod(tmp, 0o600)
            except OSError:  # pragma: no cover - platform dependent
                pass
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_directory(path.parent)


def _atomic_write_bytes(path: Path, data: bytes, *, restrict: bool = False) -> None:
    """Write ``data`` to ``path`` atomically and durably (see :func:`_durable_replace`)."""
    _durable_replace(path, path.with_name(path.name + ".tmp"), data, restrict=restrict)


class EncryptedStore:
    """A small encrypted key/value store backed by per-key Fernet tokens."""

    def __init__(self, *, store_dir: str | Path = DEFAULT_STORE_DIR) -> None:
        self._dir = Path(store_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        # Resolve the keyfile FIRST so a lost-keyfile-with-existing-data condition fails
        # loudly before we touch (or regenerate) the salt.
        secret = self._load_or_create_keyfile()
        salt = self._load_or_create_salt()
        self._fernet = Fernet(self._derive_key(secret, salt))
        # Kept in memory only, for :meth:`derive_subkey` (domain-separated subkeys).
        self._ikm = secret
        self._salt = salt

    @classmethod
    def _from_secret(cls, store_dir: str | Path, secret: bytes) -> EncryptedStore:
        """Build a store from an explicit key secret (no keyfile read/generate).

        Internal seam used by tests. Production code uses the public keyfile
        constructor.
        """
        inst = cls.__new__(cls)
        inst._dir = Path(store_dir)
        inst._dir.mkdir(parents=True, exist_ok=True)
        salt = inst._load_or_create_salt()
        inst._fernet = Fernet(cls._derive_key(secret, salt))
        inst._ikm = secret
        inst._salt = salt
        return inst

    # --- key derivation -----------------------------------------------------------------

    def _load_or_create_keyfile(self) -> bytes:
        keyfile_path = self._dir / KEYFILE_FILENAME
        if keyfile_path.exists():
            secret = keyfile_path.read_bytes()
            if len(secret) != KEYFILE_BYTES:
                raise StoreError(
                    f"corrupted keyfile at {keyfile_path}: expected {KEYFILE_BYTES} bytes, "
                    f"got {len(secret)}"
                )
            return secret
        # Keyfile absent. If encrypted data already exists, generating a fresh keyfile would
        # orphan it — fail loudly instead (the lost-keyfile / partially-deleted-volume case).
        if self._has_encrypted_data():
            raise StoreKeyfileMissingError(
                f"the store keyfile {keyfile_path} is missing but encrypted data exists in "
                f"{self._dir}. The keyfile is required to decrypt the store; without it the "
                "data is unrecoverable. Refusing to start with an unreadable store. Restore "
                "the volume (or the keyfile) from backup, or delete the store directory to "
                "start fresh (this discards stored credentials and the feed key)."
            )
        secret = os.urandom(KEYFILE_BYTES)
        _atomic_write_bytes(keyfile_path, secret, restrict=True)
        logger.info("generated new encrypted-store keyfile at %s", keyfile_path)
        return secret

    def _has_encrypted_data(self) -> bool:
        return any(self._dir.glob("*" + _ENC_SUFFIX))

    def _load_or_create_salt(self) -> bytes:
        salt_path = self._dir / SALT_FILENAME
        if salt_path.exists():
            salt = salt_path.read_bytes()
            if len(salt) != SALT_BYTES:
                raise StoreError(
                    f"corrupted salt at {salt_path}: expected {SALT_BYTES} bytes, "
                    f"got {len(salt)}"
                )
            return salt
        salt = os.urandom(SALT_BYTES)
        # Atomic create so two processes starting at once can't race a half-written salt.
        _atomic_write_bytes(salt_path, salt)
        logger.info("generated new encrypted-store salt at %s", salt_path)
        return salt

    @staticmethod
    def _derive_key(secret: bytes, salt: bytes) -> bytes:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=PBKDF2_ITERATIONS,
        )
        raw = kdf.derive(secret)
        return base64.urlsafe_b64encode(raw)

    def derive_subkey(self, info: bytes) -> bytes:
        """A Fernet key for another purpose, derived from the same keyfile.

        ``HKDF-SHA256(ikm = keyfile bytes, salt = .salt, info = info)`` → 32 bytes, as a
        url-safe base64 Fernet key. ``info`` separates the domains: the subkey is unrelated
        to the PBKDF2 store key and to every subkey with another ``info``. The keyfile
        itself never leaves this module.
        """
        if not isinstance(info, (bytes, bytearray)) or not info:
            raise StoreError("derive_subkey needs a non-empty bytes info label")
        raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=self._salt,
                   info=bytes(info)).derive(self._ikm)
        return base64.urlsafe_b64encode(raw)

    # --- filename mapping ---------------------------------------------------------------

    def _path_for(self, key: str) -> Path:
        if not key:
            raise StoreError("store key must be non-empty")
        return self._dir / (quote(key, safe="") + _ENC_SUFFIX)

    # --- public API ---------------------------------------------------------------------

    def write(self, key: str, value: dict | bytes) -> None:
        """Encrypt and atomically, durably persist ``value`` under ``key``.

        ``dict`` values are JSON-encoded; ``bytes`` are stored as-is. The write goes
        to a ``.tmp`` sibling first, is fsynced, and is then ``os.replace``-d into place
        (plus a directory fsync on POSIX), so a crash or power cut mid-write leaves the
        previous value (or nothing) intact — never a partial file.
        """
        if isinstance(value, dict):
            plaintext = _TAG_JSON + json.dumps(value, separators=(",", ":")).encode("utf-8")
        elif isinstance(value, (bytes, bytearray)):
            plaintext = _TAG_BYTES + bytes(value)
        else:  # pragma: no cover - defensive
            raise StoreError(f"unsupported value type for key {key!r}: {type(value).__name__}")

        token = self._fernet.encrypt(plaintext)
        path = self._path_for(key)
        tmp = path.with_name(path.name.removesuffix(_ENC_SUFFIX) + _TMP_SUFFIX)
        # A failed write removes the temp file and leaves the previous value in place.
        _durable_replace(path, tmp, token)

    def read(self, key: str) -> dict | bytes | None:
        """Decrypt and return the value for ``key``, or ``None`` if absent.

        Raises :class:`StoreDecryptionError` if the token is present but cannot be
        decrypted (keyfile mismatch / corruption) — never silently treats that as absent.
        """
        path = self._path_for(key)
        if not path.exists():
            return None
        token = path.read_bytes()
        try:
            plaintext = self._fernet.decrypt(token)
        except InvalidToken as exc:
            raise StoreDecryptionError(
                f"could not decrypt {path} — keyfile mismatch or corrupted store. "
                "Refusing to continue rather than treating it as empty."
            ) from exc
        tag, body = plaintext[:1], plaintext[1:]
        if tag == _TAG_JSON:
            return json.loads(body.decode("utf-8"))
        if tag == _TAG_BYTES:
            return body
        raise StoreError(f"unknown value tag {tag!r} in {path}")

    def delete(self, key: str) -> None:
        """Remove the value for ``key`` if present (no error if already absent)."""
        path = self._path_for(key)
        if path.exists():
            path.unlink(missing_ok=True)
            _fsync_directory(path.parent)

    def keys(self) -> list[str]:
        """Return all logical keys currently stored (filename mapping reversed)."""
        out: list[str] = []
        for path in self._dir.glob("*" + _ENC_SUFFIX):
            name = path.name.removesuffix(_ENC_SUFFIX)
            out.append(unquote(name))
        return out


__all__ = [
    "EncryptedStore",
    "StoreError",
    "StoreDecryptionError",
    "StoreKeyfileMissingError",
    "DEFAULT_STORE_DIR",
    "KEYFILE_FILENAME",
    "PBKDF2_ITERATIONS",
]
