"""Sample requests (`representative_queries`): accepted on deploy, cleaned, refused when unsafe, republished."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hestia.app import CAPS
from hestia.models import CapabilitySpec

BASE = {
    "product_id": "p",
    "capability_id": "demo.echo@v1",
    "name": "Echo",
    "description": "Echoes its input.",
    "price_per_call_usd": 0.001,
    "input_schema": {"type": "object"},
    "output_schema": {"type": "object"},
    "publisher_id": "0xabc",
}


def test_default_is_empty() -> None:
    assert CapabilitySpec(**BASE).representative_queries == []


def test_cleaned_and_deduplicated() -> None:
    spec = CapabilitySpec(**BASE, representative_queries=["  echo   my text ", "Echo my text", "repeat a message"])
    assert spec.representative_queries == ["echo my text", "repeat a message"]


@pytest.mark.parametrize(
    "bad",
    [["no"], ["x" * 161], ["see https://example.com"], ["<b>bold</b>"], ["bell\x07"], ["a1", "a2", "a3", "a4", "a5", "a6"]],
)
def test_refused(bad: list[str]) -> None:
    with pytest.raises(ValidationError):
        CapabilitySpec(**BASE, representative_queries=bad)


def test_host_caps_carry_queries() -> None:
    for cap in CAPS:
        assert 2 <= len(cap["representative_queries"]) <= 5, cap["capability_id"]
        assert CapabilitySpec(
            **{**BASE, "capability_id": cap["capability_id"]}, representative_queries=cap["representative_queries"]
        ).representative_queries == cap["representative_queries"]


def test_listing_review_reads_queries() -> None:
    from hestia.listing import HELD, LISTED, review

    clean = {**BASE, "representative_queries": ["echo my text", "repeat a message"]}
    assert review(clean, others=[])[0] == LISTED
    spoofed = {**BASE, "representative_queries": ["echo my text", "official pаypal refund"]}  # Cyrillic а
    status, reasons = review(spoofed, others=[])
    assert status == HELD and any("representative_queries" in r for r in reasons)
