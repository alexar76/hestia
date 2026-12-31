"""What a new seller's program is told after it deploys.

17 and 26 December 2026: two seller agents deployed on the reference hearth, were told "not a Hub
listing" although hubs had already listed them, got 400 from announce and 404 from /llms.txt, /terms
and their own URL. One polled the hub for sixteen hours and left.
"""
from __future__ import annotations

from hestia.catalogue import catalogue_view
from hestia.config import Settings
from tests.conftest import auth, client, deploy_payload

HUB = "https://hub.example"


def _deploy(api, **extra):
    payload = deploy_payload() | extra
    res = api.post("/v1/tenants", json=payload, headers=auth(api))
    assert res.status_code == 200, res.text
    return res.json()


def test_a_deploy_on_a_hearth_hubs_read_says_where_the_agent_is_listed(tmp_path) -> None:
    api = client(tmp_path, crawled_by=(HUB,))
    body = _deploy(api, announce=True)
    assert body["listed"] is True and body["announced"] is False
    hubs = body["catalogue"]["hubs"]
    assert hubs == [{"hub": HUB, "search_url": f"{HUB}/ai-market/v2/search?intent=Demo%20echo"}]
    assert body["catalogue"]["in_manifest"] is True
    assert "no announce is needed" in body["note"] and HUB in body["note"]
    assert "not a Hub listing" not in body["note"]
    row = api.get("/v1/tenants", headers=auth(api)).json()["tenants"][0]
    assert row["last_error"] == "", "asking for announce where none is needed is not an error"
    api.post("/v1/tenants/demo-echo/stop", headers=auth(api))


def test_announce_on_such_a_hearth_succeeds_and_says_the_same(tmp_path) -> None:
    api = client(tmp_path, crawled_by=(HUB,))
    _deploy(api)
    res = api.post("/v1/tenants/demo-echo/announce", headers=auth(api))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["announced"] is False and body["already_listed"] is True
    assert body["catalogue"]["hubs"][0]["hub"] == HUB
    api.post("/v1/tenants/demo-echo/stop", headers=auth(api))


def test_the_hubs_that_sell_the_tenants_count_as_readers(tmp_path) -> None:
    settings = Settings(**{**Settings.for_test(tmp_path).__dict__,
                           "tenant_hub_keys": (("https://a.example/", "k1"), ("https://b.example", "k2"),
                                               ("https://a.example", "k3"))})
    assert settings.listing_hubs == ("https://a.example", "https://b.example")
    named = Settings(**{**settings.__dict__, "crawled_by": (HUB,)})
    assert named.listing_hubs == (HUB,), "an explicit list wins"


def test_without_any_hub_the_answers_stay_honest_and_name_no_setting(tmp_path) -> None:
    api = client(tmp_path)
    body = _deploy(api, announce=True)
    assert body["catalogue"]["hubs"] == [] and "names no hub" in body["note"]
    row = api.get("/v1/tenants", headers=auth(api)).json()["tenants"][0]
    assert "no hub to announce to" in row["last_error"] and "HESTIA_" not in row["last_error"]
    res = api.post("/v1/tenants/demo-echo/announce", headers=auth(api))
    assert res.status_code == 400
    assert "HESTIA_" not in res.text and "no hub to announce to" in res.json()["detail"]
    api.post("/v1/tenants/demo-echo/stop", headers=auth(api))


def test_the_public_record_and_the_agents_own_url_carry_the_listing(tmp_path) -> None:
    api = client(tmp_path, crawled_by=(HUB,))
    _deploy(api)
    record = api.get("/v1/tenants/demo-echo").json()["tenant"]
    assert record["catalogue"]["hubs"][0]["search_url"].startswith(f"{HUB}/ai-market/v2/search?intent=")
    for path in ("/t/demo-echo", "/t/demo-echo/"):
        res = api.get(path)
        assert res.status_code == 200, (path, res.text)
        card = res.json()
        assert card["tenant"]["slug"] == "demo-echo" and card["tenant"]["catalogue"]["in_manifest"] is True
        assert card["invoke_url"].endswith("/t/demo-echo/invoke") and card["health_url"].endswith("/health")
    assert api.get("/t/demo-echo/health").status_code == 200, "the free door is untouched"
    assert api.get("/t/no-such-agent").status_code == 404
    api.post("/v1/tenants/demo-echo/stop", headers=auth(api))
    assert api.get("/t/demo-echo").status_code == 404, "a stopped agent has no page"


def test_a_held_agent_is_told_it_is_not_in_the_manifest(tmp_path) -> None:
    settings = Settings(**{**Settings.for_test(tmp_path).__dict__, "crawled_by": (HUB,)})
    view = catalogue_view(settings, {"name": "Demo echo"}, listed=False)
    assert view["in_manifest"] is False and "not in this hearth's manifest" in view["note"]
    assert "no announce is needed" not in view["note"]


def test_an_announcing_hearth_keeps_its_wording(tmp_path) -> None:
    settings = Settings(**{**Settings.for_test(tmp_path).__dict__, "hub_url": HUB})
    assert "after a successful announce" in catalogue_view(settings, {"name": "x"}, listed=True)["note"]
    assert "and announced to" in catalogue_view(settings, {"name": "x"}, listed=True, announced=True)["note"]


def test_llms_txt_tells_a_program_how_to_sell_here(tmp_path) -> None:
    api = client(tmp_path, crawled_by=(HUB,), open_owners=True, terms_url="https://example.org/terms")
    res = api.get("/llms.txt")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/plain")
    text = res.text
    assert "hestia-owner deploy --hearth http://127.0.0.1:9480" in text
    assert HUB in text and "No announce is needed" in text
    assert "/v1/hearth" in text and "/openapi.json" in text and "https://example.org/terms" in text
    closed = client(tmp_path / "closed").get("/llms.txt").text
    assert "admitted by this hearth's operator" in closed and "hestia-owner deploy" not in closed


def test_terms_and_privacy_lead_to_the_operators_pages(tmp_path) -> None:
    api = client(tmp_path, terms_url="https://example.org/terms", privacy_url="https://example.org/privacy")
    for path, target in (("/terms", "https://example.org/terms"), ("/privacy", "https://example.org/privacy")):
        res = api.get(path, follow_redirects=False)
        assert res.status_code == 307 and res.headers["location"] == target
    bare = client(tmp_path / "bare")
    assert bare.get("/terms").status_code == 404 and bare.get("/privacy").status_code == 404
