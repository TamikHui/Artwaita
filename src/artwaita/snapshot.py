"""The catalog as one small download, instead of a thousand requests to the museum's API.

The museum publishes its data as nightly dumps and asks everyone who wants all of it to use
those rather than the API. `tools/build_snapshot.py` turns the dump into the files described
here, a CI job publishes them, and the app downloads a single file (about 12 MB) and asks
the API only for what changed since.

A snapshot is two files that lie next to each other:

* `manifest.json`: {"format", "created", "count", "size", "sha256", "file", "source"}, where "source"
  is the address of the data the snapshot was made from;
* the data file named by the manifest: gzip-compressed JSON Lines. The first line is a
  header ({"format", "created", "count"}), every other line is one work with short keys
  (see to_record). The works come in gallery order.

Each museum has its own pair (`manifest-cma.json` and so on, see manifest_name). There are two formats.
Format 1 is the Art Institute of Chicago's and is what released versions of the app read, so it is still
written for that museum. Format 2 adds "source" (the museum's key) to the header, and "f" (image_path) to
a record that has one; every other museum uses it.

The app does not trust what it downloads: the manifest is checked, the size is capped, the file
must match its SHA-256, and every record is validated field by field (a bad record is skipped,
and an `image_id` that could change a URL is refused). Whatever is wrong, the caller falls back
to the API; nothing here is ever fatal.

No GTK in this module: the build tool uses it too.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import zlib
from collections.abc import Iterable

from . import data, net, sources

FORMAT = 1  # the Art Institute of Chicago alone
FORMAT_MULTI = 2  # says which museum it is
FORMATS = (FORMAT, FORMAT_MULTI)
SOURCE = "https://github.com/art-institute-of-chicago/api-data"  # the dump the snapshot is made from
MAX_DOWNLOAD = 150 * 1024 * 1024  # bytes; the real file is around 12 MB
MAX_MANIFEST = 64 * 1024  # bytes; the real manifest is well under 1 KB
MAX_RECORDS = 1_000_000
MAX_LINE = 64 * 1024  # bytes in one line of the data file
MAX_TEXT = 4000  # characters in one text field
TIMEOUT = 60  # seconds without a byte
PART_PREFIX = "snapshot-"

_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID = data.IMAGE_ID  # becomes part of a URL and of a cache file name: no slash, no dot


class SnapshotError(Exception):
    """The snapshot cannot be used (damaged, unsupported, not what the manifest says)."""


# ---- records ---------------------------------------------------------------------


def to_record(art: data.Artwork) -> dict:
    record = {
        "i": art.id,
        "t": art.title,
        "a": art.artist,
        "y": art.year,
        "m": art.medium,
        "s": art.style,
        "o": art.origin,
        "g": art.image_id,
        "l": art.alt,
        "r": round(art.ratio, 4),
        "p": 1 if art.public_domain else 0,
        "u": art.updated_at,
    }
    if art.image_path:
        record["f"] = art.image_path
    return record


def from_record(rec, source: str = sources.AIC) -> data.Artwork | None:
    """One line of the data file of museum `source` as a work, or None if anything about it is not right.

    A museum's file can only hold that museum's works: the number in the id must be its own, so that no file
    can overwrite another's works, and outside the AIC the image id starts with the museum's key, so that two
    museums never share a file name in the image cache."""
    if not isinstance(rec, dict):
        return None
    art_id, ratio, public = rec.get("i"), rec.get("r"), rec.get("p")
    if type(art_id) is not int or art_id <= 0 or public not in (0, 1) or isinstance(public, bool):
        return None
    number, native = sources.split_id(art_id)
    if number != sources.NUMBERS[source] or not native:
        return None
    image_path = ""
    if source != sources.AIC:  # the AIC has none: an "f" in its file is an unknown key, ignored like any other
        image_path = rec.get("f", "")
        if image_path != "" and not data.valid_image_path(image_path):
            return None
        if not image_path and sources.SOURCES[source].needs_path:
            return None  # its picture could not be asked for
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0.01 <= ratio <= 100:
        return None
    text: dict[str, str] = {}
    for key in "tayosmglu":
        value = rec.get(key, "")
        if not isinstance(value, str) or len(value) > MAX_TEXT:
            return None
        text[key] = value
    if not text["t"].strip() or not _IMAGE_ID.fullmatch(text["g"]):
        return None
    if source != sources.AIC and not text["g"].startswith(f"{source}-"):
        return None
    return data.Artwork(
        id=art_id,
        title=text["t"],
        artist=text["a"],
        year=text["y"],
        medium=text["m"],
        style=text["s"],
        origin=text["o"],
        image_id=text["g"],
        alt=text["l"],
        ratio=float(ratio),
        public_domain=bool(public),
        updated_at=text["u"],
        source=source,
        image_path=image_path,
    )


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("ascii")  # ensure_ascii: no stray encodings


# ---- writing (used by the build tool) ------------------------------------------------


def manifest_name(source: str) -> str:
    if source not in sources.NUMBERS:
        raise ValueError(f"not a museum: {source!r}")
    return "manifest.json" if source == sources.AIC else f"manifest-{source}.json"


def manifest_url(base_url: str, source: str) -> str:
    """The manifest of a museum, given the address of the AIC's (data.SNAPSHOT_URL): they lie side by side."""
    if source == sources.AIC:
        return base_url  # as it is: ARTWAITA_SNAPSHOT_URL may give it any name
    return urllib.parse.urljoin(base_url, manifest_name(source))


def write(
    artworks: Iterable[data.Artwork], out_dir: str, created: str, source: str = sources.AIC, origin: str = ""
) -> dict:
    """Write the data file and the manifest of museum `source` into `out_dir`. Returns the manifest.

    `origin` is the address of the data it was made from (the AIC's dump if none is given for the AIC).
    Works that the app would not accept back are left out, so the count in the header is true."""
    manifest_file = manifest_name(source)
    first = source == sources.AIC
    version = FORMAT if first else FORMAT_MULTI
    valid = [a for a in artworks if from_record(to_record(a), source)]
    header = {"format": version, "created": created, "count": len(valid)}
    if version == FORMAT_MULTI:
        header["source"] = source
    os.makedirs(out_dir, exist_ok=True)
    part = os.path.join(out_dir, "catalog.part")
    with open(part, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(_line(header))
        for art in valid:
            gz.write(_line(to_record(art)))
    digest = hashlib.sha256()
    with open(part, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    prefix = "catalog-" if first else f"catalog-{source}-"
    name = f"{prefix}{digest.hexdigest()[:12]}.jsonl.gz"  # named by content: a new one never clashes with an old one
    os.replace(part, os.path.join(out_dir, name))
    manifest = {
        "format": version,
        "created": created,
        "count": len(valid),
        "size": os.path.getsize(os.path.join(out_dir, name)),
        "sha256": digest.hexdigest(),
        "file": name,
        "source": origin or (SOURCE if first else ""),
    }
    with open(os.path.join(out_dir, manifest_file), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    return manifest


# ---- reading --------------------------------------------------------------------------


class Reader:
    """The works of a data file, a batch at a time. Meant for a worker thread, one batch at a time."""

    def __init__(self, path: str, source: str = sources.AIC):
        """`source` is the museum whose file this must be."""
        self.source = source
        self._file = None
        try:
            self._file = gzip.open(path, "rb")
            self.count: int = self._check_header(self._next_line(), source)
        except (OSError, EOFError, zlib.error) as exc:
            self._close()
            raise SnapshotError(f"not a readable snapshot: {exc}") from exc
        except SnapshotError:  # a header that is too long or is not one: the file is not kept open
            self._close()
            raise
        self.read = 0  # lines read so far (valid or not)
        self.skipped = 0  # of those, how many were refused

    @staticmethod
    def _check_header(line: bytes, source: str) -> int:
        try:
            header = json.loads(line or b"")
        except ValueError as exc:
            raise SnapshotError("the header line is not JSON") from exc
        if not isinstance(header, dict) or type(header.get("format")) is not int or header["format"] not in FORMATS:
            raise SnapshotError("unsupported snapshot format")
        named = sources.AIC if header["format"] == FORMAT else header.get("source")  # format 1 is the AIC's alone
        if named != source:
            raise SnapshotError(f"a snapshot of {named!r}, not of {source!r}")
        count = header.get("count")
        if type(count) is not int or not 1 <= count <= MAX_RECORDS:
            raise SnapshotError("the header gives no sensible count")
        return count

    @property
    def progress(self) -> float:
        return min(1.0, self.read / self.count)

    def _next_line(self) -> bytes:
        line = self._file.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE:
            raise SnapshotError("a line is longer than any record can be")
        return line

    def read_batch(self, limit: int) -> list[data.Artwork]:
        """Up to `limit` valid works; an empty list means the end of the file."""
        batch: list[data.Artwork] = []
        try:
            while len(batch) < limit:
                line = self._next_line()
                if not line:
                    if self.read != self.count:
                        raise SnapshotError(f"the file holds {self.read} works, the header says {self.count}")
                    break
                self.read += 1
                if self.read > self.count:
                    raise SnapshotError("the file holds more works than the header says")
                try:
                    art = from_record(json.loads(line), self.source)
                except ValueError:
                    art = None
                if art:
                    batch.append(art)
                else:
                    self.skipped += 1
        except (OSError, EOFError, zlib.error) as exc:
            raise SnapshotError(f"the file is damaged: {exc}") from exc
        return batch

    def _close(self) -> None:
        if self._file is not None:
            self._file.close()

    def close(self) -> None:
        self._close()


# ---- fetching (runs in a worker thread) ---------------------------------------------------


def check_manifest(manifest) -> dict:
    """The manifest as a dict that is safe to use, or SnapshotError."""
    if not isinstance(manifest, dict):
        raise SnapshotError("the manifest is not an object")
    version = manifest.get("format")
    if type(version) is not int or version not in FORMATS:
        raise SnapshotError(f"unsupported snapshot format: {manifest.get('format')!r}")
    created, count, size = manifest.get("created"), manifest.get("count"), manifest.get("size")
    digest, name = manifest.get("sha256"), manifest.get("file")
    if not isinstance(created, str) or not 1 <= len(created) <= 64:
        raise SnapshotError("the manifest has no creation time")
    if type(count) is not int or not 1 <= count <= MAX_RECORDS:
        raise SnapshotError("the manifest gives no sensible count")
    if type(size) is not int or not 1 <= size <= MAX_DOWNLOAD:
        raise SnapshotError("the manifest gives no sensible size")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise SnapshotError("the manifest has no SHA-256")
    # A plain file name: the data can only come from the folder the manifest itself is in.
    if not isinstance(name, str) or not _FILE_NAME.fullmatch(name):
        raise SnapshotError("the manifest names no usable file")
    return {"format": version, "created": created, "count": count, "size": size, "sha256": digest, "file": name}


def clean(work_dir: str) -> None:
    """Remove half-finished downloads that an earlier run left behind."""
    try:
        for entry in os.scandir(work_dir):
            if entry.name.startswith(PART_PREFIX) and entry.name.endswith(".part"):
                try:
                    os.remove(entry.path)
                except OSError:
                    pass
    except OSError:
        pass


def fetch_manifest(manifest_url: str, fetch=net.fetch) -> dict:
    """The manifest alone, checked: what there is to download and how big it is."""
    if urllib.parse.urlsplit(manifest_url).scheme not in ("http", "https"):
        raise SnapshotError("the snapshot address is not http or https")
    try:
        return check_manifest(json.loads(fetch(manifest_url, "application/json", TIMEOUT, max_bytes=MAX_MANIFEST)))
    except ValueError as exc:  # also UnicodeDecodeError and JSONDecodeError
        raise SnapshotError(f"the manifest is not JSON: {exc}") from exc


def download(
    manifest_url: str, work_dir: str, fetch=net.fetch, fetch_file=net.download, known_sha256: str = ""
) -> tuple[str, dict]:
    """Get the manifest and the data file it names. Returns (path of the data file, manifest).

    Network trouble (OSError, HTTPError) passes through, so that the caller can tell it from a
    snapshot that is simply not usable, which is a SnapshotError. The caller deletes the file.

    If the manifest names the data that the caller already has (`known_sha256`), nothing else is downloaded and
    the path is empty."""
    manifest = fetch_manifest(manifest_url, fetch)
    if known_sha256 and manifest["sha256"] == known_sha256:
        return "", manifest
    os.makedirs(work_dir, exist_ok=True)
    clean(work_dir)
    fd, path = tempfile.mkstemp(prefix=PART_PREFIX, suffix=".part", dir=work_dir)
    os.close(fd)
    try:
        url = urllib.parse.urljoin(manifest_url, manifest["file"])
        try:
            digest, size = fetch_file(url, path, TIMEOUT, manifest["size"])
        except ValueError as exc:
            raise SnapshotError(str(exc)) from exc
        if size != manifest["size"] or digest != manifest["sha256"]:
            raise SnapshotError("the download is not what the manifest describes")
    except BaseException:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path, manifest
