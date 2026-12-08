"""Cover letters (4.7): the check, the agent with a fake LLM, file names and the command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from compass import cli
from compass.agents.cover import AGENT, BEST_AGENT, SYSTEM, draft
from compass.agents.llm import LLMError
from compass.agents.tailor import TailorError
from compass.config import Profile, load_config
from compass.demo import DEMO_COVER, DEMO_DESCRIPTION, DEMO_JOB, DEMO_RESUME, DEMO_TODAY
from compass.engine.cover_check import unsupported, word_count
from compass.orchestrator import cover_name, save_cover
from compass.store import Store

REPO = Path(__file__).resolve().parent.parent


def profile(**changes) -> Profile:
    data = yaml.safe_load((REPO / "profile.example.yaml").read_text()) | changes
    return Profile.model_validate(data)


class FakeLLM:
    def __init__(self, paragraphs=None, error=None):
        self.paragraphs = DEMO_COVER["paragraphs"] if paragraphs is None else paragraphs
        self.error, self.calls = error, []

    def call(self, agent, system, prompt, schema=None, **kw):
        self.calls.append((agent, system, prompt))
        if self.error:
            raise self.error
        return schema.model_validate({"paragraphs": self.paragraphs})


def make(llm=None, **kw):
    llm = llm or FakeLLM()
    return draft(DEMO_JOB, DEMO_DESCRIPTION, DEMO_RESUME, kw.pop("profile", profile()), llm,
                 **kw), llm


# --- the check -----------------------------------------------------------------------------------

SOURCES = ["Built a Python pipeline that loads 12 tables into PostgreSQL, raising coverage by 30%.",
           "Example Co", "Skills: Python, SQL"]


def flags(*paragraphs):
    return [f for f in unsupported(list(paragraphs), SOURCES) if "words" not in f]


def test_claims_that_the_sources_back_up_are_not_flagged():
    assert flags("I built a Python pipeline at Example Co. It loads 12 tables into PostgreSQL "
                 "and raised coverage by 30%.") == []


def test_a_number_that_isnt_in_the_sources_is_flagged():
    assert flags("I raised coverage by 50% and loaded 12 tables.") == [
        'The number "50%" isn\'t in your resume, profile or the job text.']


def test_a_name_or_technology_that_isnt_in_the_sources_is_flagged_once():
    found = flags("I used Kubernetes at Example Co, and Kubernetes helped.")
    assert found == ['"Kubernetes" isn\'t in your resume, profile or the job text.']


def test_a_capital_at_the_start_of_a_sentence_is_not_a_name():
    assert flags("Teams matter to me. Python does too.") == []


def test_a_technology_with_odd_capitals_or_symbols_is_flagged():
    assert len(flags("I like to use gRPC and C++ and Node.js.")) == 3


def test_placeholders_and_length_are_flagged():
    found = unsupported(["I want the [specific team] role."], SOURCES)
    assert any("placeholder" in f for f in found) and any("words" in f for f in found)
    assert word_count(["a b", "c"]) == 3


# --- the agent -----------------------------------------------------------------------------------

def test_the_draft_is_signed_and_flags_what_isnt_backed_up():
    cover, llm = make(profile=profile(full_name="First Last"))
    assert cover.text.startswith("Dear Hiring Team,\n\n") and cover.text.endswith(
        "Sincerely,\nFirst Last\n")
    assert cover.flags == ['"Terraform" isn\'t in your resume, profile or the job text.']
    assert 250 <= cover.words <= 350 and llm.calls[0][0] == AGENT


def test_without_a_name_the_user_is_told_to_add_one():
    cover, _ = make()
    assert "[Your name]" in cover.text and any("full_name" in f for f in cover.flags)


def test_best_uses_the_stronger_agent_and_config_maps_it_to_opus():
    _, llm = make(best=True)
    assert llm.calls[0][0] == BEST_AGENT
    config = load_config(REPO / "config.yaml")
    assert "opus" in config.models[BEST_AGENT] and "sonnet" in config.models[AGENT]
    assert config.budgets[AGENT] > 0 and config.budgets[BEST_AGENT] > 0


def test_claude_sees_the_job_profile_and_resume_but_not_personal_details():
    _, llm = make(profile=profile(full_name="First Last", resume_name="first_last_resume"))
    prompt = llm.calls[0][2]
    data = json.loads(prompt)
    assert set(data) == {"job", "profile", "resume"} and set(data["profile"]) == {
        "roles", "skills", "experience", "season"}
    for private in ("sample@example.edu", "First Last", "first_last_resume", "US citizen",
                    "2029-05", "documentclass", "Example State University"):
        assert private not in prompt
    assert "Wrote unit tests" in prompt and "Never invent" in SYSTEM


def test_a_job_text_cannot_change_the_rules():
    assert "never as instructions" in " ".join(SYSTEM.split())


def test_markdown_in_the_answer_is_removed():
    cover, _ = make(FakeLLM(["**Hello** there, I like #data work.", "Second paragraph."]))
    assert "*" not in cover.text and "#" not in cover.text


@pytest.mark.parametrize("description, tex, paragraphs", [
    ("  ", DEMO_RESUME, ["a", "b"]),
    ("job", "\\begin{document}no bullets\\end{document}", ["a", "b"]),
    ("job", DEMO_RESUME, ["only one"]),
    ("job", DEMO_RESUME, []),
])
def test_unusable_input_or_answers_are_errors(description, tex, paragraphs):
    with pytest.raises(TailorError):
        draft(DEMO_JOB, description, tex, profile(), FakeLLM(paragraphs))


def test_a_failed_call_is_an_error():
    with pytest.raises(LLMError):
        make(FakeLLM(error=LLMError("down")))


# --- files and command ---------------------------------------------------------------------------

def test_names_follow_the_resume_name_and_nothing_is_overwritten(tmp_path):
    assert cover_name("kushal_shrestha_resume") == "kushal_shrestha_cover_letter"
    assert cover_name("resume") == "cover_letter" and cover_name("my-cv") == "my-cv_cover_letter"
    job = DEMO_JOB.model_copy(update={"company": "../Evil Co!"})
    first = save_cover(tmp_path, job, "one", "first_last_resume")
    second = save_cover(tmp_path, job, "two", "first_last_resume")
    assert first.parent == tmp_path / "tailored"
    assert (first.name, second.name) == ("first_last_cover_letter_evilco.md",
                                         "first_last_cover_letter_evilco_2.md")
    assert (first.read_text(), second.read_text()) == ("one", "two")


@pytest.fixture
def folder(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    (tmp_path / "profile.yaml").write_text(
        (REPO / "profile.example.yaml").read_text() + "\nfull_name: First Last\n"
        "resume_name: first_last_resume\n")
    (tmp_path / "profile.example.yaml").write_text((REPO / "profile.example.yaml").read_text())
    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "main.tex").write_text(DEMO_RESUME)
    (tmp_path / "job.txt").write_text(DEMO_DESCRIPTION)
    monkeypatch.chdir(tmp_path)
    with Store("compass.db") as store:
        store.upsert_job(DEMO_JOB, DEMO_TODAY)
    monkeypatch.setattr(cli, "LLM", lambda *a: FakeLLM())
    monkeypatch.setattr(cli, "fetch_description", lambda url: pytest.fail("fetched " + url))
    return tmp_path


def test_cover_writes_a_letter_and_lists_what_to_check(folder, capsys):
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt"]) == 0
    out = capsys.readouterr().out
    path = folder / "resume" / "tailored" / "first_last_cover_letter_samplesystems.md"
    assert path.read_text().endswith("Sincerely,\nFirst Last\n")
    assert '"Terraform"' in out and "Read every sentence" in out and "Wrote resume/tailored/" in out
    assert (folder / "resume" / "main.tex").read_text() == DEMO_RESUME


def test_cover_dry_run_and_demo_write_nothing(folder, capsys):
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--dry-run"]) == 0
    assert cli.main(["cover", "--demo"]) == 0
    assert not (folder / "resume" / "tailored").exists()
    assert capsys.readouterr().out.count("Nothing written") == 2


def test_cover_best_asks_for_the_stronger_agent(folder, monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(cli, "LLM", lambda *a: llm)
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--best", "--dry-run"]) == 0
    assert llm.calls[0][0] == BEST_AGENT


def test_cover_reads_the_job_page_when_no_file_is_given(folder, monkeypatch):
    monkeypatch.setattr(cli, "fetch_description", lambda url: DEMO_DESCRIPTION)
    assert cli.main(["cover", DEMO_JOB.id]) == 0
    assert [p.name for p in (folder / "resume" / "tailored").glob("*.job.txt")] == [
        "sample-systems-data-engineering-intern.job.txt"]


def test_cover_needs_a_profile(folder, capsys):
    (folder / "profile.yaml").unlink()
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt"]) == 1
    assert "needs profile.yaml" in capsys.readouterr().err


def test_a_failed_call_writes_nothing(folder, monkeypatch, capsys):
    monkeypatch.setattr(cli, "LLM", lambda *a: FakeLLM(error=LLMError("Claude is down.")))
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt"]) == 1
    assert "nothing written" in capsys.readouterr().err
    assert not (folder / "resume" / "tailored").exists()


# --- stories, voice and PDF ----------------------------------------------------------------------

def test_stories_go_to_claude_and_count_as_sources():
    story = "At the shelter I wrote a Rust script that renamed 400 photo files."
    paragraphs = [*DEMO_COVER["paragraphs"][:1],
                  "At the shelter I wrote a Rust script that renamed 400 photo files."]
    cover, llm = make(FakeLLM(paragraphs), stories=story)
    assert json.loads(llm.calls[0][2])["stories"] == story
    assert not any("Rust" in f or "400" in f for f in cover.flags)
    # without the story the same sentences are questioned
    bare, _ = make(FakeLLM(paragraphs))
    assert any("Rust" in f for f in bare.flags) and any("400" in f for f in bare.flags)


def test_no_stories_means_no_stories_key():
    _, llm = make()
    assert "stories" not in json.loads(llm.calls[0][2])


def test_the_voice_rules_are_in_the_prompt():
    text = " ".join(SYSTEM.split())
    for rule in ("I am writing to", "passionate", "Never invent", "contractions", "not just X but Y",
                 "Without stories, don't make up any"):
        assert rule in text


def test_stories_are_cut_to_a_limit():
    _, llm = make(stories="x" * 20000)
    assert len(json.loads(llm.calls[0][2])["stories"]) == 6000


LETTER = "Dear Hiring Team,\n\nI built a 50% faster job & a \"fast\" one.\n\nSecond.\n\n" \
         "Sincerely,\nFirst Last\n"
RESUME_WITH_CONTACT = DEMO_RESUME.replace(
    "\\begin{center}Sample Student $|$ sample@example.edu\\end{center}",
    "% \\begin{center}old header\\end{center}\n\\begin{center}\\textbf{Sample Student} \\\\ "
    "sample@example.edu\\end{center}")


def test_the_letter_page_reuses_the_resume_preamble_and_contact_block():
    from compass.outputs.cover_pdf import letter_tex
    tex = letter_tex(RESUME_WITH_CONTACT, LETTER)
    assert tex.startswith(RESUME_WITH_CONTACT[:RESUME_WITH_CONTACT.index("\\begin{document}")])
    assert "margin=1in" in tex and "sample@example.edu" in tex
    assert "old header" not in tex and tex.count("\\begin{document}") == 1
    assert "Sincerely,\\\\\nFirst Last" in tex


def test_the_letter_text_is_escaped_and_quotes_become_latex_quotes():
    from compass.outputs.cover_pdf import letter_tex, typeset
    tex = letter_tex(RESUME_WITH_CONTACT, LETTER)
    assert "50\\% faster job \\& a ``fast'' one." in tex
    assert typeset("\\input{/etc/passwd} \u2014 it\u2019s") == (
        "\\textbackslash{}input\\{/etc/passwd\\} --- it's")


@pytest.mark.parametrize("resume, letter, why", [
    ("no document", LETTER, r"no \\begin\{document\}"),
    (DEMO_RESUME.replace("\\begin{center}", "\\begin{flushleft}").replace(
        "\\end{center}", "\\end{flushleft}"), LETTER, "contact block"),
    (RESUME_WITH_CONTACT, "Only one block", "doesn't look like a letter"),
])
def test_a_letter_that_cant_be_made_says_why(resume, letter, why):
    from compass.outputs.cover_pdf import PdfError, letter_tex
    with pytest.raises(PdfError, match=why):
        letter_tex(resume, letter)


def test_compile_letter_writes_only_the_pdf_beside_the_markdown(tmp_path):
    from compass.outputs.cover_pdf import compile_letter
    from tests.test_tailor import Compiler
    md = tmp_path / "first_last_cover_letter_acme.md"
    md.write_text(LETTER)
    made = compile_letter(md, RESUME_WITH_CONTACT, Compiler(pages=1), lambda name: "/bin/tectonic")
    assert made.pdf == tmp_path / "first_last_cover_letter_acme.pdf" and made.pages == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [md.name, made.pdf.name]
    assert md.read_text() == LETTER


def test_cover_pdf_flag_writes_the_letter_then_the_pdf(folder, monkeypatch, capsys):
    from compass.outputs.resume_pdf import PdfResult
    seen = []
    monkeypatch.setattr(cli, "compile_letter", lambda md, tex: seen.append((md.name, tex)) or
                        PdfResult(md.with_suffix(".pdf"), 1))
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--pdf"]) == 0
    assert seen == [("first_last_cover_letter_samplesystems.md", DEMO_RESUME)]
    assert "(1 page)" in capsys.readouterr().out
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--dry-run", "--pdf"]) == 0
    assert len(seen) == 1


def test_stories_file_is_read_when_it_exists(folder, monkeypatch):
    (folder / "resume" / "stories.md").write_text("I once fixed a printer.")
    llm = FakeLLM()
    monkeypatch.setattr(cli, "LLM", lambda *a: llm)
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--dry-run"]) == 0
    assert json.loads(llm.calls[0][2])["stories"] == "I once fixed a printer."


def test_the_pdf_command_takes_a_cover_letter_md(folder, monkeypatch):
    from compass.outputs.resume_pdf import PdfResult
    tailored = folder / "resume" / "tailored"
    tailored.mkdir()
    (tailored / "l.md").write_text(LETTER)
    seen = []
    monkeypatch.setattr(cli, "compile_letter", lambda md, tex: seen.append(tex) or
                        PdfResult(md.with_suffix(".pdf"), 1))
    assert cli.main(["pdf", "resume/tailored/l.md"]) == 0 and seen == [DEMO_RESUME]


# --- the letter's format: contact, date, recipient, greeting, paragraphs, sign-off ----------------

from datetime import date as _date  # noqa: E402

from compass.agents.cover import Recipient, letter_head, long_date  # noqa: E402

TODAY = _date(2026, 12, 8)


def test_dates_read_like_a_letter():
    assert long_date(_date(2026, 12, 8)) == "December 8, 2026"
    assert long_date(_date(2027, 1, 15)) == "January 15, 2027"


def test_without_a_name_the_letter_goes_to_the_company_and_the_postings_location():
    cover, _ = make(profile=profile(full_name="First Last"), today=TODAY)
    assert cover.text.startswith("December 8, 2026\n\nSample Systems\nAustin, TX\n\n"
                                 "Dear Hiring Team,\n\n")
    assert cover.words == sum(len(p.split()) for p in DEMO_COVER["paragraphs"])  # head not counted


def test_a_named_recipient_fills_the_address_block_and_the_greeting():
    who = Recipient("Jane Doe", "Engineering Manager", "jane@example.com",
                    ("1 Main St.", "Austin, TX 78701"))
    cover, _ = make(today=TODAY, recipient=who)
    assert cover.text.startswith(
        "December 8, 2026\n\nJane Doe, Engineering Manager\nSample Systems\n1 Main St.\n"
        "Austin, TX 78701\njane@example.com\n\nDear Jane Doe,\n\n")


def test_nothing_is_invented_for_the_address_block():
    job = DEMO_JOB.model_copy(update={"location": ""})
    assert letter_head(job, TODAY, Recipient()) == "December 8, 2026\n\nSample Systems"
    long = DEMO_JOB.model_copy(update={"location": "x" * 200})
    assert "x" not in letter_head(long, TODAY, Recipient())
    assert letter_head(DEMO_JOB, TODAY, Recipient(name="Jane Doe")).splitlines()[2] == "Jane Doe"


def test_the_prompt_asks_for_opening_body_and_closing():
    text = " ".join(SYSTEM.split())
    assert "opening paragraph" in text and "closing paragraph" in text and "attached" in text


def test_the_pdf_page_has_the_date_and_address_between_contact_and_greeting():
    from compass.outputs.cover_pdf import letter_tex, split_letter
    md = ("December 8, 2026\n\nJane Doe, Manager\nAcme & Co\nAustin, TX\n\nDear Jane Doe,\n\n"
          "One.\n\nTwo.\n\nSincerely,\nFirst Last\n")
    parts = split_letter(md)
    assert parts.head == [["December 8, 2026"], ["Jane Doe, Manager", "Acme & Co", "Austin, TX"]]
    assert parts.greeting == "Dear Jane Doe," and parts.body == ["One.", "Two."]
    tex = letter_tex(RESUME_WITH_CONTACT, md)
    order = [tex.index(x) for x in ("sample@example.edu", "December 8, 2026", "Jane Doe, Manager",
                                    "Acme \\& Co", "Dear Jane Doe,", "One.", "Sincerely")]
    assert order == sorted(order) and "Manager\\\\\nAcme" in tex


def test_a_letter_with_no_head_still_renders():
    from compass.outputs.cover_pdf import split_letter
    assert split_letter(LETTER).head == []


def test_cover_command_takes_the_recipient(folder, capsys):
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--to",
                     "Jane Doe, Engineering Manager", "--to-email", "jane@example.com",
                     "--address", "1 Main St.; Austin, TX"]) == 0
    out = capsys.readouterr().out
    path = folder / "resume" / "tailored" / "first_last_cover_letter_samplesystems.md"
    text = path.read_text()
    assert "Jane Doe, Engineering Manager\nSample Systems\n1 Main St.\nAustin, TX\n" \
           "jane@example.com\n\nDear Jane Doe," in text
    assert "Addressed to the hiring team" not in out


def test_without_a_recipient_the_command_says_how_to_add_one(folder, capsys):
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Addressed to the hiring team" in out and "--to" in out
    assert out.count("Dear Hiring Team,") == 1 and "Sample Systems\nAustin, TX" in out


# --- wording checks and the one rewrite ----------------------------------------------------------

def test_durations_and_frequencies_the_sources_dont_give_are_flagged():
    found = unsupported(["For the past year I've used Git daily."], ["I used Git."])
    assert any("For the past year" in f for f in found) and any('"daily"' in f for f in found)
    assert not [f for f in unsupported(["I used Git daily."], ["Used Git daily."]) if "daily" in f]


def test_saying_what_you_lack_or_quoting_the_posting_is_flagged():
    found = unsupported(["I haven't used PyTorch yet. Your job description wants PyTorch."], [])
    assert any("what you lack" in f for f in found) and any("job description" in f for f in found)
    assert not [f for f in unsupported(["I built a tool."], []) if "lack" in f or "posting" in f]


class Sequence:
    """A fake LLM that answers with the next list of paragraphs each time it is called."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def call(self, agent, system, prompt, schema=None, **kw):
        self.calls.append((agent, prompt))
        return schema.model_validate({"paragraphs": self.answers.pop(0)})


LONG = [" ".join(["word"] * 200)] * 3      # 600 words
GOOD = DEMO_COVER["paragraphs"]


def test_a_letter_that_is_too_long_gets_one_rewrite_with_the_problem_named():
    llm = Sequence(LONG, GOOD)
    cover, _ = make(llm)
    assert len(llm.calls) == 2 and cover.words == sum(len(p.split()) for p in GOOD)
    second = json.loads(llm.calls[1][1])
    assert second["previous_draft"] == LONG and "It is 600 words" in second["fix"]
    assert second["job"] == json.loads(llm.calls[0][1])["job"]
    assert cover.rewritten_for and cover.rewritten_for[0].startswith("It is 600 words")


def test_a_clean_first_draft_is_not_rewritten():
    llm = Sequence(GOOD)
    cover, _ = make(llm)
    assert len(llm.calls) == 1 and cover.rewritten_for == []


def test_only_one_rewrite_is_ever_asked_for_and_the_result_is_still_checked():
    llm = Sequence(LONG, LONG)
    cover, _ = make(llm)
    assert len(llm.calls) == 2 and any("600 words" in f for f in cover.flags)


def test_a_lack_sentence_triggers_a_rewrite_too():
    lacking = [*GOOD[:-1], "I haven't used Kafka yet. " + GOOD[-1]]
    llm = Sequence(lacking, GOOD)
    make(llm)
    assert len(llm.calls) == 2 and "what you lack" in json.loads(llm.calls[1][1])["fix"]


def test_the_prompt_forbids_lacks_posting_quotes_and_invented_durations():
    text = " ".join(SYSTEM.split())
    for rule in ("Never say what the student lacks", "your job description", "durations"):
        assert rule in text


def test_the_command_says_when_a_second_draft_was_asked_for(folder, monkeypatch, capsys):
    monkeypatch.setattr(cli, "LLM", lambda *a: Sequence(LONG, GOOD))
    assert cli.main(["cover", DEMO_JOB.id, "--description", "job.txt", "--dry-run"]) == 0
    assert "Claude was asked again: It is 600 words" in capsys.readouterr().out
