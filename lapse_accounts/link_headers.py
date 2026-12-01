"""Link headers on the JSON and text answers this app serves (release AL, PatentRef 1.29.0; RFC 8288 Web Linking).

The docs pages name their markdown twin, llms.txt and the OpenAPI file in their head; a JSON or text answer has no head, so it
names the same places in a Link header. Every answer whose type is JSON (application/json, application/problem+json) or text
(text/plain, text/markdown) and that sets no Link of its own gets:

  </openapi.json>; rel="service-desc"; type="application/vnd.oai.openapi+json",   the API's description (RFC 8631)
  </docs/>; rel="service-doc"; type="text/html",                                  the docs for people (RFC 8631)
  </llms.txt>; rel="describedby"; type="text/plain",                              the guide for agents
  </api/v1/meta/status/>; rel="status"; type="text/html"                          the status page (RFC 8631)

An answer does not name itself: /openapi.json carries no service-desc and /llms.txt no describedby. The targets are relative
references (RFC 8288 section 3.1, resolved against the answer's own address), so the header is right on any host. HTML pages
get nothing here (their head carries the relations), and an answer that sets its own Link (the filing pages' twins, the legal
pages) keeps it as it is. The header is additive: bodies and the other headers are unchanged.
"""

LINKS = (("/openapi.json", "service-desc", "application/vnd.oai.openapi+json"),
         ("/docs/", "service-doc", "text/html"),
         ("/llms.txt", "describedby", "text/plain"),
         ("/api/v1/meta/status/", "status", "text/html"))
TYPES = ("application/json", "application/problem+json", "text/plain", "text/markdown")


def link_value(path):
    """The Link header of an answer at path: every relation of LINKS but one that names path itself."""
    return ", ".join(f'<{href}>; rel="{rel}"; type="{typ}"' for href, rel, typ in LINKS if href != path)


class LinkHeadersMiddleware:
    """Adds the Link header above to every JSON or text answer that has none (the outermost of the Lapse middlewares, so it
    sees the answer as sent, problem details included)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.has_header("Link"):
            return response
        ctype = (response.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype in TYPES:
            response["Link"] = link_value(request.path)
        return response
