"""The X collector's contract, held against the shipped config: once a day, a day's lookback,
a hard monthly budget, and every search gated on engagement. Change these on purpose or not at
all."""

from datetime import time, timedelta

from ainews.cli import build_parser, cmd_x_collect, cmd_x_queries


def test_schedule_is_once_daily_new_york(shipped_config):
    sched = shipped_config.x.schedule
    assert sched.times == [time(7)]
    assert sched.timezone == "America/New_York"


def test_lookback_and_budget(shipped_config):
    assert shipped_config.x.lookback == timedelta(hours=25)
    assert shipped_config.x.monthly_post_budget == 1500


def test_every_query_has_an_engagement_floor(shipped_config, capsys):
    assert cmd_x_queries(None, shipped_config, None) == 0
    lines = capsys.readouterr().out.splitlines()
    queries = [line.strip() for line in lines if line.startswith("  ")]
    assert queries and len(queries) == sum(1 for line in lines if line.startswith("["))
    for q in queries:
        assert "min_likes:" in q or "min_reposts:" in q, q


def test_x_collect_is_still_a_command():
    args = build_parser().parse_args(["x", "collect"])
    assert args.fn is cmd_x_collect
