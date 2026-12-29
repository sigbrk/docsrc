"""Offline real-browser regression for viewport stability, using the dashboard JS.

Run with installed Playwright and CAPTURE_TEST_CHROMIUM pointing to Chromium.
No service, live provider, network, or private collection is used.
"""
import os
import json
from pathlib import Path
import re
import tempfile
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.admission_classifier import status
from docsrc.core.overview import connector_activity

STATIC=Path(__file__).resolve().parents[1]/"src/docsrc/server/static"
UI=STATIC/"vendor"/"dardatech-ui"/"assets"
DASHBOARD_CSS="\n".join(path.read_text() for path in (UI/"ui.css", UI/"dashboard.css", STATIC/"capture.css"))
with tempfile.TemporaryDirectory() as root:
    state=Path(root)/"state"
    initialize(state,Path(root)/"notes")
    with open_installation(state) as (installation,db):
        lib=Library(installation,db)
        # Real successful empty timeline page: an empty window still has a
        # completed-through timestamp, but no discovered posts.
        now=datetime(2026,12,15,10,tzinfo=timezone.utc)
        scheduler=Scheduler(lib,clock=lambda:now,get=lambda *_:json.dumps({"code":200,"results":[],"cursor":{"top":None,"bottom":None}}).encode())
        accounts=[{"author_url":f"https://x.com/Fixture{i}","enabled":i<10,"priority":i in {1,10},
                   **({"policy":{"delivery_enabled":False}} if i in {2,10} else
                      {"policy":{"archive":"none"}} if i in {3,11} else
                      {"policy":{"archive":"none","delivery_enabled":False}} if i==4 else {})} for i in range(12)]
        # Start some memberships earlier but configure the final list in its
        # original order; creation order must not be inferred from array index.
        definition=ScheduleDefinition(kind="twitter",settings={"accounts":[accounts[i] for i in (1,2,10)]})
        configured=scheduler.configure(LOCAL_OWNER,definition)
        now+=timedelta(hours=1)
        configured=scheduler.configure(LOCAL_OWNER,definition.model_copy(update={"settings":{"accounts":accounts}}),
                                       expected_revision=configured["revision"])
        scheduler.control(LOCAL_OWNER,"reference-twitter",configured["revision"],enabled=True)
        item=scheduler.poll(LOCAL_OWNER,"reference-twitter",author_url="https://x.com/Fixture1")
        empty=item["authors"][1]
        assert empty["last_completed_end"] and empty["last_success"]
        assert empty["intake_progress"]["discovered"]==0
        assert empty["monitoring_started_at"] < item["authors"][0]["monitoring_started_at"]
        assert empty["monitoring_started_at"] < empty["last_completed_end"]
        fixture={"items":[item],"kinds":scheduler.catalogue(),"classifier":status(lib,LOCAL_OWNER,"reference")}
        activities={str(days):connector_activity(lib,LOCAL_OWNER,"reference",days=days,now=now)
                    for days in (1,7,30,"lifetime")}
        activities["all"]={"periods":dict(activities)}
        rss=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",settings={"feeds":[
            {"endpoint":"https://first.example.org/feed"},{"endpoint":"https://second.example.org/feed","enabled":False}
        ]}))
        reddit=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="reddit",settings={"accounts":[
            {"author_url":"https://www.reddit.com/user/FixtureUser"}]}))
        pubmed=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="pubmed",settings={"query":"fixture"}))

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM","/usr/bin/chromium"),
                              headless=True,args=["--no-sandbox","--disable-gpu"])
    page=browser.new_page(viewport={"width":1280,"height":820})
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.clock.install()
    page.route("**/*",lambda route:route.abort())
    page.route("**/api/v2/collections/reference/connectors/activity?days=*",
               lambda route:route.fulfill(json=activities[route.request.url.rsplit("=",1)[-1]]))
    html=re.sub(r'<script[^>]*src="/(?:dashboard|workbench|capture).js"[^>]*></script>',"", (STATIC/"capture.html").read_text())
    page.route("http://fixture.test/dashboard",lambda route:route.fulfill(status=200,content_type="text/html",body=html))
    page.goto("http://fixture.test/dashboard")
    page.add_style_tag(content=DASHBOARD_CSS)
    # Suppress periodic service requests; use exact scheduler-generated
    # snapshots and real render/close/undo paths.
    page.evaluate("window.setInterval=()=>0")
    app_js=(STATIC/"workbench.js").read_text()+"\n"+(STATIC/"capture.js").read_text().replace("\nvoid startDashboard();\n","\n",1)
    js=(UI/"dashboard.js").read_text()+"\n"+app_js
    page.add_script_tag(content=js)
    page.evaluate("""()=>{
      const host=document.createElement('div');host.id='clear-fixture';document.body.append(host);
      const input=document.createElement('input');input.setAttribute('aria-label','Fixture search');host.append(input);
      input.value='query';clearableSearch(input,()=>{window.clearFixtureCalled=true;});
    }""")
    clear=page.get_by_role("button",name="Clear fixture search")
    circle=clear.bounding_box()
    cross=clear.locator(".search-clear-icon").bounding_box()
    assert abs((circle["x"]+circle["width"]/2)-(cross["x"]+cross["width"]/2))<0.1
    assert abs((circle["y"]+circle["height"]/2)-(cross["y"]+cross["height"]/2))<0.1
    clear.click()
    assert page.locator("#clear-fixture input").input_value()==""
    assert page.evaluate("window.clearFixtureCalled")
    assert not clear.is_visible()
    page.locator("#clear-fixture").evaluate("el=>el.remove()")
    page.evaluate("""()=>{
      const card=append(document.body,"section","");card.id="failure-fixture";card.className="stage-card";
      sourceTitle(card,"Fixture article");
      button(card,"Save to Library",()=>{throw Object.assign(Error("Docsrc lost contact with the provider."),
        {recovery:"Check Operations before retrying."});});
    }""")
    page.locator("#failure-fixture button").click()
    assert page.locator("#status").text_content()==(
        "Save to Library · Fixture article · Not confirmed. Docsrc lost contact with the provider. Check Operations before retrying.")
    page.locator("#failure-fixture").evaluate("el=>el.remove()")
    page.evaluate("""fixture=>{
      selectedCollection='reference';browserSession={installation:'fixture'};
      field('login-brand').hidden=true;field('dashboard').hidden=false;
      activePage='connectors-page';
      for(const p of document.querySelectorAll('.dashboard-page'))p.hidden=p.id!==activePage;
      connectorKinds=fixture.kinds;connectorClassifier=fixture.classifier;
      renderConnectorScheduler({last_check:"2026-12-15T10:00:00Z"});
      renderConnectorClassifier(connectorClassifier);renderConnectors(fixture.items,true);
    }""",fixture)
    classifier_panel=page.locator("#connector-classifier")
    page.evaluate("""()=>renderConnectorClassifier({...connectorClassifier,
      config:{...connectorClassifier.config,enabled:true},reasons:{rubric_not_configured:4}})""")
    assert classifier_panel.get_by_text("Skipped classification · No research interests or monitoring reason configured (4)",exact=True).is_visible()
    # Connection details identify the stable collection ID, not its display name.
    consumer_collection_id="12345678-1234-4234-8234-123456789abc"
    page.evaluate("""async collectionId=>{
      const original=call,originalAudit=consumerAudit,originalWaiting=waitingForConsumer;
      try {
        call=async path=>{
          if(path==="/api/v2/consumers") return {
            items:[{id:"fixture-subscription",name:"Fixture consumer",collection:collectionId,
              state:"active",backfill:"from_now",filter:"all_admitted",revision:1,
              max_age_seconds:null,horizon_seconds:null,counts:{},credential_configured:false}]
          };
          if(path==="/api/v2/consumers/retention") return {revision:1,grace_seconds:86400,recovery_seconds:null};
          throw Error("unexpected consumer fixture request");
        };
        consumerAudit=async()=>{};
        waitingForConsumer=async()=>{};
        await consumers();
      } finally {
        call=original;consumerAudit=originalAudit;waitingForConsumer=originalWaiting;
      }
    }""",consumer_collection_id)
    details=page.locator("#consumer-list details").filter(has_text="Connect an external consumer")
    assert details.locator("dt").all_text_contents()==["Subscription ID","Collection ID","Installation ID","Docsrc endpoint"]
    assert details.locator("dd").nth(1).text_content()==consumer_collection_id
    page.evaluate("""()=>{
      const value={...connectorClassifier,config:{...connectorClassifier.config,enabled:true},
        usage:{...connectorClassifier.usage,input_tokens:664311,output_tokens:13514,budget_tokens:700000},outcomes:{archive:3,review:7,filter:2},
        last_run:{started_at:"2026-12-15T10:00:00Z",state:"succeeded"}};
      renderConnectorClassifier(value);
    }""")
    assert classifier_panel.locator(".status-title").get_by_text("Enabled",exact=True).is_visible()
    assert classifier_panel.get_by_text("Sources that inherit Archive everything skip classification.",exact=False).is_visible()
    facts=classifier_panel.locator(".connector-facts")
    assert facts.get_by_text("Input / output tokens today",exact=True).is_visible()
    assert facts.locator("dd").filter(has_text=re.compile(r"^664,311 / 13,514(?:Budget|$)")).is_visible()
    assert "700,000 / 1,000,000" in facts.inner_text()
    assert facts.locator("dt").count()==4
    assert facts.locator("dt").all_text_contents()==["Model","Last run","Requests today","Input / output tokens today"]
    collection_strip=page.locator("#connector-collection-status .intake-strip")
    collection_strip.wait_for()
    assert collection_strip.is_visible()
    assert page.locator("#connector-collection-status").bounding_box()["y"] < page.locator("#connector-scheduler-status").bounding_box()["y"]
    assert facts.get_by_text("Last run",exact=True).is_visible()
    classifier_panel.get_by_role("button",name="Classifier settings",exact=True).click()
    assert classifier_panel.get_by_role("button",name="Close settings",exact=True).get_attribute("aria-expanded")=="true"
    retained=classifier_panel.get_by_role("slider",name="Inbox runs to keep",exact=True)
    assert retained.get_attribute("aria-valuetext")=="5"
    retained.press("ArrowRight")
    assert retained.get_attribute("aria-valuetext")=="6"
    page.locator("#classifier-model").fill("codex:gpt-6-luna")
    assert "credits" in classifier_panel.locator(".token-credit-estimate").first.inner_text()
    daily=classifier_panel.get_by_role("slider",name="Tokens per day",exact=True)
    assert daily.get_attribute("aria-valuetext")=="1,000,000 tokens"
    daily.press("ArrowRight")
    assert daily.get_attribute("aria-valuetext")=="2,097,152 tokens"
    assert daily.locator("..").locator("output").inner_text()=="2.1M"
    daily.press("ArrowRight")
    assert daily.locator("..").locator("output").inner_text()=="4.2M"
    daily.press("End")
    assert daily.get_attribute("aria-valuetext")=="1,000,000,000 tokens"
    assert daily.locator("..").locator("output").inner_text()=="1B"
    assert classifier_panel.locator(".token-credit-meter").first.evaluate("el=>el.max")==8500
    assert "Pro 100" in classifier_panel.inner_text()
    # Settings is a collection-independent preference; changing it updates
    # an existing unsaved classifier draft without editing operational limits.
    page.evaluate("()=>{field('settings-page').hidden=false;field('connectors-page').hidden=true;loadGptSubscription();}")
    assert page.locator("#gpt-subscription").input_value()=="pro100"
    page.locator("#gpt-subscription").select_option("pro200")
    assert page.locator("#gpt-weekly-credits").input_value()=="17000"
    page.locator("#gpt-weekly-credits").fill("12000")
    page.get_by_role("button",name="Save subscription",exact=True).click()
    assert page.evaluate("gptSubscription()")=={"plan":"pro200","credits":12000}
    page.evaluate("()=>{field('settings-page').hidden=true;field('connectors-page').hidden=false;}")
    assert classifier_panel.locator(".token-credit-meter").first.evaluate("el=>el.max")==12000
    assert "12,000 estimated credits/week" in classifier_panel.inner_text()
    assert daily.get_attribute("aria-valuetext")=="1,000,000,000 tokens"
    classifier_panel.get_by_role("button",name="Close settings",exact=True).click()
    assert not classifier_panel.locator(".connector-inline-editor").count()
    connector=page.locator("#connector-list>section").first
    assert not connector.is_visible()
    twitter_tab=page.get_by_role("tab",name="X / Twitter",exact=True)
    overview_tab=page.get_by_role("tab",name="Overview",exact=True)
    twitter_tab.click()
    assert not classifier_panel.is_visible()
    connector.get_by_role("button",name="Connector settings",exact=True).click()
    assert connector.get_by_role("button",name="Close settings",exact=True).is_enabled()
    connector.get_by_role("button",name="Close settings",exact=True).click()
    assert not connector.locator(".connector-inline-editor").count()
    connector.get_by_role("button",name="Add author",exact=True).first.click()
    add_author=connector.locator(".connector-inline-editor")
    history=add_author.get_by_label("Start historical archival",exact=True)
    assert not history.is_checked()
    assert not add_author.get_by_label("Archive scope",exact=True).is_visible()
    history.check()
    add_author.get_by_label("Archive scope",exact=True).select_option("date")
    add_author.get_by_label("Archive back to",exact=True).fill("2020-01-01")
    assert not add_author.get_by_label("Apply normal source processing",exact=True).is_checked()
    assert add_author.get_by_label("Archive timeline backend",exact=True).input_value()==""
    history.uncheck()
    assert not add_author.get_by_label("Archive back to",exact=True).is_visible()
    add_author.locator(".author-origin-editor summary").click()
    add_author.get_by_label("Discovery note",exact=True).fill("A useful endorsement")
    add_author.get_by_label("Pasted excerpt",exact=True).fill("A retained observation")
    assert add_author.get_by_label("Include excerpt in classifier context",exact=True).is_checked()
    page.evaluate("""()=>{const original=call;call=async(path,body)=>path.endsWith("/author-origin-preview")?
      {url:"https://x.com/fixture/status/123",author:"Fixture",handle:"fixture",published_at:"2026-12-15T10:00:00Z",
      captured_at:"2026-12-15T11:00:00Z",text:"Verified original post",truncated:false}:original(path,body);}""")
    add_author.get_by_label("Origin link",exact=True).fill("https://x.com/Fixture/status/123")
    add_author.get_by_role("button",name="Fetch post",exact=True).click()
    add_author.get_by_text("Verified original post",exact=True).wait_for()
    assert not add_author.get_by_label("Pasted excerpt",exact=True).is_visible()
    replies=add_author.get_by_label("Replies",exact=True)
    reply_mode=add_author.get_by_label("Reply criteria",exact=True)
    archive=add_author.get_by_label("Archive policy",exact=True)
    assert replies.is_checked() and reply_mode.is_hidden()
    # Inherited drafts and explicit policy changes both update the choices
    # without overwriting the author's preferred classifier mode.
    page.evaluate("()=>{readCollectionDraft=()=>({archive:'relevant_and_durable'});refreshInheritedEditors();}")
    assert reply_mode.input_value()=="selective"
    assert reply_mode.locator("option").all_text_contents()==["Selective","Normal"]
    reply_mode.select_option("normal")
    page.evaluate("()=>{readCollectionDraft=null;refreshInheritedEditors();}")
    assert replies.is_checked() and reply_mode.is_hidden()
    archive.select_option("relevant_and_durable")
    assert reply_mode.input_value()=="normal"
    reply_mode.select_option("selective")
    archive.select_option("all")
    assert reply_mode.is_hidden()
    replies.uncheck()
    archive.select_option("relevant_and_durable")
    assert not replies.is_checked() and reply_mode.is_hidden()
    archive.select_option("all")
    replies.check()
    archive.select_option("relevant_and_durable")
    assert reply_mode.input_value()=="selective"
    classifier_warning=add_author.get_by_text("Admission classifier is off for this collection.",exact=False)
    assert not classifier_warning.is_visible()
    page.evaluate("()=>{connectorClassifier.config.enabled=false;refreshInheritedEditors();}")
    assert classifier_warning.is_visible()
    archive.select_option("all")
    assert not classifier_warning.is_visible()
    page.evaluate("()=>{connectorClassifier.config.enabled=true;refreshInheritedEditors();}")
    assert connector.get_by_role("button",name="Close add author",exact=True).first.is_enabled()
    connector.get_by_role("button",name="Close add author",exact=True).first.click()
    assert not connector.locator(".connector-inline-editor").count()
    page.evaluate("""()=>{
      const n={accepted:4,discovered:15,unattributed:0,saved_only:0,saved_and_forwarded:4,
        forwarded_only:0,discarded:1,pending_review:10,set_aside:0,evicted:0,
        by_post_type:{post:{accepted:3,discovered:5},reply:{accepted:1,discovered:10},unknown:{accepted:0,discovered:0}}};
      const a=connectorItems[0].authors[0];
      Object.assign(a,{acceptance:n,intake_totals:{saved:0,staged:10,filtered:1,transient:4},
        intake_progress:{discovered:15,settled:15,pending:0},
        monitoring_reason:"Synthetic monitoring reason: evaluation of research discussion.",
        live_checked_at:"2026-12-15T10:00:00Z",last_success:"2026-12-15T10:00:00Z",last_completed_end:"2026-12-15T10:00:00Z",coverage_lag_seconds:240,
        discovery:{latest_published_at:"2026-12-15T09:00:00Z"},
        classification:{outcomes:{archive:4,review:10,filter:1}},
        window_summary:{begin:"2026-12-15T09:00:00Z",end:"2026-12-15T10:00:00Z",pages:2,counts:{staged:10,replayed:2}}});
      Object.assign(connectorItems[0],{acceptance:n,intake_totals:a.intake_totals,intake_progress:a.intake_progress});
      renderConnectors(connectorItems,true);
    }""")
    assert connector.locator(".monitor-table tbody tr").count()==12
    connector.locator('[data-provider-view="details"]').click()
    # Filter by resolved signal, not by pending review size.
    filter_bar=page.locator(".author-filter-bar").first
    filter_bar.get_by_role("button",name="Awaiting review",exact=True).click()
    assert page.locator(".watched-authors > .watched-author:visible").count()==1
    filter_bar.get_by_role("button",name="High signal",exact=True).click()
    assert page.get_by_text("No active authors match this filter.",exact=True).is_visible()
    filter_bar.get_by_role("button",name="No coverage yet",exact=True).click()
    empty_card=page.locator('[data-author="https://x.com/Fixture1"]')
    assert empty_card.is_visible()
    assert empty_card.locator(":scope > .connector-facts dd").nth(2).inner_text()=="No posts discovered"
    assert empty_card.locator(":scope > .connector-facts dd").first.locator("time").count()==1
    assert "including empty results" in empty_card.locator(":scope > .connector-facts > div").first.get_attribute("title")
    assert not empty_card.locator(":scope > .connector-facts dd").first.evaluate("el=>el.classList.contains('good-text')")
    assert page.locator('[data-author="https://x.com/Fixture2"]').is_visible() # never polled
    assert not page.locator('[data-author="https://x.com/Fixture0"]').count() # real post coverage
    assert page.locator(".paused-authors > h4").inner_text()=="Paused authors (2)"
    filter_bar.get_by_role("button",name="High tier",exact=True).click()
    assert page.locator(".watched-authors > .watched-author:visible").count()==2
    assert empty_card.is_visible()
    assert page.locator(".paused-authors > h4").inner_text()=="Paused authors (1)"
    assert page.locator('[data-author="https://x.com/Fixture10"]').count()==1
    assert page.locator('[data-author="https://x.com/Fixture10"]').is_visible()
    # Policy filters are prospective, include inherited policy, and keep
    # paused matching accounts in their separate group.
    filter_bar.get_by_role("button",name="Archive only",exact=True).click()
    assert page.locator(".watched-authors > .watched-author").evaluate_all("els=>els.map(e=>e.dataset.author)")==[
        "https://x.com/Fixture2","https://x.com/Fixture10"]
    assert filter_bar.get_by_role("button",name="Archive only",exact=True).get_attribute("aria-pressed")=="true"
    filter_bar.get_by_role("button",name="Forward only",exact=True).click()
    assert page.locator(".watched-authors > .watched-author").evaluate_all("els=>els.map(e=>e.dataset.author)")==[
        "https://x.com/Fixture3","https://x.com/Fixture11"]
    filter_bar.get_by_role("button",name="All authors",exact=True).click()
    order=connector.get_by_role("combobox",name="Sort monitored authors")
    order.select_option("added-asc")
    assert page.locator(".watched-authors > .watched-author").first.get_attribute("data-author")=="https://x.com/Fixture1"
    assert page.locator(".watched-authors > .watched-author").nth(2).get_attribute("data-author")=="https://x.com/Fixture0"
    assert page.locator(".paused-authors .watched-author").first.get_attribute("data-author")=="https://x.com/Fixture10"
    order.select_option("added-desc")
    assert page.locator(".watched-authors > .watched-author").first.get_attribute("data-author")=="https://x.com/Fixture0"
    assert page.locator(".watched-authors > .watched-author").nth(8).get_attribute("data-author")=="https://x.com/Fixture1"
    assert page.locator(".paused-authors .watched-author").first.get_attribute("data-author")=="https://x.com/Fixture11"
    order.select_option("configured")
    page.evaluate("()=>{field('settings-page').hidden=false;field('connectors-page').hidden=true;loadAuthorSignal();}")
    assert page.locator("#author-high-signal").input_value()=="60"
    assert page.locator("#author-high-noise").input_value()=="20"
    assert page.locator("#author-min-resolved").input_value()=="10"
    page.locator("#author-high-signal").fill("70")
    page.locator("#author-high-noise").fill("15")
    page.locator("#author-min-resolved").fill("5")
    page.get_by_role("button",name="Save thresholds",exact=True).click()
    assert page.evaluate("authorSignalSettings()")=={"high":70,"noise":15,"minimum":5}
    page.evaluate("()=>{field('settings-page').hidden=true;field('connectors-page').hidden=false;renderConnectors(connectorItems,true);}")
    assert "≥70% accepted" in filter_bar.get_by_role("button",name="High signal",exact=True).get_attribute("title")
    filter_bar.get_by_role("button",name="High signal",exact=True).click()
    assert page.locator(".watched-authors > .watched-author:visible").count()==1
    assert page.locator('[data-author="https://x.com/Fixture0"]').is_visible()
    filter_bar.get_by_role("button",name="All authors",exact=True).click()
    page.evaluate("""()=>{
      const authors=connectorItems[0].authors;
      window.originalAcceptance=[authors[1].acceptance,authors[2].acceptance];
      authors[1].acceptance={...authors[1].acceptance,accepted:9,discovered:10};
      authors[2].acceptance={...authors[2].acceptance,accepted:0,discovered:3};
      renderConnectors(connectorItems,true);
    }""")
    order=connector.get_by_role("combobox",name="Sort monitored authors")
    order.select_option("acceptance-desc")
    assert page.locator(".watched-authors > .watched-author").first.get_attribute("data-author")=="https://x.com/Fixture1"
    order.select_option("acceptance-asc")
    assert page.locator(".watched-authors > .watched-author").first.get_attribute("data-author")=="https://x.com/Fixture2"
    assert page.locator(".watched-authors > .watched-author").nth(2).get_attribute("data-author")=="https://x.com/Fixture1"
    order.select_option("configured")
    page.evaluate("""()=>{
      const authors=connectorItems[0].authors;[authors[1].acceptance,authors[2].acceptance]=originalAcceptance;
      localStorage.removeItem(authorSignalKey());renderConnectors(connectorItems,true);
    }""")
    assert page.locator(".connector-group > .connector-collection-metrics.card").count()==1
    # A status response can include multiple fast phases. Keep active nodes,
    # focus, open history and progress intact through an unrelated full render.
    connector.locator('[data-provider-view="telemetry"]').click()
    live=connector.locator(".connector-poll-status + .connector-live-polls.card")
    assert live.count()==1
    # Completed runs report discoveries in history, independently of pagination.
    page.evaluate("""()=>{
      const item=connectorItems[0],at=item.status_at;
      const result=(id,total,replayed)=>({id,source:"https://x.com/Fixture1",origin:"scheduled",page:1,
        started_at:at,finished_at:at,outcome:"complete",coverage:"continuation",
        steps:[{phase:"page",at,total,replayed}]});
      item.live_polls=[result("empty",0,0),result("seen",0,3),result("one",1,0),result("two",2,1)];
      renderConnectors(connectorItems);
    }""")
    idle=live.get_by_role("status").filter(has_text="No poll in progress.")
    assert not idle.is_visible()
    assert live.locator(".poll-runs [data-run=empty]").is_visible()
    history=live.locator(".poll-history")
    assert history.locator("[data-run]").count()==4
    assert "More pages to fetch" in history.locator("[data-run=empty] [data-step=end]").inner_text()
    for run,label in (("empty","No new posts"),("seen","No new posts"),("one","1 new post"),("two","2 new posts")):
        assert label in history.locator(f"[data-run={run}] > summary").inner_text()
    failure_id="d"*32
    page.route("**/connectors/errors/"+failure_id,lambda route:route.fulfill(json={
        "kind":"twitter","host":"api.fxtwitter.com","endpoint":"/2/profile/{handle}/statuses",
        "status":500,"http_status":200,"api_status":500,"continuation":True,"page_size":17,"with_replies":True,
        "body_json":json.dumps({"code":500,"message":"Failed to load timeline <strong>upstream</strong>"})}))
    # Brief provider failures remain inspectable. The countdown uses the later
    # of the author's retry time and the shared provider gate.
    page.evaluate("""()=>{
      window.beforeRetry=structuredClone(connectorItems[0]);
      const item=connectorItems[0],author=item.authors[1],at=item.status_at;
      const after=seconds=>new Date(Date.parse(at)+seconds*1000).toISOString();
      const response_id="d".repeat(32),due_at=after(30);
      const error={code:"http_500",phase:"discovery",detail:"FxTwitter API 500 inside HTTP 200.",response_id};
      item.poll_health={state:"healthy",active:10,on_schedule:10,retrying:1,persistent_overdue:0,last_success:at};
      Object.assign(author,{failure_count:1,due_at,provider_retry:true,last_completed_end:at,overdue_seconds:0,
        error_code:error.code,last_poll_error:{...error,at,author_url:author.author_url}});
      item.provider_next_at=after(15);item.due_at=due_at;
      item.live_polls=[{...error,id:"retry",source:author.author_url,origin:"scheduled",page:1,
        started_at:at,finished_at:at,outcome:"failed",failure_count:1,due_at,
        steps:[{phase:"timeline",host:"api.fxtwitter.com",seconds:90,at,number:1,status:200,
          api_status:500,duration_ms:509,ended_at:at,response_id}]}];
      renderConnectors(connectorItems,true);
    }""")
    network=connector.locator(".connector-poll-status")
    assert network.locator(":scope > .status-title .state-pill").inner_text()=="Healthy"
    assert network.get_attribute("data-persistent-error")=="false"
    scheduler_status=live.locator(".poll-health")
    assert "Next poll in 30 s" in scheduler_status.inner_text()
    assert "Temporary failure" in history.locator("[data-run=retry] > summary").inner_text()
    assert "No new posts" not in live.inner_text()
    warning=history.locator("[data-run=retry] button")
    assert warning.count()==1 and warning.get_attribute("data-tone")=="neutral"
    warning.evaluate("el=>window.retryButton=el")
    page.evaluate("""()=>{
      const item=connectorItems[0];
      item.status_at=new Date(Date.parse(item.status_at)+10000).toISOString();
      renderConnectors(connectorItems);
    }""")
    assert "Next poll in 20 s" in scheduler_status.inner_text() and warning.evaluate("el=>el===retryButton")
    warning.click()
    dialog=page.get_by_role("dialog",name="FxTwitter API 500 response details")
    assert "Requested posts" in dialog.inner_text() and "Include replies" in dialog.inner_text()
    dialog.get_by_role("button",name="Close",exact=True).click()
    page.evaluate("""()=>{
      const item=connectorItems[0];
      item.provider_backoff_until=new Date(Date.parse(item.status_at)+90000).toISOString();
      item.live_polls[0].failure_count=item.authors[1].failure_count=2;
      renderConnectors(connectorItems,true);
    }""")
    assert "Provider backoff ends · in 1 min 30 s" in scheduler_status.inner_text()
    assert "Retrying after" in network.inner_text()
    page.evaluate("""()=>{
      const item=connectorItems[0];
      item.live_polls[0].failure_count=item.authors[1].failure_count=3;
      renderConnectors(connectorItems,true);
    }""")
    assert "Temporary failure" in history.locator("[data-run=retry] > summary").inner_text()
    assert network.get_attribute("data-persistent-error")=="false"
    assert "Healthy" in network.inner_text()
    assert page.evaluate("""()=>{
      const item=connectorItems[0],run=item.live_polls[0];
      const summary={enabled:true,active:2,failed_sources:2,error_code:"http_500",failure_count:2};
      const tone=codes=>overviewConnectorState({...summary,error_codes:codes},Date.now())[1];
      item.authors[1].enabled=false;
      const paused=livePollView(item,{...run,failure_count:1});
      return overviewConnectorState({...summary,poll_health:item.poll_health},Date.now())[1]==="good"&&
        livePollView(item,{...run,code:"http_404"}).tone==="neutral"&&
        tone(["http_500"])==="warn"&&tone(["http_500","credential_required"])==="danger"&&
        paused.state==="Temporary failure"&&paused.rows.at(-1).detail==="No automatic retry"&&
        livePollView(item,{...run,failure_count:1,code:"credential_required"}).tone==="danger";
    }""")
    page.evaluate("()=>{connectorItems[0]=window.beforeRetry;renderConnectors(connectorItems,true);}")
    page.evaluate("""()=>{
      const item=connectorItems[0],at=item.status_at;
      const run={id:"active",source:"https://x.com/Fixture1",origin:"scheduled",page:1,started_at:at,
        steps:[{phase:"discovery",at},{phase:"timeline",host:"api.fxtwitter.com",seconds:90,at,number:1}]};
      const response_id="d".repeat(32);
      item.live_polls=[run,{...run,id:"previous",origin:"manual",steps:[{...run.steps[1],status:200,
        api_status:500,duration_ms:509,ended_at:at,response_id}],outcome:"failed",response_id,
        code:"http_500",detail:"FxTwitter API 500 inside HTTP 200.",phase:"discovery",finished_at:at,due_at:at}];
      renderConnectors(connectorItems);
    }""")
    assert not idle.is_visible()
    assert live.locator(".poll-runs [data-run=active]").is_visible()
    assert "GET api.fxtwitter.com" in live.inner_text()
    assert "Timeout in 1 min 30 s" in live.inner_text()
    # The request already explains this failure, so history needs just one link.
    problem=live.locator(".poll-history [data-step='timeline-api.fxtwitter.com-result'] button")
    assert live.locator(".poll-history [data-step=error]").count()==0
    assert "FxTwitter API 500" in problem.inner_text()
    problem.click()
    dialog=page.get_by_role("dialog",name="FxTwitter API 500 response details")
    dialog.wait_for()
    assert "Failed to load timeline <strong>upstream</strong>" in dialog.locator(".connector-provider-message").inner_text()
    assert not dialog.locator(".connector-provider-message strong").count()
    assert "Continuation" in dialog.inner_text()
    assert "GET api.fxtwitter.com/2/profile/{handle}/statuses" in dialog.inner_text()
    dialog.get_by_role("button",name="Close",exact=True).click()
    live.evaluate("""card=>{
      card.querySelector('[aria-label="Recent poll history"]').focus();
      window.liveNodes={card,request:card.querySelector('[data-step="timeline-api.fxtwitter.com"]'),focus:document.activeElement};
      const run=connectorItems[0].live_polls[0],at=run.started_at;
      Object.assign(run.steps[1],{ended_at:at,status:200,duration_ms:178});
      run.steps.push({phase:"page",total:8,replayed:4,at},
        {phase:"classifier",assessed:8,pending:0,failed:0,at},
        {phase:"intake",counts:{saved:3,staged:1,filtered:1},at,index:6,action:"stage"});
      renderConnectors(connectorItems);
    }""")
    for text in ("HTTP 200","178 ms","4 already seen","8 assessed","Staging item 6","5 of 8 processed","3 saved"):
        assert text in live.inner_text(),live.inner_text()
    assert "5 of 8 processed" in live.locator(".poll-runs [data-step=intake]").inner_text()
    assert live.locator(".poll-runs [data-step='timeline-api.fxtwitter.com']").evaluate("el=>el===liveNodes.request")
    page.evaluate("""()=>{
      const run=connectorItems[0].live_polls[0],at=run.started_at;
      Object.assign(run,{outcome:"failed",code:"admission_blocked",phase:"admission",detail:"Inbox full.",
        failure_site:"docsrc.core.staging._capacity_plan:396",
        retained:true,finished_at:at,due_at:new Date(Date.parse(at)+30000).toISOString()});
      renderConnectors(connectorItems,true);
    }""")
    assert live.evaluate("""card=>card===liveNodes.card && document.activeElement===liveNodes.focus""")
    assert not idle.is_visible()
    assert live.locator(".poll-runs [data-run=active]").is_visible()
    assert history.locator("[data-run]").first.get_attribute("data-run")=="active"
    assert history.locator("[data-run=active]").count()==1
    for text in ("Inbox full.","Item 6 blocked","3 pending","Batch retained"):
        assert text in live.inner_text(),live.inner_text()
    history.get_by_role("button",name="Inbox full.",exact=True).click()
    dialog=page.get_by_role("dialog",name="Polling error details")
    for detail in ("Inbox full.","Retry eligible","6 of 8","Staging","docsrc.core.staging._capacity_plan:396",
                   "No HTTP error recorded for this item"):
        assert detail in dialog.inner_text(),dialog.inner_text()
    assert "A discovered item could not be admitted" not in dialog.inner_text()
    dialog.get_by_role("button",name="Close",exact=True).click()
    page.evaluate("""()=>connectorFailureDialog({kind:"youtube",phase:"admission",step:"Video metadata",
        video_id:"abcdef12345",code:"youtube_output_limit",item_index:1,item_total:5,intake_action:"save",
        detail:"yt-dlp video metadata output exceeded the 32 MiB limit.",
        next_action:"Increase DOCSRC_YOUTUBE_METADATA_MAX_MIB and restart Docsrc."},null)""")
    assert dialog.get_by_role("link",name="Open video (abcdef12345)").get_attribute("href")=="https://www.youtube.com/watch?v=abcdef12345"
    for detail in ("Video metadata","32 MiB limit","1 of 5","Retained for retry","DOCSRC_YOUTUBE_METADATA_MAX_MIB"):
        assert detail in dialog.inner_text(),dialog.inner_text()
    assert "A discovered item could not be admitted" not in dialog.inner_text()
    dialog.get_by_role("button",name="Close",exact=True).click()
    page.evaluate("""()=>{
      const item=connectorItems[0],at=item.status_at;
      item.live_polls.push({id:"interrupted",source:"https://x.com/Fixture1",origin:"scheduled",
        started_at:at,updated_at:at,finished_at:at,restart:true,outcome:"interrupted",
        steps:[{phase:"timeline",host:"api.fxtwitter.com",number:1,seconds:90,at}]});
      renderConnectorScheduler({last_check:at,error_code:"scheduler_check_failed"});
      renderConnectors(connectorItems);
    }""")
    history_summary=live.locator(".poll-history > h5")
    assert "Interrupted before restart" in history_summary.inner_text()
    interrupted=history.locator("[data-run=interrupted]")
    interrupted.locator("summary").click()
    assert "No response recorded" in interrupted.inner_text() and "0 ms total" not in interrupted.inner_text()
    live.locator(".poll-health button").click()
    assert "Scheduler check" in dialog.inner_text()
    dialog.get_by_role("button",name="Close",exact=True).click()
    page.evaluate("renderConnectorScheduler(null,true)")
    assert live.locator(".poll-runs [data-run=active]").is_visible()
    assert "Updates unavailable" in live.inner_text() and "Inbox full." in live.inner_text()
    page.evaluate("""()=>{
      renderConnectorScheduler({last_completed_check:connectorItems[0].status_at});
      renderConnectors(connectorItems);
    }""")
    for width in (1280,360):
        page.set_viewport_size({"width":width,"height":820})
        assert live.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        if os.environ.get("CAPTURE_TEST_SCREENSHOTS"):
            live.screenshot(path=os.path.join(os.environ["CAPTURE_TEST_SCREENSHOTS"],f"live-poll-{width}.png"))
    page.set_viewport_size({"width":1280,"height":820})
    page.evaluate("""()=>{
      document.querySelector(".poll-history [aria-label='Recent poll history']").scrollTop=0;
      window.pollFixture=connectorItems[0].live_polls;
      connectorItems[0].live_polls=[];renderConnectors(connectorItems);
    }""")
    assert idle.is_visible() and history.locator(".no-polls").is_visible()
    # Current slot displays three newest distinct errors without growing
    # to fit older entries, and retains a reachable scroll region.
    page.evaluate("""()=>{
      const item=connectorItems[0],slot=item.poll_activity.buckets.at(-1);
      slot.failed=5;slot.errors=Array.from({length:5},(_,i)=>({
        scope:"request",code:"http_404",author_key:"fixture"+i,detail:"HTTP 404",phase:"discovery",count:1,
        at:new Date(Date.parse(slot.start)+i*1000).toISOString()}));
      renderConnectors(connectorItems,true);
    }""")
    page.clock.run_for(50)
    slot_errors=page.locator(".connector-slot-errors").first
    assert slot_errors.locator("li").count()==5
    assert slot_errors.evaluate("el=>el.scrollHeight>el.clientHeight")
    assert slot_errors.locator("li").nth(2).evaluate("el=>el.getBoundingClientRect().bottom<=el.parentElement.getBoundingClientRect().bottom+1")
    slot_errors.evaluate("el=>el.scrollTop=el.scrollHeight")
    page.clock.run_for(50)
    assert slot_errors.evaluate("el=>el.scrollTop>0")
    page.evaluate("renderConnectors(connectorItems,true)")
    page.clock.run_for(50)
    assert slot_errors.evaluate("el=>el.scrollTop>0")
    # Last completed remains present during and between checks.
    for state in (True,False):
        page.evaluate("""checking=>renderConnectorScheduler({checking,last_check:"2026-12-15T10:00:05Z",last_completed_check:"2026-12-15T10:00:00Z"})""",state)
        assert page.locator("#connector-scheduler-status .connector-facts dt").all_text_contents()==["Last check","Last completed"]
    connector.locator('[data-provider-view="details"]').click()
    author_card=page.locator(".watched-author").first
    assert author_card.locator(".connector-accepted-metric .source-ratio").inner_text()=="4 / 15 (27%)"
    assert author_card.locator(".acceptance-by-type b").all_text_contents()==["3 / 5 (60%)","1 / 10 (10%)"]
    assert connector.locator(":scope > .connector-collection-metrics .connector-accepted-metric strong").inner_text()=="4 / 15 (27%)"
    assert author_card.locator(".panel-heading .author-edit-trigger").inner_text()=="Edit"
    assert "Batch target ≈8 posts" in author_card.locator(".connector-author-policy").inner_text()
    assert "Batch target" not in page.locator('[data-author="https://x.com/Fixture1"] .connector-author-policy').inner_text()
    assert author_card.locator(":scope > .connector-facts dt").all_text_contents()==[
        "Last live check","Next live poll","Latest post","Historical coverage","Timeline","Automatic paid check"]
    assert author_card.locator(":scope > .connector-facts dd").first.locator("time").get_attribute("datetime")=="2026-12-15T10:00:00.000Z"
    headings=author_card.locator(".panel-stat-section>h4").all_text_contents()
    assert headings==["Collection reliability","Intake outcomes","Classification decisions","Historical archival"],headings
    window=author_card.locator(".connector-window-summary")
    assert window.locator("h5 .window-title").inner_text()=="Last live window"
    assert window.locator(".window-details").is_visible()
    assert "10 staged · 2 already processed" in window.locator(".window-overview").inner_text()
    page.evaluate("renderConnectors(connectorItems,true)")
    assert window.locator(".window-details").is_visible()
    page.evaluate("renderConnectors(connectorItems,true)")
    assert window.locator(".window-details").is_visible()
    # At the smaller desktop viewport both the combined usage metric and the collection
    # strip remain visible, and the monitoring and action layout stays within its card.
    page.set_viewport_size({"width":980,"height":780})
    overview_tab.click()
    assert facts.locator("dd").filter(has_text=re.compile(r"^664,311 / 13,514(?:Budget|$)")).is_visible()
    assert facts.locator("dt").count()==4
    assert facts.evaluate("(el)=>new Set([...el.children].map(child=>Math.round(child.getBoundingClientRect().top))).size===1")
    for selector in ("#connector-collection-status","#connector-classifier"):
        assert page.locator(selector).first.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    assert classifier_panel.locator(".count-strip").get_by_text("Archive",exact=True).is_visible()
    assert page.locator("#connector-scheduler-status .status-title").get_by_text("Active",exact=True).is_visible()
    page.set_viewport_size({"width":1280,"height":820})
    if os.environ.get("CAPTURE_TEST_SCREENSHOTS"):
        page.emulate_media(color_scheme="dark")
        page.locator("#connector-collection-status").screenshot(path=os.path.join(os.environ["CAPTURE_TEST_SCREENSHOTS"],"collection-strip.png"))
        classifier_panel.screenshot(path=os.path.join(os.environ["CAPTURE_TEST_SCREENSHOTS"],"classifier.png"))
    twitter_tab.click()
    page.set_viewport_size({"width":980,"height":780})
    for selector in (".connector-group > .card",".watched-author"):
        assert page.locator(selector).first.evaluate("(el)=>el.scrollWidth<=el.clientWidth+1")
    page.set_viewport_size({"width":1280,"height":820})
    if os.environ.get("CAPTURE_TEST_SCREENSHOTS"):
        author_card.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top-78)")
        author_card.screenshot(path=os.path.join(os.environ["CAPTURE_TEST_SCREENSHOTS"],"author-card.png"))
    assert page.locator("#connector-list>section>.connector-header-card>.panel-heading>.status-title .state-pill").first.is_visible()
    assert page.locator(".watched-author>.panel-heading>.status-title .state-pill").first.is_visible()
    assert page.locator(".connector-poll-status>.status-title .state-pill").first.is_hidden()
    assert page.get_by_role("heading",name="Monitored authors").is_visible()
    paused=page.locator(".paused-authors")
    assert paused.locator(":scope > h4").inner_text()=="Paused authors (2)"
    assert paused.locator(".watched-author").first.is_visible()
    page.evaluate("renderConnectors(connectorItems,true)")
    assert paused.locator(".watched-author").first.is_visible()
    target=page.locator('[data-author="https://x.com/Fixture7"]')
    target.wait_for()
    # A changed status response can arrive in the middle of a mobile swipe.
    # Leave the rendered cards in place, then anchor the same card on refresh
    # after scrolling settles, even when a card above it changes height.
    page.set_viewport_size({"width":390,"height":844})
    page.evaluate("""()=>{
      const originalCall=call,originalItems=connectorItems;
      const items=structuredClone(connectorItems);
      items[0].authors.find(author=>author.author_url.endsWith('/Fixture0')).monitoring_reason='New coverage detail. '.repeat(80);
      items[0].authors.find(author=>author.author_url.endsWith('/Fixture7')).monitoring_reason='Latest confirmed source status';
      call=(path,...args)=>path==='/api/v2/connectors/status'?
        new Promise(resolve=>{window.finishConnectorStatus=()=>resolve({items,classifier:connectorClassifier,scheduler:connectorScheduler});}):
        originalCall(path,...args);
      window.restoreConnectorStatus=()=>{call=originalCall;renderConnectors(originalItems,true);};
      window.connectorStatusInFlight=refreshConnectors({background:true});
    }""")
    target.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top-210)")
    mobile_top=target.evaluate("el=>el.getBoundingClientRect().top")
    mobile_y=page.evaluate("scrollY")
    assert mobile_y>0 and abs(mobile_top-210)<=2
    page.evaluate("""async()=>{
      window.dispatchEvent(new Event('touchmove'));
      finishConnectorStatus();await connectorStatusInFlight;
    }""")
    assert not target.get_by_text("Latest confirmed source status",exact=True).count()
    assert page.evaluate("scrollY")==mobile_y
    page.clock.run_for(400)
    page.evaluate("""async()=>{
      const refreshed=refreshConnectors({background:true});
      finishConnectorStatus();await refreshed;
    }""")
    assert target.get_by_text("Latest confirmed source status",exact=True).is_visible()
    assert abs(target.evaluate("el=>el.getBoundingClientRect().top")-mobile_top)<=2
    page.evaluate("restoreConnectorStatus()")
    page.set_viewport_size({"width":1280,"height":820})
    target.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top-112)")
    initial=target.evaluate("el=>el.getBoundingClientRect().top")
    assert initial>=100
    def unchanged():
        assert abs(target.evaluate("el=>el.getBoundingClientRect().top")-initial)<=2
    page.evaluate("()=>{connectorItems[0].live_polls=pollFixture;renderConnectors(connectorItems);}")
    unchanged()
    page.evaluate("()=>{connectorItems[0].live_polls=[];renderConnectors(connectorItems);}")
    unchanged()
    # Dismissal, expiry, and dismiss via Undo must not move the viewport.
    page.evaluate("field('status').textContent='Notification'")
    page.locator("#dismiss-status").click()
    unchanged()
    def fixture_undo(label):
        page.evaluate("label=>offerUndo(label,()=>{},{id:label,deadline:Date.now()+30000})",label)
    fixture_undo("Fixture undo")
    page.locator("#undo-latest").click()
    unchanged()
    fixture_undo("First action")
    page.clock.fast_forward(10000)
    fixture_undo("Second action")
    page.locator("#undo-count").click()
    assert page.locator("#undo-count").inner_text()=="2"
    page.clock.fast_forward(21000)
    assert page.locator("#undo-count").inner_text()=="1"
    assert "Second action" in page.locator("#undo-actions").inner_text()
    page.clock.fast_forward(10000)
    assert page.locator("#undo-dialog").is_hidden()
    assert page.locator("#undo-latest").is_disabled()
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
      },{id:key,deadline:Date.now()+30000});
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
    checks=editor.locator(".provider-checks label")
    assert checks.count()==4
    # The new select is taller than a checkbox. Compare the aligned control
    # centers rather than the old equal-height checkbox label tops.
    bounds=[checks.nth(i).bounding_box() for i in range(4)]
    centers=[b["y"]+b["height"]/2 for b in bounds]
    assert max(centers)-min(centers)<=2
    assert editor.get_by_label("Replies",exact=True).is_checked()
    assert editor.get_by_label("Reply criteria",exact=True).is_hidden()
    assert "Replies: Yes" in target.locator(".connector-author-policy").inner_text()
    assert target.get_by_role("button",name="Close editor",exact=True).is_enabled()
    target.get_by_role("button",name="Close editor",exact=True).click()
    editor.wait_for(state="detached")
    target.get_by_role("button",name="Edit",exact=True).click()
    editor.wait_for()
    editor.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top+150)")
    editor.get_by_role("button",name="Cancel",exact=True).evaluate("el=>el.click()")
    editor.wait_for(state="detached")
    button=target.get_by_role("button",name="Edit",exact=True)
    rect=button.bounding_box()
    assert rect and abs(rect["y"]-page.evaluate("visibleViewportTop()"))<2,rect
    # Audit uses the same real dashboard, read-only endpoint and compact
    # source/assessment presentation. Appending a page preserves reading position.
    page.evaluate("""()=>{
      activePage='staging-page';
      for(const p of document.querySelectorAll('.dashboard-page'))p.hidden=p.id!==activePage;
      window.scrollTo(0,0);
      window.auditRequests=[];
      call=async path=>{
        if(!path.startsWith('/api/v2/staging/classifier-audit?'))throw Error("Unexpected audit call: "+path);
        auditRequests.push(path);
        const q=new URLSearchParams(path.split('?')[1]),offset=Number(q.get("offset"));
        const items=Array.from({length:offset?1:4},(_,i)=>({
          actor:"fixture",request_id:"request-"+(offset+i),author_key:"fixture-author",
          authors:["Fixture Author"],title:"Research note",action:offset?"forwarded_review":i===0?"saved":"filtered",
          acted_at:"2026-12-15T10:00:00Z",source_url:"https://example.com/post",
          excerpt:"Fixture useful research.",preview_nodes:[["p",["Fixture ",["strong",["useful research"]],"."]]],
          rationale:"Synthetic decision rationale",truncated:false,
          delivery_allowed:true,delivery:offset?{delivered:1,pending:0,expired:0,cancelled:0}:null,
          proposed:{relevance:{label:"relevant",confidence:.99},archival_value:{label:i===0?"durable":"uncertain",confidence:.72},
            time_sensitivity:{label:"not_time_sensitive",confidence:.91}},
          effective:{relevance:{label:"relevant",confidence:.99},archival_value:{label:"uncertain",confidence:.72},
            time_sensitivity:{label:"not_time_sensitive",confidence:.91}}
        }));
        return {items,total:5,retention_days:14,days:q.get("days")||14,next_offset:offset?null:25};
      };
    }""")
    page.locator("#staging-page .reader-heading select").select_option("feed")
    page.get_by_role("button",name="Classifier audit",exact=True).click()
    page.locator("#results .stage-card").nth(3).wait_for()
    assert page.locator("#results .stage-card").count()==4
    assert page.locator("#results").get_by_text("Set aside",exact=True).first.get_attribute("data-tone")=="neutral"
    assert page.locator("#results .rendered-markdown strong").first.inner_text()=="useful research"
    assert page.locator("#results .stage-classification").first.inner_text().find("Synthetic decision rationale")>=0
    assert page.locator("#results .assessment-value").first.inner_text()=="99%"
    assert page.locator("#results .assessment-dimension").first.get_attribute("title").startswith("Relevant · 99% confidence")
    assert "Model proposed Durable; its confidence was below the threshold" in page.locator("#results .stage-card").nth(0).locator(".assessment-dimension").nth(1).get_attribute("title")
    assert "The model itself returned uncertain" in page.locator("#results .stage-card").nth(1).locator(".assessment-dimension").nth(1).get_attribute("title")
    assert page.locator("#staging-capacity").inner_text()=="Retained for 14 days"
    assert page.locator("#bulk").is_hidden()
    page.locator("#stage-filter-toggle[aria-expanded=false]").click()
    page.locator("#classifier-audit-days").select_option("1")
    page.wait_for_function("auditRequests.at(-1).includes('days=1')")
    assert page.locator("#stage-filter-options").is_visible()
    page.locator("#classifier-audit-outcome").select_option("saved_and_delivered")
    page.wait_for_function("auditRequests.at(-1).includes('outcome=saved_and_delivered')")
    page.locator("#classifier-audit-outcome").select_option("all")
    page.wait_for_function("auditRequests.at(-1).includes('outcome=all')")
    page.locator("#stage-sort").select_option("confidence_asc")
    page.wait_for_function("auditRequests.at(-1).includes('sort=confidence_asc') && !stageListBusy")
    assert page.locator("#stage-filter-toggle").get_attribute("aria-expanded")=="true"
    page.locator("#stage-filter-toggle").click()
    assert page.locator("#stage-filter-options").is_hidden()
    assert "stage-sort=confidence_asc" in page.evaluate("location.hash")
    anchor=page.locator("#results .stage-card").nth(2)
    anchor.evaluate("el=>window.scrollTo(0,window.scrollY+el.getBoundingClientRect().top-112)")
    y=anchor.evaluate("el=>el.getBoundingClientRect().top")
    # Infinite paging triggers when the sentinel nears the viewport.
    page.evaluate("window.scrollTo(0,document.scrollingElement.scrollHeight-window.innerHeight)")
    y=anchor.evaluate("el=>el.getBoundingClientRect().top")
    page.locator("#results .stage-card").nth(4).wait_for()
    assert abs(anchor.evaluate("el=>el.getBoundingClientRect().top")-y)<=2
    assert page.locator("#stage-sentinel").is_hidden()
    assert page.locator("#stage-match-count").inner_text()=="5 matching results"
    delivery=page.locator("#results .stage-card").last
    assert delivery.get_by_text("Delivered",exact=True).get_attribute("data-tone")=="info"
    archive_review=delivery.get_by_text("Archival review requested",exact=True)
    assert archive_review.get_attribute("data-tone")=="warn"
    assert "delivery is independent" in archive_review.get_attribute("title")
    assert not delivery.get_by_text("Review pending",exact=True).count()
    delivery.evaluate("row=>row.replaceWith(auditCard({...row.auditItem,archival_review_resolved:true}))")
    assert page.locator("#results").get_by_text("Archival review requested (resolved)",exact=True).get_attribute("data-tone")=="neutral"
    # A repeated exact audit receipt must not render twice, while two
    # judgments for a verified native identity remain independently visible.
    page.evaluate("""async()=>{
      const prior=call;
      call=async path=>{
        const response=await prior(path);
        if(new URLSearchParams(path.split("?")[1]).get("offset")==="0"){
          response.items[0].same_post_decisions=2;
          response.items[1].same_post_decisions=2;
          response.items[1].reused_from={actor:response.items[0].actor,request_id:response.items[0].request_id};
          response.items.push(response.items[0]);
        }
        return response;
      };
      await list(0,true);
      call=prior;
    }""")
    assert page.locator("#results .stage-card").count()==5
    assert page.locator("#results").get_by_text("2 decisions for this post",exact=False).count()==2
    assert page.locator("#results").get_by_text("Assessment reused",exact=False).count()==1
    page.evaluate("""()=>{
      const item={actor:"fixture",request_id:"struct",authors:["Focal"],title:"Tweet by @fixture",
        action:"saved",acted_at:"2026-12-15T10:00:00Z",delivery_allowed:true,excerpt:"",
        delivery:{delivered:1,pending:1,expired:0,cancelled:0},
        correction_options:[{action:"withdraw_irrelevant",binding:"f".repeat(64),pending:1},
          {action:"withdraw_ephemeral",binding:"e".repeat(64)}],
        tweet_preview:{author:"Focal",handle:"fixture",text:"Focal line\\nAnother line",
          published_at:"2026-12-15T09:00:00Z",url:"https://x.com/fixture/status/42",is_reply:true,
          reply_to:{post:{author:"Parent",handle:"parent",text:"Immediate parent",url:"https://x.com/parent/status/40"}},
          quote:{author:"Quoted",handle:"quoted",text:"Quoted text",url:"https://x.com/quoted/status/41"}},
        proposed:{relevance:{label:"relevant",confidence:.99},archival_value:{label:"durable",confidence:.99},
          time_sensitivity:{label:"not_time_sensitive",confidence:.99}},
        effective:{relevance:{label:"relevant",confidence:.99},archival_value:{label:"durable",confidence:.99},
          time_sensitivity:{label:"not_time_sensitive",confidence:.99}},rationale:"Fixture rationale"};
      window.auditFixture=item;window.correctionRequests=[];
      call=async(path,body)=>{
        if(!path.endsWith("/staging/classifier-audit/correct"))throw Error("Unexpected correction call: "+path);
        correctionRequests.push(body);
        return {action:body.action,labels:{relevance:"irrelevant"},cancelled_pending:1,corrected_at:"2026-12-15T12:00:00Z"};
      };
      field("results").replaceChildren(auditCard(item));
      window.scrollTo(0,0);
    }""")
    assert page.locator("#results .staged-reply-context").inner_text().find("Immediate parent")>=0
    assert page.locator("#results .staged-quote-context").inner_text().find("Quoted text")>=0
    assert page.locator("#results .source-title .state-pill").first.inner_text()=="Reply"
    focal=page.locator("#results .staged-tweet-preview > div").first
    stamp=focal.locator(".tweet-timestamp a")
    assert stamp.get_attribute("href")=="https://x.com/fixture/status/42"
    assert stamp.bounding_box()["y"]>focal.locator(".staged-tweet-text").bounding_box()["y"]
    assert not page.locator("#results").get_by_text("View original post",exact=True).count()
    assert not page.locator("#results").get_by_text("Tweet by @fixture",exact=True).count()
    irrelevant_label="Irrelevant — Remove from library & cancel pending delivery · Relevance feedback"
    ephemeral_label="Not worth archiving — Remove from library only · Archival feedback"
    feedback_label="Not worth archiving — Feedback only · Archival value"
    assert page.get_by_role("button",name=irrelevant_label,exact=True).is_visible()
    assert page.locator("#results").get_by_text("Saved",exact=True).get_attribute("data-tone")=="good"
    assert page.locator("#results").get_by_text("Delivered (1/2)",exact=True).get_attribute("data-tone")=="info"
    assert page.locator("#results").get_by_text("Delivery pending (1)",exact=True).is_visible()
    assert page.get_by_role("button",name=ephemeral_label,exact=True).is_visible()
    assert page.get_by_role("button",name=feedback_label,exact=True).count()==0
    assert "acknowledged deliveries cannot be recalled" in page.get_by_role("button",name=irrelevant_label,exact=True).get_attribute("title").lower()
    assert "preserve existing consumer delivery" in page.get_by_role("button",name=ephemeral_label,exact=True).get_attribute("title")
    page.locator("#results .audit-correction-actions").screenshot(path=".browser-runtime/audit-corrections.png")
    # Destructive correction has the same Undo window as staging/library.
    page.get_by_role("button",name=irrelevant_label,exact=True).click()
    page.locator("#undo-count").click()
    assert page.locator("#undo-actions").get_by_role("button",name="Undo").is_visible()
    page.locator("#undo-actions").get_by_role("button",name="Undo").click()
    assert page.evaluate("correctionRequests.length")==0
    page.get_by_role("button",name=irrelevant_label,exact=True).click()
    page.clock.fast_forward(31000)
    # Allow the asynchronous service response to finish before verifying.
    page.wait_for_function("correctionRequests.length===1")
    page.get_by_text("Corrected · Irrelevant · Removed from library · Pending delivery cancelled",exact=True).wait_for()
    assert page.locator("#results").get_by_role("button",name=irrelevant_label,exact=True).count()==0
    page.screenshot(path=".browser-runtime/audit.png",full_page=False)
    for action in ("save","archive_transient"):
        page.evaluate("""action=>field("results").replaceChildren(auditCard({...auditFixture,action:"forwarded",
          correction_options:[{action,binding:"c".repeat(64)}]}))""",action)
        assert page.get_by_role("button",name="Save",exact=True).is_visible()
        assert page.get_by_role("button",name="Save only",exact=True).count()==0
    # A saved post that has no offers must not imply an existing delivery is retracted.
    page.evaluate("""()=>field("results").replaceChildren(auditCard({...auditFixture,
      correction_options:[{action:"feedback_ephemeral",binding:"c".repeat(64)}]}))""")
    assert page.get_by_role("button",name=feedback_label,exact=True).is_visible()
    assert not errors,errors
    # The Inbox appends subsequent pages without replacing earlier cards or
    # losing selection. Use bounded metadata-only rows in a staged fixture.
    page.evaluate("""()=>{
      window.stagePageRequests=[];
      const entries=Array.from({length:31},(_,i)=>({
        candidate_id:i.toString(16).padStart(32,"0"),revision:1,state:"inbox",retrieval:"ready",
        created_at:"2026-12-15T10:00:00Z",tweet_preview:{author:"Fixture",handle:"fixture",text:"Post "+i},
        classifications:i<2?[{reason:i===0?"archive_all_bypasses_classifier":"classifier_disabled",proposed:null}]:[],
        outputs:[]}));
      call=async path=>{
        if(path.startsWith("/api/v2/staging?")){
          const p=new URLSearchParams(path.split("?")[1]),offset=Number(p.get("offset")||0),limit=Number(p.get("limit")||25);
          stagePageRequests.push(path);
          const ordered=p.get("sort")==="relevance_desc"?[...entries].reverse():entries;
          return {items:ordered.slice(offset,offset+limit),total:entries.length,unclassified_total:0,
            capacity:{items:51,max_items:100,bytes:0,max_bytes:1000,inbox_items:31,set_aside_items:13,transient_items:7,other_candidate_items:0,overflow_policy:"oldest-first"},
            next_offset:offset+limit<entries.length?offset+limit:null};
        }
        return entries.find(x=>x.candidate_id===path.split("/").at(-1));
      };
      stageApplied={query:"",author:"@fixture",kind:"tweet"};
      setStageView("inbox");window.scrollTo(0,0);return list();
    }""")
    assert page.locator("#results .stage-card").count()==25
    assert set(page.locator("#results .stage-classification").all_inner_texts())=={
        "Not classified · Source policy was Archive everything",
        "Not classified · Admission classifier was disabled for this collection",
    }
    assert page.locator("#stage-match-count").inner_text()=="31 matching results"
    capacity=page.locator("#staging-capacity")
    assert capacity.locator("dt").first.inner_text()=="Retained items"
    assert capacity.locator("dd").first.inner_text()=="51 / 100"
    assert "31 Inbox · 13 set aside · 7 delivery copies" in capacity.inner_text()
    assert "Evict Set aside first, then Inbox" in page.locator("#staging-capacity").inner_text()
    assert "sort=confidence_asc" in page.evaluate("stagePageRequests.at(-1)")
    if page.locator("#stage-filter-toggle[aria-expanded=false]").count():
        page.locator("#stage-filter-toggle").click()
    page.locator("#stage-sort").select_option("relevance_desc")
    page.wait_for_function("stagePageRequests.at(-1).includes('sort=relevance_desc') && !stageListBusy")
    assert page.locator("#results .stage-card").first.get_attribute("data-candidate")==format(30,"032x")
    keep=page.locator("#results .stage-card").first
    keep.locator("input[type=checkbox]").check()
    page.evaluate("window.firstStageNode=document.querySelector('#results .stage-card')")
    page.evaluate("window.scrollTo(0,document.scrollingElement.scrollHeight-window.innerHeight)")
    page.wait_for_function("document.querySelectorAll('#results .stage-card').length===31")
    assert page.evaluate("document.querySelector('#results .stage-card')===firstStageNode")
    assert keep.locator("input[type=checkbox]").is_checked()
    assert page.locator("#stage-sentinel").is_hidden()
    query=page.evaluate("new URLSearchParams(stagePageRequests.at(-1).split('?')[1]).get('query')")
    assert "type:tweet" in query and "from:@fixture" in query
    assert page.locator("#stage-filter-options").is_visible()
    assert "sort=relevance_desc" in page.evaluate("stagePageRequests.at(-1)")
    assert page.locator("#results .stage-card").last.get_attribute("data-candidate")==format(0,"032x")
    # Use a real origin so the browser's sessionStorage survives a real reload.
    staging=browser.new_page(viewport={"width":1280,"height":820})
    staging.clock.install()
    staging.route("**/*",lambda route:route.abort())
    staging.route("http://fixture.test/dashboard",lambda route:route.fulfill(status=200,content_type="text/html",body=html))
    staging.goto("http://fixture.test/dashboard")
    def prepare_staging():
        staging.add_style_tag(content=DASHBOARD_CSS)
        staging.evaluate("window.setInterval=()=>0")
        staging.add_script_tag(content=js)
        staging.evaluate("""()=>{
          selectedCollection='reference';browserSession={installation:'fixture'};
          field('login-brand').hidden=true;field('dashboard').hidden=false;activePage='staging-page';
          for(const p of document.querySelectorAll('.dashboard-page'))p.hidden=p.id!==activePage;
          document.querySelector("#staging-page .reader-heading select").value="feed";
          window.discardCalls=[];window.contextCalls=[];window.correctionCalls=[];window.otherCalls=[];window.classificationCalls=[];
          window.auditFixture={actor:"fixture",request_id:"audit-test",action:"saved",title:"Audit correction",
            excerpt:"Fixture",delivery_allowed:true,delivery:{delivered:1,pending:0,expired:0,cancelled:0},
            acted_at:"2026-12-15T10:00:00Z",proposed:{relevance:{label:"relevant",confidence:.99},
            archival_value:{label:"durable",confidence:.99},time_sensitivity:{label:"not_time_sensitive",confidence:.99}},
            effective:{relevance:{label:"relevant",confidence:.99},
            archival_value:{label:"durable",confidence:.99},time_sensitivity:{label:"not_time_sensitive",confidence:.99}},
            correction_options:[{action:"withdraw_irrelevant",binding:"e".repeat(64),pending:0},
              {action:"withdraw_ephemeral",binding:"f".repeat(64)}]};
          const items=["a","b","c"].map(ch=>({candidate_id:ch.repeat(32),revision:1,
            state:"inbox",retrieval:"ready",created_at:"2026-12-15T10:00:00Z",
            tweet_preview:{author:"Fixture "+ch,handle:"fixture"+ch,text:"Test post "+ch},
            outputs:[]}));
          window.fixtureItems=items;
          window.classificationBatchSize=2;window.holdClassification=true;window.classificationRemoves=false;
          let run=null,snapshot=[];
          const stagingVersion=()=>JSON.stringify(fixtureItems.map(i=>[i.candidate_id,i.revision,i.classified]));
          function advanceClassification(){
            const batch=snapshot.slice(run.processed,run.processed+classificationBatchSize);
            classificationCalls.push({items:batch,reclassify:run.reclassify});
            run.active=batch.map(item=>item.candidate_id);
            function finish(){
              run.classified+=batch.length;
              if(run.reclassify){
                run.dispositions.staged=run.classified;
              }else{
                run.dispositions.promoted=run.classified;
                fixtureItems=classificationRemoves?fixtureItems.filter(i=>!run.active.includes(i.candidate_id)):
                  fixtureItems.map(i=>run.active.includes(i.candidate_id)?{...i,classified:true}:i);
              }
              run.active=[];
              run.processed+=batch.length;
              if(run.processed===run.total){run.phase="completed";run.phase_at="2026-12-15T10:10:00.000Z";}
              else if(run.phase==="pausing")run.phase="paused";
              else advanceClassification();
            }
            if(holdClassification){
              holdClassification=false;
              window.releaseClassification=async()=>{finish();await refreshStageClassification();};
            }else finish();
          }
          call=async(path,body)=>{
            if(path.includes("/navigation-counts")){
              if(window.failNavCounts)throw Error("Simulated count refresh failure");
              const inbox=fixtureItems.filter(i=>i.state==="inbox").map(i=>i.candidate_id);
              const pending=body?.pending_discards;
              return {staging:inbox.length,library:0,staging_snapshot:body?.staging_view?stagingVersion():undefined,
                ...(pending?{pending_inbox:inbox.filter(id=>pending.includes(id))}:{})};
            }
            if(path.endsWith("/operations"))return {operations:{},recovery_required:false};
            if(path.endsWith("/staging/classification")){
              if(body){
                if(body.selected&&window.failSelection)throw Error("The selected items changed. Refresh Staging.");
                snapshot=body.selected??fixtureItems.filter(i=>i.state==="inbox"&&!i.forwarding_approved&&!!i.classified===body.reclassify&&
                  !body.exclude.includes(i.candidate_id)).map(({candidate_id,revision})=>({candidate_id,revision}));
                run={id:body.request_id,reclassify:body.reclassify,selected:!!body.selected,filters:body.filters,total:snapshot.length,
                  started_at:new Date().toISOString(),
                  phase:snapshot.length?"running":"completed",processed:0,classified:0,skipped:0,active:[],reasons:{},dispositions:{}};
                if(snapshot.length)advanceClassification();
              }
              return {run:structuredClone(run)};
            }
            if(path.endsWith("/staging/classification/results")){
              if(!window.historyFixture)return {runs:[]};
              const criteria={model:"codex",revision:3,system:"changed",collection:"same",
                thresholds:{relevance_positive:.8,relevance_negative:.85}};
              return {runs:[...(window.newerRun?[{...historyFixture,criteria,id:"newer"}]:[]),
                {...historyFixture,criteria},{...historyFixture,selected:false,id:"older",
                started_at:"2026-01-01T00:00:00Z",criteria:{...criteria,revision:2,system:"older"},
                processed:1,total:1,classified:1,skipped:0,dispositions:{staged:1}}]};
            }
            if(path.includes("/staging/classification/results?")){
              const params=new URLSearchParams(path.split("?")[1]);
              if(params.get("run_id")==="older")
                return {items:[{action:"staged",title:"Earlier sample",reason:"prior_review"}],total:1,next_offset:null};
              if(params.get("run_id")!==historyFixture.id)throw Error("Wrong run");
              if(window.resultsFail){resultsFail=false;throw Error("Fixture read failed");}
              const offset=Number(params.get("offset")),action=params.get("action");
              const previous={...auditFixture,rationale:"Original assessment."};
              const negative={relevance:{label:"irrelevant",confidence:.98}};
              const current={effective:negative,proposed:negative,rationale:"No useful evidence.",policy:{archive:"none"}};
              const entries=[{action:"filtered",title:"Filtered sample",excerpt:"Source excerpt",previous,current,
                  audit:{actor:"fixture",request_id:"filtered-id",action:"filtered",
                    correction_options:[{action:"save",binding:"b".repeat(64)}]}},
                {action:"staged",reason:"manual_approval",previous,current,tweet_preview:{author:"Writer",handle:"test",
                  text:"Focal reply",reply_to:{post:{author:"Parent",handle:"parent",text:"The original post"}}}},
                {action:"transient",title:"Forwarded sample",current:previous,
                  audit:{actor:"fixture",request_id:"forwarded-id",action:"forwarded",
                    delivery:{pending:1,expired:0,cancelled:0,delivered:0},
                    correction_options:[{action:"retract_irrelevant",pending:1,binding:"a".repeat(64)}]}},
                {action:"skipped",title:"Changed",reason:"candidate_changed",previous}];
              const matching=entries.filter(row=>action==="all"||action===row.action);
              return {items:matching.slice(offset,offset+2),total:matching.length,next_offset:matching.length>offset+2?offset+2:null};
            }
            if(path.endsWith("/staging/classification/actions")){
              if(body.action==="pause")run.phase=run.active.length?"pausing":"paused";
              if(body.action==="resume"){run.phase="running";advanceClassification();}
              if(body.action==="end")run.phase="ended";
              return {run:structuredClone(run)};
            }
            if(path.endsWith("/classifier-audit/correct")){
              correctionCalls.push(body);
              if(window.failAuditCorrection)throw Object.assign(Error("The correction target changed. Refresh Classifier audit and choose an available correction."),{code:"action_conflict"});
              if(body.action==="retract_irrelevant")return {action:body.action,cancelled_pending:1};
              return {action:body.action,labels:{relevance:"irrelevant"}};
            }
            if(path.includes("/classifier-audit?"))return {items:[auditFixture],total:1,retention_days:14,next_offset:null};
            if(path.startsWith("/api/v2/staging/suggestions"))return {authors:["@fixturea","@fixtureb","@fixturec"],kinds:["tweet","publication"],file_types:[".pdf"],available_kinds:["tweet"],available_file_types:[]};
            if(path.includes("/test-undo")){
              if(body.conflict)throw Object.assign(Error("The request could not be applied to the current workspace state."),{code:"workspace_conflict"});
              otherCalls.push(body);return {};
            }
            if(path.startsWith("/api/v2/staging?")){
              if(discardCalls.length)throw Error("Simulated list refresh failure");
              const params=new URLSearchParams(path.split("?")[1]);
              const offset=Number(params.get("offset")||0),limit=Number(params.get("limit")||25);
              const all=fixtureItems.map(i=>({...i,unclassified:i.state==="inbox"&&!i.classified&&!i.forwarding_approved,
                reclassifiable:i.state==="inbox"&&!!i.classified&&!i.forwarding_approved}));
              return {items:params.get("selection")==="1"?all:all.slice(offset,offset+limit),total:all.length,
                unclassified_total:all.filter(i=>i.unclassified).length,reclassifiable_total:all.filter(i=>i.reclassifiable).length,
                staging_snapshot:stagingVersion(),
                capacity:{items:fixtureItems.length,max_items:100,bytes:0,max_bytes:1000},next_offset:offset+limit<fixtureItems.length?offset+limit:null};
            }
            if(path.endsWith("/actions")){
              if(body.user_context){
                contextCalls.push(body);
                return {status:"delivery_approved",matched_subscriptions:1};
              }
              discardCalls.push(body);
              const id=path.split("/").at(-2);fixtureItems=fixtureItems.filter(i=>i.candidate_id!==id);
              return {status:"discarded"};
            }
            const id=path.split("/").at(-1);
            return fixtureItems.find(x=>x.candidate_id===id);
          };
          restorePendingActions();return Promise.all([refreshSearchSuggestions("stage",selectedCollection),list()]);
        }""")
    prepare_staging()
    all_matching=staging.get_by_role("checkbox",name="Select all matching",exact=True)
    staging.locator("#results .stage-card").first.get_by_role("button",name="Forward",exact=True).wait_for()
    review=staging.locator("#results .stage-card").first
    review.get_by_role("button",name="Add user context",exact=True).click()
    review.get_by_role("textbox",name="User context").fill("Test downstream notes")
    review.get_by_role("button",name="Hide user context",exact=True).click()
    review.get_by_role("button",name="Edit user context",exact=True).click()
    assert review.get_by_role("textbox",name="User context").input_value()=="Test downstream notes"
    review.get_by_role("button",name="Save",exact=True).click()
    assert staging.evaluate("discardCalls.length===0 && contextCalls.length===0")
    review.get_by_role("button",name="Forward",exact=True).click()
    staging.wait_for_function("contextCalls.length===1 && !stageActions.size")
    assert staging.evaluate("contextCalls[0].user_context")=="Test downstream notes"
    assert staging.evaluate("contextCalls[0].action")=="deliver"
    staging.evaluate("""async()=>{
      fixtureItems[0]={...fixtureItems[0],forwarding_approved:true,revision:2,archival_review_requested:true,
        delivery:{delivered:0,pending:1,expired:0,cancelled:0}};
      await list(0,true);
    }""")
    first_review=staging.locator("#results .stage-card").first
    first_review.get_by_text("Source details & evidence",exact=True).click()
    first_review.get_by_role("button",name="Discard",exact=True).wait_for()
    assert first_review.get_by_text("Delivery pending",exact=True).is_visible()
    assert first_review.get_by_text("Archival review requested",exact=True).is_visible()
    assert staging.locator("#stage-classify .nav-count").inner_text()=="2"
    staging.evaluate("""async()=>{
      fixtureItems[0]={...fixtureItems[0],delivery:{delivered:1,pending:0,expired:0,cancelled:0}};
      await list(0,true);
    }""")
    first_review.get_by_text("Delivered",exact=True).wait_for()
    assert not first_review.get_by_role("button",name="Forward",exact=True).count()
    assert not first_review.get_by_role("button",name="Save & forward",exact=True).count()
    assert not first_review.get_by_role("button",name="Add user context",exact=True).count()
    first_review.locator(".stage-select input").check()
    assert all_matching.evaluate("el=>el.indeterminate")
    assert staging.locator("#bulk").get_by_role("button",name="Discard selected",exact=True).is_visible()
    staging.get_by_role("button",name="Clear selection").click()
    staging.evaluate("""async()=>{
      fixtureItems[0]={...fixtureItems[0],forwarding_approved:false,revision:3,archival_review_requested:false,delivery:null};
      await list(0,true);
    }""")
    staging.locator("#results .stage-card").first.get_by_role("button",name="Forward",exact=True).wait_for()
    staging.locator("#stage-filter-toggle[aria-expanded=false]").click()
    search=staging.get_by_role("combobox",name="Search staging")
    search.fill("@fixturea")
    staging.get_by_role("option",name="@fixturea Author").click()
    for term in ("pdf","@fixturea","from:fixturea","-from:fixturea","from:-fixturea"):
        search.fill(term)
        assert not staging.get_by_role("listbox",name="Staging search suggestions").is_visible(), term
    search.fill("tweet")
    staging.get_by_role("option",name="Tweets Document type").click()
    assert staging.locator("#stage-match-count").inner_text()=="3 matching results"
    chips=staging.locator("#stage-facets")
    assert chips.bounding_box()["x"]<search.bounding_box()["x"]
    assert abs(chips.bounding_box()["y"]-search.bounding_box()["y"])<1
    staging.set_viewport_size({"width":320,"height":780})
    assert chips.bounding_box()["y"]+chips.bounding_box()["height"]<=search.bounding_box()["y"]
    staging.set_viewport_size({"width":1280,"height":820})
    staging.get_by_role("button",name="Remove author filter: @fixturea",exact=True).click()
    staging.wait_for_function("stageApplied.author===''")
    assert search.input_value()==""
    search.fill("from:fixturea")
    assert staging.get_by_role("option",name="@fixturea Author").is_visible()
    search.fill("")
    assert staging.locator("#staging-page .reader-heading").get_by_role("button",name="Select",exact=True).count()==0
    assert all_matching.evaluate("""el=>{
      const first=document.querySelector('#results .stage-select input').getBoundingClientRect();
      const master=el.getBoundingClientRect();
      return master.bottom<first.top && master.width===first.width && master.height===first.height;
    }""")
    all_matching.check()
    staging.wait_for_function("selectedStage.size===3")
    assert staging.locator("#bulk").get_by_text("3 selected",exact=True).is_visible()
    selected_retry=staging.locator("#bulk").get_by_role("button",name="Reclassify selected")
    assert selected_retry.count()==0
    layout=staging.get_by_role("combobox",name="Reading layout")
    layout.select_option("list")
    assert all_matching.is_checked()
    assert all_matching.evaluate("el=>el.closest('.desk-list')?.querySelector('.reader-rows')===el.closest('#stage-selection').nextElementSibling")
    assert staging.locator(".desk-list .desk-row input").first.is_checked()
    all_matching.uncheck()
    layout.select_option("feed")
    desktop=staging.viewport_size
    staging.set_viewport_size({"width":390,"height":844})
    assert all_matching.is_visible() and not all_matching.is_checked()
    assert all_matching.evaluate("el=>el.closest('#stage-selection').nextElementSibling.id==='results'")
    staging.set_viewport_size(desktop)
    assert staging.locator("#bulk").is_hidden()
    assert staging.locator("#stage-classify").is_visible()
    assert staging.locator("#stage-classify .nav-count").inner_text()=="3"
    staging.locator("#stage-classify").click()
    staging.wait_for_function("classificationCalls.length===1 && stageClassification?.phase==='running'")
    progress=staging.locator("#stage-classification-progress progress")
    assert progress.evaluate("el=>[el.value,el.max]")==[0,3]
    assert staging.locator("#stage-classify").inner_text()=="Pause reclassification"
    # The actual navigation dispatcher must remain usable during paid work.
    staging.locator('[data-panel="operations-page"]').click()
    assert staging.locator("#operations-page").is_visible()
    assert staging.evaluate("stageClassification?.phase") == "running"
    staging.locator('[data-panel="staging-page"]').click()
    assert staging.locator("#staging-page").is_visible()
    staging.locator("#stage-classify").click()
    assert staging.locator("#stage-classify").inner_text()=="Pausing…"
    staging.evaluate("releaseClassification()")
    staging.wait_for_function("stageClassification?.phase==='paused' && !stageListBusy")
    assert progress.evaluate("el=>[el.value,el.max]")==[2,3]
    assert staging.evaluate("classificationCalls.length")==1
    staging.get_by_role("button",name="Classifier audit",exact=True).click()
    assert all_matching.is_hidden()
    assert staging.locator("#stage-classification-progress").is_hidden()
    staging.get_by_role("button",name="Inbox",exact=True).click()
    assert staging.locator("#stage-classify").inner_text()=="Resume reclassification"
    staging.locator("#stage-classify").click()
    staging.wait_for_function("classificationCalls.length===2 && stageClassificationResult?.phase==='completed' && !stageListBusy")
    assert len(staging.evaluate("classificationCalls[0].items"))==2
    assert len(staging.evaluate("classificationCalls[1].items"))==1
    assert staging.evaluate("new Set(classificationCalls.flatMap(b=>b.items.map(i=>i.candidate_id))).size")==3
    staging.wait_for_function("field('status').textContent.includes('Inbox remaining (unfiltered): 3')")
    assert "Saved: 3" in staging.locator("#status").inner_text()
    assert staging.evaluate("statusTime.dateTime")=="2026-12-15T10:10:00.000Z"
    assert staging.evaluate("statusTime.textContent.startsWith('Completed ')")
    staging.evaluate("async()=>{await receiveStageClassification(null);await refreshStageClassification();}")
    assert staging.evaluate("statusTime.dateTime")=="2026-12-15T10:10:00.000Z"
    assert staging.evaluate("progressNotices.get('reclassification').time.dateTime===statusTime.dateTime")
    cards=staging.evaluate("""()=>["photo_only","article_body_unavailable","classifier_text_limit",
        "classifier_configuration_changed"].map((reason,index)=>{
      const root=document.createElement("div");
      classificationResultCard(root,{reason,action:index?"skipped":"filtered",current:{reason,proposed:null},
        tweet_preview:{author:"Fixture",handle:"fixture",url:"https://x.com/fixture/status/42",
          text:index?"Retained post":"",has_media:true}});
      return root.textContent;
    })""")
    assert all("@fixture" in text and "Assessment no longer available" not in text for text in cards)
    assert "Set aside" in cards[0] and "Picture-only" in cards[0]
    assert "X Article body unavailable" in cards[1]
    assert "Document text limit" in cards[2]
    assert "Retry with the current settings" in cards[3]
    assert staging.locator("#stage-classification-progress").is_hidden()
    assert staging.locator("#stage-classify").is_hidden()
    staging.get_by_role("button",name="Reclassify Inbox",exact=True).click()
    staging.wait_for_function("field('status').textContent.includes('Left in review: 3')")
    assert "3 classified · 0 skipped" in staging.locator("#status").inner_text()
    assert staging.evaluate("classificationCalls.slice(2).every(body=>body.reclassify)")
    assert sum(len(batch["items"]) for batch in staging.evaluate("classificationCalls.slice(2)"))==3
    # An explicit selection binds the checked revision, even in List layout.
    layout.select_option("list")
    staging.locator("#staging-page .desk-row input").nth(1).check()
    staging.evaluate("window.failSelection=true")
    selected_retry.click()
    staging.wait_for_function("field('status').textContent.includes('selected items changed')")
    assert staging.evaluate("selectedStage.size===1 && classificationCalls.length===4")
    staging.evaluate("failSelection=false;holdClassification=true")
    selected_retry.click()
    staging.wait_for_function("stageClassification?.selected && !stageClassificationSaving")
    assert staging.evaluate("classificationCalls.at(-1)")=={"reclassify":True,"items":[{"candidate_id":"b"*32,"revision":1}]}
    assert staging.locator("#bulk").is_hidden()
    assert "selected items" in staging.locator("#stage-classification-progress").inner_text()
    staging.evaluate("releaseClassification()")
    staging.evaluate("""async()=>{
      window.resultsFail=true;window.newerRun=true;
      window.historyFixture={...stageClassificationResult,total:4,processed:4,classified:3,
        skipped:1,dispositions:{staged:1,filtered:1,transient:1},reasons:{candidate_changed:1}};
      await receiveStageClassification(historyFixture);
    }""")
    history=staging.get_by_role("button",name="Reclassification results",exact=True)
    notice=staging.locator("#status .notice-link")
    assert notice.count()==1 and "Inbox remaining" in notice.inner_text()
    notice.click()
    results=staging.get_by_role("dialog",name="Reclassification results")
    results.get_by_text("Fixture read failed",exact=False).wait_for()
    assert results.get_by_role("combobox",name="Run",exact=True).input_value()==staging.evaluate("historyFixture.id")
    staging.evaluate("newerRun=false")
    assert "System prompt changed" in results.inner_text()
    assert "Settings revision 3" in results.inner_text()
    results.get_by_role("button",name="Retry",exact=True).click()
    rows=results.locator(".stage-card")
    rows.nth(1).wait_for()
    assert rows.first.locator(".assessment-value").all_inner_texts()==["99%","99%","1%","2%","Disabled","Disabled"]
    assert "Original assessment." in rows.first.inner_text() and "No useful evidence." in rows.first.inner_text()
    assert "The original post" in rows.nth(1).locator("blockquote").inner_text()
    assert "Source policy requires manual approval" in rows.nth(1).inner_text()
    position=results.locator(".classification-position")
    viewport=results.locator(".classification-results-list")
    heading=results.get_by_role("heading",name="Reclassification results")
    top=heading.bounding_box()["y"]
    assert position.inner_text()=="1 / 4"
    viewport.evaluate("el=>el.scrollTop=el.scrollHeight")
    rows.nth(3).wait_for()
    viewport.evaluate("""el=>el.scrollTop+=el.querySelectorAll('.stage-card')[1].getBoundingClientRect().top
                         -el.getBoundingClientRect().top""")
    results.get_by_text("2 / 4",exact=True).wait_for()
    viewport.evaluate("el=>el.scrollTop=el.scrollHeight")
    results.get_by_text("4 / 4",exact=True).wait_for()
    assert "Item changed or left the Inbox" in rows.nth(3).inner_text()
    assert heading.bounding_box()["y"]==top and results.evaluate("el=>el.scrollTop===0")
    assert rows.nth(3).get_by_role("button",name="Irrelevant").count()==0
    forwarded=rows.nth(2)
    retract=forwarded.get_by_role("button",name="Irrelevant — Cancel pending delivery")
    retract.click()
    forwarded.get_by_role("button",name="Undo",exact=True).click()
    assert staging.evaluate("readPendingActions().length===0 && correctionCalls.length===0")
    retract.click()
    staging.clock.fast_forward(31000)
    forwarded.get_by_text("Delivery cancelled",exact=True).wait_for()
    assert "Pending delivery cancelled" in forwarded.inner_text()
    assert staging.evaluate("correctionCalls")==[{"actor":"fixture","request_id":"forwarded-id",
        "action":"retract_irrelevant","binding":"a"*64}]
    viewport.evaluate("el=>el.scrollTop=0")
    results.get_by_text("1 / 4",exact=True).wait_for()
    assert heading.bounding_box()["y"]==top and rows.first.bounding_box()["y"]>=viewport.bounding_box()["y"]
    assert results.evaluate("el=>el.scrollHeight<=el.clientHeight")
    results.get_by_role("combobox",name="Outcome").select_option("filtered")
    assert rows.count()==1 and "Set aside" in rows.first.inner_text()
    assert position.inner_text()=="1 / 1"
    save=rows.first.get_by_role("button",name="Save",exact=True)
    staging.evaluate("window.failAuditCorrection=true")
    save.click()
    assert "The correction target changed" in rows.first.inner_text()
    staging.evaluate("failAuditCorrection=false")
    save.click()
    assert "Saved to library" in rows.first.inner_text() and "Original assessment." in rows.first.inner_text()
    assert "Originally set aside" in rows.first.inner_text() and "The correction target changed" not in rows.first.inner_text()
    assert staging.evaluate("correctionCalls.at(-1)")=={"actor":"fixture","request_id":"filtered-id",
        "action":"save","binding":"b"*64}
    staging.evaluate("correctionCalls=[]")
    staging.set_viewport_size({"width":375,"height":720})
    assert results.evaluate("el=>el.scrollWidth<=el.clientWidth")
    assert viewport.evaluate("el=>el.scrollWidth<=el.clientWidth && el.clientHeight>200")
    results.get_by_role("combobox",name="Run",exact=True).select_option("older")
    results.get_by_text("Earlier sample",exact=True).wait_for()
    assert results.get_by_role("combobox",name="Outcome").input_value()=="all"
    assert "Settings revision 2" in results.inner_text() and "Filtered sample" not in results.inner_text()
    staging.keyboard.press("Escape")
    results.wait_for(state="detached")
    staging.set_viewport_size({"width":1280,"height":820})
    staging.locator("#activity").click()
    staging.locator("#activity-log").get_by_role("button",name="Reclassification results").click()
    rows.first.wait_for()
    assert "Filtered sample" in rows.first.inner_text()
    staging.keyboard.press("Escape")
    results.wait_for(state="detached")
    # The active job is gone after restart. The registry still supplies history.
    staging.evaluate("showClassificationResults('pruned-run')")
    results.get_by_text("This run is no longer available.",exact=False).wait_for()
    assert rows.count()==0
    staging.keyboard.press("Escape")
    results.wait_for(state="detached")
    staging.evaluate("receiveStageClassification(null)")
    history.click()
    rows.first.wait_for()
    assert "Filtered sample" in rows.first.inner_text()
    staging.keyboard.press("Escape")
    results.wait_for(state="detached")
    staging.evaluate("window.historyFixture=null")
    history.click()
    results.get_by_text("No results yet.",exact=False).wait_for()
    assert results.get_by_role("combobox",name="Run",exact=True).is_hidden()
    staging.keyboard.press("Escape")
    results.wait_for(state="detached")
    layout.select_option("feed")
    # Select all matching spans pages. Keep unassessed and unchecked items out.
    staging.evaluate("""async()=>{
      window.smallInbox=fixtureItems;
      fixtureItems=Array.from({length:37},(_,i)=>({...smallInbox[1],classified:i!==1,candidate_id:(i+1).toString(16).padStart(32,"0")}));
      classificationCalls=[];await list();
    }""")
    assert staging.evaluate("stageCards.size < fixtureItems.length")
    all_matching.check()
    staging.locator("#results .stage-select input").first.uncheck()
    assert selected_retry.locator(".nav-count").inner_text()=="35"
    selected_retry.click()
    staging.wait_for_function("!stageClassificationSaving && classificationCalls.length>0")
    assert staging.evaluate("classificationCalls.flatMap(b=>b.items.map(i=>i.candidate_id))")==[format(i,"032x") for i in range(3,38)]
    assert staging.evaluate("[...selectedStage.keys()]")==[format(2,"032x")]
    staging.get_by_role("button",name="Clear selection").click()
    staging.evaluate("fixtureItems=smallInbox")
    # A shrinking Inbox must still auto-page and its global badge must
    # reconcile after each committed batch (without waiting for the timer).
    staging.evaluate("""async()=>{
      window.originalFixtureItems=fixtureItems;
      fixtureItems=Array.from({length:55},(_,i)=>({...originalFixtureItems[0],classified:false,candidate_id:(i+100).toString(16).padStart(32,"0")}));
      classificationCalls=[];classificationBatchSize=8;holdClassification=true;classificationRemoves=true;
      await list();await refreshNavigationCounts(true);
    }""")
    assert staging.locator("#staging-nav-count").inner_text()=="55"
    assert staging.locator("#stage-classify .nav-count").inner_text()=="55"
    assert staging.evaluate("stageCards.size < fixtureItems.length")
    all_matching.check()
    staging.wait_for_function("selectedStage.size===55")
    assert all_matching.is_checked()
    all_matching.uncheck()
    assert staging.locator("#bulk").is_hidden()
    staging.locator("#stage-classify").click()
    staging.wait_for_function("classificationCalls.length===1 && stageClassification?.phase==='running'")
    # Simulate an external disposition of five earlier rows while a paid
    # batch is in flight. Offset append must rebase the visible range.
    staging.evaluate("fixtureItems.splice(9,5)")
    staging.locator("#stage-sentinel").scroll_into_view_if_needed()
    staging.wait_for_function("stageTotal===50 && stageLoaded>=25 && !stageListBusy")
    staging.locator("#stage-sentinel").scroll_into_view_if_needed()
    staging.wait_for_function("stageLoaded===50 && !stageListBusy")
    assert staging.evaluate("[...stageCards.keys()].every((id,i)=>id===fixtureItems[i].candidate_id)")
    assert staging.evaluate("stageClassification?.phase") == "running"
    staging.locator("#stage-classify").click()
    staging.evaluate("releaseClassification()")
    staging.wait_for_function("stageClassification?.phase==='paused' && !stageListBusy && stageTotal===42")
    staging.wait_for_function("field('staging-nav-count').textContent==='42'")
    assert staging.locator("#stage-match-count").inner_text()=="42 matching results"
    assert staging.locator("#results .stage-card").count()==42
    assert progress.evaluate("el=>[el.value,el.max]")==[8,55]
    staging.get_by_role("button",name="End reclassification",exact=True).click()
    staging.evaluate("async()=>{fixtureItems=originalFixtureItems;await list();await refreshNavigationCounts(true);}")
    first=staging.locator('[data-candidate="'+"a"*32+'"]')
    second=staging.locator('[data-candidate="'+"b"*32+'"]')
    third=staging.locator('[data-candidate="'+"c"*32+'"]')
    badge=staging.locator("#staging-nav-count")
    assert badge.inner_text()=="3"
    # Mixed bulk discard projects only the candidate actually in Inbox.
    staging.evaluate("""async()=>{
      const aside={...fixtureItems[0],candidate_id:"d".repeat(32),state:"filtered"};
      fixtureItems.push(aside);await refreshNavigationCounts(true);
      queueStageDiscard([fixtureItems[0],aside]);
    }""")
    assert badge.inner_text()=="2"
    staging.evaluate("refreshNavigationCounts(true)")
    assert badge.inner_text()=="2"
    staging.locator("#undo-latest").click()
    assert badge.inner_text()=="3"
    staging.evaluate("fixtureItems=fixtureItems.filter(i=>i.state!=='filtered')")
    # If the classifier independently moves a pending item out of Inbox,
    # a refresh subtracts it only once and Undo does not resurrect its count.
    staging.evaluate("""async()=>{
      const extra={...fixtureItems[0],candidate_id:"e".repeat(32)};
      fixtureItems.push(extra);await refreshNavigationCounts(true);
      queueStageDiscard([extra]);
    }""")
    assert badge.inner_text()=="3"
    staging.evaluate("""async()=>{
      fixtureItems=fixtureItems.filter(i=>i.candidate_id!=="e".repeat(32));
      await refreshNavigationCounts(true);
    }""")
    assert badge.inner_text()=="3"
    staging.locator("#undo-latest").click()
    assert badge.inner_text()=="3"
    first.locator(".stage-details summary").click()
    first.get_by_role("button",name="Discard",exact=True).click()
    assert first.is_hidden()
    assert badge.inner_text()=="2"
    staging.evaluate("refreshNavigationCounts(true)")
    assert badge.inner_text()=="2"
    queued=staging.evaluate("readPendingActions()[0]")
    assert queued["data"]["requests"][0]["candidate_id"]=="a"*32
    staging.reload()
    prepare_staging()
    assert first.is_hidden()
    assert staging.evaluate("readPendingActions()[0]")==queued
    staging.wait_for_function("field('staging-nav-count').textContent==='2'")
    # Another operation must not silently swallow the Discard click.
    staging.evaluate("stageActions.add('c'.repeat(32))")
    second.locator(".stage-details summary").click()
    second.get_by_role("button",name="Discard",exact=True).click()
    assert second.is_hidden()
    assert badge.inner_text()=="1"
    staging.evaluate("stageActions.delete('c'.repeat(32))")
    # A reload and another action share the same non-overlapping control.
    assert staging.locator("#notification-dock").is_hidden()
    assert staging.locator("#undo-count").inner_text()=="2"
    third.locator(".stage-details summary").click()
    third.get_by_role("button",name="Discard",exact=True).click()
    assert third.is_hidden()
    assert badge.is_hidden()
    staging.locator("#undo-latest").click()
    assert third.is_visible()
    assert badge.inner_text()=="1"
    # Even if both the list and count refresh fail, confirmed discards
    # become part of the baseline instead of briefly reappearing.
    staging.evaluate("window.failNavCounts=true")
    staging.clock.fast_forward(31000)
    staging.wait_for_function("discardCalls.length===2 && readPendingActions().length===0")
    assert first.count()==0 and second.count()==0 and third.is_visible()
    assert badge.inner_text()=="1"
    staging.evaluate("async()=>{window.failNavCounts=false;await refreshNavigationCounts(true);}")
    assert badge.inner_text()=="1"
    assert staging.evaluate("discardCalls[0].request_id")==queued["data"]["requests"][0]["request_id"]
    # The audit correction and a generic request share the same durable queue.
    staging.get_by_role("button",name="Classifier audit",exact=True).click()
    staging.evaluate("""()=>queueRequest("Deleting fixture",["fixture:conflict"],"/api/v2/test-undo",{conflict:true},"staging-page","Deleted.")""")
    staging.clock.fast_forward(31000)
    staging.wait_for_function("field('status').textContent.includes('Open Staging') && readPendingActions().length===0")
    assert staging.locator("#status").inner_text().startswith("Deleting fixture · Not confirmed.")
    assert staging.locator("#results .audit-correction-actions button").count()==2
    assert staging.get_by_role("button",name="Irrelevant — Remove from library only · Relevance feedback",exact=True).is_visible()
    assert staging.get_by_role("button",name="Irrelevant — Remove from library & cancel pending delivery · Relevance feedback",exact=True).count()==0
    correction=staging.get_by_role("button",name="Not worth archiving — Remove from library only · Archival feedback",exact=True)
    staging.evaluate("window.failAuditCorrection=true")
    correction.click()
    staging.clock.fast_forward(31000)
    staging.wait_for_function("field('status').textContent.includes('Refresh Classifier audit') && readPendingActions().length===0")
    assert staging.locator("#status").inner_text()==(
        "Correcting classifier decision · Not worth archiving · Audit correction · Not confirmed. "
        "The correction target changed. Refresh Classifier audit and choose an available correction.")
    staging.evaluate("()=>{window.failAuditCorrection=false;correctionCalls=[];}")
    correction.click()
    staging.evaluate("""()=>queueRequest("Deleting fixture",["fixture:delete"],"/api/v2/test-undo",{digest:"exact"},"","Deleted.")""")
    staging.evaluate("""()=>queueRequest("Restored fixture",[],"/api/v2/test-undo",{revision:2},"","Undone.",{undo:true})""")
    jobs=staging.evaluate("readPendingActions()")
    staging.reload()
    prepare_staging()
    staging.get_by_role("button",name="Classifier audit",exact=True).click()
    staging.locator("#results .stage-card").wait_for(state="hidden")
    assert staging.evaluate("readPendingActions()")==jobs
    assert staging.locator("#undo-actions .undo-action").count()==3
    staging.locator("#undo-count").click()
    staging.locator("#undo-actions .undo-action").filter(has_text="Deleting fixture").get_by_role("button",name="Undo").click()
    staging.locator("#undo-count").click()
    staging.locator("#undo-actions .undo-action").filter(has_text="Restored fixture").get_by_role("button",name="Undo").click()
    staging.wait_for_function("otherCalls.length===1")
    assert staging.evaluate("otherCalls")==[{"revision":2}]
    staging.clock.fast_forward(31000)
    staging.wait_for_function("correctionCalls.length===1 && readPendingActions().length===0")
    assert staging.evaluate("correctionCalls[0].binding")=="f"*64
    assert staging.get_by_text("Corrected · Not worth archiving · Removed from library; delivery unchanged",exact=True).is_visible()
    # The shared card overflow uses receipt bindings, not tweet attribution.
    # Its only mutation is a fenced prospective connector configuration.
    staging.evaluate("""fixture=>{
      window.sourceStatus={items:fixture.items,classifier:fixture.classifier,kinds:fixture.kinds,scheduler:{}};
      const x=sourceStatus.items[0],author=x.authors[0];
      const target={generation:x.generation,kind:"twitter",author_key:author.author_url.toLowerCase()};
      author.acceptance={accepted:4,discovered:15,by_post_type:{post:{accepted:3,discovered:5},reply:{accepted:1,discovered:10}}};
      window.sourceTarget=target;window.sourceWrites=[];
      const originalCall=call;
      call=async(path,body)=>{
        if(path.endsWith("/connectors/status")||path.endsWith("/api/v2/connectors"))return structuredClone(sourceStatus);
        if(path.endsWith("/connectors/configure")){
          const i=sourceStatus.items.find(i=>i.definition.kind===body.definition.kind);
          if(body.revision!==editableConnectorRevision(i))throw Error("Connector revision changed");
          sourceWrites.push(structuredClone(body));
          if(i.pending_configuration)i.pending_configuration={definition:structuredClone(body.definition),revision:body.revision+1};
          else {i.definition=structuredClone(body.definition);i.revision++;}
          return structuredClone(i);
        }
        return originalCall(path,body);
      };
      window.preferenceCard={candidate_id:"f".repeat(32),revision:1,state:"inbox",retrieval:"ready",
        tweet_preview:{author:"An unrelated displayed author",handle:"wrong",text:"Original post"},
        preference_sources:[target]};
      field("results").replaceChildren(stageCard(preferenceCard).row);
      window.scrollTo(0,0);
    }""",fixture)
    trigger=staging.get_by_role("button",name="Source preferences",exact=True)
    menu=staging.locator(".source-preference-popover")
    trigger.click()
    menu.get_by_text("@Fixture0",exact=True).wait_for()
    assert menu.get_by_text("Admission classifier is off for this collection.",exact=False).is_visible()
    assert menu.get_by_text("1 / 10 (10%)",exact=True).is_visible()
    assert menu.get_by_role("button",name="Use selective replies",exact=True).count()==0
    assert menu.get_by_role("button",name="Use normal replies",exact=True).count()==0
    assert menu.get_by_role("button",name="Disable replies",exact=True).is_enabled()
    rect=menu.bounding_box()
    assert rect and rect["x"]>=0 and rect["y"]>=0 and rect["x"]+rect["width"]<=1280 and rect["y"]+rect["height"]<=820,rect
    menu.get_by_role("button",name="Archive relevant material worth keeping long-term",exact=True).click()
    staging.wait_for_function("sourceWrites.length===1 && readPendingActions().length===0")
    assert staging.evaluate("sourceWrites[0].definition.settings.accounts[0].policy.archive")=="relevant_and_durable"
    assert staging.evaluate("sourceWrites[0].definition.settings.accounts[1]")==fixture["items"][0]["definition"]["settings"]["accounts"][1]
    assert trigger.is_visible()
    trigger.click()
    menu.get_by_role("button",name="Use normal replies",exact=True).wait_for()
    menu.get_by_role("button",name="Pause author",exact=True).click()
    staging.wait_for_function("sourceWrites.length===2 && readPendingActions().length===0")
    assert staging.evaluate("sourceWrites[1].definition.settings.accounts[0].enabled")==False
    # Reverse an ordinary preference directly, without an Undo job; preserve unrelated edits.
    staging.evaluate("sourceStatus.items[0].definition.settings.accounts[1].monitoring_reason='Other author edited';sourceStatus.items[0].revision++")
    trigger.click()
    menu.get_by_role("button",name="Resume author",exact=True).click()
    staging.wait_for_function("sourceWrites.length===3")
    assert staging.evaluate("sourceWrites[2].definition.settings.accounts[0].policy.archive")=="relevant_and_durable"
    assert staging.evaluate("sourceWrites[2].definition.settings.accounts[0].enabled")==True
    assert staging.evaluate("sourceWrites[2].definition.settings.accounts[1].monitoring_reason")=="Other author edited"
    # Pending configuration is the mutable revision, not the runtime's
    # frozen policy; polling-window locks still protect discovery.
    staging.evaluate("""()=>{
      const i=sourceStatus.items[0];
      i.authors[0].window_begin="2026-12-15T10:00:00Z";
      i.pending_configuration={revision:i.revision+1,definition:structuredClone(i.definition)};
      i.pending_configuration.definition.settings.accounts[0].policy={archive:"none"};
    }""")
    trigger.click()
    menu.get_by_text("Configuration queued",exact=True).wait_for()
    assert menu.get_by_role("button",name="Disable replies",exact=True).is_disabled()
    assert menu.get_by_role("button",name="Use normal replies",exact=True).is_enabled()
    assert menu.get_by_role("button",name="Pause author",exact=True).is_enabled()
    menu.get_by_role("button",name="Disable automatic delivery",exact=True).click()
    staging.wait_for_function("sourceWrites.length===4")
    assert staging.evaluate("sourceWrites[3].definition.settings.accounts[0].policy.archive")=="none"
    assert staging.evaluate("sourceWrites[3].definition.settings.accounts[0].policy.delivery_enabled")==False
    # A menu opened before a concurrent edit does not apply stale toggles.
    trigger.click()
    menu.get_by_role("button",name="Enable automatic delivery",exact=True).wait_for()
    staging.evaluate("sourceStatus.items[0].pending_configuration.definition.settings.accounts[0].policy.delivery_enabled=true;sourceStatus.items[0].pending_configuration.revision++")
    menu.get_by_role("button",name="Enable automatic delivery",exact=True).click()
    staging.wait_for_function("field('status').textContent.includes('Source preferences changed')")
    assert staging.evaluate("sourceWrites.length")==4
    # The audit card shares the same menu; a multi-source candidate requires
    # choosing the intended source. Feed-wide actions never expose X toggles.
    staging.evaluate("""()=>{
      sourceStatus.items.push({generation:"rss-fixture",revision:1,id:"reference-rss",
        definition:{kind:"rss",settings:{feeds:[{endpoint:"https://example.com/feed",author_overrides:{},author_policies:{}}]}}});
      const rss={generation:"rss-fixture",kind:"rss",author_key:null,source_key:"https://example.com/feed"};
      field("results").replaceChildren(auditCard({...auditFixture,preference_sources:[sourceTarget,rss]}));
    }""")
    trigger.click()
    chooser=menu.get_by_label("Monitored source",exact=True)
    assert chooser.input_value()==""
    assert menu.get_by_role("button",name="Pause author",exact=True).count()==0
    chooser.select_option("1")
    assert menu.get_by_text("Entire RSS feed · Manual approval",exact=True).is_visible()
    assert menu.get_by_role("button",name="Disable replies",exact=True).count()==0
    assert menu.get_by_role("button",name="Pause author",exact=True).count()==0
    assert menu.get_by_role("button",name="Feed statistics & settings",exact=True).is_visible()
    staging.keyboard.press("Escape")
    menu.wait_for(state="detached")
    assert trigger.get_attribute("aria-expanded")=="false"
    # Manually captured content must not infer a watched author from its text.
    staging.evaluate("field('results').replaceChildren(stageCard({...preferenceCard,tweet_preview:{author:'Fixture0',handle:'Fixture0',text:'Manual'},preference_sources:[]}).row)")
    assert trigger.count()==0
    # Jump straight to the source in the connector panel, even when paused.
    staging.evaluate("""()=>{
      sourceStatus.items=sourceStatus.items.filter(i=>i.definition.kind==="twitter");
      sourceStatus.items[0].authors[0].enabled=false;
      field("results").replaceChildren(stageCard(preferenceCard).row);
    }""")
    trigger.click()
    menu.get_by_role("button",name="Author statistics & settings",exact=True).click()
    target=staging.locator('[data-author="https://x.com/Fixture0"]')
    target.wait_for()
    assert target.get_by_role("button",name="Edit",exact=True).is_visible()
    assert target.evaluate("el=>el.contains(document.activeElement)")
    # RSS uses the same provider tab, paused group and inline editors.
    page=browser.new_page(viewport={"width":1280,"height":820})
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.route("**/*",lambda route:route.abort())
    page.route("http://fixture.test/dashboard",lambda route:route.fulfill(status=200,content_type="text/html",body=html))
    page.goto("http://fixture.test/dashboard")
    page.add_style_tag(content=DASHBOARD_CSS)
    page.evaluate("window.setInterval=()=>0")
    page.add_script_tag(content=js)
    page.evaluate("""([items,fixture])=>{
      selectedCollection='reference';browserSession={installation:'fixture'};
      field('login-brand').hidden=true;field('dashboard').hidden=false;
      activePage='connectors-page';
      for(const p of document.querySelectorAll('.dashboard-page'))p.hidden=p.id!==activePage;
      connectorKinds=fixture.kinds;connectorClassifier=fixture.classifier;
      renderConnectors(items,true);
    }""",[[rss,reddit,pubmed],fixture])
    assert page.locator(".connector-poll-status + .connector-live-polls.card").count()==3
    for tab in ("Reddit","PubMed","RSS"):
        page.get_by_role("tab",name=tab,exact=True).click()
        page.locator('.connector-group:visible [data-provider-view="telemetry"]').click()
        assert page.locator(".connector-live-polls:visible").count()==1
        if tab!="PubMed":page.locator('.connector-group:visible [data-provider-view="details"]').click()
    first=page.locator('[data-author="https://first.example.org/feed"]')
    second=page.locator('[data-author="https://second.example.org/feed"]')
    assert first.get_by_role("heading",name="first.example.org",exact=True).is_visible()
    assert second.is_visible()
    assert second.get_by_role("button",name="Resume feed").is_visible()
    first.get_by_role("button",name="Edit",exact=True).click()
    assert first.get_by_label("Feed URL",exact=True).input_value()=="https://first.example.org/feed"
    assert first.get_by_label("Feed URL",exact=True).is_disabled()
    assert first.get_by_label("Acquisition",exact=True).is_visible()
    first.get_by_role("button",name="Cancel",exact=True).click()
    page.get_by_role("button",name="Add feed",exact=True).first.click()
    assert page.get_by_label("Feed URL",exact=True).is_editable()
    assert page.get_by_label("Initial collection",exact=True).input_value()=="from_now"
    page.get_by_role("button",name="Cancel",exact=True).click()
    assert not errors,errors
    browser.close()
print("Browser viewport regression passed.")
