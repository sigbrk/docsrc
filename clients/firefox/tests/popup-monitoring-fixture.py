"""Compiled popup in Chromium with mocked extension messaging (no live sources)."""
from pathlib import Path
import os
import base64
import re
from functools import lru_cache
from playwright.sync_api import sync_playwright, expect

root=Path(__file__).resolve().parents[1]/"dist"
state={"connected":True,"activeProfile":"fixture","viewBinding":"binding",
       "options":{"destination":"reference","authentication":"trusted","base":"http://127.0.0.1:8765"},
       "capabilities":{"authorMonitoring":True,"destinations":[{"id":"reference","label":"Reference","handling":["retain"]}]}}
view={"schema":"AuthorMonitoring/v1","kind":"twitter","collection":"reference","generation":"0"*32,"revision":3,
      "queued":False,"monitored":True,"connector_enabled":True,"classifier_enabled":False,
      "account":{"author_url":"https://x.com/Example","enabled":True,"priority":False,"monitoring_reason":"Original reason","reply_criteria":"selective",
                 "discovery_context":{"note":"Initial endorsement","url":"","post":None,"excerpt":"Useful observation","include_excerpt":True},
                 "policy":{"admission":None,"archive":"all","delivery_enabled":None,"classifier":{"relevance_boundaries":"Ignore jokes"}},
                 "poll_tier":None,"research_priority":"high",
                 "media":None,"include_thread":True,"include_replies":True,"initial_mode":"backfill","backfill_days":1,
                 "poll_interval_seconds":None,"image_max_bytes":8388608,"video_max_bytes":26214400},
      "parent_policy":{"admission":"automatic","archive":"relevant_and_durable","delivery_enabled":True},
      "default_media":"images","min_interval_seconds":900,"max_interval_seconds":5400,"priority_count":0,
      "priority_author_limit":5,"initial_mode":"from_now","backfill_days":None}
messages=[]
drafts={}
def draft_storage(method,value):
    if method=="get":
        return {value:drafts[value]} if value in drafts else {}
    if method=="set":
        drafts.update(value)
    if method=="remove":
        drafts.pop(value,None)

def send(message):
    messages.append(message)
    kind=message["type"]
    if kind=="target":
        value={"mode":"auto","url":"https://x.com/Example","tabId":7,"title":"(1) Example Writer (@Example) / X"}
    elif kind=="inspectAuthor":
        if view.get("fixture_error"):
            return {"ok":False,"error":"Docsrc is unavailable."}
        value=view
    elif kind=="saveAuthor":
        if not view["monitored"]:
            assert message["revision"] is None and message["generation"] is None
            assert message["account"]["poll_tier"]=="low" and message["account"]["priority"] is False
            assert message["account"]["source_identity"]=={"id":"1"*32,"revision":3}
            assert message["account"]["monitoring_reason"]=="Updated shared reason"
            assert message["account"]["research_priority"]=="experimental"
            assert message["account"]["initial_mode"]=="backfill"
            assert message["account"]["backfill_days"]==365
            return {"ok":True,"value":{**view,"monitored":True,"generation":"0"*32,"revision":1,"account":message["account"]}}
        assert message["revision"]==view["revision"] and message["viewBinding"]=="binding"
        assert message["account"]["monitoring_reason"]=="New reason"
        assert message["account"]["initial_mode"]=="backfill"
        assert message["account"]["backfill_days"]==1
        assert message["account"]["research_priority"]=="experimental"
        assert message["account"]["poll_tier"]=="standard"
        assert message["account"]["reply_criteria"]=="normal"
        assert message["account"]["include_thread"] is False
        assert message["account"]["discovery_context"]=={**view["account"]["discovery_context"],"note":"Draft discovery note"}
        assert message["account"]["policy"]["classifier"]["relevance_boundaries"]=="Ignore jokes"
        assert message["account"]["policy"]["classifier"]["negative_examples"][0]["excerpt"]=="Joke"
        assert message["account"]["policy"]["classifier"]["negative_examples"][0]["explanation"]=="Keep unfinished examples"
        value={**view,"queued":True,"revision":view["revision"]+1,"account":message["account"]}
    else:
        value=state
    return {"ok":True,"value":value}

@lru_cache(None)
def module_url(filename):
    source=(root/"js"/filename).read_text()
    source=re.sub(r"from ['\"]\./([^'\"]+)['\"]",lambda m:"from '"+module_url(m[1])+"'",source)
    return "data:text/javascript;base64,"+base64.b64encode(source.encode()).decode()

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM","/usr/bin/chromium"),headless=True,args=["--no-sandbox"])
    def open_popup(width=440):
        page=browser.new_page(viewport={"width":width,"height":600},color_scheme="dark")
        page.expose_function("fixtureMessage",send)
        page.expose_function("draftStorage",draft_storage)
        html=re.sub(r'<script[^>]*src="js/popup.js"[^>]*></script>',"", (root/"popup.html").read_text())
        page.route("**/*",lambda route:route.abort())
        page.set_content(html)
        page.add_style_tag(content=(root/"ui.css").read_text()+"\n"+(root/"style.css").read_text())
        page.evaluate("""() => {
            globalThis.browser={runtime:{sendMessage:message=>fixtureMessage(message)},
                storage:{session:Object.fromEntries(['get','set','remove'].map(name=>[name,value=>draftStorage(name,value)]))}};
            if (!crypto.randomUUID) {let i=0;Object.defineProperty(crypto,'randomUUID',{value:()=>String(++i)});}
        }""")
        page.evaluate("url => import(url)",module_url("popup.js"))
        return page
    page=open_popup()
    expect(page.locator("#monitorForm")).to_be_visible()
    expect(page.locator("#pageTitle")).to_have_text("Example Writer · @Example")
    expect(page.locator("#sourceKind")).to_have_text("Author monitoring")
    expect(page.locator("#sourceLabel")).to_have_text("https://x.com/Example")
    expect(page.locator("#monitorBadge")).to_have_text("Monitoring")
    expect(page.locator("#capturePanel")).to_be_hidden()
    expect(page.locator("#captureActions")).to_be_hidden()
    expect(page.locator("#receiptPanel")).to_be_hidden()
    expect(page.get_by_role("radio",name="Backfill",exact=True)).to_be_checked()
    expect(page.get_by_label("Backfill days",exact=True)).to_have_value("1")
    expect(page.get_by_label("Backfill days",exact=True)).to_be_disabled()
    priority=page.get_by_role("group",name="Research priority",exact=True)
    expect(priority).to_be_visible()
    expect(priority.get_by_role("radio",name="High",exact=True)).to_be_checked()
    assert priority.locator("label").all_text_contents()==["High","Standard","Experimental"]
    priority.get_by_role("radio",name="Experimental",exact=True).check()
    assert page.locator("select, details").count()==0
    assert page.locator("#sourcePaths,#confidence,#rationale").count()==0
    assert page.locator("#sourcePanel").inner_text().count("@Example")==1
    assert page.locator("#sourcePanel").inner_text().count("https://x.com/Example")==1
    assert sorted(m["type"] for m in messages)==["inspectAuthor","popupState","refreshConnection","target"]
    if os.environ.get("DOCSRC_POPUP_SCREENSHOT"):
        page.screenshot(path=os.environ["DOCSRC_POPUP_SCREENSHOT"],full_page=True)
    expect(page.locator(".monitor-criteria")).to_be_hidden()
    warning=page.get_by_text("Admission classifier is off for this collection.",exact=False)
    expect(warning).to_be_hidden()
    replies=page.get_by_role("group",name="Replies",exact=True)
    assert replies.locator("label").all_text_contents()==["Yes","No"]
    page.get_by_role("group",name="Archive policy",exact=True).locator("input[value=relevant_and_durable]").check()
    expect(warning).to_be_visible()
    assert replies.locator("label").all_text_contents()==["Selective","Normal","Disabled"]
    expect(replies.get_by_role("radio",name="Selective",exact=True)).to_be_checked()
    replies.get_by_role("radio",name="Normal",exact=True).check()
    expect(page.locator(".monitor-criteria")).to_be_visible()
    expect(page.get_by_label("Relevance boundaries",exact=True)).to_have_value("Ignore jokes")
    page.get_by_label("Monitoring reason (used by classifier)").fill("New reason")
    page.get_by_label("Discovery note",exact=True).fill("Draft discovery note")
    page.get_by_role("button",name="Add example",exact=True).nth(1).click()
    page.get_by_label("Explanation (optional)").fill("Keep unfinished examples")
    page.close()
    assert [m["type"] for m in messages].count("saveAuthor")==0
    assert len(drafts)==1
    # Another collection cannot see this tab's draft for the first one.
    state["viewBinding"]="other_binding"
    other=open_popup()
    expect(other.get_by_label("Monitoring reason (used by classifier)")).to_have_value("Original reason")
    other.close()
    state["viewBinding"]="binding"
    # Changes from another editor to fields we did not touch should survive.
    view["revision"]=4
    view["account"]["include_thread"]=False
    page=open_popup()
    expect(page.locator("#monitorStatus")).to_contain_text("Server settings changed")
    expect(page.get_by_text("Admission classifier is off for this collection.",exact=False)).to_be_visible()
    expect(page.get_by_label("Monitoring reason (used by classifier)")).to_have_value("New reason")
    expect(page.get_by_label("Discovery note",exact=True)).to_have_value("Draft discovery note")
    expect(page.get_by_role("radio",name="Experimental",exact=True)).to_be_checked()
    expect(page.get_by_role("radio",name="Normal",exact=True)).to_be_checked()
    expect(page.get_by_label("Include author thread")).not_to_be_checked()
    expect(page.get_by_label("Explanation (optional)")).to_have_value("Keep unfinished examples")
    expect(page.get_by_label("Post excerpt")).to_have_value("")
    page.get_by_label("Post excerpt").fill("Joke")
    page.get_by_role("button",name="Save changes",exact=True).click()
    expect(page.locator("#monitorStatus")).to_contain_text("Changes will apply after the current poll")
    expect(page.locator("#capturePanel")).to_be_hidden()
    expect(page.locator("#monitorForm")).to_be_visible()
    expect(page.get_by_role("radio",name="Experimental",exact=True)).to_be_checked()
    assert [m["type"] for m in messages].count("saveAuthor")==1
    assert not drafts
    # A newly discovered profile opens its setup form directly, even at narrow width.
    view.update(monitored=False,queued=False,generation=None,revision=None,
        source_choices=[{"id":"1"*32,"revision":2,"name":"Linked source","monitoring_reason":"Shared reason",
                         "research_priority":"experimental","aliases":[],"endpoints":[]}]+[
                             {"id":f"{n:032x}","revision":1,"name":f"Archived source {n}",
                              "monitoring_reason":"","research_priority":"standard","aliases":[],"endpoints":[]}
                             for n in range(2,65)])
    view["account"].update(initial_mode="from_now",backfill_days=None)
    view["account"]["research_priority"]=None
    fresh=open_popup(315)
    submit=fresh.get_by_role("button",name="Monitor author",exact=True)
    expect(submit).to_be_in_viewport()
    assert submit.bounding_box()["y"]<fresh.locator("#destinationPanel").bounding_box()["y"]
    start=fresh.get_by_role("group",name="Start collecting",exact=True)
    expect(start).to_be_visible()
    assert start.get_by_role("radio").count()==2
    expect(start.get_by_role("radio",name="From now",exact=True)).to_be_checked()
    expect(fresh.locator("#capturePanel")).to_be_hidden()
    source=fresh.get_by_role("combobox",name="Source identity",exact=True)
    expect(source.locator("option")).to_have_count(65)
    assert fresh.evaluate("document.documentElement.scrollWidth===innerWidth")
    fresh_priority=fresh.get_by_role("group",name="Research priority",exact=True)
    expect(fresh_priority.get_by_role("radio",name="Standard",exact=True)).to_be_checked()
    source.select_option(label="Linked source")
    expect(fresh_priority.get_by_role("radio",name="Experimental",exact=True)).to_be_checked()
    source.select_option(label="New source")
    expect(fresh_priority.get_by_role("radio",name="Standard",exact=True)).to_be_checked()
    source.select_option(label="Linked source")
    fresh.get_by_role("radio",name="Backfill",exact=True).check()
    expect(fresh.get_by_label("Backfill days")).to_be_visible()
    fresh.get_by_label("Backfill days").fill("365")
    expect(fresh.get_by_role("group",name="Polling tier",exact=True)).to_be_visible()
    fresh.get_by_role("radio",name="Low",exact=True).check()
    fresh.close()
    view["source_choices"][0].update(revision=3,monitoring_reason="Updated shared reason")
    fresh=open_popup(315)
    expect(fresh.get_by_role("combobox",name="Source identity",exact=True)).to_have_value("1"*32)
    expect(fresh.get_by_role("radio",name="Low",exact=True)).to_be_checked()
    expect(fresh.get_by_label("Backfill days")).to_have_value("365")
    expect(fresh.get_by_label("Monitoring reason (used by classifier)")).to_have_value("Updated shared reason")
    submit=fresh.get_by_role("button",name="Monitor author",exact=True)
    fresh.get_by_label("Backfill days").fill("")
    submit.click()
    assert [m["type"] for m in messages].count("saveAuthor")==1
    expect(fresh.get_by_label("Backfill days")).to_be_focused()
    expect(fresh.locator("#monitorStatus")).to_have_text("Enter a whole number of backfill days, at least 1.")
    fresh.get_by_label("Backfill days").fill("365")
    fresh.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    expect(submit).to_be_in_viewport()
    assert submit.evaluate("""button => {
        const rect=button.getBoundingClientRect();
        return window.scrollY>300 && rect.top<20 &&
            button.contains(document.elementFromPoint(rect.x+rect.width/2, rect.y+rect.height/2));
    }""")
    submit.click()
    expect(fresh.get_by_role("button",name="Save changes",exact=True)).to_be_in_viewport()
    expect(fresh.locator("#monitorStatus")).to_contain_text("Author settings saved")
    view["fixture_error"]=True
    unavailable=open_popup()
    expect(unavailable.locator("#monitorStatus")).to_have_text(
        "Load author monitoring · https://x.com/Example · Not confirmed. Docsrc is unavailable. Check the selected collection and use Retry monitoring.")
    expect(unavailable.get_by_role("button",name="Retry monitoring")).to_be_visible()
    unavailable.close()
    view.pop("fixture_error")
    # Existing capture tokens must not fall back to capture on author pages.
    state["capabilities"]["authorMonitoring"]=False
    state["options"]["authentication"]="required"
    restricted=open_popup(315)
    expect(restricted.locator("#monitorStatus")).to_contain_text("requires a trusted server")
    expect(restricted.locator("#capturePanel")).to_be_hidden()
    expect(restricted.locator("#monitorForm")).to_be_hidden()
    browser.close()
print("Popup monitoring fixture passed (Chromium, mocked messaging).")
