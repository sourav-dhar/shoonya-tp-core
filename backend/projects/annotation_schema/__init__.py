"""Configurable annotation schemas (design spec section B).

Pure Python: nothing in this package imports Django (a test enforces it), so the validator can run in any process
and be tested without a database. ``spec.parse_schema`` turns an owner's JSON schema into immutable objects or raises
``errors.SchemaError`` with every problem and its JSON path; ``strings.check_owner_string`` holds the rules every
owner-written text must pass before it can reach a generated label config.
"""
