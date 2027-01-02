"""
app/monitoring/updates.py — what is built, what is deployed, what is on GitHub.

The image has no .git directory (.dockerignore drops it) and no GitHub token,
so build facts are baked in as Docker build args.  Three separate questions
stay separate in the report: the commit in the image, the last deploy result,
and the changes that are on GitHub but not deployed yet.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEFAULT_REPO = "maryPro/lammot"
_PR_RE = re.compile(r"\(#(\d+)\)")


@dataclass(frozen=True)
class BuildInfo:
    sha: Optional[str] = None
    commit_date: Optional[str] = None
    subject: Optional[str] = None
    build_time: Optional[str] = None
    branch: Optional[str] = None
    pr: Optional[int] = None


def extract_pr(subject: Optional[str]) -> Optional[int]:
    if not subject:
        return None
    match = _PR_RE.search(subject)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    if not value or value.lower() in ("unknown", "none"):
        return None
    return value


def build_info(environ: Optional[Mapping[str, str]] = None) -> BuildInfo:
    env = os.environ if environ is None else environ
    subject = _clean(env.get("GIT_SUBJECT"))
    return BuildInfo(
        sha=_clean(env.get("GIT_SHA")),
        commit_date=_clean(env.get("GIT_COMMIT_DATE")),
        subject=subject,
        build_time=_clean(env.get("BUILD_TIME")),
        branch=_clean(env.get("GIT_BRANCH")),
        pr=extract_pr(subject),
    )


def repo(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return _clean(env.get("GITHUB_REPO")) or DEFAULT_REPO


def commit_url(sha: Optional[str], repository: Optional[str] = None) -> Optional[str]:
    sha = _clean(sha)
    if not sha:
        return None
    return f"https://github.com/{repository or DEFAULT_REPO}/commit/{sha}"


def pr_url(pr: Optional[int], repository: Optional[str] = None) -> Optional[str]:
    if not pr:
        return None
    return f"https://github.com/{repository or DEFAULT_REPO}/pull/{pr}"


def deploy_path(data_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "deploy.json"
    return Path(os.getenv("MONITOR_DATA_DIR", "/data")) / "deploy.json"


def deploy_info(path: Optional[os.PathLike[str] | str] = None) -> Optional[Dict[str, Any]]:
    target = Path(path) if path is not None else deploy_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if "status" not in data and "sha" not in data:
        return None
    return data
