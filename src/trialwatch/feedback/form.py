"""What someone typed into the form "Report incorrect data", checked (ADR-014): only the message is required.
Error messages never repeat what was typed."""

import re
from dataclasses import dataclass

LONGEST_EMAIL = 254
LONGEST_MESSAGE = 5000
SHORTEST_MESSAGE = 10
# No "?", "&", "#" or "%": in the admin page's mailto link they could add a hidden recipient or a text
EMAIL = re.compile(r"[^@\s<>,;?&#%]+@[^@\s<>,;?&#%]+\.[^@\s<>,;?&#%]+")


@dataclass(frozen=True)
class Typed:
    """The form's fields as they came."""

    email: str = ""
    message: str = ""


def one_line(text: str) -> str:
    """Without what a one-line field can't hold: NUL characters (the database refuses them) and line breaks."""
    return " ".join(text.replace("\x00", "").split())


def cleaned(typed: Typed) -> Typed:
    return Typed(
        email=one_line(typed.email),
        message=typed.message.replace("\x00", "").replace("\r\n", "\n").strip(),
    )


def problems(typed: Typed) -> list[str]:
    """What is wrong with the cleaned fields, in words for whoever typed them."""
    found = []
    if typed.email and (len(typed.email) > LONGEST_EMAIL or EMAIL.fullmatch(typed.email) is None):
        found.append("Please give a valid email address, or none.")
    if len(typed.message) < SHORTEST_MESSAGE:
        found.append("Please say what is incorrect.")
    if len(typed.message) > LONGEST_MESSAGE:
        found.append(f"The message can have at most {LONGEST_MESSAGE} characters.")
    return found
