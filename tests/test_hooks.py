"""Lifecycle hooks through the real Runtime, without paid model calls."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.contracts.hooks import HookContext, HookHandlerSpec, HookResult, HookSpec
from omniassistant.contracts.messages import Message
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import EventLogError, ExecutionError
from omniassistant.events import RunEvents
from omniassistant.hooks import HookError, HookRegistry, HookRunner
from omniassistant.hooks.builtins import builtin_registry
from omniassistant.hooks.registry import load_specs
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.infrastructure.transport.worker_protocol import public_event
from omniassistant.permissions.service import PermissionService
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def registry(callback, *events, **options):
    return HookRegistry(
        tuple(HookSpec(f"check-{event}", event, "test", **options) for event in events),
        (HookHandlerSpec("test", "v1", callback),),
    )


def engine(provider, hooks, **options):
    return build_engine(
        provider,
        coding_tools(),
        Approval(),
        include_global_instructions=False,
        hooks=hooks,
        **options,
    )


def events(result):
    return [json.loads(line) for line in Path(result.log_path).read_text().splitlines()]


def task(agent, root, *, session=None, config=None, mode="execute"):
    return asyncio.run(
        agent.submit(
            session or Session(root), TaskIntent("Do the task", config or RunConfig(), mode=mode)
        )
    )


async def continue_hook(context, options):
    return HookResult()


def test_registry_validation_matching_digest_and_private_options():
    spec = HookSpec(
        "check", "before_tool", "test", ("write_file",), options_json='{"secret": "private"}'
    )
    hooks = HookRegistry((spec,), (HookHandlerSpec("test", "v1", continue_hook),))
    assert hooks.match("before_tool", "write_file")
    assert not hooks.match("after_tool", "write_file")
    assert not hooks.match("before_tool", "read_file")
    assert "private" not in repr(spec) + json.dumps(hooks.manifest())
    assert hooks.digest != registry(continue_hook, "before_tool").digest
    assert HookRegistry().digest is None
    alternate = replace(spec, options_json=' { "secret" : "private" } ')
    assert (
        HookRegistry((alternate,), (HookHandlerSpec("test", "v1", continue_hook),)).digest
        == hooks.digest
    )
    with pytest.raises(ValueError):
        HookRegistry((spec, spec), (HookHandlerSpec("test", "v1", continue_hook),))
    with pytest.raises(ValueError):
        HookRegistry((), (HookHandlerSpec("test", "v1", lambda c, o: HookResult()),))


@pytest.mark.parametrize(
    "changes",
    [
        {"event": "unknown"},
        {"event": []},
        {"handler": "module.function"},
        {"timeout_s": 0},
        {"timeout_s": True},
        {"timeout_s": float("nan")},
        {"tools": ("a", "a")},
        {"tools": ("*",)},
        {"options_json": "[]"},
        {"options_json": '{"x": NaN}'},
        {"options_json": "{"},
    ],
)
def test_invalid_specs_fail_at_assembly(changes):
    with pytest.raises(ValueError):
        HookRegistry(
            (replace(HookSpec("check", "before_tool", "test"), **changes),),
            (HookHandlerSpec("test", "v1", continue_hook),),
        )


@pytest.mark.parametrize("raw", ["{}", "[{}]", "[true]", '[{"command":"echo secret"}]', "[" * 2000])
def test_invalid_host_json_does_not_echo_inputs(raw):
    with pytest.raises(ValueError) as caught:
        load_specs(raw)
    assert "secret" not in str(caught.value)


def test_settings_select_only_reviewed_handlers(tmp_path, monkeypatch):
    raw = (
        '[{"name":"guard","event":"before_tool","handler":"protect_paths",'
        '"options":{"paths":["protected"]}}]'
    )
    monkeypatch.setenv("OMNIASSISTANT_HOOKS", raw)
    settings = Settings.load(str(tmp_path / "missing"))
    assert builtin_registry(settings.hooks).digest
    for changes in [{"handler": "os.system"}, {"event": "after_tool"}, {"options": {}}]:
        item = {**json.loads(raw)[0], **changes}
        monkeypatch.setenv("OMNIASSISTANT_HOOKS", json.dumps([item]))
        with pytest.raises(ValueError):
            Settings.load(str(tmp_path / "missing"))


def test_each_handler_has_an_independent_snapshot_and_options():
    seen = []

    async def handler(context, options):
        seen.append((context.data["arguments"]["path"], options["a"]))
        context.data["arguments"]["path"] = "changed"
        options["a"] = "changed"
        return HookResult()

    async def scenario():
        hooks = HookRegistry(
            tuple(
                HookSpec(name, "before_tool", "test", options_json='{"a":"original"}')
                for name in ("one", "two")
            ),
            (HookHandlerSpec("test", "v1", handler),),
        )
        data = {"arguments": {"path": "original"}}
        sink = MemorySink()
        await HookRunner(hooks, RunEvents(sink, "s", "r")).invoke(
            HookContext("before_tool", "s", "r", "execute", "local", data=data)
        )
        assert data["arguments"]["path"] == "original"
        assert [e["data"]["hook_id"] for e in sink.events if e["type"] == "hook.started"] == [
            "one",
            "two",
        ]

    asyncio.run(scenario())
    assert seen == [("original", "original")] * 2


@pytest.mark.parametrize(
    "behavior,code",
    [
        ("block", "hook_blocked"),
        ("raise", "hook_error"),
        ("timeout", "hook_timeout"),
        ("invalid", "hook_invalid_result"),
        ("large", "hook_invalid_result"),
    ],
)
@pytest.mark.parametrize("event", ["before_run", "after_run"])
def test_failures_have_safe_codes_and_notification_errors_are_isolated(behavior, code, event):
    async def handler(context, options):
        if behavior == "raise":
            raise ValueError("api_key=DO_NOT_LEAK")
        if behavior == "timeout":
            await asyncio.sleep(10)
        if behavior == "invalid":
            return True
        if behavior == "large":
            return HookResult(reason="x" * 10000)
        return HookResult("block", "checked")

    async def scenario():
        sink = MemorySink()
        runner = HookRunner(registry(handler, event, timeout_s=0.01), RunEvents(sink, "s", "r"))
        context = HookContext(event, "s", "r", "execute", "local")
        if event == "before_run":
            with pytest.raises(HookError) as caught:
                await runner.invoke(context)
            assert caught.value.code == code
        else:
            await runner.invoke(context)
        assert "DO_NOT_LEAK" not in json.dumps(sink.events)
        assert sink.events[-1]["data"]["error_code"] == (
            "hook_invalid_result" if behavior == "block" and event == "after_run" else code
        )

    asyncio.run(scenario())


def test_cancelled_handler_exits_and_records_cancellation():
    async def scenario():
        entered, closed = asyncio.Event(), asyncio.Event()

        async def handler(context, options):
            entered.set()
            try:
                await asyncio.sleep(10)
            finally:
                closed.set()

        sink = MemorySink()
        runner = HookRunner(registry(handler, "before_run"), RunEvents(sink, "s", "r"))
        running = asyncio.create_task(
            runner.invoke(HookContext("before_run", "s", "r", "execute", "local"))
        )
        await entered.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert closed.is_set() and sink.events[-1]["data"]["status"] == "cancelled"

    asyncio.run(scenario())


def test_notification_log_failure_is_fatal():
    class BrokenSink:
        def append(self, event):
            if event["type"] == "hook.finished":
                raise EventLogError("broken")

    runner = HookRunner(registry(continue_hook, "after_run"), RunEvents(BrokenSink(), "s", "r"))
    with pytest.raises(EventLogError):
        asyncio.run(runner.invoke(HookContext("after_run", "s", "r", "execute", "local")))


def test_before_run_block_skips_model_but_finishes_and_releases_session(tmp_path):
    async def handler(context, options):
        return HookResult("block", "not_ready")

    provider = FakeProvider()
    session = Session(tmp_path)
    result = task(engine(provider, registry(handler, "before_run")), tmp_path, session=session)
    assert result.stop_reason == "hook_blocked" and result.steps == 0
    assert not provider.requests and session.usable
    loaded = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert not loaded.interrupted
    assert (
        task(
            engine(FakeProvider(response(text="ok")), HookRegistry()), tmp_path, session=loaded
        ).status
        == "completed"
    )


def test_path_guard_blocks_before_prepare_and_preserves_other_files(tmp_path):
    hooks = builtin_registry(
        (
            HookSpec(
                "guard",
                "before_tool",
                "protect_paths",
                ("write_file",),
                options_json='{"paths":["protected"]}',
            ),
        )
    )
    provider = FakeProvider(
        response(
            call("write_file", {"path": "protected/result.txt", "content": "bad"}, "one"),
            call("write_file", {"path": "allowed.txt", "content": "verified"}, "two"),
        ),
        response(text="done"),
    )
    approval = Approval(True)
    agent = build_engine(
        provider, coding_tools(), approval, hooks=hooks, include_global_instructions=False
    )
    result = task(agent, tmp_path)
    assert result.status == "completed", result.error
    assert not (tmp_path / "protected").exists()
    assert (tmp_path / "allowed.txt").read_text() == "verified"
    assert [a.call_id for a in approval.requests] == ["two"]
    tool_results = [e["data"] for e in events(result) if e["type"] == "tool.finished"]
    assert tool_results[0]["error_code"] == "hook_blocked"


@pytest.mark.parametrize(
    "mode,decision,expected",
    [
        ("execute", "deny", "policy_denied"),
        ("plan", "allow", "plan_read_only"),
    ],
)
def test_hooks_cannot_override_denial_or_plan(mode, decision, expected, tmp_path):
    seen = []

    async def handler(context, options):
        seen.append(context.event)
        return HookResult()

    provider = FakeProvider(
        response(call("write_file", {"path": "bad", "content": "x"})), response(text="done")
    )
    agent = engine(
        provider,
        registry(handler, "before_tool", "after_tool"),
        permissions=PermissionService(host_rules=(PermissionRule("write_file", decision),)),
    )
    result = task(agent, tmp_path, mode=mode)
    assert "before_tool" not in seen and seen == ["after_tool"]
    assert not (tmp_path / "bad").exists()
    assert any(e["data"].get("error_code") == expected for e in events(result))


def test_lifecycle_order_and_notification_failure_do_not_repeat_tools(tmp_path):
    seen = []
    session = Session(tmp_path)

    async def handler(context, options):
        seen.append(context.event)
        if context.event == "before_tool":
            context.data["arguments"]["path"] = "wrong.txt"
        if context.event == "after_tool":
            assert context.data["entered_execution"]
            raise ValueError("private")
        if context.event == "after_run":
            assert context.data["status"] == "completed"
        return HookResult()

    provider = FakeProvider(
        response(call("write_file", {"path": "result.txt", "content": "ok"})), response(text="done")
    )
    result = task(
        engine(provider, registry(handler, "before_run", "before_tool", "after_tool", "after_run")),
        tmp_path,
        session=session,
    )
    assert result.status == "completed" and len(provider.requests) == 2
    assert seen == ["before_run", "before_tool", "after_tool", "after_run"]
    assert (tmp_path / "result.txt").read_text() == "ok" and not (tmp_path / "wrong.txt").exists()
    trace = events(result)
    assert trace[-1]["type"] == "run.finished"
    finished_index = next(i for i, e in enumerate(trace) if e["type"] == "tool.finished")
    assert trace[finished_index + 1]["type"] == "hook.started"


def test_cancel_after_tool_keeps_confirmed_result_and_does_not_call_model_again(tmp_path):
    async def scenario():
        entered = asyncio.Event()

        async def handler(context, options):
            entered.set()
            await asyncio.sleep(10)

        provider = FakeProvider(
            response(call("write_file", {"path": "result.txt", "content": "ok"}))
        )
        session = Session(tmp_path)
        agent = engine(provider, registry(handler, "after_tool"))
        running = asyncio.create_task(
            agent.submit(session, TaskIntent("write", RunConfig(), run_id="cancel-hook"))
        )
        await entered.wait()
        assert agent.cancel("cancel-hook")
        result = await running
        assert result.status == "cancelled" and session.usable
        assert len(provider.requests) == 1
        assert json.loads(session.history[-1].content)["status"] == "ok"
        assert (tmp_path / "result.txt").read_text() == "ok"
        assert len([e for e in events(result) if e["type"] == "tool.finished"]) == 1

    asyncio.run(scenario())


def test_manual_compaction_hooks_surround_committed_summary_and_do_not_replay(tmp_path):
    from test_context import summary

    seen = []
    session = Session(tmp_path, history=[Message("user", "fact"), Message("assistant", "answer")])

    async def handler(context, options):
        seen.append(context.event)
        if context.event == "after_compact":
            assert session.history[0].content.startswith("[会话摘要]")
            raw = (
                JournalRepository(tmp_path / ".omniassistant/sessions")
                .path(session.session_id)
                .read_text()
            )
            assert '"type": "compact"' in raw
        return HookResult()

    agent = engine(
        FakeProvider(summary()),
        registry(handler, "before_run", "before_compact", "after_compact", "after_run"),
    )
    result = asyncio.run(agent.compact(session, CompactIntent("facts", RunConfig())))
    assert result.status == "completed" and result.steps == 0
    assert seen == ["before_run", "before_compact", "after_compact", "after_run"]
    JournalRepository(tmp_path / ".omniassistant/sessions").load(tmp_path, session.session_id)
    assert len(seen) == 4


def test_failed_summary_has_no_after_compact(tmp_path):
    seen = []

    async def handler(context, options):
        seen.append(context.event)
        return HookResult()

    session = Session(tmp_path, history=[Message("user", "fact")])
    agent = engine(
        FakeProvider(response(text="invalid summary")),
        registry(handler, "before_compact", "after_compact"),
    )
    result = asyncio.run(agent.compact(session, CompactIntent("", RunConfig())))
    assert result.stop_reason == "compact_failed" and seen == ["before_compact"]


def test_changed_hook_configuration_invalidates_restored_plan(tmp_path):
    (tmp_path / "input.txt").write_text("original")
    first = registry(continue_hook, "before_tool")
    provider = FakeProvider(
        response(call("read_file", {"path": "input.txt"})), response(text="Plan")
    )
    session = Session(tmp_path)
    result = task(engine(provider, first), tmp_path, session=session, mode="plan")
    assert result.plan_status == "pending"
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert restored.plans[(result.plan.plan_id, result.plan.version)].hooks == first.digest
    later = FakeProvider()
    agent = engine(later, registry(continue_hook, "before_tool", timeout_s=2))
    confirmed = asyncio.run(
        agent.confirm_plan(restored, ConfirmPlanIntent(result.plan, RunConfig()))
    )
    assert confirmed.stop_reason == "plan_stale" and not later.requests
    assert agent.get_plan(restored).reason == "hooks_changed"


def test_public_projection_excludes_private_hook_data():
    event = {
        "type": "hook.finished",
        "step_id": 1,
        "data": {
            "hook_id": "guard",
            "event": "before_tool",
            "status": "blocked",
            "error_code": "hook_blocked",
            "arguments": {"password": "private"},
            "reason": "private",
            "output": "private",
        },
    }
    public = public_event(event)
    assert public["data"]["status"] == "blocked"
    assert "private" not in json.dumps(public)


def test_cli_loads_configured_hook_and_queries_do_not_trigger_it(tmp_path, monkeypatch, capsys):
    from test_skill_cli import arguments

    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    monkeypatch.setenv(
        "OMNIASSISTANT_HOOKS",
        '[{"name":"guard","event":"before_tool","handler":"protect_paths","options":{"paths":["result.txt"]}}]',
    )
    provider = Provider(
        response(call("write_file", {"path": "result.txt", "content": "bad"})),
        response(text="blocked"),
    )
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "/config"))) == 0
    assert not provider.requests and not (tmp_path / ".omniassistant").exists()
    capsys.readouterr()
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "write the file"))) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == "completed"
    assert not (tmp_path / "result.txt").exists()
    assert "[hook] guard blocked" in output.err


def test_trigger_total_budget_and_reentry_are_bounded():
    async def scenario():
        calls = []

        async def slow(context, options):
            calls.append(context.hook_id)
            await asyncio.sleep(10)

        hooks = HookRegistry(
            (HookSpec("first", "after_run", "test"), HookSpec("second", "after_run", "test")),
            (HookHandlerSpec("test", "v1", slow),),
            trigger_timeout_s=0.01,
        )
        sink = MemorySink()
        await HookRunner(hooks, RunEvents(sink, "s", "r")).invoke(
            HookContext("after_run", "s", "r", "execute", "local")
        )
        assert calls == ["first"]
        assert [e["data"]["status"] for e in sink.events if e["type"] == "hook.finished"] == [
            "timeout",
            "timeout",
        ]

        async def recursive(context, options):
            await runner.invoke(context)
            return HookResult()

        runner = HookRunner(registry(recursive, "before_run"), RunEvents(MemorySink(), "s", "r"))
        with pytest.raises(HookError) as caught:
            await runner.invoke(HookContext("before_run", "s", "r", "execute", "local"))
        assert caught.value.code == "hook_error"

    asyncio.run(scenario())


def test_block_does_not_enter_preflight(tmp_path):
    from omniassistant.tools.base import ToolRegistry
    from omniassistant.tools.files import WriteFile

    class UnexpectedPrepare(WriteFile):
        async def prepare(self, arguments, context):
            pytest.fail("Hook must block before preflight")

    async def handler(context, options):
        return HookResult("block", "blocked")

    tools = ToolRegistry()
    tools.register(UnexpectedPrepare())
    provider = FakeProvider(
        response(call("write_file", {"path": "file", "content": "x"})), response(text="done")
    )
    agent = build_engine(
        provider,
        tools,
        Approval(),
        hooks=registry(handler, "before_tool"),
        include_global_instructions=False,
    )
    result = task(agent, tmp_path)
    assert result.status == "completed"
    assert json.loads(provider.requests[-1].messages[-1].content)["error_code"] == "hook_blocked"


def test_cancel_before_tool_notifies_current_call_and_settles_remaining_batch(tmp_path):
    async def scenario():
        entered = asyncio.Event()
        seen = []

        async def handler(context, options):
            seen.append((context.event, context.call_id))
            if context.event == "before_tool":
                entered.set()
                await asyncio.sleep(10)
            else:
                assert context.data["result"]["status"] == "cancelled"
                assert not context.data["entered_execution"]
            return HookResult()

        provider = FakeProvider(
            response(
                call("write_file", {"path": "one", "content": "x"}, "one"),
                call("write_file", {"path": "two", "content": "x"}, "two"),
            )
        )
        session = Session(tmp_path)
        agent = engine(provider, registry(handler, "before_tool", "after_tool"))
        running = asyncio.create_task(
            agent.submit(session, TaskIntent("write", RunConfig(), run_id="cancel"))
        )
        await entered.wait()
        agent.cancel("cancel")
        result = await running
        assert result.status == "cancelled" and session.usable
        assert seen == [("before_tool", "one"), ("after_tool", "one")]
        assert [m.tool_call_id for m in session.history[-2:]] == ["one", "two"]
        assert not (tmp_path / "one").exists() and not (tmp_path / "two").exists()

    asyncio.run(scenario())


def test_hook_registry_cannot_change_during_an_active_run(tmp_path):
    agent = None

    async def handler(context, options):
        with pytest.raises(ValueError, match="idle"):
            agent.hooks = HookRegistry()
        return HookResult()

    hooks = registry(handler, "before_run")
    agent = engine(FakeProvider(response(text="done")), hooks)
    assert task(agent, tmp_path).status == "completed"
    assert agent.hooks is hooks
    agent.hooks = HookRegistry()
    assert agent.hooks.digest is None


def test_cancel_after_run_invalidates_pending_plan_and_finishes_journal(tmp_path):
    async def scenario():
        entered = asyncio.Event()

        async def handler(context, options):
            entered.set()
            await asyncio.sleep(10)

        (tmp_path / "input.txt").write_text("original")
        provider = FakeProvider(
            response(call("read_file", {"path": "input.txt"})), response(text="Plan")
        )
        agent = engine(provider, registry(handler, "after_run"))
        session = Session(tmp_path)
        running = asyncio.create_task(
            agent.submit(session, TaskIntent("plan", RunConfig(), run_id="final-hook", mode="plan"))
        )
        await entered.wait()
        agent.cancel("final-hook")
        result = await running
        assert result.status == "cancelled" and result.plan_status == "invalidated"
        assert agent.get_plan(session).reason == "execution_cancelled"
        loaded = JournalRepository(tmp_path / ".omniassistant/sessions").load(
            tmp_path, session.session_id
        )
        assert not loaded.interrupted and session.usable

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["prune", "threshold", "overflow"])
def test_automatic_compaction_hooks_skip_pruning_and_cover_overflow(tmp_path, kind):
    from test_context import old_batch, summary

    from omniassistant.errors import ModelError

    seen = []

    async def handler(context, options):
        seen.append((context.event, context.data["reason"]))
        return HookResult()

    config = RunConfig()
    if kind == "prune":
        history = [*old_batch(), Message("assistant", "x" * 1500)]
        provider = FakeProvider(response(text="done"))
        config = RunConfig(
            context_limit=8000, max_output_tokens=500, retain_ratio=0.04, compact_threshold=0.6
        )
    elif kind == "threshold":
        history = [Message("assistant", "x" * 21000), Message("assistant", "y" * 3000)]
        config = RunConfig(
            context_limit=15000, max_output_tokens=500, retain_ratio=0.05, compact_threshold=0.6
        )
        provider = FakeProvider(summary(), response(text="done"))
    else:
        history = [Message("user", "constraint"), Message("assistant", "history" * 900)]
        provider = FakeProvider(
            ModelError("context_budget", "overflow"), summary(), response(text="done")
        )
    agent = engine(provider, registry(handler, "before_compact", "after_compact"))
    result = task(agent, tmp_path, session=Session(tmp_path, history=history), config=config)
    assert result.status == "completed", result.error
    assert seen == ([] if kind == "prune" else [("before_compact", kind), ("after_compact", kind)])


def test_control_tools_and_skipped_batch_items_do_not_trigger_tool_hooks(tmp_path):
    from test_plan_workflow import exit_plan, read, run, setup, write

    from omniassistant.contracts.plan_review import PlanReviewDecision

    seen = []

    async def handler(context, options):
        seen.append((context.event, context.data["tool"], context.mode))
        return HookResult()

    parts = setup(
        tmp_path,
        [
            response(
                call("EnterPlanMode", {}),
                call("write_file", {"path": "bad", "content": "x"}, "skip"),
            ),
            read(),
            exit_plan(),
            write(),
            response(text="done"),
        ],
        [PlanReviewDecision("approve")],
        mode="execute",
    )
    parts[0].hooks = registry(handler, "before_tool", "after_tool")
    result = run(parts)
    assert result.status == "completed", result.error
    assert seen == [
        ("before_tool", "read_file", "plan"),
        ("after_tool", "read_file", "plan"),
        ("before_tool", "write_file", "execute"),
        ("after_tool", "write_file", "execute"),
    ]
    assert parts[0].get_plan(parts[1]).hooks == parts[0].hooks.digest
    assert not (tmp_path / "bad").exists()


def test_mcp_tools_use_same_hook_chain(tmp_path, monkeypatch):
    from test_mcp import NAME, config, service

    from omniassistant.integrations.mcp.tools import register_mcp_tools

    async def handler(context, options):
        return HookResult("block", "business_rule")

    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            tools = await register_mcp_tools(coding_tools(), (config(),))
            provider = FakeProvider(response(call(NAME, {"value": "no"})), response(text="blocked"))
            agent = build_engine(
                provider,
                tools,
                Approval(),
                hooks=registry(handler, "before_tool"),
                include_global_instructions=False,
            )
            result = await agent.submit(Session(tmp_path), TaskIntent("call", RunConfig()))
            assert result.status == "completed" and not state.calls
            assert (
                json.loads(provider.requests[-1].messages[-1].content)["error_code"]
                == "hook_blocked"
            )

    asyncio.run(scenario())


def test_mcp_unknown_outcome_stops_without_after_tool_or_replay(tmp_path, monkeypatch):
    from test_mcp import NAME, config, service

    from omniassistant.integrations.mcp.tools import register_mcp_tools

    seen = []

    async def handler(context, options):
        seen.append(context.event)
        return HookResult()

    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            state.delay = 10
            tools = await register_mcp_tools(coding_tools(), (config(read_only=(), timeout_s=0.1),))
            provider = FakeProvider(response(call(NAME, {"value": "once"})))
            agent = build_engine(
                provider,
                tools,
                Approval(),
                hooks=registry(handler, "before_tool", "after_tool", "after_run"),
                include_global_instructions=False,
            )
            session = Session(tmp_path)
            result = await agent.submit(session, TaskIntent("call", RunConfig()))
            assert result.stop_reason == "mcp_outcome_unknown" and not session.usable
            assert state.calls == ["once"] and len(provider.requests) == 1
            assert seen == ["before_tool", "after_run"]

    asyncio.run(scenario())


def test_notification_failure_does_not_hide_cleanup_failure(tmp_path):
    from omniassistant.services.workspace.local import LocalWorkspace

    class BrokenCleanup(LocalWorkspace):
        async def close(self):
            raise ExecutionError("cleanup_failed", "cannot close")

    async def handler(context, options):
        assert context.data["status"] == "failed"
        assert context.data["stop_reason"] == "cleanup_failed"
        raise ValueError("do not mask the original error")

    agent = engine(
        FakeProvider(response(text="done")),
        registry(handler, "after_run"),
        execution_factory=lambda session, events: BrokenCleanup(session.workspace),
    )
    result = task(agent, tmp_path)
    assert result.stop_reason == "cleanup_failed" and result.status == "failed"


def test_web_worker_applies_hook_before_sandbox_or_approval(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    import httpx

    from omniassistant.entrypoints import web_worker

    class Provider(FakeProvider):
        closed = False

        async def aclose(self):
            self.closed = True

    provider = Provider(
        response(call("write_file", {"path": "protected", "content": "bad"})),
        response(text="blocked"),
    )
    monkeypatch.setattr(web_worker, "DeepSeekProvider", lambda *a, **kw: provider)
    published = []

    async def publish(queue, body):
        published.append((queue, body))

    async def scenario():
        async with httpx.AsyncClient(
            base_url="http://backend.example",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"allowed": True, "cancelled": False})
            ),
        ) as api:
            worker = SimpleNamespace(
                api=api,
                private=tmp_path / "private",
                snapshots=tmp_path / "snapshots",
                artifacts=tmp_path / "artifacts",
                approval_timeout=30,
                publish=publish,
                settings=Settings(
                    api_key="fixture",
                    agent_env_url="http://unused.example",
                    hooks=(
                        HookSpec(
                            "guard",
                            "before_tool",
                            "protect_paths",
                            options_json='{"paths":["protected"]}',
                        ),
                    ),
                ),
            )
            job = web_worker.Job(worker, str(uuid4()), str(uuid4()))
            result = await job.execute(
                {
                    "kind": "task",
                    "task": "write",
                    "session_id": str(uuid4()),
                    "snapshot_id": None,
                    "manifest": [],
                    "exports": [],
                    "config": {
                        "model_id": "deepseek-flash",
                        "default_limit": 200000,
                        "context_window": 1000000,
                    },
                }
            )
            await job.project()
            assert result["status"] == "completed" and provider.closed
            assert job.sandbox.sandbox_id is None and job.sandbox.closed
            assert not any(queue == "approval" for queue, _ in published)
            assert any(
                queue == "event" and body["type"] == "hook.finished" for queue, body in published
            )

    asyncio.run(scenario())
