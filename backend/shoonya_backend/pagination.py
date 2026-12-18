from rest_framework.pagination import PageNumberPagination

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 10
#: the most rows any page of any list holds (the frontend offers 10, 25, 50, 100 and, for the data items, 200)
MAX_PAGE_SIZE = 200


def clamp_records(value, default=DEFAULT_PAGE_SIZE, maximum=MAX_PAGE_SIZE):
    """The page size for a ``records`` query value: 1..``maximum``; the default for anything that is not plain
    ASCII digits (``abc``, ``-5``, ``+5``, ``5.5``, full-width digits) or is 0."""
    text = value if isinstance(value, str) else str(value)
    if not text.isascii() or not text.isdigit() or len(text) > 18:
        return default
    number = int(text)
    return default if number < 1 else min(number, maximum)


def clamp_page(value, default=DEFAULT_PAGE):
    """The page number for a ``page`` query value: a plain ASCII-digit number from 1 up; the default (page 1) for
    anything else (``abc``, empty, ``-1``, ``+5``, ``5.5``, full-width digits, 0, absurdly long). A page past the last
    one is the paginator's business (the last page, or an empty one)."""
    text = value if isinstance(value, str) else str(value)
    if not text.isascii() or not text.isdigit() or len(text) > 18:
        return default
    number = int(text)
    return default if number < 1 else number


class CustomPagination(PageNumberPagination):
    """
    Creates custom pagination class with overridden attributes.
    """

    page = DEFAULT_PAGE
    page_size = DEFAULT_PAGE_SIZE
    page_query_param = "page"
    page_size_query_param = "records"
    # no page holds more than MAX_PAGE_SIZE rows: nobody can ask for a whole table in one request (the data
    # items table of the frontend offers up to 200 rows per page, the other tables up to 100)
    max_page_size = MAX_PAGE_SIZE
