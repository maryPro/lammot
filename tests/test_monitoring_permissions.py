"""tests/test_monitoring_permissions.py — owner-only access to /status (no network)."""

from app.monitoring import permissions


def test_allowed_ids_merge_both_variables():
    env = {"OWNER_TG_IDS": "1, 2,oops,3", "OWNER_TG_ID": "4"}
    assert permissions.allowed_ids(env) == frozenset({1, 2, 3, 4})


def test_empty_env_allows_nobody():
    assert permissions.allowed_ids({}) == frozenset()
    assert permissions.is_allowed(1, {}) is False


def test_legacy_single_id_still_works():
    assert permissions.is_allowed(7, {"OWNER_TG_ID": "7"})


def test_stranger_is_rejected():
    env = {"OWNER_TG_IDS": "10"}
    assert permissions.is_allowed(10, env) is True
    assert permissions.is_allowed(11, env) is False
    assert permissions.is_allowed(None, env) is False


def test_negative_and_non_numeric_values_are_ignored():
    env = {"OWNER_TG_IDS": "-1,abc,,12"}
    assert permissions.allowed_ids(env) == frozenset({-1, 12})
    assert permissions.is_allowed(12, env) is True


def test_main_owner_helper_uses_owner_ids_list(monkeypatch):
    monkeypatch.delenv("OWNER_TG_ID", raising=False)
    monkeypatch.setenv("OWNER_TG_IDS", "9,8")

    from app.main import _owner_tg_id

    assert _owner_tg_id() == 8
