"""Account endpoints under /api/v1/meta/ (checklist gate 5.10).

  GET  /api/v1/meta/signup/   the sign-up and account page (HTML; Supabase Auth runs in the browser)
  GET  /api/v1/meta/keys/     Bearer <Supabase access token>: the caller's keys (prefixes, never secrets)
  POST /api/v1/meta/keys/     Bearer: mint the caller's Free key, or {"action": "rotate"} to replace it;
                              the key value is in the response once and never again. Minting needs the terms
                              (PatentRef 5.11): {"terms_version": "<the current version>"} in the body, or an account
                              that accepted that version at sign-up (Supabase user metadata) or with its last key;
                              otherwise 403 ERR_TERMS with the links. Keys minted before the gate keep working.
                              {"source": "<code>"} (the sign-up link's utm_source) adds one to that week's count for the
                              code when the key is created; nothing is stored with the key or the account (sources.py).
  GET  /api/v1/meta/usage/    X-Api-Key or Bearer: this month's count, limits and the reset time

Release AS (PatentRef 1.33.0): before a key is minted, lapse_accounts/signup_limits.py checks the account (an account the
operator revoked gets no new key), a new account's confirmed email address, the account's keys minted today, and a new
account's email domain (throwaway domains refused) and client address against the sign-up caps; every key asked for counts
toward the key-burst counters the box's watchdog reads.

Errors keep the upstream shape: body {"error": true} plus X-Status-Reason and X-Status-Reason-Code
(ERR_AUTH for a missing or bad token, an unconfirmed email address or a disposable email domain, ERR_KEY for a missing or
revoked API key and for an account whose key the operator revoked, ERR_Q for a bad body, ERR_TERMS for a mint without the terms
accepted, ERR_SIGNUP_LIMIT for a sign-up or mint cap).
"""
import logging
import os
from datetime import datetime, timezone

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from API.models import APIUserKey
from lapse_accounts import abuse, metering, public, signup_limits, sources, supabase_jwt
from lapse_accounts.models import PLAN_FREE, AccountKey

logger = logging.getLogger(__name__)


def _error(code, reason, http_status):
    return Response(status=http_status, data={"error": True}, headers={"X-Status-Reason": reason, "X-Status-Reason-Code": code})


def _claims_or_error(request):
    token = supabase_jwt.bearer_token(request)
    if not token:
        return None, _error("ERR_AUTH", "Authorization: Bearer <Supabase access token> required", status.HTTP_401_UNAUTHORIZED)
    try:
        return supabase_jwt.verify(token), None
    except supabase_jwt.TokenError as exc:
        return None, _error("ERR_AUTH", exc.reason, status.HTTP_401_UNAUTHORIZED)


def _key_or_error(request):
    raw = request.META.get("HTTP_X_API_KEY")
    if not raw:
        return None, _error("ERR_KEY", "X-Api-Key header required (or a bearer token)", status.HTTP_403_FORBIDDEN)
    try:
        key = APIUserKey.objects.get_from_key(raw)
    except APIUserKey.DoesNotExist:
        return None, _error("ERR_KEY", "Unknown API key", status.HTTP_403_FORBIDDEN)
    if key.revoked:
        return None, _error("ERR_KEY", "API key revoked", status.HTTP_403_FORBIDDEN)
    return key, None


# ---- sign-up abuse limits (gate 5.6; release AS: lapse_accounts/signup_limits.py). The names below stay here for the modules that
# read them from this one (lapse_registry/views.py, lapse_accounts/waitlist.py).
SCOPE_SIGNUP = signup_limits.SCOPE_SIGNUP
DISPOSABLE_DOMAINS = signup_limits.BUILT_IN_DISPOSABLE
disposable_domains = signup_limits.disposable_domains
email_domain = signup_limits.email_domain
is_disposable = signup_limits.is_disposable


def signup_domain_check(email, now=None, address=""):
    """A new account's email domain and client address against the sign-up caps (release AS: signup_limits.new_account_check,
    gate 5.6's domain check with the release's caps). None when the account may have its key, else the answer to send."""
    return signup_limits.new_account_check(email, address, now)


# ---- the terms gate (PatentRef 5.11), the same terms and version as the registry's (registry/py/patentref_registry/terms.py)
TERMS_PAGES = {"terms": "/docs/legal/terms", "privacy": "/docs/legal/privacy", "acceptable_use": "/docs/legal/acceptable-use"}


def terms_version():
    return getattr(settings, "LAPSE_TERMS_VERSION", "beta-2")


def _parse_time(v):
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def terms_acceptance(body, claims, user_id):
    """(version, accepted_at) when the caller accepted the current terms, else None. Sources, in order: the mint request
    itself ("terms_version" in the body, the box on the sign-up page), the account's Supabase user metadata (set at the
    registry's or this page's sign-up), the account's last key record."""
    want = terms_version()
    now = datetime.now(timezone.utc)
    if str(body.get("terms_version") or "") == want:
        return want, now
    meta = claims.get("user_metadata") if isinstance(claims.get("user_metadata"), dict) else {}
    if str(meta.get("terms_version") or "") == want:
        return want, _parse_time(meta.get("terms_accepted_at")) or now
    last = AccountKey.objects.filter(supabase_user_id=user_id, terms_version=want).order_by("-created_at").first()
    if last is not None:
        return want, last.terms_accepted_at or now
    return None


def terms_refusal(request):
    base = getattr(settings, "LAPSE_PUBLIC_BASE", "https://patentref.io").rstrip("/")
    want = terms_version()
    resp = Response(status=status.HTTP_403_FORBIDDEN, data={
        "error": True, "terms_version": want, "terms": {k: base + v for k, v in TERMS_PAGES.items()},
        "how": f'Read the terms, then send {{"terms_version": "{want}"}} with the request (the box on the sign-up page does it).'},
        headers={"X-Status-Reason": f"Accept the PatentRef terms (version {want}) before a key is minted: {base}/docs/legal/terms",
                 "X-Status-Reason-Code": "ERR_TERMS"})
    return resp


def _active_account(user_id):
    return (
        AccountKey.objects.filter(supabase_user_id=user_id, api_key__revoked=False)
        .select_related("api_key")
        .order_by("-created_at")
        .first()
    )


def _key_info(acct, created=False, secret=None):
    monthly, per_minute = metering.plan_limits(acct.plan)
    return {
        "error": False,
        "created": created,
        "api_key": secret,
        "prefix": acct.prefix,
        "plan": acct.plan,
        "monthly_limit": monthly,
        "per_minute_limit": per_minute,
        "created_at": acct.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rotated_from": acct.rotated_from or None,
        "terms_version": acct.terms_version,
        "note": ("Store this key now; it is shown once." if secret else "The key value was shown once at creation. POST {\"action\": \"rotate\"} for a new one."),
    }


class MetaAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = []

    def get_throttles(self):
        from lapse_accounts.throttling import MetaThrottle

        return [MetaThrottle()]


class KeysView(MetaAPIView):
    def get(self, request):
        claims, err = _claims_or_error(request)
        if err:
            return err
        rows = AccountKey.objects.filter(supabase_user_id=claims["sub"]).select_related("api_key").order_by("-created_at")
        return Response({
            "error": False,
            "email": claims["email"],
            "keys": [
                {
                    "prefix": a.prefix,
                    "plan": a.plan,
                    "revoked": a.api_key.revoked,
                    "created_at": a.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "rotated_from": a.rotated_from or None,
                    "terms_version": a.terms_version,
                }
                for a in rows
            ],
        })

    def post(self, request):
        claims, err = _claims_or_error(request)
        if err:
            return err
        body = request.data if isinstance(request.data, dict) else {}
        action = (body.get("action") or "create").lower()
        if action not in ("create", "rotate"):
            return _error("ERR_Q", "action must be 'create' or 'rotate'", status.HTTP_400_BAD_REQUEST)
        user_id, email = claims["sub"], claims["email"]
        address = abuse.client_ip(getattr(request, "_request", request))
        current = _active_account(user_id)
        if current and action == "create":
            return Response(_key_info(current))
        if current is None:
            # release AS: an account that holds keys and no active one had them revoked by the operator (a rotation always
            # leaves the new key active): it gets no new key. Before release AS such an account minted again at once.
            if signup_limits.operator_revoked(user_id):
                return signup_limits.revoked_refusal()
            # release AS: a new account's key needs its email address confirmed, read from Supabase Auth's own record of the
            # caller (one call, so before the transaction below, which holds the database's write lock)
            err = signup_limits.email_confirmed(supabase_jwt.bearer_token(request), claims)
            if err is not None:
                return err
        with transaction.atomic():
            current = _active_account(user_id)
            if current and action == "create":
                return Response(_key_info(current))   # a request in parallel minted it
            accepted = terms_acceptance(body, claims, user_id)
            if accepted is None:
                return terms_refusal(request)
            if current is None and signup_limits.operator_revoked(user_id):
                return signup_limits.revoked_refusal()
            # release AS: every key asked for counts toward the key-burst counters the box's watchdog reads, whatever the answer
            signup_limits.count_attempt(email, address)
            if current is None:
                # a new account's key (gate 5.6, release AS): throwaway domains refused; new accounts capped per email domain
                # (a day, and 30 days for a domain that is not a public mail service) and per client address (a day)
                err = signup_limits.new_account_check(email, address)
                if err is not None:
                    return err
            err = signup_limits.mint_allowance(user_id)   # release AS: keys minted or rotated per account per UTC day
            if err is not None:
                return err
            rotated_from = ""
            if current:
                current.api_key.revoke()
                metering.forget_prefix(current.prefix)
                rotated_from = current.prefix
            name = f"{PLAN_FREE}:{user_id[:8]}:{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
            obj, secret = APIUserKey.objects.create_key(name=name, username=email, email=email)
            acct = AccountKey.objects.create(api_key=obj, supabase_user_id=user_id, email=email, plan=PLAN_FREE, rotated_from=rotated_from,
                                             terms_version=accepted[0], terms_accepted_at=accepted[1])
        if action == "create" and body.get("source") is not None:
            # the sign-up source count (wave 4 Q1): one more for this week's row of the code, nothing on the key or the
            # account; after the key's own transaction, so a failure here can never undo a minted key
            try:
                sources.count(body.get("source"))
            except Exception:  # noqa: BLE001 - a count is never worth a failed sign-up
                logger.warning("sign-up source count failed", exc_info=True)
        return Response(_key_info(acct, created=True, secret=secret), status=status.HTTP_201_CREATED)


class UsageView(MetaAPIView):
    def get(self, request):
        if supabase_jwt.bearer_token(request):
            claims, err = _claims_or_error(request)
            if err:
                return err
            acct = _active_account(claims["sub"])
            if acct is None:
                data = metering.usage_summary()
                data["key_prefix"] = None
                data["note"] = "No active key yet; POST /api/v1/meta/keys/ to mint one."
                return Response(data)
            return Response(metering.usage_summary(account=acct))
        key, err = _key_or_error(request)
        if err:
            return err
        return Response(metering.usage_summary(prefix=key.prefix))


def _data_version():
    """The served file's data_version (same source as the X-Data-Version header) and the as-of date of the build in service,
    the as_of of GET /api/v1/meta/ (public.build_as_of: the newest release date among the build's inputs), so a page header
    names the date the build facts and the docs name. Until release AD (PatentRef 1.22.0) the date was the served file's
    modification day, the day the build was made: the headers read 2026-10-28 for build 20261027.2, the docs 2026-10-27."""
    path = settings.LAPSE_SQLITE.get("path", "") if getattr(settings, "LAPSE_SQLITE", None) else ""
    version = ""
    if path and os.path.exists(path):
        try:
            from API.search_sqlite import LapseSQLiteSearch

            version = LapseSQLiteSearch.from_django_settings().data_version()
        except Exception:
            version = ""
    if not version:
        version = getattr(settings, "LAPSE_DATA_VERSION", "") or (os.path.splitext(os.path.basename(path))[0] if path else "beta")
    try:
        as_of = public.build_as_of(version) or ""
    except Exception:  # noqa: BLE001 - a page header never fails on its date
        as_of = ""
    return version, as_of


@require_GET
def signup_page(request):
    version, as_of = _data_version()
    monthly, per_minute = metering.plan_limits(PLAN_FREE)
    html = render_to_string(
        "lapse_accounts/signup.html",
        {
            "supabase_url": getattr(settings, "SUPABASE_URL", ""),
            "supabase_anon_key": getattr(settings, "SUPABASE_ANON_KEY", ""),
            "data_version": version,
            "as_of": as_of,
            "monthly_limit": monthly,
            "per_minute_limit": per_minute,
            "page_url": request.build_absolute_uri(request.path),
            "footer_lines": public.footer_lines(),
            "terms_version": terms_version(),
        },
    )
    resp = HttpResponse(html, content_type="text/html; charset=utf-8")
    resp["Cache-Control"] = "no-store"
    return resp
