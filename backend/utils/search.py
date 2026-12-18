from urllib.parse import unquote


def parse_for_data_types(string: str):
    """
    Convert variables to their appropriate type
    """

    # Need to implement datetime field as well to implement datetime-based filters
    try:  # Try to convert to a int
        return int(string)
    except Exception:
        pass

    try:  # Try to convert to a float
        return float(string)
    except Exception:
        pass

    if string.lower() in ["true", "false"]:
        return string.lower() == "true"

    return string  # If none work, return a string


def extract_search_params(query_dict: dict) -> dict:
    """
    Extract the parameters from the request params that start with ```search_```
    """
    new_dict: dict = {}
    for key, value in query_dict.items():
        if key.startswith("search_"):
            new_dict[key[7:]] = unquote(value)

    return new_dict


#: Task columns (besides the keys of the task's ``data``) a ``search_<column>`` parameter may name.
SEARCHABLE_TASK_COLUMNS = ("id",)
MAX_SEARCH_KEY_LENGTH = 100
MAX_SEARCH_VALUE_LENGTH = 500
MAX_SEARCH_PARAMS = 10


def process_search_query(
    query_dict: dict, search_field_name: str, searchable_fields: list
) -> dict:
    """
    Extract the ``search_<key>`` query params into a queryset dictionary.

    Only two kinds of key are honoured (review 4, I1): a key of the task's ``data`` (``searchable_fields``),
    searched inside the ``search_field_name`` JSON column, and the task id. Every other key (relation
    traversal such as ``project_id__created_by__password``, unknown columns, keys with ``__``) is ignored,
    so a search can never reach another table, and its value cannot be used to probe one.
    """
    queryset_dict: dict = {}
    taken = 0
    for key, value in extract_search_params(query_dict).items():
        if (
            not key
            or len(key) > MAX_SEARCH_KEY_LENGTH
            or "__" in key
            or len(value) > MAX_SEARCH_VALUE_LENGTH
        ):
            continue
        if key in searchable_fields:
            taken += 1
            if taken > MAX_SEARCH_PARAMS:
                break
            parsed_value = parse_for_data_types(value)
            if type(parsed_value) == str:
                queryset_dict[
                    f"{search_field_name}__{key}__icontains"
                ] = parsed_value  # Unaccent doesn't work as intended.
            else:
                queryset_dict[f"{search_field_name}__{key}"] = parsed_value
        elif key in SEARCHABLE_TASK_COLUMNS:
            parsed_value = parse_for_data_types(value)
            if type(parsed_value) == int:
                queryset_dict[key] = parsed_value

    return queryset_dict
