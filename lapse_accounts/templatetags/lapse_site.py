"""Release AK (PatentRef 1.28.0): template tags of the shared header (base.html). {% pr_api_version %} prints the API version
of the patentref clone in service (openapi.json info.version, lapse_accounts/home_page.py api_version), read when the page is
made, never typed in: the provenance line of every page names it, as the re-skin canvas's header does."""
from django import template

register = template.Library()


@register.simple_tag
def pr_api_version():
    from lapse_accounts.home_page import api_version

    return api_version() or ""
