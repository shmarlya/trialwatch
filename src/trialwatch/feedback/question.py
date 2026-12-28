"""The small sum the form asks, to tell a person from a program that fills in every form it finds (ADR-014): our own,
so visitors meet no other company's script, cookie or puzzle. The form carries a signed token, so nothing is kept of
a form that is only opened, and each token counts for one try."""

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass

NUMBERS = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
)  # fmt: skip
# Nobody reads the form and fills it in faster
LEAST_SECONDS = 3
# A form left open longer asks a new question
MOST_SECONDS = 24 * 60 * 60
# Signs the tokens. A restart makes a new one: a form opened before is then asked a new question.
_SECRET = secrets.token_bytes(32)


@dataclass(frozen=True)
class Question:
    text: str
    token: str


def _signature(opened: int, nonce: str, answer: int) -> str:
    return hmac.new(_SECRET, f"{opened}.{nonce}.{answer}".encode(), hashlib.sha256).hexdigest()


def ask() -> Question:
    first = secrets.randbelow(9) + 1
    second = secrets.randbelow(9) + 1
    opened = int(time.time())
    nonce = secrets.token_hex(8)
    token = f"{opened}.{nonce}.{_signature(opened, nonce, first + second)}"
    return Question(f"What is {NUMBERS[first]} plus {NUMBERS[second]}?", token)


def _number(typed: str) -> int | None:
    """The answer as typed, in digits or in words."""
    text = typed.strip().lower()
    if text in NUMBERS:
        return NUMBERS.index(text)
    if text.isascii() and text.isdigit() and len(text) <= 2:
        return int(text)
    return None


def _right_answer(opened: int, nonce: str, signature: str) -> int | None:
    """The answer the token was made for; None when it is not one of ours."""
    for answer in range(len(NUMBERS)):
        if hmac.compare_digest(_signature(opened, nonce, answer).encode(), signature.encode("utf-8", "replace")):
            return answer
    return None


class UsedTokens:
    """The tokens tried, in memory, until they are too old to count anyway: each is good for one try, right or
    wrong, else a program could try every answer on one form."""

    # past this many the oldest go: a flood must not fill the memory
    MOST = 10_000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # in the order they were tried, so the oldest come first
        self._until: dict[str, float] = {}

    def first_use(self, token: str) -> bool:
        now = time.time()
        with self._lock:
            for old, until in list(self._until.items()):
                if until > now and len(self._until) < self.MOST:
                    break
                del self._until[old]
            if token in self._until:
                return False
            self._until[token] = now + MOST_SECONDS
        return True


_used = UsedTokens()


def problem(token: str, typed: str) -> str | None:
    """Why the answer does not count, in words for whoever typed it; None when it does. Asking uses the token up."""
    again = "Please answer the new question."
    parts = token.split(".")
    if len(parts) != 3 or not (parts[0].isascii() and parts[0].isdigit()) or len(parts[0]) > 12:
        return again
    opened = int(parts[0])
    right = _right_answer(opened, parts[1], parts[2])
    age = time.time() - opened
    if right is None or age > MOST_SECONDS or not _used.first_use(token):
        return again
    if _number(typed) != right:
        return f"The answer to the question was not right. {again}"
    if age < LEAST_SECONDS:
        return f"That was very quick. {again}"
    return None
