"""Settings → Storage against a private service with disposable Git remotes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from test_catalog_exports import packet
from test_git_backup import git, transport


def check(page, root):
    errors = []
    page.on("pageerror",lambda exc: errors.append(str(exc)))
    page.set_default_timeout(7500)
    page.locator('#dashboard-nav [data-panel="settings-page"]').click()
    page.get_by_role("button",name="Storage",exact=True).click()
    card = page.locator("#git-library")
    scope = card.locator("#git-scope")
    value = card.locator("#git-value")
    remote = card.locator("#git-remote")
    targets = card.locator("#git-targets")
    status = card.locator("#git-status")
    slider = card.get_by_role("slider",name="Check every")
    expect(slider).to_have_attribute("aria-valuetext","5 min")
    slider.press("Home")
    expect(slider).to_have_attribute("aria-valuetext","1 min")
    scope.select_option("author")
    value.fill("Ali")
    expect(card.locator("#git-suggestions")).to_contain_text("Alice")
    value.press("ArrowDown")
    value.press("Enter")
    expect(value).to_have_value("Alice")
    remote.fill("https://example.invalid/repo")
    card.locator("#git-save").click()
    expect(status).to_contain_text("git@host")
    remote.fill("git@backup:author.git")
    card.locator("#git-save").click()
    expect(targets).to_contain_text("every 1 min")
    for _ in range(40):
        if "Pushed" in targets.inner_text():
            break
        page.wait_for_timeout(150)
        card.locator("#git-refresh").click()
    expect(targets).to_contain_text("Pushed")
    assert b"Private sibling" not in git(root/"author.git","show","main:all.md")
    page.set_viewport_size({"width":390,"height":844})
    assert card.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    targets.get_by_role("button",name="Stop sharing").click()
    expect(status).to_contain_text("Sharing stopped")
    expect(targets).to_be_empty()
    scope.select_option("query")
    value.fill("tag:rese")
    expect(card.locator("#git-suggestions")).to_contain_text("research")
    value.press("ArrowDown")
    value.press("Enter")
    expect(value).to_have_value("tag:research")
    remote.fill("git@backup:vault.git")
    card.locator("#git-save").click()
    expect(targets).to_contain_text("tag:research")
    assert not errors, errors


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    transport(root)
    state = root/"state"
    initialize(state,root/"notes")
    with open_installation(state) as (installation,db):
        library = Library(installation,db)
        for item in (packet("first","Article","Public note",authors=("Alice",),tags=("research",)),
                     packet("second","Private","Private sibling",authors=("Bob",))):
            library.save(LOCAL_OWNER,IntakeRequest(item.identity.external_id,"reference",AdmissionPolicy.AUTO_SAVE,item))
    service = subprocess.Popen([os.environ.get("DOCSRC_PYTHON",sys.executable),"-m","docsrc",
        "--installation",str(state),"serve","--port","0"],cwd=root,
        env=dict(os.environ,PATH=str(root)+os.pathsep+os.environ["PATH"]))
    try:
        for _ in range(150):
            if (state/"service.json").exists():
                break
            time.sleep(.1)
        origin = json.loads((state/"service.json").read_text())["http_origin"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM"))
            page = browser.new_page(viewport={"width":1280,"height":850})
            page.goto(origin)
            check(page,root)
            browser.close()
            print("Git Library browser checks passed")
    finally:
        service.terminate()
        service.wait(timeout=20)
