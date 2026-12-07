# Copyright (c) 2025-2026 Sunet.
# Contributor: Kristofer Hallin
#
# This file is part of Sunet Scribe.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import fcntl
import os
import httpx
import tempfile

from html import escape

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.openapi.docs import get_swagger_ui_html
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi_utils.tasks import repeat_every
from starlette.middleware.sessions import SessionMiddleware
from starlette.formparsers import MultiPartParser

from auth.oidc import (
    LoginRefusedError,
    RefreshToken,
    identity_from_token,
    oauth,
    verify_token,
)
from db.analytics import log_page_view
from db.onboarding_attributes import seed_default_attributes
from db.job import job_cleanup
from db.attribute_rules import apply_rule_actions, evaluate_rules
from db.user import (
    notify_new_user_created,
    user_create,
    user_exists,
    user_get_private_key,
    user_get_public_key,
    user_update,
    user_get,
)
from db.customer import check_quota_alerts, send_weekly_usage_reports
from db.group import check_group_quota_alerts

from fastapi.openapi.utils import get_openapi
from routers.admin import router as admin_router
from routers.analytics import router as analytics_router
from routers.announcements import router as announcements_router
from routers.customers import router as customers_router
from routers.external import router as external_router
from routers.feedback import router as feedback_router
from routers.healthcheck import router as healthcheck_router
from routers.job import router as job_router
from routers.quotas import router as quotas_router
from routers.rules import router as rules_router
from routers.transcriber import router as transcriber_router
from routers.user import router as user_router
from routers.videostream import router as videostream_router

from utils.log import get_logger
from utils.settings import get_settings

settings = get_settings()
log = get_logger()

# Multipart uploads (the /transcriber fallback and the mTLS worker/Kaltura
# PUT /job/{user}/{job}/file) are spooled by Starlette on the way in. Route that
# spool off the small root disk onto UPLOAD_TMP_DIR and keep the in-RAM threshold
# low, so the receive phase stays bounded; both handlers then stream from the
# spool one chunk at a time. The /transcriber/stream endpoint uses
# request.stream() and no spool at all. The dir is provisioned by ops.
if settings.UPLOAD_TMP_DIR:
    tempfile.tempdir = settings.UPLOAD_TMP_DIR
MultiPartParser.spool_max_size = 1024 * 1024 * settings.MULTIPART_SPOOL_MAX_SIZE_MB

scheduler = None
scheduler_worker = False
scheduler_lock = None

log.info(f"Starting API: {settings.API_TITLE} {settings.API_VERSION}")

app = FastAPI(
    title=settings.API_TITLE,
    description=settings.API_DESCRIPTION,
    version=settings.API_VERSION,
    secret_key=settings.API_SECRET_KEY,
    docs_url=None,
    openapi_url="/api/openapi.json",
    openapi_tags=[
        {
            "name": "transcriber",
            "description": "Transcription operations",
        },
        {
            "name": "job",
            "description": "Job management operations",
        },
        {
            "name": "user",
            "description": "User management operations",
        },
        {
            "name": "external",
            "description": "External service operations",
        },
        {
            "name": "healthcheck",
            "description": "Healthcheck operations",
        },
        {
            "name": "admin",
            "description": "Administrative operations",
        },
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Keep OIDC state separate from NiceGUI's browser session on the same host.
app.add_middleware(
    SessionMiddleware, settings.API_SECRET_KEY,
    session_cookie="scribe_auth_session", https_only=False,
)


@app.on_event("startup")
def acquire_scheduler_lock() -> None:
    """
    Try to become the scheduler worker via a file lock (post-fork).
    """

    global scheduler_worker, scheduler_lock

    lock_path = os.path.join(tempfile.gettempdir(), "transcribe_scheduler.lock")

    try:
        scheduler_lock = open(lock_path, "w")
        fcntl.flock(scheduler_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        scheduler_worker = True
        log.info("This worker acquired the scheduler lock.")
    except OSError:
        log.info("Another worker holds the scheduler lock.")


# Map (method, route_pattern) to action names for analytics.
# Only mutating/meaningful endpoints are tracked.
ANALYTICS_ROUTE_MAP = {
    ("POST", f"{settings.API_PREFIX}/transcriber"): "upload",
    ("POST", f"{settings.API_PREFIX}/transcriber/stream"): "upload",
    ("DELETE", f"{settings.API_PREFIX}/transcriber/{{job_id}}"): "delete_job",
    ("PUT", f"{settings.API_PREFIX}/transcriber/{{job_id}}"): "transcription",
    (
        "GET",
        f"{settings.API_PREFIX}/transcriber/{{job_id}}/result/{{output_format}}",
    ): "export",
    ("PUT", f"{settings.API_PREFIX}/admin/{{username}}"): "modify_user",
    ("DELETE", f"{settings.API_PREFIX}/admin/{{username}}"): "remove_user",
    ("POST", f"{settings.API_PREFIX}/admin/groups"): "create_group",
    ("PUT", f"{settings.API_PREFIX}/admin/groups/{{group_id}}"): "edit_group",
    ("DELETE", f"{settings.API_PREFIX}/admin/groups/{{group_id}}"): "delete_group",
    (
        "POST",
        f"{settings.API_PREFIX}/admin/groups/{{group_id}}/users/{{username}}",
    ): "add_group_user",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/groups/{{group_id}}/users/{{username}}",
    ): "remove_group_user",
    ("POST", f"{settings.API_PREFIX}/admin/rules"): "create_rule",
    ("PUT", f"{settings.API_PREFIX}/admin/rules/{{rule_id}}"): "edit_rule",
    ("DELETE", f"{settings.API_PREFIX}/admin/rules/{{rule_id}}"): "delete_rule",
    ("POST", f"{settings.API_PREFIX}/admin/attributes"): "create_attribute",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/attributes/{{attribute_id}}",
    ): "delete_attribute",
    ("POST", f"{settings.API_PREFIX}/admin/customers"): "create_customer",
    ("PUT", f"{settings.API_PREFIX}/admin/customers/{{customer_id}}"): "edit_customer",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/customers/{{customer_id}}",
    ): "delete_customer",
    ("POST", f"{settings.API_PREFIX}/admin/announcements"): "create_announcement",
    (
        "PUT",
        f"{settings.API_PREFIX}/admin/announcements/{{announcement_id}}",
    ): "edit_announcement",
    (
        "DELETE",
        f"{settings.API_PREFIX}/admin/announcements/{{announcement_id}}",
    ): "delete_announcement",
}


@app.middleware("http")
async def analytics_middleware(request: Request, call_next):
    """
    Middleware to log page views for analytics on mutating/meaningful endpoints.
    """

    response = await call_next(request)

    if response.status_code < 200 or response.status_code >= 300:
        return response

    route = request.scope.get("route")

    if route is None:
        return response

    action = ANALYTICS_ROUTE_MAP.get((request.method, route.path))
    if action:
        try:
            await log_page_view(f"/action/{action}")
        except Exception:
            pass

    return response


app.include_router(transcriber_router, prefix=settings.API_PREFIX, tags=["transcriber"])
app.include_router(job_router, prefix=settings.API_PREFIX, tags=["job"])
app.include_router(user_router, prefix=settings.API_PREFIX, tags=["user"])
app.include_router(videostream_router, prefix=settings.API_PREFIX, tags=["video"])
app.include_router(external_router, prefix=settings.API_PREFIX, tags=["external"])
app.include_router(healthcheck_router, prefix=settings.API_PREFIX, tags=["healthcheck"])
app.include_router(admin_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(analytics_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(announcements_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(customers_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(quotas_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(rules_router, prefix=settings.API_PREFIX, tags=["admin"])
app.include_router(feedback_router, prefix=settings.API_PREFIX, tags=["feedback"])


def custom_openapi():
    """
    Custom OpenAPI schema with JWT Bearer authentication.

    Returns:
        dict: The OpenAPI schema.
    """

    if app.openapi_schema:
        return app.openapi_schema

    openapi_schema = get_openapi(
        title=settings.API_TITLE,
        version=settings.API_VERSION,
        description="JWT Authentication and Authorization",
        routes=app.routes,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    }
    openapi_schema["security"] = [{"BearerAuth": []}]
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi


@app.on_event("startup")
async def create_api_user() -> None:
    """
    Create the API user with RSA keypair on startup if it does not exist.

    Returns:
        None
    """

    if not await user_exists("api_user"):
        await user_create("api_user", realm="none", user_id="api_user")

    user = await user_get(username="api_user")

    try:
        await user_get_private_key(user["user_id"])
        await user_get_public_key(user["user_id"])
    except Exception:
        await user_update(
            user["user_id"],
            encryption_password=settings.API_PRIVATE_KEY_PASSWORD,
            encryption_settings=True,
        )


def login_refused_page(message: str) -> str:
    """
    Plain page shown when a login is refused, e.g. because the token has no
    username or no realm.
    """

    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Login not possible</title></head>"
        "<body style=\"font-family: sans-serif; max-width: 36rem; margin: 4rem auto; padding: 0 1rem;\">"
        "<h1 style=\"font-size: 1.4rem;\">Login not possible</h1>"
        f"<p>{escape(message)}</p>"
        f"<p><a href=\"{escape(settings.OIDC_FRONTEND_URI or '/', quote=True)}\">Back to the start page</a></p>"
        "</body></html>"
    )


@app.get("/api/auth")
async def auth(request: Request):
    """
    OIDC authentication endpoint.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the frontend with tokens.
    """

    token = await oauth.auth0.authorize_access_token(request)
    userinfo = token.get("userinfo")
    if not userinfo:
        raise ValueError("Failed to get userinfo from token")

    request.session["id_token"] = token["access_token"]

    if "refresh_token" in token:
        request.session["refresh_token"] = token["refresh_token"]

    # Evaluate attribute-based onboarding rules at login time
    try:
        decoded_jwt = await verify_token(id_token=token["access_token"])
        username, realm = identity_from_token(decoded_jwt)

        user = await user_create(
            username=username,
            realm=realm,
            user_id=decoded_jwt["sub"],
            email=decoded_jwt.get("email", ""),
        )
        log.info(f"About to evaluate rules for user {user.get('user_id', '')}.")
        actions = await evaluate_rules(decoded_jwt, user)
        log.info(f"Rule evaluation result for user {user.get('user_id', '')}: {actions}")
        if actions:
            await apply_rule_actions(actions, user)

        # Notify admins if a new user was created without being activated by
        # any rules. Should not send notifications for existing users or users
        # that were activated by rules, to avoid spamming admins with
        # notifications for every login.
        if user.get("created") and not actions.get("activate"):
            await notify_new_user_created(user)
    except LoginRefusedError as refused:
        # Refuse the login outright: sending the user on would only show
        # "Account pending activation" in the UI.
        request.session.pop("id_token", None)
        request.session.pop("refresh_token", None)
        return HTMLResponse(login_refused_page(refused.detail), status_code=403)
    except Exception as e:
        log.warning(f"Rule evaluation at login failed: {e}", exc_info=True)

    url = f"{settings.OIDC_FRONTEND_URI}/?token={token['id_token']}"

    if "refresh_token" in token:
        url += f"&refresh_token={token['refresh_token']}"

    return RedirectResponse(url=url)


@app.get("/api/login")
async def login(request: Request):
    """
    OIDC login endpoint.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the OIDC provider for authentication.
    """

    return await oauth.auth0.authorize_redirect(request, settings.OIDC_REDIRECT_URI)


@app.get("/api/logout")
async def logout(request: Request):
    """
    OIDC logout endpoint.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        RedirectResponse: Redirects to the frontend after logout.
    """

    return RedirectResponse(url=settings.OIDC_FRONTEND_URI)


@app.post("/api/refresh")
async def refresh(request: Request, refresh_token: RefreshToken):
    """
    OIDC token refresh endpoint.

    Parameters:
        request (Request): The incoming HTTP request.
        refresh_token (RefreshToken): The refresh token model.

    Returns:
        JSONResponse: The new access token.
    """
    data = {
        "client_id": settings.OIDC_CLIENT_ID,
        "client_secret": settings.OIDC_CLIENT_SECRET,
        "refresh_token": refresh_token.token,
        "grant_type": "refresh_token",
    }

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                settings.OIDC_REFRESH_URI,
                data=data,
            )
            response.raise_for_status()
    except Exception:
        return JSONResponse({"error": "Failed to refresh token"}, status_code=400)

    token_response = response.json()

    payload = {
        "access_token": token_response["access_token"],
    }

    if token_response.get("refresh_token"):
        payload["refresh_token"] = token_response["refresh_token"]

    return JSONResponse(payload)


SWAGGER_DARK_RULES = """
  body { background-color: #121212; }
  .swagger-ui, .swagger-ui .info .title, .swagger-ui .info li, .swagger-ui .info p,
  .swagger-ui .info table, .swagger-ui label, .swagger-ui .opblock-tag,
  .swagger-ui .opblock .opblock-summary-operation-id,
  .swagger-ui .opblock .opblock-summary-path,
  .swagger-ui .opblock .opblock-summary-path__deprecated,
  .swagger-ui .opblock .opblock-summary-description,
  .swagger-ui .opblock-description-wrapper p, .swagger-ui .opblock-title_normal p,
  .swagger-ui .responses-inner h4, .swagger-ui .responses-inner h5,
  .swagger-ui .response-col_status, .swagger-ui table thead tr td,
  .swagger-ui table thead tr th, .swagger-ui .parameter__name,
  .swagger-ui .parameter__type, .swagger-ui .parameter__in, .swagger-ui .tab li,
  .swagger-ui .col_header, .swagger-ui .model-title, .swagger-ui .model,
  .swagger-ui section.models h4, .swagger-ui .scheme-container .schemes-title,
  .swagger-ui .parameter__name.required span, .swagger-ui .response-col_links {
    color: #e6e6e6 !important;
  }
  .swagger-ui .topbar { background-color: #1e1e1e; }
  .swagger-ui .scheme-container { background-color: #1a1a1a !important; box-shadow: none; }
  .swagger-ui .opblock { background: #1b1b1b; border-color: #2e2e2e; box-shadow: none; }
  .swagger-ui .opblock .opblock-summary { border-color: #2e2e2e; }
  .swagger-ui .opblock .opblock-section-header { background: #242424; box-shadow: none; }
  .swagger-ui .opblock .opblock-section-header h4,
  .swagger-ui .opblock .opblock-section-header label { color: #e6e6e6 !important; }
  .swagger-ui section.models { background: #1b1b1b; border-color: #2e2e2e; }
  .swagger-ui section.models .model-container { background: #242424; }
  .swagger-ui input, .swagger-ui textarea, .swagger-ui select {
    background-color: #242424 !important; color: #e6e6e6 !important; border: 1px solid #444 !important;
  }
  .swagger-ui .btn { color: #e6e6e6; border-color: #555; background: #242424; box-shadow: none; }
  .swagger-ui .btn.authorize, .swagger-ui .btn.execute {
    background-color: #005eb8; color: #fff; border-color: #005eb8;
  }
  .swagger-ui .btn.authorize span { color: #fff; }
  .swagger-ui .btn.authorize svg { fill: #fff; }
  .swagger-ui .highlight-code, .swagger-ui .microlight { background: #0d0d0d !important; }
  .swagger-ui .markdown code, .swagger-ui .renderedMarkdown code {
    background: #0d0d0d; color: #f08d49;
  }
  .swagger-ui .model-box { background: #242424; }
  .swagger-ui .prop-type { color: #8bd0ff; }
  .swagger-ui table.model tr td { color: #cfcfcf; }
  .swagger-ui .tab li.active { color: #fff; }
  .swagger-ui .info a, .swagger-ui a.nostyle, .swagger-ui .info a:hover { color: #4ea3e0; }
  .swagger-ui svg.arrow { fill: #cfcfcf; }
  .swagger-ui .opblock-summary-method { color: #fff; }
  .swagger-ui .errors-wrapper { background: #2a1a1a; border-color: #5a2a2a; }
  .swagger-ui .info .base-url, .swagger-ui .info .title small pre { color: #b0b0b0; }
  /* Schemas section: Swagger's JSON Schema 2020-12 renderer. The name/expand
     buttons default to a light (#efefef) pill and the rows to a light tint —
     recolour them for dark, and make all text in the family light. */
  .swagger-ui article.json-schema-2020-12 { background-color: rgba(255, 255, 255, 0.04) !important; }
  .swagger-ui .json-schema-2020-12-accordion,
  .swagger-ui .json-schema-2020-12-expand-deep-button {
    background-color: #2a2a2a !important; border-color: #444 !important;
  }
  .swagger-ui [class*="json-schema-2020-12"] { color: #e6e6e6 !important; }
  .swagger-ui [class*="json-schema-2020-12"] svg { fill: #cfcfcf !important; }
  /* Type labels (object/string/...) — keep them coloured like light mode, but a
     lighter purple that reads on dark. Declared after the broad rule to win. */
  .swagger-ui .json-schema-2020-12__attribute--primary { color: #afa9ec !important; }
  /* "Available authorizations" modal (Authorize popup) */
  .swagger-ui .dialog-ux .modal-ux { background-color: #1b1b1b !important; border: 1px solid #2e2e2e !important; }
  .swagger-ui .dialog-ux .modal-ux-header { border-bottom-color: #2e2e2e !important; }
  .swagger-ui .dialog-ux .modal-ux-header h3,
  .swagger-ui .dialog-ux .modal-ux-content h4,
  .swagger-ui .dialog-ux .modal-ux-content p,
  .swagger-ui .dialog-ux .modal-ux-content label,
  .swagger-ui .dialog-ux .modal-ux-content .auth-container h4,
  .swagger-ui .dialog-ux .modal-ux-content code,
  .swagger-ui .scopes h2 { color: #e6e6e6 !important; }
  .swagger-ui .dialog-ux .modal-ux-header .close-modal svg { fill: #cfcfcf !important; }
  .swagger-ui .auth-container { border-bottom-color: #2e2e2e !important; }
  .swagger-ui .backdrop-ux { background-color: rgba(0, 0, 0, 0.6) !important; }
"""


def _swagger_theme_css(theme: str) -> str:
    """
    Build the <style> block for the Swagger UI page based on the requested theme.

    Parameters:
        theme (str): "dark", "light", or "auto" (follow the OS preference).

    Returns:
        str: A <style> block (empty-ish for light) to inject into the docs HTML.
    """

    if theme == "light":
        return ""
    if theme == "dark":
        return f"<style>{SWAGGER_DARK_RULES}</style>"
    # auto: follow the viewer's OS/browser colour-scheme preference
    return (
        "<style>@media (prefers-color-scheme: dark) {"
        f"{SWAGGER_DARK_RULES}"
        "}</style>"
    )


@app.get("/api/docs", include_in_schema=False)
async def docs(request: Request) -> HTMLResponse:
    """
    Serve the Swagger UI API documentation, themed via the `theme` query
    parameter ("dark", "light", or "auto") so it follows the user's choice.

    Parameters:
        request (Request): The incoming HTTP request.

    Returns:
        HTMLResponse: The Swagger UI page with the requested theme.
    """

    theme = request.query_params.get("theme", "auto")

    html = get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{settings.API_TITLE} - API documentation",
    ).body.decode("utf-8")
    html = html.replace("</head>", _swagger_theme_css(theme) + "</head>")

    return HTMLResponse(html)


@app.on_event("startup")
@repeat_every(seconds=60 * 60)
def remove_old_jobs() -> None:
    """
    Periodic task to remove old jobs from the database.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    job_cleanup()


@app.on_event("startup")
@repeat_every(seconds=60 * 60)
def check_quota_alerts_task() -> None:
    """
    Periodic task to check block quota consumption and alert admins at 95%+.

    Returns:
        None
    """

    if not scheduler_worker:
        return

    check_quota_alerts()
    check_group_quota_alerts()


@app.on_event("startup")
async def seed_onboarding_attributes_on_startup() -> None:
    """
    Seed default onboarding attributes if the table is empty.
    """

    await seed_default_attributes()


@app.on_event("startup")
def start_scheduler() -> None:
    global scheduler

    if not scheduler_worker:
        return

    scheduler = BackgroundScheduler()
    scheduler.add_job(
        send_weekly_usage_reports,
        CronTrigger(day_of_week="mon", hour=6, minute=0),
        id="send_weekly_usage_reports",
        replace_existing=True,
    )
    scheduler.start()


@app.on_event("shutdown")
def stop_scheduler() -> None:
    if scheduler:
        scheduler.shutdown(wait=False)


@app.on_event("startup")
@repeat_every(seconds=30)
async def flush_usage_statistics():
    from db.usage import flush
    await flush()


@app.on_event("shutdown")
async def flush_final_usage_statistics():
    from db.usage import flush
    await flush()
