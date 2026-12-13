from test_app import PASSWORD, AppTestCase, numer, token_from

import practitioner_news


class FeaturesEmailTest(AppTestCase):
    def test_build_in_both_languages(self):
        with numer.open_db() as connection:
            user = connection.execute("SELECT * FROM users WHERE id = ?", (self.practitioner_id,)).fetchone()
        subject, text, html, _ = practitioner_news.build(user)
        self.assertIn("Liliana", subject)
        self.assertIn("/settings/bookings", text)
        self.assertIn("/reviews", html)
        subject_es, text_es, _, _ = practitioner_news.build({**dict(user), "report_lang": "es"})
        self.assertIn("todo lo que numer.life", subject_es)
        self.assertIn("Abrir Reviews", text_es)

    def test_admin_sends_once_to_practitioners_only(self):
        team = numer.create_user("frank@example.com", PASSWORD, "practitioner", "Frank")
        with numer.open_db() as connection:
            connection.execute("UPDATE users SET team_of = ? WHERE id = ?", (self.practitioner_id, team))
        self.login("owner@example.com")
        page = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("Send to 2 practitioners", page)
        self.client.post("/admin/email/practitioner-features", data={"csrf_token": token_from(page), "confirm": "yes"})
        self.client.post("/admin/email/practitioner-features", data={"csrf_token": token_from(page), "confirm": "yes"})
        with numer.open_db() as connection:
            rows = connection.execute("SELECT to_addr FROM email_outbox WHERE kind = 'practitioner_features'"
                                      " ORDER BY to_addr").fetchall()
        self.assertEqual([r[0] for r in rows], ["frank@example.com", "liliana@example.com"])
