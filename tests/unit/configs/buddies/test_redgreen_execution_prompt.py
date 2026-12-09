from dataclasses import replace
from pathlib import Path

import pytest

from roundtable.bundle import CONFIGS_DIR
from roundtable.capabilities import RuntimeCapabilities, always_on_tool_names, builtin_tool_names
from roundtable.graph import Configuration, terminal_tool_family
from roundtable.runtime.agent_setup import graph_custom_agents, validate_agents


@pytest.mark.parametrize("shell", ["bash", "powershell"])
def test_redgreen_gets_only_the_available_terminal_family_and_its_policy(shell) -> None:
    root = Path(CONFIGS_DIR) / "buddies"
    entry = Configuration.from_file(root).by_key["redgreen"]
    grants = {"view", "rg", "glob", *terminal_tool_family(shell)}
    fields = graph_custom_agents(root / "prompts" / "Reviewer", (entry,), grantable_tools=grants)[
        "redgreen"
    ]
    assert set(fields.tools or ()) == grants
    assert fields.tool_policy is not None
    assert fields.tool_policy.tool_names == (shell, f"read_{shell}")
    prompt = " ".join(fields.prompt.split())
    assert "smallest targeted selector" in prompt
    assert "monorepo-wide suites are prohibited" in prompt
    assert "selector scope and expected maximum duration" in prompt
    assert f"`{shell}` invocations are capped at 120 seconds" in prompt
    assert "detached execution is disabled" in prompt
    assert f"`read_{shell}.delay` is capped at 30 seconds" in prompt


def test_buddies_live_validation_requires_a_complete_terminal_family() -> None:
    config = Configuration.from_file(Path(CONFIGS_DIR) / "buddies")
    models = frozenset(entry.model for entry in config.entries if entry.model)
    builtin = builtin_tool_names() - set(terminal_tool_family("powershell"))
    capabilities = RuntimeCapabilities(
        model_ids=models,
        builtin_tool_ids=builtin | frozenset(terminal_tool_family("bash")),
        always_on_tool_ids=always_on_tool_names(),
        cli_version="1.0.110",
        sdk_package_version="1.0.10rc1",
        sdk_protocol_version="3",
        tool_source="probe",
        reasoning_effort_supported_models=models,
        reasoning_efforts_by_model={
            model: frozenset({"low", "medium", "high", "xhigh"}) for model in models
        },
    )
    assert validate_agents(config=config, runtime_capabilities=capabilities).ok
    fields = graph_custom_agents(
        config.root / "prompts" / "Reviewer",
        config.entries,
        grantable_tools=capabilities.builtin_tool_ids - capabilities.always_on_tool_ids,
    )
    assert {key for key, agent in fields.items() if "bash" in (agent.tools or ())} == {
        "bigoh",
        "countercase",
        "north_star",
        "redgreen",
        "taintcheck",
    }
    incomplete = replace(
        capabilities, builtin_tool_ids=capabilities.builtin_tool_ids - {"read_bash"}
    )
    report = validate_agents(config=config, runtime_capabilities=incomplete)
    assert any("redgreen: no complete terminal tool family available" in e for e in report.errors)
