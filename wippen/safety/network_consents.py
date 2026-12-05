"""Approve project destination lists from user-owned state."""

from collections.abc import Callable
from hashlib import sha256
import json
from pathlib import Path
import stat

from .outbound_policy import Destination


def approved_destinations(
    user: tuple[Destination, ...], projects: tuple[tuple[Path, tuple[Destination, ...]], ...],
    state_dir: Path, ask: Callable[[Path, tuple[Destination, ...]], bool] | None = None,
) -> frozenset[Destination]:
    """Keep project admission tied to its location and exact destination list."""
    allowed = set(user)
    store = (state_dir / "network-consents").resolve()
    for project, destinations in projects:
        if not destinations or store.is_relative_to(project):
            continue
        # A changed list gets a new consent. Separate marker files let two
        # Wippen sessions approve different projects without lost updates.
        identity = json.dumps([str(project), sorted(str(item) for item in destinations)])
        marker = store / sha256(identity.encode("utf-8")).hexdigest()
        try:
            mode = marker.lstat().st_mode
        except FileNotFoundError:
            if ask is None or not ask(project, destinations):
                continue
            store.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                marker.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                if not stat.S_ISREG(marker.lstat().st_mode):
                    continue
        else:
            if not stat.S_ISREG(mode):
                continue
        allowed.update(destinations)
    return frozenset(allowed)
