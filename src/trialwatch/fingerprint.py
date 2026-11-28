"""Which code is running: the sha256 of every file of the trialwatch package (its Python, and the prompts,
requirement sets and setups it reads), in path order. A check or tagging run records it, so every
judgement says exactly which code made it, and the refresh can tell what earlier code made.

It names the code, it does not version it: one current text of everything before production, as for
prompts and requirement sets. A change anywhere in the package changes it, even a comment; that costs
nothing, because a request the model was already asked is answered from its recorded call (llm.py,
recorded answers), so only a change that alters what the model is asked is paid for.
"""

import hashlib
from functools import cache
from importlib.resources import files
from importlib.resources.abc import Traversable

# The files that make the code: compiled caches and anything else are left out
SUFFIXES = (".py", ".json", ".md", ".sql")


def _walk(folder: Traversable, prefix: str) -> list[tuple[str, Traversable]]:
    found = []
    for entry in folder.iterdir():
        name = f"{prefix}{entry.name}"
        if entry.is_dir():
            if entry.name == "__pycache__":
                continue
            found.extend(_walk(entry, f"{name}/"))
        elif entry.name.endswith(SUFFIXES):
            found.append((name, entry))
    return found


@cache
def code() -> str:
    """The package's fingerprint, 64 hex digits: read once per process (a deploy restarts it)."""
    digest = hashlib.sha256()
    for name, entry in sorted(_walk(files("trialwatch"), ""), key=lambda pair: pair[0]):
        content = entry.read_bytes()
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()
