"""Client reviews (Marco, 2026-12-12): practitioners ask their clients for a review.

- Lead page → "Ask for a review": emails the client a private link /review/<token> (or just makes the
  link to send by text/WhatsApp). One review per client; the client can come back and change it.
- The client gives 1–5 stars, an optional comment, how their name is shown ("Maria G.", "Maria" or
  anonymous) and whether the practitioner may show it on their public profile.
- The practitioner and team get an email + push alert. Menu → Reviews lists them; a review the
  client allowed can be shown on the profile page (numer.life/<slug>/about) or hidden. Nothing is
  public until the practitioner chooses "Show on my profile"; a changed review goes back to waiting.
- When a client is deleted (retention), a published review stays with its public name only;
  any other review is deleted with them.
"""
from __future__ import annotations

import secrets

from flask import abort, flash, redirect, render_template, request, url_for

from app import BASE_URL, app, current_user, db, iso, login_required, now_utc, open_db, workspace_owner_id

MAX_BODY = 1500
SUBMIT_LIMIT_PER_HOUR = 20
NAME_STYLES = ("first_initial", "first_name", "anonymous")

T = {
    "en": {
        "title": "How was your experience with {who}?",
        "intro": "Your review helps {who} and the people thinking of a reading.",
        "rating": "Your rating",
        "stars": {1: "1 star: poor", 2: "2 stars: fair", 3: "3 stars: good", 4: "4 stars: very good", 5: "5 stars: excellent"},
        "body": "Your review (optional)",
        "body_hint": "What did you value? What changed for you? Please don't include private details.",
        "name": "Show my name as",
        "anonymous": "Anonymous client",
        "public": "{who} may show my review on their public profile page.",
        "public_hint": "If you leave this unticked, only {who} sees your review.",
        "save": "Send my review",
        "update": "Update my review",
        "saved": "Thank you for your review!",
        "thanks_title": "Thank you, {first_name}!",
        "thanks_body": "{who} has your review. You can change it below at any time.",
        "error_rating": "Please choose a star rating.",
        "error_limit": "Too many reviews from your connection. Please try again in an hour.",
        "your_numerologist": "your numerologist",
        "invite_subject": "{first_name}, would you review your reading with {who}?",
        "invite_lead": "Hi {first_name}, thank you for your reading with {who}.",
        "invite_body": "Would you take a minute to share how it went? Choose your stars and, if you like, write a few words.",
        "invite_button": "Leave my review",
        "invite_private": "This link is private to you. Please don't forward it.",
    },
    "es": {
        "title": "¿Cómo fue tu experiencia con {who}?",
        "intro": "Tu opinión ayuda a {who} y a quienes están pensando en una lectura.",
        "rating": "Tu calificación",
        "stars": {1: "1 estrella: mala", 2: "2 estrellas: regular", 3: "3 estrellas: buena", 4: "4 estrellas: muy buena", 5: "5 estrellas: excelente"},
        "body": "Tu opinión (opcional)",
        "body_hint": "¿Qué valoraste? ¿Qué cambió para ti? Por favor no incluyas datos privados.",
        "name": "Mostrar mi nombre como",
        "anonymous": "Cliente anónimo",
        "public": "{who} puede mostrar mi opinión en su página de perfil pública.",
        "public_hint": "Si no lo marcas, solo {who} verá tu opinión.",
        "save": "Enviar mi opinión",
        "update": "Actualizar mi opinión",
        "saved": "¡Gracias por tu opinión!",
        "thanks_title": "¡Gracias, {first_name}!",
        "thanks_body": "{who} ya tiene tu opinión. Puedes cambiarla abajo cuando quieras.",
        "error_rating": "Elige una calificación de estrellas.",
        "error_limit": "Demasiados envíos desde tu conexión. Inténtalo de nuevo en una hora.",
        "your_numerologist": "tu numeróloga",
        "invite_subject": "{first_name}, ¿nos cuentas cómo fue tu lectura con {who}?",
        "invite_lead": "Hola {first_name}, gracias por tu lectura con {who}.",
        "invite_body": "¿Te tomas un minuto para contar cómo te fue? Elige tus estrellas y, si quieres, escribe unas palabras.",
        "invite_button": "Dejar mi opinión",
        "invite_private": "Este enlace es solo para ti. Por favor no lo reenvíes.",
    },
}


# ---------------------------------------------------------------------------- helpers
def _lang(lead) -> str:
    import orders
    return orders._lead_lang(lead)


def _first_name(lead) -> str:
    return (lead["full_name"].split() or ["there"])[0]


def _who(practitioner, lang: str) -> str:
    return practitioner["display_name"] if practitioner is not None and practitioner["display_name"] \
        else T[lang]["your_numerologist"]


def public_name(full_name: str, style: str, lang: str = "en") -> str:
    parts = (full_name or "").split()
    if style == "anonymous" or not parts:
        return T[lang]["anonymous"]
    first = parts[0].capitalize()
    if style == "first_name" or len(parts) == 1:
        return first
    return f"{first} {parts[-1][0].upper()}."


def review_for_lead(lead_id: int):
    return db().execute("SELECT * FROM reviews WHERE lead_id = ?", (lead_id,)).fetchone()


def review_url(review) -> str:
    return f"{BASE_URL}/review/{review['token']}"


def can_request(lead) -> bool:
    return lead["status"] == "captured" and bool(lead["practitioner_id"])


def _scope(user):
    """SQL condition + params: the reviews this staff account may see."""
    if user["role"] == "admin":
        return "1", ()
    return "reviews.practitioner_id = ?", (workspace_owner_id(user),)


def new_count(user) -> int:
    condition, params = _scope(user)
    return db().execute(f"SELECT COUNT(*) FROM reviews WHERE status = 'submitted' AND seen_at IS NULL AND {condition}",
                        params).fetchone()[0]


AVATAR_COLOURS = 8  # .g-c0 … .g-c7 in app.css


def ago(stamp: str, now=None) -> str:
    """Google-style age: 'today', '3 days ago', 'a week ago', '2 months ago', 'a year ago'."""
    import datetime as dt
    then = dt.datetime.fromisoformat(stamp)
    if then.tzinfo is None:
        then = then.replace(tzinfo=dt.timezone.utc)
    days = max(0, ((now or now_utc()) - then).days)
    for size, one, many in ((365, "a year ago", "{n} years ago"), (30, "a month ago", "{n} months ago"),
                            (7, "a week ago", "{n} weeks ago"), (1, "a day ago", "{n} days ago")):
        if days >= size:
            n = days // size
            return one if n == 1 else many.format(n=n)
    return "today"


def published_for(practitioner_id: int) -> dict:
    """Reviews the practitioner chose to show (and the client allowed), with Google-style summary."""
    rows = db().execute("SELECT id, rating, body, public_name, submitted_at FROM reviews WHERE practitioner_id = ?"
                        " AND status = 'published' AND allow_public = 1 ORDER BY submitted_at DESC",
                        (practitioner_id,)).fetchall()
    items = [{"rating": r["rating"], "body": r["body"], "name": r["public_name"], "ago": ago(r["submitted_at"]),
              "initial": (r["public_name"] or "?")[0].upper(),
              "colour": r["id"] % AVATAR_COLOURS} for r in rows]
    count = len(items)
    average = round(sum(i["rating"] for i in items) / count, 1) if count else None
    bars = [{"stars": n, "count": sum(1 for i in items if i["rating"] == n),
             "pct": round(100 * sum(1 for i in items if i["rating"] == n) / count) if count else 0}
            for n in (5, 4, 3, 2, 1)]
    return {"rows": items, "count": count, "average": average, "bars": bars,
            "full_stars": int(average + 0.5) if average else 0}


def _menu_count():
    user = current_user()
    if user is None:
        return 0
    try:
        return new_count(user)
    except Exception:  # never break the menu
        return 0


app.jinja_env.globals.update(review_for_lead=review_for_lead, review_url=review_url,
                             review_can_request=can_request, reviews_new=_menu_count)


# ---------------------------------------------------------------------------- practitioner: request
def ensure_review(connection, lead, user):
    connection.execute("INSERT OR IGNORE INTO reviews (lead_id, practitioner_id, token, lang, requested_at,"
                       " requested_by) VALUES (?, ?, ?, ?, ?, ?)",
                       (lead["id"], lead["practitioner_id"], secrets.token_urlsafe(24), _lang(lead),
                        iso(now_utc()), user["id"]))
    return connection.execute("SELECT * FROM reviews WHERE lead_id = ?", (lead["id"],)).fetchone()


def queue_request_email(connection, lead, review) -> None:
    import emails
    practitioner = connection.execute("SELECT * FROM users WHERE id = ?", (lead["practitioner_id"],)).fetchone()
    lang = _lang(lead)
    t = T[lang]
    first_name, who = _first_name(lead), _who(practitioner, lang)
    context = {"t": t, "lang": lang, "email_lang": lang, "first_name": first_name, "who": who,
               "page_url": review_url(review),
               "card": emails._card(practitioner) if practitioner is not None and practitioner["is_active"] else None}
    text, html = emails._render_pair("review_request", **context)
    emails.enqueue(connection, "review_request", lead["email"],
                   t["invite_subject"].format(first_name=first_name, who=who), text, html, lead_id=lead["id"])
    connection.execute("UPDATE reviews SET emailed_at = ? WHERE id = ?", (iso(now_utc()), review["id"]))


@app.post("/leads/<int:lead_id>/review")
@login_required
def review_request(lead_id):
    import workspace
    lead = workspace.scoped_lead(lead_id)
    back = url_for("lead_detail", lead_id=lead_id) + "#review"
    if not can_request(lead):
        flash("Reviews can be requested from clients who unlocked their report and have a practitioner.", "error")
        return redirect(back)
    send = request.form.get("send") == "yes" and bool(lead["email"])
    with open_db() as connection:
        review = ensure_review(connection, lead, current_user())
        if send:
            queue_request_email(connection, lead, review)
    if send:
        import emails
        emails.kick()
        flash(f"Asked {_first_name(lead)} for a review by email.", "info")
    else:
        flash("Review link ready. Copy it and send it however you like.", "info")
    return redirect(back)


# ---------------------------------------------------------------------------- client page
def _public_review(token: str):
    if not token or len(token) > 64:
        abort(404)
    review = db().execute("SELECT * FROM reviews WHERE token = ? AND lead_id IS NOT NULL", (token,)).fetchone()
    if review is None:
        abort(404)
    lead = db().execute("SELECT * FROM leads WHERE id = ?", (review["lead_id"],)).fetchone()
    if lead is None or lead["status"] != "captured":
        abort(404)
    practitioner = db().execute("SELECT * FROM users WHERE id = ?", (review["practitioner_id"],)).fetchone()
    return review, lead, practitioner


def _render(review, lead, practitioner, errors=(), form=None, status=200):
    lang = _lang(lead)
    t = T[lang]
    first = _first_name(lead)
    form = form or {"rating": review["rating"], "body": review["body"], "name_style": review["name_style"],
                    "allow_public": review["allow_public"] if review["submitted_at"] else 1}
    names = [(style, public_name(lead["full_name"], style, lang)) for style in NAME_STYLES]
    return render_template("review_public.html", review=review, lead=lead, practitioner=practitioner, t=t, lang=lang,
                           who=_who(practitioner, lang), first_name=first, names=names, errors=list(errors),
                           form=form), status


@app.get("/review/<token>")
def review_public(token):
    review, lead, practitioner = _public_review(token)
    return _render(review, lead, practitioner)


@app.post("/review/<token>")
def review_submit(token):
    import emails
    import intake
    import notify
    review, lead, practitioner = _public_review(token)
    if request.form.get("website"):  # honeypot
        return redirect(url_for("review_public", token=token))
    lang = _lang(lead)
    t = T[lang]
    rating = request.form.get("rating", type=int)
    body = (request.form.get("body") or "").replace("\r\n", "\n").strip()[:MAX_BODY]
    style = request.form.get("name_style") if request.form.get("name_style") in NAME_STYLES else "first_initial"
    allow = 1 if request.form.get("allow_public") == "yes" else 0
    form = {"rating": rating, "body": body, "name_style": style, "allow_public": allow}
    if rating not in t["stars"]:
        return _render(review, lead, practitioner, [t["error_rating"]], form, 400)
    if not intake.reserve_attempt("review", SUBMIT_LIMIT_PER_HOUR):
        return _render(review, lead, practitioner, [t["error_limit"]], form, 429)
    first_time = review["submitted_at"] is None
    with open_db() as connection:
        connection.execute(
            "UPDATE reviews SET rating = ?, body = ?, name_style = ?, public_name = ?, allow_public = ?,"
            " status = 'submitted', submitted_at = ?, published_at = NULL, seen_at = NULL WHERE id = ?",
            (rating, body, style, public_name(lead["full_name"], style, lang), allow, iso(now_utc()), review["id"]))
        import orders
        recipients = orders._staff_recipients(connection, review["practitioner_id"])
        stars = "★" * rating + "☆" * (5 - rating)
        subject = f"{'New' if first_time else 'Updated'} review from {lead['full_name']}: {stars}"
        for person in recipients:
            if not person["email_alerts"]:
                continue
            context = {"recipient_name": (person["display_name"] or "").split(" ")[0], "full_name": lead["full_name"],
                       "stars": stars, "body": body, "allow_public": allow, "first_time": first_time,
                       "reviews_url": f"{BASE_URL}/reviews#review-{review['id']}"}
            text, html = emails._render_pair("review_alert", **context)
            emails.enqueue(connection, "review_alert", person["email"], subject, text, html,
                           lead_id=lead["id"], user_id=person["id"])
    emails.kick()
    notify.queue([r["id"] for r in recipients], {
        "title": f"Review from {_first_name(lead)}: {stars}", "body": (body or "No comment")[:120],
        "url": f"/reviews#review-{review['id']}", "tag": f"review-{review['id']}"})
    flash(t["saved"], "info")
    return redirect(url_for("review_public", token=token))


@app.after_request
def _review_headers(response):
    if request.endpoint in ("review_public", "review_submit"):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


# ---------------------------------------------------------------------------- staff: reviews page
@app.get("/reviews")
@login_required
def reviews_list():
    user = current_user()
    condition, params = _scope(user)
    rows = db().execute(
        "SELECT reviews.*, leads.full_name, leads.id AS lid, users.display_name AS practitioner_name FROM reviews"
        " LEFT JOIN leads ON leads.id = reviews.lead_id JOIN users ON users.id = reviews.practitioner_id"
        f" WHERE reviews.submitted_at IS NOT NULL AND {condition}"
        " ORDER BY (reviews.status = 'submitted') DESC, reviews.submitted_at DESC", params).fetchall()
    waiting = db().execute(f"SELECT COUNT(*) FROM reviews WHERE submitted_at IS NULL AND {condition}", params).fetchone()[0]
    shown = [r["rating"] for r in rows]
    average = round(sum(shown) / len(shown), 1) if shown else None
    page = render_template("reviews.html", reviews=rows, waiting=waiting, average=average,
                           is_admin=user["role"] == "admin")
    with open_db() as connection:
        connection.execute(f"UPDATE reviews SET seen_at = ? WHERE seen_at IS NULL AND submitted_at IS NOT NULL"
                           f" AND {condition}", (iso(now_utc()), *params))
    return page


@app.post("/reviews/<int:review_id>/<action>")
@login_required
def review_moderate(review_id, action):
    if action not in ("show", "hide"):
        abort(404)
    user = current_user()
    condition, params = _scope(user)
    review = db().execute(f"SELECT * FROM reviews WHERE id = ? AND submitted_at IS NOT NULL AND {condition}",
                          (review_id, *params)).fetchone()
    if review is None:
        abort(404)
    if action == "show" and not review["allow_public"]:
        flash("This client asked to keep their review private, so it can't be shown on your profile.", "error")
        return redirect(url_for("reviews_list") + f"#review-{review_id}")
    with open_db() as connection:
        if action == "show":
            connection.execute("UPDATE reviews SET status = 'published', published_at = ? WHERE id = ?",
                               (iso(now_utc()), review_id))
        else:
            connection.execute("UPDATE reviews SET status = 'hidden', published_at = NULL WHERE id = ?", (review_id,))
    flash("Shown on your profile page." if action == "show" else "Hidden from your profile page.", "info")
    return redirect(url_for("reviews_list") + f"#review-{review_id}")
