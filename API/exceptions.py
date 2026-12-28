import logging
import re

import elasticsearch

from API.UsageLogging import log_usage


class SearchTimeoutError(Exception):
    pass


class InvalidJSONFormatError(Exception):
    pass


class InvalidQueryStringError(Exception):
    pass


class InvalidPagingException(Exception):
    pass


class InvalidFieldException(Exception):
    pass


class InvalidOptionException(Exception):
    pass


# upstream's 400 text for a list where q expects an object (kept verbatim; API/queryparser.py raises it too)
LIST_WHERE_OBJECT = "Invalid API Query Syntax (JSON rules not violated)"

# Release AP (PatentRef 1.34.0): the q shapes the search backend could not read answer 400 ERR_Q with a reason that shows
# the shape to send, where upstream (and PatentRef before 1.34.0) answered 500 ERR_ES "Internal Server Error". All 154
# hosted MCP 500s of 2026-12-23 to 12-28 were such queries (C:\anitw\mcp500\findings_20261228.md on the build PC).
OUTSIDE = 'Put the operator outside the field, like {"_text_any":{"patent_title":"pool"}}'
REASON_MAX = 400


def header_text(text, limit=REASON_MAX):
    """text fit for the X-Status-Reason header: one line of printable ASCII (another character as ?), at most limit
    characters. A header Django cannot encode would turn a 400 into a 500."""
    s = re.sub(r"[\r\n\t]+", " ", str(text))
    s = re.sub(r"[^\x20-\x7e]", "?", s)
    return s if len(s) <= limit else s[: limit - 3] + "..."


def parsing_reason(reason):
    """The 400 reason for a parsing_exception of the search backend (its reason text in `reason`)."""
    reason = str(reason)
    if reason.startswith("[order]"):
        return f"s could not be read ({reason}). A sort is a list of objects of one field each, like [{{\"patent_date\":\"desc\"}}]"
    m = re.match(r"\[(\w+)\] query does not support \[([^\]]*)\]", reason)
    if m and m.group(2).startswith("_"):
        return (f"q could not be read: the operator {m.group(2)} is inside a field. " + OUTSIDE
                + ', not {"patent_title":{"_text_any":"pool"}}')
    if m:
        return (f"q could not be read: a field's value is an object holding {m.group(2)}. Name a nested field with a dot, "
                f"like {{\"assignees.assignee_organization\":\"Acme\"}}. " + OUTSIDE)
    return f"q could not be read ({reason}). " + OUTSIDE


def shard_reason(reason):
    """The 400 reason for a query_shard_exception of the search backend: an operator on a field type that cannot take it,
    or a sort on a field the data cannot sort on."""
    reason = str(reason)
    m = re.search(r"not on \[([^\]]+)\] which is of type \[(\w+)\]", reason)
    if m and m.group(2) == "date":
        return (f"q could not be read: {m.group(1)} is a date field. Date fields take _gte, _lte, _gt, _lt or an exact date, "
                f"like {{\"_gte\":{{\"{m.group(1)}\":\"2020-01-01\"}}}}, not _begins or _contains")
    if m:
        return (f"q could not be read: {m.group(1)} is a {m.group(2)} field. It takes an exact value, _gte, _lte, _gt or _lt, "
                f"not _begins or _contains")
    m = re.match(r"No mapping found for \[([^\]]+)\] in order to sort on", reason)
    if m:
        return f"s could not be read: the data in service cannot sort on {m.group(1)}"
    return f"q could not be read ({reason})"


# ---- one log line for each answer of 500 or more (release AP): method, path, exception class and a short message, so a
# 500 can be told apart later. Never the query string, the body, a key, an email or an address.
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_IPV4 = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")
_IPV6 = re.compile(r"\b[0-9a-fA-F]{0,4}(:[0-9a-fA-F]{0,4}){2,7}\b")
_TOKEN = re.compile(r"[A-Za-z0-9_\-]{24,}")


def short_message(text, limit=160):
    """An exception's message for the log: one line, emails, IP addresses and long key-like tokens replaced, cut."""
    s = re.sub(r"\s+", " ", str(text)).strip()
    s = _EMAIL.sub("[email]", s)
    s = _IPV4.sub("[address]", s)
    s = _IPV6.sub(lambda m: "[address]" if m.group(0).count(":") >= 2 and len(m.group(0)) > 4 else m.group(0), s)
    s = _TOKEN.sub("[token]", s)
    s = header_text(s, limit)
    return s


def log_server_error(request, exc, status_code):
    """One line in the API log for an answer of 500 or more (status_code None: the exception goes on to Django's 500)."""
    method = getattr(request, "method", "?")
    path = getattr(request, "path", "?")   # the path only: the query string carries q
    logging.getLogger("API").error("API %s: %s %s %s: %s", status_code or 500, method, header_text(path, 200),
                                   exc.__class__.__name__, short_message(exc))


def custom_exception_handler(exc, context):
    import traceback

    from rest_framework import status
    from rest_framework.exceptions import ParseError
    from rest_framework.response import Response
    from rest_framework.views import exception_handler

    logger = logging.getLogger("API")
    logger.debug("".join(traceback.format_tb(exc.__traceback__)))
    logger.debug(str(exc))
    if exc.__class__ in [
        InvalidFieldException,
        InvalidQueryStringError,
        InvalidJSONFormatError,
        ParseError,
        InvalidPagingException,
        InvalidOptionException,
    ]:
        response = Response(
            status=status.HTTP_400_BAD_REQUEST,
            headers={"X-Status-Reason": header_text(exc), "X-Status-Reason-Code": "ERR_Q"},
            data={"error": True},
        )
    elif (
        isinstance(exc, AttributeError)
        and exc.args
        and exc.args[0] == "'list' object has no attribute 'keys'"
    ):
        response = Response(
            status=status.HTTP_400_BAD_REQUEST,
            headers={
                "X-Status-Reason": LIST_WHERE_OBJECT,
                "X-Status-Reason-Code": "ERR_Q",
            },
            data={"error": True},
        )
    elif (
        issubclass(exc.__class__, elasticsearch.ApiError)
        or issubclass(exc.__class__, elasticsearch.TransportError)
        or isinstance(exc, TimeoutError)
    ):
        stat = status.HTTP_500_INTERNAL_SERVER_ERROR
        status_reason = "Internal Server Error"
        status_reason_code = "ERR_ES"
        try:
            error_capsule = exc.info["error"]["root_cause"][0]
            es_error_type = error_capsule["type"]
            if es_error_type == "query_shard_exception":
                # Elasticsearch puts the cause in failed_shards; the SQLite backend sends none (release AP: read it with a
                # fallback, so a query_shard_exception without it answers 400 below instead of falling to the generic 500)
                shards = exc.info["error"].get("failed_shards") or []
                caused = None
                if shards and isinstance(shards[0], dict) and isinstance(shards[0].get("reason"), dict):
                    caused = shards[0]["reason"].get("caused_by")
                if isinstance(caused, dict) and caused.get("type"):
                    error_capsule = caused
                    es_error_type = caused["type"]
            reason = error_capsule["reason"]
            if es_error_type == "number_format_exception":
                stat = status.HTTP_400_BAD_REQUEST
                status_reason_code = "ERR_Q"
                status_reason = "Invalid number supplied {reason}".format(reason=reason)
            if es_error_type == "parse_exception":
                reason = exc.info["error"]["root_cause"][0]["reason"]
                logger.debug(reason)
                match = re.match("failed to parse date.*", reason)
                if match:
                    stat = status.HTTP_400_BAD_REQUEST
                    status_reason_code = "ERR_Q"
                    status_reason = "Invalid date supplied in query"
            if es_error_type == "illegal_argument_exception":
                stat = status.HTTP_400_BAD_REQUEST
                status_reason_code = "ERR_Q"
                # status_reason = reason
            if es_error_type == "parsing_exception":
                stat = status.HTTP_400_BAD_REQUEST
                status_reason_code = "ERR_Q"
                status_reason = parsing_reason(reason)
            if es_error_type == "query_shard_exception":
                stat = status.HTTP_400_BAD_REQUEST
                status_reason_code = "ERR_Q"
                status_reason = shard_reason(reason)
        except (KeyError, IndexError, TypeError, AttributeError):
            # the error response from elastic search didn't have the things we expected it to have, so we default to
            # generic 500
            pass
        response = Response(
            status=stat,
            headers={
                "X-Status-Reason": header_text(status_reason),
                "X-Status-Reason-Code": status_reason_code,
            },
            data={"error": True},
        )
    else:
        response = exception_handler(exc, context)
    status_code = getattr(response, "status_code", None)
    if status_code is None or status_code >= 500:
        try:
            log_server_error(context.get("request"), exc, status_code)
        except Exception:  # noqa: BLE001  (the log line never changes the answer)
            pass
    try:
        log_usage(
            context["request"],
            "error",
            response.status_code,
            exception=1,
            fields_involved=[],
        )
    except AttributeError:
        log_usage(context["request"], "error", -1, exception=1, fields_involved=[])
    return response
