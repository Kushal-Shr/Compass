"""Fake but realistic data, so every feature works with `--demo` and no accounts.

Everything is fixed relative to `DEMO_TODAY`, so each call returns identical output.
Course and assignment names are generic, never real ones.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .models import ApplicationEvent, Event, Job, Task

DEMO_TZ = ZoneInfo("America/Chicago")
DEMO_TODAY = datetime(2026, 11, 30, 7, 0, tzinfo=DEMO_TZ)  # a Monday
DEMO_DAYS = 14

CS = "CS 201 Data Structures"
MATH = "MATH 220 Linear Algebra"
HIST = "HIST 110 World History"
BIO = "BIO 150 Introductory Biology"


def _at(day_offset: int, hhmm: str) -> datetime:
    """Wall-clock time in DEMO_TZ, `day_offset` days after DEMO_TODAY."""
    hour, minute = map(int, hhmm.split(":"))
    day = DEMO_TODAY.date() + timedelta(days=day_offset)
    return datetime.combine(day, time(hour, minute), tzinfo=DEMO_TZ)


# (id, course, title, due day offset, due time, points, submitted)
_TASKS = [
    ("demo:101", MATH, "Problem Set 7", 0, "23:59", 20, False),                      # due tonight
    ("demo:102", HIST, "Discussion Post: Week 13", -1, "23:59", 10, False),          # overdue
    ("demo:103", CS, "Lab 6: Hash Tables", 2, "23:59", 30, True),                    # already submitted
    ("demo:104", BIO, "Reading: Chapter 14", 1, "13:00", 5, False),
    ("demo:105", HIST, "Reading: Primary Sources Packet", 3, "09:30", 5, False),
    ("demo:106", MATH, "Quiz 8: Eigenvalues", 4, "11:00", 15, False),
    ("demo:107", BIO, "Lab Report 9: Enzyme Activity", 4, "23:59", 40, False),
    ("demo:108", HIST, "Essay: Causes of Industrialization", 7, "23:59", 100, False),
    ("demo:109", MATH, "Problem Set 8", 7, "23:59", 20, False),
    ("demo:110", CS, "Final Project: Route Planner", 11, "23:59", 200, False),       # big project
]


def demo_tasks() -> list[Task]:
    return [
        Task(id=task_id, title=title, source="demo", course=course,
             due=_at(offset, hhmm), points=points, submitted=submitted)
        for task_id, course, title, offset, hhmm, points, submitted in _TASKS
    ]


# (course code, title, weekdays (0 = Mon), start, end)
_CLASSES = [
    ("cs201", f"{CS} lecture", (0, 2, 4), "09:00", "09:50"),
    ("math220", f"{MATH} lecture", (0, 2, 4), "11:00", "11:50"),
    ("hist110", f"{HIST} lecture", (1, 3), "09:30", "10:45"),
    ("bio150", f"{BIO} lecture", (1, 3), "13:00", "14:15"),
]

# (id, title, day offset, start, end)
_ONE_OFFS = [
    ("demo:event:study-group", "CS 201 study group", 1, "17:30", "18:30"),  # overlaps dinner
    ("demo:event:dentist", "Dentist appointment", 3, "15:00", "16:00"),
    ("demo:event:shift", "Campus job shift", 5, "10:00", "14:00"),
]


def demo_events() -> list[Event]:
    events: list[Event] = []
    for offset in range(DEMO_DAYS):
        day: date = DEMO_TODAY.date() + timedelta(days=offset)
        for code, title, weekdays, start, end in _CLASSES:
            if day.weekday() in weekdays:
                events.append(Event(id=f"demo:class:{code}:{day.isoformat()}", title=title,
                                    start=_at(offset, start), end=_at(offset, end)))
    for event_id, title, offset, start, end in _ONE_OFFS:
        events.append(Event(id=event_id, title=title, start=_at(offset, start), end=_at(offset, end)))
    return sorted(events, key=lambda e: (e.start, e.id))


# A made-up internship list in the same shape as the real GitHub ones (ages count from DEMO_TODAY).
DEMO_JOBS_README = """\
| Company | Role | Location | Application | Age |
|---|---|---|---|---|
| Example Robotics | Software Engineer Intern | Austin, TX | <a href="https://job-boards.greenhouse.io/examplerobotics/jobs/1">Apply</a> | 0d |
| ↳ | Data Engineer Intern 🛂 | Remote - US | <a href="https://example.com/jobs/2">Apply</a> | 1d |
| Sample Analytics | Machine Learning Intern | New York, NY | <a href="https://jobs.lever.co/sampleanalytics/demo-3">Apply</a> | 2d |
| Placeholder Cloud | DevOps Intern | Toronto, Canada | <a href="https://example.com/jobs/4">Apply</a> | 5d |
| Fictional Labs | Full Stack Intern | Seattle, WA | 🔒 | 1d |
| Sample Analytics | Data Analyst Intern | Chicago, IL | <a href="https://example.com/jobs/5">Apply</a> | 0d |
| Demo Health | Backend Software Engineer Intern | Remote - US | <a href="https://example.com/jobs/6">Apply</a> | 0d |
| ↳ | Nursing Informatics Intern | Boston, MA | <a href="https://example.com/jobs/7">Apply</a> | 0d |
| Mock Payments | Full Stack Software Intern 🇺🇸 | St. Louis, MO | <a href="https://example.com/jobs/8">Apply</a> | 0d |
| Placeholder Cloud | Cloud Infrastructure Intern | Denver, CO | <a href="https://example.com/jobs/9">Apply</a> | 0d |
| Pretend Games | AI Engineer Intern 🎓 | San Francisco, CA | <a href="https://example.com/jobs/10">Apply</a> | 0d |
| Invented Foods | Marketing Intern | Chicago, IL | <a href="https://example.com/jobs/11">Apply</a> | 0d |
| Fictional Labs | Platform Engineer Intern | Seattle, WA | <a href="https://example.com/jobs/12">Apply</a> | 1d |
| Madeup Mobility | Mobile App Developer Intern | Atlanta, GA | <a href="https://example.com/jobs/13">Apply</a> | 1d |
| Specimen Bank | Business Intelligence Intern | New York, NY | <a href="https://example.com/jobs/14">Apply</a> | 1d |
| Dummy Devices | Firmware Intern | Austin, TX | <a href="https://example.com/jobs/15">Apply</a> | 1d |
| Notional Security | Site Reliability Engineer Intern | Remote | <a href="https://example.com/jobs/16">Apply</a> | 1d |
"""

# Made-up company boards behind two of those links, shaped like the Greenhouse and Lever APIs.
DEMO_GREENHOUSE = {"jobs": [
    {"id": 1, "title": "Software Engineer Intern", "location": {"name": "Austin, TX"},
     "first_published": _at(0, "06:00").isoformat(),
     "absolute_url": "https://job-boards.greenhouse.io/examplerobotics/jobs/1"},
    {"id": 2, "title": "Controls Engineering Intern", "location": {"name": "Austin, TX"},
     "first_published": _at(-6, "09:00").isoformat(),
     "absolute_url": "https://job-boards.greenhouse.io/examplerobotics/jobs/2"},
    {"id": 3, "title": "Internal Tools Engineer", "location": {"name": "Remote"},
     "first_published": _at(0, "06:00").isoformat(),
     "absolute_url": "https://job-boards.greenhouse.io/examplerobotics/jobs/3"},
]}
# What the scout's demo stand-in answers, by title: (score, reason). No score means the first pass
# drops the listing.
DEMO_FIT: dict[str, tuple[int | None, str]] = {
    "Software Engineer Intern": (90, "A software engineering role, matching your first target."),
    "Data Engineer Intern": (84, "A data role that uses your Python and SQL."),
    "Machine Learning Intern": (66, "Related to your data work, but a step beyond your listed skills."),
    "Controls Engineering Intern": (None, "Control systems work, outside your target roles."),
    "Backend Software Engineer Intern": (88, "Backend work, squarely software engineering."),
    "Full Stack Software Intern": (86, "A software engineering role across the stack."),
    "AI Engineer Intern": (78, "Software engineering with an AI focus."),
    "Data Analyst Intern": (76, "A data role where your SQL applies."),
    "Platform Engineer Intern": (74, "Software engineering on internal platforms."),
    "Cloud Infrastructure Intern": (72, "Infrastructure engineering, close to your software target."),
    "Site Reliability Engineer Intern": (70, "Software engineering focused on keeping systems running."),
    "Mobile App Developer Intern": (68, "Software work, though your skills don't list mobile."),
    "Business Intelligence Intern": (64, "Partly a data role, with a business focus."),
    "Firmware Intern": (38, "Mostly hardware work, with some programming."),
    "Nursing Informatics Intern": (None, "Nursing work, outside your target roles."),
    "Marketing Intern": (None, "Marketing work, outside your target roles."),
}
DEMO_FIT_DEFAULT: tuple[int | None, str] = (50, "Too little in the title to judge.")

DEMO_LEVER = [
    {"id": "demo-3", "text": "Machine Learning Intern", "workplaceType": "onsite",
     "categories": {"allLocations": ["New York, NY"]},
     "createdAt": int(_at(-2, "10:00").timestamp() * 1000),
     "hostedUrl": "https://jobs.lever.co/sampleanalytics/demo-3"},
]


# A made-up resume for `compass resume-check --demo` and `compass tailor --demo`, with the sb2nov
# template's command names.
DEMO_RESUME = r"""\documentclass[11pt]{article}
\newcommand{\resumeSubheading}[4]{\item \textbf{#1} \hfill #2 \\ \textit{#3} \hfill \textit{#4}}
\newcommand{\resumeProjectHeading}[2]{\item #1 \hfill #2}
\newcommand{\resumeItem}[1]{\item #1}
\newcommand{\resumeSubHeadingListStart}{\begin{itemize}}
\newcommand{\resumeSubHeadingListEnd}{\end{itemize}}
\newcommand{\resumeItemListStart}{\begin{itemize}}
\newcommand{\resumeItemListEnd}{\end{itemize}}
\begin{document}
\begin{center}Sample Student $|$ sample@example.edu\end{center}

\section{Education}
Example State University, B.S. in Computer Science

\section{Experience}
% \section{Old section}
\resumeSubHeadingListStart
  \resumeSubheading{Software Engineering Intern}{May 2026 -- Aug 2026}{Example Co}{Remote}
    \resumeItemListStart
      \resumeItem{Wrote unit tests for the billing service, raising coverage by 30\%.}
      \resumeItem{Built a Python data pipeline that loads 12 tables into PostgreSQL.}
    \resumeItemListEnd
\resumeSubHeadingListEnd

\section{Projects}
\resumeSubHeadingListStart
  \resumeProjectHeading{\textbf{Study Planner} $|$ \emph{Python, SQLite}}{}
    \resumeItemListStart
      \resumeItem{Developed a planner that schedules study blocks around calendar events.}
    \resumeItemListEnd
  \resumeProjectHeading{\textbf{Recipe Box} $|$ \emph{React, Firebase}}{}
    \resumeItemListStart
      \resumeItem{Created a web app for saving and sharing recipes.}
    \resumeItemListEnd
\resumeSubHeadingListEnd

\section*{Technical \textbf{Skills}}
\textbf{Languages}{: JavaScript, Python, SQL.}
\end{document}
"""

DEMO_JOB = Job(id="job:demo:tailor", source="github", company="Sample Systems",
               title="Data Engineering Intern", location="Austin, TX",
               url="https://example.com/jobs/data-intern")
DEMO_DESCRIPTION = ("Sample Systems is looking for a data engineering intern to build Python "
                    "pipelines and SQL models. Kubernetes is a plus.")
# The demo cover letter: grounded in DEMO_RESUME, except one claim the check flags (Terraform).
DEMO_COVER = {"paragraphs": [
    "Sample Systems is hiring a data engineering intern to build Python pipelines and SQL models, "
    "and that is the work I have been doing and want to do more of. I am a Computer "
    "Science student and I look for projects where data has to be loaded, "
    "checked and put to use, which is why this role stands out to me.",
    "At Example Co I built a Python data pipeline that loads 12 tables into PostgreSQL, so I "
    "know the unglamorous parts of that job: matching schemas, handling bad rows and keeping a "
    "load repeatable. In the same internship I wrote unit tests for the billing service and "
    "raised coverage by 30%, which taught me to treat tests as part of the work and not as an "
    "extra at the end. Both tasks involved reading a lot of existing code before changing any of "
    "it, a habit I try to carry into every team I join.",
    "Outside of work I built Study Planner in Python and SQLite, a tool that schedules study "
    "blocks around calendar events, and Recipe Box, a web app for saving and sharing recipes. "
    "Study Planner is the closer match: it keeps its data in SQL, and the planning logic is "
    "separate from the storage so that each part can be tested alone. I have also deployed "
    "services with Terraform, and I would like to do more of that on a real team.",
    "I would welcome the chance to bring that mix of data pipeline work, testing and steady "
    "habits to Sample Systems next summer. Thank you for your time and for considering my "
    "application.",
]}
# What Claude "answers" in the demo. The first rewording adds a technology, so code refuses it.
DEMO_TAILORING = {
    "rewordings": [
        {"id": "b1", "text": "Wrote unit tests for the billing service with Kubernetes, raising "
                             "coverage by 30%."},
        {"id": "b2", "text": "Built a data pipeline in Python that loads 12 tables into "
                             "PostgreSQL."},
    ],
    "orders": [{"id": "e1", "bullets": ["b2", "b1"]}],
    "projects": ["e2"],
    "skills": [{"id": "s1", "items": ["Python", "SQL", "JavaScript"]}],
}


def demo_applications() -> list[ApplicationEvent]:
    """Made-up applications as of DEMO_TODAY: one needs a follow-up, one is new this week."""
    def step(job: str, company: str, title: str, status: str, day: int, **more) -> ApplicationEvent:
        return ApplicationEvent(job_id=f"job:demo:{job}", company=company, title=title,
                                url=f"https://example.com/jobs/{job}", status=status,
                                happened_on=date(2026, 11, day), **more)

    return [
        step("a1", "Northwind Labs", "Software Engineering Intern", "applied", 18,
             resume_file="resume_northwindlabs.pdf"),
        step("a2", "Contoso", "Data Science Intern", "applied", 25),
        step("a3", "Fabrikam Robotics", "Embedded Intern", "applied", 10),
        step("a3", "Fabrikam Robotics", "Embedded Intern", "interview", 24, note="Phone screen set"),
        step("a4", "Tailspin", "Platform Intern", "saved", 29),
    ]
