"""Offline real-browser regression for viewport stability, using the dashboard JS.

Run with installed Playwright and CAPTURE_TEST_CHROMIUM pointing to Chromium.
No service, live provider, network, or private collection is used.
"""
import os
from pathlib import Path
import re
import tempfile

from playwright.sync_api import sync_playwright
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.admission_classifier import status

STATIC=Path(__file__).resolve().parents[1]/"src/docsrc/server/static"
with tempfile.TemporaryDirectory() as root:
    state=Path(root)/"state"
    initialize(state,Path(root)/"notes")
    with open_installation(state) as (installation,db):
        lib=Library(installation,db)
        scheduler=Scheduler(lib)
        item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
            "accounts":[{"author_url":f"https://x.com/Fixture{i}"} for i in range(12)]}))
        fixture={"items":[item],"kinds":scheduler.catalogue(),"classifier":status(lib,LOCAL_OWNER,"reference")}

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM","/usr/bin/chromium"),
                              headless=True,args=["--no-sandbox","--no-zygote","--single-process","--disable-gpu"])
    page=browser.new_page(viewport={"width":1280,"height":820})
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.clock.install()
    page.route("**/*",lambda route:route.abort())
    html=re.sub(r'<script[^>]*src="/capture.js"[^>]*></script>',"", (STATIC/"capture.html").read_text())
    page.set_content(html)
    page.add_style_tag(content=(STATIC/"capture.css").read_text())
    # Suppress periodic service requests; use exact scheduler-generated
    # snapshots and real render/close/undo paths.
    page.evaluate("window.setInterval=()=>0")
    js=(STATIC/"capture.js").read_text().removesuffix("void startDashboard();\n")
    page.add_script_tag(content=js)
    page.evaluate("""fixture=>{
      selectedCollection='reference';browserSession={installation:'fixture'};
      field('login-brand').hidden=true;field('dashboard').hidden=false;
      activePage='connectors-page';
      for(const p of document.querySelectorAll('.dashboard-page'))p.hidden=p.id!==activePage;
      connectorKinds=fixture.kinds;connectorClassifier=fixture.classifier;
      renderConnectorClassifier(connectorClassifier);renderConnectors(fixture.items,true);
    }""",fixture)
    target=page.locator('[data-author="https://x.com/Fixture7"]')
    target.wait_for()
    target.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top-112)")
    initial=target.evaluate("el=>el.getBoundingClientRect().top")
    assert initial>=100
    def unchanged():
        assert abs(target.evaluate("el=>el.getBoundingClientRect().top")-initial)<=2
    # Dismissal, expiry, and dismiss via Undo must not move the viewport.
    page.evaluate("field('status').textContent='Notification'")
    page.locator("#dismiss-status").click()
    unchanged()
    page.evaluate("offerUndo('Fixture undo',()=>{})")
    page.locator("#undo-actions button").click()
    unchanged()
    page.evaluate("offerUndo('Fixture expiry',()=>{})")
    page.clock.fast_forward(31000)
    unchanged()
    # Earlier author grows during a live refresh; the visible author must
    # stay at the same viewport location, not the old absolute scrollY.
    page.evaluate("""()=>{
      connectorItems[0].authors[1].monitoring_reason='Fixture text '.repeat(300);
      renderConnectors(connectorItems,true);
    }""")
    unchanged()
    # Remove an earlier row optimistically; keep it hidden until the
    # authoritative refresh has already removed it.
    page.evaluate("""()=>{
      const key=document.querySelector('[data-author="https://x.com/Fixture2"]').dataset.undoKey;
      deferDestructive('Removing fixture',[key],async()=>{},async()=>{
        connectorItems[0].authors=connectorItems[0].authors.filter(a=>!a.author_url.endsWith('/Fixture2'));
        connectorItems[0].definition.settings.accounts=connectorItems[0].definition.settings.accounts.filter(a=>!a.author_url.endsWith('/Fixture2'));
        renderConnectors(connectorItems,true);
      });
    }""")
    unchanged()
    page.clock.fast_forward(31000)
    page.wait_for_function("!document.querySelector('[data-author=\"https://x.com/Fixture2\"]')")
    unchanged()
    # Closing a long author editor while inside it returns to that
    # author's edit control, not an unrelated author or the page top.
    target.get_by_role("button",name="Edit",exact=True).evaluate("el=>el.click()")
    editor=target.locator(".connector-inline-editor")
    editor.wait_for()
    editor.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top+150)")
    editor.get_by_role("button",name="Cancel",exact=True).evaluate("el=>el.click()")
    editor.wait_for(state="detached")
    button=target.get_by_role("button",name="Edit",exact=True)
    rect=button.bounding_box()
    assert rect and 65<=rect["y"]<150,rect
    assert not errors,errors
    browser.close()
print("Browser viewport regression passed.")
