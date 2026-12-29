import json
import logging
import os
import re
import smtplib
from datetime import timedelta
from email.message import EmailMessage
from functools import wraps

from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, send_from_directory, session, url_for)
from pywebpush import WebPushException, webpush
from sqlalchemy import or_
from werkzeug.utils import secure_filename

from church_database import (db, ChatMember, ChatMessage, ChatFile, ChatMemberState,
                             ChatPreference, PushSubscription, chat_now)

logger = logging.getLogger(__name__)
chat_bp = Blueprint("chat", __name__, url_prefix="/chat")

MAX_TEXT = 2000
MAX_FILE_BYTES = 10 * 1024 * 1024
ONLINE_WINDOW = timedelta(minutes=30)
EMAIL_COOLDOWN = timedelta(minutes=30)
EDIT_WINDOW = timedelta(hours=48)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

OLE = b"\xd0\xcf\x11\xe0"
ZIP = b"PK\x03\x04"
ALLOWED = {
    "jpg": ("image/jpeg", [b"\xff\xd8\xff"]),
    "jpeg": ("image/jpeg", [b"\xff\xd8\xff"]),
    "png": ("image/png", [b"\x89PNG"]),
    "gif": ("image/gif", [b"GIF8"]),
    "webp": ("image/webp", [b"RIFF"]),
    "pdf": ("application/pdf", [b"%PDF"]),
    "doc": ("application/msword", [OLE]),
    "xls": ("application/vnd.ms-excel", [OLE]),
    "ppt": ("application/vnd.ms-powerpoint", [OLE]),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", [ZIP]),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", [ZIP]),
    "pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", [ZIP]),
    "txt": ("text/plain", None),
}
INLINE = {"image/jpeg", "image/png", "image/gif", "image/webp", "application/pdf"}


# ---------- membership ----------

def env_list(name):
    return {e.strip().lower() for e in os.getenv(name, "").split(",") if e.strip()}


def seed_chat_members():
    admins = env_list("ADMIN_EMAILS") | env_list("CHAT_ADMIN_EMAILS")
    members = env_list("CHAT_EMAILS") | admins
    for email in members:
        if not ChatMember.query.filter_by(email=email).first():
            db.session.add(ChatMember(email=email, is_admin=email in admins,
                                      active=True, added_by="setup"))
    db.session.commit()


def active_member_emails():
    return {m.email for m in ChatMember.query.filter_by(active=True).all()}


def is_active_member(email):
    return bool(email) and ChatMember.query.filter_by(email=email, active=True).first() is not None


def is_chat_admin(email):
    return bool(email) and ChatMember.query.filter_by(email=email, active=True, is_admin=True).first() is not None


def chat_admin_set():
    return {m.email for m in ChatMember.query.filter_by(active=True, is_admin=True).all()}


def chat_admin_count():
    return ChatMember.query.filter_by(active=True, is_admin=True).count()


def me_is_admin():
    if not hasattr(g, "chat_is_admin"):
        g.chat_is_admin = is_chat_admin(current_email())
    return g.chat_is_admin


def group_name():
    return os.getenv("CHAT_GROUP_NAME", "Leadership Team")


def current_email():
    return (session.get("chat_email") or "").lower()


def current_name():
    return session.get("chat_name") or current_email()


def chat_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        email = current_email()
        if not is_active_member(email):
            session.pop("chat_email", None)
            session.pop("chat_name", None)
            return redirect(url_for("chat.login"))
        return view(*args, **kwargs)
    return wrapper


def chat_admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not me_is_admin():
            abort(403)
        return view(*args, **kwargs)
    return chat_required(wrapper)


# ---------- state, uploads ----------

def get_state(email):
    state = ChatMemberState.query.filter_by(email=email).first()
    if not state:
        state = ChatMemberState(email=email)
        db.session.add(state)
    return state


def get_pref(email):
    pref = ChatPreference.query.filter_by(email=email).first()
    if not pref:
        pref = ChatPreference(email=email, email_alerts=True, push_alerts=True, show_preview=True)
        db.session.add(pref)
        db.session.commit()
    return pref


def mark_seen(me):
    state = get_state(me)
    state.last_seen_at = chat_now()
    db.session.commit()


def unread_for(email):
    state = ChatMemberState.query.filter_by(email=email).first()
    query = ChatMessage.query.filter(ChatMessage.sender_email != email)
    if state and state.last_seen_at:
        query = query.filter(ChatMessage.created_at > state.last_seen_at)
    return query.count()


def save_upload(upload, uploader):
    filename = secure_filename(upload.filename or "")
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED:
        return None, "That file type is not allowed. Use photos, PDF, Word, Excel, PowerPoint or text files."
    data = upload.read(MAX_FILE_BYTES + 1)
    if not data:
        return None, "The file is empty."
    if len(data) > MAX_FILE_BYTES:
        return None, "That file is larger than 10 MB."
    mimetype, signatures = ALLOWED[ext]
    if signatures and not any(data.startswith(sig) for sig in signatures):
        return None, "That file does not match its type, so it was not uploaded."
    return ChatFile(filename=filename, mimetype=mimetype, size=len(data),
                    data=data, uploaded_by=uploader), None


# ---------- notifications ----------

def send_push_to(email, payload):
    private_key = os.getenv("VAPID_PRIVATE_KEY")
    if not private_key:
        return
    claims = {"sub": "mailto:" + (os.getenv("MAIL_USERNAME") or "admin@example.com")}
    for sub in PushSubscription.query.filter_by(email=email).all():
        try:
            webpush(
                subscription_info={"endpoint": sub.endpoint,
                                   "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                data=json.dumps(payload),
                vapid_private_key=private_key,
                vapid_claims=dict(claims),
                timeout=10,
            )
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            if status in (404, 410):
                db.session.delete(sub)
            else:
                logger.warning("Push failed for %s: %s", email, exc)
        except Exception:
            logger.exception("Push error for %s", email)
    db.session.commit()


def notify_recipients(sender_email, sender_name, body):
    for email in sorted(active_member_emails() - {sender_email}):
        pref = get_pref(email)
        if pref.push_alerts:
            text = (body or "Sent a file")[:120] if pref.show_preview else "You have a new message"
            send_push_to(email, {
                "title": f"{sender_name} · {group_name()}",
                "body": text,
                "url": url_for("chat.inbox"),
            })
    notify_by_email(sender_email, sender_name)


def notify_by_email(sender_email, sender_name):
    mail_user = os.getenv("MAIL_USERNAME")
    mail_pass = os.getenv("MAIL_PASSWORD")
    if not (mail_user and mail_pass):
        return

    now = chat_now()
    recipients = []
    for email in sorted(active_member_emails() - {sender_email}):
        if not get_pref(email).email_alerts:
            continue
        state = get_state(email)
        away = state.last_seen_at is None or now - state.last_seen_at > ONLINE_WINDOW
        cooled = state.last_emailed_at is None or now - state.last_emailed_at > EMAIL_COOLDOWN
        if away and cooled:
            recipients.append(state)
    if not recipients:
        return

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(mail_user, mail_pass)
            for state in recipients:
                msg = EmailMessage()
                msg["Subject"] = f"New message in {group_name()}"
                msg["From"] = mail_user
                msg["To"] = state.email
                msg.set_content(
                    f"{sender_name} sent a message in the {group_name()} chat.\n\n"
                    f"Sign in to read and reply:\n{url_for('chat.login', _external=True)}"
                )
                server.send_message(msg)
                state.last_emailed_at = now
        db.session.commit()
    except Exception:
        logger.exception("Chat email alert failed")


def send_invites(emails, invited_by):
    mail_user = os.getenv("MAIL_USERNAME")
    mail_pass = os.getenv("MAIL_PASSWORD")
    if not (mail_user and mail_pass) or not emails:
        return
    login_url = url_for("chat.login", _external=True)
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
            server.starttls()
            server.login(mail_user, mail_pass)
            for address in emails:
                msg = EmailMessage()
                msg["Subject"] = f"You have been added to {group_name()}"
                msg["From"] = mail_user
                msg["To"] = address
                msg.set_content(
                    f"{invited_by} has added you to the {group_name()} chat.\n\n"
                    f"Sign in with this Google account to join:\n{login_url}"
                )
                server.send_message(msg)
    except Exception:
        logger.exception("Invitation emails failed")


# ---------- message helpers ----------

def serialize(m, me):
    deleted = m.deleted_at is not None
    item = {
        "id": m.id,
        "mine": m.sender_email == me,
        "sender": m.sender_name,
        "deleted": deleted,
        "deleted_by_admin": deleted and m.deleted_by != m.sender_email,
        "body": "" if deleted else (m.body or ""),
        "edited": m.edited_at is not None and not deleted,
        "time": m.created_at.strftime("%I:%M %p"),
        "date": m.created_at.strftime("%A, %d %B %Y"),
        "iso": m.created_at.isoformat(),
        "can_edit": m.sender_email == me and not deleted and not m.file_id
                    and (chat_now() - m.created_at) <= EDIT_WINDOW,
        "can_delete": (m.sender_email == me or me_is_admin()) and not deleted,
    }
    if m.file and not deleted:
        item["file"] = {
            "name": m.file.filename,
            "size": m.file.size,
            "image": m.file.mimetype.startswith("image/"),
            "url": url_for("chat.file", file_id=m.file.id),
        }
    return item


def purge_messages(email, by):
    for m in ChatMessage.query.filter_by(sender_email=email, deleted_at=None).all():
        m.deleted_at = chat_now()
        m.deleted_by = by
        m.body = None
        if m.file_id:
            ChatFile.query.filter_by(id=m.file_id).delete(synchronize_session=False)
            m.file_id = None


@chat_bp.app_context_processor
def inject_chat_unread():
    email = current_email()
    if not is_active_member(email):
        return {}
    return {"chat_unread": unread_for(email)}


# ---------- sign in / out ----------

@chat_bp.route("/login")
def login():
    if is_active_member(current_email()):
        return redirect(url_for("chat.inbox"))
    return render_template("chat/login.html")


@chat_bp.route("/logout")
def logout():
    session.pop("chat_email", None)
    session.pop("chat_name", None)
    return redirect(url_for("chat.login"))


# ---------- chat room ----------

@chat_bp.route("/")
@chat_required
def inbox():
    me = current_email()
    mark_seen(me)
    messages = ChatMessage.query.order_by(ChatMessage.id.desc()).limit(200).all()[::-1]
    return render_template(
        "chat/inbox.html",
        me=me,
        name=current_name(),
        group=group_name(),
        is_admin=me_is_admin(),
        members=sorted(active_member_emails()),
        admins=chat_admin_set(),
        messages=messages,
        serialize=lambda m: serialize(m, me),
    )


@chat_bp.route("/send", methods=["POST"])
@chat_required
def send():
    me = current_email()
    body = (request.form.get("body") or "").strip()
    upload = request.files.get("file")
    has_file = upload is not None and bool(upload.filename)

    if len(body) > MAX_TEXT:
        return jsonify(error=f"Message is too long. The limit is {MAX_TEXT} characters."), 400
    if not body and not has_file:
        return jsonify(error="Type a message or choose a file."), 400

    file_rec = None
    if has_file:
        file_rec, error = save_upload(upload, me)
        if error:
            return jsonify(error=error), 400
        db.session.add(file_rec)
        db.session.flush()

    msg = ChatMessage(
        sender_email=me,
        sender_name=current_name(),
        body=body or None,
        file_id=file_rec.id if file_rec else None,
    )
    db.session.add(msg)
    db.session.commit()
    mark_seen(me)

    notify_recipients(me, current_name(), body or None)
    return jsonify(message=serialize(msg, me))


@chat_bp.route("/edit/<int:message_id>", methods=["POST"])
@chat_required
def edit(message_id):
    me = current_email()
    msg = ChatMessage.query.get_or_404(message_id)
    if msg.sender_email != me:
        abort(403)
    if msg.deleted_at is not None or msg.file_id:
        return jsonify(error="This message cannot be edited."), 400
    if chat_now() - msg.created_at > EDIT_WINDOW:
        return jsonify(error="Messages can only be edited within 48 hours."), 400

    body = (request.get_json(silent=True) or {}).get("body", "").strip()
    if not body:
        return jsonify(error="Message cannot be empty."), 400
    if len(body) > MAX_TEXT:
        return jsonify(error=f"Message is too long. The limit is {MAX_TEXT} characters."), 400

    msg.body = body
    msg.edited_at = chat_now()
    db.session.commit()
    return jsonify(message=serialize(msg, me))


@chat_bp.route("/delete/<int:message_id>", methods=["POST"])
@chat_required
def delete(message_id):
    me = current_email()
    msg = ChatMessage.query.get_or_404(message_id)
    if msg.sender_email != me and not me_is_admin():
        abort(403)
    if msg.deleted_at is None:
        msg.deleted_at = chat_now()
        msg.deleted_by = me
        msg.body = None
        if msg.file_id:
            ChatFile.query.filter_by(id=msg.file_id).delete(synchronize_session=False)
            msg.file_id = None
        db.session.commit()
    return jsonify(message=serialize(msg, me))


@chat_bp.route("/poll")
@chat_required
def poll():
    me = current_email()
    after = request.args.get("after", type=int, default=0)
    rows = (
        ChatMessage.query
        .filter(ChatMessage.id > after)
        .order_by(ChatMessage.id.asc())
        .limit(100)
        .all()
    )
    mark_seen(me)
    return jsonify(messages=[serialize(m, me) for m in rows])


@chat_bp.route("/state")
@chat_required
def state():
    me = current_email()
    raw = request.args.get("ids", "")
    ids = [int(i) for i in raw.split(",") if i.isdigit()]
    rows = ChatMessage.query.filter(ChatMessage.id.in_(ids)).all() if ids else []
    return jsonify(messages=[serialize(m, me) for m in rows])


@chat_bp.route("/badge")
@chat_required
def badge():
    return jsonify(unread=unread_for(current_email()))


@chat_bp.route("/prefs", methods=["GET", "POST"])
@chat_required
def prefs():
    me = current_email()
    pref = get_pref(me)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        for key in ("email_alerts", "push_alerts", "show_preview"):
            if key in data:
                setattr(pref, key, bool(data[key]))
        db.session.commit()
    return jsonify(
        email_alerts=pref.email_alerts,
        push_alerts=pref.push_alerts,
        show_preview=pref.show_preview,
    )


@chat_bp.route("/push/key")
@chat_required
def push_key():
    return jsonify(public_key=os.getenv("VAPID_PUBLIC_KEY", ""))


@chat_bp.route("/push/subscribe", methods=["POST"])
@chat_required
def push_subscribe():
    me = current_email()
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        return jsonify(error="Invalid subscription."), 400

    sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if not sub:
        sub = PushSubscription(endpoint=endpoint)
        db.session.add(sub)
    sub.email = me
    sub.p256dh = keys["p256dh"]
    sub.auth = keys["auth"]
    db.session.commit()
    return jsonify(ok=True)


@chat_bp.route("/push/unsubscribe", methods=["POST"])
@chat_required
def push_unsubscribe():
    endpoint = (request.get_json(silent=True) or {}).get("endpoint")
    if endpoint:
        PushSubscription.query.filter_by(endpoint=endpoint, email=current_email()).delete()
        db.session.commit()
    return jsonify(ok=True)


@chat_bp.route("/sw.js")
def service_worker():
    response = send_from_directory(
        os.path.join(current_app.root_path, "static", "js"),
        "chat-sw.js",
        mimetype="application/javascript",
    )
    response.headers["Service-Worker-Allowed"] = "/chat/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@chat_bp.route("/file/<int:file_id>")
@chat_required
def file(file_id):
    f = ChatFile.query.get_or_404(file_id)
    live = ChatMessage.query.filter_by(file_id=file_id, deleted_at=None).first()
    if not live:
        abort(404)
    disposition = "inline" if f.mimetype in INLINE else "attachment"
    resp = Response(f.data, mimetype=f.mimetype)
    resp.headers["Content-Disposition"] = f'{disposition}; filename="{f.filename}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


# ---------- member management (admins only) ----------

@chat_bp.route("/manage")
@chat_admin_required
def manage():
    q = (request.args.get("q") or "").strip().lower()
    query = ChatMember.query
    if q:
        query = query.filter(or_(
            ChatMember.email.ilike(f"%{q}%"),
            ChatMember.name.ilike(f"%{q}%"),
        ))
    members = query.order_by(ChatMember.active.desc(), ChatMember.email.asc()).all()
    return render_template(
        "chat/manage.html",
        me=current_email(),
        group=group_name(),
        q=q,
        members=members,
        total_active=ChatMember.query.filter_by(active=True).count(),
        total_inactive=ChatMember.query.filter_by(active=False).count(),
    )


@chat_bp.route("/manage/add", methods=["POST"])
@chat_admin_required
def manage_add():
    me = current_email()
    make_admin = request.form.get("make_admin") == "on"
    added, reactivated, skipped, invited = 0, 0, [], []
    seen = set()

    for line in (request.form.get("entries") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        email_part, _, name_part = line.partition("|")
        email = email_part.strip().lower()
        name = name_part.strip() or None

        if not EMAIL_RE.match(email):
            skipped.append(f"{line} (not a valid email)")
            continue
        if email in seen:
            continue
        seen.add(email)

        row = ChatMember.query.filter_by(email=email).first()
        if row and row.active:
            skipped.append(f"{email} (already a member)")
            continue
        if row:
            row.active = True
            row.is_admin = make_admin or row.is_admin
            if name:
                row.name = name
            reactivated += 1
        else:
            db.session.add(ChatMember(email=email, name=name, is_admin=make_admin,
                                      active=True, added_by=me))
            added += 1
            invited.append(email)

    db.session.commit()
    send_invites(invited, current_name())

    flash(f"Added {added} and restored {reactivated}.", "success")
    if skipped:
        flash("Skipped: " + "; ".join(skipped[:10]) + (" …" if len(skipped) > 10 else ""), "error")
    return redirect(url_for("chat.manage"))


@chat_bp.route("/manage/<email>/remove", methods=["POST"])
@chat_admin_required
def manage_remove(email):
    email = email.lower()
    me = current_email()
    row = ChatMember.query.filter_by(email=email).first_or_404()

    if email == me:
        flash("You cannot remove yourself.", "error")
    elif row.active and row.is_admin and chat_admin_count() <= 1:
        flash("At least one admin must stay in the chat.", "error")
    else:
        row.active = False
        if request.form.get("purge") == "on":
            purge_messages(email, me)
        db.session.commit()
        flash(f"{email} has been removed from the chat.", "success")
    return redirect(url_for("chat.manage"))


@chat_bp.route("/manage/<email>/restore", methods=["POST"])
@chat_admin_required
def manage_restore(email):
    row = ChatMember.query.filter_by(email=email.lower()).first_or_404()
    row.active = True
    db.session.commit()
    flash(f"{row.email} can use the chat again.", "success")
    return redirect(url_for("chat.manage"))


@chat_bp.route("/manage/<email>/toggle-admin", methods=["POST"])
@chat_admin_required
def manage_toggle_admin(email):
    email = email.lower()
    me = current_email()
    row = ChatMember.query.filter_by(email=email).first_or_404()

    if email == me:
        flash("You cannot change your own admin role.", "error")
    elif row.is_admin and row.active and chat_admin_count() <= 1:
        flash("At least one admin must stay in the chat.", "error")
    else:
        row.is_admin = not row.is_admin
        db.session.commit()
        flash(f"{email} is {'now an admin' if row.is_admin else 'no longer an admin'}.", "success")
    return redirect(url_for("chat.manage"))