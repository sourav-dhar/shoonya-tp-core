"""Problems found in an owner's schema: each has a JSON path, a machine-readable code and a plain message."""

from dataclasses import dataclass

#: at most this many problems are listed; the rest are only counted ("and N more")
MAX_PROBLEMS = 50

ROOT_LABEL = "(the whole schema)"


@dataclass(frozen=True)
class Problem:
    path: str  # JSON path such as ``questions[0].options[1].label``; "" is the whole document
    code: str  # stable identifier of the rule (tests and the builder use it, never the message)
    message: str  # plain English for the owner; never contains the offending value

    def __str__(self):
        return f"{self.path or ROOT_LABEL}: {self.message}"


class SchemaError(ValueError):
    """The schema is not acceptable. ``problems`` lists at most ``MAX_PROBLEMS`` of them in document order,
    ``total`` counts all of them and ``more`` is what the list leaves out."""

    def __init__(self, problems, total=None):
        self.problems = tuple(problems)
        self.total = len(self.problems) if total is None else total
        self.more = self.total - len(self.problems)
        lines = [str(problem) for problem in self.problems]
        if self.more:
            lines.append(f"... and {self.more} more.")
        super().__init__("\n".join(lines))


class ProblemCollector:
    """Collects problems without stopping at the first one."""

    def __init__(self):
        self.problems = []
        self.total = 0

    def add(self, path, code, message):
        self.total += 1
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(Problem(path, code, message))

    def error(self):
        return SchemaError(self.problems, self.total)

    def raise_if_any(self):
        if self.total:
            raise self.error()
