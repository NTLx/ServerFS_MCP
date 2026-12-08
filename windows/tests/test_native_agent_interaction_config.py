"""Native operator opt-in: TOML, explicit env override and actual CLI projection."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_mcp import cli, main
from serverfs_mcp.config import (
    agent_apps_enabled_from_env,
    agent_elicitation_enabled_from_env,
)
from serverfs_mcp.native_config import NativeConfigError, load_native_config


def _config(tmp_path: Path, options: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    config = tmp_path / "serverfs.toml"
    config.write_text(
        "[server]\n"
        + options
        + "\n[[workdirs]]\nalias = 'repo'\npath = "
        + json.dumps(str(root))
        + "\nread_only = true\n",
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ("", (False, False)),
        ("agent_apps_enabled = true", (True, False)),
        ("agent_elicitation_enabled = true", (False, True)),
        ("agent_apps_enabled = true\nagent_elicitation_enabled = true", (True, True)),
        ("agent_apps_enabled = false\nagent_elicitation_enabled = false", (False, False)),
    ],
)
def test_native_config_opt_ins_are_independent(tmp_path, options, expected):
    workdirs, settings = load_native_config(_config(tmp_path, options))
    assert (settings.agent_apps_enabled, settings.agent_elicitation_enabled) == expected
    assert not settings.bridge_required
    assert workdirs[0].read_only


@pytest.mark.parametrize("key", ["agent_apps_enabled", "agent_elicitation_enabled"])
@pytest.mark.parametrize("raw", ['"true"', "1", "[]"])
def test_native_config_rejects_non_boolean(tmp_path, key, raw):
    with pytest.raises(NativeConfigError, match=rf"server\.{key} must be true or false"):
        load_native_config(_config(tmp_path, f"{key} = {raw}"))


@pytest.mark.parametrize(
    ("parser", "key"),
    [
        (agent_apps_enabled_from_env, "SERVERFS_AGENT_APPS_ENABLED"),
        (agent_elicitation_enabled_from_env, "SERVERFS_AGENT_ELICITATION_ENABLED"),
    ],
)
def test_environment_override_and_default(parser, key):
    assert not parser({})
    assert parser({}, default=True)
    assert parser({key: ""}, default=True)
    assert not parser({key: "false"}, default=True)
    assert parser({key: "true"}, default=False)
    with pytest.raises(ValueError, match=key):
        parser({key: "invalid"}, default=True)


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, (True, False)),
        (
            {
                "SERVERFS_AGENT_APPS_ENABLED": "false",
                "SERVERFS_AGENT_ELICITATION_ENABLED": "true",
            },
            (False, True),
        ),
    ],
)
def test_native_serve_projects_toml_and_env(tmp_path, monkeypatch, transport, env, expected):
    config = _config(tmp_path, "agent_apps_enabled = true\nagent_elicitation_enabled = false")
    monkeypatch.delenv("SERVERFS_AGENT_APPS_ENABLED", raising=False)
    monkeypatch.delenv("SERVERFS_AGENT_ELICITATION_ENABLED", raising=False)
    monkeypatch.setenv("SERVERFS_HTTP_API_KEY", "fixture-key")
    monkeypatch.delenv("SERVERFS_OAUTH_ENABLED", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    seen = []

    def create(settings, registry, client, ingress, *, managed_shared=False):
        assert not managed_shared
        seen.append((settings, registry, client))
        return SimpleNamespace(run=lambda *_args: None)

    monkeypatch.setattr(main, "create_server", create)
    monkeypatch.setattr(main, "run_streamable_http", lambda *_args, **_kwargs: None)
    args = cli.build_parser().parse_args(
        ["serve", "--config", str(config), "--transport", transport]
    )
    assert cli.cmd_serve(args) == 0
    assert len(seen) == 1
    settings, registry, client = seen[0]
    assert (settings.agent_apps_enabled, settings.agent_elicitation_enabled) == expected
    assert not settings.agent_bridge_enabled
    assert client is None
    assert registry.all_workdirs()[0].read_only
