"""The snapshot builders (tools/sources/) on made-up answers shaped like the museums' documentation."""

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools", "sources"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import cma  # noqa: E402
import common  # noqa: E402
import met  # noqa: E402
import prune_snapshot_assets as prune  # noqa: E402
import rijks  # noqa: E402
from artwaita import snapshot, sources  # noqa: E402


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state.jsonl.gz")

    def published(self, records, museum):
        out = os.path.join(self.tmp.name, "out")
        manifest = common.publish(records, out, museum, "https://example.org", min_count=1)
        reader = snapshot.Reader(os.path.join(out, manifest["file"]), museum)
        self.addCleanup(reader.close)
        works = reader.read_batch(1000)
        self.assertEqual((reader.skipped, len(works)), (0, manifest["count"]))
        return works


class ClevelandTests(Temp):
    def item(self, n, **kw):
        base = f"https://openaccess-cdn.clevelandart.org/1998.{n}/1998.{n}"
        item = {
            "id": n, "share_license_status": "CC0", "title": f"Lake {n}", "creation_date": "1500s",
            "creators": [{"description": "Song Xu (Chinese)"}], "culture": ["China"], "technique": "ink",
            "department": "Chinese Art", "description": "A lake.", "updated_at": "2026-01-01",
            "images": {
                "web": {"url": f"{base}_web.jpg", "width": "956", "height": "893"},
                "print": {"url": f"{base}_print.jpg"},
            },
        }  # fmt: skip
        item.update(kw)
        return item

    def test_only_cc0_works_with_both_files_are_taken(self):
        elsewhere = {"web": {"url": "https://example.org/a_web.jpg"}, "print": {"url": "https://example.org/a_print.jpg"}}
        pages = [
            [self.item(1), self.item(2, share_license_status="Copyrighted"), self.item(3, images=None)],
            [self.item(4, images=elsewhere), self.item(5, title=""), self.item(6)],
            [],
        ]
        asked = []

        def fetch(url):
            asked.append(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)))
            return json.dumps({"data": pages[len(asked) - 1]}).encode()

        works = self.published(cma.collect(fetch), "cma")
        self.assertEqual([sources.split_id(a.id) for a in works], [(1, 1), (1, 6)])
        self.assertEqual((works[0].image_path, works[0].style, works[0].public_domain), ("1998.1/1998.1", "Chinese Art", True))
        self.assertEqual([q["skip"] for q in asked], ["0", "3", "6"])
        self.assertEqual(asked[0]["cc0"], "1")

    def test_a_snapshot_that_shrank_is_not_published(self):
        previous = os.path.join(self.tmp.name, "manifest-cma.json")
        with open(previous, "w") as f:
            json.dump({"count": 100}, f)
        with self.assertRaises(SystemExit):
            common.publish([cma.work(self.item(1))], self.tmp.name, "cma", "x", 1, previous)


class MetTests(Temp):
    def setUp(self):
        super().setUp()
        self.listed = [1, 2, 3, 4]
        self.changed: list[int] = []
        self.asked: list[str] = []
        self.refuse: set[int] = set()

    def fetch(self, url):
        tail = url[len(met.API) :]
        self.asked.append(tail)
        if not tail:
            return json.dumps({"objectIDs": self.listed}).encode()
        if tail.startswith("?metadataDate="):
            return json.dumps({"objectIDs": self.changed}).encode()
        n = int(tail[1:])
        if n in self.refuse:
            raise common.Blocked("403")
        if n == 3:
            raise urllib.error.HTTPError(url, 404, "Not a valid object", {}, None)
        crd = "https://images.metmuseum.org/CRDImages/ep"
        return json.dumps({
            "objectID": n, "isPublicDomain": n != 2, "title": f"Field {n}", "department": "European Paintings",
            "primaryImage": f"{crd}/original/DT {n}.jpg", "primaryImageSmall": f"{crd}/web-large/DT {n}.jpg",
            "measurements": [{"elementMeasurements": {"Width": 20, "Height": 10}}], "tags": [{"term": "Birds"}],
        }).encode()  # fmt: skip

    def crawl(self, **kw):
        fields = dict(minutes=1, every=6, workers=1)
        fields.update(kw)
        return met.crawl(self.fetch, self.state, **fields)

    def numbers(self, records):
        return sorted(sources.split_id(i)[1] for i in records)

    def test_a_first_pass_then_only_what_changed(self):
        _meta, records, fresh = self.crawl()
        self.assertEqual((fresh, self.numbers(records)), (True, [1, 4]))
        work = self.published(records.values(), "met")[0]
        self.assertEqual((work.image_path, work.ratio, work.alt), ("ep/DT%201.jpg", 2.0, "Birds"))
        self.asked.clear()
        self.assertFalse(self.crawl()[2])  # up to date: not one request
        self.assertEqual(self.asked, [])
        self.listed, self.changed = [2, 4, 5], [5]
        _meta, records, fresh = self.crawl(every=0)
        self.assertEqual((fresh, self.numbers(records)), (True, [4, 5]))  # 1 left the list
        self.assertEqual([a for a in self.asked if a.startswith("/")], ["/5"])

    def test_a_run_that_ran_out_of_time_or_was_refused_is_gone_on_with(self):
        _meta, records, fresh = self.crawl(minutes=0)
        self.assertEqual((fresh, records), (False, {}))
        self.refuse = {4}
        with self.assertRaises(common.Blocked):
            self.crawl()
        self.refuse = set()
        _meta, records, fresh = self.crawl()
        self.assertEqual((fresh, self.numbers(records)), (True, [1, 4]))


class RijksTests(Temp):
    def record(self, n, rights="http://creativecommons.org/publicdomain/mark/1.0/", status="", picture=True):
        shown = f'<edm:isShownBy rdf:resource="https://iiif.micr.io/Ab{n}/full/max/0/default.jpg"/>' if picture else ""
        body = "" if status else f"""<metadata><rdf:RDF><ore:Aggregation>
          <edm:aggregatedCHO><edm:ProvidedCHO rdf:about="https://id.rijksmuseum.nl/{n}">
            <dc:title xml:lang="nl">Nacht {n}</dc:title><dc:title xml:lang="en">Night {n}</dc:title>
            <dc:creator rdf:resource="https://id.rijksmuseum.nl/21"/>
            <dcterms:created xml:lang="en">1642</dcterms:created>
          </edm:ProvidedCHO></edm:aggregatedCHO>{shown}<edm:rights rdf:resource="{rights}"/>
          </ore:Aggregation><edm:Agent rdf:about="https://id.rijksmuseum.nl/21">
            <skos:prefLabel xml:lang="en">Rembrandt</skos:prefLabel></edm:Agent></rdf:RDF></metadata>"""
        status = f' status="{status}"' if status else ""
        return (f"<record><header{status}><identifier>https://id.rijksmuseum.nl/{n}</identifier>"
                f"<datestamp>2026-01-01T00:00:00Z</datestamp></header>{body}</record>")  # fmt: skip

    def page(self, records, token="", error=""):
        spaces = " ".join(f'xmlns:{k}="{v}"' for k, v in rijks.NS.items() if k != "oai")
        inside = (f'<error code="{error}">x</error>' if error else
                  f"<ListRecords>{''.join(records)}<resumptionToken>{token}</resumptionToken></ListRecords>")  # fmt: skip
        return f'<OAI-PMH xmlns="{rijks.NS["oai"]}" {spaces}>{inside}</OAI-PMH>'.encode()

    def test_harvest_follows_the_token_takes_public_pictures_and_honours_deletions(self):
        pages = [
            self.page([self.record(1), self.record(2, rights="http://rightsstatements.org/vocab/InC/1.0/")], "T1"),
            self.page([self.record(3, picture=False), self.record(4)]),
        ]
        asked = []

        def fetch(url, _accept):
            asked.append(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)))
            return pages.pop(0)

        _meta, records, fresh = rijks.harvest(fetch, self.state, minutes=1, every=6)
        self.assertTrue(fresh)
        works = self.published(records.values(), "rijks")
        self.assertEqual([(a.title, a.artist, a.year, a.image_id) for a in works][0], ("Night 1", "Rembrandt", "1642", "rijks-Ab1"))
        self.assertEqual(len(works), 2)
        self.assertEqual(asked[1], {"verb": "ListRecords", "resumptionToken": "T1"})
        pages[:] = [self.page([self.record(1, status="deleted")])]
        meta, records, _fresh = rijks.harvest(fetch, self.state, minutes=1, every=0)
        self.assertIn("from", asked[-1])
        self.assertEqual([sources.split_id(i)[1] for i in records], [4])
        pages[:] = [self.page([], error="noRecordsMatch")]
        self.assertEqual(len(rijks.harvest(fetch, self.state, minutes=1, every=0)[1]), 1)


class SizeTests(Temp):
    def test_a_snapshot_the_app_would_refuse_for_its_size_leaves_no_manifest(self):
        base = "https://openaccess-cdn.clevelandart.org/1/1"
        images = {"web": {"url": f"{base}_web.jpg"}, "print": {"url": f"{base}_print.jpg"}}
        made = cma.work({"id": 1, "share_license_status": "CC0", "title": "T", "images": images})
        with mock.patch.object(snapshot, "MAX_DOWNLOAD", 10), self.assertRaises(SystemExit):
            common.publish([made], self.tmp.name, "cma", "x", 1)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "manifest-cma.json")))


class FetcherTests(unittest.TestCase):
    def test_it_waits_and_tries_again_and_gives_up_in_the_end(self):
        waits, answers = [], [urllib.error.HTTPError("u", 429, "slow down", {"Retry-After": "30"}, None), b"ok"]

        def get(*_args, **_kw):
            answer = answers.pop(0) if answers else ConnectionError("down")
            if isinstance(answer, Exception):
                raise answer
            return answer

        fetch = common.Fetcher(1000, get=get, sleep=waits.append)
        self.assertEqual(fetch("u"), b"ok")
        self.assertIn(30.0, waits)
        with self.assertRaises(common.Blocked):
            fetch("u")


class PruneByMuseumTests(unittest.TestCase):
    def test_each_museum_tidies_up_only_its_own_files(self):
        old = "2026-01-01T00:00:00Z"
        names = ["catalog-" + "a" * 12, "catalog-met-" + "b" * 12, "catalog-cma-" + "c" * 12]
        assets = [{"name": n + ".jsonl.gz", "createdAt": old} for n in names]
        assets.append({"name": "state-met.jsonl.gz", "createdAt": old})
        import datetime

        now = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        for museum, expected in (("aic", names[0]), ("met", names[1]), ("cma", names[2])):
            self.assertEqual(
                prune.stale_assets(assets, set(), now, datetime.timedelta(days=3), museum), [expected + ".jsonl.gz"]
            )


if __name__ == "__main__":
    unittest.main()
