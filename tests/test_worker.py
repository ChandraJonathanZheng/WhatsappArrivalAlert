import datetime as dt
from email.message import EmailMessage
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import worker

def fixture(parts, *, thread="123456", sender="Airbnb <express@airbnb.com>",
            subject="RE: Reservation for Demo Loft, Dec 24 – 29",
            auth="mx.google.com; dkim=pass header.i=@express.airbnb.com; dmarc=pass (p=REJECT) header.from=airbnb.com"):
    m = EmailMessage()
    m["From"], m["Subject"] = sender, subject
    if auth:
        m["Authentication-Results"] = auth
    body = "RESERVATION FOR DEMO LOFT\n\nFor your protection and safety, always communicate through Airbnb\n\n"
    for i, (role, content) in enumerate(parts):
        body += f"   DEMO PERSON {i}\n\n   {role}\n\n   {content}\n\n"
    body += f"Reply\n[https://www.airbnb.com/hosting/thread/{thread}?thread_type=home_booking&inbox_type=host]\n\nFooter: arrive at 4 PM. We are here.\n"
    m.set_content(body)
    return m.as_bytes()

class FakeGmail:
    def __init__(self, records):
        self.records = records
    def messages(self, since):
        return [k for k,v in self.records.items() if v[0] >= since]
    def raw(self, mid):
        return self.records[mid]

class FakeWA:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail
    def send(self, listing, stamp):
        self.sent.append((listing, stamp))
        if self.fail:
            raise TimeoutError()
        return "wamid.fake"

class ClassifierTests(unittest.TestCase):
    def test_confirmed(self):
        for line in ["We are here", "We're here now.", "We've arrived!", "I’m here.",
                     "We have just arrived", "We already arrive", "Just arrived",
                     "We are at the entrance", "We arrived well in your beautiful place."]:
            with self.subTest(line=line):
                self.assertTrue(worker.classify(line))
    def test_future_negation_other_location(self):
        for line in ["We will arrive at 4pm", "What time will you arrive?", "We haven't arrived yet",
                     "We are almost here", "We are here at the airport", "We arrived in Taiwan.",
                     "I arrived at Taipei Main station", "Here is my passport", "When we arrive, we'll text you",
                     "Can I be here?", "We are not here", "We are here at our hotel"]:
            with self.subTest(line=line):
                self.assertFalse(worker.classify(line))
    def test_guest_vs_host(self):
        self.assertIsNone(worker.parse_airbnb(fixture([("Host","We are here")])) )
        self.assertEqual(worker.parse_airbnb(fixture([("Booker","We are here"),("Co-host","OK")]))[0], "Demo Loft")
        self.assertIsNone(worker.parse_airbnb(fixture([("Guest","We will arrive"),("Co-host","We are here")])))
    def test_bundled_translated_guest(self):
        raw=fixture([("Booker","We are at the entrance\n\nAutomatically translated from original message:\n\n我們在門口"),
                     ("Booker","Image sent"),("Booker","OK, thanks!")])
        self.assertIsNotNone(worker.parse_airbnb(raw))
    def test_footer_is_ignored(self):
        self.assertIsNone(worker.parse_airbnb(fixture([("Guest","Thank you")])))
    def test_sender_auth_and_format_guard(self):
        opts=[{"sender":"Other <express@airbnb.fake>"},{"auth":""},
              {"auth":"mx.google.com; dmarc=fail header.from=airbnb.com"},{"subject":"Schedule update"}]
        for opt in opts:
            self.assertIsNone(worker.parse_airbnb(fixture([("Guest","We're here")],**opt)))
    def test_email_history_without_role(self):
        m=EmailMessage()
        m["From"]="Airbnb <express@airbnb.com>"
        m["Authentication-Results"]="mx.google.com; dmarc=pass header.from=airbnb.com"
        m["Subject"]="RE: Reservation for Demo Loft, Dec 24 – 29"
        m.set_content("I am here. Reply")
        self.assertIsNone(worker.parse_airbnb(m.as_bytes()))

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.now=int(time.time())
        self.dbpath=Path(self.temp.name)/"test.db"
        self.store=worker.Store(self.dbpath, self.now-60)
    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()
    def test_no_duplicate_with_repeated_digest_restart(self):
        m1=fixture([("Guest","We are here")])
        m2=fixture([("Guest","We are here"),("Guest","Thank you")])
        w=FakeWA()
        worker.poll(FakeGmail({"a":(self.now,m1),"b":(self.now+1,m2)}),self.store,w,now=self.now+2)
        self.store.db.close()
        self.store=worker.Store(self.dbpath,self.now+20)
        worker.poll(FakeGmail({"c":(self.now+3,m2)}),self.store,w,now=self.now+5)
        self.assertEqual(len(w.sent),1)
        self.assertEqual(w.sent[0][0],"Demo Loft")
    def test_two_different_reservations(self):
        msg1=fixture([("Guest","We are here")],thread="111")
        msg2=fixture([("Guest","We are here")],thread="222")
        w=FakeWA()
        worker.poll(FakeGmail({"a":(self.now,msg1),"b":(self.now,msg2)}),self.store,w,now=self.now+1)
        self.assertEqual(len(w.sent),2)
    def test_cold_start_and_stale(self):
        old=fixture([("Guest","We are here")],thread="333")
        new=fixture([("Guest","We are here")],thread="444")
        w=FakeWA()
        worker.poll(FakeGmail({"old":(self.now-61,old),"new":(self.now,new)}),self.store,w,now=self.now+1)
        self.assertEqual(len(w.sent),1)
    def test_ambiguous_send_not_retried(self):
        w=FakeWA(fail=True)
        msg=fixture([("Guest","We are here")])
        worker.poll(FakeGmail({"a":(self.now,msg)}),self.store,w,now=self.now+1)
        worker.poll(FakeGmail({"b":(self.now+2,msg)}),self.store,w,now=self.now+3)
        self.assertEqual(len(w.sent),1)
        self.assertEqual(self.store.db.execute("SELECT status FROM alerts").fetchone()[0],"review_required")
    def test_dry_run_never_calls_whatsapp(self):
        msg=fixture([("Guest","We are here")])
        worker.poll(FakeGmail({"a":(self.now,msg)}),self.store,None,now=self.now+1)
        self.assertEqual(self.store.db.execute("SELECT status FROM alerts").fetchone()[0],"dry_run")
    def test_crash_after_reserve_does_not_resend(self):
        msg=fixture([("Guest","We are here")])
        key=worker.parse_airbnb(msg)[1]
        self.assertTrue(self.store.reserve(key))
        w=FakeWA()
        worker.poll(FakeGmail({"a":(self.now,msg)}),self.store,w,now=self.now+1)
        self.assertEqual(w.sent,[])
    def test_meta_payload_contains_only_property_and_time(self):
        w=worker.WhatsApp(recipient="628000000001",phone_id="123",token="dummy",version="v27.0",template="airbnb_arrival_alert",language="id")
        with patch("worker.http_json",return_value={"messages":[{"id":"wamid.test"}]}) as call:
            self.assertEqual(w.send("Demo Loft","2026-12-24 16:00"),"wamid.test")
        params=call.call_args.kwargs["payload"]["template"]["components"][0]["parameters"]
        self.assertEqual([p["text"] for p in params],["Demo Loft","2026-12-24 16:00"])
        self.assertEqual(call.call_args.kwargs["payload"]["to"],"628000000001")

if __name__=="__main__":
    unittest.main()
