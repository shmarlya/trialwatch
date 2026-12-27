"""What people who checked trials by hand would call our result (ADR-011). A gold dataset's reviewers answered a
few questions of their own; the check asks more, and theirs follow from its answers. A reading, a file of this
folder with the name a dataset gives as its `requirements`, says how: which requirement of the check each part
follows from, and which label the parts give. So our result is compared with theirs and the model is asked
nothing twice.

A part follows from:
- `requirement`: a requirement of the set the reading reads (`requirements`), with every question it was asked
  as (one per primary end point, say). Yes when each is reported, in whole or in part; no when one is missing;
  open when one is undecided or none was left to answer. The reviewers read results summaries only, so an answer
  from a document read last (a study report) counts as what it was without that document;
- `label`: yes when the judgement has this label; no when the part named by `unless`, one before it, is yes;
  else open.
"""

import json
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from trialwatch.checks import requirements as requirement_sets
from trialwatch.checks.requirements import LabelRule

# What an answer (requirements.ITEM_ANSWERS) says of a part; one that does not apply says nothing
MEANS = {
    requirement_sets.REPORTED: True,
    requirement_sets.PARTLY_REPORTED: True,
    requirement_sets.MISSING: False,
    requirement_sets.UNDECIDED: None,
}


@dataclass(frozen=True)
class Reading:
    name: str
    title: str
    # the requirement set whose judgements it reads
    requirements: str
    # part -> what it follows from (see above)
    parts: dict[str, dict]
    labels: tuple[LabelRule, ...]
    # the key of every requirement of that set
    requirement_keys: frozenset[str]


@dataclass(frozen=True)
class ReadJudgement:
    """One of our judgements as the reviewers would have written it down."""

    parts: dict[str, bool | None]
    label: str


def names() -> list[str]:
    found = []
    for file in files("trialwatch.gold.readings").iterdir():
        if file.name.endswith(".json"):
            found.append(file.name.removesuffix(".json"))
    return sorted(found)


@cache
def load(name: str) -> Reading:
    """Read and check a reading, once; raises FileNotFoundError or ValueError."""
    if name not in names():
        raise FileNotFoundError(f"no reading {name!r} in gold/readings/")
    data = json.loads(files("trialwatch.gold.readings").joinpath(f"{name}.json").read_text())
    if data["name"] != name:
        raise ValueError(f"{name}.json says its name is {data['name']!r}: a reading's name is its file's name")
    requirement_set = requirement_sets.load(data["requirements"])
    keys = frozenset(requirement.key for requirement in requirement_set.requirements)
    given = [rule.name for rule in requirement_set.labels]
    parts_before = []
    for part, source in data["parts"].items():
        if "requirement" in source:
            if source["requirement"] not in keys:
                raise ValueError(f"{name}: {part!r} follows from an unknown requirement {source['requirement']!r}")
        elif source["label"] not in given:
            raise ValueError(f"{name}: {part!r} follows from an unknown label {source['label']!r}")
        elif source["unless"] not in parts_before:
            raise ValueError(f"{name}: {part!r} names {source['unless']!r}, which is no part before it")
        parts_before.append(part)
    requirement_sets.check_labels(name, data["labels"], parts_before, [])
    labels = requirement_sets.labels_from(data["labels"])
    return Reading(name, data["title"], data["requirements"], data["parts"], labels, keys)


def read(reading: Reading, label: str | None, trace: dict | None) -> ReadJudgement:
    """A judgement without an error, by its label and its rules' trace (question key -> its answer), as the
    reading's parts and label."""
    if trace is None:
        trace = {}
    parts: dict[str, bool | None] = {}
    for part, source in reading.parts.items():
        if "requirement" in source:
            parts[part] = _reported(_answers_to(reading, source["requirement"], trace))
        elif label == source["label"]:
            parts[part] = True
        elif parts[source["unless"]]:
            parts[part] = False
        else:
            parts[part] = None
    return ReadJudgement(parts, requirement_sets.label_for(reading.labels, parts))


def follows_from(reading: Reading, key: str) -> bool:
    """Whether one of the reading's parts follows from this question of the check."""
    for source in reading.parts.values():
        if "requirement" in source and _asked_as(reading, source["requirement"], key):
            return True
    return False


def _asked_as(reading: Reading, requirement: str, key: str) -> bool:
    """Whether a requirement was asked as this question: "D2:{id}" as D2:11, D2:12, … (D2:statistics is the
    question of another requirement)."""
    fixed, one_per_item, _ = requirement.partition("{")
    if one_per_item:
        return key.startswith(fixed) and key not in reading.requirement_keys
    return key == requirement


def _answers_to(reading: Reading, requirement: str, trace: dict) -> list[str]:
    answers = []
    for key, settled in trace.items():
        # a part's entry has no answer
        if "answer" in settled and _asked_as(reading, requirement, key):
            answers.append(settled.get("first_answer", settled["answer"]))
    return answers


def _reported(answers: list[str]) -> bool | None:
    said = [MEANS[answer] for answer in answers if answer in MEANS]
    if False in said:
        return False
    if not said or None in said:
        return None
    return True
