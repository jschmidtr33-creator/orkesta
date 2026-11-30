"""API de la plataforma: autenticación, espacio de trabajo, equipo, auditoría y sitio público."""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from orkesta.core.config import get_settings
from orkesta.core.db import set_context
from orkesta.core.security import (
    PasswordPolicyError,
    new_token,
    read_state,
    sign_state,
    token_hash,
)
from orkesta.core.web import (
    REFRESH_COOKIE,
    CurrentPrincipal,
    Db,
    Principal,
    RateLimiter,
    clear_auth_cookies,
    client_ip,
    require_platform_admin,
    require_roles,
    set_auth_cookies,
)
from orkesta.crm import service as crm_service
from orkesta.data import service as data_service
from orkesta.platform import google
from orkesta.platform import service as svc
from orkesta.platform.models import (
    ROLE_HELP,
    ROLE_LABELS,
    AuditLog,
    AuthSession,
    DemoRequest,
    Invitation,
    LoginAttempt,
    Membership,
    TeamAssignment,
    Tenant,
    User,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")
demo_limiter = RateLimiter(limit=5, window_seconds=3600)
register_limiter = RateLimiter(limit=10, window_seconds=3600)
GOOGLE_STATE_COOKIE = "ork_gs"

Admin = Annotated[Principal, Depends(require_roles("admin"))]
Manager = Annotated[Principal, Depends(require_roles("admin", "supervisor"))]
Member = Annotated[Principal, Depends(require_roles("admin", "supervisor", "vendedor"))]
PlatformAdmin = Annotated[Principal, Depends(require_platform_admin)]


def _fail(exc: Exception) -> HTTPException:
    status = exc.status if isinstance(exc, svc.PlatformError) else 400
    return HTTPException(status, str(exc))


# --- Esquemas ------------------------------------------------------------------------------


class RegisterIn(BaseModel):
    company: str = Field(max_length=160)
    full_name: str = Field(max_length=200)
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)


class LoginIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)


class WorkspaceIn(BaseModel):
    name: str = Field(max_length=160)


class SwitchIn(BaseModel):
    tenant_id: uuid.UUID


class InviteIn(BaseModel):
    email: str = Field(max_length=320)
    role: str


class MemberPatch(BaseModel):
    role: str | None = None
    active: bool | None = None


class AcceptIn(BaseModel):
    full_name: str = Field(default="", max_length=200)
    password: str | None = Field(default=None, max_length=200)


class DemoIn(BaseModel):
    name: str = Field(max_length=160)
    email: str = Field(max_length=320)
    company: str = Field(max_length=160)
    job_title: str = Field(default="", max_length=160)
    country: str = Field(default="", max_length=80)
    message: str = Field(default="", max_length=2000)
    # Motivo del formulario de contacto: demo, pregunta, precios o alianza.
    topic: str = Field(default="demo", max_length=20)
    consent: bool = False


def _trial(t: Tenant) -> str | None:
    return t.trial_ends_at.isoformat() if t.plan == "demo" and t.trial_ends_at else None


def _with_logos(db: Db, user: User, workspaces: list[dict[str, Any]],
                tenant_id: uuid.UUID | None) -> None:  # fmt: skip
    """El logo de cada empresa (de su marca de propuestas) para mostrarlo en el menú. Solo se
    leen las empresas de las que la persona es miembro activo."""
    from orkesta.core.assets import relative
    from orkesta.core.db import set_context
    from orkesta.proposals.models import ProposalBrand

    for w in workspaces:
        set_context(db, tenant_id=uuid.UUID(w["id"]), user_id=user.id)
        brand = db.get(ProposalBrand, uuid.UUID(w["id"]))
        w["logo_url"] = relative(str((brand.data if brand else {}).get("logo_url") or ""))
    set_context(db, tenant_id=tenant_id, user_id=user.id)


def _session_payload(db: Db, user: User, tenant_id: uuid.UUID | None) -> dict[str, Any]:
    workspaces = [
        {
            "id": str(t.id),
            "name": t.name,
            "role": m.role,
            "role_label": ROLE_LABELS[m.role],
            "plan": t.plan,
            "trial_ends_at": _trial(t),
        }
        for m, t in svc.active_memberships(db, user.id)
    ]
    _with_logos(db, user, workspaces, tenant_id)
    current = next((w for w in workspaces if w["id"] == str(tenant_id)), None)
    return {
        "user": {
            "id": str(user.id),
            "email": user.email,
            "full_name": user.full_name,
            "job_title": user.job_title or "",
            "avatar_url": user.avatar_url,
            "platform_admin": user.is_platform_admin,
            "has_password": user.password_hash is not None,
            "can_create_workspace": svc.many_workspaces(user)
            or (not workspaces and not _signup_closed(db)),
        },
        "workspace": current,
        "workspaces": workspaces,
    }


def _issue(db: Db, tokens: svc.Tokens, response: Response) -> dict[str, Any]:
    set_auth_cookies(response, tokens.access, tokens.refresh)
    user = db.get(User, tokens.claims.user_id)
    assert user is not None  # noqa: S101
    return _session_payload(db, user, tokens.claims.tenant_id)


# --- Autenticación -------------------------------------------------------------------------


@router.get("/health")
def health() -> dict[str, str]:
    # Render expone el commit desplegado; la app lo usa para avisar que hay versión nueva.
    from orkesta.concertino import embed

    model = "instalado" if (embed.DEFAULT_DIR / "model.onnx").is_file() else "no"
    return {"status": "ok", "version": os.environ.get("RENDER_GIT_COMMIT", "dev")[:12],
            "concertino_model": model}  # fmt: skip


@router.get("/public/pricing")
def public_pricing(db: Db) -> dict[str, Any]:
    """Precios y paquetes para la página pública (los define la administración)."""
    from orkesta.admin.service import public_pricing as pricing

    return pricing(db)


@router.get("/auth/config")
def auth_config(db: Db) -> dict[str, Any]:
    from orkesta.admin.service import app_settings

    app = app_settings(db)
    return {
        "google": get_settings().google_enabled,
        "signup_open": app["signup_open"],
        "maintenance": app["maintenance"],
        "maintenance_message": app["maintenance_message"],
        "announcement": app["announcement"] if app["announcement"]["active"] else None,
    }


CLOSED = (
    "ORKESTA funciona solo por invitación. "
    "Solicita una demo y te enviaremos el acceso de tu empresa."
)


def _signup_closed(db: Db) -> bool:
    from orkesta.admin.service import app_settings

    return not app_settings(db)["signup_open"]


@router.post("/auth/register")
def register(body: RegisterIn, request: Request, response: Response, db: Db) -> dict[str, Any]:
    ip = client_ip(request)
    register_limiter.check(ip or "?")
    if _signup_closed(db):
        raise HTTPException(403, CLOSED)
    try:
        user, tenant = svc.register(
            db, company=body.company, full_name=body.full_name, email=body.email,
            password=body.password, ip=ip,
        )  # fmt: skip
        tokens = svc.start_session(
            db, user, tenant_id=tenant.id, user_agent=request.headers.get("user-agent"), ip=ip
        )
    except (svc.PlatformError, PasswordPolicyError) as exc:
        db.rollback()
        raise _fail(exc) from exc
    return _issue(db, tokens, response)


@router.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response, db: Db) -> Any:
    try:
        user = svc.authenticate(db, email=body.email, password=body.password,
                                ip=client_ip(request))  # fmt: skip
    except svc.PlatformError as exc:
        # El intento fallido se guarda igual (límite de intentos).
        db.commit()
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    if user.mfa_enabled:
        # Segundo paso: el código de la app de autenticación.
        return {"mfa_required": True, "mfa_token": sign_state({"uid": str(user.id), "p": "mfa"}, 5)}
    try:
        tokens = svc.start_session(db, user, user_agent=request.headers.get("user-agent"),
                                   ip=client_ip(request))  # fmt: skip
    except svc.PlatformError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    return _issue(db, tokens, response)


# --- Recuperar la contraseña ------------------------------------------------------------------

reset_limiter = RateLimiter(5, 3600)
RESET_MINUTES = 60


def _fingerprint(user: User) -> str:
    """Cambia en cuanto cambia la contraseña: el enlace sirve una sola vez."""
    import hashlib

    return hashlib.sha256((user.password_hash or "sin-clave").encode()).hexdigest()[:16]


def reset_link(request: Request, user: User) -> str:
    token = sign_state({"uid": str(user.id), "p": "reset", "fp": _fingerprint(user)},
                       RESET_MINUTES)  # fmt: skip
    base = get_settings().public_base_url.rstrip("/") or str(request.base_url).rstrip("/")
    return f"{base}/app/restablecer/{token}"


def send_reset(db: Db, request: Request, user: User) -> bool:
    from orkesta.core import system_mail

    link = reset_link(request, user)
    first = (user.full_name or "").split(" ")[0]
    text = (
        f"Hola{(' ' + first) if first else ''}:\n\n"
        "Recibimos una solicitud para restablecer tu contraseña de ORKESTA. "
        f"Crea una nueva en este enlace (vence en {RESET_MINUTES} minutos):\n\n{link}\n\n"
        "Si no lo pediste, ignora este correo: tu contraseña sigue igual.\n\nEquipo ORKESTA"
    )
    return system_mail.send(db, to=user.email, subject="Restablece tu contraseña de ORKESTA",
                            text=text)  # fmt: skip


class ForgotIn(BaseModel):
    email: str = Field(max_length=320)


@router.post("/auth/password/forgot")
def forgot_password(body: ForgotIn, request: Request, db: Db) -> dict[str, Any]:
    """Siempre responde igual, exista o no la cuenta (no revela quién tiene cuenta)."""
    reset_limiter.check(client_ip(request) or "?")
    email = svc.normalize_email(body.email)
    user = db.scalar(select(User).where(User.email == email))
    if user is not None and user.is_active:
        sent = send_reset(db, request, user)
        if not sent:
            logger.warning("password_reset_not_sent")
    return {"ok": True}


class ResetIn(BaseModel):
    token: str = Field(max_length=2000)
    password: str = Field(max_length=200)


@router.post("/auth/password/reset")
def reset_password(body: ResetIn, request: Request, db: Db) -> dict[str, Any]:
    from orkesta.core.security import hash_password, validate_password

    data = read_state(body.token)
    user = db.get(User, uuid.UUID(data["uid"])) if data and data.get("p") == "reset" else None
    if user is None or not user.is_active or data is None or data.get("fp") != _fingerprint(user):
        raise HTTPException(400, "El enlace venció o ya se usó. Pide uno nuevo.")
    try:
        validate_password(body.password)
    except PasswordPolicyError as exc:
        raise HTTPException(422, str(exc)) from exc
    user.password_hash = hash_password(body.password)
    # Por seguridad se cierran todas sus sesiones abiertas.
    db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    return {"ok": True, "email": user.email}


class MfaIn(BaseModel):
    token: str = Field(max_length=2000)
    code: str = Field(max_length=20)


mfa_limiter = RateLimiter(8, 300)


@router.post("/auth/mfa")
def login_mfa(body: MfaIn, request: Request, response: Response, db: Db) -> Any:
    mfa_limiter.check(f"mfa:{client_ip(request)}")
    data = read_state(body.token)
    if not data or data.get("p") != "mfa":
        return JSONResponse({"detail": "El tiempo para el código venció. Inicia sesión de nuevo."},
                            status_code=401)  # fmt: skip
    user = db.get(User, uuid.UUID(data["uid"]))
    if user is None or not user.is_active:
        return JSONResponse({"detail": "Inicia sesión de nuevo."}, status_code=401)
    if not svc.check_mfa(user, body.code):
        db.add(LoginAttempt(email=user.email, ip=client_ip(request), succeeded=False))
        db.commit()
        return JSONResponse({"detail": "El código no es correcto."}, status_code=401)
    try:
        tokens = svc.start_session(db, user, user_agent=request.headers.get("user-agent"),
                                   ip=client_ip(request))  # fmt: skip
    except svc.PlatformError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    return _issue(db, tokens, response)


@router.post("/auth/refresh")
def refresh(request: Request, response: Response, db: Db) -> Any:
    token = request.cookies.get(REFRESH_COOKIE)
    if not token:
        raise HTTPException(401, "Inicia sesión.")
    try:
        tokens = svc.refresh_session(db, token, ip=client_ip(request))
    except svc.PlatformError as exc:
        db.commit()  # una reutilización sospechosa ya revocó las sesiones
        failed = JSONResponse({"detail": str(exc)}, status_code=exc.status)
        clear_auth_cookies(failed)
        return failed
    return _issue(db, tokens, response)


@router.post("/auth/logout")
def logout(request: Request, response: Response, db: Db) -> dict[str, bool]:
    svc.end_session(db, request.cookies.get(REFRESH_COOKIE))
    clear_auth_cookies(response)
    return {"ok": True}


@router.get("/auth/me")
def me(principal: CurrentPrincipal, db: Db) -> dict[str, Any]:
    return _session_payload(db, principal.user, principal.tenant.id if principal.tenant else None)


@router.get("/auth/session")
def current_session(request: Request, response: Response, db: Db) -> dict[str, Any] | None:
    """Sesión actual sin errores cuando no la hay (la app lo consulta al abrir). Si el acceso
    venció pero el token de refresco sigue vigente, la renueva aquí mismo."""
    from orkesta.core.web import current_principal

    try:
        principal = current_principal(request, db)
    except HTTPException:
        db.rollback()
        token = request.cookies.get(REFRESH_COOKIE)
        if not token:
            return None
        try:
            tokens = svc.refresh_session(db, token, ip=client_ip(request))
        except svc.PlatformError:
            db.commit()
            clear_auth_cookies(response)
            return None
        return _issue(db, tokens, response)
    return _session_payload(db, principal.user, principal.tenant.id if principal.tenant else None)


@router.post("/auth/switch")
def switch_workspace(
    body: SwitchIn, request: Request, response: Response, principal: CurrentPrincipal, db: Db
) -> dict[str, Any]:
    svc.end_session(db, request.cookies.get(REFRESH_COOKIE))
    try:
        tokens = svc.start_session(
            db, principal.user, tenant_id=body.tenant_id,
            user_agent=request.headers.get("user-agent"), ip=client_ip(request),
        )  # fmt: skip
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    return _issue(db, tokens, response)


@router.get("/auth/google/start")
def google_start(next: str = "/app") -> Response:  # noqa: A002 - nombre del parámetro público
    if not get_settings().google_enabled:
        return RedirectResponse("/app/ingresar?error=google_pendiente", status_code=303)
    url, state = google.authorization_url(next)
    response = RedirectResponse(url, status_code=303)
    response.set_cookie(
        GOOGLE_STATE_COOKIE, state, httponly=True, secure=get_settings().is_deployed,
        samesite="lax", max_age=600, path="/api/auth/google",
    )  # fmt: skip
    return response


@router.get("/auth/google/callback")
def google_callback(
    request: Request, db: Db, code: str = "", state: str = "", error: str = ""
) -> Response:
    if error or not code:
        return RedirectResponse("/app/ingresar?error=google_cancelado", status_code=303)
    try:
        identity, next_path = google.exchange_code(
            code, state, request.cookies.get(GOOGLE_STATE_COOKIE)
        )
    except google.GoogleAuthError:
        return RedirectResponse("/app/ingresar?error=google", status_code=303)
    user = db.scalar(select(User).where(User.google_sub == identity.sub))
    if user is None:
        user = db.scalar(select(User).where(User.email == identity.email))
        if user is not None:
            user.google_sub = identity.sub  # mismo correo verificado por Google: se vincula
        elif _signup_closed(db):
            return RedirectResponse("/app/ingresar?error=registro_cerrado", status_code=303)
        else:
            user = svc.create_user(
                db, email=identity.email, full_name=identity.name, google_sub=identity.sub
            )
    if not user.is_active:
        return RedirectResponse("/app/ingresar?error=cuenta_inactiva", status_code=303)
    if user.mfa_enabled:
        token = sign_state({"uid": str(user.id), "p": "mfa"}, 5)
        response = RedirectResponse(f"/app/ingresar?mfa={token}", status_code=303)
        response.delete_cookie(GOOGLE_STATE_COOKIE, path="/api/auth/google")
        return response
    tokens = svc.start_session(
        db, user, user_agent=request.headers.get("user-agent"), ip=client_ip(request)
    )
    target = next_path if tokens.claims.tenant_id else "/app/bienvenida"
    response = RedirectResponse(target, status_code=303)
    set_auth_cookies(response, tokens.access, tokens.refresh)
    response.delete_cookie(GOOGLE_STATE_COOKIE, path="/api/auth/google")
    return response


# --- Espacio de trabajo --------------------------------------------------------------------


@router.post("/workspaces")
def create_workspace(
    body: WorkspaceIn, request: Request, response: Response, principal: CurrentPrincipal, db: Db
) -> dict[str, Any]:
    if _signup_closed(db) and not svc.many_workspaces(principal.user):
        raise HTTPException(403, CLOSED)
    try:
        svc.ensure_single_workspace(db, principal.user)
        tenant = svc.create_tenant(db, owner=principal.user, name=body.name, ip=client_ip(request))
        tokens = svc.start_session(
            db, principal.user, tenant_id=tenant.id,
            user_agent=request.headers.get("user-agent"), ip=client_ip(request),
        )  # fmt: skip
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    return _issue(db, tokens, response)


@router.patch("/workspace")
def rename_workspace(
    body: WorkspaceIn, request: Request, principal: Admin, db: Db
) -> dict[str, str]:
    name = body.name.strip()
    if len(name) < 2:
        raise HTTPException(400, "Escribe el nombre de la empresa.")
    tenant = principal.tenant
    assert tenant is not None  # noqa: S101
    previous, tenant.name = tenant.name, name
    svc.audit(
        db, tenant_id=tenant.id, actor_id=principal.user.id, action="workspace.renamed",
        ip=client_ip(request), before=previous, after=name,
    )  # fmt: skip
    return {"name": tenant.name}


# --- Equipo --------------------------------------------------------------------------------


@router.get("/team")
def team(principal: Member, db: Db) -> dict[str, Any]:
    tid = principal.tenant_id
    members = db.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == tid)
        .order_by(User.full_name, User.email)
    ).tuples()
    invitations = db.scalars(
        select(Invitation)
        .where(
            Invitation.tenant_id == tid,
            Invitation.accepted_at.is_(None),
            Invitation.revoked_at.is_(None),
            Invitation.expires_at > func.now(),
        )
        .order_by(Invitation.created_at.desc())
    )
    manages: dict[uuid.UUID, list[str]] = {}
    for manager_id, member_id in db.execute(
        select(TeamAssignment.manager_id, TeamAssignment.member_id).where(
            TeamAssignment.tenant_id == tid
        )
    ).tuples():
        manages.setdefault(manager_id, []).append(str(member_id))
    return {
        "roles": [{"value": k, "label": v, "help": ROLE_HELP[k]} for k, v in ROLE_LABELS.items()],
        "members": [
            {
                "id": str(m.id),
                "user_id": str(u.id),
                "full_name": u.full_name,
                "email": u.email,
                "job_title": u.job_title or "",
                "avatar_url": u.avatar_url,
                "role": m.role,
                "active": m.status == "active",
                "is_me": u.id == principal.user.id,
                "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
                "manages": manages.get(u.id, []) if m.role == "supervisor" else [],
            }
            for m, u in members
        ],
        "invitations": [
            {
                "id": str(i.id),
                "email": i.email,
                "role": i.role,
                "expires_at": i.expires_at.isoformat(),
            }
            for i in invitations
        ],
    }


@router.post("/team/invitations")
def invite(body: InviteIn, request: Request, principal: Admin, db: Db) -> dict[str, Any]:
    try:
        invitation, token = svc.invite(
            db, tenant_id=principal.tenant_id, inviter_id=principal.user.id,
            email=body.email, role=body.role, ip=client_ip(request),
        )  # fmt: skip
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    return _deliver_invitation(db, request, principal, invitation, token)


def _deliver_invitation(
    db: Db, request: Request, principal: Principal, invitation: Invitation, token: str
) -> dict[str, Any]:
    from orkesta.platform import invite_mail

    base = get_settings().public_base_url.rstrip("/") or str(request.base_url).rstrip("/")
    link = f"{base}/app/invitacion/{token}"
    db.flush()
    problem = invite_mail.send(db, tenant_id=principal.tenant_id, inviter=principal.user,
                               invitation=invitation, link=link)  # fmt: skip
    return {"id": str(invitation.id), "link": link, "emailed": problem is None,
            "email_note": problem or f"Enviamos la invitación a {invitation.email}."}  # fmt: skip


@router.post("/team/invitations/{invitation_id}/resend")
def resend(invitation_id: uuid.UUID, request: Request, principal: Admin, db: Db) -> dict[str, Any]:
    """Vuelve a enviar la invitación con un enlace nuevo (el anterior deja de servir)."""
    invitation = db.get(Invitation, invitation_id)
    if (invitation is None or invitation.tenant_id != principal.tenant_id
            or invitation.accepted_at or invitation.revoked_at):  # fmt: skip
        raise HTTPException(404, "Esa invitación ya no está vigente.")
    token = new_token()
    invitation.token_hash = token_hash(token)
    invitation.expires_at = datetime.now(UTC) + timedelta(days=get_settings().invitation_days)
    return _deliver_invitation(db, request, principal, invitation, token)


@router.delete("/team/invitations/{invitation_id}")
def revoke(invitation_id: uuid.UUID, principal: Admin, db: Db) -> dict[str, bool]:
    try:
        svc.revoke_invitation(
            db, tenant_id=principal.tenant_id, actor_id=principal.user.id,
            invitation_id=invitation_id,
        )  # fmt: skip
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    return {"ok": True}


@router.patch("/team/members/{membership_id}")
def update_member(
    membership_id: uuid.UUID, body: MemberPatch, principal: Admin, db: Db
) -> dict[str, bool]:
    try:
        svc.update_member(
            db, tenant_id=principal.tenant_id, actor_id=principal.user.id,
            membership_id=membership_id, role=body.role, active=body.active,
        )  # fmt: skip
    except svc.PlatformError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"ok": True}


class AssignmentsIn(BaseModel):
    member_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)


@router.put("/team/members/{membership_id}/assignments")
def set_assignments(
    membership_id: uuid.UUID, body: AssignmentsIn, principal: Admin, db: Db
) -> dict[str, Any]:
    """Personas a cargo de una jefatura: verá su trabajo (sin poder modificarlo)."""
    try:
        assigned = svc.set_assignments(
            db, tenant_id=principal.tenant_id, actor_id=principal.user.id,
            membership_id=membership_id, member_ids=body.member_ids,
        )  # fmt: skip
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    return {"manages": [str(u) for u in assigned]}


@router.get("/invitations/{token}")
def invitation_info(token: str, db: Db) -> dict[str, str]:
    try:
        invitation, tenant = svc.find_invitation(db, token)
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    exists = db.scalar(select(User.id).where(User.email == invitation.email)) is not None
    return {
        "workspace": tenant.name,
        "email": invitation.email,
        "role": ROLE_LABELS[invitation.role],
        "account_exists": "yes" if exists else "no",
    }


@router.post("/invitations/{token}/accept")
def accept(
    token: str, body: AcceptIn, request: Request, response: Response, db: Db
) -> dict[str, Any]:
    from orkesta.core.security import read_access_token
    from orkesta.core.web import ACCESS_COOKIE

    claims = read_access_token(request.cookies.get(ACCESS_COOKIE, ""))
    current = db.get(User, claims.user_id) if claims else None
    try:
        user = svc.accept_invitation(
            db, token=token, user=current, full_name=body.full_name, password=body.password,
            ip=client_ip(request),
        )  # fmt: skip
        tokens = svc.start_session(
            db, user, tenant_id=user.last_tenant_id,
            user_agent=request.headers.get("user-agent"), ip=client_ip(request),
        )  # fmt: skip
    except (svc.PlatformError, PasswordPolicyError) as exc:
        db.rollback()
        raise _fail(exc) from exc
    return _issue(db, tokens, response)


# --- Auditoría e inicio --------------------------------------------------------------------


ACTION_LABELS = {
    "profile.mfa_on": "activó la doble verificación",
    "profile.mfa_off": "desactivó la doble verificación",
    "profile.updated": "actualizó su perfil",
    "profile.photo": "cambió su foto de perfil",
    "profile.password": "cambió su contraseña",
    "automation.created": "creó una automatización",
    "mailbox.connected": "conectó un buzón de Gmail",
    "mailbox.removed": "desconectó un buzón de Gmail",
    "campaign.created": "creó una campaña",
    "campaign.launch": "lanzó una campaña",
    "campaign.deleted": "borró una campaña",
    "campaign.pause": "pausó una campaña",
    "campaign.resume": "reanudó una campaña",
    "proposal.created": "creó una propuesta comercial",
    "enrichment.started": "inició un enriquecimiento de contactos",
    "deal.created": "creó una oportunidad",
    "deal.deleted": "eliminó una oportunidad",
    "validation.started": "inició una validación de correos",
    "research.started": "inició una investigación de prospectos",
    "research.saved": "guardó decisores investigados en Contactos",
    "tenant.created": "creó el espacio de trabajo",
    "workspace.renamed": "cambió el nombre de la empresa",
    "member.invited": "invitó a una persona",
    "member.updated": "cambió el rol o el acceso de un miembro",
    "team.assigned": "asignó personas a una jefatura",
    "invitation.accepted": "aceptó una invitación",
    "invitation.revoked": "anuló una invitación",
    "contacts.imported": "importó una base de contactos",
    "contacts.exported": "exportó contactos",
    "contacts.deleted": "eliminó contactos",
    "contact.created": "creó un contacto",
    "contact.updated": "editó un contacto",
}


@router.get("/audit")
def audit_log(principal: Manager, db: Db, limit: int = 50) -> list[dict[str, Any]]:
    rows = db.execute(
        select(AuditLog, User)
        .outerjoin(User, User.id == AuditLog.actor_user_id)
        .where(AuditLog.tenant_id == principal.tenant_id)
        .order_by(AuditLog.created_at.desc())
        .limit(max(1, min(limit, 200)))
    ).tuples()
    return [
        {
            "id": str(a.id),
            "at": a.created_at.isoformat(),
            "actor": (u.full_name or u.email) if u else "Sistema",
            "actor_avatar": u.avatar_url if u else None,
            "action": a.action,
            "label": ACTION_LABELS.get(a.action, a.action),
            "detail": a.detail,
        }
        for a, u in rows
    ]


@router.get("/dashboard/summary")
def dashboard(principal: Member, db: Db) -> dict[str, Any]:
    tid = principal.tenant_id
    members = db.scalar(
        select(func.count())
        .select_from(Membership)
        .where(Membership.tenant_id == tid, Membership.status == "active")
    )
    pending = db.scalar(
        select(func.count())
        .select_from(Invitation)
        .where(
            Invitation.tenant_id == tid,
            Invitation.accepted_at.is_(None),
            Invitation.revoked_at.is_(None),
            Invitation.expires_at > func.now(),
        )
    )
    # Indicadores comerciales: ``None`` = el módulo todavía no existe (no se inventan cifras).
    crm_metrics = crm_service.metrics(db, tid)
    from orkesta.crm.models import Deal
    from orkesta.data.models import Contact

    now = datetime.now(UTC)
    week = db.scalar(
        select(func.count()).select_from(Contact)
        .where(Contact.tenant_id == tid, Contact.created_at >= now - timedelta(days=7))
    )  # fmt: skip
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    won_month = db.execute(
        select(Deal.currency, func.count(), func.coalesce(func.sum(Deal.value), 0))
        .where(Deal.tenant_id == tid, Deal.status == "won", Deal.closed_at >= month_start)
        .group_by(Deal.currency)
    ).all()  # fmt: skip
    return {
        "contacts_week": int(week or 0),
        "won_month": {
            "count": sum(int(n) for _c, n, _v in won_month),
            "value": {c: float(v) for c, _n, v in won_month},
        },
        "team": {"members": members or 0, "pending_invitations": pending or 0},
        "contacts": data_service.contacts_total(db, tid),
        "pipeline": crm_metrics["pipeline"],
        "kpis": {
            "contacts_found": None,
            "emails_validated": data_service.emails_validated(db, tid),
            "open_opportunities": crm_metrics["open"],
            "conversion_rate": crm_metrics["conversion_rate"],
        },
        "integrations": {
            "google_sign_in": get_settings().google_enabled,
            "web_search": bool(get_settings().serper_api_key),
        },
    }


# --- Sitio público y plataforma ------------------------------------------------------------


@router.post("/public/demo-requests", status_code=201)
def demo_request(body: DemoIn, request: Request, db: Db) -> dict[str, bool]:
    ip = client_ip(request)
    demo_limiter.check(ip or "?")
    try:
        demo = svc.create_demo_request(
            db, name=body.name, email=body.email, company=body.company,
            job_title=body.job_title, country=body.country, message=body.message,
            consent=body.consent, ip=ip,
        )  # fmt: skip
    except svc.PlatformError as exc:
        raise _fail(exc) from exc
    from orkesta.platform import house

    house.receive(
        db, demo, body.topic, get_settings().public_base_url.rstrip("/") or str(request.base_url)
    )
    return {"ok": True}


@router.get("/platform/overview")
def platform_overview(principal: PlatformAdmin, db: Db) -> dict[str, Any]:
    set_context(db, user_id=principal.user.id)
    demos = db.scalars(select(DemoRequest).order_by(DemoRequest.created_at.desc()).limit(100))
    return {
        "tenants": db.scalar(select(func.count()).select_from(Tenant)) or 0,
        "users": db.scalar(select(func.count()).select_from(User)) or 0,
        "demo_requests": [
            {
                "id": str(d.id),
                "at": d.created_at.isoformat(),
                "name": d.name,
                "email": d.email,
                "company": d.company,
                "job_title": d.job_title,
                "country": d.country,
                "message": d.message,
            }
            for d in demos
        ],
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
