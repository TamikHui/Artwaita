"""The museums the app can show: how their works are numbered and where their pictures are.

A work's id is one integer, (number of the museum << 48) | the museum's own number, so that favorites, the
catalog's tables and the vector index need no second key. The Art Institute of Chicago is number 0: its ids are
the museum's own numbers, as they have always been, and nothing that is stored has to be rewritten.

A number, once released, is part of people's favorites and catalogs: it must never be given to another museum.

No GTK here, and data.py is not imported at the top: it imports this module.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

SOURCE_SHIFT = 48
MAX_NATIVE_ID = (1 << SOURCE_SHIFT) - 1

AIC, CMA, MET, RIJKS = "aic", "cma", "met", "rijks"
NUMBERS = {AIC: 0, CMA: 1, MET: 2, RIJKS: 3}

# The widths the app asks for (data.THUMB_WIDTH, VIEW_WIDTH, FULLSCREEN_STEPS): a IIIF server makes any of them.
ANY_WIDTH = (400, 843, 1686, 2400, 3200)
# The AIC recommends 843 px, and 1686 px for public-domain pictures; nothing wider and not the original is asked for.
AIC_WIDTHS = (400, 843, 1686)
# A museum with two ready-made files has one for grid and page and one for the full screen. They are filed under
# these two widths of the app's, whatever their real size, so that each is downloaded and cached only once.
SMALL, LARGE = 843, 3200

CMA_IMAGES = "https://openaccess-cdn.clevelandart.org"
MET_IMAGES = "https://images.metmuseum.org/CRDImages"
RIJKS_IMAGES = "https://iiif.micr.io"


def make_id(number: int, native: int) -> int:
    """The id of the work that museum `number` calls `native`."""
    if number not in NUMBERS.values():
        raise ValueError(f"not a museum: {number!r}")
    if not 0 < native <= MAX_NATIVE_ID:
        raise ValueError(f"not a usable museum number: {native!r}")
    return (number << SOURCE_SHIFT) | native


def split_id(art_id: int) -> tuple[int, int]:
    """(number of the museum, the museum's own number)."""
    return art_id >> SOURCE_SHIFT, art_id & MAX_NATIVE_ID


class ImageRef(str):
    """A picture: its image id (the name of its files and cache entries), and where it is to be had.

    It is the image id, as far as anything that only names files is concerned; a plain str is an AIC picture."""

    source: str
    path: str

    def __new__(cls, image_id: str, source: str = AIC, path: str = ""):
        ref = super().__new__(cls, image_id)
        ref.source, ref.path = source, path
        return ref


def source_of(image_id: str) -> Source:
    return SOURCES[getattr(image_id, "source", AIC)]


def _aic_picture(ref: str, width: int) -> str:
    from . import data  # data imports this module; the address is there because tests point it elsewhere

    return f"{data.IIIF_BASE}/{ref}/full/{width if width else 'full'}{',' if width else ''}/0/default.jpg"


def _cma_picture(ref: ImageRef, width: int) -> str:
    # image_path is the file without its ending: "<accession number>/<accession number>". "web" is 900 px on the
    # longest side and "print" 3400 px; "full" is a TIFF, which the app cannot show.
    large = not width or width > SMALL
    return f"{CMA_IMAGES}/{ref.path}_{'print' if large else 'web'}.jpg"


def _met_picture(ref: ImageRef, width: int) -> str:
    folder, _, name = ref.path.rpartition("/")  # image_path: "<department>/<file name>"
    large = not width or width > SMALL
    return f"{MET_IMAGES}/{folder}/{'original' if large else 'web-large'}/{name}"


def _rijks_picture(ref: str, width: int) -> str:
    size = f"{width}," if width else "max"  # IIIF 3: "max" is the picture at its own size
    return f"{RIJKS_IMAGES}/{ref.removeprefix(RIJKS + '-')}/full/{size}/0/default.jpg"


@dataclass(frozen=True)
class Source:
    key: str
    number: int
    name: str  # the museum's own name (the interface translates it, see museums.py)
    license: str  # what the museum releases its data and its public-domain pictures under
    site: str  # the host of the work's page, as the button names it
    page_template: str  # {number}: the museum's own number; {folder}: the first part of image_path
    picture: Callable[[str, int], str]  # (image id, width or 0 for its own size) -> address
    widths: tuple[int, ...] = ANY_WIDTH  # the widths that are asked for and cached, narrowest first
    referer: str = ""
    needs_path: bool = False  # the address of a picture cannot be made from the image id alone
    original: bool = True  # may the picture at its own size be asked for?

    def fit(self, width: int) -> int:
        """The width under which this museum's picture for `width` is asked for (0, its own size, stays 0)."""
        if not width:
            return 0 if self.original else self.widths[-1]
        return next((w for w in self.widths if w >= width), self.widths[-1])

    def page_url(self, art) -> str:
        return self.page_template.format(number=split_id(art.id)[1], folder=art.image_path.split("/")[0])

    def image_url(self, art, width: int) -> str:
        from . import data  # data imports this module, so not at the top

        return data.image_url(art.picture, width)


SOURCES = {
    source.key: source
    for source in (
        Source(
            key=AIC,
            number=NUMBERS[AIC],
            name="Art Institute of Chicago",
            license="CC0",
            site="artic.edu",
            page_template="https://www.artic.edu/artworks/{number}",
            picture=_aic_picture,
            referer="https://www.artic.edu/",  # the IIIF server answers 403 without it
            widths=AIC_WIDTHS,
            original=False,
        ),
        Source(
            key=CMA,
            number=NUMBERS[CMA],
            name="The Cleveland Museum of Art",
            license="CC0",
            site="clevelandart.org",
            page_template="https://clevelandart.org/art/{folder}",  # by accession number
            picture=_cma_picture,
            widths=(SMALL, LARGE),
            needs_path=True,
        ),
        Source(
            key=MET,
            number=NUMBERS[MET],
            name="The Metropolitan Museum of Art",
            license="CC0",
            site="metmuseum.org",
            page_template="https://www.metmuseum.org/art/collection/search/{number}",
            picture=_met_picture,
            widths=(SMALL, LARGE),
            needs_path=True,
        ),
        Source(
            key=RIJKS,
            number=NUMBERS[RIJKS],
            name="Rijksmuseum",
            license="CC0",
            site="rijksmuseum.nl",
            page_template="https://id.rijksmuseum.nl/{number}",  # the persistent identifier leads to the page
            picture=_rijks_picture,
        ),
    )
}
