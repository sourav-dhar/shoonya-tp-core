"""CSV / TSV formula injection (review 5, M7).

A cell that starts with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return is run as a formula by Excel and
LibreOffice when somebody opens an export. Dataset values, annotators' texts and user names reach these files, so
every text cell that could start a formula gets a leading apostrophe (the spreadsheet then shows the text as it
is). Plain numbers (``-3``, ``+1.5``) are left alone."""
import csv
import os
import re
import tempfile

FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


def escape_cell(value):
    if isinstance(value, str) and value and value[0] in FORMULA_START:
        if not _PLAIN_NUMBER.match(value):
            return "'" + value
    return value


def escape_row(row):
    return [escape_cell(v) for v in row]


def safe_to_csv(df, **kwargs):
    """``df.to_csv(**kwargs)`` with text cells and column names escaped (numbers stay numbers)."""
    df = df.copy()
    df.columns = [escape_cell(c) for c in df.columns]
    for column in df.columns:
        if df[column].dtype == object:
            df[column] = df[column].map(escape_cell)
    return df.to_csv(**kwargs)


def escape_csv_file(path, delimiter=","):
    """Rewrite a CSV / TSV file written by the Label Studio converter with every cell escaped."""
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out, open(
            path, "r", encoding="utf-8", newline=""
        ) as src:
            csv.field_size_limit(2 ** 31 - 1)
            writer = csv.writer(out, delimiter=delimiter)
            for row in csv.reader(src, delimiter=delimiter):
                writer.writerow(escape_row(row))
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
