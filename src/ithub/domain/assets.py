"""Asset statuses and asset tag rules."""

import re
from enum import StrEnum

_TAG_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9 ._/#-]{0,63}$")


class AssetStatus(StrEnum):
    """Lifecycle status of an asset."""

    IN_STOCK = "in_stock"
    DEPLOYED = "deployed"
    IN_REPAIR = "in_repair"
    RETIRED = "retired"

    @property
    def label(self) -> str:
        """Return the human-readable status."""
        return self.value.replace("_", " ").capitalize()


def normalize_asset_tag(raw: str) -> str:
    """Return the canonical asset tag: trimmed, single-spaced and upper-case."""
    return " ".join(raw.split()).upper()


def validate_asset_tag(tag: str) -> str | None:
    """Return an error when ``tag`` is not a valid (normalized) asset tag, else None."""
    if not tag:
        return "Asset tag is required."
    if not _TAG_PATTERN.match(tag):
        return "Use up to 64 letters, digits, spaces or . _ / # - characters."
    return None
