"""tests/test_monitoring_events.py — JSONL storage, rotation and redaction."""

import json

from app.monitoring import events


def test_append_and_tail(tmp_path):
    path = tmp_path / "events.jsonl"
    events.append_jsonl(path, {"a": 1})
    events.append_jsonl(path, {"a": 2})
    assert events.tail_jsonl(path, 1) == [{"a": 2}]
    assert events.read_jsonl(path) == [{"a": 1}, {"a": 2}]
    assert path.read_text().endswith("\n")


def test_tail_skips_broken_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"a": 1}\nnot json\n{"a": 2}\n')
    assert events.tail_jsonl(path, 2) == [{"a": 1}, {"a": 2}]


def test_rotation_keeps_backups(tmp_path):
    path = tmp_path / "events.jsonl"
    events.append_jsonl(path, {"x": "a" * 80}, max_bytes=100, backups=2)
    events.append_jsonl(path, {"x": "b" * 80}, max_bytes=100, backups=2)
    assert (tmp_path / "events.jsonl.1").exists()
    assert events.read_jsonl(path)[-1]["x"].startswith("b")


def test_redaction_of_bot_token():
    token = "123456789:" + "A" * 35
    out = events.redact_text(f"request /bot{token}/getMe failed")
    assert token not in out
    assert "123456789" not in out


def test_redaction_of_init_data():
    out = events.redact_text("Authorization: tma query_id=AAH&hash=deadbeef")
    assert "query_id=AAH" not in out
    assert "tma <redacted" in out


def test_redaction_of_cookie_line():
    line = ".youtube.com\tTRUE\t/\tTRUE\t1767225600\tSID\tsupersecretvalue"
    out = events.redact_text(line)
    assert "supersecretvalue" not in out


def test_redaction_of_session_values():
    out = events.redact_text("SID=secretvalue; HSID=anothersecret")
    assert "secretvalue" not in out
    assert "anothersecret" not in out


def test_redaction_of_telegram_user_ids():
    out = events.redact_text("cookies: user=123456789 target=primary result=replaced")
    assert "123456789" not in out
    assert "<redacted-user>" in out


def test_record_writes_ts_kind_and_redacts(tmp_path):
    path = tmp_path / "perf.jsonl"
    token = "123456789:" + "B" * 35
    events.record("perf", path=path, video_id="abc", note=f"failed {token}")
    raw = path.read_text()
    data = json.loads(raw.strip())
    assert data["kind"] == "perf"
    assert data["video_id"] == "abc"
    assert "ts" in data
    assert token not in raw


def test_read_missing_file_is_empty(tmp_path):
    assert events.read_jsonl(tmp_path / "absent.jsonl") == []


def test_read_jsonl_tail_bounds_the_read(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"a": 1}\n{"b": 2}\n{"c": 3}\n')
    records = events.read_jsonl_tail(path, max_bytes=20)
    assert records[-1] == {"c": 3}
    assert all(isinstance(record, dict) for record in records)


def test_read_jsonl_tail_missing_file(tmp_path):
    assert events.read_jsonl_tail(tmp_path / "absent.jsonl") == []
