"""Installed dashboard and service with an offline, deterministic inference adapter."""
import os

from playwright.sync_api import expect, sync_playwright

from docsrc.core import admission_classifier
from docsrc.core.admission_policy import ClassifierSettings
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.staging import Staging
from test_service import ServiceTest
from test_staging import command, packet


def check_prompt_layout(editor):
    box=editor.get_by_label("What should match?")
    expect(box).to_be_visible()
    assert box.evaluate("""field=>{
        const label=document.createRange();
        label.selectNodeContents(field.labels[0].firstChild);
        const text=label.getBoundingClientRect(),input=field.getBoundingClientRect();
        const card=field.closest('dialog'),style=getComputedStyle(card);
        const width=card.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);
        return input.top>=text.bottom && Math.abs(input.left-text.left)<2 &&
            Math.abs(input.width-width)<2 && card.scrollWidth<=card.clientWidth+1;
    }"""),"Prompt input should fill the card below its label"


def check():
    service=ServiceTest()
    service.setUp()
    try:
        with open_installation(service.state) as (i,db):
            lib=Library(i,db)
            admission_classifier.configure(lib,LOCAL_OWNER,"reference",0,
                ClassifierSettings(enabled=True,allow_hosted=True,batch_size=16))
            for n in range(53):
                category="History" if n%2 else "Architecture"
                value=packet(str(n),f"{category} research entry {n}",title=f"Entry {n}")
                lib.save(LOCAL_OWNER,command(f"library{n}",value,AdmissionPolicy.AUTO_SAVE))
                if n<4:Staging(lib).stage(LOCAL_OWNER,command(f"stage{n}",packet(f"staged{n}",f"{category} research entry {n}")))
        service.start(launcher="""
import sys
from pathlib import Path
from docsrc.core import admission_classifier as classifier
from docsrc.server.runtime import serve
def fake(model,system,wire,**kwargs):
    assert wire["criterion"]=="Find posts on architecture."
    return classifier.Inference({"results":[{"slot":i["slot"],"label":"match" if
        "Architecture" in i["source"]["text"] else "other"} for i in wire["items"]]},80,12,None)
classifier.infer=fake
serve(Path(sys.argv[1]),0,authentication="trusted")
""")
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM"),args=["--no-sandbox"])
            page=browser.new_page(viewport={"width":1190,"height":780})
            errors=[]
            page.on("pageerror",lambda error:errors.append(str(error)))
            page.set_default_timeout(8000)
            page.goto(service.origin+"/#collection=reference&page=library-page&library=sources")
            page.locator("#library-prompt-filter").click()
            editor=page.get_by_role("dialog",name="Filter with AI")
            check_prompt_layout(editor)
            editor.get_by_label("What should match?").fill("Find posts on architecture.")
            editor.get_by_label("Prompt name").fill("Architecture")
            editor.get_by_role("button",name="Save prompt",exact=True).click()
            expect(editor.get_by_role("button",name="Update prompt")).to_be_visible()
            editor.get_by_role("button",name="Run filter on 53 items").click()
            results=page.get_by_role("dialog",name="AI filter results")
            expect(results.locator(".stage-card")).to_have_count(25,timeout=15000)
            expect(results).to_contain_text("Architecture research entry")
            results.locator(".reader-checkbox").first.check()
            results.get_by_role("button",name="Next",exact=True).click()
            expect(results.locator(".stage-card")).to_have_count(2)
            results.locator(".reader-checkbox").first.check()
            expect(results.get_by_role("button",name="Use 2 checked items")).to_be_enabled()
            results.get_by_role("button",name="Previous",exact=True).click()
            expect(results.locator(".stage-card")).to_have_count(25)
            expect(results.locator(".reader-checkbox").first).to_be_checked()
            results.get_by_label("Result group").select_option("other")
            expect(results).to_contain_text("History research entry")
            results.get_by_label("Result group").select_option("match")
            results.get_by_role("button",name="Select 27 matches").click()
            expect(page.locator("#library-selected-count")).to_contain_text("27 selected")
            page.locator('#dashboard-nav [data-panel="staging-page"]').click()
            page.locator("#stage-select-all").click()
            expect(page.locator("#bulk")).to_contain_text("4 selected")
            page.locator("#stage-prompt-filter").click()
            editor.get_by_label("Saved prompts").select_option(label="Architecture")
            expect(editor.get_by_label("What should match?")).to_have_value("Find posts on architecture.")
            editor.get_by_role("button",name="Run filter on 4 items").click()
            expect(results.locator(".stage-card")).to_have_count(2)
            results.get_by_label("Result group").select_option("other")
            expect(results).to_contain_text("History research entry")
            results.get_by_role("button",name="Select 2 nonmatches").click()
            expect(page.locator("#bulk")).to_contain_text("2 selected")
            page.reload()
            page.set_viewport_size({"width":390,"height":780})
            page.locator("#stage-prompt-filter").click()
            check_prompt_layout(editor)
            editor.get_by_role("button",name="View results").click()
            expect(results.locator(".stage-card")).to_have_count(2)
            assert results.evaluate("d=>d.scrollWidth<=d.clientWidth+1")
            results.locator(".reader-checkbox").first.check()
            results.get_by_role("button",name="Use 1 checked item").click()
            expect(page.locator("#bulk")).to_contain_text("1 selected")
            page.locator("#stage-prompt-filter").click()
            editor.get_by_label("Saved prompts").select_option(label="Architecture")
            editor.get_by_label("Prompt name").fill("Buildings")
            editor.get_by_role("button",name="Update prompt").click()
            expect(editor.get_by_label("Saved prompts").locator("option:checked")).to_have_text("Buildings")
            editor.get_by_role("button",name="Delete prompt").click()
            page.get_by_role("dialog",name="Delete prompt").get_by_role("button",name="Delete prompt").click()
            expect(editor.get_by_label("Saved prompts").locator("option")).to_have_count(1)
            editor.get_by_label("What should match?").fill("Find posts on architecture.")
            editor.get_by_role("button",name="Run filter on 1 item",exact=True).click()
            expect(results.locator(".stage-card")).to_have_count(1)
            expect(results).to_contain_text("Architecture research entry")
            assert not errors,errors
            browser.close()
        print("Prompt filter browser checks passed")
    finally:
        service.doCleanups()


if __name__=="__main__":
    check()
