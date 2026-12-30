import inspect
import re
from collections.abc import Callable

from transactron.utils import SourceLocation


def find_src_loc(func: Callable, text: str) -> SourceLocation:
    """Returns the source location of the first line of `func` starting with `text`.

    Leading whitespace of the lines is ignored.
    """
    lines, start = inspect.getsourcelines(func)
    found = [start + i for i, line in enumerate(lines) if line.strip().startswith(text)]
    assert found, f"No line starting with {text!r} in {func.__qualname__}"
    return SourceLocation((func.__code__.co_filename, found[0]))


# TODO: when moving to Python 3.14, remove and replace uses with t-strings (PEP 750)
def find_src_loc_re(func: Callable, text: str) -> str:
    """Returns a regular expression matching the result of `find_src_loc`."""
    return re.escape(str(find_src_loc(func, text)))
