"""The hearth's own tools answer with every member their listing requires, of the type it names."""

from __future__ import annotations

from hestia.app import CAPS
from tests.conftest import auth, client, deploy_payload

TYPES = {"string": str, "boolean": bool, "integer": int, "number": (int, float), "array": list, "object": dict}


def test_each_answer_carries_what_its_schema_requires(tmp_path) -> None:
    api = client(tmp_path)
    schemas = {c["capability_id"]: c["output_schema"] for c in CAPS}
    calls = [
        ("hestia.host.deploy@v1", deploy_payload()),
        ("hestia.host.status@v1", {"slug": "demo-echo"}),
        ("hestia.hearth.list@v1", {}),
        ("hestia.host.stop@v1", {"slug": "demo-echo"}),
    ]
    assert {cap for cap, _ in calls} == set(schemas)
    for cap, payload in calls:
        answer = api.post("/ai-market/v2/invoke", headers=auth(api), json={"capability_id": cap, "input": payload})
        assert answer.status_code == 200, answer.text
        result, schema = answer.json()["result"], schemas[cap]
        assert schema["required"] and set(schema["required"]) <= set(result), (cap, sorted(result))
        for name, rule in schema["properties"].items():
            if name in result and "type" in rule:
                assert isinstance(result[name], TYPES[rule["type"]]), (cap, name, result[name])


def test_the_manifest_publishes_them(tmp_path) -> None:
    tools = {t["capability_id"]: t for t in client(tmp_path).get("/ai-market/v2/manifest").json()["tools"]}
    for cap in CAPS:
        assert tools[cap["capability_id"]]["output_schema"] == cap["output_schema"]
