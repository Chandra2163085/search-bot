from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from playwright.sync_api import Error, sync_playwright

from search_bot.application_store import Applications
from search_bot.browser import BrowserPool
from search_bot.checkpoints import checkpointer
from search_bot.workflow import ApplicationGraph, Reply

PAGE = b"""<!doctype html><title>Application</title>
<form method="post">
<label>Full name <input name="name" required></label>
<label>Notice period (days) <input name="notice" type="number" required></label>
<label>Resume <input name="resume" type="file" required></label>
<button type="submit">Submit application</button>
</form>"""


@pytest.fixture
def portal():
    submissions = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond(PAGE)

        def do_POST(self):
            submissions.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.respond(b"<h1>Thank you for applying</h1>")

        def respond(self, content):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/apply", submissions
        finally:
            server.shutdown()
            thread.join()


def test_real_browser_rehydrates_before_approved_submit(db, make_listing, portal):
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Install Chromium with playwright install chromium.")
            raise
        browser.close()
    url, submissions = portal
    listing = make_listing(url)
    with BrowserPool(db.settings) as browser, checkpointer(db) as saver:
        graph = ApplicationGraph(Applications(db), browser, saver, 10)
        state = graph.start(listing)
        pause = state["pending"][0]
        assert pause["kind"] == "missing_fields"
        state = graph.continue_run(state["thread_id"], pause["id"],
                                   Reply(action="answer", answers={"notice_period_days": 45}))
        assert state["pending"][0]["kind"] == "submission_review"
        assert submissions == []
    with BrowserPool(db.settings) as browser, checkpointer(db) as saver:
        graph = ApplicationGraph(Applications(db), browser, saver, 10)
        state = graph.continue_run(state["thread_id"], state["pending"][0]["id"], Reply(action="approve"))
        assert state["result"] == "submitted"
        assert len(submissions) == 1
        assert b"name=Test+Person" in submissions[0]
        assert b"notice=45" in submissions[0]

