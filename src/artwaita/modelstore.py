"""The files of the search model on disk: downloaded once, checked, kept until the user removes them.

No GTK here. The download runs in a worker thread (it blocks, and takes minutes); everything else is quick.

* The files are downloaded to `<name>.part` and renamed only when their size and SHA-256 are right, so a file
  under its real name is always whole. A `.part` file that a dropped connection left is continued next time.
* `verified.json` says which files were checked and with what: the next start only looks at that and at the sizes
  (hashing 314 MB at every start would be a waste). A file that is not as recorded is checked again or fetched again.
* Nothing is downloaded for a model that is not pinned (a file without a checksum): see ModelSpec.pinned().
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable

from . import net
from .embedding import MODEL, ModelFile, ModelSpec

TIMEOUT_S = 60.0  # per read, not for the whole file
MARGIN_BYTES = 64 << 20  # room that is left on the disk beyond the files themselves
VERIFIED = "verified.json"


class ModelNotPinned(RuntimeError):
    """The description of the model has no checksum for a file: it is not downloaded."""


class NotEnoughSpace(OSError):
    """The disk has no room for the model."""


class ModelCorrupt(OSError):
    """A file arrived whole but is not the one that was expected (its size or checksum differ)."""


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class ModelStore:
    def __init__(self, directory: str, spec: ModelSpec = MODEL):
        self.directory = directory
        self.spec = spec

    def path(self, name: str) -> str:
        return os.path.join(self.directory, name)

    # ---- what is there ----------------------------------------------------------------

    def _verified(self) -> dict[str, str]:
        try:
            with open(self.path(VERIFIED), encoding="utf-8") as f:
                record = json.load(f)
            return dict(record["files"]) if record.get("tag") == self.spec.tag() else {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def _is_whole(self, f: ModelFile, verified: dict[str, str]) -> bool:
        try:
            return verified.get(f.name) == f.sha256 and os.path.getsize(self.path(f.name)) == f.size
        except OSError:
            return False

    def is_complete(self) -> bool:
        """Is every file there, of the right size, and checked? This only reads a few bytes."""
        verified = self._verified()
        return self.spec.pinned() and all(self._is_whole(f, verified) for f in self.spec.files)

    def remaining_bytes(self) -> int:
        """What there is still to download (the size of the files that are not there yet, less their `.part`)."""
        verified = self._verified()
        left = 0
        for f in self.spec.files:
            if self._is_whole(f, verified):
                continue
            try:
                left += max(0, f.size - os.path.getsize(self.path(f.name) + ".part"))
            except OSError:
                left += f.size
        return left

    def disk_bytes(self) -> int:
        total = 0
        try:
            for entry in os.scandir(self.directory):
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat().st_size
        except OSError:
            pass
        return total

    # ---- download and removal ------------------------------------------------------------

    def download(
        self,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        timeout: float = TIMEOUT_S,
    ) -> None:
        """Download what is missing. Blocks. `progress(done, total)` is in bytes of the whole model.

        Raises ModelNotPinned, NotEnoughSpace, ModelCorrupt, net.Cancelled, or the errors of the network
        (OSError and its kinds, including urllib.error.HTTPError and net.TruncatedError)."""
        if not self.spec.pinned():
            raise ModelNotPinned("a file of the model has no checksum")
        os.makedirs(self.directory, exist_ok=True)
        free = shutil.disk_usage(self.directory).free
        if free < self.remaining_bytes() + MARGIN_BYTES:
            raise NotEnoughSpace(f"{free} bytes are free, the model needs {self.remaining_bytes() + MARGIN_BYTES}")
        total = self.spec.total_bytes
        verified = self._verified()
        before = 0  # bytes of the files that are done
        for f in self.spec.files:
            final = self.path(f.name)
            if not self._is_whole(f, verified) and os.path.exists(final) and os.path.getsize(final) == f.size:
                if _sha256_of(final) == f.sha256:  # there, but never recorded (the record was lost)
                    verified[f.name] = f.sha256
                    self._record(verified)
            if not self._is_whole(f, verified):
                if os.path.exists(final):
                    os.remove(final)
                self._fetch(f, before, total, progress, cancelled, timeout)
                verified[f.name] = f.sha256
                self._record(verified)
            before += f.size
        if progress:
            progress(total, total)

    def _fetch(self, f: ModelFile, before: int, total: int, progress, cancelled, timeout: float) -> None:
        part = self.path(f.name) + ".part"
        on_bytes = (lambda n: progress(before + n, total)) if progress else None
        digest, size = net.download_resumable(
            f.url, part, timeout, f.size + (1 << 20), progress=on_bytes, cancelled=cancelled
        )
        if size != f.size or digest != f.sha256:
            os.remove(part)  # whatever it is, it is not to be continued
            raise ModelCorrupt(f"{f.name}: {size} bytes with checksum {digest[:12]}…, expected {f.size} / {f.sha256[:12]}…")
        os.replace(part, self.path(f.name))

    def _record(self, verified: dict[str, str]) -> None:
        net.write_atomic(
            self.path(VERIFIED), json.dumps({"tag": self.spec.tag(), "files": verified}, indent=1).encode("utf-8")
        )

    def remove(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
