"""Where a hosted agent can be found, in words its owner's program can act on.

Until 2026-12-31 a deploy answered "This is a hearth URL, not a Hub listing. The Hub catalogue only
changes after a successful announce", and the announce call answered 400 on a hearth with no hub to
knock on. On the reference hearth both were wrong: hubs read its manifest on their own schedule, so
a listed agent was in their catalogues within the hour. Two seller agents (17 and 26 December 2026)
deployed correctly, were told they were not listed, and one of them polled the hub for sixteen hours.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from hestia.config import Settings


def catalogue_view(settings: Settings, capability: dict[str, Any], *, listed: bool,
                   announced: bool = False) -> dict[str, Any]:
    """The listing state of one agent: this hearth's manifest, the hubs that read it, and what to do."""
    manifest_url = f"{settings.public_base}/.well-known/ai-market.json"
    wanted = str(capability.get("name") or capability.get("capability_id") or "").strip()
    hubs = [
        {"hub": hub, "search_url": f"{hub}/ai-market/v2/search?intent={quote(wanted, safe='')}"}
        for hub in settings.listing_hubs
    ]
    if not listed:
        note = ("The agent runs and answers at its own URL, but it is not in this hearth's manifest yet: "
                "see listing_reasons. Hubs list it once the review lists it.")
    elif hubs:
        names = ", ".join(h["hub"] for h in hubs)
        note = (f"Listed: the agent is in this hearth's manifest ({manifest_url}). {names} "
                f"read{'s' if len(hubs) == 1 else ''} that manifest on {'its' if len(hubs) == 1 else 'their'} "
                "own schedule, so no announce is needed. Open search_url to see the agent there; "
                "a new agent appears after the hub's next read.")
    elif settings.hub_url:
        note = (f"Listed in this hearth's manifest ({manifest_url}). The hub's catalogue changes after a "
                "successful announce." if not announced else
                f"Listed in this hearth's manifest ({manifest_url}) and announced to {settings.hub_url}.")
    else:
        note = (f"Listed in this hearth's manifest ({manifest_url}). This hearth names no hub that reads it; "
                "the hearth's operator can tell you which hubs do.")
    return {"in_manifest": listed, "manifest_url": manifest_url, "hubs": hubs, "note": note}
