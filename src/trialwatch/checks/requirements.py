"""Requirement sets (ADR-004): what a trial must report, and how "enough" is decided, as data.

A requirement set is a JSON file in src/trialwatch/checks/requirement_sets/. It names the document
kinds to read and lists requirements. A requirement is one question, or one per item of the trial's
registered information (e.g. one per primary endpoint: "for_each": "primary_endpoints", with the
item's fields in its key and question templates). Each requirement names a rule type from the small
vocabulary below and the part of the judgement it counts towards. Parts combine into a label. A question
about something a trial may not have is "optional", and one that only makes sense with a registered item
is asked "only_with" it. A set whose parts are items a document must contain ("item_answers") gets one of
ITEM_ANSWERS for each part, instead of yes or no.

The code knows no registry, regulation or document type: those are in the files. The rule
vocabulary is generic:

- count_stated: a verified quote stating a count of people above or at zero, also as a table gives it
  ("Subjects enrolled 168") or in words ("Three patients"), or whose number stands next to the people it
  counts on the page ("Belgium: 36" under "Number of subjects enrolled") (dates, years, ages,
  doses and numbered labels such as "Table 2" are not counts);
- statement_present: a verified quote;
- numeric_result: a verified quote of kind numeric_result, or of a kind the set counts as reported
  (reported_kinds, e.g. a partial result: data for some of an endpoint's components); a verified quote of a "not reported" kind
  (the set's not_reported_kinds) seen in the whole document means not reported; one of a
  "left out" kind (left_out_kinds, e.g. a result of a stage of the trial that never started) takes the question
  out of the judgement: it counts neither for nor against the trial.

For every rule, "not found" means not reported only when the model read the whole document (every
page, each with readable text); otherwise it is undecided, for a person, never a guess. The model
may also answer "I don't know" to any question; that is undecided too, whatever it read.
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

RULE_TYPES = ("count_stated", "statement_present", "numeric_result")
# What a part is, in a set with item_answers. Partly reported: something the item asks for is missing, not
# all of it. Not applicable: only optional questions, and the document has nothing on them
REPORTED = "reported"
PARTLY_REPORTED = "partly reported"
MISSING = "missing"
NOT_APPLICABLE = "not applicable"
UNDECIDED = "undecided"
ITEM_ANSWERS = (REPORTED, PARTLY_REPORTED, MISSING, NOT_APPLICABLE, UNDECIDED)
# What a quote is evidence of (the model's answer, checks/ask.py). Requirement sets say which of these
# besides numeric_result count as reported (reported_kinds), which mean "not reported"
# (not_reported_kinds) and which leave a question out of the judgement (left_out_kinds):
# not_conducted is a result that could not exist, e.g. of a stage of the trial that never started;
# partial_result gives data for some of an endpoint's components only.
KINDS = ("numeric_result", "narrative_only", "chart_only", "redacted", "not_analysed", "not_conducted",
         "partial_result", "other")
INFERENCE_TYPES = ("nobody_enrolled_contradicted_by_count",)


@dataclass(frozen=True)
class Requirement:
    key: str
    part: str
    question: str
    rule: str
    guidance: str = ""
    search: tuple[str, ...] = ()
    # for one-per-item requirements: which list of the registered information, and the item field
    # whose text is searched for
    for_each: str | None = None
    search_from: str | None = None
    # asked only when this list of the registered information has an item
    only_with: str | None = None
    # about something a trial may not have: nothing found is not applicable, never missing
    optional: bool = False


# What a label means next to a gold label (gold/datasets.py): the results are not reported in full (an
# accusation), they are (clears the trial), or nothing is decided (open: left to a person, not counted)
LABEL_MEANINGS = ("accusation", "clears", "open")


@dataclass(frozen=True)
class LabelRule:
    """A label a judgement can get. The set's labels are tried in order: the first whose condition
    holds is the judgement's; the last has no condition."""

    name: str
    # one of LABEL_MEANINGS
    means: str
    # "any": a part named under `false` is False or one under `true` is True; "all": every one is so;
    # "zero": the count the requirement `count_of` asks for is stated, and is zero; None: always (the last label)
    when: str | None = None
    true: tuple[str, ...] = ()
    false: tuple[str, ...] = ()
    count_of: str | None = None


def meaning_of(labels: tuple[LabelRule, ...], name: str | None) -> str | None:
    """What a label means (LABEL_MEANINGS), or None for no label or one the set doesn't have."""
    for rule in labels:
        if rule.name == name:
            return rule.means
    return None


@dataclass(frozen=True)
class RequirementSet:
    name: str
    title: str
    description: str
    document_kinds: tuple[str, ...]
    # those of document_kinds that are read after the others, in parts, and only for what the others don't
    # report: an answer found there counts and says so, and finding nothing there changes nothing
    read_last: tuple[str, ...]
    not_reported_kinds: frozenset[str]
    # kinds besides numeric_result that settle a numeric_result question as reported
    reported_kinds: frozenset[str]
    # kinds that leave a numeric_result question out: it counts neither for nor against the trial
    left_out_kinds: frozenset[str]
    requirements: tuple[Requirement, ...]
    parts: dict
    inferences: tuple[dict, ...]
    labels: tuple[LabelRule, ...]
    # each part is an item of the document, answered with one of ITEM_ANSWERS instead of yes or no
    item_answers: bool
    # the file as read, and its sha256: stored with every run that uses it
    text: str
    sha256: bytes

    @property
    def read_first(self) -> tuple[str, ...]:
        """The document kinds a trial is judged on first: all but those of read_last."""
        return tuple(kind for kind in self.document_kinds if kind not in self.read_last)


@dataclass(frozen=True)
class Question:
    """One requirement as asked about one trial."""

    key: str
    part: str
    text: str
    rule: str
    guidance: str = ""
    search: tuple[str, ...] = ()
    # the registered item the question is about (e.g. the endpoint's text), if any
    item_text: str | None = None
    # about something a trial may not have (Requirement.optional)
    optional: bool = False


def set_names() -> list[str]:
    """Every requirement set file, by name, sorted."""
    names = []
    for set_file in files("trialwatch.checks.requirement_sets").iterdir():
        if set_file.name.endswith(".json"):
            names.append(set_file.name.removesuffix(".json"))
    return sorted(names)


def load(name: str) -> RequirementSet:
    """Read and check a requirement set; raises FileNotFoundError or ValueError. Only the files of
    checks/requirement_sets/ are sets: a name is never a path (it may come from a form)."""
    if name not in set_names():
        raise FileNotFoundError(f"no requirement set {name!r} in checks/requirement_sets/")
    set_file = files("trialwatch.checks.requirement_sets").joinpath(f"{name}.json")
    text = set_file.read_text()
    data = json.loads(text)
    requirements = []
    for entry in data["requirements"]:
        if entry["rule"] not in RULE_TYPES:
            raise ValueError(f"{name}: unknown rule {entry['rule']!r} (known: {', '.join(RULE_TYPES)})")
        if entry["part"] not in data["parts"]:
            raise ValueError(f"{name}: requirement {entry['key']!r} counts towards an unknown part {entry['part']!r}")
        search = []
        for word in entry.get("search", []):
            search.append(word)
        requirements.append(Requirement(
            key=entry["key"], part=entry["part"], question=entry["question"], rule=entry["rule"],
            guidance=entry.get("guidance", ""), search=tuple(search), for_each=entry.get("for_each"),
            search_from=entry.get("search_from"), only_with=entry.get("only_with"),
            optional=entry.get("optional", False),
        ))
    _check_set(name, data, requirements)
    inferences = []
    for inference in data.get("inferences", []):
        inferences.append(inference)
    kinds = []
    for kind in data["document_kinds"]:
        kinds.append(kind)
    return RequirementSet(
        name=data["name"], title=data["title"], description=data["description"], document_kinds=tuple(kinds),
        read_last=tuple(data.get("read_last", [])), not_reported_kinds=frozenset(data["not_reported_kinds"]),
        left_out_kinds=frozenset(data.get("left_out_kinds", [])),
        reported_kinds=frozenset(data.get("reported_kinds", [])),
        requirements=tuple(requirements),
        parts=data["parts"], inferences=tuple(inferences), labels=labels_from(data["labels"]),
        item_answers=data.get("item_answers", False), text=text,
        sha256=hashlib.sha256(text.encode()).digest(),
    )


def labels_from(entries: list[dict]) -> tuple[LabelRule, ...]:
    """The labels of a file (a requirement set's, or a gold reading's: gold/readings/), in their order."""
    labels = []
    for entry in entries:
        when = None
        condition = {}
        if "when_any" in entry:
            when = "any"
            condition = entry["when_any"]
        if "when_all" in entry:
            when = "all"
            condition = entry["when_all"]
        if "when_zero" in entry:
            when = "zero"
        labels.append(LabelRule(name=entry["name"], means=entry["means"], when=when,
                                true=tuple(condition.get("true", [])), false=tuple(condition.get("false", [])),
                                count_of=entry.get("when_zero")))
    return tuple(labels)


def _check_set(name: str, data: dict, requirements: list[Requirement]) -> None:
    """ValueError for what the rules would otherwise ignore silently: a set named unlike its file (runs
    and gold datasets find it by name), a way of combining a part's questions other than "all" (the
    only one the rules apply), a part or requirement a label condition or inference names that
    doesn't exist, and an answer kind that doesn't exist or would mean two things."""
    if data["name"] != name:
        raise ValueError(f"{name}.json says its name is {data['name']!r}: a set's name is its file's name")
    for part, settings in data["parts"].items():
        combine = settings.get("combine", "all")
        if combine != "all":
            raise ValueError(f"{name}: part {part!r} combines its questions by {combine!r}; only 'all' is supported")
    counts = []
    for requirement in requirements:
        if requirement.rule == "count_stated":
            counts.append(requirement.key)
    check_labels(name, data.get("labels", []), list(data["parts"]), counts)
    for kind in data.get("read_last", []):
        if kind not in data["document_kinds"]:
            raise ValueError(f"{name}: read_last names {kind!r}, which is not one of its document_kinds")
    if set(data.get("read_last", [])) == set(data["document_kinds"]):
        raise ValueError(f"{name}: read_last names every document kind, so nothing is read first")
    meanings = {"reported_kinds": "reported", "not_reported_kinds": "not reported", "left_out_kinds": "left out"}
    for field_name in meanings:
        for kind in data.get(field_name, []):
            if kind not in KINDS:
                raise ValueError(f"{name}: {field_name} names an unknown kind {kind!r} (known: {', '.join(KINDS)})")
    fields = list(meanings)
    for index, first in enumerate(fields):
        for second in fields[index + 1:]:
            both = set(data.get(first, [])) & set(data.get(second, []))
            if both:
                raise ValueError(f"{name}: {', '.join(sorted(both))} can't mean both {meanings[first]} and "
                                 f"{meanings[second]}")
    fixed_keys = []
    for requirement in requirements:
        if requirement.for_each is None:
            fixed_keys.append(requirement.key)
    for inference in data.get("inferences", []):
        if inference["type"] not in INFERENCE_TYPES:
            raise ValueError(f"{name}: unknown inference {inference['type']!r}")
        if inference["part"] not in data["parts"]:
            raise ValueError(f"{name}: inference names an unknown part {inference['part']!r}")
        if inference["count_requirement"] not in fixed_keys:
            raise ValueError(f"{name}: inference names an unknown requirement {inference['count_requirement']!r}")
    if data.get("item_answers", False) and data.get("inferences", []):
        raise ValueError(f"{name}: a set with item_answers can't have inferences: they settle a yes or no")


# --- questions ---------------------------------------------------------------------------------

def _filled(template: str, item: dict) -> str:
    """A template with {field} replaced by the item's values (missing fields stay as they are)."""
    filled = template
    for name, value in item.items():
        filled = filled.replace("{" + name + "}", str(value))
    return filled


def _item_order(item: dict) -> tuple[int, str]:
    """Items in their registered order (by number; missing counts as 0), then by id."""
    number = item.get("number")
    if not isinstance(number, int):
        number = 0
    return (number, str(item.get("id")))


def _registered_items(registered: dict, listed_as: str) -> list[dict]:
    """One list of the trial's registered information, e.g. its primary endpoints, in their order."""
    items = registered.get(listed_as)
    if not isinstance(items, list):
        return []
    usable = []
    for item in items:
        if isinstance(item, dict):
            usable.append(item)
    return sorted(usable, key=_item_order)


def questions_for(requirement_set: RequirementSet, registered: dict) -> list[Question]:
    """The questions for one trial: each fixed requirement once (one that is asked only with a registered
    item, when the trial has such an item), each one-per-item requirement once for every item of the
    trial's registered information (e.g. every primary endpoint)."""
    questions = []
    for requirement in requirement_set.requirements:
        if requirement.only_with is not None and not _registered_items(registered, requirement.only_with):
            continue
        if requirement.for_each is None:
            questions.append(Question(requirement.key, requirement.part, requirement.question, requirement.rule,
                                      requirement.guidance, requirement.search, optional=requirement.optional))
            continue
        for item in _registered_items(registered, requirement.for_each):
            # collapse the registry's line breaks and repeated spaces into single spaces
            cleaned = {}
            for name, value in item.items():
                if isinstance(value, str):
                    cleaned[name] = " ".join(value.split())
                else:
                    cleaned[name] = value
            item_text = None
            if requirement.search_from:
                item_text = cleaned.get(requirement.search_from)
            questions.append(Question(_filled(requirement.key, cleaned), requirement.part,
                                      _filled(requirement.question, cleaned), requirement.rule,
                                      _filled(requirement.guidance, cleaned), requirement.search, item_text,
                                      requirement.optional))
    return questions


# --- rules -------------------------------------------------------------------------------------

MONTHS = ("jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|janvier|février|mars|avril|mai|juin|juillet|août|"
          "januar|februar|märz|juni|juli|oktober|dezember|enero|febrero|marzo|abril|mayo|junio|julio|agosto|"
          "gennaio|febbraio|aprile|maggio|giugno|luglio")
# Numbers in a quote that are not counts of people: dates, years, ages, doses and numbered labels
NOT_A_COUNT = (
    re.compile(r"\b\d{1,4}[./-]\d{1,2}[./-]\d{1,4}\b"),
    re.compile(rf"\b\d{{1,2}}(?:\.?\s+|-)(?:{MONTHS})\w*(?:\.?\s+|-)\d{{2,4}}\b", re.IGNORECASE),
    re.compile(rf"\b(?:{MONTHS})\w*\.?\s+\d{{1,2}},?\s+\d{{4}}\b", re.IGNORECASE),
    # a year, unless it is followed by the people it counts ("2014 patients")
    re.compile(r"\b(?:19|20)\d{2}\b(?!\s*(?:participants|patients|subjects|persons|people|volunteers|children|"
               r"adults|women|men|infants))", re.IGNORECASE),
    # "study 301" is a study's name, but "Patients included in study 50" counts them
    re.compile(r"\b(?:table|figure|fig|section|part|phase|week|day|month|visit|cycle|cohort|arm|page|version|"
               r"(?<!included in )study|protocol|amendment|appendix|listing|step|stage|grade|level)\.?\s*[a-z]?\d+(?:[.-]\d+)*",
               re.IGNORECASE),
    re.compile(r"[<>≤≥]=?\s*\d+(?:[.,]\d+)?\s*(?:years?|yrs?|y)\b", re.IGNORECASE),
    # a range of ages or other measures: "18-64 years", "2 to 11 years"
    re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:[-–]|to)\s*\d+(?:[.,]\d+)?\s*(?:years?|yrs?|months?|weeks?|days?|hours?|mg|kg|ml)\b",
               re.IGNORECASE),
    re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:years?|yrs?|months?|weeks?|days?|hours?|mg|kg|ml|%)", re.IGNORECASE),
)


# Identifiers and codes are never counts: trial register numbers (2015-001234-56, NCT01234567,
# ISRCTN12345678), protocol and product codes such as ABC-123 or D7000C00001, labels such as Q1
IDENTIFIERS = (
    re.compile(r"\b\d{4}-\d{6}-\d{2}(?:-\d{2})?\b"),
    re.compile(r"\b(?:NCT|ISRCTN)\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b[^\W\d_]+[-_/]?\d+[\w-]*"),
)
# The people a count counts, or the verb or noun that says they were counted. Results documents come in
# the languages of the EU: English, and the words for participants, patients and subjects in the most
# common others (French, Spanish, Portuguese, Italian, German, Dutch, Danish, Swedish, Polish)
PEOPLE = (r"(?:participants?|subjects?|patients?|people|persons?|volunteers?|children|adults?|women|men|infants?|"
          r"individuals|enrolled|enrol(?:l)?ment|randomi[sz]ed|personnes|volontaires|vrijwilligers|"
          r"participantes?|pacientes?|sujetos?|sujets?|patientes?|partecipanti|pazienti|soggetti|"
          r"teilnehmer(?:innen)?|patienten|probanden|deelnemers|pati[eë]nten|proefpersonen|deltagere|deltagare|"
          r"patienter|fors[oø]gspersoner|uczestnik[oó]w|pacjent[oó]w)")
NUMBER = r"(\d{1,3}(?:,\d{3})+|\d+)"
# "168 patients", "12 healthy adult volunteers", "20 healthy female and male participants", "0 subjects"
COUNT_BEFORE_PEOPLE = re.compile(rf"(?<![\w.,]){NUMBER}\)?\s+(?:[^\W\d_]+[\s-]+){{0,4}}?{PEOPLE}\b",
                                 re.IGNORECASE)
# "n = 168", "(N=12)", and a table's "n (%) 92 (100%)"
COUNT_AFTER_N = re.compile(rf"\b[nN]\s*(?:=|\(\s*%\s*\))\s*{NUMBER}")
# What a results table writes before a count of people, without naming them: "Analysed: 40", "Exposed in
# phase 1a: 21", "Actual number included worldwide 517", "Full Analysis Set 14", "Total: worldwide 31", and
# participant flow tables ("Started 149 148", "Entered: 15")
COUNT_LABEL = (r"(?:analy[sz]ed|treated|exposed|included|recruited|dosed|started|entered|analysis\s+set|"
               r"safety\s+set|worldwide)")
# A count after the people it counts, as tables in results summaries give it, with or without a colon:
# "Number of subjects enrolled: 168", "Subjects enrolled 168", "Actual enrolment: 166", "Patients
# treated, n 23". Not a number that ends in a unit, a decimal or a percentage.
COUNT_AFTER_LABEL = re.compile(rf"\b(?:{PEOPLE}|{COUNT_LABEL})\b(?P<gap>[^.\d:;]{{0,60}}?):?\s*{NUMBER}(?![.,]\d|\s*(?:%|mg|kg))",
                               re.IGNORECASE)
# Words between the people and a number that make the number something else than how many they are:
# an age, a threshold, a group or place, a measurement ("patients aged 18", "participants with 2 prior
# lines", "subjects at site 3")
NOT_A_LABEL = re.compile(r"\b(?:aged?|older|younger|over|under|above|below|than|between|from|least|with|who|"
                         r"weigh\w*|per|each|every|at|had|having|received|receiving)\b", re.IGNORECASE)
# A whole number on its own: no part of a decimal, a percentage or a code
BARE_NUMBER = re.compile(r"(?<![\w.,/-])(?:\d{1,3}(?:,\d{3})+|\d+)(?![\w/-]|[.,]\d|\s*%)")
# How many words before such a number are looked at for one of NOT_A_LABEL ("aged 18 to 65")
WORDS_BEFORE_A_COUNT = 3
NUMBER_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
                "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
                "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
TENS = NUMBER_WORDS[20:]
UNITS = NUMBER_WORDS[1:10]
# A number written as a word, right before the people it counts ("Three patients", "twenty healthy
# volunteers", "Seventy-seven subjects"), not "no one" and not "one of the patients"
NUMBER_WORD = re.compile(rf"(?<!\bno\s)\b(?:({'|'.join(TENS)})[-\s]({'|'.join(UNITS)})|({'|'.join(NUMBER_WORDS)}))\b"
                         rf"(?=\s+(?:(?!of\b)[^\W\d_]+[\s-]+){{0,3}}?"
                         rf"{PEOPLE}\b)", re.IGNORECASE)


# How a summary says in words that nobody took part. Each pattern names the trial's people, or the trial, and
# what did not happen, so "no patients withdrew" is none of them; and nothing after it may narrow it down to a
# country, a phase or some of the people ("the study was not initiated in Poland")
_TOOK_PART = (r"(?:enrol(?:l)?ed|included|recruited|randomi[sz]ed|screened|treated|dosed|exposed|analy[sz]ed|"
              r"entered|started|participated)")
_TOOK_PART_LIST = rf"{_TOOK_PART}(?:\s*(?:/|,|\bor\b|\band\b)\s*{_TOOK_PART})*"
_ENDED = r"(?:terminated|terminat(?:ed|ion)\)|ended|stopped|closed|cancell?ed|withdrawn|discontinued|halted)"
_ANYBODY = rf"(?:any|a\s+single)\s+(?:(?:study|trial)\s+)?{PEOPLE}"
# A trial's name ("the Rabiskimm trial"): a word with a capital letter that names neither a part nor a place
_NAME = (r"(?!(?:phase|part|stage|cohort|extension|expansion|follow|open|sub|main|pilot|adult|pa?ediatric|"
         r"EU|EEA|UK|US|greek|slovak|\w+(?:an|ish|ch|ese|ic))\b)(?-i:[A-Z])[\w-]+")
_WHOLE_TRIAL = (r"\b(?:\s+(?:in|into|to|on|under)\s+(?:the|this|our)\s+(?:clinical\s+)?(?:trial|study)(?:\s+protocol)?)?"
                r"(?:\s+(?:in\s+the\s+(?:EU|European\s+Union)\s+or\s+)?in\s+any\s+(?:participating\s+)?country)?"
                r"(?=\s*(?:$|[.,;:)–—-]|nor\b|and,?\s+(?:no|therefore|thus|consequently)\b|because\b|due\s+to\b|"
                r"as\s+(?:the|a|no|it|there)\b|(?:before|prior\s+to)\s+(?:the\s+)?(?:end|termination|closure)\b))")
NOBODY_TOOK_PART = (
    # "No participants were enrolled", "no participants were screened or enrolled"
    re.compile(rf"\bno\s+{PEOPLE}\s+(?:was|were|has\s+been|have\s+been|had\s+been|could\s+be)\s+"
               rf"(?:ever\s+|yet\s+|actually\s+)?{_TOOK_PART_LIST}{_WHOLE_TRIAL}", re.IGNORECASE),
    # "No patients included/analysed."; not "no patients included in the study died"
    re.compile(rf"\bno\s+{PEOPLE}\s+{_TOOK_PART_LIST}{_WHOLE_TRIAL}", re.IGNORECASE),
    # "nobody was enrolled", "none were included"
    re.compile(rf"\b(?:nobody|no[\s-]one|none)\s+(?:was|were)\s+{_TOOK_PART_LIST}{_WHOLE_TRIAL}", re.IGNORECASE),
    # "the study did not enroll any patients", "did not proceed to enroll any participants"
    re.compile(rf"\bnot\s+(?:proceed\s+to\s+)?(?:enrol(?:l)?|include|recruit|randomi[sz]e|treat)(?:e?d)?\s+"
               rf"{_ANYBODY}{_WHOLE_TRIAL}", re.IGNORECASE),
    # "terminated without enrolling any subjects"
    re.compile(rf"\b{_ENDED}\s+without\s+(?:enrol(?:l)?|includ|recruit|randomi[sz]|treat)ing\s+"
               rf"{_ANYBODY}{_WHOLE_TRIAL}", re.IGNORECASE),
    # "cancelled prior to enrollment of any study subjects"
    re.compile(rf"\b{_ENDED}[^.;]{{0,60}}\b(?:before|prior\s+to)\s+(?:the\s+)?"
               rf"(?:inclusion|enrol(?:l)?ment|recruitment)\s+of\s+{_ANYBODY}{_WHOLE_TRIAL}", re.IGNORECASE),
    # "terminated prior to any patients being enrolled", "ended (early termination) before any inclusion"
    re.compile(rf"\b{_ENDED}[^.;]{{0,60}}\b(?:before|prior\s+to)\s+(?:the\s+)?(?:any|first)\s+"
               rf"(?:{PEOPLE}\s+(?:was|were|being|had\s+been|could\s+be)\s+{_TOOK_PART_LIST}|"
               rf"(?:inclusions?|enrol(?:l)?ments?|recruitment)(?:\s+(?:has|had|have)\s+been\s+\w+)?){_WHOLE_TRIAL}",
               re.IGNORECASE),
    # "the trial could never be started", "the study was finally not initiated", "the Rabiskimm trial was never
    # started"; not "Part 2 of the study was not initiated"
    re.compile(rf"(?:^|(?<!of )\b(?:the|this|our)\s+)(?:clinical\s+|{_NAME}\s+)?(?:trial|study)\s+"
               r"(?:could\s+never\s+be|was\s+(?:finally\s+)?(?:never|not)|has\s+never\s+been|never|did\s+not)\s+"
               rf"(?:start(?:ed)?|initiated|begun|begin){_WHOLE_TRIAL}", re.IGNORECASE),
    # "was cancelled before it started"
    re.compile(rf"\b{_ENDED}\s+before\s+(?:it|the\s+(?:trial|study))\s+(?:was\s+|had\s+|even\s+)?"
               rf"(?:started|began|initiated){_WHOLE_TRIAL}", re.IGNORECASE),
)


def _number_of(word: str) -> int:
    index = NUMBER_WORDS.index(word.lower())
    if index <= 20:
        return index
    return (index - 18) * 10


def _number_for_words(found: re.Match) -> str:
    """The digits of "three", "twenty" or "seventy-seven"."""
    if found.group(1):
        return str(_number_of(found.group(1)) + _number_of(found.group(2)))
    return str(_number_of(found.group(3)))


def _digits_for_words(text: str) -> str:
    return NUMBER_WORD.sub(_number_for_words, text)


def _possible_counts(text: str) -> str:
    """The text with number words as digits, and what is never a count (dates, years, ages, doses, numbered
    labels, identifiers) blanked out."""
    remaining = _digits_for_words(text)
    for pattern in NOT_A_COUNT + IDENTIFIERS:
        remaining = pattern.sub(lambda found: " " * len(found.group(0)), remaining)
    return remaining


def participant_numbers(text: str) -> list[int]:
    """The counts of people a quote states: a number tied to people ("168 patients", "Three patients",
    "n = 168", "Number of subjects enrolled: 168", "Subjects enrolled 168"). Dates, years, ages, doses,
    numbered labels ("Table 2", "Week 12") and identifiers are taken out first, and a number on its own
    never counts: "aged 18 to 65" states no count. Each number is counted once, however many patterns
    find it."""
    remaining = _possible_counts(text)
    by_position: dict[int, int] = {}
    # each pattern with the group that holds its number
    for pattern, group in ((COUNT_BEFORE_PEOPLE, 1), (COUNT_AFTER_N, 1), (COUNT_AFTER_LABEL, 2)):
        for found in pattern.finditer(remaining):
            if pattern is COUNT_AFTER_LABEL and NOT_A_LABEL.search(found.group("gap")):
                continue
            by_position[found.start(group)] = int(found.group(group).replace(",", ""))
    numbers = []
    for position in sorted(by_position):
        numbers.append(by_position[position])
    return numbers


def numbers_next_to_people(quote: str, around: str) -> list[int]:
    """The whole numbers of a quote that doesn't name the people it counts, when the page does right before
    or after it (`around`, checks/verify.py text_around): "Belgium: 36" under "Number of subjects enrolled",
    "903 received the study treatment" after "913 participants were screened". Not a number after a word
    that makes it something else ("aged 54")."""
    if not re.search(rf"\b{PEOPLE}\b", around, re.IGNORECASE):
        return []
    remaining = _possible_counts(quote)
    numbers = []
    for found in BARE_NUMBER.finditer(remaining):
        words_before = remaining[: found.start()].split()[-WORDS_BEFORE_A_COUNT:]
        if not NOT_A_LABEL.search(" ".join(words_before)):
            numbers.append(int(found.group(0).replace(",", "")))
    return numbers


def says_nobody_took_part(quote: str) -> bool:
    return any(pattern.search(quote) for pattern in NOBODY_TOOK_PART)


def counts_of_people(item: Any) -> list[int]:
    """The counts of people a verified quote states: by itself, zero when it says in words that nobody took
    part, or as a number with the people around it on the page, when the model gave it as a number (kind
    numeric_result)."""
    numbers = participant_numbers(item.quote)
    if not numbers and says_nobody_took_part(item.quote):
        return [0]
    if not numbers and item.kind == "numeric_result":
        numbers = numbers_next_to_people(item.quote, item.around)
    return numbers


# Added to the rule of an answer whose words the page's text lacks, and both the model and OCR read from its
# picture (checks/second_try.py)
FROM_PICTURE = ", read from the page's picture"
# Added to the rule of an answer found in the documents read last and not in the others, with their kind
# (RequirementSet.read_last): ", found only in a study report"
ONLY_IN = ", found only in a "


def only_in(rule: str) -> str | None:
    """The kind of document an answer was found in alone, in words ("study report"), from its rule; None when
    the documents read first have it."""
    kind = rule.partition(ONLY_IN)[2]
    if not kind:
        return None
    return kind


def settle(trace: dict[str, dict], key: str, value: bool | None, rule: str) -> bool | None:
    """Record in the trace which rule gave `key` its value, and return the value."""
    trace[key] = {"value": value, "rule": rule}
    return value


def is_left_out(requirement_set: RequirementSet, question: Question, item: Any) -> bool:
    """Whether a question's verified answer takes it out of the judgement: a result that could not exist,
    e.g. of a stage of the trial that never started, is neither reported nor missing."""
    if item is None or not item.found or not item.verified:
        return False
    return question.rule == "numeric_result" and item.kind in requirement_set.left_out_kinds


def settle_question(requirement_set: RequirementSet, question: Question, item: Any,
                    trace: dict[str, dict]) -> bool | None:
    """The value of one question under its rule. `item` is its evidence (found: True, False or None
    for "I don't know"; verified, kind, quote, around, whole, from_picture, only_in) or None when the model
    gave no answer."""
    value = _settled_by_rule(requirement_set, question, item, trace)
    if item is not None and item.from_picture:
        trace[question.key]["rule"] += FROM_PICTURE
    if item is not None and item.only_in is not None:
        trace[question.key]["rule"] += ONLY_IN + item.only_in.replace("-", " ")
    return value


def _settled_by_rule(requirement_set: RequirementSet, question: Question, item: Any,
                     trace: dict[str, dict]) -> bool | None:
    key = question.key
    if item is None:
        return settle(trace, key, None, "no answer")
    if item.found and item.verified:
        if question.rule == "count_stated":
            if counts_of_people(item):
                return settle(trace, key, True, "verified quote with a count")
            return settle(trace, key, None, "verified quote without a count")
        if question.rule == "statement_present":
            return settle(trace, key, True, "verified quote")
        if item.kind == "numeric_result":
            return settle(trace, key, True, "verified numeric result")
        if item.kind in requirement_set.reported_kinds:
            # e.g. a partial result: some of the endpoint's components have data, as reviewers count it
            return settle(trace, key, True, f"verified {item.kind}: counted as reported")
        if is_left_out(requirement_set, question, item):
            return settle(trace, key, None, f"verified {item.kind}: left out")
        if item.kind in requirement_set.not_reported_kinds:
            # the numeric result may be on a page the model was not shown (a retrieval miss)
            if item.whole:
                return settle(trace, key, False, f"verified {item.kind}")
            return settle(trace, key, None, f"verified {item.kind} in the retrieved pages only")
        return settle(trace, key, None, f"verified {item.kind}")
    if item.found is None:
        # "I don't know" is an answer of its own: for a person, never read as "not reported"
        return settle(trace, key, None, "the model doesn't know")
    if item.found:
        return settle(trace, key, None, item.rejected)
    # "not found" only means "not reported" if the model read every page (else a retrieval miss)
    if item.whole and question.optional:
        return settle(trace, key, True, "not applicable: nothing found in the whole document")
    if item.whole:
        return settle(trace, key, False, "not found in the whole document")
    return settle(trace, key, None, "not found in the retrieved pages")


def _combined(values: list[bool | None], empty_rule: str) -> tuple[bool | None, str]:
    """All of a part's questions: False if any is False, True if all are True, else None."""
    if not values:
        return None, empty_rule
    for value in values:
        if value is False:
            return False, "a requirement is not reported"
    for value in values:
        if value is not True:
            return None, "a requirement is undecided"
    return True, "every requirement reported"


def _answer_to(value: bool | None, item: Any) -> str:
    """What a question of a set with item_answers comes to, from its value and evidence."""
    if value is None:
        return UNDECIDED
    if value is False:
        if item.verified and item.kind == "partial_result":
            return PARTLY_REPORTED
        return MISSING
    if item.found:
        return REPORTED
    # an optional question, with nothing found
    return NOT_APPLICABLE


def _item_answer(answers: list[str], optional: bool) -> str:
    """What a part of a set with item_answers comes to, from its questions' answers; `optional`: a trial may
    have none of what it asks about (e.g. no secondary endpoint)."""
    if not answers and not optional:
        return UNDECIDED
    asked_of_it = []
    for answer in answers:
        if answer != NOT_APPLICABLE:
            asked_of_it.append(answer)
    if not asked_of_it:
        return NOT_APPLICABLE
    if asked_of_it.count(MISSING) == len(asked_of_it):
        return MISSING
    for answer in (PARTLY_REPORTED, MISSING):
        if answer in asked_of_it:
            return PARTLY_REPORTED
    if UNDECIDED in asked_of_it:
        return UNDECIDED
    return REPORTED


def check_labels(name: str, labels: list[dict], parts: list[str], counts: list[str]) -> None:
    """ValueError unless a file's labels are ordered conditions on its parts, each with a meaning, names
    once, and a last label with no condition (so every judgement gets one); `counts`: the requirements that ask
    for a count of people."""
    if not labels:
        raise ValueError(f"{name}: no labels")
    names = []
    for position, entry in enumerate(labels, start=1):
        if entry.get("means") not in LABEL_MEANINGS:
            raise ValueError(f"{name}: label {entry.get('name')!r} means {entry.get('means')!r}; "
                             f"a label means one of {', '.join(LABEL_MEANINGS)}")
        if entry["name"] in names:
            raise ValueError(f"{name}: label {entry['name']!r} is named twice")
        names.append(entry["name"])
        conditions = [key for key in ("when_any", "when_all", "when_zero") if key in entry]
        last = position == len(labels)
        if last and conditions:
            raise ValueError(f"{name}: the last label, {entry['name']!r}, must have no condition (it is the default)")
        if not last and len(conditions) != 1:
            raise ValueError(f"{name}: label {entry['name']!r} needs one condition, when_any, when_all or when_zero")
        if "when_zero" in entry:
            if entry["when_zero"] not in counts:
                raise ValueError(f"{name}: label {entry['name']!r} needs a count_stated requirement, not "
                                 f"{entry['when_zero']!r}")
            continue
        for key in conditions:
            for value in ("true", "false"):
                for part in entry[key].get(value, []):
                    if part not in parts:
                        raise ValueError(f"{name}: label {entry['name']!r} names an unknown part {part!r}")


def _any_holds(parts: dict[str, bool | None], rule: LabelRule) -> bool:
    """Any part named under `false` is False, or any named under `true` is True."""
    for part in rule.false:
        if parts.get(part) is False:
            return True
    for part in rule.true:
        if parts.get(part) is True:
            return True
    return False


def _all_hold(parts: dict[str, bool | None], rule: LabelRule) -> bool:
    """Every part named under `true` is True and every one named under `false` is False."""
    for part in rule.true:
        if parts.get(part) is not True:
            return False
    for part in rule.false:
        if parts.get(part) is not False:
            return False
    return True


def _stated_as_zero(questions: list[Question], evidence: dict[str, Any]) -> list[str]:
    """The questions for a count of people whose verified quote states zero and no other count. Zero in words
    ("In Part 2 no participants were enrolled") may be about a part of the trial, so it needs that no other
    verified quote counts people who took part."""
    found = []
    for question in questions:
        item = evidence.get(question.key)
        if question.rule != "count_stated" or item is None or not item.found or not item.verified:
            continue
        counts = counts_of_people(item)
        if not counts or max(counts) > 0:
            continue
        if participant_numbers(item.quote) or not _people_took_part(questions, evidence):
            found.append(question.key)
    return found


def _people_took_part(questions: list[Question], evidence: dict[str, Any]) -> bool:
    """Whether a verified quote counts people above zero, other than people who were screened."""
    for question in questions:
        item = evidence.get(question.key)
        if item is None or not item.found or not item.verified or "screen" in item.quote.lower():
            continue
        if question.rule in ("count_stated", "numeric_result") and max(counts_of_people(item), default=0) > 0:
            return True
    return False


def label_for(labels: Sequence[LabelRule], parts: dict[str, bool | None], zero_counts: Sequence[str] = ()) -> str:
    """The first of the labels whose condition holds (the last one has none): on the parts, or on the
    questions whose count of people is zero (`zero_counts`)."""
    for rule in labels:
        if rule.when is None:
            return rule.name
        if rule.when == "any" and _any_holds(parts, rule):
            return rule.name
        if rule.when == "all" and _all_hold(parts, rule):
            return rule.name
        if rule.when == "zero" and rule.count_of in zero_counts:
            return rule.name
    raise ValueError("no label applies: the last label must have no condition")


def judge(requirement_set: RequirementSet, questions: list[Question], evidence: dict[str, Any]
          ) -> tuple[dict, dict]:
    """(parts and label, trace) for one trial: each question under its rule, parts combined, the
    set's inferences applied, then the label. In a set with item_answers a part is one of ITEM_ANSWERS."""
    trace: dict[str, dict] = {}
    values_by_part: dict[str, list] = {}
    answers_by_part: dict[str, list[str]] = {}
    for part in requirement_set.parts:
        values_by_part[part] = []
        answers_by_part[part] = []
    for question in questions:
        item = evidence.get(question.key)
        value = settle_question(requirement_set, question, item, trace)
        if is_left_out(requirement_set, question, item):
            answer = NOT_APPLICABLE
        else:
            answer = _answer_to(value, item)
            values_by_part[question.part].append(value)
        answers_by_part[question.part].append(answer)
        if requirement_set.item_answers:
            # which fact of the item is missing, for the trial's page
            trace[question.key]["answer"] = answer
    parts: dict[str, bool | None] = {}
    for part, settings in requirement_set.parts.items():
        values = values_by_part[part]
        # a part with one question takes that question's value and rule
        if len(values) == 1 and part in trace:
            parts[part] = values[0]
            continue
        empty_rule = settings.get("empty", "no answer")
        if answers_by_part[part]:
            empty_rule = "every requirement left out"
        value, rule = _combined(values, empty_rule)
        item_answer = _item_answer(answers_by_part[part], settings.get("optional", False))
        if requirement_set.item_answers and item_answer == NOT_APPLICABLE:
            # nothing the trial could report, so nothing is missing
            value = True
        parts[part] = settle(trace, _part_key(part, questions), value, rule)
    for inference in requirement_set.inferences:
        if inference["type"] == "nobody_enrolled_contradicted_by_count":
            _nobody_enrolled_contradicted(inference, parts, evidence, trace, questions)
    label = label_for(requirement_set.labels, parts, _stated_as_zero(questions, evidence))
    if requirement_set.item_answers:
        item_answers = {}
        for part, settings in requirement_set.parts.items():
            item_answers[part] = _item_answer(answers_by_part[part], settings.get("optional", False))
        return {"parts": item_answers, "label": label}, trace
    return {"parts": parts, "label": label}, trace


def none_reported(requirement_set: RequirementSet, questions: list[Question]) -> tuple[dict, dict]:
    """(parts and label, trace) of a trial nothing of which could be read: every part counts as not reported,
    also one a trial may lack (ADR-012)."""
    trace: dict[str, dict] = {}
    for question in questions:
        settle(trace, question.key, False, "the trial could not be read")
        if requirement_set.item_answers:
            trace[question.key]["answer"] = MISSING
    values: dict[str, bool | None] = dict.fromkeys(requirement_set.parts, False)
    label = label_for(requirement_set.labels, values)
    if requirement_set.item_answers:
        return {"parts": dict.fromkeys(requirement_set.parts, MISSING), "label": label}, trace
    return {"parts": values, "label": label}, trace


def _part_key(part: str, questions: list[Question]) -> str:
    """The trace key of a part: its name, or "part:<name>" when a question has the same key, so a part
    settled by an inference never hides what its question's own rule said."""
    for question in questions:
        if question.key == part:
            return f"part:{part}"
    return part


def _nobody_enrolled_contradicted(inference: dict, parts: dict[str, bool | None], evidence: dict[str, Any],
                                  trace: dict[str, dict], questions: list[Question]) -> None:
    """A trial that reports a count of people above zero did enrol someone: "nobody enrolled" is then
    False when nothing settled it, and undecided (for a person) when a quote said it was True."""
    count_key = inference["count_requirement"]
    part = inference["part"]
    trace_key = _part_key(part, questions)
    count_item = evidence.get(count_key)
    if trace.get(count_key, {}).get("value") is not True or count_item is None:
        return
    if not any(number > 0 for number in counts_of_people(count_item)):
        return
    if parts.get(part) is None:
        parts[part] = settle(trace, trace_key, False, f"{count_key} reported with a count above zero")
    elif parts.get(part) is True:
        # e.g. "No participants were enrolled in Phase 3" in a trial that enrolled 168 in Phase 2
        parts[part] = settle(trace, trace_key, None, f"verified quote conflicts with {count_key} above zero")
