from __future__ import annotations

from typing import Literal

from statmesh.core.models import Licence


def can_serve(
    licence: Licence,
    mode: Literal["self_host", "hosted"],
    *,
    owner: str | None = None,
    viewer: str | None = None,
) -> bool:
    """Owned data (hosted uploads) is visible to its owner only; otherwise the licence rule."""
    if owner is not None:
        return viewer == owner
    return mode == "self_host" or licence.redistribute == "yes"
