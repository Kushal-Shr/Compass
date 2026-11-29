from datetime import date
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from compass.config import load_profile

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "profile.example.yaml"


def write(tmp_path, **changes) -> Path:
    data = yaml.safe_load(EXAMPLE.read_text()) | changes
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump({k: v for k, v in data.items() if v is not None}))
    return path


def test_example_profile_loads():
    profile = load_profile(EXAMPLE)
    assert profile.season == "Summer 2027"
    assert profile.season_until == date(2027, 4, 30)
    assert profile.roles and profile.locations and profile.skills and profile.experience


@pytest.mark.parametrize("changes", [
    {"roles": []},
    {"skills": [""]},
    {"graduation": "May 2029"},
    {"graduation": "2029-13"},
    {"season_until": "next spring"},
    {"work_authorization": None},  # left out
    {"phone": "555-0100"},         # unknown key
])
def test_bad_profile_is_rejected(tmp_path, changes):
    with pytest.raises(ValidationError):
        load_profile(write(tmp_path, **changes))


def test_missing_profile_names_the_file(tmp_path):
    with pytest.raises(FileNotFoundError, match="profile.yaml"):
        load_profile(tmp_path / "profile.yaml")


def test_real_profile_is_git_ignored():
    ignored = (REPO / ".gitignore").read_text().splitlines()
    assert "profile.yaml" in ignored
    assert "profile.example.yaml" not in ignored
