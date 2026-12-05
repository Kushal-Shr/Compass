"""Resume reader (step 4.4): find the main file and list sections in the `resume/` folder."""

import shutil
import subprocess
from pathlib import Path

import pytest

from compass import cli
from compass.connectors import resume
from compass.connectors.resume import ResumeError

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "resume"


# --- sections ------------------------------------------------------------------------------------

def test_sections_found_in_reading_order_through_inputs(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "r")
    (tmp_path / "outside.tex").write_text("\\section{Escaped}\n")
    found = resume.sections(tmp_path / "r")
    assert found == ["Education", "Experience", "Projects", "Technical Skills",
                     "Awards & Honors", "Looping"]  # no comments, no escape, no loop


def test_find_sections_handles_styles():
    tex = r"\section{\textbf{A}} \section*{B \& C} \subsection{Not me} \section{} \\section{D}"
    assert resume.find_sections(tex) == ["A", "B & C", "D"]


def test_main_file_is_the_one_with_documentclass(tmp_path):
    (tmp_path / "sections").mkdir()
    (tmp_path / "sections" / "a.tex").write_text("\\section{A}")
    (tmp_path / "z.tex").write_text("% \\documentclass{article}\n")  # a comment doesn't count
    (tmp_path / "resume.tex").write_text("\\documentclass{article}")
    assert resume.main_file(tmp_path) == Path("resume.tex")
    (tmp_path / "main.tex").write_text("\\documentclass{article}")
    assert resume.main_file(tmp_path) == Path("main.tex")
    (tmp_path / "main.tex").unlink(), (tmp_path / "resume.tex").unlink()
    with pytest.raises(ResumeError, match="documentclass"):
        resume.main_file(tmp_path)


def test_file_list_skips_git_and_tailored(tmp_path):
    for name in ("main.tex", ".git/config", "tailored/x.tex", "img/p.png"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    assert resume.resume_files(tmp_path) == [Path("img/p.png"), Path("main.tex")]


# --- command -------------------------------------------------------------------------------------

def test_resume_check_demo(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["resume-check", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Main file: main.tex" in out
    assert "Sections (4): Education, Experience, Projects, Technical Skills" in out


def test_resume_check_reads_the_folder_and_prints_names_never_text(tmp_path, monkeypatch, capsys):
    shutil.copytree(FIXTURE, tmp_path / "resume")
    (tmp_path / "outside.tex").write_text("\\section{Escaped}\n")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["resume-check"]) == 0
    out = capsys.readouterr().out
    assert "Main file: main.tex" in out and "Sections (6): Education, Experience" in out
    assert "Sample Student" not in out and "Example Co." not in out


def test_resume_check_with_no_folder_says_where_to_put_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["resume-check"]) == 1
    assert "resume/ folder" in capsys.readouterr().err


def test_resume_check_explains_a_folder_without_a_main_file(tmp_path, monkeypatch, capsys):
    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "part.tex").write_text("\\section{Alone}")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["resume-check"]) == 1
    assert "documentclass" in capsys.readouterr().err


def test_fixtures_arent_git_ignored_but_the_real_resume_is():
    """An unanchored `resume/` rule once kept tests/fixtures/resume/ out of git, so CI failed."""
    def ignored(path):
        return subprocess.run(["git", "check-ignore", "--quiet", "--no-index", path],
                              cwd=REPO).returncode == 0

    fixtures = [str(p.relative_to(REPO)) for p in (REPO / "tests" / "fixtures").rglob("*")
                if p.is_file() and p.name != ".DS_Store"]
    assert fixtures and [p for p in fixtures if ignored(p)] == []
    assert ignored("resume/main.tex") and ignored("resume/tailored/x.tex")
