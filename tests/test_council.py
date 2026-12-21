"""Exercise the production round coordinator with synthetic contributions only."""

import json
import time

import anyio
import pytest
from conftest import error_text, make_settings, payload
from mcp import Client

from ai_bridge import council, handoff
from ai_bridge.server import create_server
from ai_bridge.store import BridgeError
from ai_bridge.viewer import _feed

MODELS = ("gpt-6.3-astra", "claude-fable-5-2", "claude-opus-5-5")


def configure(home, models=MODELS, enabled=True, budget=6):
    (home / "config.toml").write_text(
        f"[ask]\nenabled = true\nmax_per_hour = {budget}\n[handoff]\nlocal_only = true\n"
        f"[handoff.council]\nenabled = {str(enabled).lower()}\n"
        f'requester = "chatgpt"\nmodels = {json.dumps(models)}\n'
    )
    return make_settings(home, "chatgpt")


def test_visibility_barriers_and_anonymous_peer_sets(home):
    settings = configure(home)
    models = council.panel(settings, "chatgpt")
    question = "Synthetic example for an independent assessment."
    flow = council.stages(question, models)
    step = next(flow)
    drafts = {model: f"Synthetic proposal {i}" for i, model in enumerate(models)}
    reviews = [f"Synthetic critique {i}" for i in range(3)]
    by_label = {}

    for i in range(council.CALLS):
        phase, model, prompt = step
        assert model == models[i % 3]
        assert not any(name in prompt for name in (*models, "chatgpt", "claude-code"))
        material = json.loads(prompt.split("\n", 1)[1])
        assert material["question"] == question
        if i < 3:
            assert phase == "analysis"
            assert material == {"question": question}
            answer = drafts[model]
        elif i < 6:
            assert phase == "review"
            assert set(material) == {"question", "proposals"}
            assert set(material["proposals"].values()) == set(drafts.values()) - {
                drafts[model]
            }
            assert not any(text in prompt for text in reviews)
            for label, text in material["proposals"].items():
                assert label in ("A", "B", "C")
                assert by_label.setdefault(label, text) == text
            answer = reviews[i - 3]
        else:
            assert phase == "collaboration"
            assert material["proposals"] == by_label and len(by_label) == 3
            assert sorted(material["reviews"]) == sorted(reviews)
            assert material["joint_answer"] == (
                "" if i == 6 else f"Synthetic revision {i - 1}"
            )
            answer = f"Synthetic revision {i}"
        if i < council.CALLS - 1:
            step = flow.send(answer)
        else:
            with pytest.raises(StopIteration) as finished:
                flow.send(answer)
            assert finished.value.value == answer


def test_cli_failure_releases_slot_without_recording_prompt(home, store):
    settings = configure(home, budget=9)
    prompt = "Synthetic private contribution"
    with pytest.raises(BridgeError, match="start failure"):
        council._invoke(
            settings,
            store,
            "chatgpt",
            str(home / "absent-codex"),
            council.ROUTES[MODELS[0]],
            prompt,
            time.monotonic() + 5,
        )
    [entry] = store.list_asks()
    assert entry["status"] == "failed" and entry["target"] == "council"
    assert entry["question_message_id"] is None and entry["answer_message_id"] is None
    [row] = _feed(settings.db_path, {"tab": "all"})["rows"]
    assert row["kind"] == "requests" and row["state"] == "failed"
    assert prompt not in json.dumps([entry, row])
    assert not store.search("chatgpt", "confidential", "Synthetic")["results"]
    assert not store.query("SELECT id FROM messages")
    assert not store.query("SELECT id FROM notes")


@pytest.mark.parametrize("bad_stage", [0, 2, 4, 5, 7])
def test_incomplete_round_never_advances(bad_stage):
    flow = council.stages("Synthetic task", MODELS)
    next(flow)
    for i in range(bad_stage):
        flow.send(f"Synthetic contribution {i}")
    with pytest.raises(BridgeError, match="stopped"):
        flow.send("")
    with pytest.raises(StopIteration):
        next(flow)


def test_invalid_or_sensitive_material_fails_closed(home):
    settings = configure(home, [MODELS[0]] * 3)
    with pytest.raises(BridgeError, match="three distinct"):
        council.panel(settings, "chatgpt")
    for invalid in ("Synthetic " * 1000, "password=" + "synthetic"):
        with pytest.raises(BridgeError):
            next(council.stages(invalid, MODELS))
        flow = council.stages("Synthetic task", MODELS)
        next(flow)
        with pytest.raises(BridgeError):
            flow.send(invalid)


def test_real_mcp_authorisation_preflight_and_private_audit(home, store):
    async def exercise():
        settings = configure(home, enabled=False)
        async with Client(create_server(settings, store)) as client:
            assert "bridge_council" not in {
                t.name for t in (await client.list_tools()).tools
            }
        settings = configure(home)
        for other in ("claude-code", "muse", "unidentified"):
            async with Client(
                create_server(make_settings(home, other), store)
            ) as client:
                assert "bridge_council" not in {
                    t.name for t in (await client.list_tools()).tools
                }
                assert not payload(await client.call_tool("bridge_status", {}))[
                    "council"
                ]["enabled"]
        async with Client(create_server(settings, store)) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert "bridge_council" in tools
            status = payload(await client.call_tool("bridge_status", {}))
            assert (
                status["council"]["enabled"] and status["council"]["calls_per_run"] == 9
            )
            assert not status["council"]["ready"]
            assert "nine remaining" in status["council"]["warning"]
            result = await client.call_tool(
                "bridge_council", {"question": "Synthetic private question"}
            )
            assert result.is_error and "nine remaining" in error_text(result)
            # A running server must not use an unapproved, changed panel.
            configure(home, enabled=False)
            changed = await client.call_tool(
                "bridge_council", {"question": "Synthetic private question"}
            )
            assert changed.is_error and "changed" in error_text(changed)
        settings = configure(home, budget=9)
        async with Client(create_server(settings, store)) as client:
            status = payload(await client.call_tool("bridge_status", {}))
            assert not status["council"]["ready"]
            assert "executables" in status["council"]["warning"]
        assert not store.list_asks()
        assert "Synthetic private" not in json.dumps(store.list_audit(50))
        assert "Synthetic private" not in json.dumps(
            _feed(settings.db_path, {"tab": "all"})
        )

    anyio.run(exercise)


def test_council_uses_only_fresh_stdin_sessions_and_no_prompt_arguments():
    for route in council.ROUTES.values():
        argv, data = handoff.command("program", *route, "Synthetic input")
        assert data == "Synthetic input" and data not in argv
        if route[0] == "chatgpt":
            assert "--ephemeral" in argv and argv[-1] == "-"
        else:
            assert route[0] == "claude-code" and "--no-session-persistence" in argv
            assert argv[argv.index("--tools") + 1] == ""
