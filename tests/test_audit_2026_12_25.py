"""Three corrections of 25 December 2026 on the paid path.

1. A chain endpoint that refuses to answer is not a payment that failed: the buyer who has paid
   keeps the invoice (503) and is not handed a new one to pay (402).
2. Invoices nobody paid are deleted a week after they expire; paid ones never.
3. The paid door has one spelling: a tenant whose router ignores letter case cannot be reached
   around the payment gate with "Invoke".
"""

from __future__ import annotations

import time

import pytest
from fastapi import HTTPException

from hestia.app_routes import edge
from hestia.payments import PaymentError, PaymentTerms, VerifierUnavailable, verify_transfer
from hestia.store import INVOICE_KEEP_S
from tests.conftest import client
from tests.test_payments import (
    NONCE,
    OWNER,
    USDC,
    _bound_logs,
    _quote,
    deploy_priced,
    fake_rpc,
    paid_settings,
)

TX = "0x" + "d" * 64
TERMS = PaymentTerms("base", "USDC", USDC, 6, OWNER, 4000, 0.004, 1)


def _node(monkeypatch, answers, *, nonce=NONCE):
    """A chain node whose answer per method is given: a value, or {"error": …} for a refusal."""
    calls: list[str] = []

    def _post(url, json=None, timeout=None):  # noqa: A002
        method = json["method"]
        calls.append(method)

        class R:
            @staticmethod
            def raise_for_status() -> None:
                return None

            @staticmethod
            def json():
                if method in answers:
                    given = answers[method]
                    return given if isinstance(given, dict) and "error" in given else {"result": given}
                if method == "eth_blockNumber":
                    return {"result": hex(101)}
                if method == "eth_getBlockByNumber":
                    return {"result": {"timestamp": hex(int(time.time()))}}
                return {"result": {"status": "0x1", "blockNumber": hex(100),
                                   "logs": _bound_logs(to=OWNER, units=4000, nonce=nonce)}}

        return R()

    monkeypatch.setattr("hestia.payments.httpx.post", _post)
    return calls


RATE_LIMITED = {"error": {"code": -32005, "message": "rate limit exceeded"}}


@pytest.mark.parametrize("answers", [
    {"eth_getTransactionReceipt": RATE_LIMITED},
    {"eth_blockNumber": RATE_LIMITED},
    {"eth_blockNumber": None},
    {"eth_getBlockByNumber": RATE_LIMITED},
    {"eth_getBlockByNumber": None},
    {"eth_getBlockByNumber": {"timestamp": "soon"}},
])
def test_an_endpoint_that_cannot_answer_is_not_a_failed_payment(monkeypatch, answers) -> None:
    _node(monkeypatch, answers)
    with pytest.raises(VerifierUnavailable) as caught:
        verify_transfer(rpc_url="http://rpc", tx_hash=TX, terms=TERMS, max_age_s=3600, require_nonce=NONCE)
    assert not isinstance(caught.value, PaymentError), "a PaymentError is answered with a new invoice"


def test_a_refusing_endpoint_is_skipped_for_one_that_answers(monkeypatch) -> None:
    def _post(url, json=None, timeout=None):  # noqa: A002
        method = json["method"]

        class R:
            @staticmethod
            def raise_for_status() -> None:
                return None

            @staticmethod
            def json():
                if "first" in url:
                    return RATE_LIMITED
                if method == "eth_blockNumber":
                    return {"result": hex(101)}
                if method == "eth_getBlockByNumber":
                    return {"result": {"timestamp": hex(int(time.time()))}}
                return {"result": {"status": "0x1", "blockNumber": hex(100),
                                   "logs": _bound_logs(to=OWNER, units=4000, nonce=NONCE)}}

        return R()

    monkeypatch.setattr("hestia.payments.httpx.post", _post)
    settled = verify_transfer(rpc_url="http://first,http://second", tx_hash=TX, terms=TERMS,
                              max_age_s=3600, require_nonce=NONCE)
    assert settled["paid_units"] == 4000


def test_facts_read_from_a_receipt_are_still_payment_errors(monkeypatch) -> None:
    fake_rpc(monkeypatch, to=OWNER, units=4000, status="0x0")
    with pytest.raises(PaymentError, match="reverted"):
        verify_transfer(rpc_url="http://rpc", tx_hash=TX, terms=TERMS, require_nonce=NONCE)


@pytest.mark.parametrize("answers", [
    {"eth_getTransactionReceipt": RATE_LIMITED},
    {"eth_blockNumber": RATE_LIMITED},
    {"eth_getBlockByNumber": None},
])
def test_a_buyer_who_paid_keeps_the_invoice_while_the_endpoint_is_refusing(tmp_path, monkeypatch, answers) -> None:
    api = client(tmp_path, **paid_settings(tmp_path).__dict__)
    deploy_priced(api)
    quote = _quote(api)
    headers = {"X-Payment": TX, "X-Payment-Secret": quote["payment_secret"]}
    store = api.app.state.store
    invoices = lambda: store.backend.execute("SELECT COUNT(*) AS n FROM tenant_invoices")[0]["n"]  # noqa: E731
    before = invoices()

    _node(monkeypatch, answers, nonce=quote["nonce"])
    refused = api.post("/t/paid/invoke", json={}, headers=headers)
    assert refused.status_code == 503, refused.text
    assert refused.headers.get("retry-after")
    assert "nonce" not in refused.json(), "no new invoice to pay"
    assert invoices() == before, "the refusal minted nothing"
    assert store.payment_count("paid") == 0

    # The endpoint recovers: the SAME payment buys the call.
    fake_rpc(monkeypatch, to=OWNER, units=4000, nonce=quote["nonce"])
    served = api.post("/t/paid/invoke", json={}, headers=headers)
    assert served.status_code == 200, served.text
    assert store.payment_count("paid") == 1


def test_a_payment_that_is_wrong_still_gets_a_new_invoice(tmp_path, monkeypatch) -> None:
    api = client(tmp_path, **paid_settings(tmp_path).__dict__)
    deploy_priced(api)
    quote = _quote(api)
    fake_rpc(monkeypatch, to=OWNER, units=3999, nonce=quote["nonce"])
    res = api.post("/t/paid/invoke", json={},
                   headers={"X-Payment": TX, "X-Payment-Secret": quote["payment_secret"]})
    assert res.status_code == 402
    assert res.json()["nonce"] != quote["nonce"]


# ------------------------------------------------------------------ invoices nobody paid


def _mint(store, nonce: str, *, ttl_s: int = 900) -> None:
    store.mint_invoice(nonce=nonce, slug="paid", capability_id="paid.thing@v1", chain="base", token="USDC",
                       token_contract=USDC, pay_to=OWNER, amount_units=4000, ttl_s=ttl_s)


def test_unpaid_invoices_are_deleted_a_week_after_expiry_and_paid_ones_never(tmp_path, monkeypatch) -> None:
    api = client(tmp_path, **paid_settings(tmp_path).__dict__)
    deploy_priced(api)
    store = api.app.state.store
    count = lambda: store.backend.execute("SELECT COUNT(*) AS n FROM tenant_invoices")[0]["n"]  # noqa: E731

    # One invoice is paid and delivered, then a crowd of unpaid ones.
    quote = _quote(api)
    fake_rpc(monkeypatch, to=OWNER, units=4000, nonce=quote["nonce"])
    assert api.post("/t/paid/invoke", json={},
                    headers={"X-Payment": TX, "X-Payment-Secret": quote["payment_secret"]}).status_code == 200
    for _ in range(40):
        assert api.post("/t/paid/invoke", json={}).status_code == 402
    assert count() == 41

    now = time.time()
    assert store.prune_invoices(now=now + 900 + INVOICE_KEEP_S - 60, every_s=0) == 0, "still redeemable"
    assert count() == 41
    assert store.prune_invoices(now=now + 900 + INVOICE_KEEP_S + 60, every_s=0) == 40
    assert count() == 1
    assert store.invoice(quote["nonce"])["consumed_at"] > 0, "the paid invoice stays"
    assert store.payment_delivery(quote["nonce"]) is not None


def test_a_new_invoice_prunes_on_its_way_but_not_on_every_call(tmp_path, monkeypatch) -> None:
    api = client(tmp_path, **paid_settings(tmp_path).__dict__)
    store = api.app.state.store
    count = lambda: store.backend.execute("SELECT COUNT(*) AS n FROM tenant_invoices")[0]["n"]  # noqa: E731
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr("hestia.store.time.time", lambda: clock["now"])
    for i in range(5):
        _mint(store, "0x" + f"{i:064x}")
    assert count() == 5
    clock["now"] += 900 + INVOICE_KEEP_S + 1
    store._invoices_pruned_at = clock["now"] - 5      # a prune ran five seconds ago
    _mint(store, "0x" + "a1" * 32)
    assert count() == 6, "the delete does not run on every 402"
    clock["now"] += 61
    _mint(store, "0x" + "a2" * 32)
    assert count() == 2, "the five expired ones went; the two fresh ones stay"


def test_the_expiry_index_exists(tmp_path) -> None:
    api = client(tmp_path, **paid_settings(tmp_path).__dict__)
    backend = api.app.state.store.backend
    if backend.backend_type != "sqlite":
        pytest.skip("index listing is read from sqlite_master here")
    names = {row["name"] for row in backend.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "tenant_invoices_unpaid_expiry" in names


# ------------------------------------------------------------------ one spelling of the paid door


@pytest.mark.parametrize("path", ["Invoke", "INVOKE", "iNvOkE", "Invoke/", "Health", "HEALTH"])
def test_a_case_variant_of_a_reserved_path_is_refused(path) -> None:
    with pytest.raises(HTTPException) as error:
        edge.canonical_edge_path(path, b"/t/priced/placeholder")
    assert error.value.status_code == 400


@pytest.mark.parametrize("path", ["invoke", "health", "invoke/", "invoker", "docs/Invoke", "Invoke/extra", "index.html", ""])
def test_ordinary_paths_and_the_exact_reserved_ones_pass(path) -> None:
    assert edge.canonical_edge_path(path, b"/t/priced/placeholder") in (path, path.rstrip("/"))
