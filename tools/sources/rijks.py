#!/usr/bin/env python3
"""Snapshot of the Rijksmuseum, harvested over OAI-PMH in the Europeana Data Model.

    tools/sources/rijks.py out/ --state state-rijks.jsonl.gz [--previous manifest-rijks.json]

A request gives 50 records, so the first harvest takes many thousands of requests; a run stops after --minutes and
keeps the resumption token (which the museum says does not expire). Only when the first harvest is complete is a
snapshot written. Later ones ask for what changed since the last one (`from=`), deletions included.

Only objects whose picture is marked as public domain (Public Domain Mark or CC0) and is on iiif.micr.io are taken.

Reference: https://data.rijksmuseum.nl/docs/oai-pmh
"""

from __future__ import annotations

import re
import time
import urllib.parse
import xml.etree.ElementTree as ET

import common
from artwaita import sources

API = "https://data.rijksmuseum.nl/oai"
ORIGIN = "https://data.rijksmuseum.nl/oai"
PER_SECOND = 3.0  # no limit is published
SAVE_EVERY = 100  # requests
FORMAT_CHECK = 3000  # records

NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "edm": "http://www.europeana.eu/schemas/edm/",
    "ore": "http://www.openarchives.org/ore/terms/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
    "skos": "http://www.w3.org/2004/02/skos/core#",
}
ABOUT, RESOURCE = f"{{{NS['rdf']}}}about", f"{{{NS['rdf']}}}resource"
LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_OBJECT = re.compile(r"https://id\.rijksmuseum\.nl/(\d+)")
_PICTURE = re.compile(r"https://iiif\.micr\.io/([A-Za-z0-9_-]{1,50})(?:/.*)?")
_PUBLIC = re.compile(r"https?://creativecommons\.org/publicdomain/(mark|zero)/.*")


def _in_english(elements) -> str:
    """The English text among several languages, else the first there is."""
    texts = [(e.get(LANG), common.text(e.text)) for e in elements]
    texts = [(lang, value) for lang, value in texts if value]
    return next((v for lang, v in texts if lang == "en"), texts[0][1] if texts else "")


def _values(parent, path: str, labels: dict[str, str]) -> list[str]:
    """What the elements say: their own text, or the label of what they point to."""
    found = []
    for element in parent.findall(path, NS):
        target = element.get(RESOURCE)
        value = labels.get(target, "") if target else ""
        if not value:
            value = _in_english(element.findall("*/skos:prefLabel", NS)) or common.text(element.text)
        if value and value not in found:
            found.append(value)
    return found


def _picture(aggregation) -> str | None:
    for name in ("edm:isShownBy", "edm:object"):
        for element in aggregation.findall(name, NS):
            addresses = [element.get(RESOURCE), *(child.get(ABOUT) for child in element)]
            for address in addresses:
                match = _PICTURE.fullmatch(address or "")
                if match:
                    return match.group(1)
    return None


def work(record) -> tuple[int | None, dict | None]:
    """(the museum's number, the line for the data file or None). No number: not an object record at all."""
    header = record.find("oai:header", NS)
    match = _OBJECT.fullmatch((header.findtext("oai:identifier", "", NS) or "").strip()) if header is not None else None
    if not match:
        return None, None
    native = int(match.group(1))
    if header.get("status") == "deleted":
        return native, None
    aggregation = record.find(".//ore:Aggregation", NS)
    cho = record.find(".//edm:ProvidedCHO", NS)
    if aggregation is None or cho is None:
        return native, None
    rights = aggregation.find("edm:rights", NS)
    picture = _picture(aggregation)
    if rights is None or not _PUBLIC.fullmatch(rights.get(RESOURCE, "")) or not picture:
        return native, None
    labels = {}
    for element in record.iter():
        about = element.get(ABOUT)
        label = _in_english(element.findall("skos:prefLabel", NS)) if about else ""
        if label:
            labels[about] = label
    return native, common.record(
        sources.RIJKS,
        native,
        title=_in_english(cho.findall("dc:title", NS)),
        artist=", ".join(_values(cho, "dc:creator", labels))[:300],
        year=_in_english(cho.findall("dcterms:created", NS)),
        medium=", ".join(_values(cho, "dcterms:medium", labels))[:300],
        style="",  # the museum has no list of styles
        origin=", ".join(_values(cho, "dcterms:spatial", labels))[:300],
        alt=_in_english(cho.findall("dc:description", NS))[: common.MAX_DESCRIPTION],
        ratio=1.0,  # not given in a form that is sure to be the picture's
        image_id=f"rijks-{picture}",
        updated_at=common.text(header.findtext("oai:datestamp", "", NS)),
    )


def harvest(fetch, state_path: str, minutes: float, every: float, clock=time.monotonic):
    """Go on with the running harvest, or start one. Returns (meta, records, there is something new to publish)."""
    meta, records = common.load_state(state_path)
    now = common.utc_now()
    if not meta.get("started"):
        if meta.get("complete") and common.age_days(meta["complete"], now) < every:
            print("up to date")
            return meta, records, False
        meta.update(started=now, token="", asked=0, taken=0)
    end = clock() + minutes * 60
    number = sources.NUMBERS[sources.RIJKS]
    requests, done = 0, False
    try:
        while clock() < end and not done:
            query = {"verb": "ListRecords"}
            if meta["token"]:
                query["resumptionToken"] = meta["token"]
            else:
                query["metadataPrefix"] = "edm"
                if meta.get("complete"):
                    query["from"] = meta["complete"]
            page = ET.fromstring(fetch(f"{API}?{urllib.parse.urlencode(query)}", "text/xml"))
            error = page.find("oai:error", NS)
            if error is not None:
                if error.get("code") == "noRecordsMatch":
                    done = True
                    break
                if error.get("code") == "badResumptionToken" and meta["token"]:
                    meta["token"] = ""  # start this harvest over; what is there stays
                    continue
                raise SystemExit(f"OAI-PMH error {error.get('code')}: {error.text}")
            listing = page.find("oai:ListRecords", NS)
            if listing is None:
                raise SystemExit("the answer has no ListRecords")
            for item in listing.findall("oai:record", NS):
                native, made = work(item)
                if native is None:
                    continue
                art_id = sources.make_id(number, native)
                meta["asked"] += 1
                if made:
                    records[art_id] = made
                    meta["taken"] += 1
                else:
                    records.pop(art_id, None)
            if not meta.get("complete") and meta["asked"] >= FORMAT_CHECK and not meta["taken"]:
                raise SystemExit("not one usable record: has the format changed? Nothing is saved")
            meta["token"] = (listing.findtext("oai:resumptionToken", "", NS) or "").strip()
            done = not meta["token"]
            requests += 1
            if requests % SAVE_EVERY == 0:
                common.save_state(state_path, meta, records)
                print(f"{meta['asked']} records read, {len(records)} works", flush=True)
    except (common.Blocked, ET.ParseError):
        common.save_state(state_path, meta, records)
        raise
    if done:
        meta.update(complete=meta["started"], started="", token="")
    common.save_state(state_path, meta, records)
    print(f"{len(records)} works, {'harvest complete' if done else 'to be continued'}")
    return meta, records, done


def main(argv: list[str] | None = None) -> None:
    args = common.crawl_arguments(__doc__.split("\n\n")[0], min_count=50_000).parse_args(argv)
    _meta, records, fresh = harvest(common.Fetcher(PER_SECOND), args.state, args.minutes, args.every)
    if fresh:
        common.publish(records.values(), args.out, sources.RIJKS, ORIGIN, args.min_count, args.previous)


if __name__ == "__main__":
    main()
