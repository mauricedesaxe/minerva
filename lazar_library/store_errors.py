"""Store failures the user fixes outside the program. `store.run` prints each one as a single line.

This module imports nothing from the package, so any module can raise these.
"""

from collections.abc import Callable

from pydantic import ValidationError


class StoreUnavailable(Exception):
    """The store cannot be used, for a reason the user fixes outside the program."""


def parse_stored[T](parse: Callable[[], T], *, what: str, fix: str) -> T:
    """Run `parse` on data read back from the store.

    The host wrote that data itself, so a mismatch means a hand edit or a bug. It stops the
    command with the row named and how to fix it, rather than a pydantic traceback."""
    try:
        return parse()
    except ValidationError as error:
        first = error.errors()[0]
        place = ".".join(str(part) for part in first["loc"]) or "the row"
        message = f"{what} in the store does not match its schema ({place}: {first['msg']}). {fix}"
        raise StoreUnavailable(message) from error
