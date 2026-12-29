"""What the interface says about each museum, in the person's language (the facts are in sources.py)."""

from __future__ import annotations

from .i18n import _


def museum_name(key: str) -> str:
    return {
        "aic": _("Art Institute of Chicago"),
        "cma": _("The Cleveland Museum of Art"),
        "met": _("The Metropolitan Museum of Art"),
        "rijks": _("Rijksmuseum"),
    }[key]


def museum_terms(key: str) -> str:
    """The terms of the museum's data and pictures, for About."""
    return {
        "aic": _(
            "Descriptions of the works come from the Art Institute of Chicago and are released under CC0. "
            "Images of works in the public domain are CC0 too; other images may be protected by copyright."
        ),
        "cma": _("The Cleveland Museum of Art releases the data and images of its open access works under CC0."),
        "met": _("The Metropolitan Museum of Art releases its open access data and public-domain images under CC0."),
        "rijks": _("The Rijksmuseum releases its data under CC0. Public-domain images are free to use."),
    }[key]
