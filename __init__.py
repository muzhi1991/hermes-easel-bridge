"""Hermes gateway adapter. One installation per private Weixin profile."""

import httpx


def register(ctx):
    from gateway import session_context as session

    from .easel_bridge.bridge import Easel, Store, check
    from .easel_bridge.monitor import Monitor
    from .easel_bridge.tools import NEWS, TOOLS, encode, invoke

    key = ctx.get_config("session_key", "")
    store = Store(ctx._manager.owner_home / "plugin-data" / "hermes-easel-bridge")
    api = Easel(store, ctx.get_config("url", "http://127.0.0.1:7860"))
    monitor = Monitor(api, key, ctx)

    def bound():
        return bool(
            key
            and session.bound_session_key() == key
            and session.bound_session_env("HERMES_SESSION_PLATFORM") == "weixin"
        )

    def handler(name):
        def call(params, **kw):
            try:
                cron = (
                    ctx.current_cron_execution() is not None
                    or session.bound_session_env("HERMES_CRON_SESSION") == "1"
                )
                if cron:
                    check(name in NEWS, "Digest tools only")
                else:
                    check(
                        bound() and name != "digest",
                        "Use your configured private Weixin session",
                    )
                op = ""
                if name in ("send", "answer"):
                    event = session._SESSION_TURN_EVENT.get()
                    check(
                        event is not None
                        and not event.internal
                        and not ctx.turn_origin(),
                        "Direct user message required",
                    )
                    check(monitor.active(), "Gateway not ready")
                    op = (
                        session.bound_session_env("HERMES_SESSION_MESSAGE_ID")
                        or getattr(event, "message_id", "")
                        or kw.get("turn_id")
                    )
                    check(op, "Missing message identity")
                    op = (
                        key
                        + "|"
                        + str(op)
                        + "|"
                        + str(
                            params.get("conversation_id")
                            or params.get("topic_ref")
                            or "new"
                        )
                    )
                result = invoke(api, name, params, operation=op, notify=True)
                return encode(result)
            except httpx.HTTPStatusError as e:
                return encode(
                    {
                        "error": f"Easel HTTP {e.response.status_code}. Check history before retrying."
                    }
                )
            except httpx.HTTPError:
                return encode(
                    {"error": "Easel temporarily unavailable. Do not resubmit."}
                )
            except (ValueError, KeyError, TypeError, IndexError) as e:
                return encode({"error": str(e)[:160]})
            finally:
                if name == "send":
                    monitor.wake.set()

        return call

    def pending_updates(user_message="", **kwargs):
        if not bound() or "[Easel event]" in (user_message or ""):
            return
        updates = store.pending_updates()
        if updates:
            return {"context": encode(updates)}

    for name, spec in TOOLS.items():
        full = "easel_" + name
        ctx.register_tool(
            name=full,
            toolset="easel_news" if name in NEWS else "easel_chat",
            schema={"name": full, **spec},
            handler=handler(name),
            default_platforms=["cron"] if name in NEWS else ["weixin"],
        )
    ctx.register_hook("pre_llm_call", pending_updates)
    ctx.register_hook("on_session_reset", monitor.reset)
    ctx.on_unload(monitor.close)
    if key:
        monitor.start()
