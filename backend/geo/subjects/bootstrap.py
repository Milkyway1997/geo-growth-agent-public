"""Read explicit subject settings without connecting to a database or website."""

import os
from dataclasses import dataclass

from geo.knowledge.public_http import same_site


@dataclass(frozen=True)
class SubjectSettings:
    name: str
    website: str | None
    region: str | None


def configured_subject(*, require_website: bool = False) -> SubjectSettings:
    name = os.getenv("GEO_SUBJECT_NAME", "").strip()
    website = os.getenv("GEO_SUBJECT_WEBSITE", "").strip() or None
    region = os.getenv("GEO_SUBJECT_REGION", "").strip() or None
    if not 1 <= len(name) <= 128 or not name.isprintable():
        raise ValueError("Set GEO_SUBJECT_NAME (1 to 128 printable characters)")
    if region and (len(region) > 64 or not region.isprintable()):
        raise ValueError("Invalid GEO_SUBJECT_REGION")
    if (require_website and not website) or (
        website
        and (
            len(website) > 256
            or any(c.isspace() or not c.isprintable() for c in website)
            or "?" in website
            or "#" in website
            or not same_site(website, website)
        )
    ):
        raise ValueError(
            "Use a plain HTTP(S) URL without credentials or query in GEO_SUBJECT_WEBSITE"
        )
    return SubjectSettings(name, website, region)
