"""How the evidence check runs, as data: a JSON file per named setup in checks/configs/, the same rule
ADR-004 set for prompts and requirement sets. A setup names the prompt and the requirement set, the
model and how hard it thinks, and how documents reach the model (their page text, searched per
question, or each PDF whole).

These are settings you choose once and keep, so runs judged with them can be compared; a person
starting a check picks a setup by name and nothing else. A lab run that tries other settings is
another file. Nothing is versioned before production: one current text per file, and every run
records the values it used (checks.run: model, effort, prompt, requirements, params with the setup's
name), so editing a file never changes what an earlier run says.
"""

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from trialwatch.checks.prompts import prompt_names
from trialwatch.checks.requirements import set_names

# How documents reach the model: their page text (searched per question, asked again with every page
# when needed), or their files sent whole (the model also reads scanned pages and charts)
METHODS = ("text", "files")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# How a job sends the model's calls: in Message Batches, at half price, answered within 24 hours
# (ADR-009); or directly, at list price, answered at once. A job may ask for the other (its params' mode)
MODES = ("batch", "direct")
# The setup a check uses unless another is chosen
DEFAULT = "default"
# The setup that asks for the 24 items of Annex IV; the weekly refresh runs it after the default one
ITEMS = "annex-iv"
# Every field a setup file must have, with its type
FIELDS = {
    "description": str,
    "model": str,
    "effort": str,
    "method": str,
    "prompt": str,
    "requirements": str,
    "max_tokens": int,
    "fallbacks": bool,
    "whole_pages": int,
    "top_k": int,
    "max_text_chars": int,
    "unreadable_pages_allowed": int,
    "widen_top_k": int,
    "widen_max_chars": int,
    "second_try_pages": int,
    "mode": str,
    "document_weights": list,
}
# The fields of one document_weights rule: a regular expression its title must match (case ignored),
# optionally the document kind it is for, and the weight its pages' search rank is multiplied by
WEIGHT_FIELDS = ("title", "kind", "weight")


@dataclass(frozen=True)
class DocumentWeight:
    """One rule of a setup's document_weights: documents whose title matches `title` (and whose kind is
    `kind`, when given) have their pages' search rank multiplied by `weight`."""

    title: str
    weight: float
    kind: str | None = None

    def matches(self, kind: str, title: str) -> bool:
        if self.kind is not None and self.kind != kind:
            return False
        return re.search(self.title, title, re.IGNORECASE) is not None


@dataclass(frozen=True)
class Settings:
    # the setup's name: its file in checks/configs/, without .json
    config: str
    # what it is for, in a few words (shown where a setup is chosen)
    description: str
    model: str
    effort: str
    # text | files: see METHODS
    method: str
    # the system prompt: a file in checks/prompts/
    prompt: str
    # what must be reported and how "enough" is decided: a file in checks/requirement_sets/
    requirements: str
    max_tokens: int
    # on a safety refusal the API may answer with another model (not for Haiku models)
    fallbacks: bool
    # documents with at most this many pages in total are sent whole (text method)
    whole_pages: int
    # pages per question from the full-text search, each with its neighbours (text method)
    top_k: int
    # widening sends every page only if their text fits (about 4 characters per token)
    max_text_chars: int
    # text method: a trial's answers still count as reading the whole document when at most this many of
    # its pages have too few letters to have been read (a cover or signature page), so "not found"
    # can mean "not reported"
    unreadable_pages_allowed: int
    # widening when every page is too long to send (max_text_chars): the widen_top_k best pages per
    # question, each with its neighbours, up to widen_max_chars of text in all. A result found there
    # counts; "not found" there still isn't the whole document
    widen_top_k: int
    widen_max_chars: int
    # text method: what stays undecided is asked once more with at most this many PDF pages, which the model
    # sees as pictures too (checks/second_try.py); 0: no second try
    second_try_pages: int = 0
    # batch | direct: see MODES
    mode: str = "batch"
    # text method: how much the pages of each document count in retrieval, by its kind and title (the
    # first rule that matches; 1 when none does), so a results synopsis is found before a protocol or a
    # statistical analysis plan that repeats an endpoint's words without its result
    document_weights: tuple[DocumentWeight, ...] = ()

    def document_weight(self, kind: str, title: str) -> float:
        """The weight of a document's pages in retrieval: the first rule that matches it, else 1."""
        for rule in self.document_weights:
            if rule.matches(kind, title):
                return rule.weight
        return 1.0

    def params(self) -> dict:
        """What checks.run keeps besides its own columns (model, effort, prompt, requirements)."""
        return {"config": self.config, "method": self.method, "max_tokens": self.max_tokens,
                "fallbacks": self.fallbacks, "whole_pages": self.whole_pages, "top_k": self.top_k,
                "max_text_chars": self.max_text_chars, "unreadable_pages_allowed": self.unreadable_pages_allowed,
                "widen_top_k": self.widen_top_k, "widen_max_chars": self.widen_max_chars,
                "second_try_pages": self.second_try_pages, "mode": self.mode,
                "document_weights": [_weight_data(rule) for rule in self.document_weights]}

    def summary(self) -> str:
        """The setup in one line, for forms and progress."""
        method = "page text"
        if self.method == "files":
            method = "whole PDFs"
        return (f"{self.config}: {self.model}, effort {self.effort}, {method}, prompt {self.prompt}, "
                f"requirements {self.requirements}, calls {self.mode}")


def _weight_data(rule: DocumentWeight) -> dict:
    data: dict = {"title": rule.title, "weight": rule.weight}
    if rule.kind is not None:
        data["kind"] = rule.kind
    return data


def _weight_problems(rules: list) -> list[str]:
    """What is wrong with a setup's document_weights, in words."""
    problems = []
    for number, rule in enumerate(rules, start=1):
        where = f"document_weights rule {number}"
        if not isinstance(rule, dict):
            problems.append(f"{where} must be an object")
            continue
        for field in rule:
            if field not in WEIGHT_FIELDS:
                problems.append(f"{where}: unknown field {field!r}")
        if not isinstance(rule.get("title"), str):
            problems.append(f"{where}: title must be a string (a regular expression)")
        else:
            try:
                re.compile(rule["title"])
            except re.error as exc:
                problems.append(f"{where}: title is not a regular expression ({exc})")
        if "kind" in rule and not isinstance(rule["kind"], str):
            problems.append(f"{where}: kind must be a string")
        weight = rule.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight <= 0:
            problems.append(f"{where}: weight must be a number above 0")
    return problems


def _weights(rules: list) -> tuple[DocumentWeight, ...]:
    found = []
    for rule in rules:
        found.append(DocumentWeight(title=rule["title"], weight=float(rule["weight"]), kind=rule.get("kind")))
    return tuple(found)


def names() -> list[str]:
    """Every setup file in checks/configs/, by name, sorted."""
    found = []
    for config_file in files("trialwatch.checks.configs").iterdir():
        if config_file.name.endswith(".json"):
            found.append(config_file.name.removesuffix(".json"))
    return sorted(found)


def _problems(name: str, data: object) -> list[str]:
    """What is wrong with a setup file's content, in words; empty when it can be used."""
    if not isinstance(data, dict):
        return ["a setup is a JSON object"]
    problems = []
    for field, kind in FIELDS.items():
        if field not in data:
            problems.append(f"{field} is missing")
        elif type(data[field]) is not kind:
            problems.append(f"{field} must be a {kind.__name__}")
    for field in data:
        if field not in FIELDS:
            problems.append(f"unknown field {field!r}")
    if problems:
        return problems
    if data["method"] not in METHODS:
        problems.append(f"method must be one of {', '.join(METHODS)}")
    if data["mode"] not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
    if data["effort"] not in EFFORTS:
        problems.append(f"effort must be one of {', '.join(EFFORTS)}")
    if data["prompt"] not in prompt_names():
        problems.append(f"no prompt {data['prompt']!r} in checks/prompts/")
    if data["requirements"] not in set_names():
        problems.append(f"no requirement set {data['requirements']!r} in checks/requirement_sets/")
    for field in ("max_tokens", "top_k", "max_text_chars", "widen_top_k", "widen_max_chars"):
        if data[field] < 1:
            problems.append(f"{field} must be 1 or more")
    for field in ("whole_pages", "unreadable_pages_allowed", "second_try_pages"):
        if data[field] < 0:
            problems.append(f"{field} must be 0 or more")
    problems.extend(_weight_problems(data["document_weights"]))
    return problems


@cache
def load(name: str) -> Settings:
    """A setup by name, read once (a changed file takes effect when the process restarts);
    FileNotFoundError when there is no such file (a name is never a path: it may come from a form),
    ValueError when its content can't be used."""
    if name not in names():
        raise FileNotFoundError(f"no setup {name!r} in checks/configs/ (there are {', '.join(names())})")
    text = files("trialwatch.checks.configs").joinpath(f"{name}.json").read_text()
    data = json.loads(text)
    problems = _problems(name, data)
    if problems:
        raise ValueError(f"checks/configs/{name}.json: {'; '.join(problems)}")
    return Settings(
        config=name, description=data["description"], model=data["model"], effort=data["effort"],
        method=data["method"], prompt=data["prompt"], requirements=data["requirements"],
        max_tokens=data["max_tokens"], fallbacks=data["fallbacks"], whole_pages=data["whole_pages"],
        top_k=data["top_k"], max_text_chars=data["max_text_chars"],
        unreadable_pages_allowed=data["unreadable_pages_allowed"], widen_top_k=data["widen_top_k"],
        widen_max_chars=data["widen_max_chars"], second_try_pages=data["second_try_pages"], mode=data["mode"],
        document_weights=_weights(data["document_weights"]),
    )


def load_all() -> list[Settings]:
    """Every setup, for a form to offer; one that can't be loaded is left out."""
    found = []
    for name in names():
        try:
            found.append(load(name))
        except ValueError:
            continue
    return found
