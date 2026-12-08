r"""Tailored resume (step 4.5): reading the LaTeX, the truthfulness check, writing a copy, and
`compass tailor`. A fake LLM answers; the resume is the made-up one in `demo.py`."""

import json
from pathlib import Path

import pytest

from compass import cli
from compass.agents.llm import LLMError
from compass.agents.tailor import SYSTEM, Edits, TailorError, tailor
from compass.connectors.job_description import DescriptionError
from compass.demo import DEMO_DESCRIPTION, DEMO_JOB, DEMO_RESUME, DEMO_TAILORING, DEMO_TODAY
from compass.engine.resume_tex import check_rewording, escape, parse, plain, render
from compass.models import Job
from compass.orchestrator import save_tailored, tailored_slug
from compass.store import Store

REPO = Path(__file__).resolve().parent.parent
PREAMBLE = DEMO_RESUME[:DEMO_RESUME.index("\\section{Education}")]  # includes the contact line


class FakeLLM:
    def __init__(self, **edits):
        self.edits = {"rewordings": [], "orders": [], "projects": [], "skills": []} | edits
        self.calls = []

    def call(self, agent, system, prompt, schema=None, **kw):
        self.calls.append((agent, system, prompt))
        return schema.model_validate(self.edits)


def run(**edits):
    return tailor(DEMO_JOB, DEMO_DESCRIPTION, DEMO_RESUME, None, FakeLLM(**edits))


def reword(bullet, text):
    return run(rewordings=[{"id": bullet, "text": text}])


# --- reading -------------------------------------------------------------------------------------

def test_parse_finds_entries_bullets_projects_and_skills():
    resume = parse(DEMO_RESUME)
    assert [e.heading.split(" | ")[0] for e in resume.entries] == [
        "Software Engineering Intern", "Study Planner", "Recipe Box"]
    assert [e.is_project for e in resume.entries] == [False, True, True]
    assert list(resume.bullets) == ["b1", "b2", "b3", "b4"]
    assert resume.bullets["b1"][1].text == ("Wrote unit tests for the billing service, raising "
                                            "coverage by 30%.")
    [line] = resume.skills
    assert (line.label, line.names) == ("Languages", ["JavaScript", "Python", "SQL"])


def test_commented_out_entries_are_ignored():
    tex = DEMO_RESUME.replace("  \\resumeProjectHeading{\\textbf{Recipe",
                              "  % \\resumeItem{Old thing}\n  \\resumeProjectHeading{\\textbf{Recipe")
    assert len(parse(tex).bullets) == 4


def test_no_edits_leaves_the_file_identical():
    assert render(parse(DEMO_RESUME)) == DEMO_RESUME


def test_plain_and_escape():
    assert plain(r"\textbf{A \& B} $|$ \href{https://x.example/a_b}{\underline{Link}} 5\%") == \
        "A & B | Link 5%"
    hostile = r"\input{/etc/passwd} 100% & $x_1 #{}^~"
    out = escape(hostile)
    assert "\\input" not in out and plain(escape("A & B 5% #1 a_b")) == "A & B 5% #1 a_b"
    assert out.startswith(r"\textbackslash{}input\{")


# --- the truthfulness check ----------------------------------------------------------------------

OLD = "Built a Python data pipeline that loads 12 tables into PostgreSQL."


@pytest.mark.parametrize("new", [
    "Built a data pipeline in Python that loads 12 tables into PostgreSQL.",
    "Built a Python pipeline loading 12 tables into PostgreSQL.",
])
def test_reordering_and_trimming_pass(new):
    assert check_rewording(OLD, new) is None


@pytest.mark.parametrize("new, why", [
    (OLD.replace("pipeline", "pipeline on Kubernetes"), '"Kubernetes"'),
    (OLD.replace("12", "50"), "number"),
    (OLD.replace(" 12", ""), "number"),
    (OLD.replace("12", "twelve"), "number"),
    (OLD.replace("Built a", "Led a team that built a"), '"Led"'),
    (OLD.replace("data pipeline", "scalable data pipeline"), '"scalable"'),
    (OLD.replace(" into PostgreSQL", ""), '"PostgreSQL"'),
    (OLD.replace("Python ", ""), '"Python"'),
    ("A Python data pipeline that loads 12 tables into PostgreSQL.", '"Built"'),
    ("", "empty"),
    (OLD + " Built a Python data pipeline that loads into PostgreSQL tables.", "longer"),
])
def test_anything_new_or_missing_is_refused(new, why):
    assert why in check_rewording(OLD, new)


def test_numbers_cannot_swap_places():
    old = "Cut load time 30% and raised engagement 40%."
    assert "number" in check_rewording(old, "Cut load time 40% and raised engagement 30%.")


def test_words_from_the_entry_heading_are_allowed_but_not_from_elsewhere():
    old = "Created a web app for saving recipes."
    new = "Created a React web app for saving recipes."
    assert check_rewording(old, new, "Recipe Box | React, Firebase") is None
    assert '"React"' in check_rewording(old, new, "Study Planner | Python")


# --- the agent -----------------------------------------------------------------------------------

def test_adding_a_technology_that_isnt_in_the_resume_is_reverted():
    result = reword("b2", OLD.replace("pipeline", "pipeline on Kubernetes"))
    assert result.tex == DEMO_RESUME and not result.changes
    assert "Kubernetes" in result.reverted[0]


def test_changing_30_percent_to_50_is_reverted():
    result = reword("b1", "Wrote unit tests for the billing service, raising coverage by 50%.")
    assert result.tex == DEMO_RESUME and "number" in result.reverted[0]


def test_the_preamble_and_contact_line_are_unchanged_byte_for_byte():
    result = tailor(DEMO_JOB, DEMO_DESCRIPTION, DEMO_RESUME, None, FakeLLM(**DEMO_TAILORING))
    assert result.tex != DEMO_RESUME and result.tex.startswith(PREAMBLE)
    for header in ("\\section{Education}", "\\section{Experience}", "\\section{Projects}",
                   "\\section*{Technical \\textbf{Skills}}"):
        assert result.tex.count(header) == 1


def test_accepted_edits_are_applied():
    result = tailor(DEMO_JOB, DEMO_DESCRIPTION, DEMO_RESUME, None, FakeLLM(**DEMO_TAILORING))
    resume = parse(result.tex)
    assert [b.text[:11] for b in resume.entries[0].bullets] == ["Built a dat", "Wrote unit "]
    assert [e.heading.split(" | ")[0] for e in resume.entries[1:]] == ["Study Planner"]
    assert resume.skills[0].names == ["Python", "SQL", "JavaScript"]
    assert "Kubernetes" not in result.tex and len(result.reverted) == 1


def test_projects_can_swap_places():
    result = run(projects=["e3", "e2"])
    assert result.tex.index("Recipe Box") < result.tex.index("Study Planner")
    assert [b.text for e in parse(result.tex).entries for b in e.bullets][-1].startswith("Developed")


def test_latex_in_a_rewording_cannot_run():
    # Backslash commands made only of the bullet's own words still end up as text.
    result = reword("b4", r"Created a web app for saving and sharing \recipes.")
    assert r"\textbackslash{}recipes" in result.tex and r" \recipes" not in result.tex


def test_a_bullet_with_formatting_is_not_reworded():
    tex = DEMO_RESUME.replace("Created a web app", r"Created a \textbf{web} app")
    result = tailor(DEMO_JOB, "x", tex, None,
                    FakeLLM(rewordings=[{"id": "b4", "text": "Created an app."}]))
    assert result.tex == tex and "formatting" in result.reverted[0]


@pytest.mark.parametrize("edits", [
    {"orders": [{"id": "e1", "bullets": ["b1"]}]},               # drops a bullet
    {"orders": [{"id": "e1", "bullets": ["b1", "b3"]}]},         # moves one between entries
    {"orders": [{"id": "e9", "bullets": []}]},
    {"projects": ["e1"]},                                        # not a project
    {"skills": [{"id": "s1", "items": ["Python", "SQL", "Go"]}]},
    {"skills": [{"id": "s1", "items": ["Python", "SQL"]}]},
    {"rewordings": [{"id": "b99", "text": "x"}]},
])
def test_bad_structure_is_refused(edits):
    result = run(**edits)
    assert result.tex == DEMO_RESUME and len(result.reverted) == 1


def test_the_prompt_has_the_job_and_resume_but_no_contact_line_or_preamble():
    llm = FakeLLM()
    tailor(DEMO_JOB, DEMO_DESCRIPTION, DEMO_RESUME, None, llm)
    [(agent, system, prompt)] = llm.calls
    assert (agent, system) == ("tailor", SYSTEM)
    data = json.loads(prompt)
    assert data["job"]["description"] == DEMO_DESCRIPTION
    for hidden in ("Sample Student", "sample@example.edu", "documentclass", "newcommand",
                   "Example State University", "https://"):
        assert hidden not in prompt


@pytest.mark.parametrize("description, tex", [
    ("  ", DEMO_RESUME),
    ("A job.", "\\documentclass{article}\\begin{document}\\section{X}\\end{document}"),
])
def test_unusable_input_never_calls_claude(description, tex):
    llm = FakeLLM()
    with pytest.raises(TailorError):
        tailor(DEMO_JOB, description, tex, None, llm)
    assert not llm.calls


def test_the_schema_is_accepted_by_the_api_helper():
    import anthropic
    assert anthropic.transform_schema(Edits)["type"] == "object"


# --- files and command ---------------------------------------------------------------------------

def test_file_names_are_safe_and_copies_are_never_overwritten(tmp_path):
    job = Job(id="job:github:x", source="github", company="../../Evil Co!", title="A/B Intern" * 20,
              url="https://example.com")
    assert "/" not in tailored_slug(job) and ".." not in tailored_slug(job)
    first, second = save_tailored(tmp_path, job, "one"), save_tailored(tmp_path, job, "two")
    assert first.parent == tmp_path / "tailored" and first.name == "resume_evilco.tex" and second.name == "resume_evilco_2.tex"
    assert (first.read_text(), second.read_text()) == ("one", "two")


def test_demo_command_writes_nothing(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(cli, "save_tailored", lambda *a: pytest.fail("wrote"))
    assert cli.main(["tailor", "--demo"]) == 0
    out = capsys.readouterr().out
    assert 'b1 adds "Kubernetes"' in out and "+\\textbf{Languages}{: Python" in out
    assert "Nothing written (demo)" in out


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A Compass folder with the demo resume, one saved job and a description file."""
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "main.tex").write_text(DEMO_RESUME)
    (tmp_path / "job.txt").write_text(DEMO_DESCRIPTION)
    monkeypatch.chdir(tmp_path)
    with Store("compass.db") as store:
        store.upsert_job(DEMO_JOB, DEMO_TODAY)
    monkeypatch.setattr(cli, "LLM", lambda *a: FakeLLM(**DEMO_TAILORING))
    monkeypatch.setattr(cli, "fetch_description", lambda url: pytest.fail("fetched " + url))
    return tmp_path


@pytest.mark.parametrize("which", [DEMO_JOB.id, DEMO_JOB.url])
def test_tailor_writes_a_copy_and_leaves_the_main_resume(folder, capsys, which):
    main = (folder / "resume" / "main.tex").read_bytes()
    assert cli.main(["tailor", which, "--description", "job.txt"]) == 0
    copy = folder / "resume" / "tailored" / "resume_samplesystems.tex"
    assert copy.read_text().startswith(PREAMBLE) and copy.read_text() != DEMO_RESUME
    assert (folder / "resume" / "main.tex").read_bytes() == main
    assert "Wrote resume/tailored/" in capsys.readouterr().out


def test_the_copy_is_named_from_the_profile(folder):
    (folder / "profile.yaml").write_text(
        (REPO / "profile.example.yaml").read_text() + "\nresume_name: first_last_resume\n")
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt"]) == 0
    assert (folder / "resume" / "tailored" / "first_last_resume_samplesystems.tex").exists()


@pytest.mark.parametrize("bad", ["a b", "../x", "a/b", ""])
def test_a_bad_resume_name_is_refused(bad):
    from compass.config import Profile
    import yaml
    data = yaml.safe_load((REPO / "profile.example.yaml").read_text()) | {"resume_name": bad}
    with pytest.raises(ValueError):
        Profile.model_validate(data)


def test_dry_run_writes_nothing(folder, capsys):
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt", "--dry-run"]) == 0
    assert not (folder / "resume" / "tailored").exists()
    assert "## Diff" in capsys.readouterr().out


@pytest.mark.parametrize("args, said", [
    ([], "Usage"),
    ([DEMO_JOB.id, "--description", "missing.txt"], "Couldn't read"),
    (["job:github:none", "--description", "job.txt"], "No saved listing"),
])
def test_tailor_explains_bad_input(folder, capsys, args, said):
    assert cli.main(["tailor", *args]) == 1
    assert said in capsys.readouterr().err


def test_without_a_file_the_job_page_is_read_and_kept(folder, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(cli, "fetch_description",
                        lambda url: seen.append(url) or DEMO_DESCRIPTION)
    assert cli.main(["tailor", DEMO_JOB.id]) == 0
    assert seen == [DEMO_JOB.url]
    kept = folder / "resume" / "tailored" / "sample-systems-data-engineering-intern.job.txt"
    assert kept.read_text().strip() == DEMO_DESCRIPTION.strip()
    assert (folder / "resume" / "tailored" / "resume_samplesystems.tex").exists()
    assert "saved as resume/tailored/" in capsys.readouterr().err


def test_a_file_means_the_page_is_not_read(folder):
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt", "--dry-run"]) == 0


def test_a_page_that_cant_be_read_says_what_to_do(folder, monkeypatch, capsys):
    def fail(url):
        raise DescriptionError("Couldn't read it. Paste the description into a file.")

    monkeypatch.setattr(cli, "fetch_description", fail)
    assert cli.main(["tailor", DEMO_JOB.id]) == 1
    assert "Paste the description" in capsys.readouterr().err
    assert not (folder / "resume" / "tailored").exists()


def test_a_failed_call_writes_nothing(folder, monkeypatch, capsys):
    class Down:
        def call(self, *a, **k):
            raise LLMError("Couldn't reach the Claude API (network).")

    monkeypatch.setattr(cli, "LLM", lambda *a: Down())
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt"]) == 1
    assert "nothing written" in capsys.readouterr().err
    assert not (folder / "resume" / "tailored").exists()


# --- PDF (4.6) -----------------------------------------------------------------------------------

class Compiler:
    """Stands in for tectonic: writes a PDF and a log into --outdir, or fails."""

    def __init__(self, pages=1, fail=False):
        self.pages, self.fail, self.calls = pages, fail, []

    def __call__(self, cmd, **kwargs):
        import subprocess
        self.calls.append(cmd)
        out, tex = Path(cmd[cmd.index("--outdir") + 1]), Path(cmd[-1])
        if self.fail:
            return subprocess.CompletedProcess(cmd, 1, "", "note: Running TeX ...\n"
                                                "error: x.tex:7: Undefined control sequence\n"
                                                "! Undefined control sequence.\nl.7 \\bad\n")
        (out / f"{tex.stem}.pdf").write_bytes(b"%PDF-1.5 fake")
        (out / f"{tex.stem}.log").write_text(
            f"Output written on {tex.stem}.xdv ({self.pages} page{'s' * (self.pages != 1)}, 99 b)")
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def copy(tmp_path):
    (tmp_path / "resume" / "tailored").mkdir(parents=True)
    (tmp_path / "resume" / "main.tex").write_text("main")
    path = tmp_path / "resume" / "tailored" / "first_last_resume_acme.tex"
    path.write_text("tailored")
    return path


def test_the_compile_is_untrusted_and_only_adds_the_pdf(copy):
    from compass.outputs.resume_pdf import compile_pdf
    run = Compiler(pages=1)
    made = compile_pdf(copy, run, lambda name: "/bin/tectonic")
    assert "--untrusted" in run.calls[0] and run.calls[0][0] == "/bin/tectonic"
    assert made.pdf == copy.with_suffix(".pdf") and made.pdf.read_bytes().startswith(b"%PDF")
    assert made.pages == 1 and copy.read_text() == "tailored"
    assert sorted(p.name for p in copy.parent.iterdir()) == sorted([copy.name, made.pdf.name])
    assert (copy.parents[1] / "main.tex").read_text() == "main"


def test_a_failed_compile_keeps_the_tex_and_shows_the_error(copy):
    from compass.outputs.resume_pdf import PdfError, compile_pdf
    with pytest.raises(PdfError, match=r"x\.tex:7: Undefined control sequence"):
        compile_pdf(copy, Compiler(fail=True), lambda name: "/bin/tectonic")
    assert copy.read_text() == "tailored" and not copy.with_suffix(".pdf").exists()


def test_a_missing_tectonic_gives_the_install_command(copy):
    from compass.outputs.resume_pdf import PdfError, compile_pdf
    with pytest.raises(PdfError, match="brew install tectonic"):
        compile_pdf(copy, Compiler(), lambda name: None)


def test_the_tailor_pdf_flag_compiles_the_new_copy(folder, monkeypatch, capsys):
    run = Compiler(pages=2)
    monkeypatch.setattr(cli, "compile_pdf",
                        lambda tex: __import__("compass.outputs.resume_pdf", fromlist=["x"])
                        .compile_pdf(tex, run, lambda name: "/bin/tectonic"))
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt", "--pdf"]) == 0
    tailored = folder / "resume" / "tailored"
    assert (tailored / "resume_samplesystems.pdf").exists()
    captured = capsys.readouterr()
    assert "(2 pages)" in captured.out and "Warning: it is 2 pages" in captured.err


def test_a_failed_pdf_keeps_the_tex_and_exits_with_an_error(folder, monkeypatch, capsys):
    from compass.outputs.resume_pdf import compile_pdf
    monkeypatch.setattr(cli, "compile_pdf",
                        lambda tex: compile_pdf(tex, Compiler(fail=True), lambda name: "/x"))
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt", "--pdf"]) == 1
    assert (folder / "resume" / "tailored" / "resume_samplesystems.tex").exists()
    assert "Undefined control sequence" in capsys.readouterr().err


def test_pdf_flag_with_a_dry_run_makes_nothing(folder, monkeypatch, capsys):
    monkeypatch.setattr(cli, "compile_pdf", lambda tex: pytest.fail("compiled"))
    assert cli.main(["tailor", DEMO_JOB.id, "--description", "job.txt", "--dry-run", "--pdf"]) == 0
    assert "no PDF was made" in capsys.readouterr().out


def test_the_pdf_command_takes_only_files_in_the_tailored_folder(folder, monkeypatch, capsys):
    tailored = folder / "resume" / "tailored"
    tailored.mkdir()
    (tailored / "a.tex").write_text("x")
    made = []
    monkeypatch.setattr(cli, "compile_pdf", lambda tex: made.append(tex) or
                        __import__("compass.outputs.resume_pdf", fromlist=["x"]).PdfResult(
                            tex.with_suffix(".pdf"), 1))
    assert cli.main(["pdf", "resume/tailored/a.tex"]) == 0 and made == [(tailored / "a.tex").resolve()]
    for bad in ("resume/main.tex", "resume/tailored/a.txt", "../elsewhere/a.tex"):
        assert cli.main(["pdf", bad]) == 1
    assert "inside resume/tailored" in capsys.readouterr().err
    assert len(made) == 1
