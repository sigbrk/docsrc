"""Shared source inspector across all watch-list providers, with polling disabled."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright, expect

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library


sources = {
    "youtube": {"channels": [{"channel_id": "UC"+"a"*22}]},
    "reddit": {"accounts": [{"author_url": "https://www.reddit.com/user/FixtureUser"}]},
    "rss": {"feeds": [{"endpoint": "https://fixture.example.org/feed"}]},
    "substack": {"feeds": [{"endpoint": "https://fixture.substack.com/feed"}]},
    "twitter": {"accounts": [{"author_url": "https://x.com/Fixture"}]},
}


def check(page, origin, kind):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(4000)
    page.goto(origin+"/#collection=reference&page=connectors-page&connector="+kind)
    group = page.locator(f'.connector-group[data-connector-kind="{kind}"]')
    group.locator(".monitor-table .source-open").first.click()
    panel = group.locator("dialog.source-inspector")
    expect(panel).to_be_visible()
    assert not errors, errors
    expect(panel.locator(".sheet-head h3 a.watch-site")).to_be_visible()
    expect(panel.locator(".sheet-head")).to_contain_text("Accepted / discovered")
    expect(panel.locator(".sheet-pair .sheet-block")).to_have_count(2)
    expect(panel.locator(".sheet-controls").get_by_text("Poll now", exact=True)).to_be_visible()
    expect(panel.locator(".author-log")).to_be_visible()
    expect(panel.locator(".source-history")).to_have_count(1)
    expect(panel.locator(".activity-listing")).to_contain_text("Live monitoring")
    expect(panel.locator(".x-timeline")).to_have_count(int(kind=="twitter"))
    if kind!="twitter":
        assert "TwexAPI" not in panel.inner_text()
    if kind=="youtube":
        expect(panel.get_by_text("Prioritize", exact=True)).to_be_visible()
        page.evaluate("""() => {
          const source=connectorItems.find(i=>i.definition.kind==="youtube").authors[0];
          Object.assign(source,{pending_captions:1,gap_detected:true,
            intake_progress:{discovered:6,settled:5,pending:0,waiting_captions:1},
            intake_totals:{saved:5}, acceptance:{...source.acceptance,accepted:5,discovered:6,saved_only:5},
            caption_queue:[{title:"Fixture replay",url:"https://www.youtube.com/watch?v=abcdefghijk",
              eligible_at:new Date().toISOString(),reason:"replay",attempts:1}]});
          renderConnectors(connectorItems,true);
        }""")
        expect(panel.locator(".sheet-head")).to_contain_text("5 / 6 (83%)")
        expect(panel.locator(".sheet-head")).to_contain_text("Possible missed uploads")
        expect(panel.locator(".connector-caption-queue")).to_contain_text("Waiting for completed replay")
    fold = panel.locator(".sheet-fold").filter(has_text="Collection outcomes").first
    fold.locator("summary").first.click()
    page.evaluate("renderConnectors(connectorItems,true)")
    expect(fold.locator(".connector-collection-metrics")).to_be_visible()
    page.set_viewport_size({"width":390,"height":680})
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth"), kind
    panel.locator(".sheet-menu summary").click()
    expect(panel.locator(".sheet-menu .danger")).to_be_visible()
    page.keyboard.press("Escape")
    expect(panel).to_be_visible()
    page.keyboard.press("Escape")
    expect(panel).to_have_count(0)
    group.locator(".monitor-table .source-open").first.click()
    expect(panel.locator(".source-history")).to_have_count(1)
    panel.locator(".author-edit-trigger").click()
    expect(panel.locator(".connector-inline-editor")).to_be_visible()
    assert not errors, errors


with tempfile.TemporaryDirectory() as tmp:
    state = Path(tmp)/"state"
    initialize(state,Path(tmp)/"notes")
    with open_installation(state) as (inst,db):
        scheduler = Scheduler(Library(inst,db))
        for kind, settings in sources.items():
            scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind=kind,settings=settings))
    launcher = """
import sys
from pathlib import Path
from unittest.mock import patch
from docsrc.server.runtime import serve
with patch("docsrc.server.source_profiles._lookup",return_value={}):
    serve(Path(sys.argv[1]),0,authentication="trusted",auto_download_models=False)
"""
    service = subprocess.Popen([sys.executable,"-c",launcher,str(state)])
    try:
        for _ in range(150):
            if (state/"service.json").exists():
                break
            time.sleep(.1)
        origin = json.loads((state/"service.json").read_text())["http_origin"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM"))
            for kind in sources:
                print(kind,flush=True)
                page = browser.new_page()
                page.route("**/*",lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
                check(page,origin,kind)
                page.close()
            browser.close()
    finally:
        service.terminate()
        service.wait(timeout=20)
