"""One failing project must not stop the mailing list phase.

No network: every project is served from a cache file.
"""

import json
import sys
from datetime import UTC, datetime

from asfmetrics import cli
from asfmetrics.collectors import cache as CACHE


def test_bad_project_is_reported_and_the_others_are_collected(tmp_path, monkeypatch, capsys):
    config = {"output": {"json_dir": str(tmp_path)}, "projects": ["alpha", "broken", "omega"]}
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    monkeypatch.setattr(cli, "collect_projects_apache_org",
                        lambda c: {"roster_changes": {}, "active_projects": []})
    monkeypatch.setattr(sys, "argv", ["asfmetrics", "--skip-git"])

    month = CACHE.current_month_str()
    cache_dir = CACHE.collector_cache_dir(config, "mailing_lists")
    for project in ("alpha", "omega"):
        CACHE.save_cache(project, {
            "_schema": 2,
            "_fetched_at": datetime.now(UTC).strftime("%Y-%m-%d"),
            "lists": {"dev": {"list_name": "dev", "active_months": {month: 3}}},
        }, config, "mailing_lists")
    (cache_dir / "broken.json").write_text("[1]")  # valid JSON, wrong shape
    previous = {"project": "broken", "active_lists": [
        {"list_name": "dev", "messages": 7, "active_months": {month: 7}},
    ]}
    (tmp_path / "broken.json").write_text(json.dumps(previous))

    cli.main()

    out = capsys.readouterr().out
    assert "broken: AttributeError:" in out
    assert "2 projects collected, 0 skipped (no activity), 1 failed" in out
    assert (tmp_path / "alpha.json").exists() and (tmp_path / "omega.json").exists()
    assert json.loads((tmp_path / "broken.json").read_text()) == previous
    summary = json.loads(CACHE.get_cache_dir(config).joinpath(cli.MAILING_SUMMARY_FILE).read_text())
    assert {row["project"] for row in summary} == {"alpha", "broken", "omega"}
