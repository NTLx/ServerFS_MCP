"""Opt-in MCP Apps resource for the existing Agent task list tool."""

from pathlib import Path

from mcp.server.apps import Apps, ResourceCsp

TASK_MONITOR_URI = "ui://serverfs/agent-tasks.html"


def task_monitor_extension() -> Apps:
    apps = Apps()
    html = Path(__file__).with_name("agent_tasks_app.html").read_text(encoding="utf-8")
    apps.add_html_resource(
        TASK_MONITOR_URI,
        html,
        title="ServerFS Agent tasks",
        csp=ResourceCsp(
            connect_domains=[], resource_domains=[], frame_domains=[], base_uri_domains=[]
        ),
    )
    return apps
