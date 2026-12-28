import json

from API.exceptions import LIST_WHERE_OBJECT, InvalidFieldException, InvalidQueryStringError

# Release AP (PatentRef 1.34.0): a q the grammar cannot read answers 400 ERR_Q with a reason that shows the shape to send,
# where a value of the wrong JSON type used to raise an AttributeError (an HTML 500). Example fields for the reasons:
EXAMPLE_FIELD = {"range": "patent_date", "fulltext": "patent_title", "string": "patent_title", "equality": "patent_title"}


def _shown(value, limit=60):
    """A JSON value as the reason shows it: ASCII, cut to limit characters."""
    s = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    return s if len(s) <= limit else s[: limit - 3] + "..."


def criterion_pair(component, top=False):
    """The key and value of one criterion of q (an object of one key). A list keeps upstream's 400 text; another value, or
    an empty object inside q, answers 400 ERR_Q with the reason. An object of more keys keeps upstream's reading (the key it
    lists before the others). q itself empty or null raises IndexError as upstream did: a lookup endpoint (the cpc, uspc, ipc and wipo lists)
    reads that as no q (PVAPIView.parse_request_to_api); another endpoint never gets here without q."""
    if top and (component is None or component == {}):
        raise IndexError("q is empty")
    if isinstance(component, dict):
        if component:
            return extract_key_value(component)
        raise InvalidQueryStringError('q could not be read: an empty object {} where a criterion was expected, like {"patent_title":"pool"}')
    if isinstance(component, list):
        raise InvalidQueryStringError(LIST_WHERE_OBJECT)
    raise InvalidQueryStringError(
        f'q could not be read: {_shown(component)} where a criterion was expected. Each criterion is an object of one key, '
        f'like {{"patent_title":"pool"}} or {{"_text_any":{{"patent_title":"pool"}}}}')


class QueryParser:
    def __init__(self):
        self.clauses = {
            "_eq": {
                "parent": False,
                "type": "equality",
                "clause": "match",
                "operator": None,
                "plural_clause": "terms",
            },
            "_neq": {
                "translate": "_eq",
                "conjunction": "_not",
            },
            "_gte": {
                "parent": True,
                "type": "range",
                "operator": "gte",
                "clause": "range",
            },
            "_gt": {
                "parent": True,
                "type": "range",
                "operator": "gt",
                "clause": "range",
            },
            "_lt": {
                "parent": True,
                "type": "range",
                "operator": "lt",
                "clause": "range",
            },
            "_lte": {
                "parent": True,
                "type": "range",
                "operator": "lte",
                "clause": "range",
            },
            "_contains": {
                "parent": True,
                "clause": "wildcard",
                "operator": "value",
                "type": "string",
                "transformation": "*{v}*",
                "plural_conjunction": "_or",
                "additional_settings": {"case_insensitive": True},
            },
            "_begins": {
                "parent": True,
                "type": "string",
                "operator": "value",
                "clause": "prefix",
                "plural_conjunction": "_or",
                "additional_settings": {"case_insensitive": True},
            },
            "_text_all": {
                "parent": False,
                "type": "fulltext",
                "operator": "query",
                "clause": "match",
                "additional_settings": {"operator": "and"},
            },
            "_text_any": {
                "parent": True,
                "type": "fulltext",
                "operator": "query",
                "clause": "match",
                "additional_settings": {"operator": "or"},
            },
            "_text_phrase": {
                "parent": False,
                "type": "fulltext",
                "operator": "query",
                "clause": "match_phrase",
            },
            "_not": {
                "parent": False,
                "type": "conjunction",
                "clause": "bool",
                "operator": "must_not",
            },
            "_and": {
                "parent": False,
                "type": "conjunction",
                "clause": "bool",
                "operator": "filter",
            },
            "_or": {
                "parent": False,
                "type": "conjunction",
                "clause": "bool",
                "operator": "should",
            },
        }
        self.involved_fields = {}

    def generate_search_query_component(
        self, field, value, operator_setting, keyword_suffix_fields, pad_patent_id=False
    ):
        clause = operator_setting[
            "clause"
        ]  # Elasticsearch keywords translated by above dictionary
        if isinstance(value, list):  # how to deal with lists at innermost level
            if "plural_conjunction" in operator_setting:
                # chain the items by recursing within a conjunction operator
                # testing for "contains"
                conjunction_setting = self.clauses[
                    operator_setting["plural_conjunction"]
                ]
                component = {
                    conjunction_setting["clause"]: {
                        conjunction_setting["operator"]: [
                            self.generate_search_query_component(
                                field, v, operator_setting, keyword_suffix_fields
                            )
                            for v in value
                        ]
                    }
                }
                return component

            elif "plural_clause" in operator_setting:
                # use a different operator for lists
                # currenty only used by _eq
                clause = operator_setting["plural_clause"]

            # if "plural_clause" used or if no splural-specific setting
            inner_component = value

        else:  # value is not a list
            operator = operator_setting["operator"]
            if "transformation" in operator_setting:
                value = operator_setting["transformation"].format(v=value)
            if operator:  # all cases except "_eq"
                inner_component = {operator: value}
                additional_settings = operator_setting.get("additional_settings", {})
                inner_component.update(additional_settings)
            else:  # only used for "_eq"
                inner_component = value
        # Add .keyword suffix for string fields stored as text type if the comparison is equals, contains, or begins
        if field in keyword_suffix_fields and operator_setting["type"] in (
            "equality",
            "string",
        ):
            field = f"{field}.keyword"
        if field == "patent_id" and pad_patent_id:
            field = "patent_zero_prefix"
        self.involved_fields[field] = 1
        component = {clause: {field: inner_component}}
        return component

    def generate_search_query(
        self,
        query_component,
        nested_paths,
        allowed_fields,
        keyword_suffix_fields,
        pad_patent_id=False,
        level=0,
    ):
        # `allowed_fields` contains just the top-level fields, not the nested sub-fields
        # note `keyword_suffix_fields` is passed from the endpoint class as `self.keyword_field_translations`, which contains the list of nested fields
        parent = True  # represents an operator is the key at this level
        operator, value = criterion_pair(query_component, top=(level == 0))
        operator_setting = self.clauses.get(
            operator, self.clauses.get("_eq")
        )  # get the settings for this operator, using the equality setting as default.
        if operator not in self.clauses:
            parent = False  # indicates end of operator chain; `operator` should be a field name now.

        if "translate" in operator_setting:  # currently only used by "_neq" (unequal)
            target_operator_setting = self.clauses.get(operator_setting["conjunction"])
            new_operator = operator_setting["translate"]
            operator_setting = target_operator_setting
            value = [value]
            operator = new_operator

        if operator_setting["type"] == "conjunction":
            components = []
            if operator == "_not":
                value = [value]
            elif not isinstance(value, list):
                raise InvalidQueryStringError(
                    f'q could not be read: {operator} takes a list of criteria, like {{"{operator}":[{{"patent_date":"2020-01-07"}},'
                    f'{{"patent_type":"utility"}}]}}, not {_shown(value)}')
            for q_term in value:
                components.append(
                    self.generate_search_query(
                        q_term,
                        nested_paths,
                        allowed_fields,
                        keyword_suffix_fields,
                        pad_patent_id,
                        level=level + 1,
                    )
                )
            component = {
                operator_setting["clause"]: {operator_setting["operator"]: components}
            }

        else:  # operator_setting['type'] != 'conjunction'
            if parent:  # operator active
                if not isinstance(value, dict) or not value:
                    example = EXAMPLE_FIELD.get(operator_setting["type"], "patent_title")
                    sample = value if isinstance(value, (str, int, float)) and not isinstance(value, bool) else "pool"
                    raise InvalidQueryStringError(
                        f"q could not be read: {operator} takes an object of one field and its value, like "
                        f'{{"{operator}":{{"{example}":{_shown(sample, 40)}}}}}, not {_shown(value)}')
                field, value = extract_key_value(value)
            else:  # non-operators (fields)
                field = operator
                operator = ""  # remaining operation depends on operator_setting, which matches the operator or defaults to _eq
                inside = self.operator_inside(field, value)
                if inside:
                    raise InvalidQueryStringError(inside)
            if field not in allowed_fields and not any(
                [field.startswith(f"{x}.") for x in allowed_fields]
            ):
                raise InvalidFieldException("Invalid field: {f}".format(f=field))
            current_nested_path = None
            if (
                "." in field
            ):  # nested field condition - some entity name translation needed, e.g. patent.cpc_at_issue -> patent.cpcs_at_issue
                nested_document, nested_field = field.split(".", 1)
                if nested_document not in nested_paths:
                    raise InvalidFieldException(
                        f"Invalid field: {field}. {nested_document} is not a nested field"
                    )
                current_nested_path = nested_paths[nested_document]
                field = f"{current_nested_path}.{nested_field}"
            component = self.generate_search_query_component(
                field, value, operator_setting, keyword_suffix_fields, pad_patent_id
            )
            if current_nested_path is not None:
                component = {
                    "nested": {"path": current_nested_path, "query": component}
                }
        return component

    def operator_inside(self, field, value):
        """The 400 reason when a field's value is an object whose keys are all operators of the grammar (the operator inside
        the field: {"patent_title": {"_text_any": "pool"}}), else None. Another object goes on to the search backend as
        before (an Elasticsearch match object such as {"query": "pool", "operator": "and"} keeps working)."""
        if not isinstance(value, dict) or not value or not all(k in self.clauses for k in value):
            return None
        conj = [k for k in value if self.clauses[k].get("type") == "conjunction"]
        if conj:
            return (f"q could not be read: {conj[0]} is inside the field {field}. Put {conj[0]} outside the fields, like "
                    f'{{"{conj[0]}":[{{"{field}":"pool"}},{{"patent_date":"2020-01-07"}}]}}')
        parts = [{k: {field: v}} for k, v in value.items()]
        fixed = parts[0] if len(parts) == 1 else {"_and": parts}
        return (f"q could not be read: put the operator outside the field, like {_shown(fixed, 160)}, "
                f"not {_shown({field: value}, 120)}")

    def get_involved_fields(self):
        return self.involved_fields


def extract_key_value(single_key_dict):
    key = list(single_key_dict.keys())[0]
    value = single_key_dict[key]
    return key, value
