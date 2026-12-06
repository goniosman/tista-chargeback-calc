"""
Backend tests against a simulated Tista - no network, nothing is charged or closed.
Run from the repo root:  python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="tista_test_")
os.environ["TISTA_CACHE_DIR"] = _TMP  # keep caches and close_log.jsonl out of the repo
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tista_delay_fetch as t  # noqa: E402

DISPUTES = "https://tista.app/manage/vendors/1/order_disputes"


def edit_page(status):
    selected = 'selected="selected" '
    opts = "".join(
        f'<option {selected if v == status else ""}value="{v}">{v}</option>'
        for v in ("awaiting_response_from_vendor", "under_review", "closed")
    )
    return f'<select name="order_dispute[status]">{opts}</select>'


class Resp:
    def __init__(self, code, location="", text="", url="https://tista.app/x"):
        self.status_code, self.headers, self.text, self.url = code, {"Location": location}, text, url


class FakeTista:
    """Thread-safe stand-in for the Tista HTTP session."""

    def __init__(self, posts=None, edit_status="closed", latency=0.0, valid_token="tok", reject_ids=()):
        self.posts = list(posts or [])
        self.edit_status, self.latency, self.valid_token = edit_status, latency, valid_token
        self.reject_ids = set(reject_ids)
        self.lock = threading.Lock()
        self.post_calls, self.inflight, self.max_inflight, self.token_fetches = [], 0, 0, 0

    def _wait(self):
        with self.lock:
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
        time.sleep(self.latency)
        with self.lock:
            self.inflight -= 1

    def get(self, url, **kw):
        self._wait()
        if url.endswith("/edit"):
            return Resp(200, text=edit_page(self.edit_status))
        with self.lock:
            self.token_fetches += 1
        return Resp(200, text=f'<meta name="csrf-token" content="{self.valid_token}">')

    def post(self, url, data=None, **kw):
        assert kw.get("allow_redirects") is False, "close must not follow redirects"
        self._wait()
        with self.lock:
            self.post_calls.append(dict(data))
            if self.posts:
                return self.posts.pop(0)
        did = url.rstrip("/").split("/")[-1]
        if data["authenticity_token"] != self.valid_token:
            return Resp(422)
        if did in self.reject_ids:
            return Resp(200, text='<div class="invalid-feedback">Charge is invalid</div>')
        return Resp(302, f"{DISPUTES}/{did}")


class CloseDisputeTests(unittest.TestCase):
    def setUp(self):
        self._orig_session = t.get_tista_http_session
        self._orig_log = t.CLOSE_LOG_FILE
        t.CLOSE_LOG_FILE = Path(_TMP) / f"close_log_{self._testMethodName}.jsonl"
        t._CACHED_CSRF_TOKEN = "tok"
        t._DISPUTE_STATUS_CACHE.clear()

    def tearDown(self):
        t.get_tista_http_session = self._orig_session
        t.CLOSE_LOG_FILE = self._orig_log

    def close(self, fake, **kw):
        t.get_tista_http_session = lambda *a, **k: fake
        return t.close_dispute_via_direct_http(dispute_id="123", amount=kw.get("amount", 3), fault_severity="High")

    def test_redirect_and_verified_closed_is_success(self):
        fake = FakeTista([Resp(302, f"{DISPUTES}/123")])
        ok, res = self.close(fake)
        self.assertTrue(ok)
        self.assertTrue(res["verified"])
        self.assertEqual(len(fake.post_calls), 1)

    def test_form_rerender_is_failure_with_reason(self):
        fake = FakeTista([Resp(200, text='<div class="invalid-feedback">Charge is invalid</div>')])
        ok, res = self.close(fake)
        self.assertFalse(ok)
        self.assertIn("Charge is invalid", res)

    def test_redirect_to_sign_in_is_failure(self):
        ok, res = self.close(FakeTista([Resp(302, "https://tista.app/users/sign_in")]))
        self.assertFalse(ok)
        self.assertIn("log in", res)

    def test_expired_token_refreshes_and_retries_once(self):
        fake = FakeTista([Resp(422), Resp(302, f"{DISPUTES}/123")])
        ok, _ = self.close(fake)
        self.assertTrue(ok)
        self.assertEqual(len(fake.post_calls), 2)

    def test_server_error_retries_once_without_optional_fields(self):
        fake = FakeTista([Resp(500), Resp(302, f"{DISPUTES}/123")])
        ok, _ = self.close(fake)
        self.assertTrue(ok)
        self.assertNotIn("order_dispute[fault_severity]", fake.post_calls[1])

    def test_other_errors_are_not_retried(self):
        fake = FakeTista([Resp(404)])
        ok, _ = self.close(fake)
        self.assertFalse(ok)
        self.assertEqual(len(fake.post_calls), 1)

    def test_saved_but_not_closed_is_failure(self):
        ok, res = self.close(FakeTista([Resp(302, f"{DISPUTES}/123")], edit_status="under_review"))
        self.assertFalse(ok)
        self.assertIn("not closed", res)

    def test_skips_closed_revision_and_selects_open_matching_dispute(self):
        search_html = """
        <meta name="csrf-token" content="tok">
        <table><tbody>
          <tr><td>47560</td><td>#459196</td><td>P1</td><td>QC</td><td>Revision</td><td>N/A</td><td></td><td>2026-11-18</td><td></td><td>1</td><td>Not applicable</td><td>Closed</td></tr>
          <tr><td>47485</td><td>#459196</td><td>P1</td><td>QC</td><td>Delay</td><td>Vendor</td><td>2.0</td><td>2026-11-17</td><td>01:00:00</td><td>1</td><td>Low</td><td>Closed</td></tr>
          <tr><td>47492</td><td>#459196</td><td>P1</td><td>QC</td><td>Correction</td><td>Vendor</td><td>0.0</td><td>2026-11-17</td><td></td><td>1</td><td>Medium</td><td>Awaiting res...</td></tr>
        </tbody></table>
        """

        class MultiRowFake(FakeTista):
            def __init__(self):
                super().__init__([Resp(302, f"{DISPUTES}/47492")])
                self.posted_urls = []

            def get(self, url, **kw):
                if "order_disputes?" in url:
                    return Resp(200, text=search_html, url=url)
                return super().get(url, **kw)

            def post(self, url, data=None, **kw):
                self.posted_urls.append(url)
                return super().post(url, data=data, **kw)

        fake = MultiRowFake()
        t._ORDER_TO_DISPUTE_CACHE.clear()
        t.get_tista_http_session = lambda *a, **k: fake
        ok, res = t.close_dispute_via_direct_http(order_id="#459196", amount=2.0, dispute_reason="Correction")
        self.assertTrue(ok)
        self.assertEqual(res["dispute_id"], "47492")
        self.assertEqual(fake.posted_urls, [f"{DISPUTES}/47492"])

    def test_redirect_to_edit_verifies_actual_status(self):
        fake = FakeTista([Resp(302, f"{DISPUTES}/123/edit")], edit_status="under_review")
        ok, res = self.close(fake)
        self.assertFalse(ok)
        self.assertNotIn("session expired", res.lower())

    def test_same_order_multiple_contractors_matches_exact_contractor(self):
        search_html = """
        <meta name="csrf-token" content="tok">
        <table><tbody>
          <tr><td>47592</td><td>#459358</td><td>Cutout Edge</td><td>QC</td><td>Quality</td><td>Vendor</td><td>0.0</td><td>2026-12-02</td><td></td><td>54</td><td>Low</td><td>Awaiting res...</td></tr>
          <tr><td>47590</td><td>#459358</td><td>Edgebo</td><td>QC</td><td>Quality</td><td>Vendor</td><td>0.0</td><td>2026-12-02</td><td></td><td>1</td><td>Low</td><td>Awaiting res...</td></tr>
        </tbody></table>
        """

        class MultiContractorFake(FakeTista):
            def __init__(self):
                super().__init__()
                self.posted = []

            def get(self, url, **kw):
                if "order_disputes?" in url:
                    return Resp(200, text=search_html, url=url)
                return super().get(url, **kw)

            def post(self, url, data=None, **kw):
                self.posted.append((url, data["order_dispute[charge_to_vendor]"]))
                did = url.rstrip("/").split("/")[-1]
                return Resp(302, f"{DISPUTES}/{did}")

        fake = MultiContractorFake()
        t._ORDER_TO_DISPUTE_CACHE.clear()
        t.get_tista_http_session = lambda *a, **k: fake

        ok1, res1 = t.close_dispute_via_direct_http(order_id="#459358", amount=2.0, dispute_reason="Quality", contractor="Edgebo")
        ok2, res2 = t.close_dispute_via_direct_http(order_id="#459358", amount=25.60, dispute_reason="Quality", contractor="Cutout Edge")

        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(res1["dispute_id"], "47590")
        self.assertEqual(res2["dispute_id"], "47592")
        self.assertEqual(fake.posted, [
            (f"{DISPUTES}/47590", "2.00"),
            (f"{DISPUTES}/47592", "25.60"),
        ])

    def test_batch_close_runs_in_parallel_refreshes_token_once_and_logs(self):
        fake = FakeTista(latency=0.3, valid_token="new", reject_ids={"105"})
        t.get_tista_http_session = lambda *a, **k: fake
        t._CACHED_CSRF_TOKEN = "old"  # every first POST gets 422 at the same time
        items = [{"dispute_id": str(100 + i), "order_id": f"#{900000 + i}", "amount": 0.5 if i == 0 else 3.25} for i in range(8)]
        start = time.time()
        res = t.batch_close_disputes_on_tista(items)
        elapsed = time.time() - start

        self.assertEqual(res["closed"], 7)
        self.assertEqual(fake.max_inflight, t.CLOSE_CONCURRENCY)
        self.assertEqual(fake.token_fetches, 1)
        self.assertLess(elapsed, 8 * 3 * 0.3 / 2)
        lines = [json.loads(l) for l in t.CLOSE_LOG_FILE.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 8)
        rejected = next(l for l in lines if l["dispute_id"] == "105")
        self.assertFalse(rejected["success"])
        self.assertIn("invalid", rejected["error"])
        self.assertEqual(next(l for l in lines if l["dispute_id"] == "100")["amount_charged"], 2.0)


class PaginationTests(unittest.TestCase):
    def test_fetches_all_remaining_pages_from_banner(self):
        requested = []

        class Session:
            def get(self, url, **kw):
                requested.append(url)
                n = int(url.rsplit("page=", 1)[1])
                return Resp(200, text=f"page{n}")

        first = "<div>Displaying disputes <b>1&nbsp;-&nbsp;25</b> of <b>97</b> in total</div>"
        rows = t.fetch_remaining_dispute_pages(Session(), f"{DISPUTES}?q[status_eq]=1", first, lambda h: [h])
        self.assertEqual(sorted(rows), ["page2", "page3", "page4"])
        self.assertTrue(all("q[status_eq]=1&page=" in u for u in requested))

    def test_single_page_needs_no_extra_requests(self):
        class Session:
            def get(self, *a, **k):
                raise AssertionError("no request expected")

        self.assertEqual(t.fetch_remaining_dispute_pages(Session(), DISPUTES, "Displaying all 7 disputes", lambda h: []), [])


class OrderFilesTests(unittest.TestCase):
    def test_order_not_on_tista_does_not_start_a_browser(self):
        orig_api, orig_pw = t.fetch_order_files_direct_api, t.sync_playwright
        t.fetch_order_files_direct_api = lambda oid, session=None: []

        def no_browser(*a, **k):
            raise AssertionError("browser must not start for a definite 'not found'")

        t.sync_playwright = no_browser
        try:
            res = t.fetch_order_files_from_tista("123456789")
        finally:
            t.fetch_order_files_direct_api, t.sync_playwright = orig_api, orig_pw
        self.assertEqual(res["files"], [])
        self.assertIn("not found", res["warnings"][0])


class PixelTierTests(unittest.TestCase):
    def test_pixel_to_tier_label_mapping(self):
        self.assertEqual(t.pixel_to_tier_label(4500), "4001-5000")
        self.assertEqual(t.pixel_to_tier_label("4500px"), "4001-5000")
        self.assertEqual(t.pixel_to_tier_label(2500), "2001-3000")
        self.assertEqual(t.pixel_to_tier_label(3500), "3001-4000")
        self.assertEqual(t.pixel_to_tier_label(1500), "1001-2000")
        self.assertEqual(t.pixel_to_tier_label(500), "< 1000")
        self.assertEqual(t.pixel_to_tier_label(5500), "> 5000")
        self.assertEqual(t.pixel_to_tier_label("> 5000"), "> 5000")
        self.assertEqual(t.pixel_to_tier_label("4001-5000"), "4001-5000")

    def test_order_value_pixel_pricing(self):
        files = [
            {"dimension": "4001-5000", "services": [{"service": "Dust, spot and scratch removal", "category": "Category 1.5"}]}
            for _ in range(20)
        ] + [
            {"dimension": "4001-5000", "services": [{"service": "Dust, spot and scratch removal", "category": "Category 2"}]}
            for _ in range(2)
        ]
        ov = t.calculate_order_value_from_files_py(files)
        # 20 * 0.88 + 2 * 1.64 = 17.60 + 3.28 = 20.88
        self.assertEqual(ov, 20.88)


class GoogleSlidesAndLinkTests(unittest.TestCase):
    def test_filename_from_direct_storage_url(self):
        import link_files
        self.assertEqual(
            link_files._filename_from_url_path("https://www.dropbox.com/scl/fi/abc123/product%20shot.tif?rlkey=xyz&dl=0"),
            "product shot.tif",
        )
        self.assertIsNone(
            link_files._filename_from_url_path("https://www.dropbox.com/t/GfcCmirvL7K1yEZc")
        )

    def test_slides_parser_handles_link_mixed_and_all_images(self):
        html_doc = """
        <html><body>
        <section class="slide-content">
          <div class="shape" style="top:10px;left:10px">
            <p>Checked by: Osman Report type: Correction</p>
            <p>Job ID: #460561</p>
            <p>Quantity/Fault: 103 / 2</p>
            <p>Subs: Cutout Edge</p>
            <p>Error Severity :- Low</p>
            <p>Service: Existing shadow</p>
            <p>Instruction: Apply shadow to all images carefully.</p>
          </div>
          <div class="shape" style="top:297px;left:646px">
            <p>Image name:\x0bhttps://www.dropbox.com/t/GfcCmirvL7K1yEZc</p>
          </div>
        </section>
        <section class="slide-content">
          <div class="shape" style="top:10px;left:10px">
            <p>Report type: Quality</p>
            <p>Job ID: #460562</p>
            <p>Quantity/Fault: 10 / 3</p>
            <p>Subs: Edgebo</p>
            <p>Error Severity :- Medium</p>
            <p>Service: Clipping path</p>
          </div>
          <div class="shape" style="top:297px;left:646px">
            <p>Image name:</p>
            <p>manual_1.jpg</p>
            <p><a href="https://www.google.com/url?q=https://www.dropbox.com/sh/xyz/folder">Link</a></p>
          </div>
        </section>
        <section class="slide-content">
          <div class="shape" style="top:10px;left:10px">
            <p>Report type: Correction</p>
            <p>Job ID: #460563</p>
            <p>Quantity/Fault: 5 / 5</p>
            <p>Subs: Pixel Path</p>
            <p>Error Severity :- Low</p>
            <p>Service: Clipping path</p>
          </div>
          <div class="shape" style="top:297px;left:646px">
            <p>Image name: All images</p>
          </div>
        </section>
        </body></html>
        """
        class FakeUrlResp:
            def __init__(self, text):
                self._b = text.encode("utf-8")
            def read(self):
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        import urllib.request
        orig_urlopen = urllib.request.urlopen
        orig_extract = t.extract_files_from_links
        orig_batch_api = t.fetch_orders_files_direct_api_batch
        urllib.request.urlopen = lambda req, **kw: FakeUrlResp(
            html_doc if "export/html" in (req.full_url if hasattr(req, "full_url") else str(req)) else ""
        )
        t.extract_files_from_links = lambda urls: {
            "https://www.dropbox.com/t/GfcCmirvL7K1yEZc": ["a.tif", "b.tif"],
            "https://www.dropbox.com/sh/xyz/folder": ["b_link.tif", "manual_1.jpg", "c_link.tif"],
        }
        t.fetch_orders_files_direct_api_batch = lambda oids: []
        try:
            res = t.parse_google_slides_presentation("https://docs.google.com/presentation/d/TEST123/edit")
        finally:
            urllib.request.urlopen = orig_urlopen
            t.extract_files_from_links = orig_extract
            t.fetch_orders_files_direct_api_batch = orig_batch_api

        jobs = {j["order_id"]: j for j in res["jobs"]}
        self.assertEqual(jobs["460561"]["filenames"], ["a.tif", "b.tif"])
        self.assertEqual(jobs["460561"]["comment_link"], "https://www.dropbox.com/t/GfcCmirvL7K1yEZc")
        self.assertFalse(jobs["460561"]["is_all_images"])

        self.assertEqual(jobs["460562"]["filenames"], ["manual_1.jpg", "b_link.tif", "c_link.tif"])
        self.assertEqual(jobs["460562"]["comment_link"], "https://www.dropbox.com/sh/xyz/folder")
        self.assertFalse(jobs["460562"]["is_all_images"])

        self.assertTrue(jobs["460563"]["is_all_images"])
        self.assertEqual(jobs["460563"]["filenames"], [])


if __name__ == "__main__":
    unittest.main()
