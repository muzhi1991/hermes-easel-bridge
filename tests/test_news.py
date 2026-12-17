from types import SimpleNamespace
from easel_bridge.bridge import Store
from easel_bridge.news import topics


def test_all_uses_live_registry(tmp_path):
    def get(path, **params):
        if path == "trends/sources":
            return {
                "sources": [
                    {"id": "site", "default": False},
                    {"id": "ithome-rss"},
                    {"id": "off", "enabled": False},
                ]
            }
        if path == "ithome-trends":
            return {"groups": [{"source": "ithome", "items": [{"title": "one"}]}]}
        assert path == "trends" and params["platforms"] == "site"
        return {"trends": [{"platform": "site", "items": [{"title": "two"}]}]}

    result = topics(SimpleNamespace(db=Store(tmp_path), get=get), ["all"])
    assert {v["title"] for v in result["items"]} == {"one", "two"}
