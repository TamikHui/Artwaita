"""Catalog model and search helpers. No GTK dependency, so it is easy to test."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import glossary, i18n, sources

IIIF_BASE = "https://www.artic.edu/iiif/2"
API_BASE = "https://api.artic.edu/api/v1"
# Only what the app shows; asking for fewer fields makes the museum's API faster.
API_FIELDS = (
    "id,title,artist_display,date_display,medium_display,style_title,place_of_origin,"
    "image_id,thumbnail,is_public_domain,updated_at"
)
API_PAGE_SIZE = 100  # the API's maximum
# The catalog as one download (see snapshot.py). Built weekly by .github/workflows/snapshot.yml and published as
# assets of the release tagged `catalog-snapshot`; the owner and repository here must be the ones that host it.
# If the address does not answer, the app waits for it (it does not crawl the API): a wrong value leaves new users
# with only the works that ship with the app.
SNAPSHOT_URL = "https://github.com/TamikHui/artwaita/releases/download/catalog-snapshot/manifest.json"

THUMB_WIDTH = 400  # grid cards
VIEW_WIDTH = 843  # detail page; the only larger size the museum allows is for public-domain images
FULLSCREEN_WIDTH = 1686  # full-screen viewer (public domain only)
# What a bigger screen asks for instead: the first step that is wide enough (see fullscreen_width).
FULLSCREEN_STEPS = (FULLSCREEN_WIDTH, 2400, 3200)
DETAIL_PICTURE_WIDTH = 736  # logical pixels: the widest the picture on the detail page gets
OFFLINE_WIDTH = FULLSCREEN_STEPS[-1]  # the widest size a favorite is saved in for offline use
ORIGINAL = 0  # not a width: the whole picture at its own size, as the museum has it (see image_url)
SAVE_SIZE = ORIGINAL  # "Save Image…" gives the best the museum has (public domain only)
SAVE_WIDTH = 1686  # what "Save Image…" falls back to if the museum does not hand out the original


@dataclass(frozen=True)
class Artwork:
    id: int
    title: str
    artist: str
    year: str
    medium: str
    style: str
    origin: str
    image_id: str
    alt: str
    ratio: float
    public_domain: bool = True
    updated_at: str = ""  # as given by the API; only used to see what changed
    source: str = sources.AIC  # the museum (a key of sources.NUMBERS); the number in `id` says the same
    image_path: str = ""  # what a museum's picture address needs besides image_id; empty for the AIC

    def __post_init__(self):
        # Stored under the wrong museum, a work would be missing from that museum's list and removed as withdrawn.
        if sources.NUMBERS.get(self.source) != sources.split_id(self.id)[0]:
            raise ValueError(f"id {self.id} is not a work of {self.source!r}")

    @property
    def page_url(self) -> str:
        return sources.SOURCES[self.source].page_url(self)

    @property
    def picture(self) -> sources.ImageRef:
        """What the image loader is given."""
        return sources.ImageRef(self.image_id, self.source, self.image_path)

    @property
    def search_text(self) -> str:
        return fold(" ".join((self.title, self.artist, self.year, self.medium, self.style, self.origin)))


# An image id becomes part of a URL and of a file name in the cache: no slash, no dot.
IMAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def valid_image_id(image_id: object) -> bool:
    return isinstance(image_id, str) and IMAGE_ID.fullmatch(image_id) is not None


# A path that is appended to a museum's fixed image address. Nothing in it may change the host or climb up: no
# scheme, no leading slash, no "." or ".." segment, and no encoded dot, slash, backslash or percent sign.
_PATH_SEGMENT = r"(?:[A-Za-z0-9_.~(),+-]|%(?!2[EeFf]|5[Cc]|25)[0-9A-Fa-f]{2})+"
IMAGE_PATH = re.compile(rf"{_PATH_SEGMENT}(?:/{_PATH_SEGMENT})*")
MAX_IMAGE_PATH = 500


def valid_image_path(path: object) -> bool:
    if not isinstance(path, str) or len(path) > MAX_IMAGE_PATH or not IMAGE_PATH.fullmatch(path):
        return False
    return not any(segment in (".", "..") for segment in path.split("/"))


def image_url(image_id: str, width: int) -> str:
    """The address of a picture `width` pixels wide, or of the picture at its own size if width is ORIGINAL."""
    if not valid_image_id(image_id):
        raise ValueError(f"not a usable image id: {image_id!r}")
    if width < ORIGINAL:
        raise ValueError(f"not a usable width: {width!r}")
    museum = sources.source_of(image_id)
    if museum.needs_path and not valid_image_path(getattr(image_id, "path", "")):
        raise ValueError(f"no usable picture path for {image_id!r}")
    return museum.picture(image_id, width)


def fold(text: str) -> str:
    """Lower-case and strip accents so that "remy" finds "Rémy"."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def tidy_style(style: str) -> str:
    style = style.strip()
    return style[:1].upper() + style[1:] if style[:1].islower() else style


def format_artist(display: str | None) -> str:
    """The API gives "Vincent van Gogh\nDutch, 1853–1890"; the app shows "Vincent van Gogh (Dutch, 1853–1890)"."""
    lines = [line.strip() for line in (display or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return f"{lines[0]} ({lines[1]})" if len(lines) > 1 else lines[0]


def _text(value: object) -> str:
    """A text field of an API record: anything that is not a string counts as empty."""
    return value.strip() if isinstance(value, str) else ""


def parse_api_item(item: dict) -> Artwork | None:
    """One record of /artworks, or None if it cannot be shown (no id, title or usable image)."""
    if not isinstance(item, dict):
        return None
    try:
        art_id = int(item["id"])
    except (KeyError, TypeError, ValueError):
        return None
    if not 0 < art_id <= sources.MAX_NATIVE_ID:
        return None  # it would be read as another museum's work (see sources.py)
    image_id = item.get("image_id")
    title = _text(item.get("title"))
    if not isinstance(image_id, str) or not title or not valid_image_id(image_id):
        return None  # an id that could change an address or a path is refused here, as in snapshot.from_record
    thumb = item.get("thumbnail")
    if not isinstance(thumb, dict):
        thumb = {}
    try:
        width, height = float(thumb.get("width") or 0), float(thumb.get("height") or 0)
        ratio = width / height if width > 0 and height > 0 else 1.0
    except (TypeError, ValueError, OverflowError):
        ratio = 1.0
    if not 0.01 <= ratio <= 100:  # also false for NaN: the same limits as snapshot.from_record
        ratio = 1.0
    return Artwork(
        id=art_id,
        title=title,
        artist=format_artist(_text(item.get("artist_display"))),
        year=_text(item.get("date_display")),
        medium=_text(item.get("medium_display")),
        style=tidy_style(_text(item.get("style_title"))),
        origin=_text(item.get("place_of_origin")),
        image_id=image_id,
        alt=_text(thumb.get("alt_text")),
        ratio=ratio,
        public_domain=bool(item.get("is_public_domain")),
        updated_at=_text(item.get("updated_at")),
    )


def load_catalog(path: str | Path) -> list[Artwork]:
    """The small list of works that ships with the app (all in the public domain)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return [
        Artwork(
            id=int(item["sourceId"]),
            title=item["title"],
            artist=item.get("artist", ""),
            year=item.get("year", ""),
            medium=item.get("medium", ""),
            style=tidy_style(item.get("style", "")),
            origin=item.get("origin", ""),
            image_id=item["imageId"],
            alt=item.get("alt", ""),
            ratio=float(item.get("ratio") or 1.0),
        )
        for item in raw
    ]


def search_words(query: str) -> list[str]:
    return fold(query).split()


MIN_TRANSLATED_WORD = 3  # a shorter beginning would match half of the glossary
MAX_VARIANTS = 12


@lru_cache(maxsize=4)
def _search_index(code: str) -> tuple[tuple[tuple[str, ...], str], ...]:
    """For every term of the glossary of `code`: the words of its translation, and its English name, both folded."""
    return tuple(
        (tuple(re.findall(r"\w+", fold(translated))), fold(english)) for english, translated in glossary.terms(code)
    )


def search_variants(word: str) -> list[str]:
    """A folded word of a query, and the English names of the terms that it is the beginning of a word of.

    The catalog is in English, so "холст" has to be looked for as "canvas" too. In English there is nothing to add."""
    variants = [word]
    if len(word) >= MIN_TRANSLATED_WORD:
        for words, english in _search_index(i18n.current()):
            if english not in variants and any(w.startswith(word) for w in words):
                variants.append(english)
                if len(variants) > MAX_VARIANTS:
                    break
    return variants


def search(artworks: list[Artwork], query: str = "", style: str | None = None) -> list[Artwork]:
    """Every word of the query must match somewhere; the input order is kept."""
    groups = [search_variants(word) for word in search_words(query)]
    return [
        a
        for a in artworks
        if (not style or a.style == style)
        and all(any(v in a.search_text for v in group) for group in groups)
    ]


def fullscreen_width(art: Artwork, screen: Sequence[int] | None = None) -> int:
    """The width to ask for in the full-screen viewer.

    `screen` is the size of the monitor in real pixels: (width, height), or anything that starts with these two
    numbers, such as screen.ScreenSize. A picture that fits the screen is as wide as the screen,
    or as high as it times its ratio, whichever is less; the first step that is not narrower than that is asked for,
    so that the picture is not stretched. Without a screen size, and on small screens, it is FULLSCREEN_WIDTH."""
    if not art.public_domain:
        return VIEW_WIDTH
    if not screen:
        return FULLSCREEN_WIDTH
    screen_width, screen_height = screen[0], screen[1]  # ScreenSize has a third field (the scale)
    needed = min(screen_width, screen_height * (art.ratio if art.ratio > 0 else 1.0))
    for step in FULLSCREEN_STEPS:
        if step >= needed:
            return step
    return FULLSCREEN_STEPS[-1]


def offline_widths(art: Artwork) -> tuple[int, ...]:
    """The sizes of a favorite that are saved on disk, so that it opens without a connection.

    Public-domain works are saved in the widest size a screen can use, once and for good; the others have nothing
    larger than the detail-page size."""
    if art.public_domain:
        return (THUMB_WIDTH, VIEW_WIDTH, OFFLINE_WIDTH)
    return (THUMB_WIDTH, VIEW_WIDTH)


def page_width(art: Artwork, scale: float = 1.0) -> int:
    """The width the detail page wants in the end: the large picture if the small one would be stretched."""
    if art.public_domain and DETAIL_PICTURE_WIDTH * scale > VIEW_WIDTH:
        return FULLSCREEN_WIDTH
    return VIEW_WIDTH


def slugify(title: str) -> str:
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^\w\s-]", "", ascii_title).strip()
    slug = re.sub(r"\s+", "-", slug).lower()[:60]
    return slug or "artwork"
