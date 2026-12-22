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
      "queued":False,"monitored":True,"connector_enabled":True,
      "account":{"author_url":"https://x.com/Example","enabled":True,"priority":False,"monitoring_reason":"Original reason","reply_criteria":"selective",
                 "discovery_context":{"note":"Initial endorsement","url":"","post":None,"excerpt":"Useful observation","include_excerpt":True},
                 "policy":{"admission":None,"archive":"all","delivery_enabled":None,"classifier":{"relevance_boundaries":"Ignore jokes"}},
                 "poll_tier":None,"research_priority":"high",
                 "media":None,"include_thread":True,"include_replies":True,"initial_mode":"from_now","backfill_days":None,
                 "poll_interval_seconds":None,"image_max_bytes":8388608,"video_max_bytes":26214400},
      "parent_policy":{"admission":"automatic","archive":"relevant_and_durable","delivery_enabled":True},
      "default_media":"images","min_interval_seconds":900,"max_interval_seconds":5400,"priority_count":0,
      "priority_author_limit":5,"initial_mode":"from_now","backfill_days":None}
messages=[]
def send(message):
    messages.append(message)
    kind=message["type"]
    if kind=="target":
        value={"mode":"auto","url":"https://x.com/Example","tabId":7,"title":"(1) Example Writer (@Example) / X"}
    elif kind=="inspectAuthor":
        value=view
    elif kind=="saveAuthor":
        if not view["monitored"]:
            assert message["revision"] is None and message["generation"] is None
            assert message["account"]["poll_tier"]=="low" and message["account"]["priority"] is False
            assert message["account"]["source_identity"]=={"id":"1"*32,"revision":2}
            assert message["account"]["research_priority"]=="experimental"
            assert message["account"]["initial_mode"]=="backfill"
            return {"ok":True,"value":{**view,"monitored":True,"generation":"0"*32,"revision":1,"account":message["account"]}}
        assert message["revision"]==3 and message["viewBinding"]=="binding"
        assert message["account"]["monitoring_reason"]=="New reason"
        assert message["account"]["research_priority"]=="experimental"
        assert message["account"]["poll_tier"]=="standard"
        assert message["account"]["reply_criteria"]=="normal"
        assert message["account"]["discovery_context"]==view["account"]["discovery_context"]
        assert message["account"]["policy"]["classifier"]["relevance_boundaries"]=="Ignore jokes"
        assert message["account"]["policy"]["classifier"]["negative_examples"][0]["excerpt"]=="Joke"
        value={**view,"queued":True,"revision":4,"account":message["account"]}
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
        html=re.sub(r'<script[^>]*src="js/popup.js"[^>]*></script>',"", (root/"popup.html").read_text())
        page.route("**/*",lambda route:route.abort())
        page.set_content(html)
        page.add_style_tag(content=(root/"ui.css").read_text()+"\n"+(root/"style.css").read_text())
        page.evaluate("""() => {
            globalThis.browser={runtime:{sendMessage:message=>fixtureMessage(message)}};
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
    expect(page.locator("#receiptPanel")).to_be_hidden()
    priority=page.get_by_label("Research priority",exact=True)
    expect(priority).to_be_visible()
    expect(priority).to_have_value("high")
    assert priority.locator("option").all_text_contents()==["High","Standard","Experimental"]
    priority.select_option("experimental")
    assert page.locator("#sourcePaths,#confidence,#rationale").count()==0
    assert page.locator("#sourcePanel").inner_text().count("@Example")==1
    assert page.locator("#sourcePanel").inner_text().count("https://x.com/Example")==1
    assert sorted(m["type"] for m in messages)==["inspectAuthor","popupState","refreshConnection","target"]
    if os.environ.get("DOCSRC_POPUP_SCREENSHOT"):
        page.screenshot(path=os.environ["DOCSRC_POPUP_SCREENSHOT"],full_page=True)
    expect(page.locator(".monitor-criteria")).to_be_hidden()
    page.get_by_text("Polling and media",exact=True).click()
    assert page.get_by_label("Replies",exact=True).locator("option").all_text_contents()==["Yes","No"]
    page.get_by_text("Admission policy",exact=True).click()
    page.get_by_label("Archive policy",exact=True).select_option("relevant_and_durable")
    assert page.get_by_label("Replies",exact=True).locator("option").all_text_contents()==["Selective","Normal","Disabled"]
    assert page.get_by_label("Replies",exact=True).input_value()=="selective"
    page.get_by_label("Replies",exact=True).select_option("normal")
    page.get_by_text("Classification criteria",exact=True).click()
    expect(page.locator(".monitor-criteria")).to_be_visible()
    expect(page.get_by_label("Relevance boundaries",exact=True)).to_have_value("Ignore jokes")
    page.get_by_label("Monitoring reason (used by classifier)").fill("New reason")
    page.get_by_role("button",name="Add example",exact=True).nth(1).click()
    page.get_by_label("Post excerpt").fill("Joke")
    page.get_by_role("button",name="Save changes",exact=True).click()
    expect(page.locator("#monitorStatus")).to_contain_text("Changes will apply after the current poll")
    expect(page.locator("#capturePanel")).to_be_hidden()
    expect(page.locator("#monitorForm")).to_be_visible()
    expect(priority).to_have_value("experimental")
    assert [m["type"] for m in messages].count("saveAuthor")==1
    # A newly discovered profile opens its setup form directly, even at narrow width.
    view.update(monitored=False,queued=False,generation=None,revision=None,
        source_choices=[{"id":"1"*32,"revision":2,"name":"Linked source","monitoring_reason":"Shared reason",
                         "research_priority":"experimental","aliases":[],"endpoints":[]}])
    view["account"]["initial_mode"]="from_now"
    view["account"]["research_priority"]=None
    fresh=open_popup(315)
    expect(fresh.get_by_role("button",name="Monitor author",exact=True)).to_be_visible()
    expect(fresh.get_by_label("Start collecting")).to_be_visible()
    expect(fresh.locator("#capturePanel")).to_be_hidden()
    source=fresh.get_by_label("Source identity",exact=True)
    fresh_priority=fresh.get_by_label("Research priority",exact=True)
    expect(fresh_priority).to_have_value("standard")
    source.select_option("1"*32)
    expect(fresh_priority).to_have_value("experimental")
    source.select_option("")
    expect(fresh_priority).to_have_value("standard")
    source.select_option("1"*32)
    fresh.get_by_label("Start collecting").select_option("backfill")
    expect(fresh.get_by_label("Backfill days")).to_be_visible()
    expect(fresh.get_by_label("Polling tier",exact=True)).to_be_visible()
    fresh.get_by_label("Polling tier",exact=True).select_option("low")
    fresh.get_by_role("button",name="Monitor author",exact=True).click()
    expect(fresh.get_by_role("button",name="Save changes",exact=True)).to_be_visible()
    # Existing capture tokens must not fall back to capture on author pages.
    state["capabilities"]["authorMonitoring"]=False
    state["options"]["authentication"]="required"
    restricted=open_popup(315)
    expect(restricted.locator("#monitorStatus")).to_contain_text("requires a trusted server")
    expect(restricted.locator("#capturePanel")).to_be_hidden()
    expect(restricted.locator("#monitorForm")).to_be_hidden()
    browser.close()
print("Popup monitoring fixture passed (Chromium, mocked messaging).")
