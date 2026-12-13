import datetime as dt

from test_app import PASSWORD, numer, token_from
from test_calendars import CalendarTestCase

import retention


class ReviewsTest(CalendarTestCase):
    def ask(self, lead_id, send="yes"):
        page = self.client.get(f"/leads/{lead_id}").get_data(as_text=True)
        self.assertIn("Ask for a review", page)
        self.client.post(f"/leads/{lead_id}/review", data={"csrf_token": token_from(page), "send": send})
        with numer.open_db() as connection:
            return connection.execute("SELECT * FROM reviews WHERE lead_id = ?", (lead_id,)).fetchone()

    def submit_review(self, token, **data):
        page = self.client.get(f"/review/{token}")
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        form = {"csrf_token": token_from(page.get_data(as_text=True)), "rating": "5", "body": "Wonderful reading",
                "name_style": "first_initial", "allow_public": "yes"}
        form.update(data)
        return self.client.post(f"/review/{token}", data=form)

    def test_request_review_publish_on_profile(self):
        lead = self.lead_via_liliana()
        self.login("liliana@example.com")
        review = self.ask(lead["id"])
        with numer.open_db() as connection:
            mail = connection.execute("SELECT * FROM email_outbox WHERE kind = 'review_request'").fetchone()
        self.assertIn(f"/review/{review['token']}", mail["body_text"])
        self.client.post("/logout", data={"csrf_token": token_from(self.client.get("/dashboard").get_data(as_text=True))})

        bad = self.submit_review(review["token"], rating="")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.submit_review(review["token"]).status_code, 302)
        with numer.open_db() as connection:
            row = connection.execute("SELECT * FROM reviews WHERE id = ?", (review["id"],)).fetchone()
            alerts = connection.execute("SELECT count(*) FROM email_outbox WHERE kind = 'review_alert'").fetchone()[0]
        self.assertEqual((row["rating"], row["status"], row["allow_public"]), (5, "submitted", 1))
        self.assertNotIn(lead["full_name"], row["public_name"].replace(".", "") + "x")
        self.assertGreater(alerts, 0)

        about = self.client.get("/liliana/about").get_data(as_text=True)
        self.assertNotIn("Wonderful reading", about)

        self.login("liliana@example.com")
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("Reviews <span class=\"badge\">1</span>", page)
        listing = self.client.get("/reviews").get_data(as_text=True)
        self.assertIn("Wonderful reading", listing)
        self.client.post(f"/reviews/{review['id']}/show", data={"csrf_token": token_from(listing)})
        about = self.client.get("/liliana/about").get_data(as_text=True)
        self.assertIn("Wonderful reading", about)
        self.assertIn(row["public_name"], about)
        self.assertIn("1 review", about)
        self.assertIn('class="g-average">5.0<', about)
        self.assertIn("g-avatar g-c", about)
        self.assertIn("today", about)
        self.assertNotIn('style="', about.split('id="reviews"')[1].split("</section>")[0])

        # an edit by the client takes it off the profile until approved again
        self.submit_review(review["token"], body="Changed text", rating="4")
        self.assertNotIn("Changed text", self.client.get("/liliana/about").get_data(as_text=True))

    def test_private_review_cannot_be_published(self):
        lead = self.lead_via_liliana()
        self.login("liliana@example.com")
        review = self.ask(lead["id"], send="no")
        with numer.open_db() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM email_outbox WHERE kind = 'review_request'").fetchone()[0], 0)
        self.submit_review(review["token"], allow_public="")
        listing = self.client.get("/reviews").get_data(as_text=True)
        self.client.post(f"/reviews/{review['id']}/show", data={"csrf_token": token_from(listing)})
        with numer.open_db() as connection:
            self.assertEqual(connection.execute("SELECT status FROM reviews").fetchone()[0], "submitted")

    def test_other_practitioner_cannot_see_or_moderate(self):
        lead = self.lead_via_liliana()
        self.login("liliana@example.com")
        review = self.ask(lead["id"])
        self.submit_review(review["token"])
        self.client.post("/logout", data={"csrf_token": token_from(self.client.get("/dashboard").get_data(as_text=True))})
        numer.create_user("other@example.com", PASSWORD, "practitioner", "Other", slug="other")
        self.login("other@example.com")
        listing = self.client.get("/reviews").get_data(as_text=True)
        self.assertNotIn("Wonderful reading", listing)
        response = self.client.post(f"/reviews/{review['id']}/show", data={"csrf_token": token_from(listing)})
        self.assertEqual(response.status_code, 404)

    def test_retention_keeps_published_review_without_client(self):
        lead = self.lead_via_liliana()
        self.login("liliana@example.com")
        review = self.ask(lead["id"])
        self.submit_review(review["token"])
        listing = self.client.get("/reviews").get_data(as_text=True)
        self.client.post(f"/reviews/{review['id']}/show", data={"csrf_token": token_from(listing)})
        with numer.open_db() as connection:
            retention.delete_lead(connection, lead["id"])
            row = connection.execute("SELECT * FROM reviews").fetchone()
        self.assertIsNone(row["lead_id"])
        self.assertNotEqual(row["token"], review["token"])
        self.assertEqual(self.client.get(f"/review/{review['token']}").status_code, 404)
        self.assertIn("Wonderful reading", self.client.get("/liliana/about").get_data(as_text=True))
        self.assertIn("Wonderful reading", self.client.get("/reviews").get_data(as_text=True))


class AgoTest(ReviewsTest.__mro__[1]):
    def test_google_style_ages(self):
        import reviews
        now = numer.now_utc()
        stamp = lambda days: numer.iso(now - dt.timedelta(days=days))
        self.assertEqual([reviews.ago(stamp(d), now) for d in (0, 1, 3, 7, 20, 31, 75, 400, 800)],
                         ["today", "a day ago", "3 days ago", "a week ago", "2 weeks ago", "a month ago",
                          "2 months ago", "a year ago", "2 years ago"])
