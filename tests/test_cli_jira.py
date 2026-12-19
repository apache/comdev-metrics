"""Publish configured Jira counts alongside VCS activity, without live services."""

import json
import sys

import httpx

from asfmetrics import cli


def test_cli_publishes_jira_activity_only_for_configured_projects(tmp_path, monkeypatch):
    config = {"output": {"json_dir": str(tmp_path)}, "projects": ["cassandra", "other"],
              "project_overrides": {"cassandra": {"jira_key": "CASSANDRA"}}}
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    monkeypatch.setattr(cli, "collect_projects_apache_org", lambda c: {"roster_changes": {}, "active_projects": []})
    monkeypatch.setattr(cli, "collect_git_activity", lambda *a, **kw: {"vcs": "github", "totals": {}})
    monkeypatch.setattr(sys, "argv", ["asfmetrics", "--skip-mailing-lists"])
    (tmp_path / cli.PROJECT_MAP_FILE).write_text("{}")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(
        200, json={"total": 0, "issues": []}, request=httpx.Request("GET", url)))

    cli.main()

    published = json.loads((tmp_path / "cassandra_git.json").read_text())
    assert published["jira"]["key"] == "CASSANDRA"
    assert set(published["jira"]["opened"].values()) == {0}
    assert "jira" not in json.loads((tmp_path / "other_git.json").read_text())
