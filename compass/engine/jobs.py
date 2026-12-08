"""Turn raw listings from every source into one clean, recent, US-only list. Pure code.

**Duplicates** (`dedupe`). Two listings are the same job if they point at the same Greenhouse or
Lever posting, or share an apply link, company and title, or have the same company, a similar
title and the same location. Titles are similar when their words match, ignoring order, "intern",
filler words, and a season or year that only one of them states. The merged listing keeps the
earliest `posted_at`, every flag, and every source. Lists also shorten company names ("Acme" for
"Acme Systems"). Those stay separate here, since two companies can share a first word, but
`without_name_variants` keeps the repeat out of a short list.

**Location.** Kept if any of its places is in the US, or is remote without naming another
country. A place Compass can't recognise doesn't count as US.

**Season.** Dropped only if the title clearly names another one, such as "Fall 2026" or
"Summer 2028", or only a past year. A later year alone is kept: it's often a graduation year.

**Age.** Some sources give only a day (local midnight). Those are judged by calendar day, so
48 hours means today or yesterday. Exact times are judged to the hour.

Eligibility (citizenship, sponsorship, degree) never filters: those are flags to show.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Literal, NamedTuple
from urllib.parse import parse_qs, urlsplit

from ..config import Profile
from ..models import Internships, Job, JobFind

DEFAULT_HOURS = 48
Reason = Literal["location", "unknown location", "season", "kind", "age"]

# --- normalising ----------------------------------------------------------------------------

_SUFFIX = re.compile(
    r"[\s,]+(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|llp|lp|plc|gmbh)\.?$",
    re.IGNORECASE)


def _squash(text: str) -> str:
    return " ".join(text.split())


def normalize(job: Job) -> Job:
    """Trim the company name (without "Inc.", "LLC" and the like), title and locations."""
    company = _squash(job.company)
    while (shorter := _SUFFIX.sub("", company).rstrip(" ,")) and shorter != company:
        company = shorter
    location = "; ".join(p for part in job.location.split(";") if (p := _squash(part).strip(" ,")))
    return job.model_copy(update={
        "company": company, "title": _squash(job.title).strip(" -–—,|"), "location": location})


# --- places ---------------------------------------------------------------------------------

_STATES = dict(pair.split(":") for pair in (
    "alabama:al|alaska:ak|arizona:az|arkansas:ar|california:ca|colorado:co|connecticut:ct|"
    "delaware:de|florida:fl|georgia:ga|hawaii:hi|idaho:id|illinois:il|indiana:in|iowa:ia|"
    "kansas:ks|kentucky:ky|louisiana:la|maine:me|maryland:md|massachusetts:ma|michigan:mi|"
    "minnesota:mn|mississippi:ms|missouri:mo|montana:mt|nebraska:ne|nevada:nv|"
    "new hampshire:nh|new jersey:nj|new mexico:nm|new york:ny|north carolina:nc|"
    "north dakota:nd|ohio:oh|oklahoma:ok|oregon:or|pennsylvania:pa|rhode island:ri|"
    "south carolina:sc|south dakota:sd|tennessee:tn|texas:tx|utah:ut|vermont:vt|virginia:va|"
    "washington:wa|west virginia:wv|wisconsin:wi|wyoming:wy|district of columbia:dc|"
    "puerto rico:pr").split("|"))
_CODES = "|".join(sorted(c.upper() for c in _STATES.values()))


def _words(names: str) -> re.Pattern:
    return re.compile(r"\b(?:%s)\b" % names, re.IGNORECASE)


_US = re.compile(r"\b(?:united states(?: of america)?|usa|u\.s\.a?\.?)(?!\w)|\bUS\b", re.IGNORECASE)
_STATE_CODE = re.compile(
    rf"(?:^|[,(]\s*|\s)(?:{_CODES})(?=\s*(?:$|[,()/|+-]|\d{{5}}))")  # upper case only
_STATE_NAME = _words("|".join(_STATES))
_COUNTRY_NAMES = (
    "canada|uk|u\\.k\\.|united kingdom|england|scotland|wales|ireland|germany|france|netherlands|"
    "belgium|luxembourg|spain|italy|portugal|switzerland|austria|poland|czechia|czech republic|"
    "slovakia|slovenia|hungary|romania|bulgaria|greece|croatia|serbia|ukraine|estonia|latvia|"
    "lithuania|sweden|norway|denmark|finland|iceland|cyprus|malta|turkey|israel|egypt|morocco|"
    "nigeria|kenya|south africa|uae|united arab emirates|qatar|saudi arabia|india|pakistan|"
    "bangladesh|nepal|china|japan|korea|taiwan|singapore|hong kong|vietnam|thailand|malaysia|"
    "indonesia|philippines|australia|new zealand|brazil|mexico|argentina|chile|colombia|peru|"
    "costa rica|europe|emea|apac|latam")
_COUNTRY = _words(_COUNTRY_NAMES)
# A town named after a country, such as "Malta, NY" or "Poland, OH". CA, CO, DE, IL and IN are
# left out because they're also country codes.
_TOWN = re.compile(rf"(?i:\b(?:{_COUNTRY_NAMES})\b),\s*(?!(?:CA|CO|DE|IL|IN)\b)(?=(?:{_CODES})\b)")
_PROVINCE_CODE = re.compile(r"(?:^|[,\s])(?:ON|BC|QC|AB|MB|NS|NB|SK|CAN|GBR|NZ)(?=\s*(?:$|[,)+]))")
_FOREIGN_CITY = _words(
    "london|toronto|vancouver|montreal|ottawa|waterloo|markham|mississauga|calgary|kanata|"
    "kitchener|edmonton|winnipeg|ontario|quebec|british columbia|alberta|paris|berlin|munich|"
    "hamburg|amsterdam|dublin|edinburgh|cambridge|oxford|bristol|belfast|manchester|glasgow|"
    "tokyo|seoul|beijing|shanghai|shenzhen|bangalore|bengaluru|hyderabad|pune|mumbai|delhi|"
    "gurgaon|gurugram|chennai|noida|sydney|melbourne|brisbane|auckland|tel aviv|zurich|geneva|"
    "madrid|barcelona|warsaw|krakow|wroclaw|stockholm|copenhagen|oslo|helsinki|prague|"
    "bucharest|budapest|lisbon|porto|milan|rome|vienna|brussels|ghent|doha|dubai|abu dhabi|"
    "taipei|sao paulo|bogota|guadalajara|monterrey|kuala lumpur|bangkok|manila|jakarta|cairo|"
    "lagos|nairobi|cape town|johannesburg|buenos aires|santiago|lima")
_US_CITY = _words(
    "nyc|new york city|sf|south sf|san francisco|bay area|silicon valley|la|los angeles|boston|"
    "seattle|chicago|austin|atlanta|denver|boulder|san jose|san diego|san mateo|redwood city|"
    "oakland|palo alto|mountain view|sunnyvale|menlo park|santa clara|santa monica|cupertino|"
    "fremont|irvine|el segundo|costa mesa|redmond|bellevue|kirkland|pittsburgh|philadelphia|"
    "dc|brooklyn|manhattan|dallas|houston|miami|tampa|orlando|phoenix|portland|detroit|"
    "ann arbor|minneapolis|nashville|raleigh|durham|charlotte|salt lake city|madison|"
    "huntsville|kansas city|st\\. louis|st louis|saint louis|baltimore|cincinnati|cleveland|"
    "columbus|indianapolis|milwaukee|sacramento|san antonio|las vegas|jersey city|arlington")
_REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)
# Cities written with a country code that is also a state code: "Berlin, DE" isn't Delaware.
_CITY_AND_COUNTRY_CODE = re.compile(
    r"(?i:\b(?:berlin|munich|hamburg)),\s*DE\b|"
    r"(?i:\b(?:bangalore|bengaluru|hyderabad|pune|mumbai|delhi|gurgaon|gurugram|chennai|noida)),"
    r"\s*IN\b|(?i:\btel aviv),\s*IL\b|(?i:\bbogota),\s*CO\b")
Place = Literal["us", "foreign", "unknown"]


def classify_place(place: str) -> Place:
    place = unicodedata.normalize("NFKD", place).encode("ascii", "ignore").decode()  # "Montréal"
    if _US.search(place):
        return "us"
    # "New Mexico", "Malta, NY" and "Cambridge, MA" must not read as foreign.
    names = _TOWN.sub("", re.sub(r"(?i)\bnew mexico\b", "", place))
    if (_COUNTRY.search(names) or _PROVINCE_CODE.search(place)
            or _CITY_AND_COUNTRY_CODE.search(place)):
        return "foreign"
    if _STATE_CODE.search(place) or _STATE_NAME.search(place):
        return "us"
    if _FOREIGN_CITY.search(place):
        return "foreign"
    if _US_CITY.search(place) or _REMOTE.search(place):
        return "us"
    return "unknown"


def _places(job: Job) -> list[str]:
    return [p for p in job.location.split(";") if p.strip()]


def location_of(job: Job) -> Place:
    """"us" if any place is. A listing with no location counts only if it's marked remote."""
    found = {classify_place(p) for p in _places(job)}
    if not found:
        return "us" if job.remote else "unknown"
    return "us" if "us" in found else "foreign" if "foreign" in found else "unknown"


# --- internship or new grad -----------------------------------------------------------------

NEW_GRAD = "new_grad"  # the flag a new-grad full-time listing carries; others are internships
_INTERN_TITLE = re.compile(r"\bintern(ship)?s?\b", re.IGNORECASE)  # not "internal"
_NEW_GRAD_TITLE = re.compile(
    r"\bnew[ -]?grad(?:uate)?s?\b|\buniversity grad(?:uate)?s?\b|\bcollege grad(?:uate)?s?\b|"
    r"\bearly[ -]career\b|\bentry[ -]level\b|\bcampus hire\b|\bclass of 20\d\d\b|"
    r"\bgraduate (?:software |data |systems |hardware )?engineer\b", re.IGNORECASE)


def title_kind(title: str) -> str | None:
    """"internship" or "new_grad" if the title says so, else None."""
    if _INTERN_TITLE.search(title):
        return "internship"
    return NEW_GRAD if _NEW_GRAD_TITLE.search(title) else None


def kind_of(job: Job) -> str:
    return NEW_GRAD if NEW_GRAD in job.flags else "internship"


# --- seasons --------------------------------------------------------------------------------

_TERM = re.compile(r"(?<![a-z])(spring(?!\s+boot)|summer|fall|autumn|winter)(?![a-z])"
                   r"(?:\s*['’](\d\d)(?!\d)|\s+(20\d\d)(?!\d))?", re.IGNORECASE)
_TERM_AFTER_YEAR = re.compile(r"(20\d\d)\s+(spring|summer|fall|autumn|winter)\b", re.IGNORECASE)
_YEAR = re.compile(r"(?<!\d)(20[2-3]\d)(?!\d)")


def _seasons(title: str) -> set[tuple[str, int | None]]:
    found = {(term.lower().replace("autumn", "fall"),
              int(long) if long else 2000 + int(short) if short else None)
             for term, short, long in _TERM.findall(title)}
    for year, term in _TERM_AFTER_YEAR.findall(title):
        term = term.lower().replace("autumn", "fall")
        found.discard((term, None))
        found.add((term, int(year)))
    return found


def names_other_season(title: str, season: str, this_year: int = 0) -> bool:
    """True if the title clearly means a different season from `season` ("Summer 2027"). With
    "any", only a title that names nothing but years before `this_year` is another season."""
    if season == "any":
        years = {int(y) for y in _YEAR.findall(title)}
        return bool(years) and all(y < this_year for y in years)
    term, year = season.split()[0].lower(), int(season.split()[-1])
    years = {int(y) for y in _YEAR.findall(title)}
    if mentioned := _seasons(title):
        for found_term, found_year in mentioned:
            if found_term != term:
                continue
            if found_year == year or (found_year is None and (not years or year in years)):
                return False
        return True
    return bool(years) and all(y < year for y in years)


# --- duplicates -----------------------------------------------------------------------------

_FILLER = {"intern", "interns", "internship", "internships", "the", "a", "an", "of", "and",
           "for", "in"}
_SEASON_WORDS = {"spring", "summer", "fall", "autumn", "winter"}
_LEVER_HOSTS = ("jobs.lever.co", "jobs.eu.lever.co")


def _title_key(title: str, company: str = "") -> tuple[tuple[str, ...], frozenset[str]]:
    """(the words that identify the role, the season words and years). The company's own full
    name in a title doesn't identify anything."""
    if company:
        title = re.sub(rf"(?i)(?<!\w){re.escape(company)}(?!\w)", " ", title)
    core, season = [], set()
    for word in re.findall(r"[a-z0-9+#]+", title.lower().replace("&", " and ")):
        if word in _SEASON_WORDS or _YEAR.fullmatch(word):
            season.add(word)
        elif word not in _FILLER:
            core.append("engineer" if word == "engineering" else word)
    return tuple(sorted(core)), frozenset(season)


def _company_key(company: str) -> str:
    return re.sub(r"[^a-z0-9]", "", company.lower().removeprefix("the "))


def _company_words(company: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", company.lower().removeprefix("the "))


def _same_company(a: str, b: str) -> bool:
    """The same name however it's spaced, or one name's words starting the other's."""
    if _company_key(a) == _company_key(b):
        return True
    short, long = sorted((_company_words(a), _company_words(b)), key=len)
    return bool(short) and long[:len(short)] == short


def _posting(url: str) -> tuple[str, bool]:
    """(an identifier for the apply link, whether it names one posting for certain)."""
    parts = urlsplit(url)
    host, path = parts.netloc.lower(), [p for p in parts.path.split("/") if p]
    if gh := parse_qs(parts.query).get("gh_jid"):
        return f"greenhouse:{gh[0]}", True
    if host.endswith("greenhouse.io") and "jobs" in path[:-1]:
        return f"greenhouse:{path[path.index('jobs') + 1]}", True
    if host in _LEVER_HOSTS and len(path) >= 2:
        return f"lever:{path[1].lower()}", True
    path_text = "/".join(path).removesuffix("/apply")
    return f"{host}/{path_text}?{parts.query}", False


def _place_key(place: str) -> tuple[str, str]:
    """(city, state), so "SF" matches "San Francisco, CA" and "Remote - US" matches "Remote"."""
    text = re.sub(r"\+\d+|\([^)]*\)", " ", place.lower())
    if _REMOTE.search(text):
        return "remote", ""
    text = re.sub(r",?\s*\b(united states( of america)?|usa|us)\b\s*$", "", text.strip())
    text = _squash(text).strip(" ,-")
    alias = {"nyc": "new york, ny", "new york city": "new york, ny", "sf": "san francisco, ca",
             "la": "los angeles, ca"}
    text = alias.get(text, text)
    pieces = [p.strip() for p in text.split(",") if p.strip()]
    if not pieces:
        return "", ""
    city = "new york" if pieces[0] == "new york city" else pieces[0]
    state = _STATES.get(pieces[1], pieces[1]) if len(pieces) > 1 else ""
    return city, state


_MORE = re.compile(r"\s*\+(\d+)\s*$")  # "Tampa, FL +2": two more places not listed


def _place_set(job: Job) -> tuple[set[tuple[str, str]], int]:
    """The places named, and how many the listing says there are in all."""
    places = _places(job)
    # A bare "United States" beside another place, as in "Remote; United States", adds nothing.
    places = [p for p in places if _place_key(p) != ("", "")] or places
    hidden = sum(int(m[1]) for p in places if (m := _MORE.search(p)))
    return {_place_key(p) for p in places}, len(places) + hidden


def _same_places(a: Job, b: Job) -> bool:
    (first, first_total), (second, second_total) = _place_set(a), _place_set(b)

    def covered(some: set, others: set) -> bool:
        return all(any(c == d and (s == t or not s or not t) for d, t in others) for c, s in some)

    if first_total != len(first):  # `a` names only some of its places
        return first_total == second_total and covered(first, second)
    if second_total != len(second):
        return first_total == second_total and covered(second, first)
    return covered(first, second) and covered(second, first)


_SPEAKS = {"github": 1, "chat": 2}  # company boards are 0


def _merge(group: list[Job]) -> Job:
    # A company's own board has the best link and an exact time, so it speaks for the group. A
    # chat's typed copy speaks only when no other source has the job.
    group = sorted(group, key=lambda j: (_SPEAKS.get(j.source, 0), j.posted_at is None,
                                         j.posted_at.timestamp() if j.posted_at else 0, j.id))
    base = group[0]
    location = next((j.location for j in group if location_of(j) == "us"), base.location)
    # What the scout already said about any copy holds for the merged listing, so it isn't re-sent.
    judged = next((j for j in group if j.score is not None),
                  next((j for j in group if j.screen), base))
    return base.model_copy(update={
        "location": location,
        "remote": any(j.remote for j in group),
        "posted_at": min((j.posted_at for j in group if j.posted_at), default=None),
        "first_seen": min((j.first_seen for j in group if j.first_seen), default=None),
        "flags": sorted({f for j in group for f in j.flags}),
        "sources": sorted({s for j in group for s in (j.sources or [j.source])}),
        "ids": sorted({i for j in group for i in (j.ids or [j.id])}),
        "score": judged.score, "screen": judged.screen, "reason": judged.reason,
    })


def dedupe(jobs: Sequence[Job]) -> list[Job]:
    """One listing per job (see the module docstring), in a stable order."""
    items = sorted((normalize(j) for j in jobs), key=lambda j: j.id)
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, k: int) -> None:
        parent[find(k)] = find(i)

    seen: dict[tuple, int] = {}
    same_role: dict[tuple, list[tuple[frozenset[str], int]]] = defaultdict(list)
    for i, job in enumerate(items):
        company = _company_key(job.company)
        core, season = _title_key(job.title, job.company)
        if job.url:
            posting, certain = _posting(job.url)
            link = (posting,) if certain else (posting, company, core, season, kind_of(job))
            union(seen.setdefault(link, i), i)
        # "intern" isn't part of the core, so the kind keeps an internship and a new-grad role apart
        same_role[company, core, kind_of(job)].append((season, i))

    for members in same_role.values():
        # Most specific titles first. A title without a season joins only one of those with one,
        # so it can't tie "Summer 2027" to "Fall 2026".
        leads: list[tuple[frozenset[str], int]] = []
        for season, i in sorted(members, key=lambda m: (-len(m[0]), m[1])):
            for lead_season, k in leads:
                if season <= lead_season and _same_places(items[i], items[k]):
                    union(k, i)
                    break
            else:
                leads.append((season, i))

    groups: dict[int, list[Job]] = defaultdict(list)
    for i, job in enumerate(items):
        groups[find(i)].append(job)
    return sorted((_merge(g) for g in groups.values()), key=lambda j: j.id)


def without_name_variants(jobs: Sequence[Job]) -> list[Job]:
    """`jobs` in order, minus any that repeats an earlier one under a shorter or longer company
    name: the same role in the same places."""
    kept: list[tuple[Job, tuple, frozenset[str]]] = []
    for job in jobs:
        core, season = _title_key(job.title, job.company)
        if not any(core == c and (season <= s or s <= season) and kind_of(job) == kind_of(other)
                   and _same_company(job.company, other.company) and _same_places(job, other)
                   for other, c, s in kept):
            kept.append((job, core, season))
    return [job for job, _, _ in kept]


# --- chat finds -----------------------------------------------------------------------------

FIND_LIMITS = {"company": 100, "title": 200, "location": 200, "url": 600}  # characters
_NEVER_FROM = ("linkedin.com", "indeed.com")  # Compass reads neither site


def _check_url(url: str) -> None:
    if any(c.isspace() or not c.isprintable() for c in url):
        raise ValueError("url must not contain spaces or control characters")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        parts.port  # noqa: B018 - raises on a port that isn't a number
    except ValueError:
        raise ValueError("url is not a valid web address") from None
    if parts.scheme != "https" or "." not in host:
        raise ValueError("url must be a full https:// link to the posting")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain a user name or password")
    if any(host == site or host.endswith(f".{site}") for site in _NEVER_FROM):
        raise ValueError("LinkedIn and Indeed links aren't accepted")


def check_find(company: str, title: str, location: str, url: str, posted_date: str,
               now: datetime, hours: int = DEFAULT_HOURS) -> JobFind:
    """A listing a chat wants to log, checked. `now` is local. Raises ValueError saying what's
    wrong, without repeating what was sent."""
    fields = {"company": company, "title": title, "location": location, "url": url.strip()}
    for name, value in fields.items():
        if len(value) > FIND_LIMITS[name]:
            raise ValueError(f"{name} is longer than {FIND_LIMITS[name]} characters")
        if name != "url":  # one line of printable text
            fields[name] = _squash("".join(c if c.isprintable() else " " for c in value))
        if not fields[name]:
            raise ValueError(f"{name} is missing" + (' (use "Remote" for a remote role)'
                                                     if name == "location" else ""))
    _check_url(fields["url"])
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", posted_date.strip()):
        raise ValueError("posted_date must be the date the posting shows, as YYYY-MM-DD. "
                         "If it shows none, don't log it")
    try:
        day = date.fromisoformat(posted_date.strip())
    except ValueError:
        raise ValueError("posted_date is not a real date") from None
    if day > now.date():
        raise ValueError("posted_date is in the future")
    posted = datetime.combine(day, time(0), tzinfo=now.tzinfo)
    found = JobFind(**fields, posted_at=posted)
    if not _recent(find_to_job(found), now, hours):
        raise ValueError(f"too old: only postings from the last {hours} hours are logged")
    return found


def find_to_job(find: JobFind) -> Job:
    """The listing for a chat find. The same company, title and link give the same ID."""
    digest = hashlib.sha256(
        "\n".join((find.company, find.title, find.url)).encode()).hexdigest()[:16]
    return Job(id=f"job:chat:{digest}", source="chat", company=find.company, title=find.title,
               location=find.location, remote=bool(_REMOTE.search(find.location)), url=find.url,
               posted_at=find.posted_at, first_seen=find.found_at,
               flags=[NEW_GRAD] if title_kind(find.title) == NEW_GRAD else [])


def already_listed(job: Job, others: Sequence[Job]) -> bool:
    """True if `job` is, or merges with, any of `others`."""
    if any(other.id == job.id for other in others):
        return True
    return any(job.id in merged.ids and len(merged.ids) > 1
               for merged in dedupe([*others, job]))


# --- filtering ------------------------------------------------------------------------------

def _age(job: Job, now: datetime) -> timedelta | None:
    """How old the listing is. For a day-only date, whole calendar days."""
    if job.posted_at is None:
        return None
    local = job.posted_at.astimezone(now.tzinfo)
    if local.time() == time(0):
        return timedelta(days=max((now.date() - local.date()).days, 0))
    return now - job.posted_at


def _recent(job: Job, now: datetime, hours: int) -> bool:
    age = _age(job, now)
    if age is None:
        return False
    if job.posted_at.astimezone(now.tzinfo).time() == time(0):
        return age < timedelta(hours=hours)  # 48 h: today and yesterday
    return age <= timedelta(hours=hours)


def rejection(job: Job, profile: Profile, now: datetime,
              hours: int = DEFAULT_HOURS) -> Reason | None:
    """Why a listing is left out, or None if it's kept."""
    if not _recent(job, now, hours):
        return "age"
    place = location_of(job)
    if place != "us":
        return "location" if place == "foreign" else "unknown location"
    wanted = profile.on(now.date())  # what is searched for on this day
    if kind_of(job) not in wanted.kinds:
        return "kind"
    if kind_of(job) == "internship" and names_other_season(job.title, wanted.season, now.year):
        return "season"
    return None


def filter_jobs(jobs: Sequence[Job], profile: Profile, now: datetime,
                hours: int = DEFAULT_HOURS) -> list[Job]:
    """US (or US-remote), the kinds and season wanted that day, posted within `hours`. Newest
    first."""
    kept = [j for j in jobs if rejection(j, profile, now, hours) is None]
    return sorted(kept, key=lambda j: (-j.posted_at.timestamp(), j.company.lower(), j.title, j.id))


def group_by_age(jobs: Sequence[Job], now: datetime) -> dict[str, list[Job]]:
    """"last 24 hours" and "24–48 hours", plus "older" only if something is older still."""
    groups: dict[str, list[Job]] = {"last 24 hours": [], "24–48 hours": []}
    for job in jobs:
        age = _age(job, now)
        if age is None:
            continue
        day_only = job.posted_at.astimezone(now.tzinfo).time() == time(0)
        if (age < timedelta(days=1)) if day_only else (age <= timedelta(hours=24)):
            groups["last 24 hours"].append(job)
        elif _recent(job, now, 48):
            groups["24–48 hours"].append(job)
        else:
            groups.setdefault("older", []).append(job)
    return groups


# --- source stats ---------------------------------------------------------------------------

class SourceCount(NamedTuple):
    source: str
    found: int        # jobs this source had
    only: int         # of those, ones no other source had
    listed: int       # of those found, ones that reached a daily list
    only_listed: int  # of those listed, ones no other source had


class SourceStats(NamedTuple):
    sources: list[SourceCount]  # most jobs first
    jobs: int                   # after merging duplicates
    listed: int                 # of those, on a daily list
    undated: int                # left out: no posting date, so in no window


def source_stats(jobs: Sequence[Job], lists: Sequence[Internships], now: datetime,
                 days: int) -> SourceStats:
    """What each source added among jobs posted in the last `days` days.

    A job found by several sources counts for each, and is "only" for none. `lists` are the
    saved daily lists: a job is on one if any listing merged into it was picked.
    """
    picked = {i for found in lists for pick in found.picks for i in (pick.ids or [pick.id])}
    merged = dedupe(jobs)
    recent = [j for j in merged
              if j.posted_at is not None and _recent(j, now, days * 24)]
    on_list = [not picked.isdisjoint(j.ids) for j in recent]
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for job, listed in zip(recent, on_list):
        only = len(job.sources) == 1
        for source in job.sources:
            for column, counted in enumerate((True, only, listed, only and listed)):
                counts[source][column] += counted
    rows = sorted((SourceCount(source, *c) for source, c in counts.items()),
                  key=lambda r: (-r.found, r.source))
    return SourceStats(rows, len(recent), sum(on_list), sum(j.posted_at is None for j in merged))
