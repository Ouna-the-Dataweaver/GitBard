import json

import pytest

from src.review.read_tools import ReviewFiles
from tests.test_review import git
from tests.test_review import repository as repository  # noqa: PLC0414 - shared fixture


@pytest.fixture
def files(repository, tmp_path):
    repo, base, _ = repository
    run = tmp_path / "run"
    (run / "evidence").mkdir(parents=True)
    (run / "context.json").write_text(json.dumps({"refs": {"base": base}}))
    (run / "evidence/source-000.json").write_text(
        json.dumps({"data": {"description": "Expected behavior\nSecond line"}})
    )
    return ReviewFiles(repo, run)


def test_scoped_reads_include_base_and_json_field_pagination(files):
    assert "return a / 0" in files.call("read", {"path": "calc.py"})["text"]
    assert (
        "return a / b"
        in files.call("read", {"area": "base", "path": "calc.py"})["text"]
    )
    first = files.call(
        "read",
        {
            "area": "evidence",
            "path": "evidence/source-000.json",
            "field": "data.description",
            "limit": 1,
        },
    )
    assert first["next_start"] == 2
    assert first["text"] == "1: Expected behavior"
    assert (
        files.call("search", {"text": "return a / 0", "pattern": "*.py"})["matches"][0][
            "path"
        ]
        == "calc.py"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../context.json",
        ".git/config",
        "https://gitlab.example/issue/1",
        "untracked.py",
    ],
)
def test_reads_cannot_escape_to_host_network_or_untracked_files(files, path):
    (files.workspace / "untracked.py").write_text("untracked secret")
    with pytest.raises(ValueError):
        files.call("read", {"path": path})


def test_tracked_symlinks_cannot_expose_outside_or_untracked_content(files, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("SENSITIVE")
    (files.workspace / "outside").symlink_to(secret)
    (files.workspace / "untracked").write_text("SENSITIVE")
    (files.workspace / "inside").symlink_to("untracked")
    git(files.workspace, "add", "outside", "inside")
    restricted = ReviewFiles(files.workspace, files.run_dir)
    for path in ("outside", "inside"):
        with pytest.raises(ValueError):
            restricted.call("read", {"path": path})
    with pytest.raises(ValueError):
        restricted.call("shell", {"command": "curl https://example.com"})
    with pytest.raises(ValueError):
        restricted.call("read", {"area": "evidence", "path": "context.json"})
