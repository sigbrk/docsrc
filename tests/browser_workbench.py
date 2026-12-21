"""End-to-end workbench checks against an isolated installation, without providers."""
import json
import os
from pathlib import Path
import re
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
from docsrc.core.models import AdmissionPolicy
from docsrc.core.staging import Staging
from test_staging import command, packet


def check(page):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(6000)
    find = page.locator
    nav = lambda page_id: find(f'#dashboard-nav [data-panel="{page_id}-page"]').click()
    press = page.keyboard.press
    expect(find("html")).to_have_attribute("data-terminal-palette", "hackerman")
    find("#activity").click()
    expect(find("#desk-content")).to_contain_text("Pending deliveries 0")
    press("Escape")
    press("?")
    expect(find("#desk-content")).to_contain_text("Undo latest available action")
    press("Escape")
    nav("staging")
    row = find("#staging-page .desk-row")
    heading = find("#results .current-item h3").first
    expect(row).to_have_count(25)
    expect(heading).to_have_text("Entry 34")
    press("j")
    expect(heading).to_have_text("Entry 33")
    press("k")
    expect(heading).to_have_text("Entry 34")
    press("x")
    expect(find("#bulk")).to_be_visible()
    press("x")
    expect(find("#bulk")).to_be_hidden()
    press("Enter")
    expect(find("#staging-page")).to_have_attribute("data-reading", "focus")
    press("Escape")
    press("/")
    expect(find("#stage-keyword")).to_be_focused()
    page.keyboard.type("jsfu")
    expect(heading).to_have_text("Entry 34")
    press("Escape")
    find("#results .current-item footer").get_by_text("Set aside", exact=True).click()
    expect(heading).to_have_text("Entry 33")
    press("u")
    expect(find("#undo-actions .undo-action")).to_have_count(0)
    expect(row.first).to_contain_text("Entry 34")
    row.first.locator("button").click()
    press("s")
    expect(heading).to_have_text("Entry 33")
    expect(find("#status")).to_contain_text("Saved")
    find("#staging-page .desk-list").evaluate("list=>list.scrollTop=list.scrollHeight")
    expect(row).to_have_count(29)
    row.last.locator("button").click()
    expect(heading).to_have_text("Entry 05")
    nav("library")
    expect(find("#library-page .desk-row")).to_have_count(6)
    nav("staging")
    expect(heading).to_have_text("Entry 05")
    nav("library")
    search = find("#library-keyword")
    search.fill('author:"Fixture Author" indexed:false')
    search.press("Enter")
    expect(find("#library-match-count")).to_contain_text("6 matching")
    expect(find("#library-facets")).to_contain_text("Fixture Author")
    expect(page).to_have_url(re.compile("library-indexed=false"))
    find("#library-filter-toggle").click()
    find("#library-sort").select_option("title")
    expect(find("#library-page .desk-row").first).to_contain_text("Entry 00")
    find("#library-page .reader-heading select").select_option("list")
    find("#library-page .desk-row").first.locator("button").click()
    expect(find("#library-page")).to_have_attribute("data-reading","focus")
    press("b")
    expect(find(".current-item .library-bookmark")).to_have_attribute("aria-pressed","true")
    press("Escape")
    find('#library-page [title="Pin applied view"]').click()
    find("#desk-content input").fill("To index")
    find("#desk-content button.primary").click()
    nav("overview")
    press("Control+k")
    find("#command-input").fill("To index")
    press("Enter")
    expect(find("#library-page")).to_be_visible()
    expect(find("#library-page .reader-heading select")).to_have_value("list")
    expect(find("#library-indexed")).to_have_value("false")
    expect(find("#library-sort")).to_have_value("title")
    find("#rail").click()
    assert find(".sidebar").bounding_box()["width"] <= 62
    find("#rail").click()
    nav("connectors")
    page.get_by_role("tab",name="X / Twitter").click()
    group = find(".connector-group:visible")
    expect(group.locator(".monitor-table tbody tr")).to_have_count(3)
    group.locator(".monitor-table th").get_by_text("Source",exact=True).click()
    group.locator(".monitor-table th").get_by_text("Status",exact=True).click(modifiers=["Shift"])
    expect(group.locator(".monitor-table thead")).to_contain_text("↑2")
    group.locator("tbody input").first.check()
    group.get_by_text("Pause selected",exact=True).click()
    expect(find("#status")).to_contain_text("saved")
    assert page.evaluate("connectorItems[0].authors.filter(a=>!a.enabled).length") == 1
    finder = find("#connector-source-finder")
    finder.fill("connector:x status:paused")
    expect(find("#connector-source-options [role=option]")).to_have_count(3)
    finder.press("Enter")
    expect(group.locator(".author-filter-bar button[aria-pressed=true]")).to_contain_text("Paused")
    group.locator('[data-provider-view="telemetry"]').click()
    expect(group.locator(".connector-live-polls")).to_be_visible()
    expect(group.locator(".connector-poll-status")).to_be_visible()
    expect(group.locator(".connector-collection-metrics").first).to_be_visible()
    expect(page).to_have_url(re.compile("section=telemetry"))
    page.reload()
    expect(group.locator(".connector-poll-status")).to_be_visible()
    group.locator('[data-provider-view="sources"]').click()
    group.locator(".monitor-table tbody button").first.click()
    expect(group.locator(".watched-author:visible")).to_have_count(1)
    page.go_back()
    expect(group.locator(".monitor-table")).to_be_visible()
    nav("staging")
    page.set_viewport_size({"width":390,"height":844})
    expect(find("#staging-page")).to_have_attribute("data-reading","list")
    row.first.locator("button").click()
    expect(find("#staging-page")).to_have_attribute("data-reading","focus")
    expect(find("#results .current-item footer").get_by_text("Save",exact=True)).to_be_in_viewport()
    expect(find("#dashboard-shortcuts")).to_be_hidden()
    find("#staging-page .desk-bar").get_by_text("← Back").click()
    expect(row.first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    assert not errors, errors


with tempfile.TemporaryDirectory() as tmp:
    state = Path(tmp)/"state"
    initialize(state,Path(tmp)/"notes")
    with open_installation(state) as (inst,db):
        library = Library(inst,db)
        stage = Staging(library)
        for i in range(35):
            doc = packet(f"item{i}", "Paragraph.\n\n"*100, title=f"Entry {i:02d}")
            if i < 5:
                library.save(LOCAL_OWNER,command(f"save{i}",doc,AdmissionPolicy.AUTO_SAVE))
            else:
                stage.stage(LOCAL_OWNER,command(f"stage{i}",doc))
        Scheduler(library).configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
            "accounts":[{"author_url":f"https://x.com/Fixture{i}"} for i in range(3)]}))
    service = subprocess.Popen([os.environ.get("DOCSRC_PYTHON",sys.executable),"-m","docsrc",
        "--installation",str(state),"serve","--port","0","--auth","trusted"],stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            if (state/"service.json").exists():
                break
            time.sleep(.1)
        origin = json.loads((state/"service.json").read_text())["http_origin"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM"))
            page = browser.new_page(viewport={"width":1280,"height":850})
            page.route("**/*",lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.goto(origin)
            check(page)
            browser.close()
            print("Workbench browser checks passed")
    finally:
        service.terminate()
        service.wait(timeout=20)
