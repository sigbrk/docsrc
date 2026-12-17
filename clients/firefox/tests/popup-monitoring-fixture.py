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
        value={"mode":"auto","url":"https://x.com/Example","tabId":7,"title":"Example Writer (@Example) / X"}
    elif kind=="inspectAuthor":
        value=view
    elif kind=="saveAuthor":
        assert message["revision"]==3 and message["viewBinding"]=="binding"
        assert message["account"]["monitoring_reason"]=="New reason"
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
    page=browser.new_page(viewport={"width":440,"height":600},color_scheme="dark")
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
    expect(page.locator("#monitorOpen")).to_have_text("Edit monitoring")
    expect(page.locator("#pageTitle")).to_have_text("Example Writer · @Example")
    expect(page.locator("#sourceLabel")).to_have_text("https://x.com/Example")
    expect(page.locator("#monitorBadge")).to_have_text("Monitoring")
    assert page.locator("#sourcePanel").inner_text().count("@Example")==1
    assert page.locator("#sourcePanel").inner_text().count("https://x.com/Example")==1
    capture,monitor=(page.locator("#captureOpen").bounding_box(),page.locator("#monitorOpen").bounding_box())
    assert capture and monitor and abs(capture["width"]-monitor["width"])<1 and capture["height"]==monitor["height"]
    assert page.locator("#confidence,#rationale").count()==0
    assert page.locator("#annotations summary").evaluate("el=>getComputedStyle(el,'::after').content")!='none'
    assert page.locator("#monitorOpen").evaluate("el=>getComputedStyle(el).borderTopWidth")=='1px'
    assert page.locator("#monitorOpen").evaluate("el=>getComputedStyle(el).backgroundColor")=='rgb(30, 29, 33)'
    assert page.locator("#captureOpen").evaluate("el=>getComputedStyle(el).backgroundColor")=='rgb(55, 48, 68)'
    if os.environ.get("DOCSRC_POPUP_SCREENSHOT"):
        page.screenshot(path=os.environ["DOCSRC_POPUP_SCREENSHOT"],full_page=True)
    page.locator("#monitorOpen").click()
    expect(page.locator("#monitorForm")).to_be_visible()
    expect(page.locator("#capturePanel")).to_be_hidden()
    expect(page.locator("#monitorOpen")).to_have_attribute("aria-pressed","true")
    expect(page.locator(".monitor-criteria")).to_be_hidden()
    page.get_by_text("Polling and media",exact=True).click()
    assert page.get_by_label("Replies",exact=True).locator("option").all_text_contents()==["Yes","No"]
    page.locator("#captureOpen").click()
    expect(page.locator("#capturePanel")).to_be_visible()
    expect(page.locator("#monitorForm")).to_be_hidden()
    page.locator("#monitorOpen").click()
    expect(page.locator("#monitorForm")).to_be_visible()
    page.get_by_text("Polling and media",exact=True).click()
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
    expect(page.locator("#capturePanel")).to_be_visible()
    assert [m["type"] for m in messages].count("saveAuthor")==1
    browser.close()
print("Popup monitoring fixture passed (Chromium, mocked messaging).")
