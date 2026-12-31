"""Disposable owner dashboard with the public web transport replaced by a fixture."""
import json
import re
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright, expect

from docsrc.acquisition.tweet import tweet
from docsrc.acquisition.firefox_tweet import SuppliedTweet
from docsrc.core.commands import LOCAL_OWNER, IntakeRequest
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy

LAUNCH = """
from docsrc.acquisition import web
from docsrc.cli import main
def retrieve(url, **kwargs):
    assert url in ("https://news.example.org/essay","https://news.example.org/review")
    title="Local essay" if url.endswith("/essay") else "Local review"
    return url,"text/html",f"<title>{title}</title><article>Independent research article</article>".encode()
web.retrieve=retrieve
raise SystemExit(main())
"""

with tempfile.TemporaryDirectory() as root:
    state=Path(root)/"state"
    initialize(state,Path(root)/"library")
    with open_installation(state) as (installation,db):
        library=Library(installation,db)
        for sid,slug,admission in (("41","essay",AdmissionPolicy.AUTO_SAVE),("42","review",AdmissionPolicy.STAGE)):
            url="https://x.com/writer/status/"+sid
            post=SuppliedTweet(status_id=sid,handle="writer",privacy="protected",attachments=[],
                published_at="2026-01-01T00:00:00Z",text="See https://news.example.org/"+slug+(" research"*240 if sid=="41" else ""))
            receipt=acquire(library,LOCAL_OWNER,IntakeRequest("post-"+sid,"reference",admission,
                tweet(url,supplied=post,include_thread=False)))
            if sid=="41":
                doc=receipt.document_id
                original=library.read_markdown(LOCAL_OWNER,doc)
            else:
                candidate=receipt.candidate_id
    process=subprocess.Popen([sys.executable,"-c",LAUNCH,"--installation",str(state),"serve","--port","0","--auth","trusted"])
    try:
        for _ in range(250):
            if (state/"service.json").exists(): break
            time.sleep(.1)
        origin=json.loads((state/"service.json").read_text())["http_origin"]
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM"))
            page=browser.new_page(viewport={"width":1440,"height":900})
            page.set_default_timeout(12000)
            page.on("pageerror",lambda err:print("JS",err))
            page.goto(origin+"/#collection=reference&page=library-page&library=sources")
            card=page.locator('#library-results .library-card[data-source-id="'+doc+'"]')
            card.get_by_role("button",name="Download article").click()
            expect(card.get_by_role("button",name="Open article")).to_be_visible()
            expect(card.locator(".library-source-body a[href*=essay]")).to_be_visible()
            page.locator("#library-page .reader-heading select").select_option("feed")
            expect(card.locator(".source-reading-clipped a[href*=essay]")).to_be_visible()
            card.locator(".library-source-body").get_by_role("button",name="Expand",exact=True).click()
            card.locator(".library-source-body a[href*=essay]").click()
            article=page.locator("#library-results .current-item")
            expect(article).to_contain_text("Independent research article")
            article.locator(".article-references button").click()
            expect(card).to_have_class(re.compile("current-item"))
            page.evaluate("id=>openCapturedCandidate(id,'inbox')",candidate)
            stage=page.locator('#results .stage-card[data-candidate="'+candidate+'"]')
            stage.get_by_role("button",name="Download article").click()
            stage.get_by_role("button",name="Open staged article").click()
            expect(page.locator("#results .current-item")).to_contain_text("Independent research article")
            expect(page.locator("#results .current-item")).to_contain_text("Referenced by")
            browser.close()
    finally:
        process.terminate()
        process.wait(timeout=30)
    with open_installation(state) as (installation,db):
        assert Library(installation,db).read_markdown(LOCAL_OWNER,doc)==original
        assert db.execute("SELECT count(*) FROM document_references").fetchone()[0]==2
        assert db.execute("SELECT count(*) FROM documents").fetchone()[0]==2
    print("Linked article Library and staging browser checks passed")
