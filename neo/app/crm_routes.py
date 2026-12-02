"""Fürsətlər və tapşırıqlar ekranları (öz CRM-imiz, bax app/crm.py).

Rollar: viewer baxır; sales mərhələni dəyişir, tapşırıq əlavə edir/bağlayır;
manager+ məsul şəxsi dəyişir.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import crm, leaders, mailboxes
from app.auth import security
from app.auth.security import REQUIRE, verify_csrf
from app.contacts import EMAIL_RE, contacts_for, normalize_phone, opportunity_emails
from app.notify import notify
from app.outreach import LANGUAGES, OutreachError, detect_language
from app.outreach import letters, linkedin_comment, mail
from app.db.models import (REPLY_STATUSES, Contact, InboundEmail, LeadRecord, LetterApproval, LetterApprovalFile,
                           LetterTemplate, Meeting, Opportunity, Organization, Outreach, Task, Tender, User)

router = APIRouter()

BAKU_OFFSET = crm.BAKU_OFFSET


def _render(request: Request, name: str, context: dict):
    return request.app.state.templates.TemplateResponse(request, name, {"request": request, **context})


def _go(path: str, *, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    path, hash_, fragment = path.partition("#")  # ?msg= fraqmentdən (#...) əvvəl olmalıdır, yoxsa brauzer görmür
    sep = "&" if "?" in path else "?"
    if msg:
        path += f"{sep}msg={quote(msg)}"
    elif err:
        path += f"{sep}err={quote(err)}"
    return RedirectResponse(url=path + hash_ + fragment, status_code=303)


def _parse_local_datetime(value: str | None) -> datetime | None:
    """<input type="datetime-local"> Bakı vaxtıdır → naive UTC (bazadakı format)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value) - BAKU_OFFSET
    except ValueError:
        raise crm.CrmError("Tarix formatı yanlışdır")


def _active_users(db) -> list[User]:
    return list(db.scalars(select(User).where(User.is_active.is_(True)).order_by(User.full_name)))


# --- Fürsətlər -------------------------------------------------------------------


CLOSED_SHOWN = 15  # lövhədə qazanılan/uduzulan sütunlarda son N fürsət
MAX_EXPECTED_VALUE = Decimal("1000000000000")  # Numeric(14, 2) → ən çox 12 tam rəqəm


@router.get("/opportunities")
def opportunities_page(request: Request, owner: str = "all", reply: str = "", me: User = Depends(REQUIRE["viewer"])):
    with security.SessionLocal() as db:
        # Kartda bir email: təşkilatın, elandakı, yoxdursa ilk kontaktın (heç biri yoxdursa göstərilmir).
        contact_email = (select(Contact.email).where(Contact.lead_key == Opportunity.lead_key, Contact.email.is_not(None))
                         .order_by(Contact.id).limit(1).correlate(Opportunity).scalar_subquery())
        email = func.coalesce(Organization.email, LeadRecord.contact_email, contact_email)
        # Kartdakı ↗: tenderin / elanın öz səhifəsi (yeni vərəqdə açılır).
        link = func.coalesce(LeadRecord.origin_url, LeadRecord.source_url)
        q = (
            select(Opportunity, Organization, User, email, link)
            .outerjoin(Organization, Organization.id == Opportunity.organization_id)
            .outerjoin(LeadRecord, LeadRecord.dedupe_key == Opportunity.lead_key)
            .outerjoin(User, User.id == Opportunity.owner_id)
        )
        if owner == "me":
            q = q.where(Opportunity.owner_id == me.id)
        reply_counts = dict(db.execute(select(Opportunity.reply_status, func.count()).where(
            Opportunity.reply_status.is_not(None)).group_by(Opportunity.reply_status)).all())
        reply = reply if reply in REPLY_STATUSES else ""
        if reply:
            q = q.where(Opportunity.reply_status == reply)
        rows = db.execute(q.order_by(Opportunity.updated_at.desc())).all()
    columns = {stage: [] for stage in crm.PIPELINE}
    for row in rows:
        columns[row[0].stage].append(row)
    totals = {stage: len(items) for stage, items in columns.items()}
    for stage in crm.CLOSED_STAGES:
        columns[stage] = columns[stage][:CLOSED_SHOWN]
    return _render(request, "opportunities.html", {
        "active": "opportunities", "columns": columns, "totals": totals, "owner": owner,
        "stage_names": crm.STAGE_NAMES, "open_total": sum(totals[s] for s in crm.PIPELINE if s not in crm.CLOSED_STAGES),
        "reply": reply, "reply_counts": reply_counts, "reply_status_names": mailboxes.REPLY_STATUS_NAMES,
    })


def _templates_for(db, user: User | None) -> list[LetterTemplate]:
    """İstifadəçinin öz şablonları + komandaya paylaşılanlar."""
    if user is None:
        return []
    return list(db.scalars(select(LetterTemplate).where(
        (LetterTemplate.user_id == user.id) | LetterTemplate.is_shared.is_(True)).order_by(LetterTemplate.name)))


def _size_text(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB".replace(".", ",") if size >= 1024 * 1024 else f"{max(1, round(size / 1024))} KB"


def approval_files(db, approval_ids) -> dict[int, list[dict]]:
    """Təsdiqə göndərilən məktubların faylları: {təsdiq id: [{id, name, size}]} — məzmun (data) oxunmur."""
    ids = [i for i in approval_ids if i]
    out: dict[int, list[dict]] = {}
    if not ids:
        return out
    rows = db.execute(select(LetterApprovalFile.id, LetterApprovalFile.approval_id, LetterApprovalFile.filename,
                             LetterApprovalFile.size)
                      .where(LetterApprovalFile.approval_id.in_(ids)).order_by(LetterApprovalFile.id)).all()
    for fid, aid, name, size in rows:
        out.setdefault(aid, []).append({"id": fid, "name": name, "size": _size_text(size)})
    return out


def _stored_files(db, opp_id: int, files_from: str) -> list[dict]:
    """Qaralama formunda göstərilən "təsdiqlə gedən fayllar" — yalnız bu fürsətin təsdiq sorğusundan."""
    row = db.get(LetterApproval, int(files_from)) if files_from.isdigit() else None
    if row is None or row.opportunity_id != opp_id:
        return []
    return approval_files(db, [row.id]).get(row.id, [])


def _kept_attachments(db, opp_id: int, files_from: str, keep_files: list[str]) -> list[tuple[str, bytes, str]]:
    """Formda işarəli qalan saxlanmış fayllar → (ad, məzmun, MIME). Başqa fürsətin faylı götürülə bilməz."""
    row = db.get(LetterApproval, int(files_from)) if files_from.isdigit() else None
    ids = [int(x) for x in keep_files if x.isdigit()]
    if row is None or row.opportunity_id != opp_id or not ids:
        return []
    rows = db.scalars(select(LetterApprovalFile).where(LetterApprovalFile.approval_id == row.id,
                                                       LetterApprovalFile.id.in_(ids)).order_by(LetterApprovalFile.id))
    return [(f.filename, f.data, f.content_type) for f in rows]


NOT_CONNECTED = "Poçt qoşulmayıb"   # mail.send_email-in xətası: poçt hələ qurulmayanda edilmiş cəhd


def _shown_outreach(rows) -> list[Outreach]:
    """Fürsətin "Ünsiyyət" tarixçəsi. Poçt qurulandan sonra "Göndərilmədi: Poçt qoşulmayıb…" cəhdləri
    göstərilmir — o xəta artıq keçmişdir, məktub heç vaxt getməyib (sətir bazada qalır)."""
    rows = list(rows)
    if not mail.smtp_configured():
        return rows
    return [o for o in rows
            if not (o.kind == "email" and o.status == "failed" and (o.error or "").startswith(NOT_CONNECTED))]


def _opp_context(db, opp: Opportunity, me: User | None = None) -> dict:
    lead = db.get(LeadRecord, opp.lead_key) if opp.lead_key else None
    users = _active_users(db)
    contacts = contacts_for(db, opp.lead_key, opp.organization_id)
    org = db.get(Organization, opp.organization_id) if opp.organization_id else None
    default = mailboxes.default_sender()
    approvals = list(db.scalars(select(LetterApproval).where(LetterApproval.opportunity_id == opp.id)
                                .order_by(LetterApproval.created_at.desc())))
    return {
        "emails": opportunity_emails(lead, org, contacts),
        "mailbox_list": mailboxes.active(db), "default_sender": default, "templates": _templates_for(db, me),
        "builtin_templates": list(letters.BUILTINS.values()),
        "approvals": approvals, "approval_files": approval_files(db, [a.id for a in approvals]),
        "replies": list(db.scalars(select(InboundEmail).where(InboundEmail.opportunity_id == opp.id)
                                   .order_by(InboundEmail.received_at.desc()))),
        "reply_status_names": mailboxes.REPLY_STATUS_NAMES, "sentiment_names": mailboxes.SENTIMENT_NAMES,
        "approval_names": APPROVAL_NAMES,
        "active": "opportunities", "opp": opp, "lead": lead,
        "org": org,
        "tender": db.get(Tender, opp.tender_id) if opp.tender_id else None,
        "contacts": contacts, "contact_sources": CONTACT_SOURCE_NAMES,
        "email_contacts": [c for c in contacts if c.email],
        "outreach": _shown_outreach(db.scalars(select(Outreach).where(Outreach.opportunity_id == opp.id)
                                               .order_by(Outreach.created_at.desc()))),
        "outreach_kinds": OUTREACH_KIND_NAMES, "languages": LANGUAGES,
        "default_language": detect_language(lead.raw_text if lead else opp.title),
        "smtp_ready": mail.smtp_configured(), "leaders_ready": leaders.enabled(),
        "tasks": crm.opp_tasks(db, opp.id), "users": {u.id: u for u in users}, "user_list": users,
        "owner": db.get(User, opp.owner_id) if opp.owner_id else None,  # deaktiv olsa da göstərilir
        "stages": crm.pipeline_for(opp), "stage_names": crm.STAGE_NAMES,
        "lost_reasons": crm.LOST_REASON_NAMES, "task_status_names": crm.TASK_STATUS_NAMES,
        "priority_names": crm.PRIORITY_NAMES,
        "meetings": crm.meetings_for(db, opp.id), "today": crm.today(),
        "opened_on": crm.baku_date(opp.created_at) if opp.created_at else None,
    }


APPROVAL_NAMES = {"pending": "Təsdiq gözləyir", "approved": "Təsdiqləndi", "rejected": "Rədd edildi"}


@router.get("/opportunities/{opp_id}")
def opportunity_page(request: Request, opp_id: int, approval: str = "", me: User = Depends(REQUIRE["viewer"])):
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        context = _opp_context(db, opp, me)
        # Təsdiqlənmiş məktub → göndərmə formu onunla doldurulur (fayl əlavə edib "Göndər").
        ok = db.get(LetterApproval, int(approval)) if approval.isdigit() else None
        if ok is not None and ok.opportunity_id == opp.id and ok.status == "approved" and ok.sent_at is None \
                and security.has_role(me, "sales"):
            context["draft"] = {"to": ok.to_address, "subject": ok.subject, "body": ok.body,
                                "language": ok.language or "az", "contact_id": ok.contact_id or "",
                                "mailbox_id": ok.mailbox_id or "", "approval_id": ok.id,
                                # Təsdiqə göndərilən fayllar məktubla birlikdə gedir (formda işarəli gəlir)
                                "files_from": ok.id, "files": context["approval_files"].get(ok.id, []),
                                "send_key": secrets.token_urlsafe(24)}
    return _render(request, "opportunity.html", context)


# --- Email (AI qaralama → insan yoxlayır → şirkət poçtu SMTP) -------------------------

OUTREACH_KIND_NAMES = {"email": "Email", "linkedin_comment": "LinkedIn şərhi"}


def _template(db, template_id: str, me: User) -> LetterTemplate | None:
    tpl = db.get(LetterTemplate, int(template_id)) if template_id.isdigit() else None
    return tpl if tpl is not None and (tpl.user_id == me.id or tpl.is_shared) else None


@router.post("/opportunities/{opp_id}/email/draft", dependencies=[Depends(verify_csrf)])
def opportunity_email_draft(request: Request, opp_id: int, contact_id: str = Form(""), language: str = Form("az"),
                            template_id: str = Form(""), mailbox_id: str = Form(""), instructions: str = Form(""),
                            address: str = Form(""),
                            to: str = Form(""), subject: str = Form(""), body: str = Form(""),
                            send_key: str = Form(""), approval_id: str = Form(""), files_from: str = Form(""),
                            me: User = Depends(REQUIRE["sales"])):
    """AI qaralaması. `instructions` doludursa — "Yenidən yarat": mövcud qaralama istifadəçinin
    göstərişi ilə yenidən yazılır (mövzu, mətn, alıcı formda qalır; təsdiqlə gedən fayllar da qalır)."""
    path = f"/opportunities/{opp_id}"
    language = language if language in LANGUAGES else "az"
    instructions = instructions.strip()
    revising = bool(body.strip())
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        context = _opp_context(db, opp, me)
        contact = db.get(Contact, int(contact_id)) if contact_id.isdigit() else None
        # "to:<email>" — kontakt olmayan ünvan (təşkilatın / elanın emaili), yalnız bu fürsətinkilərdən.
        picked = contact_id.removeprefix("to:").lower() if contact_id.startswith("to:") else ""
        if picked and not to.strip() and any(e["email"] == picked for e in context["emails"]):
            to = picked
        builtin = letters.get(template_id)       # hazır şablon (app/outreach/letters.py)
        if builtin:                              # alıcının adı yoxdursa — şirkət adından olan variant
            builtin = letters.for_recipient(builtin, contact.name if contact else None)
        tpl = None if builtin else _template(db, template_id, me)
        sender = mailboxes.resolve(db, mailbox_id)
        lead, org = context["lead"], context["org"]
        current = {"to": to.strip(), "subject": " ".join(subject.split()), "body": body.strip(), "language": language,
                   "contact_id": contact.id if contact else "",
                   "template_id": builtin.ref if builtin else (tpl.id if tpl else ""),
                   "mailbox_id": mailbox_id if mailbox_id.isdigit() else "",
                   "approval_id": approval_id if approval_id.isdigit() else "",
                   "files_from": files_from if files_from.isdigit() else "",
                   "files": _stored_files(db, opp.id, files_from),
                   "send_key": send_key if SEND_KEY_RE.fullmatch(send_key) else secrets.token_urlsafe(24)}
        if revising and not instructions:
            return _render(request, "opportunity.html", {
                **context, "draft": current, "page_error": "Nəyi dəyişmək lazımdır? Göstərişi yaz, sonra «Yenidən yarat» bas"})
        try:
            if builtin and language == "az" and not revising:
                # Hazır şablon olduğu kimi: AI-sız, yalnız müraciət sətri kontaktın adından
                draft = letters.fill(builtin, contact.name if contact else None, address or None)
            else:
                draft = mail.draft_email(
                    lead_title=lead.title if lead else opp.title, lead_text=lead.raw_text if lead else "",
                    org_name=org.name if org else (lead.entity_name if lead else None),
                    contact_name=contact.name if contact else None, contact_title=contact.title if contact else None,
                    sender_name=me.full_name, language=language,
                    template=letters.template_text(builtin) if builtin else (tpl.body if tpl else None),
                    previous={"subject": current["subject"], "body": current["body"]} if revising else None,
                    instructions=instructions or None,
                    company_name=sender.name if sender is not None and sender.mailbox_id else None)
        except OutreachError as exc:
            if revising:
                return _render(request, "opportunity.html", {**context, "draft": current, "page_error": str(exc)})
            return _go(path, err=str(exc))
    signature = builtin.signature if builtin else None     # hazır şablonun öz imzası (Sales Support Team …)
    draft = {**current, "subject": draft["subject"],
             "body": mail.with_signature(draft["body"], me.full_name, signature),
             "to": current["to"] or (contact.email if contact and contact.email else ""), "revised": revising,
             # Mətn dəyişdi — əvvəlki təsdiq artıq bu məktuba aid deyil.
             "approval_id": ""}
    return _render(request, "opportunity.html", {**context, "draft": draft})


SEND_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
# Vercel funksiyasına sorğu ən çox 4.5 MB ola bilər — fayllar + forma bunun içinə sığmalıdır.
MAX_ATTACHMENTS = 5
MAX_ATTACHMENTS_BYTES = 4 * 1024 * 1024
BLOCKED_EXTENSIONS = {"exe", "bat", "cmd", "com", "js", "vbs", "scr", "msi", "jar", "ps1", "sh"}  # Gmail da bloklayır


def _read_attachments(files: list[UploadFile]) -> list[tuple[str, bytes, str]]:
    """Formdan gələn fayllar → (ad, məzmun, MIME). Boş fayl sahəsi atlanır; qayda pozulsa CrmError."""
    out, total = [], 0
    for f in files or []:
        name = (f.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()[:120]
        if not name:
            continue
        if name.rsplit(".", 1)[-1].lower() in BLOCKED_EXTENSIONS:
            raise crm.CrmError(f"Bu növ fayl göndərilə bilməz: {name}")
        data = f.file.read(MAX_ATTACHMENTS_BYTES + 1)
        total += len(data)
        if total > MAX_ATTACHMENTS_BYTES:
            raise crm.CrmError("Fayllar birlikdə 4 MB-dan böyük ola bilməz")
        if data:
            out.append((name, data, f.content_type or "application/octet-stream"))
    if len(out) > MAX_ATTACHMENTS:
        raise crm.CrmError(f"Ən çox {MAX_ATTACHMENTS} fayl əlavə etmək olar")
    return out


@router.post("/opportunities/{opp_id}/email/send", dependencies=[Depends(verify_csrf)])
def opportunity_email_send(request: Request, opp_id: int, to: str = Form(...), subject: str = Form(...),
                           body: str = Form(...), language: str = Form(""), contact_id: str = Form(""),
                           send_key: str = Form(""), mailbox_id: str = Form(""), approval_id: str = Form(""),
                           template_id: str = Form(""), files: list[UploadFile] = File(default=[]),
                           files_from: str = Form(""), keep_files: list[str] = Form([]),
                           me: User = Depends(REQUIRE["sales"])):
    path = f"/opportunities/{opp_id}"
    # Sətir sonu mövzuda başlıq inyeksiyası / SMTP xətası (500) verirdi.
    to, subject, body = to.strip().lower(), " ".join(subject.split()), body.strip()

    def back_to_draft(error: str):
        # Yoxlama xətasında redaktə olunmuş mətn itməsin — qaralama formu doldurulmuş qalır.
        with security.SessionLocal() as db:
            opp = db.get(Opportunity, opp_id)
            if opp is None:
                return _go("/opportunities", err="Fürsət tapılmadı")
            context = _opp_context(db, opp, me)
            stored = _stored_files(db, opp.id, files_from)
        draft = {"to": to, "subject": subject, "body": body, "language": language[:2],
                 "contact_id": contact_id if contact_id.isdigit() else "", "send_key": send_key,
                 "mailbox_id": mailbox_id if mailbox_id.isdigit() else "",
                 "approval_id": approval_id if approval_id.isdigit() else "",
                 "files_from": files_from if files_from.isdigit() else "", "files": stored,
                 "template_id": template_id if letters.is_ref(template_id) else ""}
        return _render(request, "opportunity.html", {**context, "draft": draft, "page_error": error})

    if not EMAIL_RE.fullmatch(to) or len(to) > 254:
        return back_to_draft("Alıcının email ünvanı yanlışdır")
    if not subject or len(body) < 20:
        return back_to_draft("Mövzu və məktub mətni boş ola bilməz")
    if not SEND_KEY_RE.fullmatch(send_key):
        return _go(path, err="Forma köhnəlib — məktubu yenidən yaradın")
    try:
        attachments = _read_attachments(files)
    except crm.CrmError as exc:
        return back_to_draft(str(exc))
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        sender = mailboxes.resolve(db, mailbox_id)
        if mailbox_id.isdigit() and sender is None:
            return back_to_draft("Seçilmiş göndərən poçt tapılmadı və ya söndürülüb")
        contact = db.get(Contact, int(contact_id)) if contact_id.isdigit() else None
        approval = db.get(LetterApproval, int(approval_id)) if approval_id.isdigit() else None
        # Təsdiqə göndərilmiş (formda işarəli qalan) fayllar + indi əlavə olunanlar
        attachments = _kept_attachments(db, opp.id, files_from, keep_files) + attachments
        if len(attachments) > MAX_ATTACHMENTS:
            return back_to_draft(f"Ən çox {MAX_ATTACHMENTS} fayl göndərmək olar — bir neçəsinin işarəsini götür")
        # Göndərməzdən əvvəl sətir rezerv olunur: ikinci klik eyni send_key-ə dəyib dayanır.
        row = Outreach(kind="email", lead_key=opp.lead_key, opportunity_id=opp.id,
                       contact_id=contact.id if contact else None, to_address=to, subject=subject[:200],
                       body=body, language=language[:2] or None, status="failed", error="Göndərilir…",
                       user_id=me.id, created_at=datetime.utcnow(), send_key=send_key,
                       attachments="\n".join(name for name, _, _ in attachments) or None,
                       mailbox_id=sender.mailbox_id if sender is not None else None)
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return _go(path, msg="Bu məktub artıq göndərilib")
        # Cavab şirkət poçtuna gəlsin ki, panel onu oxuyub fürsətdə göstərsin; poçt oxunmursa — əməkdaşın özünə.
        reply_to = None if sender is not None and sender.can_receive else me.email
        try:
            message_id = mail.send_email(to=to, subject=subject[:200], body=body, reply_to=reply_to,
                                         attachments=attachments, sender=sender)
        except OutreachError as exc:
            row.error = str(exc)[:500]
            db.commit()
            return _go(path, err=str(exc))
        if approval is not None and approval.opportunity_id == opp.id and approval.status == "approved":
            approval.sent_at = datetime.utcnow()
        crm.email_sent(db, opp, to=to, subject=subject[:200], body=body, language=language[:2] or None,
                       contact_id=contact.id if contact else None, user_id=me.id, message_id=message_id, row=row)
    who = f" ({sender.name})" if sender is not None and sender.mailbox_id else ""
    return _go(path, msg=f"Məktub göndərildi{who}: {to}. Cavab gələnə qədər status — Gözləmədə")


# --- Təsdiqə göndər (Təsdiqləyici rolu, app/approval_routes.py) ------------------------


def send_approved(db, row: LetterApproval) -> tuple[bool, str]:
    """Təsdiqlənmiş məktubu dərhal göndərir — göndərənin adından, seçdiyi poçtdan, təsdiqə qoşulmuş fayllarla.
    (göndərildi?, xəta mətni). Uğursuz olsa məktub "təsdiqləndi" qalır, göndərən özü fürsətdən göndərə bilər."""
    opp = db.get(Opportunity, row.opportunity_id)
    author = db.get(User, row.requested_by_id)
    if opp is None or author is None:
        return False, "Fürsət və ya göndərən tapılmadı"
    if row.sent_at is not None:
        return True, ""
    sender = mailboxes.resolve(db, row.mailbox_id)
    if row.mailbox_id and sender is None:
        return False, "Seçilmiş göndərən poçt tapılmadı və ya söndürülüb"
    files = db.scalars(select(LetterApprovalFile).where(LetterApprovalFile.approval_id == row.id)
                       .order_by(LetterApprovalFile.id))
    attachments = [(f.filename, f.data, f.content_type) for f in files]
    out = Outreach(kind="email", lead_key=opp.lead_key, opportunity_id=opp.id, contact_id=row.contact_id,
                   to_address=row.to_address, subject=row.subject[:200], body=row.body, language=row.language,
                   status="failed", error="Göndərilir…", user_id=author.id, created_at=datetime.utcnow(),
                   send_key=f"approval-{row.id}",      # eyni təsdiq iki dəfə göndərilmir
                   attachments="\n".join(name for name, _, _ in attachments) or None,
                   mailbox_id=sender.mailbox_id if sender is not None else None)
    db.add(out)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return True, ""
    reply_to = None if sender is not None and sender.can_receive else author.email
    try:
        message_id = mail.send_email(to=row.to_address, subject=row.subject[:200], body=row.body, reply_to=reply_to,
                                     attachments=attachments, sender=sender)
    except OutreachError as exc:
        out.error = str(exc)[:500]
        out.send_key = None             # göndərən sonra əl ilə göndərə bilsin
        db.commit()
        return False, str(exc)
    row.sent_at = datetime.utcnow()
    crm.email_sent(db, opp, to=row.to_address, subject=row.subject[:200], body=row.body, language=row.language,
                   contact_id=row.contact_id, user_id=author.id, message_id=message_id, row=out)
    return True, ""



def approvers(db) -> list[User]:
    """Təsdiq yalnız CEO rolundadır."""
    return list(db.scalars(select(User).where(User.role_code == "ceo", User.is_active.is_(True))))


@router.post("/opportunities/{opp_id}/email/approval", dependencies=[Depends(verify_csrf)])
def opportunity_email_approval(request: Request, opp_id: int, to: str = Form(""), subject: str = Form(""),
                               body: str = Form(""), language: str = Form(""), contact_id: str = Form(""),
                               mailbox_id: str = Form(""), send_key: str = Form(""), template_id: str = Form(""),
                               files: list[UploadFile] = File(default=[]), files_from: str = Form(""),
                               keep_files: list[str] = Form([]), me: User = Depends(REQUIRE["sales"])):
    """Məktub fayllarla birlikdə təsdiqə gedir: CEO qoşulmuş təklif PDF-ini görür, təsdiqdən sonra həmin
    fayllar məktubla göndərilir (əvvəl fayllar bu addımda itirdi)."""
    path = f"/opportunities/{opp_id}"
    to, subject, body = to.strip().lower(), " ".join(subject.split()), body.strip()
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        error, attachments = None, []
        if not EMAIL_RE.fullmatch(to) or len(to) > 254:
            error = "Alıcının email ünvanı yanlışdır"
        elif not subject or len(body) < 20:
            error = "Mövzu və məktub mətni boş ola bilməz"
        else:
            try:
                # Əvvəlki təsdiq sorğusundan qalan (işarəli) fayllar + indi seçilənlər
                attachments = _kept_attachments(db, opp.id, files_from, keep_files) + _read_attachments(files)
                if len(attachments) > MAX_ATTACHMENTS:
                    error = f"Ən çox {MAX_ATTACHMENTS} fayl əlavə etmək olar"
                elif sum(len(data) for _, data, _ in attachments) > MAX_ATTACHMENTS_BYTES:
                    error = "Fayllar birlikdə 4 MB-dan böyük ola bilməz"
            except crm.CrmError as exc:
                error = str(exc)
        if error:
            draft = {"to": to, "subject": subject, "body": body, "language": language[:2],
                     "contact_id": contact_id if contact_id.isdigit() else "",
                     "mailbox_id": mailbox_id if mailbox_id.isdigit() else "",
                     "template_id": template_id if letters.is_ref(template_id) else "",
                     "files_from": files_from if files_from.isdigit() else "",
                     "files": _stored_files(db, opp.id, files_from),
                     "send_key": send_key if SEND_KEY_RE.fullmatch(send_key) else secrets.token_urlsafe(24)}
            return _render(request, "opportunity.html", {**_opp_context(db, opp, me), "draft": draft, "page_error": error})
        contact = db.get(Contact, int(contact_id)) if contact_id.isdigit() else None
        sender = mailboxes.resolve(db, mailbox_id) if mailbox_id.isdigit() else None
        row = LetterApproval(opportunity_id=opp.id, requested_by_id=me.id, to_address=to, subject=subject[:200],
                             body=body, language=language[:2] or None, contact_id=contact.id if contact else None,
                             mailbox_id=sender.mailbox_id if sender is not None else None, status="pending",
                             created_at=datetime.utcnow())
        db.add(row)
        db.flush()
        for name, data, mime in attachments:
            db.add(LetterApprovalFile(approval_id=row.id, filename=name[:120], content_type=(mime or "")[:100]
                                      or "application/octet-stream", size=len(data), data=data,
                                      created_at=datetime.utcnow()))
        for user in approvers(db):
            if user.id != me.id:
                notify(db, user.id, f"Təsdiq gözləyir: {me.full_name} — {subject[:120]}", f"/approvals#a{row.id}",
                       commit=False)
        db.commit()
    sent = f" ({len(attachments)} faylla)" if attachments else ""
    return _go(path + "#approvals", msg=f"Məktub təsdiqə göndərildi{sent} — cavab bildiriş kimi gələcək")


# --- Məktuba cavablar və status ----------------------------------------------------------


@router.post("/opportunities/{opp_id}/reply-status", dependencies=[Depends(verify_csrf)])
def opportunity_reply_status(opp_id: int, status: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    path = f"/opportunities/{opp_id}"
    if status and status not in REPLY_STATUSES:
        return _go(path, err="Yanlış status")
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        opp.reply_status = status or None
        opp.updated_at = datetime.utcnow()
        db.commit()
    return _go(path, msg=f"Status: {mailboxes.REPLY_STATUS_NAMES.get(status, 'yoxdur')}")


@router.post("/mail/check", dependencies=[Depends(verify_csrf)])
def mail_check(back: str = Form("/opportunities"), me: User = Depends(REQUIRE["sales"])):
    """"Cavabları yoxla": bütün şirkət poçtlarının INBOX-u oxunur (məktublar oxunmamış qalır)."""
    back = back if back.startswith("/opportunities") and not back.startswith("//") and "\\" not in back else "/opportunities"
    with security.SessionLocal() as db:
        added, errors = mailboxes.poll_all(db)
    if errors and not added:
        return _go(back, err="; ".join(errors)[:400])
    msg = f"{added} yeni cavab" if added else "Yeni cavab yoxdur"
    return _go(back, msg=msg + (f" (xəta: {'; '.join(errors)[:200]})" if errors else ""))


@router.post("/opportunities/{opp_id}/stage", dependencies=[Depends(verify_csrf)])
def opportunity_stage(opp_id: int, stage: str = Form(...), lost_reason: str = Form(""),
                      lost_note: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    path = f"/opportunities/{opp_id}"
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        try:
            crm.change_stage(db, opp, stage, lost_reason or None, lost_note)
        except crm.CrmError as exc:
            return _go(path, err=str(exc))
    return _go(path, msg=f"Mərhələ: {crm.STAGE_NAMES[stage]}")


@router.post("/opportunities/{opp_id}/details", dependencies=[Depends(verify_csrf)])
def opportunity_details(opp_id: int, expected_value: str = Form(""), expected_close_on: str = Form(""),
                        owner_id: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    path = f"/opportunities/{opp_id}"
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        try:
            value = Decimal(expected_value.replace(",", ".").replace(" ", "")) if expected_value.strip() else None
        except InvalidOperation:
            return _go(path, err="Gözlənilən dəyər rəqəm olmalıdır")
        # Numeric(14, 2): NaN/Infinity və 12 rəqəmdən böyük dəyər bazada overflow (500) verirdi.
        if value is not None and (not value.is_finite() or value < 0 or value >= MAX_EXPECTED_VALUE):
            return _go(path, err="Gözlənilən dəyər 0 ilə 999 999 999 999 arasında olmalıdır")
        opp.expected_value = value.quantize(Decimal("0.01")) if value is not None else None
        try:
            opp.expected_close_on = datetime.fromisoformat(expected_close_on).date() if expected_close_on else None
        except ValueError:
            return _go(path, err="Bağlanma tarixi yanlışdır")
        new_owner = int(owner_id) if owner_id.isdigit() else None
        if new_owner != opp.owner_id:
            # Başqasına təhvil vermək menecer işidir; satış yalnız özünə götürə bilər.
            if not security.has_role(me, "manager") and new_owner != me.id:
                return _go(path, err="Məsul şəxsi yalnız menecer dəyişə bilər")
            target = db.get(User, new_owner) if new_owner is not None else None
            if new_owner is not None and (target is None or not target.is_active):
                return _go(path, err="İstifadəçi tapılmadı")
            opp.owner_id = new_owner
        opp.updated_at = datetime.utcnow()
        db.commit()
    return _go(path, msg="Yadda saxlandı")


@router.post("/opportunities/{opp_id}/tasks", dependencies=[Depends(verify_csrf)])
def opportunity_add_task(opp_id: int, title: str = Form(...), due_on: str = Form(""),
                         assignee_id: str = Form(""), priority: str = Form("normal"),
                         description: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    path = f"/opportunities/{opp_id}"
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        assignee = int(assignee_id) if assignee_id.isdigit() else me.id
        target = db.get(User, assignee)
        if target is None or not target.is_active:
            return _go(path, err="Məsul istifadəçi tapılmadı")
        try:
            crm.add_task(db, opp, title, crm.parse_due(due_on), assignee, me.id, priority, description)
        except crm.CrmError as exc:
            return _go(path, err=str(exc))
    return _go(path, msg="Tapşırıq əlavə olundu")


@router.post("/opportunities/{opp_id}/meetings", dependencies=[Depends(verify_csrf)])
def opportunity_add_meeting(request: Request, opp_id: int, met_on: str = Form(""), participants: str = Form(""),
                            summary: str = Form(""), stage: str = Form(""), decision_on: str = Form(""),
                            lost_reason: str = Form(""), lost_note: str = Form(""), probability: str = Form(""),
                            expected_value: str = Form(""), next_step: str = Form(""), next_step_on: str = Form(""),
                            me: User = Depends(REQUIRE["sales"])):
    """Canlı görüşün xülasəsi (crm.record_meeting). Xəta olanda forma yazılanlarla geri qaytarılır."""
    path = f"/opportunities/{opp_id}"
    form = {"met_on": met_on, "participants": participants, "summary": summary, "stage": stage,
            "decision_on": decision_on, "lost_reason": lost_reason, "lost_note": lost_note,
            "probability": probability, "expected_value": expected_value, "next_step": next_step,
            "next_step_on": next_step_on}
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        try:
            _save_meeting(db, opp, me, form)
        except crm.CrmError as exc:
            db.rollback()
            return _render(request, "opportunity.html",
                           {**_opp_context(db, opp, me), "meeting_form": form, "page_error": str(exc)})
    return _go(path + "#meetings", msg="Görüşün xülasəsi yazıldı")


def _save_meeting(db, opp: Opportunity, me: User, form: dict) -> None:
    """Formdakı mətnlər → crm.record_meeting (fürsət səhifəsi və /meetings eyni yoldan keçir)."""
    prob = (form.get("probability") or "").strip().rstrip("%").strip()
    if prob and not prob.isdigit():
        raise crm.CrmError("Ehtimal 0 ilə 100 arasında tam rəqəm olmalıdır")
    raw_value = (form.get("expected_value") or "").replace(",", ".").replace(" ", "")
    try:
        value = Decimal(raw_value) if raw_value else None
    except InvalidOperation:
        raise crm.CrmError("Gözlənilən dəyər rəqəm olmalıdır") from None
    crm.record_meeting(
        db, opp, user_id=me.id, met_on=crm.parse_due(form.get("met_on")), summary=form.get("summary") or "",
        participants=form.get("participants") or "", stage=form.get("stage") or None,
        decision_on=crm.parse_due(form.get("decision_on")), lost_reason=form.get("lost_reason") or None,
        lost_note=form.get("lost_note"), probability=int(prob) if prob else None, expected_value=value,
        next_step=form.get("next_step") or "", next_step_on=crm.parse_due(form.get("next_step_on")))


# --- Görüşlər (Satış → Görüşlər): bütün görüşlər bir yerdə + fürsəti seçib görüş yazmaq ---------------

MEETING_PAGE_LIMIT = 200


def _meetings_context(db, me: User, who: str, opp_id: str = "") -> dict:
    q = (select(Meeting, Opportunity, Organization)
         .join(Opportunity, Opportunity.id == Meeting.opportunity_id)
         .outerjoin(Organization, Organization.id == Opportunity.organization_id))
    if who == "me":
        q = q.where(Meeting.user_id == me.id)
    rows = db.execute(q.order_by(Meeting.met_on.desc(), Meeting.id.desc()).limit(MEETING_PAGE_LIMIT)).all()
    # Seçim üçün fürsətlər: açıqlar əvvəl (son yenilənən yuxarıda), sonra bağlananlar
    opps = db.execute(select(Opportunity, Organization)
                      .outerjoin(Organization, Organization.id == Opportunity.organization_id)
                      .order_by(Opportunity.stage.in_(tuple(crm.CLOSED_STAGES)), Opportunity.updated_at.desc())
                      .limit(1000)).all()
    users = _active_users(db)
    return {"active": "meetings", "rows": rows, "who": who, "opp_choices": opps, "picked": opp_id,
            "users": {u.id: u for u in users}, "stages": crm.PIPELINE, "stage_names": crm.STAGE_NAMES,
            "lost_reasons": crm.LOST_REASON_NAMES, "today": crm.today(),
            "opened": {o.id: crm.baku_date(o.created_at) for _, o, _ in rows if o.created_at}}


@router.get("/meetings")
def meetings_page(request: Request, who: str = "all", opp: str = "", me: User = Depends(REQUIRE["viewer"])):
    with security.SessionLocal() as db:
        return _render(request, "meetings.html", _meetings_context(db, me, who if who == "me" else "all", opp))


@router.post("/meetings", dependencies=[Depends(verify_csrf)])
def meetings_add(request: Request, opportunity_id: str = Form(""), met_on: str = Form(""),
                 participants: str = Form(""), summary: str = Form(""), stage: str = Form(""),
                 decision_on: str = Form(""), lost_reason: str = Form(""), lost_note: str = Form(""),
                 probability: str = Form(""), expected_value: str = Form(""), next_step: str = Form(""),
                 next_step_on: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    """Görüşü ayrıca səhifədən yazmaq: əvvəl fürsət seçilir, qalanı fürsət səhifəsindəki kimidir."""
    form = {"met_on": met_on, "participants": participants, "summary": summary, "stage": stage,
            "decision_on": decision_on, "lost_reason": lost_reason, "lost_note": lost_note,
            "probability": probability, "expected_value": expected_value, "next_step": next_step,
            "next_step_on": next_step_on}
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, int(opportunity_id)) if opportunity_id.isdigit() else None
        try:
            if opp is None:
                raise crm.CrmError("Görüşün hansı fürsətə aid olduğunu seç")
            _save_meeting(db, opp, me, form)
        except crm.CrmError as exc:
            db.rollback()
            return _render(request, "meetings.html", {**_meetings_context(db, me, "all", opportunity_id),
                                                      "meeting_form": form, "page_error": str(exc)})
    return _go("/meetings", msg="Görüşün xülasəsi yazıldı")


@router.post("/opportunities/{opp_id}/linkedin-comment", dependencies=[Depends(verify_csrf)])
def opportunity_linkedin_comment(opp_id: int, me: User = Depends(REQUIRE["sales"])):
    """Alınmamış avtomatik şərhi təkrarlamaq ("Yenidən cəhd et")."""
    path = f"/opportunities/{opp_id}"
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        if not linkedin_comment.enabled():
            return _go(path, err="Avtomatik LinkedIn şərhi söndürülüb (LINKEDIN_AUTOCOMMENT)")
        row = linkedin_comment.auto_comment(db, opp, user_id=me.id, retry=True)
    if row is None:
        return _go(path, err="Bu posta artıq şərh yazılıb və ya bu fürsət LinkedIn postundan deyil")
    if row.status != "sent":
        return _go(path, err=f"Şərh yazılmadı: {row.error}")
    return _go(path, msg="LinkedIn şərhi yazıldı")


# --- Rəhbərlərin LinkedIn profilləri (Apify, app/leaders.py) -------------------------


@router.post("/opportunities/{opp_id}/leaders", dependencies=[Depends(verify_csrf)])
def opportunity_leaders(opp_id: int, force: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    """JSON: axtarışı Apify-da başladır və dərhal qayıdır ({"run", "variant"}); nəticəni səhifə
    /leaders/poll ilə yoxlayır. Fürsət ilk açılanda JS özü çağırır; "Yenidən axtar" force=1 göndərir."""
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return JSONResponse({"error": "Fürsət tapılmadı"}, status_code=404)
        if opp.leaders_fetched_at is not None and force != "1":
            return {"added": 0, "skipped": True}
        try:
            _lead, variants, _name = leaders.target(db, opp)
            return {"run": leaders.start_run(variants[0]), "variant": 0, "company": variants[0]}
        except leaders.LeadersError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)


@router.post("/opportunities/{opp_id}/leaders/poll", dependencies=[Depends(verify_csrf)])
def opportunity_leaders_poll(opp_id: int, run: str = Form(""), variant: int = Form(0),
                             me: User = Depends(REQUIRE["sales"])):
    """{"pending": true} — hələ işləyir; {"run", "variant"} — tapılmadı, növbəti ad variantı başladı;
    {"added": n} — bitdi, kontaktlar yazıldı."""
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return JSONResponse({"error": "Fürsət tapılmadı"}, status_code=404)
        try:
            lead, variants, name = leaders.target(db, opp)
            variant = min(max(variant, 0), len(variants) - 1)
            found = leaders.run_result(run, company=variants[variant], original=name)
            if found is None:
                return {"pending": True}
            if not found and variant + 1 < len(variants):  # rəsmi ad 0 verdi — qısa variant (məs. "OBA")
                nxt = variant + 1
                return {"run": leaders.start_run(variants[nxt]), "variant": nxt, "company": variants[nxt]}
            return {"added": leaders.finish(db, opp, lead, found)}
        except leaders.LeadersError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)


# --- Kontaktlar ------------------------------------------------------------------

CONTACT_SOURCE_NAMES = {"text": "elan mətni", "ai": "AI (mətndən)", "author": "post müəllifi",
                        "website": "şirkət saytı", "enrichment": "axtarış", "manual": "əl ilə"}


@router.post("/opportunities/{opp_id}/contacts", dependencies=[Depends(verify_csrf)])
def opportunity_add_contact(opp_id: int, name: str = Form(""), title: str = Form(""), email: str = Form(""),
                            phone: str = Form(""), linkedin_url: str = Form(""), me: User = Depends(REQUIRE["sales"])):
    path = f"/opportunities/{opp_id}"
    email, linkedin_url = email.strip().lower(), linkedin_url.strip()
    if not (name.strip() or email or phone.strip() or linkedin_url):
        return _go(path, err="Ad, email, telefon və ya LinkedIn — ən azı biri lazımdır")
    if email and (len(email) > 254 or not EMAIL_RE.fullmatch(email)):  # RFC 5321: ən çox 254 simvol
        return _go(path, err="Email formatı yanlışdır")
    if linkedin_url and not linkedin_url.startswith("https://"):
        return _go(path, err="LinkedIn linki https:// ilə başlamalıdır")
    with security.SessionLocal() as db:
        opp = db.get(Opportunity, opp_id)
        if opp is None:
            return _go("/opportunities", err="Fürsət tapılmadı")
        db.add(Contact(organization_id=opp.organization_id, lead_key=opp.lead_key, name=name.strip()[:200] or None,
                       title=title.strip()[:200] or None, email=email or None,
                       phone=normalize_phone(phone) or phone.strip()[:32] or None,
                       linkedin_url=linkedin_url or None, source="manual"))
        db.commit()
    return _go(path, msg="Kontakt əlavə olundu")


@router.post("/contacts/{contact_id}/delete", dependencies=[Depends(verify_csrf)])
def contact_delete(contact_id: int, back: str = Form("/opportunities"), me: User = Depends(REQUIRE["sales"])):
    back = back if back.startswith("/opportunities/") and not back.startswith("//") else "/opportunities"
    with security.SessionLocal() as db:
        contact = db.get(Contact, contact_id)
        if contact is None:
            return _go(back, err="Kontakt tapılmadı")
        if db.scalar(select(func.count()).select_from(Outreach).where(Outreach.contact_id == contact_id)):
            return _go(back, err="Bu kontakta məktub göndərilib — tarixçə üçün silinmir")
        db.delete(contact)
        db.commit()
    return _go(back, msg="Kontakt silindi")


# --- Tapşırıqlar -----------------------------------------------------------------


@router.get("/tasks")
def tasks_page(request: Request, who: str = "me", status: str = "open", me: User = Depends(REQUIRE["viewer"])):
    with security.SessionLocal() as db:
        q = (
            select(Task, Opportunity, Organization, User)
            .join(Opportunity, Opportunity.id == Task.opportunity_id)
            .outerjoin(Organization, Organization.id == Opportunity.organization_id)
            .outerjoin(User, User.id == Task.assignee_id)
        )
        if who == "me":
            q = q.where(Task.assignee_id == me.id)
        if status == "open":
            q = q.where(Task.status.in_(("open", "in_progress")))
        elif status in crm.TASK_STATUS_NAMES:
            q = q.where(Task.status == status)
        # Tapşırıqlarda vaxt göstərilmir: vacib olanlar əvvəl, sonra yaranma ardıcıllığı ilə.
        rows = db.execute(q.order_by((Task.priority == "high").desc(), Task.created_at, Task.id)).all()
    return _render(request, "tasks.html", {
        "active": "tasks", "rows": rows, "who": who, "status": status,
        "task_status_names": crm.TASK_STATUS_NAMES, "priority_names": crm.PRIORITY_NAMES,
    })


@router.post("/tasks/{task_id}/status", dependencies=[Depends(verify_csrf)])
def task_status(task_id: int, status: str = Form(...), back: str = Form("/tasks"),
                me: User = Depends(REQUIRE["sales"])):
    back = back if back.startswith("/") and not back.startswith("//") and "\\" not in back else "/tasks"
    with security.SessionLocal() as db:
        task = db.get(Task, task_id)
        if task is None:
            return _go(back, err="Tapşırıq tapılmadı")
        try:
            crm.set_task_status(db, task, status)
        except crm.CrmError as exc:
            return _go(back, err=str(exc))
    return _go(back, msg=f"Tapşırıq: {crm.TASK_STATUS_NAMES[status]}")
