"""tests/test_monitoring_alerts.py — alert rules, dedup, cooldown and recovery."""

import json
from datetime import datetime, timedelta, timezone

from app.monitoring import alerts
from app.monitoring.types import CheckResult, Report, Section, Status

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _report(checks):
    sections = {}
    for check in checks:
        section_key = check.key.split(".")[0]
        sections.setdefault(section_key, Section(section_key, section_key, []))
        sections[section_key].checks.append(check)
    return Report(generated_at=NOW, sections=list(sections.values()))


def _check(key, status, value=None):
    return CheckResult(key, status, value, source="test", measured_at=NOW)


def _evaluate(report, state_path, *, now=NOW, cooldown=3600, exclude=frozenset()):
    return alerts.evaluate(
        report, state_path=state_path, now=now, cooldown=cooldown, exclude=exclude
    )


def test_first_failure_sends_one_alert(tmp_path):
    report = _report([_check("host.disk", Status.WARNING, "85%")])

    emitted = _evaluate(report, tmp_path / "alerts.json")

    assert [alert.key for alert in emitted] == ["disk.warn"]
    assert emitted[0].kind == "alert"


def test_repeated_failure_within_cooldown_is_silent(tmp_path):
    path = tmp_path / "alerts.json"
    report = _report([_check("host.disk", Status.WARNING, "85%")])

    first = _evaluate(report, path)
    second = _evaluate(report, path, now=NOW + timedelta(minutes=5))

    assert len(first) == 1
    assert second == []


def test_reminder_after_cooldown(tmp_path):
    path = tmp_path / "alerts.json"
    report = _report([_check("host.disk", Status.WARNING, "85%")])

    _evaluate(report, path, cooldown=600)
    emitted = _evaluate(report, path, now=NOW + timedelta(seconds=601), cooldown=600)

    assert [alert.kind for alert in emitted] == ["reminder"]


def test_recovery_is_sent_once(tmp_path):
    path = tmp_path / "alerts.json"
    failing = _report([_check("host.disk", Status.WARNING, "85%")])
    healthy = _report([_check("host.disk", Status.PASS, "7%")])

    _evaluate(failing, path)
    recovery = _evaluate(healthy, path, now=NOW + timedelta(minutes=5))
    again = _evaluate(healthy, path, now=NOW + timedelta(minutes=10))

    assert [alert.kind for alert in recovery] == ["recovery"]
    assert again == []


def test_unknown_does_not_recover(tmp_path):
    path = tmp_path / "alerts.json"
    failing = _report([_check("host.disk", Status.WARNING, "85%")])
    unknown = _report([_check("host.disk", Status.UNKNOWN)])

    _evaluate(failing, path)
    emitted = _evaluate(unknown, path, now=NOW + timedelta(minutes=5))

    assert emitted == []


def test_missing_check_does_not_recover(tmp_path):
    path = tmp_path / "alerts.json"
    failing = _report([_check("host.disk", Status.WARNING, "85%")])

    _evaluate(failing, path)
    emitted = _evaluate(_report([]), path, now=NOW + timedelta(minutes=5))

    assert emitted == []


def test_disk_fail_and_warn_are_separate_rules(tmp_path):
    path = tmp_path / "alerts.json"
    warn = _report([_check("host.disk", Status.WARNING, "85%")])
    fail = _report([_check("host.disk", Status.FAIL, "95%")])

    _evaluate(warn, path)
    emitted = _evaluate(fail, path, now=NOW + timedelta(minutes=1))

    assert [alert.key for alert in emitted] == ["disk.fail"]


def test_resolver_keys_can_be_excluded(tmp_path):
    report = _report([_check("music.resolver", Status.FAIL, "status=bot_check")])

    emitted = _evaluate(
        report, tmp_path / "alerts.json", exclude=alerts.RESOLVER_KEYS
    )

    assert emitted == []


def test_resolver_bot_check_rule(tmp_path):
    report = _report([_check("music.resolver", Status.FAIL, "status=bot_check")])

    emitted = _evaluate(report, tmp_path / "alerts.json")

    assert [alert.key for alert in emitted] == ["resolver.bot_check"]


def test_container_restart_rule(tmp_path):
    report = _report([_check("bot.restarts", Status.WARNING, "2")])

    emitted = _evaluate(report, tmp_path / "alerts.json")

    assert [alert.key for alert in emitted] == ["container.restart"]


def test_failed_deploy_rule(tmp_path):
    report = _report([_check("updates.deploy", Status.WARNING, "failed")])

    emitted = _evaluate(report, tmp_path / "alerts.json")

    assert [alert.key for alert in emitted] == ["deploy.failed"]


def test_canary_fail_rule(tmp_path):
    report = _report([_check("playback.canary", Status.FAIL, "3 подряд")])

    emitted = _evaluate(report, tmp_path / "alerts.json")

    assert [alert.key for alert in emitted] == ["canary.fail"]


def test_db_size_rule(tmp_path):
    report = _report([_check("db.size", Status.WARNING, "250 МБ")])

    emitted = _evaluate(report, tmp_path / "alerts.json")

    assert [alert.key for alert in emitted] == ["db.size"]


def test_state_file_is_written(tmp_path):
    path = tmp_path / "alerts.json"
    report = _report([_check("host.disk", Status.WARNING, "85%")])

    _evaluate(report, path)

    data = json.loads(path.read_text())
    assert data["rules"]["disk.warn"]["active"] is True
    assert data["rules"]["disk.warn"]["count"] == 1


def test_corrupt_state_file_is_ignored(tmp_path):
    path = tmp_path / "alerts.json"
    path.write_text("{not json")
    report = _report([_check("host.disk", Status.WARNING, "85%")])

    emitted = _evaluate(report, path)

    assert [alert.key for alert in emitted] == ["disk.warn"]


def test_unwritable_state_path_does_not_raise(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    report = _report([_check("host.disk", Status.WARNING, "85%")])

    emitted = _evaluate(report, blocker / "alerts.json")

    assert [alert.key for alert in emitted] == ["disk.warn"]
