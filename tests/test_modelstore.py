"""The download of the search model: a local server that can be asked for a range, that can hang up half way, that can
ignore the range, and files that are small but are checked exactly as the real ones are."""

from __future__ import annotations

import dataclasses
import hashlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from artwaita import embedding, modelstore, net  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import pin_model  # noqa: E402

FILES = {
    "/graph.onnx": bytes(range(256)) * 40,  # 10,240 bytes
    "/graph.onnx_data": os.urandom(300_000),
    "/tok.json": b'{"tokenizer": "yes"}' * 500,
}


def sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class Server:
    """Serves FILES. Knobs: `ignore_range`, `hang_up_after` (bytes sent before the connection is dropped, once),
    `range_not_satisfiable`. Remembers what it was asked."""

    def __init__(self):
        self.requests: list[tuple[str, str | None]] = []  # (path, Range header)
        self.ignore_range = False
        self.range_not_satisfiable = False
        self.hang_up_after: int | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                payload = FILES.get(self.path)
                wanted = self.headers.get("Range")
                outer.requests.append((self.path, wanted))
                if payload is None:
                    self.send_error(404)
                    return
                start = 0
                if wanted and not outer.ignore_range:
                    if outer.range_not_satisfiable:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(payload)}")  # as a real server says it
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    start = int(wanted.split("=")[1].rstrip("-"))
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                else:
                    self.send_response(200)
                body = payload[start:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if outer.hang_up_after is not None:
                    cut, outer.hang_up_after = outer.hang_up_after, None
                    self.wfile.write(body[:cut])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)  # hang up with the promise of more
                    return
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=lambda: self.httpd.serve_forever(poll_interval=0.01), daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.addCleanup(self.server.close)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.join(self._tmp.name, "models", "m")


class ResumableDownloadTests(Base):
    def get(self, path="/graph.onnx_data", **kw):
        dest = os.path.join(self._tmp.name, "file.part")
        return dest, lambda **more: net.download_resumable(self.server.url + path, dest, 5, 10_000_000, **{**kw, **more})

    def test_a_whole_file_comes_with_its_checksum_and_progress(self):
        dest, run = self.get()
        seen = []
        digest, size = run(progress=seen.append)
        payload = FILES["/graph.onnx_data"]
        self.assertEqual((digest, size), (sha(payload), len(payload)))
        self.assertEqual(open(dest, "rb").read(), payload)
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(seen[-1], len(payload))

    def test_a_half_file_is_continued_with_a_range_request_and_the_checksum_covers_all_of_it(self):
        dest, run = self.get()
        payload = FILES["/graph.onnx_data"]
        with open(dest, "wb") as f:
            f.write(payload[:123_456])
        digest, size = run()
        self.assertEqual((digest, size), (sha(payload), len(payload)))
        self.assertEqual(open(dest, "rb").read(), payload)
        self.assertEqual(self.server.requests, [("/graph.onnx_data", "bytes=123456-")])

    def test_a_server_that_ignores_the_range_gives_the_whole_file_and_it_is_not_doubled(self):
        dest, run = self.get()
        payload = FILES["/graph.onnx_data"]
        with open(dest, "wb") as f:
            f.write(payload[:1000])
        self.server.ignore_range = True
        digest, size = run()
        self.assertEqual((digest, size), (sha(payload), len(payload)))
        self.assertEqual(os.path.getsize(dest), len(payload))

    def test_a_half_file_that_the_server_cannot_continue_is_started_again(self):
        dest, run = self.get()
        payload = FILES["/graph.onnx_data"]
        with open(dest, "wb") as f:
            f.write(b"junk" * 100)
        self.server.range_not_satisfiable = True
        digest, size = run()
        self.assertEqual((digest, size), (sha(payload), len(payload)))
        self.assertEqual(open(dest, "rb").read(), payload)

    def test_a_file_that_is_already_whole_is_not_downloaded_again(self):
        dest, run = self.get()
        payload = FILES["/graph.onnx_data"]
        with open(dest, "wb") as f:
            f.write(payload)  # the last try ended after the last byte
        self.server.range_not_satisfiable = True  # nothing is left to send
        seen = []
        digest, size = run(progress=seen.append)
        self.assertEqual((digest, size), (sha(payload), len(payload)))
        self.assertEqual(open(dest, "rb").read(), payload)  # kept
        self.assertEqual(self.server.requests, [("/graph.onnx_data", f"bytes={len(payload)}-")])  # one request only
        self.assertEqual(seen, [len(payload)])

    def test_a_dropped_connection_leaves_the_half_file_and_the_next_try_finishes_it(self):
        dest, run = self.get()
        payload = FILES["/graph.onnx_data"]
        self.server.hang_up_after = 100_000
        with self.assertRaises(ConnectionError):  # TruncatedError is one
            run()
        got = os.path.getsize(dest)
        self.assertTrue(0 < got < len(payload))
        digest, size = run()
        self.assertEqual((digest, size), (sha(payload), len(payload)))
        self.assertEqual(self.server.requests[-1], ("/graph.onnx_data", f"bytes={got}-"))

    def test_the_download_can_be_stopped_and_what_arrived_stays(self):
        dest, run = self.get()
        calls = []
        with self.assertRaises(net.Cancelled):
            run(cancelled=lambda: (calls.append(1), len(calls) > 3)[1])
        self.assertTrue(os.path.exists(dest))
        self.assertLess(os.path.getsize(dest), len(FILES["/graph.onnx_data"]))

    def test_a_file_bigger_than_allowed_is_refused(self):
        dest, run = self.get()
        with self.assertRaises(ValueError):
            net.download_resumable(self.server.url + "/graph.onnx_data", dest, 5, 1000)

    def test_a_missing_file_is_an_http_error(self):
        dest, run = self.get("/nope")
        with self.assertRaises(urllib.error.HTTPError):
            run()


class StoreTests(Base):
    def spec(self, **change) -> embedding.ModelSpec:
        files = tuple(
            embedding.ModelFile(path.lstrip("/"), self.server.url + path, sha(payload), len(payload))
            for path, payload in FILES.items()
        )
        return dataclasses.replace(embedding.MODEL, id="test", files=files, graph="graph.onnx", tokenizer="tok.json", **change)

    def store(self, **change) -> modelstore.ModelStore:
        return modelstore.ModelStore(self.dir, self.spec(**change))

    def test_the_files_are_downloaded_checked_and_recorded(self):
        store = self.store()
        self.assertFalse(store.is_complete())
        seen = []
        store.download(lambda done, total: seen.append((done, total)))
        self.assertTrue(store.is_complete())
        for path, payload in FILES.items():
            self.assertEqual(open(os.path.join(self.dir, path.lstrip("/")), "rb").read(), payload)
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".part")], [])
        total = sum(len(p) for p in FILES.values())
        self.assertEqual(seen[-1], (total, total))
        self.assertEqual([d for d, _ in seen], sorted(d for d, _ in seen))
        self.assertEqual(store.remaining_bytes(), 0)

    def test_a_second_download_asks_for_nothing(self):
        store = self.store()
        store.download()
        count = len(self.server.requests)
        store.download()
        self.assertEqual(len(self.server.requests), count)

    def test_a_connection_that_drops_in_the_second_file_costs_only_the_rest_next_time(self):
        store = self.store()
        self.server.requests.clear()
        self.server.hang_up_after = None
        original = self.server.hang_up_after
        # the first file is fine, the second is cut after 50,000 bytes
        calls = {"n": 0}
        real_get = net.download_resumable

        def flaky(url, dest, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                self.server.hang_up_after = 50_000
            return real_get(url, dest, *a, **kw)

        with mock.patch.object(net, "download_resumable", flaky):
            with self.assertRaises(ConnectionError):
                store.download()
        self.assertIsNone(original)
        self.assertFalse(store.is_complete())
        done = len(FILES["/graph.onnx"]) + 50_000
        self.assertEqual(store.remaining_bytes(), sum(len(p) for p in FILES.values()) - done)
        self.server.requests.clear()
        store.download()
        self.assertTrue(store.is_complete())
        asked = [path for path, _ in self.server.requests]
        self.assertNotIn("/graph.onnx", asked)  # the first file was not fetched again
        self.assertEqual(self.server.requests[0][1], "bytes=50000-")  # the second was continued

    def test_a_file_with_the_wrong_checksum_is_thrown_away_and_the_download_fails(self):
        files = list(self.spec().files)
        files[1] = dataclasses.replace(files[1], sha256="0" * 64)
        store = modelstore.ModelStore(self.dir, dataclasses.replace(self.spec(), files=tuple(files)))
        with self.assertRaises(modelstore.ModelCorrupt):
            store.download()
        self.assertFalse(os.path.exists(os.path.join(self.dir, "graph.onnx_data")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "graph.onnx_data.part")))
        self.assertFalse(store.is_complete())

    def test_a_file_of_the_wrong_size_is_corrupt_too(self):
        files = list(self.spec().files)
        files[2] = dataclasses.replace(files[2], size=files[2].size + 5)
        store = modelstore.ModelStore(self.dir, dataclasses.replace(self.spec(), files=tuple(files)))
        with self.assertRaises(modelstore.ModelCorrupt):
            store.download()

    def test_a_model_that_is_not_pinned_is_not_downloaded_at_all(self):
        files = list(self.spec().files)
        files[0] = dataclasses.replace(files[0], sha256="")
        store = modelstore.ModelStore(self.dir, dataclasses.replace(self.spec(), files=tuple(files)))
        with self.assertRaises(modelstore.ModelNotPinned):
            store.download()
        self.assertEqual(self.server.requests, [])
        self.assertFalse(os.path.exists(self.dir))
        self.assertFalse(store.is_complete())

    def test_a_disk_without_room_is_said_before_a_byte_is_fetched(self):
        store = self.store()
        with mock.patch.object(shutil, "disk_usage", return_value=shutil._ntuple_diskusage(100, 99, 1)):
            with self.assertRaises(modelstore.NotEnoughSpace):
                store.download()
        self.assertEqual(self.server.requests, [])

    def test_files_that_are_there_but_were_never_recorded_are_checked_not_fetched(self):
        store = self.store()
        store.download()
        os.remove(os.path.join(self.dir, modelstore.VERIFIED))  # the record was lost
        self.assertFalse(store.is_complete())
        self.server.requests.clear()
        store.download()
        self.assertEqual(self.server.requests, [])
        self.assertTrue(store.is_complete())

    def test_a_file_that_was_cut_or_changed_after_the_download_is_fetched_again(self):
        store = self.store()
        store.download()
        with open(os.path.join(self.dir, "graph.onnx_data"), "r+b") as f:
            f.truncate(1000)
        self.assertFalse(store.is_complete())
        self.server.requests.clear()
        store.download()
        self.assertTrue(store.is_complete())
        self.assertEqual([p for p, _ in self.server.requests], ["/graph.onnx_data"])

    def test_a_record_made_for_another_model_counts_for_nothing(self):
        store = self.store()
        store.download()
        self.assertTrue(store.is_complete())
        other = modelstore.ModelStore(self.dir, dataclasses.replace(store.spec, prompts=2))
        self.assertFalse(other.is_complete())

    def test_a_damaged_record_is_a_missing_one(self):
        store = self.store()
        store.download()
        with open(os.path.join(self.dir, modelstore.VERIFIED), "w") as f:
            f.write("{not json")
        self.assertFalse(store.is_complete())
        with open(os.path.join(self.dir, modelstore.VERIFIED), "w") as f:
            json.dump({"tag": store.spec.tag(), "files": "oops"}, f)
        self.assertFalse(store.is_complete())

    def test_removal_takes_everything_and_the_size_on_disk_is_known(self):
        store = self.store()
        store.download()
        self.assertGreaterEqual(store.disk_bytes(), sum(len(p) for p in FILES.values()))
        store.remove()
        self.assertFalse(os.path.exists(self.dir))
        self.assertEqual(store.disk_bytes(), 0)
        store.remove()  # again: nothing to remove, no error
        self.assertEqual(store.remaining_bytes(), sum(len(p) for p in FILES.values()))

    def test_cancelling_keeps_what_has_arrived_for_the_next_time(self):
        store = self.store()
        n = {"calls": 0}

        def cancelled():
            n["calls"] += 1
            return n["calls"] > 5

        with self.assertRaises(net.Cancelled):
            store.download(cancelled=cancelled)
        self.assertFalse(store.is_complete())
        self.assertLess(store.remaining_bytes(), sum(len(p) for p in FILES.values()))


class PinToolTests(Base):
    def spec(self, **change):
        files = tuple(
            embedding.ModelFile(path.lstrip("/"), self.server.url + path, sha(payload), len(payload))
            for path, payload in FILES.items()
        )
        return dataclasses.replace(embedding.MODEL, files=files, **change)

    def run_tool(self, *argv, spec=None):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = pin_model.main(list(argv), spec or self.spec())
        return code, out.getvalue()

    def test_files_that_match_the_numbers_in_the_code_are_ok(self):
        code, out = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(out.count(": ok"), 3)
        self.assertEqual(len(self.server.requests), 3)  # it fetched them itself

    def test_a_file_that_differs_is_named_with_both_numbers_and_the_exit_code_says_so(self):
        files = list(self.spec().files)
        files[1] = dataclasses.replace(files[1], sha256="0" * 64, size=files[1].size + 1)
        code, out = self.run_tool(spec=dataclasses.replace(self.spec(), files=tuple(files)))
        self.assertEqual(code, 1)
        self.assertIn("graph.onnx_data: DIFFERS", out)
        self.assertIn("0" * 64, out)
        self.assertIn(sha(FILES["/graph.onnx_data"]), out)
        self.assertEqual(out.count(": ok"), 2)

    def test_files_that_are_already_on_disk_are_checked_without_the_network(self):
        folder = os.path.join(self._tmp.name, "have")
        os.makedirs(folder)
        for path, payload in FILES.items():
            with open(os.path.join(folder, path.lstrip("/")), "wb") as f:
                f.write(payload)
        code, out = self.run_tool(folder)
        self.assertEqual((code, self.server.requests), (0, []))

    def test_print_gives_the_numbers_of_the_files_as_they_are(self):
        code, out = self.run_tool("--print")
        self.assertEqual(code, 0)
        self.assertIn(sha(FILES["/graph.onnx_data"]), out)
        self.assertIn(f"{len(FILES['/graph.onnx_data']):_}", out)


if __name__ == "__main__":
    unittest.main()
