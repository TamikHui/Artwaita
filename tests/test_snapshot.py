"""Tests of the catalog snapshot: its format, its checks, its download and the tool that builds it. No display needed."""

import gzip
import hashlib
import http.server
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import datetime
import functools
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import build_snapshot  # noqa: E402
import check_snapshot_url  # noqa: E402
import prune_snapshot_assets as prune  # noqa: E402

from artwaita import data, net, snapshot, sources  # noqa: E402
from artwaita.snapshot import Reader, SnapshotError  # noqa: E402


def art(i: int, updated="2026-01-01", **kw) -> data.Artwork:
    fields = dict(
        id=i, title=f"Work {i}", artist=f"Artist {i} (French, 1800–1900)", year="1888", medium="Oil on canvas",
        style="Impressionism", origin="France", image_id=f"image-{i}", alt=f"Picture {i}", ratio=1.25, public_domain=True,
        updated_at=updated,
    )  # fmt: skip
    fields.update(kw)
    return data.Artwork(**fields)


def api_item(i: int, updated="2026-01-01", image=True) -> dict:
    """A work as the museum's API (and its dump) gives it."""
    return {
        "id": i,
        "title": f"Work {i}",
        "artist_display": f"Artist {i}\nFrench, 1800–1900",
        "date_display": "1888",
        "medium_display": "Oil on canvas",
        "style_title": "impressionism",
        "place_of_origin": "France",
        "image_id": f"image-{i}" if image else None,
        "thumbnail": {"width": 500, "height": 400, "alt_text": f"Picture {i}"},
        "is_public_domain": True,
        "updated_at": updated,
        "main_reference_number": "1900.1",  # a field the app does not use
    }


def gz_file(path: str, lines: list, *, header=None) -> str:
    """A hand-made data file: `lines` are dicts (as JSON), or strings/bytes (as they are)."""
    header = {"format": snapshot.FORMAT, "created": "2026-01-01T00:00:00Z", "count": len(lines)} if header is None else header
    with gzip.open(path, "wb") as f:
        for line in [header, *lines]:
            if isinstance(line, dict):
                line = json.dumps(line)
            f.write(line.encode() if isinstance(line, str) else line)
            f.write(b"\n")
    return path


class RecordTests(unittest.TestCase):
    def test_a_work_survives_the_round_trip(self):
        original = art(7, title="Le Déjeuner sur l’herbe — 日本", ratio=0.8, public_domain=False)
        self.assertEqual(snapshot.from_record(json.loads(json.dumps(snapshot.to_record(original)))), original)

    def test_a_record_that_is_not_right_is_refused(self):
        good = snapshot.to_record(art(1))
        self.assertIsNotNone(snapshot.from_record(good))
        refused = [
            "not an object",
            {**good, "i": 0},
            {**good, "i": True},  # a bool is not an id
            {**good, "i": "1"},
            {**good, "r": 0},
            {**good, "r": 5000},
            {**good, "r": True},
            {**good, "p": 2},
            {**good, "t": ""},
            {**good, "t": "   "},
            {**good, "t": 5},
            {**good, "a": "x" * (snapshot.MAX_TEXT + 1)},
            {**good, "g": ""},
            {**good, "g": "../../x"},  # would change the address of the picture
            {**good, "g": "a/b"},
            {**good, "g": "a.b"},
        ]
        for record in refused:
            with self.subTest(record=str(record)[:60]):
                self.assertIsNone(snapshot.from_record(record))

    def test_missing_optional_texts_are_empty(self):
        record = {"i": 3, "t": "Title", "g": "img", "r": 1.0, "p": 1}
        self.assertEqual(snapshot.from_record(record), art(3, title="Title", artist="", year="", medium="", style="",
                                                          origin="", image_id="img", alt="", ratio=1.0, updated_at=""))  # fmt: skip


class WriteAndReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = os.path.join(self.tmp.name, "out")

    def test_the_manifest_describes_the_file_exactly(self):
        manifest = snapshot.write([art(i) for i in range(1, 11)], self.out, "2026-02-03T04:05:06Z")
        path = os.path.join(self.out, manifest["file"])
        raw = open(path, "rb").read()
        self.assertEqual(manifest["count"], 10)
        self.assertEqual(manifest["size"], len(raw))
        self.assertEqual(manifest["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertRegex(manifest["file"], r"^catalog-[0-9a-f]{12}\.jsonl\.gz$")
        self.assertEqual(json.load(open(os.path.join(self.out, "manifest.json"))), manifest)
        self.assertEqual(snapshot.check_manifest(manifest)["file"], manifest["file"])
        self.assertEqual(os.listdir(self.out).count("catalog.part"), 0)  # no leftovers

    def test_the_same_works_give_the_same_file(self):
        works = [art(i) for i in range(1, 6)]
        first = snapshot.write(works, self.out, "2026-02-03T04:05:06Z")
        second = snapshot.write(works, os.path.join(self.tmp.name, "again"), "2026-02-03T04:05:06Z")
        self.assertEqual(first, second)  # reproducible: no time stamp inside the gzip

    def test_works_that_the_app_would_refuse_are_left_out_and_the_count_stays_true(self):
        manifest = snapshot.write([art(1), art(2, image_id="a/b"), art(3)], self.out, "2026-01-01T00:00:00Z")
        self.assertEqual(manifest["count"], 2)
        reader = Reader(os.path.join(self.out, manifest["file"]))
        self.assertEqual([a.id for a in reader.read_batch(10)], [1, 3])
        self.assertEqual(reader.read_batch(10), [])
        reader.close()

    def test_reads_in_batches_and_tells_the_progress(self):
        works = [art(i) for i in range(1, 8)]
        manifest = snapshot.write(works, self.out, "2026-01-01T00:00:00Z")
        reader = Reader(os.path.join(self.out, manifest["file"]))
        self.assertEqual(reader.count, 7)
        self.assertEqual(reader.progress, 0)
        self.assertEqual(len(reader.read_batch(3)), 3)
        self.assertAlmostEqual(reader.progress, 3 / 7)
        self.assertEqual(len(reader.read_batch(3)), 3)
        self.assertEqual(reader.read_batch(3), [works[6]])
        self.assertEqual(reader.read_batch(3), [])
        self.assertEqual(reader.progress, 1.0)
        reader.close()

    def test_a_bad_line_is_skipped_and_counted(self):
        path = gz_file(
            os.path.join(self.tmp.name, "s.jsonl.gz"),
            [snapshot.to_record(art(1)), "{not json", {"i": 2, "t": "", "g": "x", "r": 1, "p": 1}, snapshot.to_record(art(3))],
        )
        reader = Reader(path)
        self.assertEqual([a.id for a in reader.read_batch(10)], [1, 3])
        self.assertEqual(reader.read_batch(10), [])
        self.assertEqual(reader.skipped, 2)

    def test_a_file_that_cannot_be_trusted_is_refused(self):
        rec = snapshot.to_record(art(1))
        cases = {
            "wrong format": gz_file(os.path.join(self.tmp.name, "a.gz"), [rec], header={"format": 99, "count": 1}),
            "no count": gz_file(os.path.join(self.tmp.name, "b.gz"), [rec], header={"format": 1}),
            "huge count": gz_file(os.path.join(self.tmp.name, "c.gz"), [rec], header={"format": 1, "count": 10**9}),
            "header not JSON": gz_file(os.path.join(self.tmp.name, "d.gz"), [rec], header="{nope"),
            "empty file": gz_file(os.path.join(self.tmp.name, "e.gz"), [], header=""),
        }
        plain = os.path.join(self.tmp.name, "plain.gz")
        open(plain, "wb").write(b"this is not gzip at all")
        cases["not gzip"] = plain
        for name, path in cases.items():
            with self.subTest(name):
                with self.assertRaises(SnapshotError):
                    Reader(path)

    def test_a_header_that_is_too_long_does_not_leave_the_file_open(self):
        path = gz_file(os.path.join(self.tmp.name, "long.gz"), [], header="x" * (snapshot.MAX_LINE + 10))
        opened, real_open = [], gzip.open

        def spy(*args, **kwargs):
            opened.append(real_open(*args, **kwargs))
            return opened[-1]

        with mock.patch.object(gzip, "open", spy), self.assertRaises(SnapshotError):
            Reader(path)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

    def test_a_count_that_is_not_true_is_found_out(self):
        rec = snapshot.to_record(art(1))
        fewer = gz_file(os.path.join(self.tmp.name, "f.gz"), [rec], header={"format": 1, "count": 3})
        reader = Reader(fewer)
        with self.assertRaisesRegex(SnapshotError, "holds 1 works"):
            reader.read_batch(10)
        more = gz_file(os.path.join(self.tmp.name, "m.gz"), [rec, rec, rec], header={"format": 1, "count": 2})
        with self.assertRaisesRegex(SnapshotError, "more works"):
            Reader(more).read_batch(10)

    def test_a_line_that_is_too_long_is_refused(self):
        path = gz_file(os.path.join(self.tmp.name, "l.gz"), ["x" * (snapshot.MAX_LINE + 10)], header={"format": 1, "count": 1})
        with self.assertRaisesRegex(SnapshotError, "longer"):
            Reader(path).read_batch(10)

    def test_a_cut_off_file_is_found_out(self):
        manifest = snapshot.write([art(i) for i in range(1, 300)], self.out, "2026-01-01T00:00:00Z")
        raw = open(os.path.join(self.out, manifest["file"]), "rb").read()
        cut = os.path.join(self.tmp.name, "cut.gz")
        open(cut, "wb").write(raw[: len(raw) // 2])
        with self.assertRaises(SnapshotError):
            Reader(cut).read_batch(1000)


class MuseumTests(unittest.TestCase):
    """Format 2: a snapshot says which museum it is of (the AIC's stays in format 1)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = self.tmp.name

    def cma(self, native=5, **kw):
        fields = dict(source="cma", image_id=f"cma-{native}", image_path="1915.534/1915.534")
        fields.update(kw)
        return art(sources.make_id(1, native), **fields)

    def read(self, name, source):
        reader = snapshot.Reader(os.path.join(self.out, name), source)
        self.addCleanup(reader.close)
        return reader.read_batch(100), reader.skipped

    def first_line(self, name):
        with gzip.open(os.path.join(self.out, name), "rb") as f:
            return json.loads(f.readline())

    def test_the_aic_is_still_written_as_released_versions_read_it(self):
        manifest = snapshot.write([art(1)], self.out, "2026-01-01T00:00:00Z")
        self.assertEqual((manifest["format"], manifest["source"]), (1, snapshot.SOURCE))
        self.assertRegex(manifest["file"], r"^catalog-[0-9a-f]{12}\.jsonl\.gz$")
        self.assertEqual(set(self.first_line(manifest["file"])), {"format", "created", "count"})
        self.assertNotIn("f", snapshot.to_record(art(1)))

    def test_another_museum_has_its_own_files_and_survives_the_round_trip(self):
        works = [self.cma(5), self.cma(6), art(7), self.cma(8, image_id="img-8"), self.cma(9, image_path="")]
        manifest = snapshot.write(works, self.out, "2026-01-01T00:00:00Z", source="cma")
        self.assertEqual((manifest["format"], manifest["count"]), (2, 2))  # not the AIC work, the bare id, no path
        self.assertTrue(manifest["file"].startswith("catalog-cma-"))
        self.assertTrue(os.path.exists(os.path.join(self.out, "manifest-cma.json")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "manifest.json")))
        self.assertEqual(self.first_line(manifest["file"])["source"], "cma")
        self.assertEqual(self.read(manifest["file"], "cma"), (works[:2], 0))
        self.assertEqual(snapshot.check_manifest(manifest)["format"], 2)
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.Reader(os.path.join(self.out, manifest["file"]))  # not the AIC's

    def test_the_aic_can_be_read_in_format_2_too(self):
        header = {"format": 2, "source": "aic", "count": 1}
        gz_file(os.path.join(self.out, "a.gz"), [snapshot.to_record(art(3))], header=header)
        self.assertEqual(self.read("a.gz", "aic"), ([art(3)], 0))

    def test_a_museum_cannot_bring_works_of_another_or_a_path_that_leads_elsewhere(self):
        good = snapshot.to_record(self.cma())
        bad = [
            {**good, "i": 5},  # an AIC id
            {**good, "i": sources.make_id(2, 5)},
            {**good, "i": 1 << 48},  # no number of its own
            {**good, "g": "met-5"},
            *[{**good, "f": path} for path in
              ("/abs", "//host/x", "https://host/x", "a/../b", "..", "a//b", "a/%2e%2e/b", "a%2Fb", "a b", 7, "x" * 501)],
        ]
        for record in bad:
            self.assertIsNone(snapshot.from_record(record, "cma"), record)
        self.assertIsNotNone(snapshot.from_record({**good, "f": "as/original/DP%20(1).jpg"}, "cma"))
        self.assertIsNone(snapshot.from_record(good))  # and the AIC's file cannot bring a CMA work

    def test_manifests_lie_side_by_side(self):
        base = "https://example.org/r/manifest.json"
        self.assertEqual(snapshot.manifest_url(base, "aic"), base)
        for key in ("cma", "met", "rijks"):
            self.assertEqual(snapshot.manifest_url(base, key), f"https://example.org/r/manifest-{key}.json")
        with self.assertRaises(ValueError):
            snapshot.manifest_name("../x")

    def test_tidying_up_after_the_aic_leaves_other_museums_files_alone(self):
        now = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        assets = [{"name": "catalog-cma-" + "a" * 12 + ".jsonl.gz", "createdAt": "2026-01-01T00:00:00Z"}]
        self.assertEqual(prune.stale_assets(assets, set(), now, datetime.timedelta(days=3)), [])


class ManifestTests(unittest.TestCase):
    GOOD = {"format": 1, "created": "2026-01-01T00:00:00Z", "count": 10, "size": 100, "sha256": "a" * 64, "file": "catalog-abc.jsonl.gz"}

    def test_a_good_manifest_passes_and_extras_are_dropped(self):
        checked = snapshot.check_manifest({**self.GOOD, "source": "x", "surprise": [1]})
        self.assertEqual(checked, self.GOOD)

    def test_a_manifest_that_is_not_right_is_refused(self):
        bad = [
            None,
            [],
            {**self.GOOD, "format": 3},
            {**self.GOOD, "format": True},
            {**self.GOOD, "format": "2"},
            {**self.GOOD, "created": ""},
            {**self.GOOD, "count": 0},
            {**self.GOOD, "count": True},
            {**self.GOOD, "size": snapshot.MAX_DOWNLOAD + 1},
            {**self.GOOD, "sha256": "A" * 64},
            {**self.GOOD, "sha256": "a" * 63},
            {**self.GOOD, "file": "../catalog.gz"},
            {**self.GOOD, "file": "sub/catalog.gz"},
            {**self.GOOD, "file": "https://elsewhere.example/catalog.gz"},
            {**self.GOOD, "file": ".hidden"},
            {**self.GOOD, "file": ""},
        ]
        for manifest in bad:
            with self.subTest(manifest=str(manifest)[:70]):
                with self.assertRaises(SnapshotError):
                    snapshot.check_manifest(manifest)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.files: dict[str, tuple[int, bytes]] = {}
        self.unannounced: set[str] = set()  # paths whose answer does not say how long it is
        self.requests: list[str] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        status, body = self.server.files.get(self.path, (404, b""))
        self.send_response(status)
        if self.path not in self.server.unannounced:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class DownloadTests(unittest.TestCase):
    """The real download code against a real (local) server."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.join(self.tmp.name, "work")
        self.server = Server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        out = os.path.join(self.tmp.name, "out")
        self.manifest = snapshot.write([art(i) for i in range(1, 51)], out, "2026-03-04T05:06:07Z")
        self.blob = open(os.path.join(out, self.manifest["file"]), "rb").read()
        self.url = f"{self.server.base}/snap/manifest.json"
        self.serve(self.manifest, self.blob)

    def serve(self, manifest, blob, name=None):
        self.server.files["/snap/manifest.json"] = (200, json.dumps(manifest).encode())
        self.server.files[f"/snap/{name or self.manifest['file']}"] = (200, blob)

    def test_downloads_checks_and_gives_a_file_that_can_be_read(self):
        path, manifest = snapshot.download(self.url, self.work)
        self.assertEqual(manifest["count"], 50)
        self.assertEqual(manifest["created"], "2026-03-04T05:06:07Z")
        reader = Reader(path)
        self.assertEqual(len(reader.read_batch(100)), 50)
        reader.close()
        self.assertEqual(self.server.requests, ["/snap/manifest.json", f"/snap/{self.manifest['file']}"])  # nothing else

    def test_a_missing_manifest_is_a_network_error_not_a_bad_snapshot(self):
        self.server.files.clear()
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            snapshot.download(self.url, self.work)
        self.assertEqual(ctx.exception.code, 404)

    def test_nobody_listening_is_a_network_error(self):
        with self.assertRaises(OSError):
            snapshot.download("http://127.0.0.1:1/manifest.json", self.work)

    def test_a_manifest_that_is_not_json_is_a_bad_snapshot(self):
        self.server.files["/snap/manifest.json"] = (200, b"<html>maintenance</html>")
        with self.assertRaises(SnapshotError):
            snapshot.download(self.url, self.work)

    def test_a_manifest_cannot_send_the_download_elsewhere(self):
        for name in ("../other/catalog.gz", "https://elsewhere.example/catalog.gz", "/etc/passwd"):
            with self.subTest(name):
                self.serve({**self.manifest, "file": name}, self.blob)
                with self.assertRaises(SnapshotError):
                    snapshot.download(self.url, self.work)
        self.assertEqual(self.server.requests.count(f"/snap/{self.manifest['file']}"), 0)

    def test_only_http_and_https_addresses_are_used(self):
        # A complete, valid snapshot on the local disk: it must still not be read through a file: address.
        out = os.path.join(self.tmp.name, "local")
        manifest = snapshot.write([art(1)], out, "2026-01-01T00:00:00Z")
        with self.assertRaisesRegex(SnapshotError, "not http or https"):
            snapshot.download(f"file://{os.path.join(out, 'manifest.json')}", self.work)
        self.assertTrue(os.path.exists(os.path.join(out, manifest["file"])))

    def test_a_stream_that_does_not_stop_is_cut_off_at_the_limit(self):
        self.server.files["/big"] = (200, b"x" * 1_000_000)
        self.server.unannounced.add("/big")  # no Content-Length to go by
        dest = os.path.join(self.tmp.name, "big.part")
        with self.assertRaisesRegex(ValueError, "bigger than"):
            net.download(f"{self.server.base}/big", dest, 10, 1000)
        self.assertLess(os.path.getsize(dest), 1000 + (1 << 16) + 1)  # a chunk over, not the megabyte

    def test_a_file_that_announces_too_much_is_not_even_started(self):
        self.server.files["/big"] = (200, b"x" * 5000)
        dest = os.path.join(self.tmp.name, "big2.part")
        with self.assertRaisesRegex(ValueError, "5000 bytes"):
            net.download(f"{self.server.base}/big", dest, 10, 1000)
        self.assertFalse(os.path.exists(dest))

    def test_a_file_that_differs_from_its_manifest_is_refused_and_removed(self):
        damaged = bytearray(self.blob)
        damaged[len(damaged) // 2] ^= 0xFF  # one flipped byte, same size
        self.serve(self.manifest, bytes(damaged))
        with self.assertRaisesRegex(SnapshotError, "not what the manifest"):
            snapshot.download(self.url, self.work)
        self.assertEqual(os.listdir(self.work), [])

    def test_a_file_bigger_than_announced_is_refused(self):
        self.serve(self.manifest, self.blob + b"x" * 1000)
        with self.assertRaises(SnapshotError):
            snapshot.download(self.url, self.work)
        self.assertEqual(os.listdir(self.work), [])

    def test_a_file_that_is_too_short_is_refused(self):
        self.serve(self.manifest, self.blob[:-10])
        with self.assertRaises(SnapshotError):
            snapshot.download(self.url, self.work)

    def test_half_finished_downloads_of_earlier_runs_are_removed(self):
        os.makedirs(self.work)
        stale = os.path.join(self.work, "snapshot-old.part")
        keep = os.path.join(self.work, "something-else.txt")
        open(stale, "wb").write(b"x")
        open(keep, "wb").write(b"y")
        path, _ = snapshot.download(self.url, self.work)
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(keep))  # only its own leftovers
        os.remove(path)


class BuildToolTests(unittest.TestCase):
    """tools/build_snapshot.py on a made-up dump, as folder and as archive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.files = {  # name inside the dump -> content
            "json/artworks/1.json": json.dumps(api_item(1, "2026-01-05")),
            "json/artworks/2.json": json.dumps({"data": api_item(2, "2026-03-01")}),  # in the API's wrapper
            "json/artworks/3.json": json.dumps(api_item(3, "2026-02-01")),
            "json/artworks/4.json": json.dumps(api_item(4, image=False)),  # nothing to show
            "json/artworks/5.json": "{this is not json",
            "json/artworks/notes.json": json.dumps(api_item(6)),  # not a record file
            "json/artists/7.json": json.dumps(api_item(7)),  # another resource
            "json/info.json": "{}",
        }

    def folder(self) -> str:
        root = os.path.join(self.tmp.name, "dump")
        for name, content in self.files.items():
            os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
            open(os.path.join(root, name), "w").write(content)
        return root

    def archive(self, prefix="artic-api-data/") -> str:
        path = os.path.join(self.tmp.name, "dump.tar.bz2")
        with tarfile.open(path, "w:bz2") as tar:
            for name, content in self.files.items():
                raw = content.encode()
                info = tarfile.TarInfo(prefix + name)
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
        return path

    def works_of(self, out: str, manifest: dict) -> list[data.Artwork]:
        reader = Reader(os.path.join(out, manifest["file"]))
        works = reader.read_batch(100)
        reader.close()
        return works

    def test_a_folder_becomes_a_snapshot_with_the_most_recent_works_first(self):
        out = os.path.join(self.tmp.name, "out")
        manifest = build_snapshot.build(self.folder(), out, "2026-04-01T00:00:00Z", min_count=1)
        self.assertEqual(manifest["count"], 3)  # 1, 2 and 3; not the one without an image, the broken one, the others
        works = self.works_of(out, manifest)
        self.assertEqual([a.id for a in works], [2, 3, 1])  # updated 03-01, 02-01, 01-05
        self.assertEqual(works[0].artist, "Artist 2 (French, 1800–1900)")  # parsed as the app parses the API
        self.assertEqual(works[0].style, "Impressionism")

    def test_an_archive_gives_the_same_snapshot_as_the_folder(self):
        from_folder = build_snapshot.build(self.folder(), os.path.join(self.tmp.name, "o1"), "2026-04-01T00:00:00Z", 1)
        from_archive = build_snapshot.build(self.archive(), os.path.join(self.tmp.name, "o2"), "2026-04-01T00:00:00Z", 1)
        self.assertEqual(from_folder, from_archive)
        # the dump's top folder may be called anything, or be missing
        bare = build_snapshot.build(self.archive(prefix=""), os.path.join(self.tmp.name, "o3"), "2026-04-01T00:00:00Z", 1)
        self.assertEqual(bare, from_folder)

    def test_a_dump_with_far_too_few_works_is_not_published(self):
        out = os.path.join(self.tmp.name, "out")
        with self.assertRaises(SystemExit) as ctx:
            build_snapshot.build(self.folder(), out, "2026-04-01T00:00:00Z", min_count=50_000)
        self.assertIn("not publishing", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(out, "manifest.json")))

    def test_a_folder_without_works_is_an_error(self):
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        with self.assertRaises(SystemExit):
            list(build_snapshot.raw_records(empty))

    def test_the_tool_runs_from_the_command_line(self):
        import subprocess

        out = os.path.join(self.tmp.name, "cli")
        script = os.path.join(os.path.dirname(__file__), "..", "tools", "build_snapshot.py")
        done = subprocess.run([sys.executable, script, self.folder(), out, "--min-count", "1", "--created", "2026-05-05T00:00:00Z"],
                              capture_output=True, text=True)  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("3 works", done.stdout)
        self.assertEqual(json.load(open(os.path.join(out, "manifest.json")))["created"], "2026-05-05T00:00:00Z")


class PruneToolTests(unittest.TestCase):
    """tools/prune_snapshot_assets.py: an old data file stays while an app may still be on its way to it."""

    NOW = datetime.datetime(2026, 12, 21, 4, 40, tzinfo=datetime.timezone.utc)
    GRACE = datetime.timedelta(days=3)

    @staticmethod
    def name(letter):
        return f"catalog-{letter * 12}.jsonl.gz"

    def asset(self, name, days_old):
        created = self.NOW - datetime.timedelta(days=days_old)
        return {"name": name, "createdAt": created.strftime("%Y-%m-%dT%H:%M:%SZ")}

    def test_old_files_go_but_the_new_one_the_replaced_one_and_young_ones_stay(self):
        a, b, c, d, e = (self.name(x) for x in "abcde")
        assets = [self.asset(a, 21), self.asset(b, 14), self.asset(c, 7), self.asset(d, 1), self.asset(e, 0)]
        # e is new, c was named by the manifest that was replaced, d is younger than three days
        stale = prune.stale_assets(assets, {e, c}, self.NOW, self.GRACE)
        self.assertEqual(stale, [a, b])

    def test_only_data_files_are_ever_touched(self):
        assets = [
            self.asset("manifest.json", 99), self.asset("notes.txt", 99), self.asset("catalog-xyz.jsonl.gz", 99),
            self.asset("catalog-" + "a" * 12 + ".jsonl.gz.sig", 99), self.asset(self.name("f"), 99), "junk", {},
        ]  # fmt: skip
        self.assertEqual(prune.stale_assets(assets, set(), self.NOW, self.GRACE), [self.name("f")])

    def test_a_file_with_no_readable_date_is_kept(self):
        for created in (None, "", "yesterday", 17):
            with self.subTest(created=created):
                assets = [{"name": self.name("a"), "createdAt": created}]
                self.assertEqual(prune.stale_assets(assets, set(), self.NOW, self.GRACE), [])

    def test_two_runs_in_a_row_do_not_delete_each_others_work(self):
        a, b, c = (self.name(x) for x in "abc")  # b was published an hour ago, c now; a was the one before b
        assets = [self.asset(a, 7), self.asset(b, 1 / 24), self.asset(c, 0)]
        self.assertEqual(prune.stale_assets(assets, {c, b}, self.NOW, self.GRACE), [a])
        self.assertEqual(prune.stale_assets(assets, {c}, self.NOW, self.GRACE), [a])  # b is young: kept anyway

    def test_the_race_that_this_closes_replayed_over_three_weekly_runs(self):
        """A client that read manifest N finds the file of N for the whole of the next run."""
        release: dict[str, datetime.datetime] = {}
        published = None  # the data file that the manifest names
        for week, letter in enumerate("abc"):
            now = self.NOW + datetime.timedelta(days=7 * week)
            before, published = published, self.name(letter)
            release[published] = now
            assets = [{"name": n, "createdAt": t.strftime("%Y-%m-%dT%H:%M:%SZ")} for n, t in release.items()]
            for gone in prune.stale_assets(assets, {published, before} - {None}, now, self.GRACE):
                del release[gone]
            if before:
                self.assertIn(before, release, f"run {week + 1} deleted the file that the manifest it replaced names")
        self.assertEqual(sorted(release), [self.name("b"), self.name("c")])  # a is gone: its time had passed

    @staticmethod
    def manifest(name):
        return json.dumps({"file": name})

    def run_tool(self, new, before, assets, **kw):
        import contextlib

        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        paths = []
        for name, content in (("new.json", new), ("before.json", before)):
            path = os.path.join(folder, name)
            if content is not None:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
            paths.append(path)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = prune.main(
                ["--new", paths[0], "--before", paths[1]], stdin=io.StringIO(json.dumps({"assets": assets})), now=self.NOW, **kw
            )
        return code, out.getvalue().split(), err.getvalue()

    def test_the_command_prints_the_names_to_delete(self):
        a, b, c = (self.name(x) for x in "abc")
        code, out, _ = self.run_tool(self.manifest(c), self.manifest(b), [self.asset(a, 30), self.asset(b, 7), self.asset(c, 0)])
        self.assertEqual((code, out), (0, [a]))

    def test_nothing_is_deleted_when_the_replaced_manifest_cannot_be_read(self):
        a, c = self.name("a"), self.name("c")
        assets = [self.asset(a, 30), self.asset(c, 0)]
        for before in (None, "not json", "[]", self.manifest("../../etc/passwd"), self.manifest(7)):
            with self.subTest(before=before):
                code, out, err = self.run_tool(self.manifest(c), before, assets)
                self.assertEqual((code, out), (0, []))
                self.assertIn("nothing is deleted", err)

    def test_the_command_fails_without_a_usable_new_manifest_or_list(self):
        a, b = self.name("a"), self.name("b")
        code, out, _ = self.run_tool(None, self.manifest(b), [self.asset(a, 30)])
        self.assertEqual((code, out), (1, []))
        code, out, _ = self.run_tool(self.manifest(b), self.manifest(a), [])
        self.assertEqual((code, out), (0, []))
        code, out, err = self.run_tool(self.manifest(b), self.manifest(a), "not a list at all")
        self.assertEqual((code, out), (1, []))
        self.assertIn("nothing is deleted", err)
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):  # argparse: a missing option
            prune.main(["--new", "x"])

    def test_the_workflow_deletes_only_what_the_tool_names(self):
        path = os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "snapshot.yml")
        with open(path, encoding="utf-8") as f:
            workflow = f.read()
        self.assertIn('tools/prune_snapshot_assets.py --new "out/$MANIFEST" --before "before/$MANIFEST"', workflow)
        self.assertEqual(workflow.count("delete-asset"), 1)  # and that one is fed by the tool
        self.assertRegex(workflow, r"prune_snapshot_assets\.py[^\n]*\\\n\s*\| while read -r old; do gh release delete-asset")
        self.assertLess(workflow.index('gh release download catalog-snapshot --pattern "$MANIFEST"'), workflow.index("--clobber"))


class CheckSnapshotUrlTests(unittest.TestCase):
    """tools/check_snapshot_url.py: the address of the snapshot, and a snapshot that the app can really read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def serve(self, directory: str) -> str:
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=directory))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/manifest.json"

    def test_the_snapshot_of_another_museum_can_be_read_back_too(self):
        out = os.path.join(self.tmp.name, "cma")
        work = art(sources.make_id(1, 5), source="cma", image_id="cma-5", image_path="1/1")
        snapshot.write([work], out, "2026-01-01T00:00:00Z", source="cma")
        base = self.serve(out).rsplit("/", 1)[0] + "/manifest.json"
        url = snapshot.manifest_url(base, "cma")
        self.assertIn("1 works", check_snapshot_url.verify(url, min_count=1, museum="cma"))
        with self.assertRaises(snapshot.SnapshotError):
            check_snapshot_url.verify(url, min_count=1)  # it is not the AIC's

    def test_the_address_in_the_app_must_be_the_one_the_repository_publishes_to(self):
        repo = "someone/artwaita"
        good = f"https://github.com/{repo}/releases/download/catalog-snapshot/manifest.json"
        self.assertIsNone(check_snapshot_url.check_address(good, repo))
        problem = check_snapshot_url.check_address(good, "other/artwaita")
        self.assertIn("other/artwaita", problem)
        self.assertIn(good, problem)  # says both addresses, so the fix is obvious
        self.assertIsNotNone(check_snapshot_url.check_address(good.replace("catalog-snapshot", "latest"), repo))

    def test_the_address_in_the_app_is_the_one_this_repository_would_publish_to(self):
        owner_repo = data.SNAPSHOT_URL.split("github.com/", 1)[1].split("/releases/", 1)[0]
        self.assertIsNone(check_snapshot_url.check_address(data.SNAPSHOT_URL, owner_repo))  # same shape as the workflow's

    def test_a_good_snapshot_passes(self):
        out = os.path.join(self.tmp.name, "out")
        snapshot.write([art(i) for i in range(1, 8)], out, "2026-04-01T00:00:00Z")
        summary = check_snapshot_url.verify(self.serve(out), min_count=1)
        self.assertIn("7 works", summary)

    def test_a_snapshot_that_is_too_small_is_refused(self):
        out = os.path.join(self.tmp.name, "out")
        snapshot.write([art(1)], out, "2026-04-01T00:00:00Z")
        with self.assertRaises(SnapshotError):
            check_snapshot_url.verify(self.serve(out), min_count=100)

    def test_a_file_that_is_not_what_the_manifest_says_is_refused(self):
        out = os.path.join(self.tmp.name, "out")
        manifest = snapshot.write([art(i) for i in range(1, 8)], out, "2026-04-01T00:00:00Z")
        with open(os.path.join(out, manifest["file"]), "ab") as f:
            f.write(b"damage")
        with self.assertRaises(SnapshotError):
            check_snapshot_url.verify(self.serve(out), min_count=1)

    def test_a_missing_release_is_an_error_not_a_pass(self):
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        with self.assertRaises(OSError):  # HTTP 404: the app would fall back to the museum's API
            check_snapshot_url.verify(self.serve(empty), min_count=1)


if __name__ == "__main__":
    unittest.main()
