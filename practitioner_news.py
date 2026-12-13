"""What's new for practitioners (Marco, 2026-12-12): one email introducing their numer.life features.

Admin → Email → "Tell practitioners about their features": sent once to every active practitioner
and team member (not admins or the TAPNET account), in their report language (English or Spanish). Admins send
themselves the test version first (Admin → Email → Send test emails). This is a service email
about their own account, so it has no unsubscribe link.
"""
from __future__ import annotations

from flask import flash, redirect, request, url_for

from app import BASE_URL, app, iso, now_utc, open_db, role_required

FEATURES = {
    "en": [
        ("Alerts on your phone", "Install numer.life on your phone and turn on notifications to hear the moment a client writes in their journal, books, pays or leaves a review.", "/dashboard#alerts", "Turn on alerts"),
        ("Client journals", "Clients write notes on any day of their personal calendar. Read and answer them in Journal, where each note becomes a conversation.", "/journal", "Open Journal"),
        ("Each client's private page", "Report, readings, calendar and journal in one place. Send it from the client's page in Leads.", "/leads", "Open Leads"),
        ("Personal calendar", "30 days free for every client, then the CAD $250 yearly plan (numerology and Magialogía calendars).", "/settings/calendar", "Edit your guidance"),
        ("Paid sessions", "Clients pick a time and pay online. You get an alert, reminders and an Appointments list you can add to your own calendar.", "/settings/bookings", "Set up bookings"),
        ("Full written readings", "Clients buy a CAD $29 reading; you review it, add your personal note and send it.", "/settings/orders", "Paid reports"),
        ("Reviews", "Ask any client for a review. Choose which ones appear on your profile page, shown like Google reviews.", "/reviews", "Open Reviews"),
        ("Get paid directly", "Connect your PayPal so clients pay you directly. TAPNET sends one invoice a month for its 25%.", "/settings/paypal", "Connect PayPal"),
        ("Clients refer friends", "Each friend a client refers who requests a report gives that client a free calendar month.", None, None),
        ("Two-step sign-in", "Protect your clients' details with a code from an authenticator app when you sign in.", "/settings/two-step", "Turn it on"),
    ],
    "es": [
        ("Alertas en tu teléfono", "Instala numer.life en tu teléfono y activa las notificaciones para saber al instante cuando un cliente escribe en su diario, reserva, paga o deja una opinión.", "/dashboard#alerts", "Activar alertas"),
        ("Diarios de tus clientes", "Tus clientes escriben notas en cualquier día de su calendario personal. Léelas y respóndelas en el menú Journal: cada nota se convierte en una conversación.", "/journal", "Abrir Journal"),
        ("La página privada de cada cliente", "Informe, lecturas, calendario y diario en un solo lugar. Envíala desde la ficha del cliente en Leads.", "/leads", "Abrir Leads"),
        ("Calendario personal", "30 días gratis para cada cliente y luego el plan anual de CAD $250 (calendario de numerología y de Magialogía).", "/settings/calendar", "Editar tus textos"),
        ("Sesiones pagadas", "Tus clientes eligen una hora y pagan en línea. Recibes una alerta, recordatorios y una lista de citas que puedes añadir a tu propio calendario.", "/settings/bookings", "Configurar reservas"),
        ("Lecturas completas por escrito", "Tus clientes compran una lectura de CAD $29; tú la revisas, añades tu nota personal y la envías.", "/settings/orders", "Lecturas pagadas"),
        ("Opiniones", "Pide una opinión a cualquier cliente. Elige cuáles aparecen en tu página de perfil, con el estilo de las reseñas de Google (menú Reviews).", "/reviews", "Abrir Reviews"),
        ("Cobra directamente", "Conecta tu PayPal para que tus clientes te paguen a ti. TAPNET envía una factura al mes por su 25%.", "/settings/paypal", "Conectar PayPal"),
        ("Tus clientes recomiendan", "Cada amigo que un cliente recomienda y pide su informe le da a ese cliente un mes de calendario gratis.", None, None),
        ("Inicio de sesión en dos pasos", "Protege los datos de tus clientes con un código de una app de autenticación al iniciar sesión.", "/settings/two-step", "Activarlo"),
    ],
}

T = {
    "en": {"subject": "{first_name}, here's everything numer.life does for you",
           "lead": "Hi {first_name},",
           "intro": "numer.life has grown a lot. Here's what you can use today to look after your clients and grow your practice:",
           "outro": "Questions or ideas? Just reply to this email.",
           "button": "Open my dashboard", "sign": "The numer.life team at TAPNET"},
    "es": {"subject": "{first_name}, todo lo que numer.life hace por ti",
           "lead": "Hola {first_name}:",
           "intro": "numer.life ha crecido mucho. Esto es lo que ya puedes usar para cuidar a tus clientes y hacer crecer tu práctica:",
           "outro": "¿Preguntas o ideas? Responde a este correo.",
           "button": "Abrir mi panel", "sign": "El equipo de numer.life en TAPNET"},
}


def build(user) -> tuple[str, str, str, dict]:
    """(subject, text, html, headers) for one practitioner or team member."""
    import emails
    lang = "es" if (user["report_lang"] if "report_lang" in user.keys() else "en") == "es" else "en"
    team_owner = user["team_of"] if "team_of" in user.keys() else None
    features = [f for f in FEATURES[lang] if not (team_owner and f[2] in ("/settings/paypal",))]
    first_name = ((user["display_name"] or "").split() or ["there"])[0]
    t = T[lang]
    context = {"t": t, "lang": lang, "email_lang": lang, "first_name": first_name, "base": BASE_URL,
               "features": [{"title": a, "body": b, "url": f"{BASE_URL}{c}" if c else None, "link": d}
                            for a, b, c, d in features]}
    text, html = emails._render_pair("practitioner_features", **context)
    return t["subject"].format(first_name=first_name), text, html, {}


def candidates(connection) -> list:
    return connection.execute("SELECT * FROM users WHERE is_active = 1 AND role = 'practitioner'"
                              " AND features_emailed_at IS NULL AND COALESCE(slug, '') != 'tapnet'"
                              " ORDER BY id").fetchall()


def _count() -> int:
    with open_db() as connection:
        return len(candidates(connection))


app.jinja_env.globals["practitioner_features_count"] = _count


@app.post("/admin/email/practitioner-features")
@role_required("admin")
def admin_practitioner_features():
    import emails
    if request.form.get("confirm") != "yes":
        flash("Tick the box to confirm.", "error")
        return redirect(url_for("admin") + "#email")
    with open_db() as connection:
        people = candidates(connection)
        for person in people:
            subject, text, html, headers = build(person)
            emails.enqueue(connection, "practitioner_features", person["email"], subject, text, html, headers,
                           user_id=person["id"])
            connection.execute("UPDATE users SET features_emailed_at = ? WHERE id = ?", (iso(now_utc()), person["id"]))
    emails.kick()
    flash(f"Features email queued for {len(people)} practitioner{'s' if len(people) != 1 else ''} and team member"
          f"{'s' if len(people) != 1 else ''}.", "info")
    return redirect(url_for("admin") + "#email")
