"""``ast.literal_eval`` for text that comes from a request (review 5, M6): a very long or deeply nested value used to
end in a RecursionError / MemoryError and a 500; now it is a 400."""
import ast

from rest_framework.exceptions import ParseError

MAX_LITERAL_LENGTH = 2000


def request_literal(text, what="value"):
    if not isinstance(text, str) or len(text) > MAX_LITERAL_LENGTH:
        raise ParseError(f"Invalid {what}.")
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
        raise ParseError(f"Invalid {what}.")
