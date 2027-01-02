"""tests/test_monitoring_updates.py — build info, deploy result and links."""

from app.monitoring import updates


def test_build_info_from_env():
    info = updates.build_info(
        {
            "GIT_SHA": "b9e7e51",
            "GIT_COMMIT_DATE": "2027-01-01",
            "GIT_SUBJECT": "fix: stream audio (#63)",
            "BUILD_TIME": "2027-01-01T14:00:00Z",
        }
    )
    assert info.sha == "b9e7e51"
    assert info.pr == 63
    assert info.subject.startswith("fix:")
    assert updates.commit_url(info.sha, "maryPro/lammot").endswith("/commit/b9e7e51")
    assert updates.pr_url(63, "maryPro/lammot").endswith("/pull/63")


def test_unknown_build_info():
    info = updates.build_info({})
    assert info.sha is None
    assert info.branch is None
    assert info.pr is None
    assert updates.commit_url(None) is None


def test_extract_pr_variants():
    assert updates.extract_pr("docs: add TESTING.md (#65)") == 65
    assert updates.extract_pr("no pr here") is None
    assert updates.extract_pr("") is None


def test_deploy_info(tmp_path):
    path = tmp_path / "deploy.json"
    path.write_text('{"status": "ok", "sha": "abc1234", "ts": "2027-01-02T10:00:00Z"}')
    info = updates.deploy_info(path)
    assert info["status"] == "ok"
    assert info["sha"] == "abc1234"

    path.write_text("not json")
    assert updates.deploy_info(path) is None
    assert updates.deploy_info(tmp_path / "missing.json") is None
