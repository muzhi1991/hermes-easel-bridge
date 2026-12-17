import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from easel_bridge.bridge import Store


def test_bound_chat_has_no_static_context(tmp_path, monkeypatch):
    plugin_path = Path(__file__).resolve().parents[1] / "__init__.py"
    spec = importlib.util.spec_from_file_location("test_bridge_plugin", plugin_path)
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    session = SimpleNamespace(
        bound_session_key=lambda: "private",
        bound_session_env=lambda name: "weixin",
        _SESSION_TURN_EVENT=SimpleNamespace(get=lambda: SimpleNamespace(internal=True)),
    )
    monkeypatch.setitem(
        sys.modules, "gateway", SimpleNamespace(session_context=session)
    )
    monitor = importlib.import_module(spec.name + ".easel_bridge.monitor")
    monkeypatch.setattr(monitor.Monitor, "start", lambda self: None)
    tools, hooks = {}, {}
    ctx = SimpleNamespace(
        _manager=SimpleNamespace(owner_home=tmp_path),
        get_config=lambda name, default: (
            "private" if name == "session_key" else default
        ),
        register_tool=lambda name, **kw: tools.update({name: kw}),
        register_hook=hooks.__setitem__,
        current_cron_execution=lambda: None,
        on_unload=lambda callback: None,
    )
    plugin.register(ctx)
    hook = hooks["pre_llm_call"]
    assert hook(user_message="你好", is_first_turn=True) is None
    assert hook(user_message="接着改", is_first_turn=False) is None
    assert "不发布" not in tools["easel_send"]["schema"]["description"]
    for action in ("easel_send", "easel_answer"):
        result = json.loads(tools[action]["handler"]({}))
        assert result["error"] == "Direct user message required"

    store = Store(tmp_path / "plugin-data/hermes-easel-bridge")
    store.run("INSERT INTO turns(tid,live) VALUES ('test',1)")
    store.record("test", 1, "failed", {})
    store.run("UPDATE events SET created=0")
    assert hook(user_message="[Easel event]") is None
    assert json.loads(hook(user_message="有更新吗")["context"]) == {
        "Easel 超三天未读更新数": 1
    }
    assert hook(user_message="继续") is None
