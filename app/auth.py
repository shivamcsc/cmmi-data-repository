"""
Authentication, roles and the approval chain.

Roles, least to most senior:

    uploader       upload sheets and see their own. Cannot approve or delete.
    vertical_head  FIRST approval, and only for the projects assigned to them.
    admin          SECOND and final approval, manages sign-ins, and the ONLY
                   role that deletes. Also the only role that may see the
                   organogram and hierarchy pages.

Seniority runs uploader < vertical_head < admin. Each approval stage belongs
to exactly one role, so no one can give two approvals in a row and the two
sign-offs stay independent.

A sheet moves

    pending_vertical -> pending_admin -> approved

and only a fully approved sheet appears in Browse and the CSV exports. Whoever
may approve a stage may also reject at it, which records who rejected it and why.

Uploads lists every project's sheets, at whatever stage, to every signed-in
person -- visibility is not scoped by role. scope_uploads instead narrows who
may *act*: a vertical head's own pending-count and rejected-count only cover
their assigned projects, and can_approve still checks covers_project before
letting anyone sign off a stage.

The Sheets Library is separate again: any signed-in person, of any role, can
open or download any sheet there -- it is read-only browsing, not the queue.

Passwords are stored as PBKDF2-HMAC-SHA256 with a per-password salt. A new
account is created with must_change_password set, so the first sign-in forces
the person to replace whatever the administrator handed them.
"""
import base64
import hashlib
import hmac
import os
import secrets

from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

# --- roles ----------------------------------------------------------------
UPLOADER = "uploader"
VERTICAL_HEAD = "vertical_head"
ADMIN = "admin"

ROLES = [UPLOADER, VERTICAL_HEAD, ADMIN]

#: seniority, low to high. Deleting does not follow this -- see can_delete.
ROLE_RANK = {UPLOADER: 1, VERTICAL_HEAD: 2, ADMIN: 3}
ROLE_LABELS = {
    UPLOADER: "Uploader",
    VERTICAL_HEAD: "Vertical Head",
    ADMIN: "Administrator",
}
ROLE_HELP = {
    UPLOADER: "Uploads sheets. Cannot approve or delete.",
    VERTICAL_HEAD: "First approval, for their assigned projects.",
    ADMIN: "Final approval for any project, manages sign-ins, and the only role that can delete.",
}

# --- approval stages ------------------------------------------------------
PENDING_VERTICAL = "pending_vertical"
PENDING_ADMIN = "pending_admin"
APPROVED = "approved"
REJECTED = "rejected"

STAGE_LABELS = {
    PENDING_VERTICAL: "Awaiting Vertical Head",
    PENDING_ADMIN: "Awaiting Admin",
    APPROVED: "Approved",
    REJECTED: "Rejected",
}

#: which role approves which stage, and what the sheet becomes once they do
STAGE_APPROVER = {
    PENDING_VERTICAL: VERTICAL_HEAD,
    PENDING_ADMIN: ADMIN,
}
NEXT_STAGE = {
    PENDING_VERTICAL: PENDING_ADMIN,
    PENDING_ADMIN: APPROVED,
}

ITERATIONS = 200_000


# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------
def hash_password(password, salt=None):
    """'pbkdf2_sha256$<iterations>$<salt>$<hash>'."""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (ITERATIONS, salt,
                                       base64.b64encode(digest).decode())


def verify_password(password, stored):
    if not stored or stored.count("$") != 3:
        return False
    _algorithm, iterations, salt, expected = stored.split("$")
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations))
    return hmac.compare_digest(base64.b64encode(digest).decode(), expected)


def password_problem(password, confirm=None):
    """Return a message when the password is unacceptable, else None."""
    if confirm is not None and password != confirm:
        return "The two passwords do not match."
    if len(password or "") < 8:
        return "Choose a password of at least 8 characters."
    if password.lower() in ("password", "12345678", "central@123", "cmmi@123", "changeme"):
        return "That password is too easy to guess."
    return None


def temporary_password():
    """A readable one-off password for a new account."""
    return "Central-" + secrets.token_urlsafe(6)


def session_secret():
    """Stable across restarts when SECRET_KEY is set, random otherwise."""
    return os.getenv("SECRET_KEY") or secrets.token_hex(32)


# --------------------------------------------------------------------------
# Request helpers
# --------------------------------------------------------------------------
def load_user(request, db):
    """The signed-in User, or None. Cached on the request."""
    from app.models import User

    if getattr(request.state, "_user_loaded", False):
        return request.state.user
    user_id = request.session.get("user_id")
    user = db.get(User, user_id) if user_id else None
    if user is not None and not user.is_active:
        user = None
    request.state.user = user
    request.state._user_loaded = True
    return user


class NotAuthenticated(Exception):
    """Raised so the caller can redirect to the sign-in page."""


class NotPermitted(Exception):
    def __init__(self, message="You do not have access to that."):
        self.message = message
        super().__init__(message)


def redirect_to_login(request):
    target = request.url.path
    if request.url.query:
        target += "?" + request.url.query
    return RedirectResponse("/login?next=" + target, status_code=303)


# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------
def can_upload(user):
    """
    Sending a sheet in belongs to the uploader. The administrator keeps it too,
    because they load the back catalogue and stand in when a team cannot --
    and the chain still holds, since the admin gives only the SECOND sign-off
    and the vertical head must pass it first.
    """
    return user is not None and user.role in (UPLOADER, ADMIN)


def can_delete(user):
    """Deleting is the administrator's alone."""
    return user is not None and user.role == ADMIN


def can_manage_users(user):
    return user is not None and user.role == ADMIN


def can_manage_projects(user):
    """
    Adding a project opens a track for uploading, so it stays with the
    administrator -- the same role that creates the sign-ins which will
    then be assigned to it.
    """
    return user is not None and user.role == ADMIN


def can_see_activity(user):
    """
    Who may read the trail of who did what.

    The administrator keeps track of the chain and signs the final approval.
    A vertical head's own queue is on Uploads already.
    """
    return user is not None and user.role == ADMIN


def can_see_organogram(user):
    """Who may see the vertical organogram and the reporting hierarchy."""
    return user is not None and user.role == ADMIN


def approves_stage(user, stage):
    """
    True when this person signs off the given stage.

    Each stage belongs to one role only, so an administrator cannot also give
    the vertical head's approval and thereby sign off twice.
    """
    if user is None or stage not in STAGE_APPROVER:
        return False
    return user.role == STAGE_APPROVER[stage]


def covers_project(user, project_id):
    """
    Vertical heads only act on the projects assigned to them. A vertical head
    with no assignments yet covers none, so access is granted deliberately
    rather than by omission.
    """
    if user is None:
        return False
    if user.role == ADMIN:
        return True
    if user.role == VERTICAL_HEAD:
        return project_id in {p.id for p in user.projects}
    return False


def can_approve(user, upload):
    """Whether this person can act on this upload right now."""
    if upload is None or upload.stage not in STAGE_APPROVER:
        return False
    if not approves_stage(user, upload.stage):
        return False
    if upload.stage == PENDING_VERTICAL and user.role == VERTICAL_HEAD:
        return covers_project(user, upload.project_id)
    return True


def scope_uploads(query, model, user):
    """
    Narrow a query over uploads to what this person is allowed to see:
    an uploader sees their own, a vertical head sees their projects, and
    an administrator sees everything.
    """
    if user is None:
        return query.where(model.id.is_(None))
    if user.role == UPLOADER:
        return query.where(model.uploaded_by_id == user.id)
    if user.role == VERTICAL_HEAD:
        ids = [p.id for p in user.projects]
        if not ids:
            return query.where(model.id.is_(None))
        return query.where(model.project_id.in_(ids))
    return query


def may_see_upload(user, upload):
    """
    Whether this person may open a sheet's detail page or download the
    original file. That is read-only and open to any signed-in person of
    any role -- the Sheets Library lists every sheet regardless of who
    uploaded it. scope_uploads, not this, is what keeps the approval queue
    (Uploads) limited to an uploader's own sheets or a vertical head's
    assigned projects.
    """
    return user is not None and upload is not None


def visible_projects(db, user):
    """
    Projects this person may file sheets against.

    An uploader or vertical head with specific projects assigned (the
    administrator does this on Sign-ins -- designate them "Project Manager"
    for one project there if that is their job) is restricted to those; one
    with none assigned yet can file against anything, same as before this was
    added, so existing accounts keep working unchanged.
    """
    from app.models import Project

    if user is None:
        return []
    if user.role in (UPLOADER, VERTICAL_HEAD) and user.projects:
        return sorted(user.projects, key=lambda p: p.name)
    return list(db.scalars(select(Project).order_by(Project.name)))
