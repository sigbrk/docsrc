// Real dashboard integration, with disposable local service state and fixture text.
const { chromium } = require("playwright");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn, spawnSync } = require("node:child_process");
const assert = require("node:assert/strict");

// Playwright waitForFunction uses string evaluation rejected by the app CSP.
// Poll in Node, with direct page.evaluate only for reading fixture state.
async function waitUntil(check, description, timeout=30000) {
  const deadline=Date.now()+timeout;
  while(Date.now()<deadline){
    if(await check())return;
    await new Promise(resolve=>setTimeout(resolve,50));
  }
  throw Error("Timed out: "+description);
}

async function openQueueFilters(page,prefix) {
  const trigger=page.locator(`#${prefix}-filter-toggle`);
  const layout=()=>trigger.evaluate(button=>{
    const row=button.closest(".queue-search"), origin=row.getBoundingClientRect();
    return [row.querySelector("input"),row.querySelector("button[type=submit]"),button].map(control=>{
      const {x,y,width,height}=control.getBoundingClientRect();
      return [x-origin.x,y-origin.y,width,height];
    });
  });
  const closed=await layout();
  await trigger.click();
  await page.locator(`#${prefix}-filter-options`).waitFor({state:"visible"});
  assert.deepEqual(await layout(),closed);
  assert.equal(closed[0][1],closed[1][1]);
  assert.ok(closed[2][1]>=closed[0][1]+closed[0][3]);
  assert.equal(closed[0][3],closed[2][3]);
  return trigger;
}

async function assertDashboardHistory(page) {
  const navigation=page.getByRole("navigation",{name:"Dashboard sections"});
  const choose=name=>navigation.getByRole("button",{name,exact:true}).click();
  const view=name=>page.locator("#"+name+"-page").waitFor();
  const tags=page.getByRole("group",{name:"Library views"}).getByRole("button",{name:"Tags",exact:true});
  await choose("Capture");
  await choose("Library");
  await tags.click();
  await choose("Staging");
  await page.goBack();
  await view("library");
  assert.equal(await tags.getAttribute("aria-pressed"),"true");
  await page.goBack();
  await page.locator("#library-filters").waitFor();
  await page.goBack();
  await view("capture");
  await page.goForward();
  await page.locator("#library-filters").waitFor();
  await page.goForward();
  await page.locator("#library-tag-browser").waitFor();
  await page.goForward();
  await view("staging");
  await choose("Overview");

  await page.keyboard.press("c");
  const directory=page.locator("#site-navigation-list");
  const selected=directory.getByRole("option",{selected:true});
  await selected.getByText("Overview",{exact:true}).waitFor();
  await page.keyboard.press("h");
  await selected.getByText("reference",{exact:true}).waitFor();
  await page.keyboard.press("l");
  await selected.getByText("Overview",{exact:true}).waitFor();
  for(let i=0;i<3;i++)await page.keyboard.press("j");
  await selected.getByText("Library",{exact:true}).waitFor();
  await page.keyboard.press("l");
  await selected.getByText("Documents",{exact:true}).waitFor();
  await page.keyboard.press("j");
  await page.keyboard.press("Enter");
  await view("library");
  assert.equal(new URLSearchParams(new URL(page.url()).hash.slice(1)).get("library"),"bookmarks");
  await choose("Overview");
}

async function assertDashboardPosition(page,{source=false}={}){
  const nav=page.getByRole("navigation",{name:"Dashboard sections"});
  const choose=name=>nav.getByRole("button",{name,exact:true}).click();
  const settled=()=>waitUntil(()=>page.evaluate(()=>dashboardVisit===null),"dashboard navigation has restored its view");
  const recovery=page.locator('[data-scroll-key="overview-recovery"]');
  await recovery.locator("summary").click();
  await recovery.evaluate(el=>el.scrollIntoView({block:"start",behavior:"instant"}));
  const scroll=await page.evaluate(()=>window.scrollY);
  assert.ok(scroll>150);
  await choose("Settings");await settled();
  await settingsTab(page,"Credentials");
  const credential=page.locator("#credentials details").first();
  await credential.locator("summary").click();
  await choose("Overview");await settled();
  assert.equal(await recovery.evaluate(el=>el.open),true);
  assert.ok(Math.abs(await page.evaluate(()=>window.scrollY)-scroll)<3,"sidebar navigation restores the overview scroll position");
  await page.goBack();await settled();
  assert.equal(await page.locator("#settings-tabs").getByRole("button",{name:"Credentials"}).getAttribute("aria-pressed"),"true");
  assert.equal(await credential.evaluate(el=>el.open),true,"settings disclosure survives fresh server data");
  await page.goForward();await settled();
  assert.ok(Math.abs(await page.evaluate(()=>window.scrollY)-scroll)<3,"history restores the same overview position");
  await choose("Settings");await settled();
  assert.equal(await page.locator("#settings-tabs").getByRole("button",{name:"Credentials"}).getAttribute("aria-pressed"),"true");
  await settingsTab(page,"General");
  if(source){
    await choose("Connectors");await settled();
    const rss=page.getByRole("tab",{name:"RSS",exact:true});
    await rss.click();
    const group=page.locator('#connector-list > [data-connector-kind="rss"]');
    await group.locator(".source-open").click();
    const dialog=page.getByRole("dialog",{name:"Source details",exact:true});
    await dialog.waitFor();
    await page.goBack();await settled();
    await dialog.waitFor({state:"hidden"});
    await page.goForward();await settled();
    await dialog.waitFor();
    assert.equal(await rss.getAttribute("aria-selected"),"true");
    await page.keyboard.press("Escape");await dialog.waitFor({state:"hidden"});
    await providerView(group,"telemetry");
    await choose("Settings");await settled();
    await choose("Connectors");await settled();
    assert.equal(await rss.getAttribute("aria-selected"),"true");
    assert.equal(await group.locator('[data-provider-view="telemetry"]').getAttribute("aria-pressed"),"true");
  }
  await choose("Overview");await settled();
  if(source){
    const desktop=page.viewportSize();
    await page.setViewportSize({width:390,height:780});
    try{
      await recovery.evaluate(el=>el.scrollIntoView({block:"start",behavior:"instant"}));
      const mobileScroll=await page.evaluate(()=>window.scrollY);
      await page.locator('#dashboard-shortcuts [data-shortcut="library-page"]').click();await settled();
      await page.goBack();await settled();
      assert.ok(Math.abs(await page.evaluate(()=>window.scrollY)-mobileScroll)<3,"mobile history restores the overview position");
    }finally{await page.setViewportSize(desktop);}
  }
  if(await recovery.evaluate(el=>el.open))await recovery.locator("summary").click();
  await page.evaluate(()=>window.scrollTo({top:0,behavior:"instant"}));
}

async function holdConnectorCatalogue(page){
  const path="**/collections/reference/connectors";
  let release,requests=0;
  const gate=new Promise(resolve=>{release=resolve;});
  await page.route(path,async route=>{requests++;await gate;await route.continue();});
  return {release,requests:()=>requests,unroute:()=>page.unroute(path)};
}

async function assertConnectorCache(page,catalogue){
  const choose=name=>page.getByRole("button",{name,exact:true}).click();
  const connectors=page.locator("#connectors-page"),scheduler=page.locator("#connector-scheduler-status");
  const reliability=page.locator("#connector-collection-status");
  const statusPath="**/collections/reference/connectors/status";
  let releaseStatus,failStatus=false;
  const gate=new Promise(resolve=>{releaseStatus=resolve;});
  await page.route(statusPath,async route=>{
    await gate;
    if(failStatus)return route.fulfill({status:503,json:{detail:"Fixture unavailable"}});
    const response=await route.fetch(),data=await response.json();
    data.scheduler={last_check:new Date().toISOString(),error_code:"fixture"};
    await route.fulfill({response,json:data});
  });
  try{
    await waitUntil(()=>catalogue.requests()===1,"connector catalogue preloads from Overview");
    await choose("Connectors");
    await connectors.getByText("Loading connector catalogue…",{exact:true}).waitFor();
    assert.equal(await connectors.getByRole("button",{name:"New connector",exact:true}).isDisabled(),true);
    assert.equal(await page.locator("#connector-editor select").count(),0);
    assert.equal(catalogue.requests(),1,"entry joins the in-flight preload");
    catalogue.release();
    await page.locator("#connector-new:enabled").waitFor();
    const title=reliability.getByRole("heading",{name:"Collection reliability"});
    await reliability.getByRole("button",{name:"Lifetime",exact:true}).waitFor();
    const heading=await title.elementHandle();
    const schedulerTitle=await scheduler.getByRole("heading",{name:"Scheduler"}).elementHandle();
    await choose("Overview");
    await page.goBack();
    assert.equal(await title.evaluate((el,previous)=>el===previous,heading),true);
    assert.equal(await scheduler.getByRole("heading",{name:"Scheduler"}).evaluate((el,previous)=>el===previous,schedulerTitle),true);
    assert.equal(catalogue.requests(),1,"history traversal retains the hydrated view");
    releaseStatus();
    await scheduler.getByText("Check failed",{exact:true}).waitFor();
    failStatus=true;
    await scheduler.getByText("Status unavailable",{exact:true}).waitFor();
    assert.equal(await reliability.isVisible(),true,"a failed update retains the last confirmed data");
    assert.equal(catalogue.requests(),1);
  }finally{
    catalogue.release();releaseStatus();
    await catalogue.unroute();await page.unroute(statusPath);
  }
  await choose("Overview");
}

async function assertSettingsTextareas(page){
  await page.getByRole("button",{name:"Connectors",exact:true}).click();
  const panel=page.locator("#connector-classifier");
  await panel.getByRole("button",{name:"Classifier settings",exact:true}).click();
  const reveal=panel.getByRole("button",{name:"Edit shared criteria for selective overrides"});
  if(await reveal.isVisible())await reveal.click();
  const rubric=panel.getByRole("textbox",{name:"Relevance boundaries",exact:true});
  const viewport=page.viewportSize();
  const size=()=>rubric.evaluate(el=>({height:el.clientHeight,content:el.scrollHeight}));
  await page.evaluate(()=>document.fonts.ready);
  await rubric.fill("");
  const empty=await size();
  await rubric.fill("Include first-hand reporting and evidence on the monitored topic. ".repeat(15));
  const desktop=await size();
  assert.ok(desktop.height>empty.height&&desktop.content<=desktop.height+1);
  await page.setViewportSize({width:390,height:840});
  const phone=await size();
  assert.ok(phone.height>desktop.height&&phone.content<=phone.height+1);
  await page.setViewportSize(viewport);
  await rubric.fill("");
  assert.deepEqual(await size(),empty);
  await panel.getByRole("button",{name:"Cancel",exact:true}).click();
  await page.getByRole("button",{name:"Overview",exact:true}).click();
}

async function assertCardGrid(grid,rowSizes){
  const {width,cards}=await grid.evaluate(el=>{
    const bounds=el.getBoundingClientRect();
    return {width:bounds.width,cards:[...el.children].filter(card=>!card.hidden).map(card=>{
      const {left,right,top,bottom}=card.getBoundingClientRect();
      return {left:left-bounds.left,right:right-bounds.left,top,bottom};
    })};
  });
  assert.equal(cards.length,rowSizes.reduce((count,size)=>count+size,0));
  let previousBottom=-Infinity;
  for(const size of rowSizes){
    const row=cards.splice(0,size),head=row[0];
    assert.ok(Math.abs(head.left)<1 && Math.abs(row.at(-1).right-width)<1,"The row fills the grid width");
    assert.ok(head.top>=previousBottom,"Rows follow reading order");
    for(const card of row){
      assert.ok(Math.abs(card.top-head.top)<1 && Math.abs(card.bottom-head.bottom)<1,"Cards share row edges");
    }
    if(size===2)assert.ok(row[1].left>head.right,"Paired cards are side by side");
    previousBottom=head.bottom;
  }
}

async function assertDashboardCardGrids(page){
  const overview=page.locator("#overview > .overview-grid");
  const settings=page.locator("#settings-page > .settings-grid");
  await assertCardGrid(overview.first(),[1]);
  await assertCardGrid(overview.last(),[2]);
  await page.getByRole("button",{name:"Settings",exact:true}).click();
  await assertCardGrid(settings,[2,2,1]);
  await settingsTab(page,"Staging");
  await assertCardGrid(settings,[1]);
  await settingsTab(page,"Storage");
  const storageHeadings=settings.locator(":scope > .card:visible > h4");
  const storageOrder=["Share Library with Git","Server transfers","Open notes in Obsidian","Installation"];
  assert.deepEqual(await storageHeadings.allTextContents(),storageOrder);
  await assertCardGrid(settings,[2,2]);
  await page.getByRole("button",{name:"Overview",exact:true}).click();
  const desktop=page.viewportSize();
  await page.setViewportSize({width:390,height:844});
  try{
    await assertCardGrid(overview.first(),[1]);
    await assertCardGrid(overview.last(),[1,1]);
    await page.evaluate(()=>showPage("settings-page",{tab:"General"}));
    await assertCardGrid(settings,[1,1,1,1,1]);
    await settingsTab(page,"Storage");
    assert.deepEqual(await storageHeadings.allTextContents(),storageOrder);
    await assertCardGrid(settings,[1,1,1,1]);
  }finally{await page.setViewportSize(desktop);}
  await page.getByRole("button",{name:"Overview",exact:true}).click();
}

async function assertLibraryWebsiteFilters(page) {
  const suggestions="**/collections/reference/library/suggestions";
  await page.route(suggestions,route=>route.fulfill({json:{authors:["Fixture Writer","Other Writer"],author_aliases:{"Fixture Writer":["Example byline"]},
    platforms:{youtube:"youtube.com",substack:"substack.com"},tags:["economics","economics/credit"],
    websites:[{value:"youtube.com",label:"YouTube",aliases:["youtu.be"]},
      {value:"substack.com",label:"Substack",aliases:["letters.example.net"]}]}}));
  const search=page.getByRole("combobox",{name:"Search library",exact:true});
  const options=page.getByRole("listbox",{name:"Library search suggestions"});
  const advanced=page.getByRole("combobox",{name:"Website",exact:true});
  const chip=(name)=>page.getByRole("button",{name:"Remove website filter: "+name,exact:true});
  const requestFor=website=>page.waitForRequest(request=>request.url().endsWith("/library/search")&&(website?request.postDataJSON()?.query?.includes("site:"+website):!request.postDataJSON()?.query?.includes("site:")));
  try{
    await page.getByRole("button",{name:"Library",exact:true}).click();
    await page.getByRole("button",{name:"Documents",exact:true}).click();
    await search.fill("from:Fixt");
    await options.getByRole("option",{name:"Fixture Writer Author",exact:true}).waitFor();
    await search.press("Tab");
    await page.getByRole("button",{name:"Remove author filter: Fixture Writer",exact:true}).waitFor();
    for(const text of ["from:Writer","-author:Writer","Writer"]){
      await search.fill(text);
      assert.deepEqual(await options.getByRole("option").allTextContents(),["Other WriterAuthor"]);
    }
    await search.fill("Example byline");
    assert.equal(await options.isVisible(),false);
    await search.fill("credit");
    await options.getByRole("option",{name:"economics/credit Tag",exact:true}).click();
    await page.getByRole("button",{name:"Remove tag filter: economics/credit",exact:true}).waitFor();
    await search.fill("youtu.be");
    await options.getByRole("option",{name:/YouTube.*youtu\.be.*Website/}).waitFor();
    let request=requestFor("youtube.com");
    await search.press("ArrowDown");
    await search.press("Enter");
    const combined=(await request).postDataJSON();
    assert.equal(combined.query,'from:"Fixture Writer" tag:economics/credit site:youtube.com');
    await chip("YouTube").waitFor();
    for(const text of ["site:youtu.be","-site:youtube","platform:you","-tag:credit","in:staging"]){
      await search.fill(text);
      assert.equal(await options.isVisible(),false,text);
    }
    await search.fill("-tag:econ");
    assert.equal(await options.isVisible(),false);
    await search.fill("");
    await openQueueFilters(page,"library");
    assert.equal(await advanced.inputValue(),"YouTube");
    await advanced.fill("youtu.be");
    assert.equal(await page.locator("#library-website-suggestions").isVisible(),false);

    await advanced.fill("letters.example.net");
    await page.getByRole("listbox",{name:"Website suggestions"}).getByRole("option",{name:/Substack/}).waitFor();
    request=requestFor("substack.com");
    await advanced.press("Tab");
    await request;
    await chip("Substack").waitFor();
    assert.equal(await advanced.isVisible(),true);
    assert.equal(await advanced.inputValue(),"Substack");
    request=requestFor("");
    await chip("Substack").click();
    await request;
    assert.equal(await page.locator("#library-website").inputValue(),"");
    assert.equal(await advanced.isVisible(),true);
    await page.goBack();
    await chip("Substack").waitFor();
    await openQueueFilters(page,"library");
    assert.equal(await advanced.inputValue(),"Substack");
    request=requestFor("");
    await page.getByRole("button",{name:"Clear website",exact:true}).click();
    await request;
    await chip("Substack").waitFor({state:"hidden"});
    await page.getByRole("button",{name:"Clear filters",exact:true}).click();
    assert.equal(await advanced.isVisible(),true);
    const reposts=page.locator("#library-reposts");
    const matches=page.waitForResponse(r=>r.url().endsWith("/library/search")&&r.request().postDataJSON()?.query?.includes("is:repost"));
    await reposts.selectOption("only");
    assert.equal((await matches).status(),200);
    assert.equal(await reposts.isVisible(),true);
    await page.locator("#library-filter-toggle").click();
    await advanced.waitFor({state:"hidden"});
    await page.getByRole("button",{name:"Clear filters",exact:true}).click();
    assert.equal(await reposts.inputValue(),"");
    const captureSort=page.waitForResponse(r=>r.url().endsWith("/library/search")&&
      r.request().postDataJSON().query==="sort:captured-newest");
    await search.fill("sort:captured-new");
    await search.press("Tab");
    assert.equal((await captureSort).status(),200);
    assert.equal(await page.locator("#library-sort").inputValue(),"captured-newest");
    await page.getByRole("button",{name:"Clear filters",exact:true}).click();
    const incremental=[];
    const track=request=>{if(request.url().endsWith("/library/search"))incremental.push(request.postDataJSON().query);};
    page.on("request",track);
    await search.pressSequentially("from:Fixture",{delay:25});
    await options.getByRole("option",{name:"Fixture Writer Author",exact:true}).waitFor();
    assert.deepEqual(incremental,[]);
    page.off("request",track);
    const applied=page.waitForResponse(r=>r.url().endsWith("/library/search")&&
      r.request().postDataJSON().query==='from:"Fixture Writer" -from:other indexed:false sort:oldest');
    for(const text of ["until:2y since:","since:today until:yesterday","from:\"Fixture Writer\" from:Fixt"]){
      await search.fill(text);
      assert.equal(await options.isVisible(),false,text);
    }
    await search.fill('from:"Fixture Writer" -from:other indexed:false sort:oldest ');
    assert.equal((await applied).status(),200);
    for(const text of ["indexed:","sort:","-indexed:","sor","from:Fixt","-from:Fixt"]){
      await search.fill(text);
      assert.equal(await options.isVisible(),false,text);
    }
    await search.fill("");
    await page.getByRole("button",{name:"Edit indexed:false",exact:true}).click();
    await search.fill("indexed:");
    assert.deepEqual(await options.getByRole("option").allTextContents(),["trueindexed"]);
    await search.fill("indexed:true");
    const edited=page.waitForResponse(r=>r.url().endsWith("/library/search")&&
      r.request().postDataJSON().query?.includes("indexed:true"));
    await search.press("Enter");
    assert.equal((await edited).status(),200);
    await search.press("Control+a");
    assert.equal(await search.inputValue(),'from:"Fixture Writer" -from:other indexed:true sort:oldest');
    await search.press("Escape");
    await page.getByRole("button",{name:"Save search",exact:true}).click();
    const dialog=page.locator("#desk-dialog");
    await dialog.locator("input").fill("Stacked filters");
    await dialog.getByRole("button",{name:"Save search",exact:true}).click();
    const saved=page.locator("#pins").getByRole("button",{name:"Stacked filters",exact:true});
    await saved.waitFor();
    await page.getByRole("button",{name:"Clear filters",exact:true}).click();
    await page.reload();
    await saved.click();
    await page.getByRole("button",{name:"Edit indexed:true",exact:true}).waitFor();
    await page.getByRole("button",{name:"Edit -from:other",exact:true}).waitFor();
    await page.getByRole("button",{name:"Clear filters",exact:true}).click();
    const staging=page.waitForResponse(r=>r.url().includes("/staging?")&&
      new URL(r.url()).searchParams.get("query")==="from:alice tag:news sort:oldest");
    await search.fill("in:inbox from:alice tag:news sort:oldest");
    await search.press("Enter");
    assert.equal((await staging).status(),200);
    await page.getByRole("button",{name:"Edit tag:news",exact:true}).click();
    await page.locator("#stage-keyword").press("Escape");
    await page.getByRole("button",{name:"Edit tag:news",exact:true}).waitFor();
    await page.locator("#stage-clear-filters").click();
    const stageInput=page.locator("#stage-keyword");
    for(const text of ["-sort:","indexed:","-sor","since:"]){
      await stageInput.fill(text);
      assert.equal(await page.locator("#stage-suggestions").isVisible(),false,text);
    }
    await stageInput.fill("sort:");
    await stageInput.press("Tab");
    await stageInput.press("Tab");
    await stageInput.press("Shift+Tab");
    assert.equal(await stageInput.getAttribute("aria-activedescendant"),"stage-suggestions-0");
    await stageInput.press("Tab");
    await stageInput.press("Enter");
    await page.getByRole("button",{name:"Edit sort:oldest",exact:true}).waitFor();
    await page.locator("#stage-clear-filters").click();
    await page.locator("#pins").getByRole("button",{name:"Manage Stacked filters",exact:true}).click();
    await dialog.getByRole("button",{name:"Delete search",exact:true}).click();
    await saved.waitFor({state:"hidden"});
  }finally{
    await page.unroute(suggestions);
    await page.getByRole("button",{name:"Overview",exact:true}).click();
  }
}

async function assertShortcutSettings(page){
  const nav=page.getByRole("navigation",{name:"Dashboard sections"});
  await nav.getByRole("button",{name:"Settings",exact:true}).click();
  await settingsTab(page,"Shortcuts");
  const editor=page.locator(".shortcut-settings-card"),next=editor.getByRole("textbox",{name:"Next item",exact:true});
  assert.equal(await next.inputValue(),"Down");
  await next.press("ArrowUp");
  await editor.getByRole("status").filter({hasText:"already assigned to Previous item"}).waitFor();
  assert.equal(await next.inputValue(),"Down");
  await next.press("Shift+n");
  assert.equal(await next.inputValue(),"Shift+n");
  await editor.getByRole("button",{name:"Clear Previous item",exact:true}).click();
  const previous=editor.getByRole("textbox",{name:"Previous item",exact:true});
  assert.equal(await previous.inputValue(),"");
  await editor.getByRole("textbox",{name:"Show keyboard shortcuts",exact:true}).press("Shift+h");
  await page.reload();
  await next.waitFor();
  assert.equal(await next.inputValue(),"Shift+n");
  assert.equal(await previous.inputValue(),"");
  await page.locator("#settings-page h2").focus();
  await page.keyboard.press("Shift+h");
  const help=page.getByRole("dialog",{name:"Keyboard shortcuts",exact:true});
  await help.getByText("Shift+n",{exact:true}).waitFor();
  await help.getByRole("button",{name:"Edit shortcuts",exact:true}).click();
  await editor.getByRole("button",{name:"Restore default shortcuts",exact:true}).click();
  assert.equal(await next.inputValue(),"Down");
  assert.equal(await previous.inputValue(),"Up");
  await nav.getByRole("button",{name:"Overview",exact:true}).click();
}

async function assertRapidActivityPeriods(page){
  const nav=page.getByRole("navigation",{name:"Dashboard sections"});
  for(const [section,panel,endpoint,initial,refresh] of [
    ["Overview",'[data-scroll-key="overview-intake"]',"overview","24h",()=>overview()],
    ["Connectors","#connector-collection-status","connectors/activity","Lifetime",()=>refreshConnectorActivity(true)],
    ["Indexing","#index-activity","index/activity","24h",()=>refreshIndexActivity(true)],
  ]){
    if(section!=="Overview")await nav.getByRole("button",{name:section,exact:true}).click();
    const card=page.locator(panel),periods=card.getByRole("group",{name:"Activity period"});
    const pick=name=>periods.getByRole("button",{name,exact:true});
    await pick(initial).waitFor();
    const path="**/collections/reference/"+endpoint+"?days=*";
    if(section==="Overview"){
      await page.route(path,async route=>{
        const response=await route.fetch(),data=await response.json();
        for(const pulse of Object.values(data.periods))
          Object.assign(pulse.buckets[0],{discovered:125,accepted:85,acknowledged:18,indexed:40});
        await route.fulfill({response,json:data});
      });
      await page.evaluate(refresh);
      await card.locator(".overview-chart-column").first().waitFor();
      await page.unroute(path);
    }
    let release,started,count=0;
    const gate=new Promise(resolve=>{release=resolve;}),requested=new Promise(resolve=>{started=resolve;});
    await page.route(path,async route=>{
      count++;started();
      await gate;await route.continue();
    });
    let pending;
    try{
      // Hold the background refresh throughout the switches. Both the button
      // and the plotted bucket count must update before any response returns.
      pending=page.evaluate(refresh);
      await requested;
      for(const [label,slots] of [["7d",7],["30d",30],["24h",24],...(section==="Indexing"?[]:[["Lifetime",0]])]){
        const result=await pick(label).evaluate((control,selector)=>{
          const started=performance.now();control.click();
          return new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>{
            const card=document.querySelector(selector);
            resolve({
              ms:performance.now()-started,
              slots:card.querySelectorAll(".overview-chart-column").length,
              selected:card.querySelector('.period-choice[aria-pressed="true"]').textContent
            });
          })));
        },panel);
        assert.equal(result.selected,label);
        assert.equal(result.slots,slots);
        console.log(section+" "+label+" click to redraw: "+Math.round(result.ms)+" ms");
      }
      assert.equal(count,1,"period switches require no separate requests");
      release();
      await pending;
      assert.equal(await card.locator('.period-choice[aria-pressed="true"]').textContent(),section==="Indexing"?"24h":"Lifetime");
      await pick(initial).click();
    }finally{
      release();await pending;await page.unroute(path);
    }
  }
  await nav.getByRole("button",{name:"Overview",exact:true}).click();
}

async function assertForwardReader(page){
  assert.deepEqual(await page.evaluate(()=>{
    const now=Date.parse("2026-01-02T00:00:00Z"),day=now-86400000;
    return [shortDate(day+1,now),shortDate(day,now)===absoluteDate(day),compactTime(day,now)===absoluteDate(day),
      dateStamp("2026-01-01"),dateStamp("2025-12"),dateStamp("2025")];
  }),["23 h 59 min ago",true,true,"2026-01-01","2025-12","2025"]);
  const ids=["a","b","c","d"].map(char=>char.repeat(32));
  const [first,second,third,forwarded]=ids;
  const staging="**/collections/reference/staging";
  const librarySearch="**/collections/reference/library/search";
  const requests=[],hooks=[];
  const gate=()=>{let release;const promise=new Promise(resolve=>{release=resolve;});hooks.push(release);return {promise,release};};
  const nextPage=gate(),firstForward=gate(),secondForward=gate(),thirdForward=gate();
  const approved=new Set();
  const published=new Date(Date.now()-5400000).toISOString();
  const item=id=>({candidate_id:id,revision:1,state:"inbox",retrieval:"unacquired",output_count:0,
    forwarding_approved:id===forwarded,
    input:{locator:"https://x.com/fixture/status/"+(ids.indexOf(id)+1),profile:"tweet"},
    tweet_preview:{author:"Fixture "+(ids.indexOf(id)+1),handle:"fixture",text:"A retained post for the reader.",published_at:published,
      url:"https://x.com/fixture/status/"+(ids.indexOf(id)+1),media_mode:"none"}});
  const routes=[staging+"?*",...ids.map(id=>staging+"/"+id),...ids.slice(0,3).map(id=>staging+"/"+id+"/actions")];
  const nav=page.getByRole("navigation",{name:"Dashboard sections"});
  const stage=page.locator("#staging-page");
  const desktop=page.viewportSize();
  const active=()=>stage.locator(".stage-card.current-item").getAttribute("data-candidate");
  const strip=stage.locator(".desk-bar").getByRole("progressbar",{name:"Forwarding staged items"});
  try{
    await page.route(routes[0],async route=>{
      const next=Number(new URL(route.request().url()).searchParams.get("offset"))>0;
      if(next)await nextPage.promise;
      return route.fulfill({json:{items:(next?[third,forwarded]:[first,second]).filter(id=>!approved.has(id)).map(item),
        total:4-approved.size,next_offset:next?null:25,capacity:{items:4,max_items:100,bytes:100,max_bytes:10000,
          overflow_policy:"oldest-first"}}});
    });
    for(const id of ids)await page.route(staging+"/"+id,route=>route.fulfill({json:item(id)}));
    for(const [id,pending] of [[first,firstForward],[second,secondForward],[third,thirdForward]]){
      await page.route(staging+"/"+id+"/actions",async route=>{
        const body=route.request().postDataJSON();
        assert.equal(body.action,"deliver");assert.equal(body.revision,1);
        requests.push(id);await pending.promise;
        if(id===second)return route.fulfill({status:503,json:{detail:"Fixture forwarding failed"}});
        approved.add(id);
        return route.fulfill({json:{status:"delivery_approved",matched_subscriptions:1,revision:2}});
      });
    }
    await nav.getByRole("button",{name:"Staging",exact:true}).click();
    const mode=stage.getByLabel("Reading layout");
    await mode.selectOption("split");
    const row=id=>stage.locator('.stage-card[data-candidate="'+id+'"]');
    const forward=row(first).getByRole("button",{name:"Forward",exact:true});
    await forward.waitFor();
    assert.equal(await forward.textContent(),"Forward");
    const stageTime=stage.locator(".desk-row .item-meta time").first();
    assert.equal(await stageTime.textContent(),"1 h 30 min ago");
    assert.equal(await stageTime.getAttribute("datetime"),published);
    assert.ok(await stageTime.getAttribute("title"));
    assert.equal(await forward.locator("kbd").getAttribute("data-key"),"Shift+f");
    await stage.locator(".reader-heading h2").focus();
    await page.keyboard.press("Space");
    assert.equal(await stage.getAttribute("data-reading"),"focus","Space enters fullscreen from the normal reader");
    await page.keyboard.press("Space");
    assert.equal(await stage.getAttribute("data-reading"),"split");
    await page.keyboard.press("j");
    assert.equal(await active(),first,"Vimium can keep plain j/k");
    await page.keyboard.press("ArrowDown");
    assert.equal(await active(),second);
    await page.keyboard.press("ArrowUp");
    assert.equal(await active(),first);
    await page.keyboard.press("Shift+f");
    await waitUntil(()=>requests.length===1,"first forward is in flight");
    assert.equal(await active(),second,"the reader advances before forwarding responds");
    await strip.waitFor();
    assert.equal(await strip.getAttribute("value"),null);
    assert.equal(await page.locator("#undo-home #undo-controls").count(),1);
    await row(second).getByRole("button",{name:"Forward",exact:true}).waitFor();
    await page.keyboard.press("Shift+f");
    await waitUntil(()=>requests.length===2,"second forward starts independently");
    nextPage.release();
    await waitUntil(async()=>await active()===third,"reader advances when the next batch arrives");
    secondForward.release();
    await page.locator("#status").filter({hasText:"Fixture forwarding failed"}).waitFor();
    assert.equal(await active(),third,"an earlier failure leaves the current reader item in place");
    await strip.waitFor();
    await page.locator("#dismiss-status").click();
    firstForward.release();
    await strip.waitFor({state:"hidden"});
    await row(first).waitFor({state:"detached"});
    assert.equal(await active(),third);
    await page.keyboard.press("ArrowDown");
    await row(forwarded).getByRole("button",{name:"Set aside",exact:true}).waitFor();
    assert.equal(await row(forwarded).getByRole("button",{name:"Don't save",exact:true}).count(),0);
    await mode.selectOption("feed");
    await row(forwarded).getByRole("checkbox").check();
    await stage.locator("#bulk").getByText("1 selected",{exact:true}).waitFor();
    assert.equal(await stage.locator("#bulk").getByRole("button",{name:/Don't save|Forward selected/}).count(),0);
    await stage.getByRole("button",{name:"Clear selection",exact:true}).click();
    await row(third).getByRole("button",{name:"Forward",exact:true}).click();
    await waitUntil(()=>requests.length===3,"forward from the feed is in flight");
    const postStrip=row(forwarded).locator(".stage-card-header").getByRole("progressbar",{name:"Forwarding staged items"});
    await postStrip.waitFor();
    assert.equal(await active(),forwarded);
    thirdForward.release();
    await postStrip.waitFor({state:"hidden"});
    await row(third).waitFor({state:"detached"});

    await page.route(librarySearch,route=>route.fulfill({json:{items:[{
      source_id:first,version_id:second,kind:"document",version_count:1,
      date_key:published.slice(0,10),
      metadata:{title:"Fullscreen Library fixture",authors:["Fixture"],tags:[],published_at:published},
      preview:{nodes:[["p",["Retained document"]]],truncated:false}
    }],total:1,next_offset:null,unindexed:0}}));
    await nav.getByRole("button",{name:"Library",exact:true}).click();
    const library=page.locator("#library-page");
    await library.getByLabel("Reading layout").selectOption("split");
    await page.setViewportSize({width:390,height:790});
    await waitUntil(async()=>await library.getAttribute("data-reading")==="list","mobile Library starts with its list");
    const libraryTime=library.locator(".desk-row .item-meta a time").first();
    assert.equal(await libraryTime.textContent(),"1 h 30 min ago");
    assert.equal(await libraryTime.getAttribute("datetime"),published);
    assert.equal(await libraryTime.evaluate(t=>t.parentElement.getAttribute("aria-label")),"Filter by date "+published.slice(0,10));
    await library.locator(".reader-heading h2").focus();
    await page.keyboard.press("Space");
    assert.equal(await library.getAttribute("data-reading"),"focus");
    await page.keyboard.press("Space");
    assert.equal(await library.getAttribute("data-reading"),"list");
    const search=page.locator("#library-keyword");
    await search.fill("Fixture");await search.press("Space");
    assert.equal(await search.inputValue(),"Fixture ");
    assert.equal(await library.getAttribute("data-reading"),"list");
    await search.fill("");
  }finally{
    for(const release of hooks)release();
    for(const pattern of routes)await page.unroute(pattern);
    await page.unroute(librarySearch);
    await page.setViewportSize(desktop);
    await nav.getByRole("button",{name:"Overview",exact:true}).click();
  }
}

async function assertIndependentStagingActions(page) {
  const first="a".repeat(32),second="b".repeat(32);
  const staging="**/collections/reference/staging";
  const paths=[staging+"?*",staging+"/"+first,staging+"/"+second,staging+"/"+second+"/actions",
    staging+"/classification"];
  let started=false,settled=false,acquired=false,run=null;
  const item=(id,ready=false)=>({candidate_id:id,revision:ready?2:1,state:"inbox",
    retrieval:ready?"ready":"unacquired",unclassified:id===first&&!settled,reclassifiable:id===second,
    input:{locator:"https://example.org/"+(id===first?"classifying":"unrelated"),profile:"website"}});
  try {
    await page.route(paths[0],route=>route.fulfill({json:{items:[item(first),item(second,acquired)],
      total:2,unclassified_total:settled?0:1,reclassifiable_total:1,next_offset:null,
      capacity:{items:2,max_items:1000,bytes:10000,max_bytes:10000,overflow_policy:"oldest-first",
        backpressure:true,capacity_reasons:["collection_bytes"]}}}));
    await page.route(paths[1],route=>route.fulfill({json:item(first)}));
    await page.route(paths[2],route=>route.fulfill({json:item(second,acquired)}));
    await page.route(paths[3],route=>{
      assert.equal(route.request().postDataJSON().action,"acquire");
      acquired=true;
      return route.fulfill({json:{status:"staged",revision:2,retrieval:"ready"}});
    });
    await page.route(paths[4],route=>{
      if(route.request().method()==="POST"){
        const body=route.request().postDataJSON();
        if(body.reclassify){
          assert.deepEqual(body.selected,[{candidate_id:second,revision:1}]);
          assert.ok(!("filters" in body)&&!("exclude" in body));
          run={id:body.request_id,phase:"completed",total:1,processed:1,classified:1,skipped:0,
            active:[],reasons:{},dispositions:{staged:1},reclassify:true,selected:true,error:null};
          return route.fulfill({json:{run}});
        }
        assert.equal(body.reclassify,false);
        run={id:body.request_id,phase:"running",total:1,processed:0,classified:0,skipped:0,filters:body.filters,
          active:[first],reasons:{},dispositions:{},reclassify:false,error:null};
        started=true;
      }
      return route.fulfill({json:{run}});
    });
    await page.locator('#dashboard-nav [data-panel="staging-page"]').click();
    await page.locator("#staging-page .reader-heading select").selectOption("feed");
    const row=id=>page.locator('.stage-card[data-candidate="'+id+'"]');
    await row(second).getByRole("button",{name:"Acquire content",exact:true}).waitFor();
    const desktop=page.viewportSize();
    for(const width of [1080,390,320]){
      await page.setViewportSize({width,height:850});
      const tools=page.locator("#filters .queue-search");
      const [bounds,query,submit,count,classify,reclassify]=await Promise.all([
        tools,tools.locator("input"),tools.locator("button[type=submit]"),page.locator("#stage-match-count"),
        page.locator("#stage-classify"),page.locator("#stage-reclassify")
      ].map(control=>control.boundingBox()));
      assert.equal(query.x,bounds.x);
      assert.equal(submit.x+submit.width,bounds.x+bounds.width);
      assert.ok(count.y>=query.y+query.height);
      assert.ok(count.x+count.width<=classify.x||count.y+count.height<=classify.y);
      assert.ok(classify.x+classify.width<=reclassify.x||classify.y+classify.height<=reclassify.y);
      assert.ok(await tools.evaluate(el=>el.scrollWidth<=el.clientWidth));
    }
    await page.setViewportSize(desktop);
    const filters=await openQueueFilters(page,"stage");
    const capacity=page.locator("#staging-capacity");
    await capacity.getByText("Collection storage limit reached").waitFor();
    assert.equal(await capacity.locator("dd").first().innerText(),"2 / 1,000");
    const apply=await page.locator("#stage-filter-options button[type=submit]").boundingBox();
    assert.ok((await capacity.boundingBox()).y>=apply.y+apply.height);
    await filters.click();
    await row(second).getByRole("checkbox").check();
    await page.getByRole("button",{name:"Reclassify selected",exact:true}).click();
    await waitUntil(()=>run?.selected,"reclassification scoped to the checked revision");
    await page.locator("#bulk").waitFor({state:"hidden"});
    await page.locator("#stage-classify").click();
    await waitUntil(()=>started,"classifier request is in flight");
    await waitUntil(()=>row(first).locator("footer").evaluate(el=>el.inert),"classifying row is locked");
    await row(second).getByRole("checkbox").check();
    await row(second).getByRole("button",{name:"Acquire content",exact:true}).click();
    await waitUntil(()=>acquired,"independent acquisition reaches the server");
    assert.equal(settled,false);
    settled=true;
    Object.assign(run,{phase:"completed",processed:1,classified:1,active:[]});
    await page.evaluate(()=>refreshStageClassification());
    await waitUntil(()=>row(first).locator("footer").evaluate(el=>!el.inert),"classifier row is unlocked on settlement");
  } finally {
    for(const path of paths)await page.unroute(path);
    await page.getByRole("button",{name:"Overview",exact:true}).click();
  }
}

async function assertNotificationDock(page) {
  const viewport=page.viewportSize(),dock=page.getByRole("region",{name:"Notifications",exact:true});
  const scroll=dock.getByRole("group",{name:"Notification list",exact:true});
  const dismissStatus=dock.getByRole("button",{name:"Dismiss notification",exact:true});
  if(await dismissStatus.isVisible())await dismissStatus.click();
  assert.equal(await dock.isHidden(),true);
  for(const size of [{width:1280,height:900},{width:390,height:740}]){
    await page.setViewportSize(size);
    const undo=page.locator("#undo-actions button");
    await page.evaluate(()=>offerUndo("Deleting Tweet by "+("long-handle-".repeat(12)),()=>{},
      {id:requestId(),deadline:Date.now()+30000}));
    assert.equal(await dock.isHidden(),true);
    await page.locator("#undo-count").click();
    assert.ok(await undo.evaluate(el=>getComputedStyle(el).whiteSpace==="nowrap"&&
      el.scrollWidth<=el.clientWidth&&el.previousElementSibling.getBoundingClientRect().right<=el.getBoundingClientRect().left));
    await undo.click();
    await page.evaluate(()=>{
      field("status").textContent="Fixture notification";
      offerUndo("Fixture deletion",()=>{},{id:requestId(),deadline:Date.now()+30000});
      for(let i=0;i<4;i++)progressNotice("dock-"+i,"Fixture operation "+i,{state:"failed",value:2,total:3,detail:"Processing the retained sources."});
    });
    const cards=dock.locator(".operation-notice:not([hidden])");
    if(size.width<780)assert.ok(await dock.evaluate(el=>Math.abs(el.getBoundingClientRect().top-12)<1),
      "Mobile notifications sit at the top of the viewport");
    assert.ok(await dock.evaluate(el=>{
      const rect=el.getBoundingClientRect(),header=document.querySelector(".topbar");
      const headerClear=getComputedStyle(header).position!=="sticky"||rect.top>=header.getBoundingClientRect().bottom;
      const scroll=el.querySelector("#notification-scroll");
      return headerClear&&rect.height>innerHeight*.30&&rect.bottom<=innerHeight-11&&scroll.scrollHeight<=scroll.clientHeight+1;
    }),"A stack of failures that fits should stay fully visible");
    assert.equal(await scroll.getAttribute("tabindex"),"-1");
    await page.locator("#undo-latest").click();

    await page.evaluate(()=>{
      for(let i=4;i<18;i++)progressNotice("dock-"+i,"Fixture operation "+i,{state:"failed",value:2,total:3,detail:"Processing the retained sources."});
      window.scrollTo(0,140);
    });
    const more=dock.getByRole("button",{name:"More notifications",exact:true});
    await more.waitFor();
    if(size.width<780)assert.ok(await dock.evaluate(el=>Math.abs(el.getBoundingClientRect().top-12)<1),
      "Mobile notifications stay at the top when the document scrolls");
    assert.equal(await scroll.getAttribute("tabindex"),"0");
    const pageScroll=await page.evaluate(()=>window.scrollY);
    const message=cards.first().getByText("Processing the retained sources.",{exact:true});
    const box=await message.boundingBox();
    assert.ok(await message.evaluate(el=>{
      const rect=el.getBoundingClientRect();
      return !document.elementFromPoint(rect.left+5,rect.top+5)?.closest("#notification-dock");
    }),"Notification text should leave workspace clicks available");
    await page.mouse.move(box.x+5,box.y+5);
    await page.mouse.wheel(0,300);
    await waitUntil(()=>scroll.evaluate(el=>el.scrollTop>0),"wheel scrolls the notification stack");
    assert.equal(await page.evaluate(()=>window.scrollY),pageScroll,"Scrolling notifications leaves the workspace in place");
    const offset=await scroll.evaluate(el=>el.scrollTop);
    await more.click();
    assert.ok(await scroll.evaluate((el,offset)=>el.scrollTop>offset,offset),"The overflow control advances the notification list");
    await scroll.press("End");
    await waitUntil(()=>scroll.evaluate(el=>el.scrollHeight-el.clientHeight-el.scrollTop<=1),"keyboard scrolls to the last notification");
    await cards.last().getByRole("button",{name:"Dismiss Fixture operation 17 notification",exact:true}).click();
    assert.equal(await cards.count(),17);
    await page.evaluate(()=>{
      for(let i=0;i<18;i++)removeProgressNotice("dock-"+i);
    });
    await dismissStatus.click();
    assert.equal(await dock.isHidden(),true);
    await page.evaluate(()=>window.scrollTo(0,0));
  }
  await page.setViewportSize(viewport);
}

// Select a byte notch by its exact accessible value, not a rounded label
// or positional index that changes when an existing custom value is present.
async function setByteSlider(input,bytes,display){
  await input.waitFor();
  assert.equal(await input.getAttribute("type"),"range");
  assert.equal(await input.evaluate((el,bytes)=>{
    const expected=bytes.toLocaleString()+" bytes";
    for(let i=Number(el.min);i<=Number(el.max);i++){
      el.value=String(i);
      el.dispatchEvent(new Event("input",{bubbles:true}));
      if(el.getAttribute("aria-valuetext")===expected)return true;
    }
    return false;
  },bytes),true,"Expected exact byte notch "+bytes);
  assert.equal(await input.locator("..").locator("output").textContent(),display);
}
// Provider tabs retain the same live card and every monitoring panel.
async function assertConnectorPanels(group){
  await group.waitFor();
  const current=await group.getAttribute("data-view");
  const members=group.locator(":scope > .connector-members-card");
  await providerView(group,"sources");
  await members.waitFor();
  const live=group.locator(":scope > .connector-live-polls");
  assert.equal(await live.isHidden(),true);
  await providerView(group,"telemetry");
  assert.equal(await members.isHidden(),true);
  for(const name of ["header-card","poll-status","live-polls","collection-metrics"]){
    const panel=group.locator(":scope > .connector-"+name);
    await panel.waitFor();
    assert.ok(await panel.evaluate(node=>Math.abs(node.getBoundingClientRect().width-node.parentElement.getBoundingClientRect().width)<1));
  }
  await providerView(group,current==="telemetry"?current:await group.locator('[data-provider-view="details"]').count()?"details":"sources");
}

async function assertConnectorFilters(group,plural){
  const filters=group.getByRole("group",{name:"Filter monitored "+plural});
  for(const name of ["Archive only","Forward only","High signal","High noise","Live poll overdue","Poll failed","Awaiting review","No coverage yet"]){
    await filters.getByRole("button",{name,exact:true}).waitFor();
  }
  const all=filters.getByRole("button",{name:"All "+plural,exact:true});
  const both=filters.getByRole("button",{name:"Archive & forward",exact:true});
  const cards=group.locator(".watched-author");
  const routed=cards.locator('.source-routing-badge[data-routing="archive-forward"]');
  const total=await cards.count(),matching=await routed.count();
  assert.equal(await all.locator(".nav-count").textContent(),String(total));
  assert.equal(await both.locator(".nav-count").textContent(),String(matching));
  await both.click();
  assert.equal(await both.getAttribute("aria-pressed"),"true");
  assert.equal(await cards.count(),matching);
  assert.equal(await routed.count(),matching);
  await all.click();
  assert.equal(await cards.count(),total);
}

async function assertRapidPollTiers(page,group){
  const first=group.locator('[data-author="https://x.com/fixture" i]');
  const second=group.locator('[data-author="https://x.com/second"]');
  const firstTier=first.getByRole("combobox",{name:"Polling tier",exact:true});
  const secondTier=second.getByRole("combobox",{name:"Polling tier",exact:true});
  const path="**/connectors/twitter/poll-tier";
  let paused=false,calls=0,release;
  const hold=new Promise(resolve=>{release=resolve;});
  await page.route(path,async route=>{
    const call=++calls,response=await route.fetch();
    if(call===1){paused=true;await hold;}
    await route.fulfill({response});
  });
  try{
    await firstTier.focus();
    await firstTier.evaluate(select=>{select.dataset.testPreserved="true";});
    await firstTier.selectOption("high");
    await waitUntil(()=>paused,"first tier response held");
    await page.evaluate(()=>refreshConnectors());
    assert.equal(await firstTier.getAttribute("data-test-preserved"),"true");
    await secondTier.selectOption("high");
    await firstTier.selectOption("low");
    assert.equal(await firstTier.inputValue(),"low");
    assert.equal(await secondTier.inputValue(),"high");
    assert.equal(calls,1,"Other edits wait without disabling their dropdowns");
    release();
    await first.locator(".connector-poll-tier-badge").filter({hasText:/^Low tier$/}).waitFor();
    await second.locator(".connector-poll-tier-badge").filter({hasText:/^High tier$/}).waitFor();
    const status=await page.evaluate(()=>call("/api/v2/connectors/status"));
    const sources=status.items.find(item=>item.definition.kind==="twitter").authors;
    const tiers=new Map(sources.map(author=>[author.author_url.toLowerCase(),author.poll_tier]));
    assert.equal(tiers.get("https://x.com/fixture"),"low");
    assert.equal(tiers.get("https://x.com/second"),"high");
  }finally{
    release();
    await page.unroute(path);
  }
  await firstTier.selectOption("standard");
  await secondTier.selectOption("standard");
  await first.locator(".connector-poll-tier-badge").filter({hasText:/^Standard tier$/}).waitFor();
  await second.locator(".connector-poll-tier-badge").filter({hasText:/^Standard tier$/}).waitFor();
  await page.evaluate(()=>document.activeElement.blur());
}

async function assertPollTierFailureFeedback(page,group){
  const first=group.locator('[data-author="https://x.com/fixture" i]');
  const tier=first.getByRole("combobox",{name:"Polling tier",exact:true});
  const retry=first.getByRole("button",{name:/Retry polling tier for @fixture/i});
  const badge=first.locator(".connector-poll-tier-badge");
  const notice=page.locator('.operation-notice[data-state="failed"]').filter({hasText:/Polling tier save failed for @fixture/i});
  const path="**/connectors/twitter/poll-tier";

  await page.route(path,route=>route.fulfill({status:503,json:{detail:"Writer temporarily unavailable."}}));
  try{
    await tier.selectOption("low");
    await notice.getByText(/Writer temporarily unavailable/).waitFor();
    await page.evaluate(()=>{field("status").textContent="Another operation finished.";return refreshConnectors();});
    assert.equal(await tier.inputValue(),"low");
    assert.equal(await badge.textContent(),"Standard tier");
    assert.equal(await notice.isVisible(),true);
    await page.locator('[data-panel="overview-page"]').click();
    assert.equal(await notice.isVisible(),true);
    await page.locator('[data-panel="connectors-page"]').click();
    await page.getByRole("tab",{name:"X / Twitter",exact:true}).click();
    assert.equal(await tier.inputValue(),"low");
    await retry.waitFor();
  }finally{await page.unroute(path);}
  const stale=await page.evaluate(()=>call("/api/v2/connectors/status"));
  await retry.click();
  await badge.filter({hasText:/^Low tier$/}).waitFor();
  await notice.waitFor({state:"detached"});
  const statusPath="**/connectors/status";
  await page.route(statusPath,route=>route.fulfill({json:stale}));
  try{
    await page.evaluate(()=>refreshConnectors());
    assert.equal(await tier.inputValue(),"low");
    assert.equal(await badge.textContent(),"Low tier");
  }finally{await page.unroute(statusPath);}

  await page.route(path,async route=>{await route.fetch();await route.abort();});
  try{
    await tier.selectOption("high");
    await badge.filter({hasText:/^High tier$/}).waitFor();
    await retry.waitFor({state:"hidden"});
    assert.equal(await notice.count(),0,"A lost reply is reconciled with the committed tier");
  }finally{await page.unroute(path);}

  const sessionPath="**/api/v2/session";
  await page.route(sessionPath,async route=>{
    const response=await route.fetch();
    await route.fulfill({response,json:{...await response.json(),csrf:"fixture-refreshed-csrf"}});
  });
  await page.route(path,route=>route.fulfill({status:403,json:{detail:"invalid CSRF token"}}));
  try{
    await tier.selectOption("standard");
    await notice.getByText(/Session renewed/).waitFor();
    assert.equal(await tier.inputValue(),"standard");
    assert.equal(await badge.textContent(),"High tier");
    await notice.getByRole("button",{name:/Dismiss .* notification/}).click();
    await retry.waitFor();
  }finally{await page.unroute(path);await page.unroute(sessionPath);}
  await page.evaluate(()=>refreshBrowserSession());
  await retry.click();
  await badge.filter({hasText:/^Standard tier$/}).waitFor();
  await retry.waitFor({state:"hidden"});
}

async function assertDocumentCopy(page,card,expected){
  const copy=card.getByRole("button",{name:/^Copy text for /});
  await copy.waitFor();
  if(!await page.evaluate(()=>window.isSecureContext))return;
  await page.context().grantPermissions(["clipboard-read","clipboard-write"],{origin:new URL(page.url()).origin});
  await page.evaluate(()=>{document.getElementById("routine-status").textContent="";});
  await copy.click();
  await page.locator("#routine-status").getByText("Text copied.",{exact:true}).waitFor();
  const text=await page.evaluate(()=>navigator.clipboard.readText());
  assert.match(text,expected);
  assert.doesNotMatch(text,/^---\n|docsrc_source_id:/);
}

const settingsTab=(page,name)=>page.locator("#settings-tabs").getByRole("button",{name,exact:true}).click();
const providerView=(group,name)=>group.locator('[data-provider-view="'+name+'"]').click();
async function checkAppearance(page){
  const root=page.locator("html");
  assert.equal(await root.getAttribute("data-terminal-palette"),"hackerman");
  await page.getByRole("button",{name:"Settings",exact:true}).click();
  await settingsTab(page,"Appearance");
  const theme=page.getByLabel("Appearance",{exact:true});
  const styles=()=>page.evaluate(()=>["html","#settings-page h2","#theme-select","#appearance p"].map(selector=>{
    const {fontSize,fontFamily}=getComputedStyle(document.querySelector(selector));
    return [fontSize,fontFamily];
  }));
  const baseline=await styles();
  assert.match(baseline[1][1],/IBM Plex Sans/);
  assert.match(baseline[2][1],/IBM Plex Mono/);
  assert.match(baseline[3][1],/IBM Plex Sans/);
  for(const option of await theme.locator("option").evaluateAll(list=>list.map(o=>o.value))){
    await theme.selectOption(option);
    assert.deepEqual(await styles(),baseline);
  }
  const layout=page.getByRole("combobox",{name:"Layout",exact:true});
  assert.equal(await layout.inputValue(),"standard");
  await layout.selectOption("console");
  await theme.selectOption({label:"Terminal"});
  await page.reload();
  await layout.waitFor();
  assert.equal(await layout.inputValue(),"console");
  assert.equal(await theme.inputValue(),"terminal");
  const consoleStyles=await styles();
  assert.match(consoleStyles[0][1],/JetBrainsMono/);
  for(const style of consoleStyles) assert.deepEqual(style,consoleStyles[0]);
  await page.locator('#dashboard-nav [data-panel="staging-page"]').click();
  const staging=page.locator("#staging-page");
  const viewTab=staging.locator(".reader-heading .dashboard-tabs button").first();
  const readingLayout=staging.locator(".reader-heading select");
  const savedLayout=await readingLayout.inputValue();
  for(const [width,height] of [[1280,900],[390,844]]){
    await page.setViewportSize({width,height});
    await viewTab.waitFor();
    const cell=await viewTab.evaluate(el=>({
      line:parseFloat(getComputedStyle(el).lineHeight),height:el.getBoundingClientRect().height
    }));
    assert.equal(cell.height,cell.line*(width===390?2:1));
    await readingLayout.selectOption("feed");
    const offsets=await staging.evaluate(panel=>{
      const left=selector=>panel.querySelector(selector).getBoundingClientRect().left;
      return [left(".reader-heading h2"),left("#stage-keyword"),left("#results")];
    });
    assert.ok(Math.max(...offsets)-Math.min(...offsets)<1,"Feed title, search, and results share a left edge");
    await readingLayout.selectOption(savedLayout);
  }
  await page.setViewportSize({width:1280,height:900});
  await page.locator('#dashboard-nav [data-panel="settings-page"]').click();
  await settingsTab(page,"Appearance");
  await theme.selectOption("tokyo-night");
  assert.equal(await root.getAttribute("data-dashboard-layout"),"console");
  await layout.selectOption("standard");
  assert.equal(await theme.inputValue(),"tokyo-night");
  assert.deepEqual(await styles(),baseline);
  await theme.selectOption("dark");
  await page.reload();
  await theme.waitFor();
  assert.equal(await theme.inputValue(),"dark");
  await settingsTab(page,"General");
  const notifications=page.locator("#scheduled-poll-notifications");
  const sources=page.locator("#settings-source-grouping");
  await notifications.waitFor();await sources.waitFor();
  await page.setViewportSize({width:390,height:844});
  assert.ok((await sources.boundingBox()).y>(await notifications.boundingBox()).y);
  await page.setViewportSize({width:1280,height:900});
  await page.getByRole("link",{name:"docsrc overview",exact:true}).click();
}

async function assertConsumerDeliveryControls(page,cli,root,origin){
  const collection=["--collection","reference"];
  const file=path.join(root,"manual-consumer-forward.md");
  fs.writeFileSync(file,"# Consumer audit fixture\n\nSaved before this subscription exists.\n");
  const saved=cli(...collection,"add",file);
  const sub=cli(...collection,"consumers","create","manual-forward-feed","--backfill","from_now","--filter","relevant");
  const base=origin+"/api/v2/delivery/"+sub.id;
  const token=cli(...collection,"consumers","token",sub.id).token;
  const headers={Authorization:"Bearer "+token,"Content-Type":"application/json"};
  const caps=await fetch(base+"/capabilities",{headers});
  assert.equal(caps.status,200);
  headers["X-Docsrc-Installation"]=(await caps.json()).installation_id;
  const pull=async()=>{
    const response=await fetch(base+"/pull",{method:"POST",headers,body:"{}"});
    assert.equal(response.status,200);
    return response.json();
  };
  assert.equal((await pull()).event,null);
  await page.evaluate(({source_id,version_id})=>openCapturedDocument(source_id,version_id),saved);
  const card=page.locator('#library-results .library-card[data-source-id="'+saved.source_id+'"]');
  await card.waitFor();
  const deliveryStatus=card.locator(".library-forward-status");
  assert.equal(await deliveryStatus.isHidden(),true);
  assert.equal(await deliveryStatus.textContent(),"");
  assert.deepEqual(await page.evaluate(()=>{
    const badges=(expired=0,cancelled=0)=>{
      const title=document.createElement("div");
      deliveryBadges(title,{delivered:0,pending:0,expired,cancelled},true);
      return [...title.children].map(badge=>badge.textContent);
    };
    return [badges(),badges(1),badges(0,1)];
  }),[[],["Delivery expired"],["Delivery cancelled"]]);
  await assertDocumentCopy(page,card,/Saved before this subscription exists/);
  assert.equal(await card.locator(".document-copy + .library-bookmark").count(),1);
  for(const [name,shortcut] of [["Forward","forward"],["Delete","setAside"]]){
    const action=card.getByRole("button",{name,exact:true});
    const key=await action.getAttribute("aria-keyshortcuts");
    assert.ok(key,shortcut+" is mapped");
    assert.equal(await action.locator("kbd").isVisible(),true);
    assert.equal(await action.locator("kbd").getAttribute("data-key"),key.replace("Control+","Ctrl+"));
  }
  await card.getByRole("button",{name:"Forward",exact:true}).click();
  assert.equal(await page.getByRole("dialog",{name:"Forward to consumers"}).isVisible(),false);
  await card.getByText("Waiting for consumer",{exact:true}).waitFor();
  await page.locator("#status").getByRole("button",{name:"1 held in Consumers → Waiting for consumer.",exact:true}).click();
  await page.waitForFunction(()=>document.activeElement.id==="consumer-waiting-title");
  const waiting=page.locator("#consumer-waiting-results");
  const selectWaiting=waiting.getByRole("checkbox",{name:"Select shown forwards",exact:true});
  const waitingRows=waiting.locator("[data-undo-key] input");
  await selectWaiting.check();
  assert.ok(await waitingRows.first().isChecked());
  assert.ok(await waitingRows.evaluateAll(boxes=>boxes.every(box=>box.checked)));
  await selectWaiting.uncheck();
  assert.ok(await waitingRows.evaluateAll(boxes=>boxes.every(box=>!box.checked)));
  await page.evaluate(({source_id})=>openCapturedDocument(source_id,null),saved);
  assert.equal((await pull()).event,null);
  cli(...collection,"consumers","configure",sub.id,"--revision",String(sub.revision),"--filter","all_admitted");
  await page.locator("#library-page .reader-heading select").selectOption("feed");
  await card.getByRole("checkbox").check();
  await page.getByRole("button",{name:"Forward selected",exact:true}).click();
  const status=page.locator("#status");
  await status.getByText("1 queued for delivery. Awaiting consumer acknowledgment. See Consumers → Delivery audit.",{exact:true}).waitFor();
  await card.getByText("Delivery pending",{exact:true}).waitFor();
  await card.getByRole("button",{name:"Forward",exact:true}).click();
  await status.getByRole("button",{name:"1 already pending. Awaiting consumer acknowledgment. See Consumers → Delivery audit.",exact:true}).click();
  await page.waitForFunction(()=>document.activeElement.id==="consumer-audit-title");
  const auditPage=await page.context().newPage();
  await auditPage.goto(page.url());
  const audit=auditPage.getByRole("region",{name:"Consumer audit",exact:true});
  await audit.getByText("Delivery pending",{exact:true}).waitFor();
  await audit.getByLabel("Status",{exact:true}).selectOption("delivered");
  await audit.getByText("No matching delivery records.",{exact:true}).waitFor();
  await page.evaluate(({source_id})=>openCapturedDocument(source_id,null),saved);
  await deliveryStatus.getByText("Delivery pending",{exact:true}).waitFor();

  const leased=await pull();
  assert.equal(leased.event.version_id,saved.version_id);
  await card.evaluate(el=>el.dataset.fixtureOpen="true");
  const acknowledge=async({event,lease_id},ack_id)=>{
    const receipt=await fetch(base+"/events/"+event.id+"/ack",{method:"POST",headers,body:JSON.stringify({
      ack_id,lease_id,event_digest:event.event_digest,manifest_digest:event.manifest_digest})});
    assert.equal(receipt.status,200);
  };
  await acknowledge(leased,"8".repeat(32));
  await deliveryStatus.getByText("Delivered",{exact:true}).waitFor({timeout:12000});
  assert.equal(await card.getAttribute("data-fixture-open"),"true");
  await audit.getByRole("cell",{name:"Acknowledged",exact:true}).waitFor({timeout:12000});
  assert.equal(await audit.locator("tbody tr").count(),1);
  assert.equal(await audit.getByLabel("Status",{exact:true}).inputValue(),"delivered");
  const auditTitle=await card.locator(".source-title h3").textContent();
  await audit.getByRole("button",{name:auditTitle,exact:true}).click();
  await auditPage.locator('#library-results [data-source-id="'+saved.source_id+'"]')
    .getByText("Delivered",{exact:true}).waitFor();
  await auditPage.close();
  await card.getByRole("button",{name:"Forward",exact:true}).click();
  await status.getByText("1 already delivered.",{exact:true}).waitFor();
  await page.getByRole("button",{name:"Dismiss notification",exact:true}).click();
  assert.equal((await pull()).event,null,"repeat Forward reuses the acknowledged offer");
  const title=await card.locator(".source-title h3").textContent();
  const mark=card.getByRole("button",{name:"Bookmark "+title,exact:true});
  const unmark=card.getByRole("button",{name:"Remove bookmark "+title,exact:true});
  for(const control of [card.getByRole("button",{name:"Copy text for "+title,exact:true}),mark]){
    const offset=await control.evaluate(button=>{
      const outer=button.getBoundingClientRect(),icon=button.querySelector("svg").getBoundingClientRect();
      return Math.hypot(icon.x+icon.width/2-outer.x-outer.width/2,icon.y+icon.height/2-outer.y-outer.height/2);
    });
    assert.ok(offset<0.25, "Document action icon is centered");
  }
  await mark.click();
  await unmark.and(page.locator(":enabled")).waitFor();
  await page.getByRole("link",{name:"docsrc overview",exact:true}).click();
  const overviewBookmarks=page.locator('[data-scroll-key="overview-bookmarks"]');
  await overviewBookmarks.locator(".state-pill").filter({hasText:/^1$/}).waitFor();
  await overviewBookmarks.getByRole("button",{name:title,exact:true}).click();
  await card.getByRole("heading",{name:title,exact:true}).waitFor();
  await page.getByRole("link",{name:"docsrc overview",exact:true}).click();
  await overviewBookmarks.getByRole("button",{name:"View bookmarks",exact:true}).click();
  await page.getByRole("button",{name:"Bookmarks",exact:true}).and(page.locator('[aria-pressed="true"]')).waitFor();
  const bookmarkSearch=page.locator("#library-keyword");
  await bookmarkSearch.fill("zzmissingbookmarkfixture");
  await bookmarkSearch.press("Enter");
  await page.locator("#library-results").getByText("No matching bookmarks.",{exact:true}).waitFor();
  await bookmarkSearch.fill("");
  await bookmarkSearch.press("Enter");
  await page.reload();
  await unmark.click();
  await page.locator("#library-results").getByText("No bookmarks yet.",{exact:true}).waitFor();

  const stagedFile=path.join(root,"live-staging-delivery.md");
  fs.writeFileSync(stagedFile,"# Staging delivery fixture\n\nAn acknowledgment should update this candidate while its card is open.\n");
  const staged=cli(...collection,"stage",stagedFile);
  const approved=await page.evaluate(async ({candidate_id})=>{
    const path="/api/v2/staging/"+candidate_id;
    let item=await call(path);
    if(item.retrieval!=="ready"){
      await call(path+"/actions",{action:"acquire",request_id:requestId(),revision:item.revision});
      item=await call(path);
    }
    const receipt=await call(path+"/actions",{action:"deliver",request_id:requestId(),revision:item.revision});
    return {status:receipt.status,delivery:(await call(path)).delivery};
  },staged);
  assert.equal(approved.status,"delivery_approved");
  assert.ok(approved.delivery?.pending,"The staged offer is pending: "+JSON.stringify(approved.delivery));
  const stagePage=await page.context().newPage();
  await stagePage.goto(origin+"/#collection=reference&page=staging-page&stage=all&stage-sort=newest");
  await stagePage.locator("#staging-page .reader-heading select").selectOption("feed");
  const stagedCard=stagePage.locator('#results [data-candidate="'+staged.candidate_id+'"]');
  await stagedCard.getByText(/^Delivery pending(?: \(\d+\))?$/).waitFor();
  await stagedCard.scrollIntoViewIfNeeded();
  await stagedCard.evaluate(el=>el.dataset.fixtureOpen="true");
  const stagedOffer=await pull();
  assert.ok(stagedOffer.event);
  await acknowledge(stagedOffer,"9".repeat(32));
  await stagedCard.getByText(/^Delivered(?: \(\d+\/\d+\))?$/).waitFor({timeout:12000});
  assert.equal(await stagedCard.getAttribute("data-fixture-open"),"true");
  await stagePage.close();
  await page.getByRole("button",{name:"Consumers",exact:true}).click();

  const feed=page.locator('#consumer-list>section[data-subscription-id="'+sub.id+'"]');
  const remove=feed.getByRole("button",{name:"Delete feed",exact:true});
  const undo=page.locator('#undo-actions .undo-action[aria-label="Deleting feed '+sub.name+'"]').locator("button");
  await remove.click();
  await page.locator("#undo-count").click();
  await undo.click();
  assert.equal(cli(...collection,"consumers","list").items.some(item=>item.id===sub.id),true);
  await page.clock.install();
  await remove.click();
  await undo.waitFor({state:"attached"});
  await page.clock.fastForward(31000);
  await feed.waitFor({state:"detached"});
  assert.equal(cli(...collection,"consumers","list").items.some(item=>item.id===sub.id),false);
  assert.equal((await fetch(base+"/capabilities",{headers})).status,401);
}

async function assertArchiveHttpInspector(page,publication){
  const at=new Date().toISOString(),id="4".repeat(32);
  const body=JSON.stringify({message:"Invalid cursor",details:Array(50).fill("<script>fixture</script>")},null,2);
  const statusPath="**/collections/reference/connectors/status",opsPath="**/collections/reference/operations";
  const errorPath="**/collections/reference/connectors/errors/"+id;
  const record={id,at,kind:"substack",lane:"archive",status:400,host:"fixture.substack.com",
    source:"fixture.substack.com",endpoint:"/api/v1/archive",continuation:true,sort:"new",
    subscriber_request:true,content_type:"application/json",body_json:body};
  let recorded=false,localFailure=false,jobId;
  const cookieDetail="The state cookies/ directory is missing in this installation.";
  const cookieCheck="**/collections/reference/connectors/substack/session-check?source=*";
  const cookieStatus="Docsrc can read substack.com.cookie for this publication.";
  await page.route(cookieCheck,route=>route.fulfill({json:{status:"readable",detail:cookieStatus}}));
  const failure=()=>localFailure?{at,code:"substack_cookie_lookup_failed",detail:cookieDetail,phase:"credentials"}:
    {code:"http_400",detail:"HTTP 400",...(recorded?{at,response_id:id,phase:"request"}:{})};
  await page.route(statusPath,async route=>{
    const response=await route.fetch(),json=await response.json();
    const substack=json.items.find(item=>item.definition.kind==="substack"),source=substack?.authors[0];
    if(source?.archive){
      jobId=source.archive.job_id;
      Object.assign(source.archive,{status:"paused",last_error:failure()});
      if(recorded){
        const slot=substack.poll_activity.buckets.at(-1);
        slot.archive_errors=1;
        slot.errors.push({...failure(),scope:"archive",job_id:jobId,author_key:source.author_url,count:1});
      }
    }
    await route.fulfill({response,json});
  });
  await page.route(opsPath,async route=>{
    const response=await route.fetch(),json=await response.json();
    json.operations.archive_failures=[{...failure(),kind:"substack",job_id:jobId,
      author_key:"https://fixture.substack.com/feed",state:"paused"}];
    json.operations.http_failures=recorded&&!localFailure?[record]:[];
    await route.fulfill({response,json});
  });
  await page.route(errorPath,route=>route.fulfill({json:record}));
  try{
    await page.evaluate(()=>refreshConnectors());
    const substack=page.locator('[data-connector-kind="substack"]');
    await providerView(substack,"telemetry");
    const network=substack.getByRole("region",{name:"Network and polling status"});
    const unresolved=network.getByRole("region",{name:"Unresolved archive errors"});
    const errors=network.locator(".connector-activity-detail");
    const slots=network.locator(".connector-activity-column");
    await slots.first().click();
    await unresolved.getByRole("button",{name:/HTTP 400/}).waitFor();
    assert.equal(await errors.getByRole("button",{name:/HTTP 400/}).count(),0);
    await providerView(substack,"details");
    await publication.getByRole("button",{name:/HTTP 400/}).click();
    const legacy=page.getByRole("dialog",{name:"Historical archival error details",exact:true});
    await legacy.getByText("Unavailable for this failure",{exact:true}).waitFor();
    await legacy.getByText("Paused",{exact:true}).waitFor();
    await legacy.getByRole("button",{name:"Close",exact:true}).click();
    assert.equal(await page.getByRole("tab",{name:"Substack",exact:true}).getAttribute("aria-selected"),"true");

    recorded=true;
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    await page.getByRole("tab",{name:"Substack",exact:true}).click();
    await page.evaluate(()=>refreshConnectors());
    await providerView(substack,"telemetry");
    await slots.last().click();
    await errors.getByText(/1 archive error/).first().waitFor();
    await errors.getByRole("button",{name:/HTTP 400/}).click();
    const dialog=page.getByRole("dialog",{name:"HTTP 400 response details",exact:true});
    await dialog.waitFor();
    await dialog.getByText("GET fixture.substack.com/api/v1/archive",{exact:true}).waitFor();
    await dialog.getByText("Subscriber session",{exact:true}).waitFor();
    await dialog.getByText("Continuation",{exact:true}).waitFor();
    assert.equal(await dialog.getByText("Limit",{exact:true}).count(),0);
    const detailEdges=await dialog.locator(":scope > .detail-list").evaluateAll(lists=>
      lists.map(list=>list.querySelector("dd").getBoundingClientRect().right));
    assert.equal(detailEdges.length,2);
    assert.equal(detailEdges[0],detailEdges[1],"Both details grids share a right edge below the close button");
    const response=dialog.locator('pre[aria-label="JSON response body"]');
    assert.equal(await response.locator("code").textContent(),body);
    assert.equal(await response.locator("script").count(),0);
    assert.ok(await response.evaluate(el=>el.scrollHeight>el.clientHeight));
    await response.click();
    assert.equal(await dialog.isVisible(),true,"Clicking the response body keeps the dialog open");
    await page.mouse.click(3,3);
    await dialog.waitFor({state:"hidden"});
    assert.equal(await page.getByRole("tab",{name:"Substack",exact:true}).getAttribute("aria-selected"),"true");
    assert.equal(await slots.last().getAttribute("aria-pressed"),"true");
    await page.getByRole("button",{name:"Operations",exact:true}).click();
    await page.locator("#operations-tabs").getByRole("button",{name:"Connectors",exact:true}).click();
    const errorButton=page.locator("#http-response-errors").getByRole("button",{name:"HTTP 400",exact:true});
    await errorButton.click();
    await dialog.waitFor();
    await page.keyboard.press("Escape");
    await dialog.waitFor({state:"hidden"});

    localFailure=true;
    await page.getByRole("button",{name:"Refresh operations",exact:true}).click();
    await page.locator("#http-response-errors").getByRole("button",{name:cookieDetail,exact:true}).click();
    await legacy.getByText(cookieDetail,{exact:true}).waitFor();
    await legacy.getByText("Reading the local subscriber session",{exact:true}).waitFor();
    await legacy.getByText("No request was sent",{exact:true}).waitFor();
    await legacy.getByRole("button",{name:"Check local session",exact:true}).click();
    await legacy.getByText(cookieStatus,{exact:true}).waitFor();
    await legacy.getByText(cookieDetail,{exact:true}).waitFor({state:"hidden"});
    await legacy.getByRole("button",{name:"Close",exact:true}).click();
  }finally{
    await page.unroute(cookieCheck);
    await page.unroute(statusPath);await page.unroute(opsPath);await page.unroute(errorPath);
  }
  await page.getByRole("button",{name:"Connectors",exact:true}).click();
  await page.getByRole("tab",{name:"Substack",exact:true}).click();
}

(async () => {
  const lan=process.argv.includes("--lan")?Object.values(os.networkInterfaces()).flat().find(x=>{
    if(!x||x.family!=="IPv4"||x.internal)return false;
    const [a,b]=x.address.split(".").map(Number);
    return a===10||(a===172&&b>=16&&b<=31)||(a===192&&b===168);
  })?.address:null;
  if(process.argv.includes("--lan")&&!lan)throw Error("No private IPv4 CI fixture interface");
  const root=fs.mkdtempSync(path.join(os.tmpdir(),"docsrc-ui-"));
  const state=path.join(root,"state");
  const prefix=["-m","docsrc","--installation",state];
  const python=process.env.PYTHON||"python";
  let service,browser;
  function cli(...args) {
    const result=spawnSync(python,[...prefix,...args],{encoding:"utf8",timeout:20000});
    if(result.status!==0)throw Error("Fixture CLI command failed: "+args[0]);
    return JSON.parse(result.stdout);
  }
  try {
    cli("init","--library",path.join(root,"library"));
    const owner=cli("auth","create","--role","owner","--label","browser fixture");
    const positionFixture=process.argv.includes("--dashboard-position");
    if(positionFixture){
      const filename=path.join(root,"position-rss.json");
      fs.writeFileSync(filename,JSON.stringify({kind:"rss",settings:{endpoint:"https://fixture.example/feed",enabled:false,
        monitoring_reason:"Test the monitored-source inspector across navigation."}}));
      cli("connectors","configure",filename);
    }
    const trusted=process.argv.includes("--trusted");
    service=spawn(python,[...prefix,"serve","--port","0",...(trusted?["--auth","trusted"]:["--auth","required"]),...(lan?["--lan",lan]:[])],{stdio:"ignore"});
    let origin;
    const deadline=Date.now()+20000;
    while(Date.now()<deadline) {
      if(service.exitCode!==null)throw Error("Fixture service exited");
      try {
        const descriptor=JSON.parse(fs.readFileSync(path.join(state,"service.json"),"utf8"));
        const probe=await fetch(descriptor.http_origin+"/",{signal:AbortSignal.timeout(1000)});
        await probe.arrayBuffer();
        if(probe.ok) {
          origin=descriptor.http_origin;break;
        }
      }catch{}
      await new Promise(resolve=>setTimeout(resolve,50));
    }
    if(!origin)throw Error("Fixture service not available");
    browser=await chromium.launch({executablePath:process.env.CAPTURE_TEST_CHROMIUM,headless:true,args:["--no-proxy-server"]});
    const context=await browser.newContext({acceptDownloads:true});
    const page=await context.newPage();
    await page.route("**/sources/profiles?platform=twitter",route=>route.fulfill({json:{pending:false,items:[
      {platform:"twitter",locator:"https://x.com/fixture",display_name:"Fixture",joined_at:"2020-01-01T12:00:00Z",statuses_count:123456},
      {platform:"twitter",locator:"https://x.com/other",display_name:"Other",statuses_count:0}
    ]}}));
    const errors=[];
    page.on("pageerror",error=>errors.push(error.message));
    const catalogue=await holdConnectorCatalogue(page);
    await page.goto(origin);
    assert.equal(await page.title(),"docsrc");
    if(!trusted) {
      const loginWordmark=page.getByRole("heading",{name:"docsrc",exact:true});
      await loginWordmark.waitFor();
      assert.match(await loginWordmark.evaluate(el=>getComputedStyle(el).fontFamily),/^"IBM Plex Mono"/);
      await page.getByLabel("Access token").fill(owner.token);
      await page.getByRole("button",{name:"Connect",exact:true}).click();
    }
    if(lan){await page.locator("#lan-warning").waitFor({state:"visible"});assert.equal(await page.evaluate(()=>isSecureContext),false);}
    await page.locator("#overview .overview-jumps").waitFor();
    if(!positionFixture){
      assert.equal(await page.locator('[data-scroll-key="overview-intake"],[data-scroll-key="overview-connectors"],[data-scroll-key="overview-consumers"]').count(),0);
      assert.deepEqual(await page.locator("#overview .overview-jumps .desk-label").allTextContents(),["Inbox","Saved","Review"]);
    }
    const wordmark=page.locator("#brand-home .brand-wordmark");
    assert.equal(await wordmark.textContent(),"docsrc");
    assert.match(await wordmark.evaluate(el=>getComputedStyle(el).fontFamily),/^"IBM Plex Mono"/);
    assert.equal(await page.getByText(/research workspace/i).count(),0);
    assert.equal(await page.getByText("Full access without sign-in",{exact:true}).count(),0);
    assert.equal(await page.locator("#session-label").textContent(),trusted?"Trusted local access":"Owner session");
    await assertConnectorCache(page,catalogue);
    if(process.argv.includes("--provider-credentials")){
      const shared=path.join(state,"cookies","substack.com","substack.com.cookie");
      const youtube=path.join(state,"cookies","youtube.com","youtube.com.cookie");
      const existing="# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\texisting-youtube\n";
      for(const [name,body] of [[shared,"substack.sid=existing-shared"],[youtube,existing]]){
        fs.mkdirSync(path.dirname(name),{recursive:true,mode:0o700});
        fs.writeFileSync(name,body,{mode:0o600});
      }
      await page.getByRole("button",{name:"Settings",exact:true}).click();
      await settingsTab(page,"Credentials");
      const action=name=>page.getByRole("button",{name,exact:true});
      const dialog=page.getByRole("dialog");
      const save=async()=>{
        await action("Save credential").click();
        await dialog.waitFor({state:"detached"});
      };
      await action("Replace YouTube cookies").waitFor();
      await action("Replace Substack · shared cookies").waitFor();
      assert.equal(await page.locator("#provider-cookie-list").getByText("Readable",{exact:true}).count(),2);
      assert.equal(await action("Add OpenAI key").isVisible(),false);
      await page.locator("#direct-api-keys summary").click();
      await action("Add OpenAI key").waitFor();
      await page.locator("#direct-api-keys summary").click();
      await action("Add TwexAPI key").click();
      const key=dialog.getByLabel("API key");
      assert.equal(await key.getAttribute("type"),"password");
      await key.fill("synthetic-initial");
      await save();
      let checks=0;
      await page.route("**/settings/twexapi/balance",route=>{
        assert.equal(new URL(route.request().url()).pathname,"/api/v2/settings/twexapi/balance");
        assert.equal(route.request().method(),"POST");checks++;
        return route.fulfill({json:{credits:123}});
      });
      await action("Check balance now").click();
      await page.locator("#provider-credential-status").filter({hasText:/123 credits/}).waitFor();
      assert.equal(checks,1);
      await action("Replace TwexAPI key").click();
      assert.equal(await key.inputValue(),"");
      await key.fill("synthetic-rotated");
      await save();
      const filename=path.join(state,"api-keys","twexapi.key");
      assert.equal(fs.readFileSync(filename,"utf8"),"synthetic-rotated");
      await action("Add publication cookie").waitFor();
      assert.equal(await page.locator("#provider-cookie-list").getByText("Readable",{exact:true}).count(),2);
      await action("Add publication cookie").click();
      await dialog.getByLabel("Publication hostname").fill("fixture.example.org");
      await dialog.getByLabel("Session cookie").fill("substack.sid=synthetic-session");
      await save();
      await action("Remove fixture.example.org").waitFor();
      assert.equal(fs.readFileSync(shared,"utf8"),"substack.sid=existing-shared");
      assert.equal(fs.readFileSync(youtube,"utf8"),existing);
      await action("Replace YouTube cookies").click();
      const jar="# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsynthetic-youtube\n";
      await dialog.getByLabel("YouTube cookie file").setInputFiles({
        name:"cookies.txt",mimeType:"text/plain",buffer:Buffer.from(jar)});
      await save();
      await action("Remove YouTube").waitFor();
      assert.equal(fs.readFileSync(path.join(state,"cookies","youtube.com","youtube.com.cookie"),"utf8"),jar);
      assert.ok(!await page.evaluate(()=>[document.body.innerText,JSON.stringify(localStorage),JSON.stringify(sessionStorage)]
        .some(text=>text.includes("synthetic-rotated")||text.includes("synthetic-session"))));
      await action("Remove TwexAPI").click();
      await dialog.getByRole("button",{name:"Remove",exact:true}).click();
      await action("Add TwexAPI key").waitFor();
      assert.equal(fs.existsSync(filename),false);
      await page.setViewportSize({width:390,height:844});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
      assert.deepEqual(errors,[]);
      console.log("Provider key rotation, scoped cookies, upload and removal passed");
      return;
    }
    if(process.argv.includes("--twexapi")){
      const filename=path.join(root,"twitter.json");
      fs.writeFileSync(filename,JSON.stringify({kind:"twitter",settings:{accounts:[
        {author_url:"https://x.com/Fixture"},{author_url:"https://x.com/Other",backend:"fxtwitter"}]}}));
      cli("connectors","configure",filename);
      await page.getByRole("button",{name:"Connectors",exact:true}).click();
      await page.evaluate(()=>refreshConnectors());
      await page.getByRole("tab",{name:"X / Twitter",exact:true}).click();
      const card=page.locator('#connector-list > [data-connector-kind="twitter"]');
      await card.getByRole("button",{name:"Connector settings",exact:true}).click();
      const wait=await page.evaluate(()=>{
        const item={enabled:true,definition:{kind:"twitter"},status_at:"2026-01-01T07:00:18Z"};
        const run={origin:"archive",steps:[],outcome:"deferred",code:"archive_quota",quota_provider:"twitter",
          wait_reason:"archive_pacing",request_limit:120,fallback_reason:"TwexAPI HTTP 403",
          started_at:item.status_at,finished_at:item.status_at,due_at:"2026-01-01T07:00:36Z"};
        return livePollView(item,run).rows.at(-1).detail;
      });
      assert.match(wait,/FxTwitter.*Archive request spacing.*120\/h.*TwexAPI HTTP 403.*Eligible in 18 s/);
      const backend=card.locator(".x-defaults").getByLabel("Timeline backend",{exact:true});
      const defaults=card.locator(".x-defaults:visible");
      await defaults.waitFor({timeout:4000});
      const archiveRules=card.locator(".priority-archive-rules");
      await archiveRules.locator("summary").click();
      const rules={high:"all_relevant",standard:"relevant_and_durable",experimental:"none"};
      for(const [priority,mode] of Object.entries(rules)){
        const field=archiveRules.getByLabel(new RegExp(priority+" priority archive policy","i"));
        assert.equal(await field.inputValue(),"");
        await field.selectOption(mode);
      }
      await archiveRules.locator("summary").click();
      await defaults.evaluate(root=>{
        for(const width of [796,520,340]){
          root.style.flex="0 0 "+width+"px";
          const fields=[...root.querySelectorAll(".x-fields")];
          const toggles=root.querySelector(".x-toggles");
          if(toggles.querySelectorAll("input[type=checkbox]").length!==1)throw Error("Missing polling toggle");
          if(root.scrollWidth>root.clientWidth+1)throw Error("Overflow at "+width);
          const [,initial,maximum]=root.querySelectorAll(".x-backoff input");
          if(width>440&&initial.getBoundingClientRect().top!==maximum.getBoundingClientRect().top)
            throw Error("Backoff inputs misaligned at "+width);
          if(width>630){
            for(const row of fields){
              const boxes=[...row.querySelectorAll("input,select")].map(el=>el.getBoundingClientRect());
              if(boxes.some(box=>Math.abs(box.y+box.height/2-boxes[0].y-boxes[0].height/2)>1))
                throw Error("Misaligned controls "+row.innerText);
            }
          }
        }
        root.style.flex="";
      });
      await page.evaluate(()=>{
        const panel=document.createElement("section");
        panel.className="watched-author";panel.id="results-fixture";
        panel.style.cssText="position:fixed;inset:10px auto auto 10px;background:var(--surface);padding:20px;z-index:9999";
        document.querySelector("#dashboard").append(panel);
        const previous=connectorClassifier;
        try{
          connectorClassifier={config:{enabled:true}};
          connectorCollectionMetrics(panel,{intake_progress:{discovered:454,pending:0},intake_totals:{saved:454},
            acceptance:{accepted:454,discovered:454,saved_only:454,by_post_type:{
              post:{accepted:270,discovered:270},reply:{accepted:184,discovered:184}}},
            classification:{outcomes:{archive:454}}});
          for(const width of [330,520,880]){
            panel.style.width=width+"px";
            const grid=panel.querySelector(".source-results");
            if(grid.scrollWidth>grid.clientWidth+1)throw Error("Results overflow at "+width);
            if(width===880&&new Set([...grid.children].map(child=>child.offsetTop)).size!==1)
              throw Error("Misaligned source metrics");
          }
        }finally{connectorClassifier=previous;}
      });
      const results=page.locator("#results-fixture");
      assert.equal(await results.locator('[data-metric="discovered"] strong').innerText(),"454");
      assert.equal(await results.locator(".count-strip").count(),2);
      assert.equal(await results.locator(".acceptance-notes").count(),0);
      await results.evaluate(panel=>panel.remove());
      const option=backend.locator('option[value="twexapi"]');
      assert.equal(await option.evaluate(el=>el.disabled),true);
      assert.equal(await backend.locator('option[value="adaptive"]').evaluate(el=>el.disabled),true);
      assert.equal(await backend.locator('option[value="fxtwitter"]').evaluate(el=>el.disabled),false);
      fs.mkdirSync(path.join(state,"api-keys"),{mode:0o700});
      fs.writeFileSync(path.join(state,"api-keys","twexapi.key"),"synthetic-key",{mode:0o600});
      await page.evaluate(()=>refreshConnectors());
      await page.waitForFunction(()=>document.querySelector('option[value="twexapi"]:enabled'));
      await backend.selectOption("adaptive");
      assert.equal(await backend.locator("option:checked").textContent(),"FxTwitter with TwexAPI fallback");
      const verification=defaults.getByLabel("Automatic TwexAPI verification",{exact:true});
      assert.equal(await verification.inputValue(),"adaptive");
      await verification.selectOption("off");
      const checkDelay=defaults.getByLabel("First check",{exact:true});
      assert.ok(await checkDelay.isDisabled());
      await verification.selectOption("all");
      await checkDelay.selectOption("1");
      assert.equal(await checkDelay.locator("option:checked").textContent(),"After 1 h");
      const maximum=defaults.getByLabel("Maximum verification interval",{exact:true});
      await maximum.selectOption("1");
      await checkDelay.selectOption("48");
      assert.equal(await maximum.inputValue(),"48");
      await maximum.selectOption("72");
      const catchup=defaults.getByRole("slider",{name:"TwexAPI catch-up pages"});
      assert.equal(await catchup.getAttribute("aria-valuetext"),"2 extra pages");
      await catchup.press("End");
      await defaults.getByLabel("Custom catch-up pages").fill("37");
      const pageBuffer=card.getByRole("slider",{name:/Archive page buffer/});
      await pageBuffer.press("End");
      assert.equal(await pageBuffer.getAttribute("aria-valuetext"),"10 pages");
      await pageBuffer.press("Home");
      await pageBuffer.press("ArrowRight");
      const queued=await page.evaluate(()=>{
        const at="2026-01-01T07:00:18Z";
        return livePollView({enabled:true,definition:{kind:"twitter"},status_at:at},
          {origin:"scheduled",started_at:at,finished_at:at,outcome:"complete",buffered:true,
           steps:[{phase:"discovery",at,workload:"backfill",lookahead:true}]}).rows.map(r=>r.label);
      });
      assert.deepEqual(queued,["Backfill lookahead","Page buffered"]);
      const warning=await page.evaluate(()=>{
        const at="2026-01-01T07:00:18Z";
        return livePollView({enabled:true,definition:{kind:"twitter"},status_at:at},
          {origin:"scheduled",started_at:at,finished_at:at,outcome:"complete",
           steps:[{phase:"profile_check",at,detail:"Account privacy is unknown."}]}).rows;
      });
      assert.ok(warning.some(r=>r.label==="Profile check"&&r.detail==="Account privacy is unknown."));
      await defaults.getByLabel("Post/thread lookup backend").selectOption("true");
      await card.getByRole("button",{name:"Save connector",exact:true}).click();
      await backend.waitFor({state:"detached"});
      await providerView(card,"telemetry");
      await card.locator(".connector-live-polls").evaluate(panel=>{
        for(const viewport of panel.querySelectorAll(".poll-viewport,.poll-history>div")){
          const height=panel.offsetHeight,extra=document.createElement("div");
          extra.style.height="1800px";
          viewport.append(extra);
          viewport.scrollTop=50;
          if(!viewport.scrollTop||!height||height!==panel.offsetHeight)throw Error("Telemetry ladder shifted card");
          extra.remove();
        }
      });
      await card.getByText(/TwexAPI · Balance unavailable/).waitFor();
      await card.getByRole("region",{name:"FxTwitter with TwexAPI fallback · cumulative estimates"}).waitFor();
      assert.equal(await page.evaluate(()=>connectorItems.find(c=>c.definition.kind==="twitter").definition.settings.hybrid_threads),true);
      assert.equal(await page.evaluate(()=>connectorItems.find(c=>c.definition.kind==="twitter").definition.settings.archive_buffer_pages),2);
      assert.deepEqual(await page.evaluate(()=>connectorItems.find(c=>c.definition.kind==="twitter").definition.archive_by_priority),rules);
      assert.equal(await page.evaluate(()=>connectorItems.find(c=>c.definition.kind==="twitter").definition.settings.verification_scope),"all");
      assert.equal(await page.evaluate(()=>connectorItems.find(c=>c.definition.kind==="twitter").definition.settings.verification_hours),48);
      assert.equal(await page.evaluate(()=>connectorItems.find(c=>c.definition.kind==="twitter").definition.settings.catchup_pages),37);
      await providerView(card,"details");
      await card.locator('.watched-author[data-author$="/Fixture" i]').getByText(/123.456 total posts/).waitFor();
      await card.locator('.watched-author[data-author$="/Other" i]').getByText(/0 total posts/).waitFor();
      const emptyEstimate=card.locator('.watched-author[data-author$="/Fixture" i]').locator(".archive-estimate");
      assert.match(await emptyEstimate.innerText(),/0 posts · 0 pages/);
      assert.match(await emptyEstimate.innerText(),/617.280 credits/);
      assert.match(await emptyEstimate.locator("dd").last().innerText(),/^—/);
      const [sampleOnly,retained]=await page.evaluate(()=>{
        const item=connectorItems.find(i=>i.definition.kind==="twitter");
        const source={author_url:"https://x.com/uncached",timeline_sample:{returned:387,reposts:176,pages:16}};
        const render=()=>{
          const host=document.createElement("div");
          archiveEstimatePanel(host,item,source,{});
          return host.textContent;
        };
        const sample=render();
        source.statuses_count=1000;
        return [sample,render()];
      });
      assert.match(sampleOnly,/sample cost comparison/);
      assert.match(sampleOnly,/211 originals \+ replies/);
      assert.match(sampleOnly,/1.935 credits/);
      assert.match(sampleOnly,/3.165 credits/);
      assert.match(sampleOnly,/Costs cover only the sampled timeline posts/);
      assert.match(retained,/full history estimate/);
      assert.match(retained,/5.000 credits/);
      assert.match(retained,/8.175 credits/);
      const estimates=await page.evaluate(()=>{
        const costs=connectorItems.find(i=>i.definition.kind==="twitter").twex_result_costs;
        const estimate=(total,reposts,include=false)=>archiveEstimate(total,{returned:30,reposts},include,costs);
        return [estimate(1200,24),estimate(1200,24,true),estimate(1200,20),estimate(undefined,24),
          estimate(0,0),archiveEstimate(1200,{returned:0,reposts:0},true,costs)];
      });
      assert.deepEqual(estimates[0],{share:0.8,originals:240,reposts:960,timeline:6000,search:3600});
      assert.deepEqual(estimates[1],{...estimates[0],search:18000});
      assert.equal(estimates[2].timeline,estimates[2].search);
      assert.deepEqual(estimates[3],{share:0.8,originals:null,reposts:null,timeline:null,search:null});
      assert.equal(estimates[4].search,0);
      assert.equal(estimates[5].search,18000);
      await card.getByText("After 48 h of suspected gaps").first().waitFor({timeout:4000});
      await card.getByRole("button",{name:"Connector settings",exact:true}).click();
      await backend.selectOption("twexapi");
      await defaults.getByLabel("Post/thread lookup backend").selectOption("false");
      await card.getByRole("button",{name:"Save connector",exact:true}).click();
      await backend.waitFor({state:"detached"});
      await providerView(card,"telemetry");
      for(const [key,checked] of [["archive_resume_at",true],["archive_search_before",false]]){
        await page.evaluate(key=>confirmArchive({definition:{kind:"twitter"},enabled:true},
          {[key]:new Date().toISOString()},{}),key);
        const dialog=page.getByRole("dialog",{name:"Archive history",exact:true});
        assert.equal(await dialog.getByLabel("Archive method").inputValue(),"search");
        assert.ok(await dialog.getByLabel("Archive timeline backend").isHidden());
        assert.equal(await dialog.getByLabel("Apply normal source processing").isChecked(),false);
        assert.equal(await dialog.getByLabel(/Continue from saved position/).count(),checked?1:0);
        if(checked)assert.ok(await dialog.getByLabel(/Continue from saved position/).isChecked());
        else{
          await dialog.getByText(/15 credits per result/).waitFor();
          assert.equal(await dialog.getByLabel("Search before the oldest saved post").isChecked(),true);
        }
        assert.equal(await dialog.getByLabel("Archive scope").inputValue(),"all");
        await dialog.getByLabel("Archive scope").selectOption("date");
        await dialog.getByLabel("Archive back to").fill("2020-05-15");
        await dialog.getByLabel("Apply normal source processing").check();
        await dialog.getByText(/Historical items may be forwarded/).waitFor();
        await dialog.getByRole("button",{name:"Cancel"}).click();
      }
      await page.evaluate(()=>confirmArchive({definition:{kind:"twitter"},enabled:true},
        {rate_per_day:4,archive:{recovery_history:[{status:"completed",begin:"2026-01-01",end:"2026-01-05"}]}},{},true));
      const rangeDialog=page.getByRole("dialog",{name:"Archive history",exact:true});
      assert.equal(await rangeDialog.getByLabel("Apply normal source processing").isChecked(),false);
      await rangeDialog.getByLabel("Period").selectOption("custom");
      await rangeDialog.getByLabel("From",{exact:true}).fill("2026-01-01");
      await rangeDialog.getByLabel("Through",{exact:true}).fill("2026-01-02");
      await rangeDialog.getByText(/Overlaps a completed recovery/).waitFor();
      assert.ok(await rangeDialog.getByRole("button",{name:"Start archive"}).isDisabled());
      await rangeDialog.getByLabel("Recheck overlapping dates").check();
      assert.ok(await rangeDialog.getByRole("button",{name:"Start archive"}).isEnabled());
      await rangeDialog.getByRole("button",{name:"Cancel"}).click();
      await providerView(card,"details");
      const gapCheck=await page.evaluate(()=>{
        const source={timeline_checked:{},window_begin:"2025-07-01T00:00:00Z",
          verify_since:"2026-01-01T00:00:00.123456Z",verify_until:"2026-01-02T00:00:00Z",
          verify_remaining:[["2026-01-03T00:00:00.654321Z","2026-01-04T00:00:00Z"]]};
        source.window_summary={initial_backfill:true,begin:source.window_begin,end:source.verify_remaining[0][1],
          reached_at:source.verify_since,pages:3,counts:{saved:4}};
        const summary=document.createElement("div");
        connectorWindowStats(summary,source,"fixture");
        const dialog=document.createElement("div");
        const read=archiveRangeFields(dialog,source,{},document.createElement("button"));
        const first=read();
        const period=dialog.querySelector("select");
        period.value="gap-1";period.dispatchEvent(new Event("change",{bubbles:true}));
        return [summary.textContent,first.begin,first.end,read().begin,read().end];
      });
      assert.match(gapCheck[0],/Unexplored.*Pending regular backfill.*Unverified.*Manual recovery costs extra/);
      assert.deepEqual(gapCheck.slice(1),["2026-01-01T00:00:00.123456Z","2026-01-02T00:00:00Z",
        "2026-01-03T00:00:00.654321Z","2026-01-04T00:00:00Z"]);
      const retryText=await page.evaluate(()=>{
        const summary=document.createElement("div");
        connectorWindowStats(summary,{last_completed_end:"2026-01-02T00:00:00Z",
          history_retry:{begin:"2025-07-01T00:00:00Z",end:"2026-01-01T00:00:00Z"},
          verify_since:"2026-01-01T00:00:00Z",verify_until:"2026-01-02T00:00:00Z"},"fixture");
        return summary.textContent;
      });
      assert.match(retryText,/Historical backfill .*regular TwexAPI profile pages.*Unverified interval/);
      const rangeAuthor=card.locator(".watched-author").filter({hasText:"Other"});
      const options=rangeAuthor.getByLabel("Archive options");
      await options.selectOption("full");
      await rangeDialog.getByLabel("Archive method").selectOption("timeline");
      const archiveBackend=rangeDialog.getByLabel("Archive timeline backend");
      const lookup=rangeDialog.getByLabel("Archive post/thread lookup backend");
      await archiveBackend.selectOption("fxtwitter");
      assert.equal(await lookup.locator("option:checked").textContent(),"Inherit · FxTwitter only");
      await rangeDialog.getByLabel("Archive method").selectOption("search");
      assert.ok(await archiveBackend.isHidden());
      assert.equal(await lookup.locator('option[value="false"]').textContent(),"TwexAPI first, then FxTwitter");
      assert.equal(await lookup.locator('option[value="true"]').textContent(),"FxTwitter first, then TwexAPI");
      await rangeDialog.getByLabel("Archive method").selectOption("timeline");
      await archiveBackend.selectOption("twexapi");
      assert.equal(await lookup.locator('option[value="false"]').textContent(),"TwexAPI first, then FxTwitter");
      await rangeDialog.getByLabel("Archive post/thread lookup backend").selectOption("true");
      await rangeDialog.getByRole("button",{name:"Start archive"}).click();
      await rangeAuthor.getByRole("button",{name:"Pause archive"}).waitFor();
      const recover=rangeAuthor.getByRole("button",{name:"Recover date range…"});
      assert.ok(await recover.isDisabled());
      assert.equal(await rangeAuthor.locator(":scope > .panel-actions").getByRole("button",{name:"Pause archive"}).count(),0);
      await page.evaluate(()=>{
        const item=connectorItems.find(i=>i.definition.kind==="twitter");
        const source=item.authors.find(a=>a.author_url.toLowerCase().endsWith("/other"));
        const at=new Date().toISOString();
        const run={started_at:at,source:source.author_url,source_ref:source.source_ref,page:1};
        const active={...item,enabled:true,authors:item.authors.map(a=>a!==source?a:{...a,
          archive:{...a.archive,shared_backfill:{begin:at,end:at}},
          progress:{phase:"admitting",completed:1,total:3,counts:{saved:1}}}),
          live_polls:[{...run,id:"test-live",origin:"manual",steps:[{phase:"page",at,total:3,replayed:0},
            {phase:"intake",at,action:"save",index:2,counts:{saved:1}}]},
            {...run,id:"test-archive",origin:"archive",steps:[{phase:"archive_render",at}]}]};
        const old=connectorItems;
        try{
          renderConnectors([active],true);
          const author=document.querySelector('[aria-label="Poll progress"][data-source="'+source.author_url+'"]').closest(".watched-author");
          const actions=author.querySelector(":scope > .panel-heading > .panel-actions");
          if(!actions?.querySelector(".author-edit-trigger")||!actions.textContent.includes("Poll now")||
             !actions.textContent.includes("Remove author")||!author.lastElementChild.matches(".source-polling"))
            throw Error("Source controls or live polling out of order");
          const hint="Live polling continues independently.";
          if(!author.textContent.includes(hint)||Array.from(author.querySelectorAll(".panel-actions")).some(el=>el.textContent.includes(hint)))
            throw Error("Archive hint should be outside the button row");
          const poll=author.querySelector(".source-steps[data-operation=poll]");
          const archive=author.querySelector(".source-steps[data-operation=archive]");
          if(!poll.textContent.includes("1 of 3 processed")||!archive.textContent.includes("Preparing archive document")
            ||poll.textContent.includes("Preparing archive document")||author.querySelector("progress"))
            throw Error("Unexpected concurrent ladders: "+author.textContent);
          for(const viewport of [poll.parentElement,archive]){
            const height=viewport.offsetHeight;
            const bottom=author.getBoundingClientRect().bottom;
            const list=viewport===archive?archive:poll;
            for(let i=0;i<20;i++)list.append(list.firstElementChild.cloneNode(true));
            if(!height||viewport.scrollHeight<=height||viewport.offsetHeight!==height||
               author.getBoundingClientRect().bottom!==bottom)throw Error("Source ladder shifted card");
            viewport.scrollTop=50;
            if(!viewport.scrollTop)throw Error("Source ladder cannot scroll");
            for(let i=0;i<20;i++)list.lastElementChild.remove();
          }
          const completed=n=>({...run,id:"finished-"+n,page:n,origin:"scheduled",finished_at:at,
            updated_at:at,outcome:"complete",steps:[{phase:"discovery",workload:"backfill",at},
              {phase:"timeline_fallback",at}]});
          const history=author.querySelector(".source-history"),list=history.lastElementChild;
          const request=(phase,host)=>({phase,host,at,ended_at:at,duration_ms:700,status:200});
          const hybrid={...completed(211),steps:[
            {phase:"discovery",workload:"backfill",thread_policy:"free_first",at},
            {...request("timeline","api.twexapi.io"),timeline:{number:96,returned:30,filtered_reposts:11,
              signature:"004deb3fab86",oldest:at,newest:at,estimated_credits:150}},
            {phase:"page",at,total:11,replayed:1},{phase:"intake",at,counts:{saved:11}},
            request("thread","api.fxtwitter.com"),request("media","pbs.twimg.com")]};
          syncLivePolls([{...active,live_polls:[hybrid]}]);
          if(poll.children.length<10||poll.scrollHeight>poll.parentElement.clientHeight+1)
            throw Error("Hybrid poll does not fit: "+poll.scrollHeight+" / "+poll.parentElement.clientHeight);
          const recent=Array.from({length:10},(_,i)=>completed(10-i));
          const idle={...active,source_runs:recent,live_polls:[]};
          syncLivePolls([idle]);
          if(!poll.textContent.includes("Thread unavailable")||list.children.length!==10||
             getComputedStyle(poll.parentElement).overscrollBehaviorY!=="auto")throw Error("Missing retained poll");
          const height=history.offsetHeight;
          list.scrollTop=50;
          const offset=list.scrollTop;
          list.children[2].open=true;
          for(let n=11;n<=13;n++){
            const next={...idle,source_runs:Array.from({length:10},(_,i)=>completed(n-i))};
            renderConnectors([next],true);
            if(!list.isConnected||!list.children[2].open||list.scrollTop!==offset)
              throw Error("Full connector refresh lost history position: "+offset+" -> "+list.scrollTop);
          }
          const jump=history.querySelector("button");
          if(!offset||list.scrollTop!==offset||list.firstChild.dataset.run!=="finished-10"||jump.hidden||jump.disabled||!jump.textContent.includes("3 new runs"))
            throw Error("New history displaced the current reader");
          jump.click();
          if(list.scrollTop||list.firstChild.dataset.run!=="finished-13"||height!==history.offsetHeight)
            throw Error("History failed to return to the newest poll "+JSON.stringify([list.scrollTop,list.firstChild.dataset.run,height,history.offsetHeight,jump.outerHTML]));
        }finally{renderConnectors(old,true);}
      });
      await rangeAuthor.getByRole("button",{name:"Pause archive"}).click();
      await rangeAuthor.getByRole("button",{name:"Edit archive…"}).click();
      await rangeDialog.getByText(/Saving keeps this archive paused/).waitFor();
      assert.equal(await rangeDialog.getByLabel("Archive method").inputValue(),"timeline");
      assert.equal(await rangeDialog.getByLabel("Archive post/thread lookup backend").inputValue(),"true");
      await rangeDialog.getByLabel("Archive timeline backend").selectOption("fxtwitter");
      await rangeDialog.getByRole("button",{name:"Save archive changes"}).click();
      await rangeAuthor.getByRole("button",{name:"Resume archive"}).waitFor();
      await rangeAuthor.getByRole("button",{name:"Edit archive…"}).click();
      assert.equal(await rangeDialog.getByLabel("Archive timeline backend").inputValue(),"fxtwitter");
      await rangeDialog.getByRole("button",{name:"Cancel"}).click();
      await recover.click();
      await rangeDialog.getByText(/Full history will stay paused/).waitFor();
      await rangeDialog.getByLabel("Period").selectOption("1");
      await rangeDialog.getByRole("button",{name:"Start archive"}).click();
      await rangeAuthor.getByText("Archive only",{exact:true}).waitFor({timeout:5000});
      await rangeAuthor.getByRole("button",{name:"Cancel recovery"}).click();
      await rangeAuthor.getByRole("button",{name:"Resume archive"}).waitFor();
      await rangeAuthor.getByText(/Recovery history · 1/).click({timeout:5000});
      await rangeAuthor.getByRole("region",{name:"Recovery history"}).getByText(/Cancelled/i).waitFor({timeout:5000});
      await rangeAuthor.getByRole("button",{name:"Edit archive…"}).click();
      await rangeDialog.getByLabel("Archive method").selectOption("search");
      assert.ok(await rangeDialog.getByLabel("Archive timeline backend").isHidden());
      await rangeDialog.getByLabel("Archive scope").selectOption("date",{timeout:3000});
      await rangeDialog.getByLabel("Archive back to").fill("2021-12-08");
      await rangeDialog.getByLabel("Archive scope").selectOption("all");
      await rangeDialog.getByRole("button",{name:"Save archive changes"}).click();
      await rangeAuthor.getByText("Dated search · TwexAPI",{exact:true}).waitFor({timeout:5000});
      assert.ok(await rangeAuthor.getByRole("button",{name:"Resume archive"}).isVisible());
      await providerView(card,"telemetry");
      const backendTabs=card.getByRole("navigation",{name:"Backend telemetry"});
      for(const label of ["TwexAPI","FxTwitter","Overview"]){
        await backendTabs.getByRole("button",{name:label,exact:true}).click();
        assert.equal(await card.locator(".connector-live-polls").isVisible(),label==="Overview");
        if(label!=="Overview"){
          await card.locator(".connector-backends .connector-activity-plot").waitFor();
          await card.getByText("Configured rate",{exact:true}).waitFor();
          await card.getByText("Effective rate",{exact:true}).waitFor();
        }else await card.getByText("Configured / effective per hour",{exact:true}).waitFor();
      }
      const exclusions=await page.evaluate(()=>{
        const at="2026-12-27T03:37:00Z";
        const timeline={number:3,returned:26,filtered_reposts:12,outside_window:14,
          oldest:"2026-09-19T02:00:00Z",newest:"2026-12-25T05:03:00Z",
          window_begin:"2026-12-26T23:27:00Z",window_end:at,estimated_credits:130};
        return livePollView({definition:{kind:"twitter"},status_at:at,enabled:true},
          {started_at:at,finished_at:at,origin:"scheduled",outcome:"complete",steps:[
            {phase:"discovery",workload:"live",boundary_check:true,at},
            {phase:"timeline",host:"api.twexapi.io",at,ended_at:at,duration_ms:10,status:200,timeline},
            {phase:"page",at,total:0,replayed:0}]}).rows.map(r=>r.detail).join(" ");
      });
      assert.match(exclusions,/Checking for out-of-order posts.*26 posts returned · 12 RTs filtered · 14 outside polling window.*Returned dates .*Poll window .*130 est. credits/);
      const ladder=await page.evaluate(()=>{
        const at=new Date().toISOString(),shared={phase:"timeline",at,ended_at:at,duration_ms:10,status:200};
        return livePollView({definition:{kind:"twitter"},status_at:at,enabled:true},
          {started_at:at,finished_at:at,origin:"manual",outcome:"complete",steps:[
            {...shared,host:"api.twexapi.io",api_status:403,response_id:"failed"},
            {at,phase:"fallback",target:"FxTwitter",detail:"TwexAPI request failed"},
            {...shared,host:"api.fxtwitter.com"}]}).rows;
      });
      assert.match(ladder.find(r=>r.error?.response_id==="failed").detail,/TwexAPI 403/);
      assert.ok(ladder.some(r=>r.label==="Fallback"));
      assert.ok(ladder.some(r=>r.detail.startsWith("FxTwitter · GET api.fxtwitter.com")));
      assert.ok(ladder.some(r=>r.label==="HTTP 200"));
      assert.equal(new Set(ladder.map(r=>r.key)).size,ladder.length);
      let sweepFixture=false,balance=0,showFallback=true,throttled=false,stagingFull=false,emptyPause=false,searchReplay=false;
      const failure={at:new Date().toISOString(),response_id:"a".repeat(32)};
      const throttle={...failure,response_id:"b".repeat(32),phase:"request",code:"rate_limited"};
      const recoveries=[{begin:"2026-01-01T00:00:00Z",end:"2026-01-02T00:00:00Z",finished_at:failure.at,
        status:"completed",include_replies:true,scanned:4,counts:{saved:4},estimated_credits:60}];
      await page.route("**/connectors/errors/"+throttle.response_id,route=>route.fulfill({json:{
        id:throttle.response_id,host:"api.twexapi.io",kind:"twitter",lane:"archive",status:429,
        body_text:"Rate limit exceeded. Retry after 12 seconds.",dispatch_gap_ms:1100,search_gap_ms:5100,
        write_gap_ms:1012,search_write_gap_ms:5023,connection_reused:true,retry_after_seconds:12,at:failure.at}}));
      await page.route("**/connectors/errors/"+failure.response_id,route=>route.fulfill({json:{
        id:failure.response_id,host:"api.twexapi.io",kind:"twitter",lane:"archive",status:401,
        endpoint:"/twitter/tweets-replies/page",body_note:"TwexAPI rejected authentication.",at:failure.at}}));
      await page.route("**/connectors/status",async route=>{
        const response=await route.fetch(),data=await response.json();
        data.items[0].twexapi={credits:balance,checked_at:new Date().toISOString(),exhausted:!balance,
          forecast:{remaining:balance,days_sampled:7,page_samples:30,pages:100,pages_with_lookups:80,
            lookups:2000,search_results:666,daily:{combined:500},days:{combined:20}}};
        if(showFallback){
          const item=data.items[0],source=item.authors[0],reason="TwexAPI HTTP 401";
          source.configured_backend="fxtwitter";
          source.enabled=item.enabled=true;
          source.freshness={status:"suspected",reason:"empty",expected_posts:2.34,pattern_source:"history",pattern_days:19,
            hourly_rates:Array.from({length:24},(_,i)=>i<6?0.1:2),quiet_hours_utc:[1,2,3,4,5],can_verify:!!balance,samples:32,catchup_pages:3,
            fx_recovery:"empty",verification_hours:1,check_at:new Date(Date.now()+1800000).toISOString()};
          if(sweepFixture){
            const digest="b".repeat(64);
            item.freshness_actions={start:{count:2,unlimited:0,digest},
              apply:{digest,sources:[{url:source.author_url,daily:500,incidents:1,missed:3,hours:72,peak:3,last_miss:failure.at,clean_checks:2}]}};
            if(sweepFixture!==true){
              const done=sweepFixture==="completed";
              item.freshness_actions=done?{retry:{count:1,digest},apply:{digest,sources:[{url:source.author_url,daily:500,incidents:2,missed:3,hours:0,peak:2,last_miss:failure.at,clean_checks:0}]}}:{control:digest};
              item.freshness_runs=[{id:"run",started_at:failure.at,status:sweepFixture,sources:{
                a:{url:source.author_url,status:"recovered",pages:1,credits:50,missed:3,counts:{saved:3},at:failure.at},
                b:{url:"https://x.com/Late",status:done?"inconclusive":"checking",pages:0,credits:0,missed:0,counts:{},at:failure.at}
              }}];
            }
            for(const [handle,status,enabled] of [["Late","recovered",true],["Quiet","quiet",true],["Paused","suspected",false]]){
              const author_url="https://x.com/"+handle;
              item.authors.push({...source,author_url,enabled,source_ref:handle,freshness:{...source.freshness,status}});
              item.definition.settings.accounts.push({...item.definition.settings.accounts[0],author_url,enabled});
            }
          }
          source.privacy_unknown=true;
          source.live_totals={saved:1068,replayed:31,pending:2};
          source.discovery={latest_published_at:new Date(Date.now()-330*60000).toISOString(),
            latest_observed_at:new Date().toISOString(),latest_origin:"verification"};
          const timeline={number:149,returned:25,filtered_reposts:24,signature:"0123456789ab",estimated_credits:125,
            oldest:"2026-01-02T12:00:00Z",newest:"2026-01-03T12:00:00Z"};
          source.timeline_sample={pages:1,returned:timeline.returned,reposts:timeline.filtered_reposts};
          source.window_summary={initial_backfill:true,begin:"2026-01-01T12:00:00Z",end:"2026-01-05T12:00:00Z",
            reached_at:timeline.newest,pages:149,counts:{saved:1}};
          source.history_retry={...source.window_summary,blocked:true,replay_pause:timeline.signature};
          source.verify_since=timeline.newest;source.verify_until="2026-01-04T12:00:00Z";
          item.backend_telemetry.find(b=>b.id==="twexapi").recent=[{timeline,
            at:failure.at,source:source.author_url.toLowerCase(),lane:"live",phase:"timeline",duration_ms:780}];
          source.archive={status:"running",counts:{saved:0,existing:0,skipped:0},pending:0,
            fallback_reason:reason,fallback_error:failure,last_backend:"twexapi",recovery_history:recoveries};
          item.live_polls=[{id:"test-fallback",source:source.author_url,origin:"archive",outcome:"complete",pages:0,
            pending:0,buffered:true,queued_pages:2,started_at:failure.at,finished_at:failure.at,steps:[
              {phase:"archive_prepare",workload:"archive",lookahead:true,during_live_intake:true,thread_policy:"free_first",at:failure.at},
              {phase:"timeline",host:"api.twexapi.io",at:failure.at,ended_at:failure.at,status:200,duration_ms:780,timeline},
              {at:failure.at,phase:"fallback",target:"twitter",detail:reason,failure}]}];
          if(stagingFull){
            item.enabled=true;
            const due_at=new Date(Date.now()+30000).toISOString();
            source.archive={...source.archive,fallback_reason:null,due_at,
              last_page:{...timeline,selected:0,outside_window:1},wait:{reason:"staging_capacity",until:due_at,
                capacity:{items:50,max_items:50,inbox_items:12,set_aside_items:38,capacity_reasons:["items"]}}};
            item.live_polls=[{...item.live_polls[0],id:"test-capacity",buffered:false,outcome:"deferred",due_at,
              wait_reason:"staging_capacity",steps:[item.live_polls[0].steps[0]]}];
          }else if(searchReplay){
            item.enabled=true;
            source.archive={...source.archive,status:"paused",paused_at:new Date(Date.now()-14*3600000).toISOString(),fallback_reason:null,pages:149,pending:17,
              options:{method:"search"},search:{begin:timeline.oldest,end:failure.at,window_begin:timeline.oldest,
                window_end:timeline.newest,estimated_credits:255,scanned:17},replay_pause:timeline.signature,
              replay_page:{number:150,lookahead:true,matches_previous:true,request_cursor_id:"ab123",
                window_begin:timeline.oldest,window_end:timeline.newest}};
            item.live_polls=[];
          }else if(emptyPause){
            item.enabled=true;
            source.archive={...source.archive,fallback_reason:null,status:"paused",replay_pause:"empty_pages",
              search_before:"2026-01-05T12:00:01.000000+00:00",shared_backfill:source.window_summary,
              last_page:{number:304,returned:0,filtered_reposts:0,selected:0,estimated_credits:5,has_more:true}};
            item.live_polls=[];
          }else if(throttled){
            item.enabled=true;
            const due_at=new Date(Date.now()+12000).toISOString();
            source.archive={...source.archive,fallback_reason:null,last_error:throttle,due_at,
              wait:{reason:"provider_cooldown",backend:"twexapi",until:due_at}};
            item.live_polls=[{...item.live_polls[0],id:"test-throttle",buffered:false,outcome:"failed",due_at,...throttle,
              steps:[{phase:"timeline",host:"api.twexapi.io",status:429,response_id:throttle.response_id,
                at:failure.at,ended_at:failure.at,duration_ms:300}]}];
          }
        }
        await route.fulfill({response,json:data});
      });
      await page.evaluate(()=>refreshConnectors());
      const notice=page.getByRole("button",{name:"Dismiss TwexAPI credits exhausted notification"});
      await notice.click();
      await page.evaluate(()=>refreshConnectors());
      assert.equal(await notice.isVisible(),false);
      balance=800;
      await page.evaluate(()=>refreshConnectors());
      await card.getByText(/800 credits as of/).waitFor();
      await backendTabs.getByRole("button",{name:"TwexAPI",exact:true}).click();
      await card.getByRole("region",{name:"TwexAPI balance projections"}).getByText("20",{exact:true}).waitFor();
      await card.getByRole("button",{name:"Check balance now"}).waitFor();
      const expectedPage=/Page 149 · #0123456789ab · 25 posts returned · 24 RTs filtered · .*2026.*125 est. credits/;
      await card.locator(".backend-requests").getByText(expectedPage).waitFor({timeout:4000});
      const requestLink=card.locator(".backend-requests a.poll-source-link");
      await requestLink.click({timeout:4000});
      const sourceDialog=card.locator("dialog.source-inspector[open]");
      await sourceDialog.waitFor({timeout:4000});
      assert.ok(await sourceDialog.getByRole("heading",{name:"Live monitoring"}).isVisible());
      assert.ok(await sourceDialog.getByText("Recovery mode",{exact:true}).isVisible());
      assert.ok(await sourceDialog.getByText(/Account privacy unknown/).isVisible());
      assert.ok(await sourceDialog.getByText("Stale · no eligible posts",{exact:true}).isVisible());
      const pattern=sourceDialog.locator(".posting-pattern");
      const patternToggle=sourceDialog.locator("summary").filter({hasText:"Hourly posting pattern"});
      await patternToggle.click({timeout:3000});
      assert.equal(await pattern.locator('[role="img"]').count(),24);
      assert.equal(await pattern.locator(".quiet-hour").count(),5);
      assert.equal(await pattern.locator('[aria-current="time"]').count(),1);
      await pattern.locator(".quiet-hour").first().hover({timeout:3000});
      assert.match(await sourceDialog.locator(".pattern-readout").innerText(),/0.10 posts\/h · Quiet/);
      await patternToggle.click({timeout:3000});
      const nextCheck=sourceDialog.locator(".sheet-rows div").filter({hasText:"Next TwexAPI verification"}).locator("time");
      assert.match(await nextCheck.innerText(),/in \d+ min/);
      assert.ok(await nextCheck.getAttribute("title"));
      assert.match(await sourceDialog.locator(".live-intake-totals").innerText(),/1.068 saved · 31 already known · 2 pending/);
      await sourceDialog.locator(".sheet-rows").getByText("Possible gap",{exact:true}).waitFor({timeout:2000});
      assert.match(await sourceDialog.locator(".sheet-rows div").filter({hasText:"Expected since latest post"}).innerText(),/2[.,]3 posts/);
      await sourceDialog.getByRole("button",{name:"Verify freshness",exact:true}).click({timeout:2000});
      const verifyDialog=page.getByRole("dialog",{name:/Verify freshness for/});
      assert.ok(await verifyDialog.getByText(/5 credits per returned post/).isVisible());
      const sampleResult=await sourceDialog.evaluate(panel=>panel.timeline.item);
      sampleResult.authors[0].freshness={status:"recovered",missed:2,verified_at:new Date().toISOString()};
      const samplePath="**/connectors/"+sampleResult.id+"/actions";
      let verificationRequest;
      await page.route(samplePath,async route=>{
        verificationRequest=route.request().postDataJSON();
        await route.fulfill({json:sampleResult});
      },{times:1});
      assert.ok(await verifyDialog.getByText(/allow up to 3 extra pages/).isVisible());
      await verifyDialog.getByRole("button",{name:"Verify and catch up"}).click();
      await sourceDialog.locator(".author-command").filter({hasText:/TwexAPI checked one page · 2 late posts/}).waitFor({timeout:3000});
      assert.equal(verificationRequest.verify_freshness,true);
      assert.equal(verificationRequest.author_url,sampleResult.authors[0].author_url);
      assert.ok(await sourceDialog.getByRole("heading",{name:"Historical archive",exact:true}).isVisible());
      assert.ok(await sourceDialog.locator(".sheet-head").getByText("Accepted / discovered",{exact:true}).isVisible());
      const originalViewport=page.viewportSize();
      for(const width of [1240,390]){
        await page.setViewportSize({width,height:860});
        const [left,right]=await sourceDialog.locator(".sheet-pair>section").evaluateAll(nodes=>nodes.map(n=>n.offsetTop));
        assert.equal(left===right,width===1240);
        assert.ok(await sourceDialog.evaluate(el=>el.scrollWidth<=el.clientWidth+1),"Author sheet overflow at "+width);
        await sourceDialog.evaluate(panel=>{
          const {host,item,source,data}=panel.timeline;
          renderAuthorTimeline(host,item,source,{...data,latest_saved_published_at:"2025-12-25T11:58:00Z"});
          const latest=panel.querySelector(".author-latest-discovered");
          if(!latest.querySelector("time")?.title.includes("during TwexAPI verification"))
            throw Error("Missing discovery time and origin");
          if(latest.innerText!=="Latest 5 h 30 min ago"||latest.scrollWidth>latest.clientWidth+1||
             latest.offsetHeight>parseFloat(getComputedStyle(latest).lineHeight)+1)
            throw Error("Missing inline discovery time: "+latest.innerText);
          renderAuthorTimeline(host,item,source,data);
        });
      }
      await page.setViewportSize(originalViewport);
      await sourceDialog.locator(".xt-flow").getByText(/2020/).first().waitFor({timeout:4000});
      await sourceDialog.evaluate(panel=>{
        const {host,item,source,data}=panel.timeline;
        const date="2026-01-02T10:30:00Z";
        renderAuthorTimeline(host,item,source,{...data,latest_saved_published_at:date});
        const latest=panel.querySelector(".sheet-pair .author-latest-saved");
        if(latest.innerText!=="Latest saved "+shortDate(date)||!latest.closest(".sheet-note")||!latest.offsetHeight)
          throw Error("Missing saved post publication time");
        const recent=new Date(Date.now()-330*60000).toISOString();
        renderAuthorTimeline(host,item,source,{...data,latest_saved_published_at:recent});
        if(latest.innerText!=="Latest saved 5 h 30 min ago"||!latest.querySelector("time")?.title)
          throw Error("Missing relative saved time");
        if(!panel.querySelector('[data-author-command="verify"]')||!panel.innerText.includes("Post freshness"))
          throw Error("Missing post freshness controls");
        renderAuthorTimeline(host,item,source,data);
      });
      await sourceDialog.getByLabel("More author actions").click();
      await sourceDialog.getByRole("button",{name:"Remove author",exact:true}).waitFor({timeout:2000});
      await page.keyboard.press("Escape");
      assert.ok(await sourceDialog.isVisible());
      assert.equal(await sourceDialog.locator(".sheet-menu").evaluate(menu=>menu.open),false);
      await page.context().grantPermissions(["clipboard-read","clipboard-write"],{origin:new URL(page.url()).origin});
      const copied=page.waitForResponse(r=>r.url().includes("/connectors/twitter/debug?"),{timeout:5000});
      await sourceDialog.getByRole("button",{name:"Copy debug info",exact:true}).click({timeout:4000});
      assert.equal((await copied).status(),200);
      await page.waitForFunction(async()=> (await navigator.clipboard.readText()).includes("docsrc-x-author-debug-v1"),null,{timeout:4000});
      const debugSnapshot=JSON.parse(await page.evaluate(()=>navigator.clipboard.readText()));
      assert.equal(debugSnapshot.author.author_url.toLowerCase(),"https://x.com/fixture");
      assert.ok(debugSnapshot.time_zone&&debugSnapshot.cached_profile.joined_at);
      assert.ok(debugSnapshot.live&&debugSnapshot.history&&debugSnapshot.receipts&&debugSnapshot.backends.twexapi);
      assert.doesNotMatch(JSON.stringify(debugSnapshot),/x\.com\/other/i);
      const usage=sourceDialog.locator("summary").filter({hasText:"Usage and estimates"});
      await usage.evaluate(el=>el.scrollIntoView({block:"center"}));
      await usage.hover();
      await page.mouse.down();
      try{
        await page.evaluate(()=>{
          connectorViewportMovedAt=-Infinity;
          if(!connectorViewportMoving())throw Error("A pending click must survive background refresh");
        });
      }finally{await page.mouse.up();}
      assert.ok(await usage.evaluate(el=>el.parentElement.open));
      const estimateBox=sourceDialog.getByRole("region",{name:"TwexAPI · full history estimate"});
      const estimateText=await estimateBox.innerText();
      assert.match(estimateText,/25 posts · 1 page/);
      assert.match(estimateText,/24 reposts \(96%\)/);
      assert.match(estimateText,/118.518 reposts/);
      assert.match(estimateText,/4.938 originals \+ replies/);
      assert.match(estimateText,/617.280 credits/);
      assert.match(estimateText,/74.070 credits/);
      assert.match(estimateText,/Dated search saves about 543.210 credits/);
      await estimateBox.evaluate(box=>{
        for(const width of [300,520,880]){
          box.style.width=width+"px";
          const cells=[...box.querySelectorAll("dd")];
          if(box.scrollWidth>box.clientWidth+1)throw Error("Estimate overflow at "+width);
          if(new Set(cells.map(cell=>cell.offsetTop)).size!== (width===880?1:width===520?2:4))
            throw Error("Misaligned archive estimates at "+width);
        }
        box.style.width="";
      });
      await sourceDialog.locator(".x-timeline summary").click();
      await sourceDialog.locator(".window-progress").getByText("50%",{exact:true}).waitFor({timeout:4000});
      await sourceDialog.locator(".xt-flow").getByText(/Account created/).first().waitFor({timeout:4000});
      const chart=sourceDialog.locator(".xt-heading").last();
      await chart.evaluate(el=>el.scrollIntoView({block:"start"}));
      const topBefore=(await chart.boundingBox()).y;
      await page.evaluate(()=>{for(let i=0;i<3;i++)renderConnectors(connectorItems,true);});
      assert.ok(Math.abs((await chart.boundingBox()).y-topBefore)<2,"Source card jumped during refresh");
      assert.ok(await page.locator("#operation-notices .operation-notice:not([hidden]) time[datetime]").count());
      await sourceDialog.getByRole("button",{name:"Resume backfill"}).waitFor({timeout:4000});
      await sourceDialog.getByText(/Repeated page #0123456789ab/).waitFor({timeout:4000});
      await sourceDialog.locator("summary").filter({hasText:"Routing and diagnostics"}).click();
      assert.ok(await sourceDialog.locator(".xt-lanes").isVisible());
      const checkRecoveryRefresh=async parent=>{
        const summary=parent.locator("summary").filter({hasText:"Recovery history"});
        const history=parent.getByRole("region",{name:"Recovery history"});
        await summary.click();
        await history.waitFor({timeout:4000});
        const finished=history.locator("tbody tr").first().locator("td").first();
        assert.match(await finished.innerText(),/ · Completed$/);
        assert.equal(await finished.locator("time").getAttribute("datetime",{timeout:2000}),failure.at);
        const top=await parent.evaluate(el=>el.scrollTop);
        recoveries.push({...recoveries[0],finished_at:new Date(Date.parse(failure.at)-60000*recoveries.length).toISOString()});
        await page.evaluate(()=>refreshConnectors());
        assert.equal(await summary.innerText(),"Recovery history · "+recoveries.length);
        assert.ok(await history.isVisible(),"Recovery history closed on refresh");
        assert.equal(await history.locator("tbody tr").count(),recoveries.length);
        assert.equal(await parent.evaluate(el=>el.scrollTop),top);
        assert.ok(await summary.evaluate(el=>el===document.activeElement));
        await page.keyboard.press("Enter");
        recoveries.pop();
        await page.evaluate(()=>refreshConnectors());
        assert.equal(await summary.innerText(),"Recovery history · "+recoveries.length);
        assert.equal(await history.isVisible(),false);
      };
      await checkRecoveryRefresh(sourceDialog);
      const checkHistoryRefresh=selector=>page.evaluate(async selector=>{
        const previous=connectorItems,item=previous[0];
        const sample=item.live_polls[0];
        const render=n=>renderConnectors([{...item,live_polls:Array.from({length:10},(_,i)=>({
          ...sample,id:"scroll-"+(n-i),page:n-i}))}],true);
        try{
          render(10);
          const panel=document.querySelector(selector);
          const list=panel.lastElementChild;
          list.children[3].open=true;
          const focus=list.children[3].firstElementChild;
          focus.focus({preventScroll:true});
          list.scrollTop=list.scrollHeight;
          const top=list.scrollTop;
          if(!top)throw Error("Missing scrollable history in "+selector);
          const inspector=panel.closest("dialog");
          if(inspector)inspector.scrollTop=inspector.scrollHeight;
          const position=inspector?.scrollTop;
          render(11);
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
          if(!list.isConnected||list.scrollTop!==top||!list.children[3].open||
             position!==inspector?.scrollTop||list.firstChild.dataset.run!=="scroll-10")
            throw Error("Lost history at bottom of "+selector);
          if(inspector&&document.activeElement!==focus)throw Error("Lost focused run during refresh");
          const jump=panel.querySelector("h5 button");
          if(jump.disabled||jump.hidden)throw Error("Cannot jump to newest poll in "+selector);
          jump.click();
          if(list.scrollTop||list.firstChild.dataset.run!=="scroll-11")throw Error("Stale history in "+selector);
        }finally{renderConnectors(previous,true);}
      },selector);
      await checkHistoryRefresh("dialog.source-inspector[open] .source-history");
      await sourceDialog.evaluate(async panel=>{
        const original=connectorItems,previousCall=call,previousRefresh=refreshConnectors;
        const item=structuredClone(original[0]),source=item.authors[0];
        const get=selector=>panel.querySelector(selector);
        const redraw=()=>renderConnectors([item],true);
        // Hold the real button handlers between dispatch and receipt, including
        // a status redraw while the server hasn't committed the command yet.
        let reply;
        try{
          item.enabled=true;
          source.live_requests={in_flight:{twitter:1},peak_60s:1};
          source.archive.throughput={in_flight:{twexapi:2,twitter:1},peak_60s:4,posts:10,requests:7,workers:5};
          source.archive.search_buffer={used:2,limit:3,state:"ready"};
          source.archive.options={hybrid_threads:true};
          source.archive.wait={reason:"live_slots_reserved",backend:"twitter",endpoint:"lookup"};
          redraw();
          const traffic=()=>[...panel.querySelectorAll(".sheet-pair dt")].filter(dt=>dt.textContent==="Requests in flight")
            .map(dt=>dt.nextElementSibling.textContent);
          if(traffic().join("|")!=="1 FxTwitter · Peak 1 (60 s)|2 TwexAPI + 1 FxTwitter · Peak 4 (60 s)")
            throw Error("Missing concurrent requests "+traffic());
          source.archive.throughput.in_flight={};
          redraw();
          if(traffic()[1]!=="0 · Peak 4 (60 s)"||!get(".sheet-pair .buffer-slots")?.closest("dd").textContent.includes("2 / 3 pages"))
            throw Error("Stale request count or misplaced buffer");
          get(".sheet-tabs button:nth-child(3)").click();
          get(".author-coverage button").click();
          const headline=".author-coverage .sheet-title";
          get(headline).scrollIntoView({block:"start"});
          const y=get(headline).getBoundingClientRect().top;
          source.history_retry=null;
          source.acceptance={accepted:251,discovered:500};
          redraw();
          if(!get(".sheet-head").innerText.includes("251 / 500 (50%)"))throw Error("Stale header acceptance totals");
          if(Math.abs(get(headline).getBoundingClientRect().top-y)>1||
              !get(".x-timeline.show-cursors")||get(".sheet-tabs [aria-pressed=true]").innerText!=="Archive")
            throw Error("Lost reading position, cursor toggle or filter during a height change");
          if(!get(".activity-listing").textContent.includes("2/3 pages buffered")||
              !get(".activity-lookup").textContent.includes("FxTwitter"))throw Error("Missing search or lookup status");
          const beforeLoop=source.archive;
          const retryEnd="2026-01-03T02:11:43Z";
          source.archive={...beforeLoop,pages:51,pending:7,queued_pages:1,queued_items:20,wait:null,
            replay_pause:"0123456789ab",search_buffer:{used:2,limit:3,state:"pagination_paused"},
            pagination_pause:{retry_until:retryEnd,thread_policy:"free_first"}};
          redraw();
          const archiveCard=()=>get(".sheet-pair>section:last-child").innerText;
          if(!archiveCard().includes("Pagination paused")||!archiveCard().includes("27 pending")||
              !archiveCard().includes("Processing buffered posts · FxTwitter first")||
              !get(".activity-listing").innerText.includes("Pagination paused")||
              !get(".activity-lookup").innerText.includes("FxTwitter")||
              !get(".activity-lookup").innerText.includes("27 items")||
              get("[data-archive-primary]").innerText!=="Pause archive")throw Error(archiveCard());
          source.archive={...beforeLoop,wait:null,search:{window_begin:"2026-01-03T00:00:00Z",window_end:retryEnd,
            begin:"2026-01-01T00:00:00Z",end:"2026-01-04T00:00:00Z",estimated_credits:300,scanned:20},
            narrowed_search:{page:53,reason:"0123456789ab",begin:"2026-01-03T00:00:00Z",end:retryEnd}};
          redraw();
          if(!archiveCard().includes("Narrowed search")||archiveCard().includes("Pagination paused")||
              !panel.textContent.includes("Last automatic retry"))throw Error(archiveCard());
          source.archive=beforeLoop;
          redraw();
          refreshConnectors=async()=>{};
          call=(path,body)=>path.endsWith("/actions")||path.endsWith("/connectors/configure")?
            new Promise(resolve=>{reply=resolve;}):previousCall(path,body);
          const click=selector=>get(selector).onclick({currentTarget:get(selector),target:get(selector),preventDefault(){}});
          const pausing=click("[data-archive-primary]");
          redraw();
          if(!get("[data-archive-primary]").disabled||!get(".archive-receipt").textContent.includes("Pausing"))
            throw Error("Archive pause missing pending state");
          const updated=structuredClone(item);
          Object.assign(updated.authors[0].archive,{status:"paused",last_control:{action:"archive_pause",at:new Date().toISOString()}});
          reply(updated);
          await pausing;
          if(get("[data-archive-primary]").textContent!=="Resume archive"||
              !get(".archive-receipt").textContent.includes("Paused manually"))throw Error("Archive receipt delayed");
          const poll=click("[data-author-command=poll]");
          renderConnectors(connectorItems,true);
          if(!get("[data-author-command=poll]").disabled||!get(".author-command").textContent.includes("Poll requested"))
            throw Error("Lost pending live poll");
          reply(updated);
          await poll;
          if(get("[data-author-command=poll]").disabled||!get(".author-command").textContent.includes("completed"))
            throw Error("Live poll receipt delayed: "+get(".author-command").textContent);
          const pauseAuthor=click("[data-author-command=pause]");
          if(!get(".author-command").textContent.includes("Pausing monitoring"))throw Error("Missing author pause request");
          const paused=structuredClone(updated);
          paused.authors[0].enabled=false;
          paused.definition.settings.accounts[0].enabled=false;
          reply(paused);
          await pauseAuthor;
          if(!get("[data-author-command=resume]")||!get(".author-command").textContent.includes("Monitoring paused"))
            throw Error("Author controls did not update from the response");
          get(".sheet-tabs button").click();
          source.archive=null;
          redraw();
          if(!get("select[aria-label='Archive options']")||!get(".source-results")||!get(".connector-poll-tier")||
              get(".sheet-pair").innerText.includes("NaN"))throw Error("Missing controls or stats before first archive");
          panel.scrollTop=panel.scrollHeight;
          get(".author-edit-trigger").click();
          const form=get(".connector-inline-editor form");
          if(!form||panel.scrollTop>1)throw Error("Editor opened outside the visible area");
          redraw();
          if(!form.isConnected)throw Error("Lost editor during refresh");
          get(".author-edit-trigger").click();
        }finally{
          call=previousCall;refreshConnectors=previousRefresh;
          syncConnectorProgressNotices(original);
          renderConnectors(original,true);
        }
      });
      await page.evaluate(()=>{
        const parent=document.body.appendChild(document.createElement("section"));
        parent.className="x-timeline";
        const begin="2026-12-25T01:00:00Z",middle="2026-12-25T13:00:00Z",end="2026-12-26T01:00:00Z";
        const source={source_ref:"demo",author_url:"https://x.com/fixture",enabled:true,window_begin:begin,window_end:end,
          archive:{status:"paused",pages:27,replay_pause:"empty_pages",resumed_from:middle}};
        const item={definition:{kind:"twitter"},enabled:true,status_at:end,authors:[source]};
        const data={head:middle,segments:[{begin,end:middle,kind:"gap",posts:0},{begin:middle,end,kind:"live",posts:12}],
          cursors:[{role:"Archive",id:"0123456789abcdef",backend:"twexapi",at:middle}],
          trace:{begin:middle,end,total:1,credits:130,pages:[{number:1,backend:"twexapi",oldest:begin,newest:middle,
            decision:"crossed_window",returned:26,filtered_reposts:12,outside_window:14,estimated_credits:130}]}};
        try{
          renderAuthorTimeline(parent,item,source,data);
          for(const label of ["Paused · stalled on empty pages","#0123456789abcdef","Unconfirmed gap","12 local posts","14 outside polling window","Stopped at window start"])
            if(!parent.textContent.includes(label))throw Error("Missing timeline detail "+label);
          const originalAction=archiveAction,ready=twexReady;
          const starts=[];
          try{
            twexReady=true;
            archiveAction=(...args)=>starts.push(args);
            item.definition.settings={accounts:[{author_url:source.author_url,include_replies:false,include_reposts:true}]};
            const dialog=()=>document.querySelector('dialog[open][aria-label="Archive history"]');
            const exact={...data.segments[0],begin:begin.replace("00Z","00.000123Z"),end:middle.replace("00Z","00.456789Z")};
            const redraw=()=>renderAuthorTimeline(parent,item,source,{...data,segments:[exact,data.segments[1]]});
            redraw();
            parent.querySelector(".xt-gap strong").click();
            const preview=dialog();
            redraw();
            if(starts.length||!preview||preview!==dialog()||preview.querySelector("select").value!=="selected"||
                !preview.textContent.includes("End exclusive")||!preview.textContent.includes("15 credits")||
                preview.querySelector('[aria-label="Include replies"]').checked||!preview.querySelector('[aria-label="Include reposts"]').checked)
              throw Error("Gap preview lost its dates or filters");
            [...preview.querySelectorAll("button")].find(b=>b.textContent==="Cancel").click();
            parent.querySelector('[data-kind="live"] .xt-recover').click();
            if(!dialog().querySelector(".primary").disabled)throw Error("Recheck must require confirmation");
            dialog().close();
            source.archive.status="running";
            redraw();
            parent.querySelector(".xt-gap button").click();
            if(!dialog().querySelector(".primary").disabled||!dialog().textContent.includes("Pause the archive")||starts.length)
              throw Error("Range preview should never replace running work");
            dialog().close();
            source.archive.status="paused";
            redraw();
            parent.querySelector(".xt-gap button").click();
            dialog().querySelector(".primary").click();
            const request=starts[0]?.[3];
            if(starts.length!==1||starts[0][2]!=="archive_start_range"||request.begin!==exact.begin||request.end!==exact.end||
                request.include_replies||!request.include_reposts)throw Error("Paid recovery changed interval or filters");
          }finally{archiveAction=originalAction;twexReady=ready;}
          source.archive={status:"running",pages:27};
          renderAuthorTimeline(parent,item,source,{head:end,target:begin,cursors:[],segments:[
            {begin,end:middle,kind:"archive",method:"search",posts:7},
            {begin:middle,end,kind:"archive",method:"pagination",handoff:true,posts:5}]});
          const coverage=parent.querySelector(".xt-flow").textContent;
          if(!coverage.includes("Dated search")||!coverage.includes("Timeline pagination")||
             !coverage.includes("Switched to dated search here")||coverage.includes("backfill"))throw Error(coverage);
          source.freshness={status:"behind",catchup_pages:0,catchup:{gap_begin:begin,gap_end:middle,pages:12,used:11,next_at:end}};
          renderAuthorTimeline(parent,item,source,{head:begin,cursors:[{role:"TwexAPI catch-up",
            id:"feedfacefeedface",backend:"twexapi",at:middle}],segments:[
            {begin,end:middle,kind:"catchup",posts:3},{begin:middle,end,kind:"verified",posts:12}]});
          const gap=parent.querySelector("[data-kind=catchup]").textContent;
          for(const label of ["Open gap · TwexAPI catch-up","Cursor saved","3 posts","#feedfacefeedface"])
            if(!gap.includes(label))throw Error(gap);
          if(!parent.querySelector("[data-kind=verified]").textContent.includes("TwexAPI verified"))throw Error("Missing paid span");
          const dates=[0,1,2,3,4,5].map(h=>new Date(Date.parse(begin)+h*3600000).toISOString());
          const checks=[
            {kind:"inferred",evidence:"inferred"},{kind:"live",evidence:"unknown"},
            {kind:"live",evidence:"fxtwitter"},{kind:"live",evidence:"twexapi"},
            {kind:"archive",method:"search",evidence:"twexapi"}];
          renderAuthorTimeline(parent,item,source,{head:dates[0],cursors:[],segments:checks.map((r,i)=>({
            ...r,begin:dates[i],end:dates[i+1],posts:3}))});
          const ladder=parent.querySelector(".xt-flow");
          const tags=Array.from(ladder.querySelectorAll(".xt-interval .state-pill"),n=>n.innerText);
          if(tags.join("|")!=="Inferred|Provider unknown|FxTwitter only|TwexAPI verified|TwexAPI verified")
            throw Error("Unexpected evidence labels "+tags);
          const marks=[...ladder.children].map(li=>getComputedStyle(li.querySelector("i"),"::before").background);
          if(new Set([marks[0],marks[2],marks[3]]).size!==3||marks[3]!==marks[4])throw Error("Coverage markers are ambiguous");
          ladder.style.width="300px";
          if(ladder.scrollWidth>ladder.clientWidth+1)throw Error("Coverage markers overflow");
          delete source.freshness;
          item.live_polls=["archive","scheduled"].map((origin,i)=>({origin,source_ref:"demo",started_at:end,
            steps:[{phase:i?"thread":"timeline",host:i?"api.fxtwitter.com":"api.twexapi.io",seconds:40,at:end}]}));
          renderAuthorTimeline(parent,item,source,data);
          for(const label of ["Live ↓ · Working","Archive ↑ · Working","Thread request","Timeline request"])
            if(!parent.textContent.includes(label))throw Error("Missing timeline activity "+label);
          if(parent.textContent.includes("stalled on empty pages"))throw Error("Stale stall marker");
          item.live_polls=[];
          source.archive.wait={reason:"live_poll_due",backend:"fxtwitter",endpoint:"lookup"};
          source.archive.search_buffer={used:2,limit:3,state:"ready"};
          renderAuthorTimeline(parent,item,source,data);
          if(!parent.innerText.includes("Thread lookups waiting · FxTwitter reserved for live polling")||
              !parent.innerText.includes("Search ready to fetch ahead · 2/3 pages buffered"))throw Error(parent.innerText);
          source.archive.search_buffer={used:3,limit:3,state:"full"};
          renderAuthorTimeline(parent,item,source,data);
          if(!parent.innerText.includes("Search waiting for processing · 3/3 pages buffered"))throw Error(parent.innerText);
          source.window_begin=source.window_end=null;
          source.author_url="https://x.com/legacy_fixture";
          source.window_summary={begin:middle,end,pages:1,counts:{}};
          source.timeline_checked={};
          source.archive={status:"paused",options:{method:"search"},account_joined:"2021-12-08T12:00:00Z",join_estimated:true};
          item.live_polls=[];
          data.segments.unshift({begin:null,end:begin,kind:"earlier",posts:0});
          const host=document.createElement("div");
          parent.replaceChildren(host);
          connectorWindowStats(parent,source,"fixture",item);
          renderAuthorTimeline(host,item,source,data);
          const details=parent.querySelector("details");
          if(!details||details.open||parent.textContent.split("Last live window").length!==2||
              !parent.innerText.includes("130 est. credits")||parent.innerText.includes("14 outside polling window")||
              !parent.innerText.includes("Estimated from account ID")||!parent.innerText.includes("2021"))
            throw Error("Unexpected live window summary "+parent.innerText);
          details.querySelector("summary").click();
          renderAuthorTimeline(host,item,source,data);
          if(!details.open||!parent.innerText.includes("14 outside polling window")||!parent.innerText.includes("Last successful page"))
            throw Error("Live poll details lost on refresh");
          for(const width of [300,900]){
            parent.style.width=width+"px";
            if(parent.scrollWidth>parent.clientWidth+1)throw Error("Timeline overflow at "+width);
          }
        }finally{parent.remove();}
      });
      assert.ok(await page.locator("#operation-notices").getByText(/backfill paused/i).count());
      await page.keyboard.press("Escape");
      await sourceDialog.waitFor({state:"hidden",timeout:4000});
      await page.evaluate(()=>refreshConnectors());
      assert.equal(await requestLink.isVisible(),true);
      assert.match(page.url(),/section=telemetry&backend=twexapi/);
      await backendTabs.getByRole("button",{name:"Overview",exact:true}).click();
      await checkHistoryRefresh(".connector-live-polls .poll-history");
      await card.locator(".backend-comparison").evaluate(table=>{
        const group=table.closest(".connector-group");
        const columns=()=>[...group.querySelectorAll(".backend-comparison th")].map(th=>th.offsetWidth);
        group.style.maxWidth="540px";
        const before=columns(),height=table.offsetHeight;
        table.scrollLeft=120;
        assertScroll(table);
        function assertScroll(node){
          if(node.scrollLeft!==120)throw Error("Backend comparison scroll "+[node.scrollLeft,node.clientWidth,node.scrollWidth]);
        }
        const copy=structuredClone(connectorItems);
        const clock=Date.now();
        if(compactTime(clock+3000000,clock,true)!=="in 50 min"||compactTime(clock-5000,clock)!=="5 sec ago"||
            compactTime(clock+400,clock,true)!=="in <1 sec"||compactTime(clock-1000,clock,true)!=="Now")throw Error("Wrong relative time");
        for(const service of copy[0].backend_telemetry){
          service.next_at="2099-12-31T23:59:00Z";service.active=false;
          service.counts.requests=900000;
        }
        renderConnectors(copy,true);
        const after=group.querySelector(".backend-comparison");
        if(height!==after.offsetHeight||JSON.stringify(columns())!==JSON.stringify(before))
          throw Error("Backend comparison moved on refresh");
        assertScroll(after);
        const stamp=after.querySelector("time");
        if(!stamp.title||!stamp.textContent.startsWith("in ")||stamp.offsetHeight>parseFloat(getComputedStyle(stamp).lineHeight)*1.5)
          throw Error("Unstable next slot timestamp");
        group.style.maxWidth="";
        const panel=document.createElement("div");
        group.querySelector(".connector-backends").append(panel);
        const b=copy[0].backend_telemetry.find(s=>s.id==="twexapi");
        const layout=()=>{
          panel.replaceChildren();
          backendRates(panel,b,copy[0]);
          return JSON.stringify([...panel.querySelectorAll("dt")].map(dt=>[dt.innerText,dt.offsetLeft,dt.offsetTop]));
        };
        try{
          Object.assign(b.rate,{level:0,endpoint_next_at:{}});
          b.next_at=copy[0].status_at;
          const ready=layout();
          if(!panel.innerText.includes("—"))throw Error("Missing placeholder");
          Object.assign(b.rate,{level:2,successes:2,recovery_successes:10,endpoint_next_at:{search:"2099-01-01T00:00:00Z"}});
          b.rate.automatic.reported_per_minute=999;
          b.next_at="2099-01-01T00:00:00Z";
          if(ready!==layout())throw Error("Rate fields shifted during backoff");
          const fact=label=>[...panel.querySelectorAll("dt")].find(dt=>dt.innerText===label)?.nextElementSibling.innerText;
          b.rate.start_timing={starts:26,mean_ms:2300,longest_ms:11290,excess_ms:15000,idle_excess_ms:7600};
          if(ready!==layout()||fact("Mean start gap · 60 s")!==formatNumber(2300)+" ms"||
             fact("Longest start gap · 60 s")!==formatNumber(11290)+" ms"||
             fact("Time beyond spacing · 60 s")!==formatNumber(15000)+" ms"||
             fact("Of which idle · 60 s")!==formatNumber(7600)+" ms")throw Error("Start timing missing or shifted");
          b.rate.start_timing={starts:1};
          if(ready!==layout()||fact("Time beyond spacing · 60 s")!=="—")throw Error("Stale start timing");
          Object.assign(b.rate,{interval_seconds:1.035,level:0,successes:7,recovery_successes:32,
            probe:{samples:50,minimum:48,window_seconds:120,eligible:true,throttles:1,unavailable:1,confirmation_windows:1},
            spacing:{status:"testing",working_seconds:1.04,rejected_seconds:1}});
          if(ready!==layout()||fact("Current spacing")!==formatNumber(1035)+" ms"||
             fact("Probe pace")!=="Normal"||fact("Probe health")!=="Healthy · 50 requests in 2 min"||fact("Probe errors")!=="4% · 1 × 429 · 1 × 5xx"||
             fact("Last working spacing")!==formatNumber(1040)+" ms"||fact("Spacing status")!=="Testing · 7 / 32 successes")
            throw Error("Live spacing test missing or rounded");
          Object.assign(b.rate,{interval_seconds:1.1,successes:1,recovery_successes:4});
          b.rate.spacing.status="rechecking";
          b.rate.probe.jitter_margin_ms=60;
          if(ready!==layout()||fact("Probe pace")!=="Testing +60 ms"||fact("Current spacing")!==formatNumber(1100)+" ms"||
             fact("Last working spacing")!==formatNumber(1040)+" ms")throw Error("Wider spacing test missing or shifted");
          b.rate.probe.jitter_margin_ms=0;
          b.rate.probe.accelerated=true;
          if(ready!==layout()||fact("Probe pace")!=="Accelerated")throw Error("Accelerated probe missing or shifted");
          b.rate.probe.accelerated=false;
          b.rate.probe.exploring=true;
          if(ready!==layout()||fact("Probe pace")!=="Exploring")throw Error("Exploratory probe missing or shifted");
          b.rate.probe.exploring=false;
          Object.assign(b.rate.probe,{confirmation_windows:4,steady:4,retest_successes:128});
          Object.assign(b.rate,{interval_seconds:1.04,successes:0,
            spacing:{status:"learned",working_seconds:1.04,rejected_seconds:1.035}});
          if(ready!==layout()||fact("Current spacing")!==formatNumber(1040)+" ms"||
             fact("Probe pace")!=="Cautious · 4 / 128 to retest"||
             fact("Rejected spacing")!==formatNumber(1035)+" ms"||fact("Spacing status")!=="Learned")
            throw Error("Learned spacing did not refresh");
          Object.assign(b.rate.probe,{steady:129,eligible:false});
          if(ready!==layout()||fact("Probe pace")!=="Cautious · Success target met"||
             !fact("Probe health").startsWith("Paused"))throw Error("Probe health must still allow a retest");
          Object.assign(b.rate,{successes:2,recovery_successes:4});
          b.rate.spacing.status="rechecking";
          if(ready!==layout()||fact("Spacing status")!=="Rechecking · 2 / 4 successes"||
             fact("Current spacing")!==formatNumber(1040)+" ms")throw Error("Recheck lost its working interval");
        }finally{panel.remove();}
      });
      await page.goBack();
      await requestLink.waitFor({timeout:5000});
      await page.goForward();
      await card.locator(".backend-comparison").waitFor({timeout:5000});
      await providerView(card,"sources");
      await card.locator(".monitor-table table").evaluate(table=>{
        const widths=()=>Array.from(table.rows[0].cells,c=>c.offsetWidth).join();
        const before=widths(),old=connectorItems,items=structuredClone(old);
        try{
          const group=table.closest(".connector-group");
          const item=items.find(i=>i.definition.kind==="twitter");
          const backend=item.backend_telemetry.find(b=>b.id==="twitter");
          backend.rate.reason="hourly_cutoff";
          backend.next_at="2099-01-01T12:00:00Z";
          item.authors[1].protected=true;
          item.authors[1].privacy_due_at=new Date(Date.now()+4*3600000).toISOString();
          item.authors[0].effective_backend="twitter";
          item.authors[0].provider_next_at=backend.next_at;
          item.authors[0].due_at="2000-01-01T00:00:00Z";
          item.authors[0].last_success="2000-01-01T00:00:00Z";
          item.enabled=item.authors[0].enabled=true;
          const checked=new Date(Date.now()-3500).toISOString(),post=new Date(Date.now()-172800000).toISOString();
          Object.assign(item.authors[0],{live_checked_at:checked,live_due_at:item.authors[0].due_at,
            live_status:"current",overdue_seconds:0,discovery:{latest_published_at:post}});
          const view=livePollView(item,{origin:"manual",outcome:"deferred",started_at:item.status_at,
            finished_at:item.status_at,code:"provider_pacing",deferred_backend:"twitter",
            wait_reason:"hourly_cutoff",request_count:240,request_limit:240,steps:[]});
          if(!view.rows.at(-1).label.includes("FxTwitter · Hourly limit reached · 240 / 240"))
            throw Error("Missing provider gate");
          renderConnectors(items,true);
          const updated=group.querySelector(".monitor-table table");
          const lock=updated.querySelector('.source-open [aria-label="Protected account"]');
          if(!lock||!lock.closest("tr").textContent.includes("Protected")||
             !group.querySelector(".watched-author .protected-lock"))throw Error("Missing protected source state");
          if(!group.querySelector('.watched-author .warning-text time[datetime="'+item.authors[1].privacy_due_at+'"]'))
            throw Error("Missing next FxTwitter privacy check");
          if(!before||before!==Array.from(updated.rows[0].cells,c=>c.offsetWidth).join())
            throw Error("Changing source status moved columns");
          for(const at of [checked,post]){
            if(!updated.querySelector('time[datetime="'+at+'"]')||
              !group.querySelector('.watched-author > .connector-facts time[datetime="'+at+'"]'))
              throw Error("Table and source card disagree on live check or publication");
          }
          const geometry=t=>Array.from(t.rows,r=>[r.offsetTop,r.offsetHeight,r.cells.length]).join();
          const layout=geometry(updated);
          const due=new Date(Date.now()+3000500).toISOString();
          Object.assign(item.authors[0],{due_at:due,live_due_at:due,discovery:{},live_checked_at:null});
          renderConnectors(items,true);
          const scheduled=group.querySelector(".monitor-table table");
          if(!scheduled.querySelector('time[datetime="'+due+'"]')||layout!==geometry(scheduled))
            throw Error("Source table shifted with blank cells or next poll. "+layout+" vs "+geometry(scheduled));
          const text=scheduled.querySelector("td button");
          text.textContent="verylongsource".repeat(10);
          if(text.scrollWidth>text.clientWidth+1||getComputedStyle(text).whiteSpace==="nowrap")
            throw Error("Long source label did not wrap");
        }finally{renderConnectors(old,true);}
      });
      await providerView(card,"telemetry");
      await backendTabs.getByRole("button",{name:"FxTwitter",exact:true}).click();
      for(const field of ["Actual rate · 60 s","Average latency","Active workers","Concurrency status","Current spacing","Spacing status"])
        await card.getByText(field,{exact:true}).first().waitFor({timeout:4000});
      const recoveryText=await page.evaluate(()=>{
        const body=document.createElement("div");
        backendRates(body,{id:"twexapi",rate:{workers:{starts_per_second:.05,starts_60s:3,
          samples:6,latency_ms:4369,active:0,ceiling:32,reason:"provider_recovery",
          recovery_cause:503,recovery_remaining:4},concurrency:1,configured_per_hour:10800,
          effective_per_hour:10800}}, {});
        return body.textContent;
      });
      assert.match(recoveryText,/0\.05\/s · 3 starts/);
      assert.match(recoveryText,/6 samples/);
      assert.match(recoveryText,/Provider 503 · 4 successful requests to recover/);
      const fxLimits=page.getByRole("dialog",{name:"FxTwitter archive quota"});
      const fxEdit=card.getByRole("button",{name:"Edit request limit"});
      await fxEdit.click();
      const fxProbe=fxLimits.getByRole("slider",{name:"Faster spacing test"});
      assert.equal(await fxProbe.getAttribute("aria-valuetext"),"Auto · Adaptive");
      const fxRetry=fxLimits.getByRole("slider",{name:"First 429 cooldown"});
      assert.equal(await fxRetry.getAttribute("aria-valuetext"),"Default · 1 s");
      const fxWindow=fxLimits.getByRole("slider",{name:"Error window"});
      const fxSamples=fxLimits.getByRole("slider",{name:"Minimum sample"});
      const fxResume=fxLimits.getByRole("slider",{name:"Resume probing below"});
      const fxPause=fxLimits.getByRole("slider",{name:"Pause probing at"});
      assert.equal(await fxWindow.getAttribute("aria-valuetext"),"Default · 2 min");
      assert.equal(await fxSamples.getAttribute("aria-valuetext"),"Default · 48 requests");
      assert.equal(await fxResume.getAttribute("aria-valuetext"),"Default · 5%");
      assert.equal(await fxPause.getAttribute("aria-valuetext"),"Default · 8%");
      await fxWindow.press("End");
      await fxSamples.press("End");
      await fxResume.press("ArrowRight");
      await fxPause.press("End");
      await fxRetry.press("End");
      await fxProbe.press("End");
      const fxHourly=fxLimits.getByRole("slider",{name:"Hourly request limit"});
      await fxHourly.press("Home");
      for(let i=0;i<8;i++)await fxHourly.press("ArrowRight");
      assert.match(await fxHourly.getAttribute("aria-valuetext"),/^240/);
      await fxLimits.getByRole("button",{name:"Save",exact:true}).click();
      await card.getByText(/This manual cap includes thread/).waitFor({timeout:4000});
      await fxEdit.click();
      assert.equal(await fxProbe.getAttribute("aria-valuetext"),"240 min");
      assert.equal(await fxRetry.getAttribute("aria-valuetext"),"10 s");
      assert.equal(await fxWindow.getAttribute("aria-valuetext"),"60 min");
      assert.equal(await fxSamples.getAttribute("aria-valuetext"),"512 requests");
      assert.equal(await fxResume.getAttribute("aria-valuetext"),"1%");
      assert.equal(await fxPause.getAttribute("aria-valuetext"),"100%");
      await fxLimits.getByRole("button",{name:"Use automatic limits"}).click();
      assert.equal(await fxRetry.getAttribute("aria-valuetext"),"Default · 1 s");
      assert.equal(await fxProbe.getAttribute("aria-valuetext"),"Auto · Adaptive");
      assert.equal(await fxWindow.getAttribute("aria-valuetext"),"Default · 2 min");
      assert.equal(await fxPause.getAttribute("aria-valuetext"),"Default · 8%");
      assert.match(await fxHourly.getAttribute("aria-valuetext"),/^Auto · 7,?200/);
      await fxLimits.getByRole("button",{name:"Save",exact:true}).click();
      await card.getByText(/7,?200\/h .*Auto/).first().waitFor({timeout:4000});
      await backendTabs.getByRole("button",{name:"TwexAPI",exact:true}).click();
      const limits=page.getByRole("dialog",{name:"TwexAPI archive quota"});
      const editLimits=card.getByRole("button",{name:"Edit request limit"});
      await editLimits.click();
      const plan=limits.getByLabel("Plan preset");
      assert.equal(await plan.inputValue(),"auto");
      const firstRetry=limits.getByRole("slider",{name:"First 429 cooldown"});
      const probe=limits.getByRole("slider",{name:"Faster spacing test"});
      assert.equal(await firstRetry.getAttribute("aria-valuetext"),"Default · 1 s");
      assert.equal(await probe.getAttribute("aria-valuetext"),"Auto · Adaptive");
      await firstRetry.press("ArrowRight");
      await firstRetry.press("ArrowRight");
      await probe.press("End");
      const ceiling=limits.getByRole("slider",{name:"Automatic worker ceiling"});
      await ceiling.press("End");
      await ceiling.press("ArrowLeft");
      assert.equal(await ceiling.getAttribute("aria-valuetext"),"48");
      await limits.getByText(/Plan unknown · Using Starter limits/).waitFor({timeout:3000});
      await plan.selectOption("mini");
      assert.ok(await ceiling.isEnabled());
      assert.match(await limits.getByRole("slider",{name:"Concurrent requests"}).getAttribute("aria-valuetext"),/^Auto/);
      assert.equal(await limits.getByText(/Plan unknown/).count(),0);
      const allocation=limits.getByRole("slider",{name:"Archive allocation"});
      await allocation.press("Home");
      for(let i=0;i<9;i++)await allocation.press("ArrowRight");
      assert.equal(await allocation.getAttribute("aria-valuetext"),"33%");
      await limits.getByText(/About 1 in 3 request starts/).waitFor();
      await limits.getByRole("button",{name:"Save",exact:true}).click();
      await limits.waitFor({state:"hidden"});
      await card.getByText("Mini",{exact:true}).waitFor({timeout:4000});
      assert.equal(await card.getByText(/Plan unknown · Using Starter limits/).count(),0);
      await card.getByText(/^3,?600\/h · 1\/s · Manual$/).waitFor();
      await card.getByText(/^720\/h · 0.2\/s · Manual$/).waitFor();
      await editLimits.click();
      assert.equal(await plan.inputValue(),"mini");
      assert.equal(await firstRetry.getAttribute("aria-valuetext"),"2 s");
      assert.equal(await probe.getAttribute("aria-valuetext"),"240 min");
      const parallel=limits.getByRole("slider",{name:"Concurrent requests"});
      assert.match(await parallel.getAttribute("aria-valuetext"),/^Auto/);
      await parallel.press("End");
      assert.equal(await plan.inputValue(),"mini");
      assert.ok(await ceiling.isDisabled());
      assert.equal(await ceiling.getAttribute("aria-valuetext"),"48");
      assert.equal(await allocation.getAttribute("aria-valuetext"),"33%");
      await limits.getByRole("button",{name:"Use automatic limits"}).click();
      assert.equal(await firstRetry.getAttribute("aria-valuetext"),"Default · 1 s");
      assert.equal(await probe.getAttribute("aria-valuetext"),"Auto · Adaptive");
      for(const label of ["Hourly request limit","Concurrent requests","Search request limit"]){
        const slider=limits.getByRole("slider",{name:label});
        assert.match(await slider.getAttribute("aria-valuetext"),/^Auto/);
        await slider.press("End");
      }
      await limits.getByRole("button",{name:"Save",exact:true}).click();
      await limits.waitFor({state:"hidden"});
      await card.getByText("64 · Manual",{exact:true}).waitFor();
      await editLimits.click();
      await limits.getByRole("button",{name:"Use automatic limits"}).click();
      await limits.getByRole("button",{name:"Save",exact:true}).click();
      await limits.waitFor({state:"hidden"});
      await card.getByText(/Plan unknown · Using Starter limits/).waitFor({timeout:4000});
      await backendTabs.getByRole("button",{name:"Overview",exact:true}).click();
      const checkFailure=async control=>{
        await control.click({timeout:4000});
        const modal=page.getByRole("dialog",{name:"HTTP 401 response details"});
        await modal.getByText("TwexAPI rejected authentication.").waitFor({timeout:4000});
        await page.keyboard.press("Escape");
      };
      await card.locator(".poll-history").getByText("Archive lookahead",{exact:true}).waitFor({timeout:4000});
      await card.locator(".poll-history").getByText(/During live intake.*Threads · FxTwitter first/).waitFor({timeout:4000});
      await card.locator(".poll-history").getByText(/2 pages ahead · Saved for archive processing/).waitFor({timeout:4000});
      await card.locator(".poll-history").getByText(expectedPage).waitFor({timeout:4000});
      await checkFailure(card.locator(".poll-history").getByRole("button",{name:/TwexAPI HTTP 401/}));
      await providerView(card,"sources");
      sweepFixture=true;
      await page.evaluate(()=>refreshConnectors());
      const switches=card.getByRole("region",{name:"Recommended timeline switches"});
      const switchTable=switches.getByRole("table");
      await switchTable.waitFor({timeout:3000});
      assert.match(await switchTable.innerText(),/Suspected stale for 72 h/i);
      assert.equal(await switchTable.locator("td").nth(3).getAttribute("title"),"2 consecutive clean checks");
      const switchTip=switches.getByRole("tooltip");
      assert.equal(await switchTip.isVisible(),false);
      await switches.getByRole("button",{name:/How recommendations/}).hover();
      await switchTip.waitFor({timeout:3000});
      assert.match(await switchTip.innerText(),/30 days/);
      await switches.getByRole("heading").hover();
      await switchTip.waitFor({state:"hidden",timeout:3000});
      const switchSize=page.viewportSize();
      await page.setViewportSize({width:390,height:844});
      assert.ok(await switchTable.locator("tbody tr").first().evaluate(row=>row.offsetHeight<220));
      assert.ok(await switches.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
      await page.setViewportSize(switchSize);
      const sweepButton=card.getByRole("button",{name:"Check freshness & catch up (2)"});
      await sweepButton.click({timeout:3000});
      const sweepDialog=page.getByRole("dialog",{name:"Check freshness for 2 sources?"});
      await sweepDialog.getByRole("button",{name:"Cancel"}).click({timeout:3000});
      await sweepButton.click({timeout:3000});
      const bulkRequests=[];
      await page.route(samplePath,async route=>{
        bulkRequests.push(route.request().postDataJSON());
        sweepFixture="running";
        await route.fulfill({json:await page.evaluate(async()=>{await refreshConnectors();return connectorItems[0];})});
      },{times:1});
      await sweepDialog.getByRole("button",{name:"Verify and catch up"}).click({timeout:3000});
      const progressPanel=card.locator(".freshness-progress");
      await progressPanel.getByText(/Checking @/).waitFor({timeout:4000});
      assert.equal(await progressPanel.locator("progress").getAttribute("value"),"1");
      await progressPanel.getByRole("heading",{name:"Run report"}).waitFor({timeout:3000});
      assert.equal(await progressPanel.locator("details details").count(),0);
      assert.equal(await progressPanel.evaluate(el=>getComputedStyle(el).borderLeftWidth),"0px");
      assert.deepEqual(bulkRequests.map(r=>r.action),["freshness_start"]);
      sweepFixture="completed";
      await page.evaluate(()=>refreshConnectors());
      await progressPanel.getByText(/Last freshness run/).waitFor({timeout:4000});
      assert.equal(await progressPanel.getByRole("heading",{name:"Run report"}).count(),0);
      await progressPanel.getByRole("button",{name:"View report"}).click();
      await progressPanel.getByText(/Missed posts recovered/).click();
      await page.evaluate(()=>refreshConnectors());
      assert.match(await progressPanel.innerText(),/3 late posts/);
      assert.match(await switches.innerText(),/500 credits\/day/);
      assert.ok(await progressPanel.getByText("Retry unresolved sources (1)").isVisible());
      sweepFixture=false;
      await page.evaluate(()=>refreshConnectors());
      await providerView(card,"details");
      await checkFailure(card.getByRole("button",{name:"TwexAPI HTTP 401",exact:true}));
      stagingFull=true;
      await page.evaluate(()=>refreshConnectors());
      const waitingAuthor=card.locator(".watched-author:visible");
      await waitingAuthor.getByText("Staging full",{exact:true}).first().waitFor({timeout:4000});
      await waitingAuthor.getByText("Space recheck",{exact:true}).waitFor({timeout:4000});
      await waitingAuthor.getByText(/50 \/ 50 retained items.*12 Inbox.*38 set aside.*30 seconds/).waitFor({timeout:4000});
      await waitingAuthor.getByText(/Page 149.*24 RTs filtered.*1 outside the archive dates.*0 selected/).waitFor({timeout:4000});
      stagingFull=false;
      searchReplay=true;
      await page.evaluate(()=>refreshConnectors());
      await waitingAuthor.getByText(/Dated search lookahead.*page 150.*continuation.*previous page.*17 pending items retained/).waitFor({timeout:4000});
      assert.equal(await page.locator("#operation-notices").getByText(/archive paused/i).count(),0);
      searchReplay=false;
      emptyPause=true;
      await page.evaluate(()=>refreshConnectors());
      await waitingAuthor.getByText(/TwexAPI returned no posts.*saved cursor was kept/).waitFor({timeout:4000});
      await waitingAuthor.getByText(/Page 304.*0 posts returned.*More pages advertised.*5 est. credits/).waitFor({timeout:4000});
      await checkRecoveryRefresh(card.locator('.watched-author:visible[data-author$="/Fixture" i]'));
      const searchButton=waitingAuthor.getByRole("button",{name:"Search a limited range…"});
      const searchActions=[];
      const searchPath="**/connectors/reference-twitter/actions";
      const captureSearch=async route=>{
        searchActions.push(route.request().postDataJSON());
        await route.fulfill({json:{}});
      };
      await page.route(searchPath,captureSearch);
      await searchButton.click({timeout:4000});
      await rangeDialog.getByText(/15 credits per result/).waitFor({timeout:4000});
      await rangeDialog.getByText(/Normal source processing applies within/).waitFor({timeout:4000});
      const startSearch=rangeDialog.getByRole("button",{name:"Start paid search"});
      await rangeDialog.getByLabel("Search back to").fill("2026-01-07");
      assert.ok(await startSearch.isDisabled());
      await rangeDialog.getByLabel("Search back to").fill("2026-01-03");
      assert.equal(searchActions.length,0);
      await startSearch.click();
      await waitUntil(()=>searchActions.length===1,"confirmed continuation");
      const action=searchActions[0];
      assert.equal(action.action,"archive_start_range");
      assert.equal(action.archive_range.continue_history,true);
      assert.equal(action.archive_range.normal_processing,false);
      assert.equal(action.archive_range.end,"2026-01-05T12:00:01.000000+00:00");
      assert.ok(action.archive_range.include_replies);
      await page.unroute(searchPath,captureSearch);
      emptyPause=false;
      throttled=true;
      await page.evaluate(()=>refreshConnectors());
      const checkThrottle=async control=>{
        await control.click({timeout:4000});
        const modal=page.getByRole("dialog",{name:"HTTP 429 response details"});
        await modal.getByText("Rate limit exceeded. Retry after 12 seconds.").waitFor({timeout:4000});
        await modal.getByText("HTTP status",{exact:true}).waitFor({timeout:4000});
        await modal.getByText("1.1 s",{exact:true}).waitFor({timeout:4000});
        await modal.getByText("5.1 s",{exact:true}).waitFor({timeout:4000});
        await modal.getByText("Reused",{exact:true}).waitFor({timeout:4000});
        await modal.getByText("1.012 s",{exact:true}).waitFor({timeout:4000});
        await modal.getByText("5.023 s",{exact:true}).waitFor({timeout:4000});
        await page.keyboard.press("Escape");
      };
      await checkThrottle(card.getByRole("button",{name:/TwexAPI · Provider rate-limit cooldown/}));
      await providerView(card,"telemetry");
      await checkThrottle(card.locator(".poll-history").getByText("Request failed",{exact:true}));
      showFallback=false;
      await page.evaluate(()=>refreshConnectors());
      await providerView(card,"telemetry");
      const pollPath="**/connectors/reference-twitter/actions";
      const pending=[];
      let unblock;
      const both=new Promise(resolve=>{unblock=resolve;});
      const snapshot=await page.evaluate(()=>connectorItems.find(item=>item.definition.kind==="twitter"));
      await page.route(pollPath,async route=>{
        pending.push(route.request().postDataJSON().author_url);
        if(pending.length===2)unblock();
        await both;
        await route.fulfill({json:{...snapshot,coverage:"provider_window"}});
      });
      try{
        await card.getByRole("button",{name:"Run once",exact:true}).click();
        await page.locator("#status").filter({hasText:"2/2 authors attempted"}).waitFor({timeout:5000});
        assert.deepEqual(pending.sort(),["https://x.com/Fixture","https://x.com/Other"]);
      }finally{
        unblock();
        await page.unroute(pollPath);
      }
      await providerView(card,"details");
      await card.locator(".watched-author").filter({hasText:"Fixture"}).getByRole("button",{name:"Edit",exact:true}).click();
      const reposts=card.getByLabel("Include reposts",{exact:true});
      assert.equal(await reposts.isChecked(),false);
      await reposts.check();
      const authorFields=card.locator(".focused-author-fields");
      const research=authorFields.getByLabel("Research priority",{exact:true});
      const authorArchive=authorFields.getByLabel("Archive policy",{exact:true});
      await research.selectOption("high");
      assert.match(await authorArchive.locator("option").first().textContent(),/Archive all relevant documents.*High research priority/);
      await research.selectOption("experimental");
      assert.match(await authorArchive.locator("option").first().textContent(),/Never archive automatically.*Experimental research priority/);
      await authorArchive.selectOption("all_relevant");
      const authorBackend=authorFields.getByLabel("Timeline backend",{exact:true});
      const inherited=authorFields.getByLabel("Post/thread lookup backend").locator("option:checked");
      assert.equal(await inherited.textContent(),"Inherit · TwexAPI first, then FxTwitter");
      assert.equal(await authorBackend.locator("option").first().textContent(),"Inherit · TwexAPI with FxTwitter fallback");
      fs.unlinkSync(path.join(state,"api-keys","twexapi.key"));
      await page.evaluate(()=>refreshConnectors());
      assert.equal(await authorBackend.locator('option[value="twexapi"]').evaluate(el=>el.disabled),true);
      await authorBackend.selectOption("fxtwitter");
      assert.equal(await inherited.textContent(),"Inherit · FxTwitter only");
      const authorVerification=authorFields.getByLabel("Automatic TwexAPI verification",{exact:true});
      const authorCatchup=authorFields.getByRole("slider",{name:"TwexAPI catch-up pages"});
      assert.equal(await authorCatchup.getAttribute("aria-valuetext"),"Inherit · 37 extra pages");
      await authorCatchup.press("ArrowRight");
      assert.equal(await authorCatchup.getAttribute("aria-valuetext"),"Off");
      await authorCatchup.press("ArrowRight");
      assert.equal(await authorCatchup.getAttribute("aria-valuetext"),"Entire gap (0)");
      assert.equal(await authorVerification.locator("option:checked").textContent(),"Inherit · After 48 h");
      const authorMaximum=authorFields.getByLabel("Maximum verification interval",{exact:true});
      assert.equal(await authorMaximum.locator("option:checked").textContent(),"Inherit · 72 h");
      await authorVerification.selectOption("0");
      assert.ok(await authorMaximum.isDisabled());
      await authorVerification.selectOption("1");
      await authorMaximum.selectOption("1");
      await card.getByRole("button",{name:"Save changes",exact:true}).click();
      await authorBackend.waitFor({state:"detached"});
      const saved=cli("connectors","list").items[0].definition.settings;
      assert.equal(saved.accounts[0].policy.archive,"all_relevant");
      assert.equal(saved.accounts[0].research_priority,"experimental");
      assert.deepEqual(cli("connectors","list").items[0].definition.archive_by_priority,rules);
      assert.equal(saved.backend,"twexapi");
      assert.equal(saved.accounts[0].backend,"fxtwitter");
      assert.equal(saved.accounts[0].verification_hours,1);
      assert.equal(saved.accounts[0].verification_max_hours,1);
      assert.equal(saved.accounts[1].verification_max_hours,null);
      assert.equal(saved.verification_max_hours,72);
      assert.equal(saved.accounts[0].catchup_pages,0);
      assert.equal(saved.accounts[1].catchup_pages,null);
      assert.equal(saved.accounts[1].verification_hours,null);
      assert.equal(saved.accounts[0].include_reposts,true);
      assert.equal(saved.accounts[1].include_reposts,false);
      assert.ok(await page.evaluate(()=>{
        const root=document.createElement("div"),begin="2026-01-01T00:00:00Z",end="2026-01-20T00:00:00Z";
        const reached_at="2026-01-09T12:00:00Z";
        connectorWindowStats(root,{window_begin:begin,window_summary:{initial_backfill:true,begin,end,reached_at,pages:2}},"fixture");
        return root.textContent.includes("Reached "+absoluteDate(reached_at));
      }));
      let profileReads=0;
      await page.route("**/sources/profiles",route=>{
        profileReads++;
        return route.fulfill({json:{pending:false,items:[]}});
      });
      await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
      await page.locator('[data-directory="details"]').click();
      await page.locator("#sources-page .source-directory-endpoint").getByText(/123.456 total posts/).waitFor();
      assert.equal(profileReads,0);
      assert.deepEqual(errors,[]);
      console.log("TwexAPI settings, credit notification, recovery and cached X profile totals passed");
      return;
    }
    if(!positionFixture)await assertDashboardCardGrids(page);
    if(process.argv.includes("--card-grids")){
      assert.deepEqual(errors,[]);
      console.log("Chromium Overview and Settings card grids passed");
      return;
    }
    if(process.argv.includes("--delivery-ui")){
      await assertConsumerDeliveryControls(page,cli,root,origin);
      assert.deepEqual(errors,[]);
      console.log("Chromium delivery notifications, live receipts and shortcut hints passed");
      return;
    }
    if(process.argv.includes("--connector-cache")){
      assert.deepEqual(errors,[]);
      console.log("Chromium connector cache and background refresh passed");
      return;
    }
    await assertSettingsTextareas(page);
    if(process.argv.includes("--settings-textareas")){
      assert.deepEqual(errors,[]);
      console.log("Chromium settings textarea sizing passed");
      return;
    }
    await assertDashboardPosition(page,{source:positionFixture});
    if(positionFixture){
      assert.deepEqual(errors,[]);
      console.log("Chromium dashboard scroll, tab, disclosure and source inspector restoration passed");
      return;
    }
    await assertDashboardHistory(page);
    await assertLibraryWebsiteFilters(page);
    if(process.argv.includes("--library-website")){
      assert.deepEqual(errors,[]);
      console.log("Chromium Library website filters passed");
      return;
    }
    await assertShortcutSettings(page);
    const activityFixture=path.join(root,"activity-pubmed.json");
    fs.writeFileSync(activityFixture,JSON.stringify({kind:"pubmed",settings:{query:"Fixture activity"}}));
    const activityConnector=cli("connectors","configure",activityFixture);
    await page.evaluate(()=>overview());
    await assertRapidActivityPeriods(page);
    if(process.argv.includes("--activity-shortcuts")){
      assert.deepEqual(errors,[]);
      console.log("Chromium activity periods and customizable shortcuts passed");
      return;
    }
    await assertForwardReader(page);
    if(process.argv.includes("--forward-reader")){
      assert.deepEqual(errors,[]);
      console.log("Chromium reader forwarding, progress and shortcuts passed");
      return;
    }
    await assertIndependentStagingActions(page);
    if(process.argv.includes("--background-actions")){
      assert.deepEqual(errors,[]);
      console.log("Chromium background action isolation passed");
      return;
    }
    await assertNotificationDock(page);
    assert.deepEqual(await page.evaluate(()=>{
      const now=Date.parse("2026-01-02T00:00:00Z"),day=now-86400000;
      return [shortDate(now-35000,now),shortDate(now-120000,now),shortDate(now-5700000,now),
        shortDate(day+1000,now),shortDate(day,now)===absoluteDate(day),shortDate(now+1000,now)===absoluteDate(now+1000)];
    }),["35 sec ago","2 min ago","1 h 35 min ago","23 h 59 min ago",true,true]);
    const updatedOverview=page.locator("#overview-updated time");
    const activityConsumer=cli("consumers","create","activity-fixture","--backfill","from_now");
    await page.evaluate(()=>overview());
    await page.locator('[data-scroll-key="overview-consumers"]').waitFor();
    await assertCardGrid(page.locator("#overview > .overview-grid").first(),[2]);
    await updatedOverview.waitFor();
    assert.ok(await updatedOverview.getAttribute("title"));
    await waitUntil(()=>updatedOverview.textContent().then(text=>/sec ago/.test(text)),"relative timestamp ticks without refreshing the page");
    assert.equal(await page.locator("#overview pre").count(),0);
    assert.equal(await page.locator("#overview .overview-chart").count(),3);
    assert.match(await page.locator("#overview .overview-health").innerText(),/No operational alerts/);
    const intake=page.locator("#overview .overview-chart").first();
    assert.equal(await intake.locator(".overview-chart-column").count(),0);
    assert.match(await intake.innerText(),/No activity in the last 24 hours/);
    assert.equal(await page.locator("#overview .overview-key-metrics").count(),0);
    const overviewActivityPath="**/collections/reference/overview*";
    await page.route(overviewActivityPath,async route=>{
      const response=await route.fetch();
      const data=await response.json();
      for(const pulse of Object.values(data.periods))
        Object.assign(pulse.buckets[0],{discovered:1,accepted:1,acknowledged:1,indexed:1});
      await route.fulfill({response,json:data});
    });
    await page.evaluate(()=>overview());
    assert.equal(await intake.locator(".overview-chart-column").count(),24);
    assert.equal(await page.locator("#overview .overview-key-metrics [data-metric]").count(),4);
    // Changing the period updates all activity series, not current backlog.
    for(const [label,slots] of [["7d",7],["30d",30],["24h",24]]){
      await page.locator("#overview").getByRole("button",{name:label,exact:true}).click();
      await waitUntil(()=>intake.locator(".overview-chart-column").count().then(n=>n===slots),"overview period "+label);
      assert.equal(await page.locator("#overview").getByRole("button",{name:label,exact:true}).getAttribute("aria-pressed"),"true");
      assert.equal(await page.locator("#overview .overview-chart-column").count(),slots*3);
    }
    const overviewReliability=page.locator('[data-scroll-key="overview-intake"]');
    await overviewReliability.getByRole("heading",{name:"Collection reliability",exact:true}).waitFor();
    const breakdown=overviewReliability.locator(".overview-breakdown");
    assert.equal(await breakdown.locator('[data-metric="classified"]').isHidden(),true);
    await breakdown.locator("summary").click();
    await page.evaluate(()=>overview());
    assert.equal(await breakdown.locator('[data-metric="classified"]').isVisible(),true);
    await overviewReliability.getByRole("button",{name:"7d",exact:true}).click();
    await waitUntil(()=>intake.locator(".overview-chart-column").count().then(n=>n===7),"overview weekly activity");
    await overviewReliability.getByRole("button",{name:"Lifetime",exact:true}).click();
    await overviewReliability.locator(".intake-strip").waitFor();
    assert.equal(await overviewReliability.getByRole("button",{name:"Lifetime",exact:true}).getAttribute("aria-pressed"),"true");
    assert.equal(await overviewReliability.locator(".overview-chart").count(),0);
    assert.equal(await page.locator("#overview .overview-chart-column").count(),14);
    await page.locator('[data-scroll-key="overview-connectors"] .overview-connector-period').filter({hasText:/^Lifetime$/}).waitFor();
    await overviewReliability.getByRole("button",{name:"24h",exact:true}).click();
    await waitUntil(()=>intake.locator(".overview-chart-column").count().then(n=>n===24),"overview daily activity");
    const selected=intake.locator('.overview-chart-column[aria-pressed="true"]');
    await selected.focus();
    await page.keyboard.press("ArrowLeft");
    assert.equal(await selected.getAttribute("data-bucket"),"22");
    const recovery=page.locator('[data-scroll-key="overview-recovery"]');
    await recovery.locator("summary").click();
    await page.evaluate(()=>overview());
    assert.equal(await recovery.getAttribute("open"),"");
    assert.equal(await intake.locator('.overview-chart-column[aria-pressed="true"]').getAttribute("data-bucket"),"22");
    await recovery.locator("summary").click();
    await page.unroute(overviewActivityPath);
    cli("consumers","delete",activityConsumer.id,"--revision",String(activityConsumer.revision),"--confirm",activityConsumer.id);
    cli("connectors","delete",activityConnector.id,"--revision",String(activityConnector.revision),"--confirm",activityConnector.generation);
    const activitySource=cli("sources","list").items.find(item=>item.endpoints.some(ep=>ep.platform==="pubmed"&&ep.locator==="Fixture activity"));
    cli("sources","delete",activitySource.id,"--revision",String(activitySource.revision),"--confirm",activitySource.id);
    await page.locator("#overview-capture").press("Enter");
    assert.equal(await page.evaluate(()=>document.activeElement.id),"content");
    await page.getByRole("link",{name:"docsrc overview",exact:true}).click();
    await checkAppearance(page);
    await page.setViewportSize({width:390,height:844});
    const mobileControls=page.locator("#mobile-workspace-controls #workspace-controls");
    await mobileControls.waitFor({state:"attached"});
    assert.equal(await page.locator("#page-label").isHidden(),true);
    assert.equal(await mobileControls.isHidden(),true);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
    await page.getByRole("button",{name:"Menu",exact:true}).click();
    assert.equal(await page.locator("#site-navigator").isVisible(),true);
    assert.equal(await mobileControls.locator("#current-collection").isVisible(),true);
    assert.equal(await page.locator("#theme-select").isVisible(),false);
    await page.locator('#dashboard-nav [data-panel="connectors-page"]').click();
    assert.equal(await page.locator("#page-label").textContent(),"Connectors");
    assert.equal(await page.locator("#dashboard-nav").isHidden(),true);
    assert.equal(await page.evaluate(()=>document.activeElement.textContent),"Source connectors");
    await page.getByRole("button",{name:"Menu",exact:true}).click();
    assert.equal(await page.locator('#dashboard-nav [aria-current="page"]').textContent(),"Connectors");
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#dashboard-nav").isHidden(),true);
    await page.setViewportSize({width:1280,height:900});
    assert.equal(await page.locator("#current-collection").isDisabled(),true);
    // Force the client past its renewal deadline, then check renewal with
    // an existing cookie. No actual long sleeps or persistent owner token.
    const csrfBefore=await page.evaluate(()=>csrf);
    await page.evaluate(()=>{browserSession.expiresAt=Date.now()-1;});
    await page.getByRole("button",{name:"Settings",exact:true}).click();
    await settingsTab(page,"Storage");
    await page.locator("#installation-access dt").filter({hasText:"Authentication"}).waitFor();
    const stateDirectory=page.locator("#installation-paths dt").filter({hasText:"State directory"});
    assert.equal(await stateDirectory.isHidden(),true);
    await page.getByText("Paths and installation ID",{exact:true}).click();
    await stateDirectory.waitFor();
    assert.equal(await page.evaluate(()=>csrf),csrfBefore);
    assert.equal(await page.locator("#connect").isVisible(),false);
    assert.equal(await page.locator("#reconnect-card").isVisible(),false);
    await settingsTab(page,"Collections");
    const collections=page.locator("#collections-list");
    const renameButton=collections.getByRole("button",{name:"Rename",exact:true});
    const renameDialog=page.getByRole("dialog",{name:"Rename collection",exact:true});
    const renameInput=renameDialog.getByLabel("Collection display name");
    const saveName=renameDialog.getByRole("button",{name:"Save name",exact:true});
    await renameButton.click();
    await renameInput.fill("Research Library");
    await saveName.click();
    await renameDialog.waitFor({state:"hidden"});
    assert.equal(await page.locator("#current-collection").textContent(),"Research Library");
    assert.equal(await page.locator("#dest").inputValue(),"reference");
    await renameButton.click();
    await renameInput.fill("reference");
    await saveName.click();
    await renameDialog.waitFor({state:"hidden"});
    await collections.getByRole("button",{name:"Split",exact:true}).click();
    const split=page.getByRole("dialog",{name:"Split collection",exact:true});
    await split.getByText("Documents in split",{exact:true}).waitFor();
    assert.equal(await split.getByLabel("New folder for the split").isVisible(),false);
    const copyTransfer=split.getByRole("button",{name:"Copy prepare command",exact:true});
    assert.equal(await copyTransfer.isVisible(),true);
    assert.equal(await copyTransfer.isDisabled(),true);
    await split.getByText("Enter a new collection name.",{exact:true}).waitFor();
    const name=split.getByLabel("New collection name",{exact:true});
    const sshHost=split.getByLabel("SSH host or alias");
    assert.equal(await sshHost.isVisible(),true);
    assert.equal(await split.getByLabel("Server installation path").isVisible(),true);
    await split.getByLabel("Split output",{exact:true}).selectOption("standalone");
    assert.equal(await sshHost.isVisible(),false);
    assert.equal(await split.getByLabel("Server installation path").isVisible(),false);
    await split.getByRole("checkbox",{name:"Acquired through Docsrc"}).uncheck();
    await name.fill("Local Draft");
    await split.getByText("Select at least one document.",{exact:true}).waitFor();
    assert.equal(await split.getByLabel("Prepare command").isVisible(),false);
    const copySplit=split.getByRole("button",{name:"Copy offline split command"});
    assert.equal(await copySplit.isVisible(),true);
    assert.equal(await copySplit.isDisabled(),true);
    const copySsh=split.getByRole("button",{name:"Copy SSH command",exact:true});
    assert.equal(await copySsh.isVisible(),false);
    const splitPath="**/collections/reference/collection-split/preview";
    await page.route(splitPath,route=>{
      const body=route.request().postDataJSON();
      const selected=body.authors.includes("fixture writer");
      return route.fulfill({json:{documents:selected?1:0,legacy_documents:selected?1:0,
        archive_only_documents:selected?0:1,indexed:0,sources:0,library_bytes:0,blockers:[],
        manual_tags:5,semantic_tags:8,staging_inbox:3,staging_set_aside:2,pending_deliveries:4,audit_records:6,
        state_directory:"/fixture/state",collection:"reference",include_native:true,include_legacy:false,
        display_name:body.new_name||"reference",new_name:body.new_name,
        server_transfer:body.server_transfer,archive_pending_deliveries:7,
        vault_folder:body.server_transfer?(body.vault_folder||"research-archive"):null,
        authors:selected?["fixture writer"]:[],digest:"d".repeat(64),workspace:"e".repeat(32),
        legacy_authors:[{key:"fixture writer",label:"Fixture Writer",aliases:["F. Writer"]}]}});
    });
    try{
      await split.getByRole("checkbox",{name:"Acquired through Docsrc"}).check();
      const input=split.getByLabel("Add a legacy author");
      const options=split.locator("datalist option");
      await options.filter({hasText:"F. Writer"}).waitFor({state:"attached"});
      assert.equal(await input.getAttribute("list"),"collection-split-author-options");
      await input.fill("F. Writer");
      const selection=page.waitForRequest(req=>req.url().endsWith("/collection-split/preview")&&
        req.postDataJSON().authors.includes("fixture writer"));
      await input.press("Enter");
      assert.deepEqual((await selection).postDataJSON().authors,["fixture writer"]);
      await split.getByRole("button",{name:"Remove Fixture Writer from split"}).waitFor();
      assert.equal(await options.count(),0);
      const help=split.locator("#collection-split-output-help");
      assert.deepEqual(await help.locator("code").allTextContents(),["~/Documents/research-split","library/","state/"]);
      const tally=label=>split.locator("dt").filter({hasText:label}).locator("+ dd");
      assert.equal(await tally("Semantic tag definitions").textContent(),"8");
      assert.equal(await tally("Manual tag paths").textContent(),"5");
      assert.equal(await tally("Staging inbox").textContent(),"3");
      assert.equal(await tally("Staging set aside").textContent(),"2");
      assert.equal(await tally("Pending consumer deliveries").textContent(),"4");
      const destination=split.getByLabel("New folder for the split");
      await destination.fill("relative/path");
      await split.getByText("Use a full path or a path starting with ~/ and include a new folder name.").waitFor();
      assert.equal(await copySplit.isDisabled(),true);
      await destination.fill("~/Documents/research-split");
      assert.equal(await copySplit.isEnabled(),true);
      assert.match(await split.getByLabel("Prepare command").inputValue(),/split '~\/Documents\/research-split'/);
      await name.fill("Research Archive");
      await split.getByText("Research Archive",{exact:true}).waitFor();
      assert.match(await split.getByLabel("Prepare command").inputValue(),/--new-name 'Research Archive'/);
      await split.getByLabel("Split output",{exact:true}).selectOption("server");
      await split.getByText("Pending consumer deliveries in archive",{exact:true}).waitFor();
      assert.equal(await tally("Pending consumer deliveries in archive").textContent(),"7");
      await split.getByText("library/research-archive/",{exact:true}).waitFor();
      assert.equal(await copyTransfer.isEnabled(),true);
      await split.getByRole("heading",{name:"1. Prepare the split",exact:true}).waitFor();
      await split.getByRole("heading",{name:"2. Transfer to the server",exact:true}).waitFor();
      assert.equal(await copySsh.evaluate(button=>button.classList.contains("primary")),true);
      assert.doesNotMatch(await split.getByLabel("Prepare command").inputValue(),/--vault-folder/);
      const sshCommand=split.getByLabel("SSH command",{exact:true});
      assert.match(await sshCommand.inputValue(),/transfer send-split 'e{32}' USER@HOST/);
      assert.equal(await copyTransfer.evaluate((prepare,sendId)=>Boolean(
        prepare.compareDocumentPosition(document.getElementById(sendId))&Node.DOCUMENT_POSITION_FOLLOWING),
        "collection-split-send"),true);
      assert.equal(await copySsh.isEnabled(),true);
      await copySsh.click();
      await split.getByText(/^Command (copied|selected)\./).waitFor();
      const prepare=await split.getByLabel("Prepare command").inputValue();
      await sshHost.fill("dev");
      assert.equal(await copySsh.isDisabled(),true);
      await split.getByLabel("Server installation path").fill("/srv/Dev's vault");
      await split.getByLabel("Remote Docsrc executable (optional)").fill("/private/User Tools/doc");
      assert.equal(await copySsh.isEnabled(),true);
      assert.equal(await sshCommand.inputValue(),"doc --installation '/fixture/state' transfer send-split '"+
        "e".repeat(32)+"' 'dev' '/srv/Dev'\\''s vault' --remote-doc '/private/User Tools/doc'");
      assert.equal(await split.getByLabel("Prepare command").inputValue(),prepare);
      await split.getByLabel("Server vault folder (optional)",{exact:true}).fill("finance");
      await split.getByText("library/finance/",{exact:true}).waitFor();
      await waitUntil(()=>copyTransfer.isEnabled(),"refreshed server vault folder preview");
      assert.match(await split.getByLabel("Prepare command").inputValue(),/split --server-transfer --vault-folder 'finance' --new-name 'Research Archive'/);
      assert.match(await split.getByLabel("Prepare command").inputValue(),/--workspace 'e{32}'/);
    }finally{
      await split.getByRole("button",{name:"Close",exact:true}).click();
      await page.unroute(splitPath);
    }
    // A temporary server failure during session refresh is not a sign-out.
    const sessionPattern="**/api/v2/session";
    await page.route(sessionPattern,route=>route.fulfill({status:503,contentType:"application/json",body:'{"detail":"fixture service unavailable"}'}));
    try{
      await page.evaluate(async()=>{browserSession.expiresAt=Date.now()-1;await checkBrowserSession(true);});
      assert.equal(await page.locator("#dashboard").isVisible(),true);
      assert.equal(await page.locator("#connect").isVisible(),false);
    }finally{await page.unroute(sessionPattern);}
    await page.evaluate(()=>checkBrowserSession(true));
    if(trusted){
      // Cookie expiry after idling used to call a scoped /access endpoint
      // and incorrectly display the owner-token form.
      await page.context().clearCookies();
      await page.evaluate(()=>{browserSession.expiresAt=Date.now()-1;});
      const renewedOverview=page.waitForResponse(r=>new URL(r.url()).pathname.endsWith("/overview")&&r.status()===200);
      await page.getByRole("button",{name:"Overview",exact:true}).click();
      await page.evaluate(()=>overview());
      await renewedOverview;
      await waitUntil(()=>page.evaluate(previous=>csrf!==previous&&!sessionSuspended,csrfBefore),"trusted session renewal");
      assert.equal(await page.locator("#connect").isVisible(),false);
      assert.equal(await page.locator("#reconnect-card").isVisible(),false);
    }
    await page.getByRole("button",{name:"Settings",exact:true}).click();
    await settingsTab(page,"Storage");
    await page.locator("#installation-access dt").filter({hasText:"Authentication"}).waitFor();
    await settingsTab(page,"Staging");
    await page.locator("#max-items").fill("23");
    await page.locator("#max-bytes").fill("1048576");
    await page.locator("#staging-overflow").selectOption("oldest-first");
    await page.getByRole("button",{name:"Save limits",exact:true}).click();
    await page.locator("#routine-status").filter({hasText:"Staging limits saved."}).waitFor();
    assert.equal(await page.locator("#max-items").inputValue(),"23");
    assert.equal(await page.locator("#staging-overflow").inputValue(),"oldest-first");
    assert.equal(cli("review","capacity").overflow_policy,"oldest-first");
    // Subscription creation, activation, editing and token issuance do
    // not require leaving the dashboard or invoking the local CLI.
    await page.getByRole("button",{name:"Consumers",exact:true}).click();
    const consumerForm=page.locator("#consumer-create");
    await consumerForm.waitFor({state:"visible"});
    assert.equal(await consumerForm.getByLabel("Receive",{exact:true}).inputValue(),"all_admitted");
    assert.equal(await consumerForm.locator("option").filter({hasText:/\(v[12]\)/}).count(),0);
    assert.ok(await consumerForm.getByLabel("Share source metadata").isChecked());
    await consumerForm.getByLabel("Name",{exact:true}).fill("fixture-feed");
    assert.match(await consumerForm.locator("#consumer-horizon").getAttribute("title"),/publication time/);
    assert.match(await consumerForm.locator("#consumer-ttl").getAttribute("title"),/enters this queue/);
    await waitUntil(()=>page.locator("#recovery-ttl").inputValue().then(v=>v==="14"),"retention settings");
    assert.equal(await consumerForm.getByLabel("Start delivery now",{exact:true}).count(),0);
    await consumerForm.getByRole("button",{name:"Create subscription",exact:true}).click();
    const consumer=page.locator("#consumer-list>section").filter({hasText:"fixture-feed"});
    await consumer.getByRole("button",{name:"Pause",exact:true}).waitFor();
    assert.equal(await consumerForm.isVisible(),true);
    await consumer.getByText("Delivery settings",{exact:true}).click();
    await consumer.getByLabel("Receive",{exact:true}).selectOption("relevant");
    assert.ok(await consumer.getByLabel("Share source metadata").isChecked());
    await consumer.getByLabel("Share source metadata").uncheck();
    await consumer.getByRole("button",{name:"Save delivery settings",exact:true}).click();
    await consumer.locator(".connector-facts dd").filter({hasText:/^Off$/}).waitFor();
    assert.equal(await consumer.getByLabel("Share source metadata").isChecked(),false);
    await consumer.locator(".connector-facts dd").filter({hasText:/^Relevant documents$/}).waitFor();
    await consumer.locator(".connector-facts dd").filter({hasText:/^New documents only$/}).waitFor();
    await consumer.getByText("Connect an external consumer",{exact:true}).click();
    await consumer.getByRole("button",{name:"Create consumer token",exact:true}).click();
    const token=consumer.getByLabel("Consumer token",{exact:true});
    await token.waitFor();
    assert.match(await token.inputValue(),/^[A-Za-z0-9_-]{43}$/);
    assert.match(await consumer.getByLabel("Git adapter command",{exact:true}).inputValue(),/--subscription [0-9a-f]{32}/);
    assert.equal(await consumer.getByText(/consumer stays running, checks for new deliveries/).count(),1);
    await consumer.getByRole("button",{name:"Done",exact:true}).click();
    assert.equal(await token.count(),0);
    await consumer.getByRole("button",{name:"Pause",exact:true}).click();
    await consumer.getByRole("button",{name:"Activate",exact:true}).waitFor();
    assert.equal(cli("consumers","list").items.find(x=>x.name==="fixture-feed").state,"paused");
    await page.getByRole("button",{name:"Settings",exact:true}).click();
    await settingsTab(page,"Storage");
    await page.locator("#installation-access dt").filter({hasText:"Authentication"}).waitFor();
    await settingsTab(page,"Acquisition");
    const tagForm=await page.locator("#tag-form").boundingBox();
    const tagInputBox=await page.locator("#tag-input").boundingBox();
    assert.ok(Math.abs(tagInputBox.width-tagForm.width)<=1,"Tag textarea fills the form width");
    await page.getByText(/Folder imports with.*--tags-from-path/).waitFor();
    await page.locator("#tag-input").fill("fixture/folder\nfixture/remove");
    await page.getByRole("button",{name:"Add tags",exact:true}).click();
    const removeTag=page.getByRole("button",{name:"Remove fixture/remove from approved path tags",exact:true});
    const retainedTag=page.getByRole("button",{name:"Remove fixture/folder from approved path tags",exact:true});
    await retainedTag.waitFor();
    assert.equal(await removeTag.evaluate(el=>getComputedStyle(el).borderRadius),"50%");
    await removeTag.press("Enter");
    await removeTag.waitFor({state:"detached"});
    assert.deepEqual(cli("library","tag-vocabulary").tags,["fixture/folder"]);
    await retainedTag.click();
    await retainedTag.waitFor({state:"detached"});
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    await page.locator("#connector-new:enabled").waitFor();
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    const cancelEditor=page.locator("#connector-editor");
    assert.ok(await cancelEditor.evaluate(el=>el.previousElementSibling?.id==="connector-navigation" && el.nextElementSibling?.id==="connector-overview"),
      "New connector editor immediately follows the connector navigation, before status/classifier panels");
    assert.equal(await cancelEditor.getByLabel("Kind",{exact:true}).inputValue(),"pubmed");
    assert.equal(await cancelEditor.getByLabel("Connector name",{exact:true}).count(),0);
    await cancelEditor.getByRole("button",{name:"Cancel",exact:true}).click();
    await cancelEditor.locator("form").waitFor({state:"detached"});
    assert.deepEqual(cli("connectors","list").items,[]);
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    assert.deepEqual(await page.getByLabel("Kind",{exact:true}).locator("option").evaluateAll(options=>options.map(o=>o.value)),
      ["pubmed","reddit","rss","substack","twitter","youtube"]);
    const watchDraft=page.locator("#connector-editor");
    const draftForm=watchDraft.locator("form");
    for(const [kind,noun,address,value] of [
      ["reddit","account","Reddit username or profile URL","u/fixtureuser"],
      ["twitter","account","Author profile URL","https://x.com/fixture"],
      ["youtube","channel","Channel URL or ID","UC"+"a".repeat(22)],
      ["rss","feed","Feed URL","https://example.org/feed"],
      ["substack","publication","Publication URL","https://draft.substack.com"]
    ]){
      await watchDraft.getByLabel("Kind",{exact:true}).selectOption(kind);
      const addresses=watchDraft.getByLabel(address,{exact:true});
      assert.equal(await draftForm.evaluate(form=>form.checkValidity()),false,kind+" needs at least one source");
      await addresses.fill(value);
      await watchDraft.getByRole("button",{name:"Add "+noun,exact:true}).click();
      assert.equal(await addresses.nth(1).inputValue(),"");
      assert.equal(await draftForm.evaluate(form=>form.checkValidity()),true,kind+" unused extra row is optional");
      const extra=watchDraft.locator(".provider-rows > fieldset").nth(1);
      await extra.getByLabel(/Monitoring reason/).fill("A draft with unsaved settings");
      assert.equal(await draftForm.evaluate(form=>form.checkValidity()),false,kind+" edited extra row still needs an address");
      await extra.locator("legend").getByRole("button",{name:"Cancel adding "+noun,exact:true}).click();
      assert.equal(await addresses.count(),1);
      assert.equal(await addresses.inputValue(),value);
    }
    // Reopen the Reddit form after checking the shared row behavior.
    await page.getByLabel("Kind",{exact:true}).selectOption("reddit");
    const redditEditor=page.locator("#connector-editor");
    assert.equal(await redditEditor.getByLabel("Poll interval",{exact:true}).getAttribute("aria-valuetext"),"15 min");
    assert.equal(await redditEditor.getByLabel("Discover",{exact:true}).inputValue(),"posts");
    await redditEditor.getByLabel("Reddit username or profile URL",{exact:true})
      .fill("https://www.reddit.com/user/FixtureUser/submitted/?params=values#activity");
    await redditEditor.getByLabel("Discover",{exact:true}).selectOption("both");
    await redditEditor.locator(".provider-rows").getByLabel("Initial collection",{exact:true}).selectOption("backfill");
    assert.equal(await redditEditor.getByRole("slider",{name:"Backfill days",exact:true}).isVisible(),true);
    await page.getByLabel("Kind",{exact:true}).selectOption("youtube");
    assert.equal(await page.getByLabel("Caption delay (hours)",{exact:true}).inputValue(),"30");
    assert.equal(await page.locator("#connector-editor").getByRole("checkbox",{name:"Enabled",exact:true}).count(),0);
    await page.getByRole("button",{name:"Add channel",exact:true}).click();
    assert.equal(await page.locator("#connector-editor").getByRole("checkbox",{name:"Enabled",exact:true}).count(),0);
    const channelIds=["UC"+"a".repeat(22),"UC"+"b".repeat(22),"UC"+"c".repeat(22)];
    const youtubeProfiles=channelIds.map((channel,i)=>({platform:"youtube",locator:"https://www.youtube.com/channel/"+channel,
      display_name:"@Fixture"+(i+1),profile_url:"https://www.youtube.com/@Fixture"+(i+1)}));
    await page.route(/\/sources\/profiles(?:\?platform=youtube)?$/,route=>route.fulfill({json:{pending:false,items:youtubeProfiles}}));
    const channelInputs=page.locator("#connector-editor").getByLabel("Channel URL or ID",{exact:true});
    await channelInputs.nth(0).fill("https://www.youtube.com/channel/"+channelIds[0]+"/streams?si=x#top");
    await channelInputs.nth(1).fill(channelIds[1]);
    const channelMode=page.locator("#connector-editor .provider-rows").getByLabel("Initial collection",{exact:true}).nth(0);
    await channelMode.selectOption("available");
    const backfillUploads=page.locator("#connector-editor").getByLabel("Backfill uploads",{exact:true}).nth(0);
    assert.equal(await backfillUploads.getAttribute("max"),"15");
    assert.equal(await backfillUploads.getAttribute("min"),"1");
    assert.equal(await backfillUploads.inputValue(),"15");
    await backfillUploads.fill("7");
    await page.locator("#connector-editor").getByLabel("Monitoring reason",{exact:true}).nth(0).fill("Fixture video research");
    await page.getByRole("button",{name:"Add channel",exact:true}).click();
    assert.equal(await channelInputs.nth(2).inputValue(),"");
    await page.getByRole("button",{name:"Save connector",exact:true}).click();
    const ytConnector=page.locator('#connector-list > [data-connector-kind="youtube"]');
    await ytConnector.waitFor();
    await providerView(ytConnector,"details");
    const ytConfig=()=>cli("connectors","list").items.find(x=>x.id==="reference-youtube");
    assert.equal(ytConfig().enabled,false,"New connectors remain paused");
    assert.deepEqual(ytConfig().definition.settings.channels.map(c=>c.channel_id),channelIds.slice(0,2));
    assert.deepEqual(ytConfig().definition.settings.channels.map(c=>c.enabled),[true,true]);
    assert.equal(ytConfig().definition.settings.channels[0].backfill_uploads,7);
    assert.equal(ytConfig().definition.settings.channels[0].backfill_days,null);
    const firstChannel=ytConnector.locator(".watched-author").filter({has:page.getByRole("heading",{name:"@Fixture1",exact:true})});
    await firstChannel.waitFor();
    assert.equal(await firstChannel.getByRole("link",{name:"https://www.youtube.com/@Fixture1",exact:true}).count(),1);
    const connectorTabs=page.getByRole("tablist",{name:"Connector providers"});
    const overviewTab=connectorTabs.getByRole("tab",{name:"Overview",exact:true});
    const youtubeTab=connectorTabs.getByRole("tab",{name:"YouTube",exact:true});
    const sourceFinder=page.getByRole("combobox",{name:"Find monitored source",exact:true});
    const finderMatches=page.getByRole("listbox",{name:"Matching monitored sources"});
    const finderClearOfTabs=()=>sourceFinder.evaluate(el=>{
      const box=el.getBoundingClientRect(),tabs=document.querySelector("#connector-tabs").getBoundingClientRect();
      return box.top>=tabs.bottom||box.left>=tabs.right;
    });
    assert.ok(await finderClearOfTabs(),"Source finder stays clear of the provider tabs");
    assert.equal(await youtubeTab.getAttribute("aria-selected"),"true","Creating a connector opens its provider tab");
    assert.equal(await youtubeTab.locator("svg.source-platform-icon").count(),1);
    assert.equal(await ytConnector.locator(":scope > .connector-header-card > .panel-heading .source-platform-icon").count(),1);
    await overviewTab.click();
    assert.equal(await overviewTab.getAttribute("aria-controls"),"connector-overview");
    assert.equal(await ytConnector.isHidden(),true);
    assert.equal(await page.locator("#connector-overview").isVisible(),true);
    const collectionActivity=page.locator("#connector-collection-status");
    const connectorChart=collectionActivity.locator(".overview-chart");
    const lifetimePeriod=collectionActivity.getByRole("button",{name:"Lifetime",exact:true});
    await lifetimePeriod.waitFor();
    assert.equal(await lifetimePeriod.getAttribute("aria-pressed"),"true");
    assert.equal(await collectionActivity.locator(".intake-strip").count(),1);
    assert.equal(await collectionActivity.locator('[data-metric="awaiting_intake"] strong').textContent(),"0");
    assert.equal(await connectorChart.count(),0);
    const providerHealth=page.locator("#connector-overview > #connector-health-summary .overview-connector-table");
    assert.equal(await collectionActivity.locator(".overview-connector-table").count(),0);
    await providerHealth.getByRole("button",{name:"YouTube",exact:true}).waitFor();
    for(const [period,slots] of [["7d",7],["30d",30],["Lifetime",0],["24h",24]]){
      await collectionActivity.getByRole("button",{name:period,exact:true}).click();
      await waitUntil(()=>collectionActivity.getByRole("button",{name:period,exact:true}).getAttribute("aria-pressed").then(v=>v==="true"),"connector activity period "+period);
      assert.equal(await collectionActivity.locator(".overview-chart-column").count(),slots);
    }
    // Shared chart interaction, selection and focus survive the connector
    // status refresh, and stale activity is not presented as current.
    const selectedConnectorSlot=connectorChart.locator('.overview-chart-column[aria-pressed="true"]');
    await selectedConnectorSlot.focus();
    await page.keyboard.press("ArrowLeft");
    await page.evaluate(()=>refreshConnectorActivity(true));
    assert.equal(await selectedConnectorSlot.getAttribute("data-bucket"),"22");
    assert.ok(await selectedConnectorSlot.evaluate(el=>document.activeElement===el));
    const connectorActivityPath="**/collections/reference/connectors/activity?days=all";
    await page.route(connectorActivityPath,route=>route.fulfill({status:503,json:{detail:"fixture failure"}}));
    try{
      await page.evaluate(()=>refreshConnectorActivity(true));
      assert.equal(await collectionActivity.getAttribute("data-stale"),"true");
      assert.equal(await connectorChart.locator(".overview-chart-column").count(),24);
    }finally{await page.unroute(connectorActivityPath);}
    await page.evaluate(()=>refreshConnectorActivity(true));
    assert.equal(await collectionActivity.getAttribute("data-stale"),null);
    const youtubeHealth=providerHealth.getByRole("button",{name:"YouTube",exact:true});
    const connectorViewport=page.viewportSize();
    assert.equal(await youtubeHealth.getByText("YouTube",{exact:true}).isVisible(),true);
    await page.setViewportSize({width:390,height:844});
    assert.equal(await youtubeHealth.getByText("YouTube",{exact:true}).isVisible(),false);
    const {width,height,offsetX,offsetY}=await youtubeHealth.evaluate(button=>{
      const {x,y,width,height}=button.getBoundingClientRect();
      const icon=button.querySelector("svg").getBoundingClientRect();
      return {width,height,offsetX:icon.x+icon.width/2-x-width/2,offsetY:icon.y+icon.height/2-y-height/2};
    });
    assert.equal(width,44);
    assert.equal(height,44);
    assert.ok(Math.abs(offsetX)<0.25&&Math.abs(offsetY)<0.25,"Provider logo is centered in its square button");
    await youtubeHealth.click();
    await page.setViewportSize(connectorViewport);
    assert.equal(await youtubeTab.getAttribute("aria-selected"),"true");
    assert.equal(await ytConnector.isVisible(),true);
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    const creationDraft=page.locator("#connector-editor");
    await creationDraft.getByLabel("Kind",{exact:true}).selectOption("substack");
    await creationDraft.getByLabel("Publication URL",{exact:true}).fill("https://draft.substack.com");
    await overviewTab.click();
    assert.equal(await creationDraft.isHidden(),true);
    assert.equal(await page.locator("#connector-list").isHidden(),true);
    await page.evaluate(()=>refreshConnectors());
    assert.equal(await creationDraft.isHidden(),true);
    await page.getByRole("button",{name:"Resume new connector",exact:true}).click();
    assert.equal(await youtubeTab.getAttribute("aria-selected"),"true");
    assert.equal(await creationDraft.getByLabel("Publication URL",{exact:true}).inputValue(),"https://draft.substack.com");
    await creationDraft.getByRole("button",{name:"Cancel",exact:true}).click();
    await overviewTab.click();
    await overviewTab.press("ArrowRight");
    assert.equal(await youtubeTab.getAttribute("aria-selected"),"true");
    assert.equal(await page.locator("#connector-collection-status").isHidden(),true);
    assert.equal(await ytConnector.isVisible(),true);
    await sourceFinder.fill("Fixture2");
    await finderMatches.getByRole("option",{name:/@Fixture2/}).waitFor();
    await sourceFinder.press("ArrowDown");
    await sourceFinder.press("Enter");
    const foundChannel=ytConnector.locator(".watched-author").filter({has:page.getByRole("heading",{name:"@Fixture2",exact:true})});
    await waitUntil(()=>foundChannel.getByRole("button",{name:"Edit",exact:true}).evaluate(el=>document.activeElement===el),"finder focuses matched channel");
    assert.equal(await sourceFinder.inputValue(),"");
    assert.equal(await finderMatches.isHidden(),true);
    const inspector=page.getByRole("dialog",{name:"Source details",exact:true});
    const dismissInspector=async()=>{
      await inspector.waitFor();
      await page.keyboard.press("Escape");
      await inspector.waitFor({state:"detached"});
    };
    assert.ok(await foundChannel.evaluate(el=>el.closest("dialog")?.open),"Finder opens the source over the current provider view");
    await dismissInspector();
    await overviewTab.click();
    await page.locator("#connector-collection-status").waitFor();
    assert.equal(await ytConnector.isHidden(),true);
    assert.equal(await ytConnector.count(),1,"Overview hides, rather than destroys, configured connectors");
    await youtubeTab.click();
    await assertConnectorPanels(ytConnector);
    await assertConnectorFilters(ytConnector,"channels");
    // A successful discovery plus a caption-download failure is not a
    // transport failure. Backfill and delayed captions must count at every level.
    const videoFixture=ytConfig(),videoAuthor=videoFixture.authors[0],videoNow=new Date().toISOString();
    const videoError={at:videoNow,code:"youtube_auth_required",detail:"YouTube requires sign-in or bot verification. Configure a local YouTube cookie file (DOCSRC_YOUTUBE_COOKIES_FILE) to opt in, or retry later.",
      author_url:videoAuthor.author_url,phase:"admission"};
    const videoIntake={discovered:3,settled:0,pending:2,waiting_captions:1};
    const videoAcceptance={...videoFixture.acceptance,discovered:3};
    const videoProgress={phase:"retry_pending",completed:0,total:2,counts:{replayed:0},account:videoAuthor.author_url,
      pending_items:[{title:"First pending upload",url:"https://www.youtube.com/watch?v=aaaaaaaaaaa"},
        {title:"Second pending upload",url:"https://www.youtube.com/watch?v=bbbbbbbbbbb"}]};
    Object.assign(videoAuthor,{intake_progress:videoIntake,acceptance:videoAcceptance,pending_captions:1,
      pending_batch:true,progress:videoProgress,error_code:videoError.code,failure_count:1});
    Object.assign(videoFixture,{intake_progress:videoIntake,acceptance:videoAcceptance,pending_batch:true,progress:videoProgress,
      error_code:videoError.code,failure_count:1,last_poll_error:videoError,
      poll_activity:{since:videoNow,buckets:Array.from({length:24},(_,i)=>({
        start:new Date(Date.now()-(23-i)*3600000-1000).toISOString(),ok:i===23?1:0,failed:0,poll_errors:i===23?1:0,
        latency_samples:0,latency_total_ms:0,latency_max_ms:0,
        errors:i===23?[{...videoError,scope:"poll",author_key:channelIds[0],count:1}]:[]
      }))}});
    const videoStatusPath="**/collections/reference/connectors/status";
    await page.route(videoStatusPath,async route=>{
      const response=await route.fetch(),data=await response.json();
      data.items=data.items.map(item=>item.id===videoFixture.id?videoFixture:item);
      await route.fulfill({response,json:data});
    });
    await providerView(ytConnector,"telemetry");
    await ytConnector.getByText("1 request OK",{exact:true}).waitFor();
    assert.equal(await ytConnector.getByText("0 failed requests",{exact:true}).count(),1);
    assert.equal(await ytConnector.getByText("1 poll error",{exact:true}).count(),1);
    assert.ok((await ytConnector.locator(".connector-activity-detail").textContent()).includes("@Fixture1 — YouTube authentication required"));
    // The lifetime option reuses the canonical full intake ledger, including
    // outstanding discoveries that are intentionally excluded from the time chart.
    const videoActivityPath="**/collections/reference/connectors/activity?days=all";
    await page.route(videoActivityPath,async route=>{
      const response=await route.fetch(),data=await response.json();
      const pulse=data.periods.lifetime;
      pulse.lifetime={intake_totals:videoFixture.intake_totals,intake_progress:videoIntake,acceptance:videoAcceptance};
      pulse.connectors=pulse.connectors.map(item=>item.kind==="youtube"?{
        ...item,awaiting_intake:2,waiting_captions:1,totals:{discovered:3,accepted:0,unattributed:0}
      }:item);
      await route.fulfill({response,json:data});
    });
    let youtubeLevel=0;
    for(const [tab,panel] of [[overviewTab,page.locator("#connector-collection-status")],
                              [youtubeTab,ytConnector.locator(":scope > .connector-collection-metrics")],
                              [youtubeTab,firstChannel.locator(":scope > .connector-collection-metrics")]]){
      await tab.click();
      if(tab===youtubeTab)await providerView(ytConnector,youtubeLevel++?"details":"telemetry");
      await panel.waitFor();
      if(tab===overviewTab){
        await page.evaluate(()=>refreshConnectorActivity(true));
        await panel.getByRole("button",{name:"Lifetime",exact:true}).click();
        await waitUntil(()=>panel.getByRole("button",{name:"Lifetime",exact:true}).getAttribute("aria-pressed").then(v=>v==="true"),"lifetime intake");
      }
      assert.equal(await panel.locator('[data-metric="discovered"] strong').innerText(),"3");
      assert.equal(await panel.locator('[data-metric="awaiting_intake"] strong').innerText(),"2");
      assert.equal(await panel.locator('[data-metric="waiting_captions"] strong').innerText(),"1");
      assert.ok((await panel.locator(".connector-accepted-metric").textContent()).includes("0 / 3"));
    }
    await page.unroute(videoActivityPath);
    const pendingUploads=firstChannel.locator(".connector-window-summary").filter({has:page.getByText("Uploads awaiting intake (2)",{exact:true})});
    await pendingUploads.waitFor();
    await pendingUploads.getByRole("link",{name:"First pending upload",exact:true}).waitFor();
    await page.evaluate(()=>renderConnectors(connectorItems,true));
    assert.equal(await pendingUploads.isVisible(),true);
    // A later successful poll may leave delayed uploads in the caption
    // queue. Historical errors must not be presented as active failures.
    const successAt=new Date(Date.parse(videoNow)+1000).toISOString();
    const queuedCaptions=[
      {title:"Recently discovered upload",url:"https://www.youtube.com/watch?v=ccccccccccc",reason:"initial_delay",eligible_at:new Date(Date.parse(videoNow)+7200000).toISOString(),attempts:0},
      {title:"Captions unavailable upload",url:"https://www.youtube.com/watch?v=ddddddddddd",reason:"captions",eligible_at:new Date(Date.parse(videoNow)+3600000).toISOString(),attempts:1},
      {title:"Livestream replay",url:"https://www.youtube.com/watch?v=eeeeeeeeeee",reason:"replay",eligible_at:new Date(Date.parse(videoNow)+10800000).toISOString(),attempts:2}
    ];
    const captionIntake={discovered:3,settled:0,pending:0,waiting_captions:3};
    const cleanProgress={phase:"idle",completed:0,total:null,counts:{}};
    Object.assign(videoAuthor,{intake_progress:captionIntake,pending_captions:3,caption_queue:queuedCaptions,
      pending_batch:false,progress:null,error_code:null,failure_count:0,last_success:successAt,last_attempt:successAt});
    Object.assign(videoFixture,{status_at:successAt,intake_progress:captionIntake,pending_batch:false,progress:cleanProgress,
      error_code:null,failure_count:0,last_success:successAt,last_attempt:successAt,counts:{replayed:0}});
    const captionPanel=firstChannel.locator(".connector-caption-queue");
    await captionPanel.getByText(/awaiting first retrieval/).waitFor();
    const captionSummary=await captionPanel.locator("h5").textContent();
    assert.ok(captionSummary.includes("30 h initial delay"));
    assert.ok((await ytConnector.locator(":scope > .connector-collection-metrics").textContent()).includes("30 h initial delay"));
    assert.ok(captionSummary.includes("1 without matching captions at last check"));
    assert.ok(captionSummary.includes("1 awaiting a completed replay"));
    assert.ok(captionSummary.includes("Eligible from "+await page.evaluate(value=>shortDate(value),queuedCaptions[1].eligible_at)));
    assert.ok((await ytConnector.locator(".connector-activity-detail").textContent()).includes("Later poll succeeded"));
    await captionPanel.waitFor();
    await captionPanel.getByRole("link",{name:"Recently discovered upload",exact:true}).waitFor();
    assert.ok((await captionPanel.textContent()).includes("No matching captions at last check"));
    await page.evaluate(()=>renderConnectors(connectorItems,true));
    assert.equal(await captionPanel.isVisible(),true);
    const captionPollPath="**/collections/reference/connectors/reference-youtube/actions";
    await page.route(captionPollPath,route=>route.fulfill({json:videoFixture}));
    await firstChannel.getByRole("button",{name:"Poll now",exact:true}).click();
    await page.locator("#status").filter({hasText:"without matching captions at last check"}).waitFor();
    await page.unroute(captionPollPath);
    await page.unroute(videoStatusPath);
    await page.evaluate(state=>renderConnectors([state],true),ytConfig());
    await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
    await page.locator('[data-directory="details"]').click();
    const source=page.locator("#sources-page .source-directory-card").filter({has:page.getByRole("heading",{name:"@Fixture1",exact:true})});
    await source.getByRole("link",{name:"https://www.youtube.com/@Fixture1",exact:true}).waitFor();
    assert.equal(await source.locator(".source-routing-badge").count(),1,"A monitored endpoint shows its routing policy");
    await source.getByRole("button",{name:"Connector settings",exact:true}).click();
    await firstChannel.waitFor();
    await waitUntil(()=>firstChannel.getByRole("button",{name:"Edit",exact:true}).evaluate(el=>document.activeElement===el),
      "Source settings deep-link focuses the individual channel editor");
    await firstChannel.getByRole("button",{name:"Pause channel",exact:true}).click();
    await firstChannel.getByRole("button",{name:"Resume channel",exact:true}).waitFor();
    assert.equal(await youtubeTab.getAttribute("aria-selected"),"true","Source settings selects its connector tab");
    await dismissInspector();
    await sourceFinder.fill(channelIds[0]);
    await finderMatches.getByRole("option",{name:/@Fixture1/}).click();
    await inspector.getByRole("button",{name:"Resume channel",exact:true}).waitFor();
    await firstChannel.waitFor();
    await dismissInspector();
    const beforeShared=ytConfig().definition.settings.channels;
    await ytConnector.getByRole("button",{name:"Connector settings",exact:true}).click();
    const sharedEditor=ytConnector.locator(":scope > .connector-header-card > .connector-inline-editor");
    assert.equal(await sharedEditor.getByLabel("Channel URL or ID",{exact:true}).count(),0,
      "Connector settings must contain only shared defaults");
    assert.equal(await sharedEditor.getByRole("button",{name:"Add channel",exact:true}).count(),0);
    await sharedEditor.getByLabel("Caption delay (hours)",{exact:true}).fill("31");
    await sharedEditor.getByRole("button",{name:"Save connector",exact:true}).click();
    await sharedEditor.waitFor({state:"detached"});
    assert.deepEqual(ytConfig().definition.settings.channels,beforeShared);

    await providerView(ytConnector,"details");
    const secondChannel=ytConnector.locator(".watched-author").filter({has:page.getByRole("heading",{name:"@Fixture2",exact:true})});
    await firstChannel.getByRole("button",{name:"Edit",exact:true}).click();
    const editChannel=firstChannel.locator(":scope > .connector-inline-editor");
    await editChannel.waitFor();
    assert.equal(await editChannel.evaluate(el=>el.previousElementSibling.classList.contains("panel-heading")),true,
      "Individual channel editor is immediately below its own card header");
    assert.equal(await sharedEditor.count(),0,"Editing a channel must never open the connector header editor");
    assert.equal(await editChannel.locator("fieldset").count(),1);
    assert.equal(await editChannel.getByLabel("Channel URL or ID",{exact:true}).inputValue(),"https://www.youtube.com/@Fixture1");
    assert.equal(await editChannel.getByLabel("Backfill uploads",{exact:true}).inputValue(),"7");
    assert.equal(await editChannel.getByLabel("Backfill uploads",{exact:true}).isDisabled(),true);
    assert.equal(await editChannel.getByLabel("Caption delay (hours)",{exact:true}).isVisible(),false);
    await editChannel.getByLabel("Caption language override",{exact:true}).fill("de");
    const channelPriority=editChannel.getByRole("combobox",{name:"Research priority",exact:true});
    assert.equal(await channelPriority.inputValue(),"standard");
    await channelPriority.selectOption("experimental");
    // The shared watch-list editor retains another live draft during a save.
    await secondChannel.getByRole("button",{name:"Edit",exact:true}).click();
    const secondDraft=secondChannel.locator(":scope > .connector-inline-editor");
    await secondDraft.getByLabel("Caption language override",{exact:true}).fill("fr");
    await editChannel.getByRole("button",{name:"Save changes",exact:true}).click();
    await editChannel.waitFor({state:"detached"});
    assert.equal(await secondDraft.getByLabel("Caption language override",{exact:true}).inputValue(),"fr");
    await secondDraft.getByRole("button",{name:"Cancel",exact:true}).click();
    assert.equal(ytConfig().definition.settings.channels[0].language,"de");
    await firstChannel.getByText("Experimental research priority",{exact:true}).waitFor();
    await page.locator("#routine-status").getByText("Channel configuration saved.",{exact:true}).waitFor();
    assert.deepEqual(ytConfig().definition.settings.channels[1],beforeShared[1]);

    const topChannelAdd=ytConnector.locator('button[data-author-add="top"]');
    const bottomChannelAdd=ytConnector.locator('button[data-author-add="bottom"]');
    const channelOrder=ytConnector.getByRole("combobox",{name:"Sort monitored channels",exact:true});
    assert.equal(await topChannelAdd.evaluate(el=>!!el.parentElement.querySelector("select")),true);
    await channelOrder.selectOption("added-desc");
    assert.equal(await channelOrder.inputValue(),"added-desc");
    await channelOrder.selectOption("configured");
    await topChannelAdd.click();
    const addChannelEditor=ytConnector.locator(":scope > .connector-members-card > .connector-inline-editor");
    assert.equal(await addChannelEditor.evaluate(el=>el.previousElementSibling.classList.contains("monitored-authors-heading")),true,
      "Top channel addition belongs directly after Monitored channels, not above the network overview");
    assert.equal(await topChannelAdd.getAttribute("aria-expanded"),"true");
    assert.equal(await bottomChannelAdd.getAttribute("aria-expanded"),"true");
    await bottomChannelAdd.click();
    await addChannelEditor.waitFor({state:"detached"});
    await bottomChannelAdd.click();
    assert.equal(await addChannelEditor.evaluate(el=>el.previousElementSibling.dataset.authorAdd),"bottom");
    await addChannelEditor.getByLabel("Channel URL or ID",{exact:true}).fill(channelIds[2]);
    await addChannelEditor.getByLabel("Initial collection",{exact:true}).selectOption("available");
    assert.equal(await addChannelEditor.getByLabel("Backfill uploads",{exact:true}).inputValue(),"15");
    const videoSource=cli("sources","list").items.find(s=>s.name===channelIds[0]);
    await addChannelEditor.getByLabel("Source identity",{exact:true}).selectOption(videoSource.id);
    assert.equal(await addChannelEditor.getByLabel("Monitoring reason",{exact:true}).inputValue(),"Fixture video research");
    assert.equal(await addChannelEditor.getByRole("combobox",{name:"Research priority",exact:true}).inputValue(),"experimental");
    await addChannelEditor.getByRole("button",{name:"Add channel",exact:true}).click();
    await addChannelEditor.waitFor({state:"detached"});
    assert.deepEqual(ytConfig().definition.settings.channels.map(c=>c.enabled),[false,true,true],
      "Preserve paused existing channels and always enable new ones");
    assert.equal(ytConfig().definition.settings.channels[2].source_identity.id,videoSource.id);
    assert.equal(ytConfig().definition.settings.channels[2].monitoring_reason,"Fixture video research");
    assert.equal(ytConfig().definition.settings.channels[2].research_priority,"experimental");
    assert.equal(ytConfig().definition.settings.channels[2].backfill_uploads,15);
    await firstChannel.getByRole("button",{name:"Resume channel",exact:true}).click();
    await firstChannel.getByRole("button",{name:"Pause channel",exact:true}).waitFor();
    assert.deepEqual(ytConfig().definition.settings.channels.map(c=>c.enabled),[true,true,true]);
    const third=ytConnector.locator(".watched-author").filter({has:page.getByRole("heading",{name:"@Fixture3",exact:true})});
    await third.getByRole("button",{name:"Remove channel",exact:true}).click();
    const channelUndo=page.locator('#undo-actions .undo-action[aria-label="Removing @Fixture3"]').locator("button");
    await page.locator("#undo-count").click();
    await channelUndo.click();
    assert.equal(ytConfig().definition.settings.channels.length,3);
    await third.getByRole("button",{name:"Remove channel",exact:true}).click();
    // The optimistic hide/re-render is not proof of a committed deletion.
    await page.locator("#routine-status").filter({hasText:"Channel removed. Collected content retained."}).waitFor({timeout:45000});
    await third.waitFor({state:"detached",timeout:45000});
    const yt=ytConfig();
    assert.deepEqual(yt.definition.settings.channels.map(c=>c.channel_id),channelIds.slice(0,2));
    await sourceFinder.fill("Fixture3");
    await finderMatches.getByText("No matching monitored sources.",{exact:true}).waitFor();
    await page.getByRole("button",{name:"Clear find monitored source",exact:true}).click();
    assert.equal(await sourceFinder.inputValue(),"");
    assert.equal(await finderMatches.isHidden(),true);
    await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
    await page.locator('[data-directory="details"]').click();
    await source.waitFor();
    await source.getByRole("link",{name:"https://www.youtube.com/@Fixture3",exact:true}).waitFor();
    await page.locator("#source-directory-status").selectOption("tracked");
    assert.equal(await source.locator(".source-directory-endpoint").count(),1,
      "Removed channel should not remain on a configured identity");
    assert.equal(await source.getByRole("link",{name:"https://www.youtube.com/@Fixture3",exact:true}).count(),0);
    assert.equal(await page.locator('#source-directory-options option[value="https://www.youtube.com/@Fixture3"]').count(),0);
    // Attach another platform to the identity so it remains visible when
    // the entire YouTube connector is deleted.
    const linkedSource=cli("sources","list").items.find(s=>s.id===videoSource.id);
    const temporaryRssFile=path.join(root,"temporary-rss.json");
    fs.writeFileSync(temporaryRssFile,JSON.stringify({kind:"rss",settings:{endpoint:"https://temporary.example/feed",
      source_identity:{id:linkedSource.id,revision:linkedSource.revision},monitoring_reason:linkedSource.monitoring_reason}}));
    cli("connectors","configure",temporaryRssFile);
    const temporaryRss=cli("connectors","list").items.find(x=>x.definition.kind==="rss");
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    await youtubeTab.waitFor();
    assert.equal(await youtubeTab.getAttribute("aria-selected"),"true","Connector tab is remembered after navigation");
    cli("connectors","delete",yt.id,"--revision",String(yt.revision),"--confirm",yt.generation);
    await page.locator('#connector-list > [data-connector-kind="youtube"]').waitFor({state:"detached"});
    assert.equal(await overviewTab.getAttribute("aria-selected"),"true","Deleted connector tab falls back to Overview");
    assert.equal(await page.locator("#connector-list").isHidden(),true);
    assert.equal(await page.locator("#connector-overview").isVisible(),true);
    await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
    await page.locator('[data-directory="details"]').click();
    const remainingSource=page.locator("#sources-page .source-directory-card").filter({
      has:page.getByRole("link",{name:"https://temporary.example/feed",exact:true})});
    await remainingSource.waitFor();
    assert.equal(await remainingSource.locator(".source-directory-endpoint").count(),1,
      "Deleted connector should not remain on an identity with another active platform");
    assert.equal(await remainingSource.getByRole("img",{name:"YouTube",exact:true}).count(),0);
    await page.locator("#source-directory-status").selectOption("removed");
    await source.getByRole("link",{name:"https://www.youtube.com/@Fixture1",exact:true}).waitFor();
    assert.equal(await source.locator(".source-routing-badge").count(),0,"Removed endpoints have no current routing policy");
    assert.equal(await source.getByRole("link",{name:"https://temporary.example/feed",exact:true}).count(),0,
      "Historical mappings remain accessible only with the corresponding status filter");
    await page.locator("#source-directory-status").selectOption("tracked");
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    cli("connectors","delete",temporaryRss.id,"--revision",String(temporaryRss.revision),"--confirm",temporaryRss.generation);
    await page.locator('#connector-list > [data-connector-kind="rss"]').waitFor({state:"detached"});
    await page.unroute(/\/sources\/profiles(?:\?platform=youtube)?$/);
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    await page.getByLabel("Kind",{exact:true}).selectOption("substack");
    await page.getByLabel("Publication URL",{exact:true}).fill("https://fixture.substack.com");
    const mib=1024*1024;
    await setByteSlider(page.getByLabel("Max poll size",{exact:true}),32*mib,"32M");
    const maxFeedSlider=page.getByLabel("Max feed size",{exact:true});
    assert.equal(await maxFeedSlider.getAttribute("aria-valuetext"),"Server default");
    await setByteSlider(maxFeedSlider,16*mib,"16M");
    const maxItemSlider=page.getByLabel("Max feed item size",{exact:true});
    await setByteSlider(maxItemSlider,512*1024,"512K");
    await setByteSlider(maxItemSlider,4*mib,"4M");
    const subAcquisition=page.getByLabel("Acquisition",{exact:true});
    const skipPreviews=page.getByLabel("Skip likely paid previews",{exact:true});
    await skipPreviews.check();
    await subAcquisition.selectOption("subscriber");
    const cookieSetup=page.getByText("Subscriber cookie setup",{exact:true});
    await cookieSetup.waitFor();
    const setup=cookieSetup.locator("..");
    assert.equal(await setup.getAttribute("open"),null);
    await cookieSetup.click();
    assert.match(await setup.innerText(),/substack\.sid=VALUE/);
    assert.match(await setup.innerText(),/Settings → Installation/);
    assert.match(await setup.innerText(),/chmod 700/);
    assert.match(await setup.innerText(),/chmod 600/);
    assert.match(await setup.innerText(),/no restart needed/);
    await cookieSetup.click();
    await skipPreviews.waitFor({state:"hidden"});
    const subscriberLimit=page.getByLabel("Max article size",{exact:true});
    assert.equal(await subscriberLimit.getAttribute("aria-valuetext"),"Server default");
    await setByteSlider(subscriberLimit,2*mib,"2M");
    await subAcquisition.selectOption("provider_record");
    await skipPreviews.waitFor({state:"visible"});
    assert.equal(await cookieSetup.isHidden(),true);
    assert.equal(await skipPreviews.isChecked(),true);
    // Simulate a precise limit previously set via the CLI, including the
    // one-extra-byte case that used to render as 3.00000095367432 MiB.
    const subConfigurePath="**/api/v2/collections/reference/connectors/configure";
    await page.route(subConfigurePath,route=>{
      const data=route.request().postDataJSON();
      data.definition.settings.feeds[0].max_article_bytes=3*mib+1;
      return route.continue({postData:JSON.stringify(data)});
    });
    try{
      await page.getByRole("button",{name:"Save connector",exact:true}).click();
      await page.locator('#connector-list > [data-connector-kind="substack"]').waitFor();
    }finally{await page.unroute(subConfigurePath);}
    const subCard=page.locator('#connector-list > [data-connector-kind="substack"]');
    await subCard.getByRole("heading",{name:"Substack",exact:true}).waitFor();
    const subTab=connectorTabs.getByRole("tab",{name:"Substack",exact:true});
    await subTab.click();
    await assertConnectorPanels(subCard);
    await assertConnectorFilters(subCard,"publications");
    await page.setViewportSize({width:390,height:844});
    const publicationHeader=subCard.locator(".monitored-authors-heading");
    const sortBounds=await publicationHeader.getByRole("combobox",{name:"Sort monitored publications"}).boundingBox();
    const addBounds=await publicationHeader.getByRole("button",{name:"Add publication",exact:true}).boundingBox();
    assert.ok(Math.abs(sortBounds.y-addBounds.y)<=2,"Sort and Add publication share a row on mobile");
    await page.setViewportSize({width:1280,height:900});
    await subCard.getByRole("button",{name:"Add publication",exact:true}).first().click();
    const publicationDraft=subCard.locator(".connector-inline-editor");
    await publicationDraft.getByLabel("Publication URL",{exact:true}).fill("https://unfinished.substack.com");
    await overviewTab.click();
    assert.equal(await subCard.isHidden(),true);
    assert.equal(await publicationDraft.isHidden(),true);
    await page.evaluate(()=>renderConnectors(connectorItems,true));
    assert.equal(await publicationDraft.isHidden(),true);
    await subTab.click();
    assert.equal(await publicationDraft.getByLabel("Publication URL",{exact:true}).inputValue(),"https://unfinished.substack.com");
    await publicationDraft.getByRole("button",{name:"Cancel",exact:true}).click();
    const subConfig=()=>cli("connectors","list").items.find(x=>x.definition.kind==="substack");
    assert.equal(subConfig().enabled,false);
    assert.equal(subConfig().definition.settings.feeds[0].endpoint,"https://fixture.substack.com/feed");
    assert.equal(subConfig().definition.settings.feeds[0].skip_paid_previews,true);
    assert.equal(subConfig().definition.budget.bytes,32*mib);
    assert.equal(subConfig().definition.settings.feeds[0].max_feed_bytes,16*mib);
    assert.equal(subConfig().definition.settings.feeds[0].max_item_bytes,4*mib);
    assert.equal(subConfig().definition.settings.feeds[0].max_article_bytes,3*mib+1);
    const subPublication=subCard.locator(".watched-author").first();
    await subPublication.locator(".status-title > .source-routing-badge").waitFor();
    assert.deepEqual(await page.evaluate(()=>{
      const parent=document.createElement("div"),modes=[["all",false],["none",true],["all_relevant",true],["none",false]];
      const labels=modes.map(([archive,delivery_enabled])=>{
        const chip=routingBadge(parent,{archive,delivery_enabled});
        return [chip.textContent,chip.dataset.tone];
      });
      const feed={endpoint:"https://mixed.example/feed",policy:{archive:"none",delivery_enabled:true},
        author_overrides:{writer:{archive:"all"}}};
      const item={definition:{kind:"rss",settings:{feeds:[feed]}}};
      const {policy,mode}=sourceRouting(feed,item);
      const chip=routingBadge(parent,policy,mode==="mixed");
      return [...labels,[chip.textContent,chip.dataset.tone]];
    }),[["Archive only","neutral"],["Forward only","neutral"],["Archive & forward","neutral"],
      ["No archive or forwarding","neutral"],["Mixed routing","neutral"]]);
    await subPublication.getByRole("link",{name:"https://fixture.substack.com",exact:true}).waitFor();
    await subPublication.getByRole("button",{name:"Edit",exact:true}).click();
    const subEditor=subPublication.locator(".connector-inline-editor");
    await subEditor.getByLabel("Acquisition",{exact:true}).selectOption("subscriber");
    assert.equal(await subEditor.getByLabel("Maximum archive pages",{exact:true}).count(),0);
    const preciseLimit=subEditor.getByLabel("Max article size",{exact:true});
    assert.equal(await preciseLimit.getAttribute("aria-valuetext"),(3*mib+1).toLocaleString()+" bytes");
    assert.equal(await preciseLimit.locator("..").locator("output").textContent(),"3M");
    await subEditor.getByRole("button",{name:"Save changes",exact:true}).click();
    await subEditor.waitFor({state:"detached"});
    assert.equal(subConfig().definition.settings.feeds[0].max_article_bytes,3*mib+1);
    assert.equal(subConfig().definition.settings.feeds[0].acquisition,"subscriber");
    await subPublication.getByRole("button",{name:"Archive history",exact:true}).click();
    const archiveDialog=page.getByRole("dialog",{name:"Archive history"});
    await archiveDialog.getByRole("button",{name:"Start archive",exact:true}).click();
    await subPublication.getByRole("heading",{name:"Historical archival",exact:true}).waitFor();
    const publicationActions=subPublication.locator(".panel-stat-section").filter({hasText:"Historical archival"});
    await publicationActions.getByRole("button",{name:"Pause archive",exact:true}).waitFor();
    assert.equal(subConfig().authors[0].archive.status,"running");
    await publicationActions.getByRole("button",{name:"Pause archive",exact:true}).click();
    await publicationActions.getByRole("button",{name:"Resume archive",exact:true}).click();
    await publicationActions.getByRole("button",{name:"Cancel archive",exact:true}).click();
    await publicationActions.getByRole("button",{name:"Archive again",exact:true}).waitFor();
    assert.equal(subConfig().authors[0].archive.status,"cancelled");
    await assertArchiveHttpInspector(page,subPublication);
    await providerView(subCard,"details");
    await subPublication.getByRole("button",{name:"Pause publication",exact:true}).click();
    await subPublication.getByRole("button",{name:"Resume publication",exact:true}).waitFor();
    assert.equal(subConfig().definition.settings.feeds[0].enabled,false);
    await subPublication.getByRole("button",{name:"Resume publication",exact:true}).click();
    await subPublication.getByRole("button",{name:"Pause publication",exact:true}).waitFor();
    const sub=subConfig();
    cli("connectors","delete",sub.id,"--revision",String(sub.revision),"--confirm",sub.generation);
    await subCard.waitFor({state:"detached"});
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    await page.getByLabel("Kind",{exact:true}).selectOption("rss");
    assert.equal(await page.getByLabel("Connector name",{exact:true}).count(),0);
    await page.getByLabel("Feed URL",{exact:true}).fill("https://example.org/feed");
    await page.locator("#connector-editor").getByText("Author policies",{exact:true}).click();
    await page.getByRole("button",{name:"Add author policy",exact:true}).click();
    await page.locator("#connector-editor").getByLabel("Author",{exact:true}).fill("Fixture author");
    await page.getByLabel("Author processing",{exact:true}).selectOption("automatic");
    await page.getByRole("button",{name:"Save connector",exact:true}).click();
    await page.locator("#connector-list").getByRole("heading",{name:"RSS",exact:true}).waitFor();
    const initialRssCard=page.locator('#connector-list > [data-connector-kind="rss"]');
    await assertConnectorPanels(initialRssCard);
    await assertConnectorFilters(initialRssCard,"feeds");
    const feed=cli("connectors","list").items[0];
    assert.equal(feed.enabled,false);
    assert.equal(feed.definition.settings.feeds[0].author_overrides["fixture author"].admission,"automatic");
    assert.equal(await page.locator("#connector-list pre").count(),0);
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    await page.locator("#connector-editor").getByLabel("Kind",{exact:true}).selectOption("pubmed");
    await page.locator("#connector-editor").getByLabel("PubMed query",{exact:true}).fill("synthetic query");
    await page.locator("#connector-editor").getByLabel("Kind",{exact:true}).selectOption("twitter");
    const editor=page.locator("#connector-editor");
    assert.equal(await editor.getByLabel("Destination collection",{exact:true}).inputValue(),"reference");
    assert.equal(await editor.getByLabel("Default processing",{exact:true}).isVisible(),false);
    assert.equal(await editor.getByRole("button",{name:"Customize connector policy",exact:true}).isVisible(),true);
    assert.equal(await editor.getByLabel("Adaptive polling",{exact:true}).isChecked(),true);
    assert.equal(await editor.getByLabel("Minimum poll interval (minutes)",{exact:true}).inputValue(),"15");
    assert.equal(await editor.getByLabel("Maximum poll interval (minutes)",{exact:true}).inputValue(),"240");
    for(const [label,value] of [["Standard page target","40%"],["Low page target","70%"],["Requested timeline page size","20"]])
      assert.equal(await editor.getByLabel(label,{exact:true}).getAttribute("aria-valuetext"),value);
    for(const [name,value,lower] of [
      ["Priority poll interval (minutes)","10","5"],["Priority author limit","5","0"],
      ["Minimum gap between polls (seconds)","15","10"],["Initial backoff (seconds)","30","15"],
      ["Maximum backoff (seconds)","300","60"]]){
      const input=editor.getByLabel(name,{exact:true});
      assert.equal(await input.inputValue(),value);
      assert.equal(await input.getAttribute("min"),lower);
    }
    // Archive-all sources bypass relevance classification and expose Yes/No.
    assert.equal(await editor.getByLabel("Replies",{exact:true}).isChecked(),true);
    assert.equal(await editor.getByLabel("Pages per account",{exact:true}).count(),0);
    assert.equal(await editor.getByLabel("Posts per page",{exact:true}).count(),0);
    assert.equal(await editor.getByLabel("Author initial collection",{exact:true}).count(),0);
    const history=editor.getByLabel("Start historical archival",{exact:true});
    assert.equal(await history.isChecked(),false);
    await history.check();
    await editor.getByLabel("Archive scope").selectOption("date");
    await editor.getByLabel("Archive back to").fill("2020-05-15");
    await history.uncheck();
    await editor.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("Fixture hardware specialist");
    await editor.getByLabel("Author processing",{exact:true}).selectOption("automatic");
    await editor.getByLabel("Download media",{exact:true}).selectOption("all");
    assert.equal(await editor.getByLabel("Max image size",{exact:true}).locator("..").locator("output").textContent(),"8M");
    await setByteSlider(editor.getByLabel("Max image size",{exact:true}),2*mib,"2M");
    await setByteSlider(editor.getByLabel("Max video size",{exact:true}),16*mib,"16M");
    assert.equal(await editor.getByLabel("Connector name",{exact:true}).count(),0);
    assert.equal(await editor.getByLabel("ID",{exact:true}).count(),0);
    assert.equal(await editor.getByLabel("Display name (optional)",{exact:true}).count(),0);
    const authorUrls=editor.getByLabel("Author profile URL",{exact:true});
    const authorUrl="https://twitter.com/fixture/media?si=x#top";
    await authorUrls.fill(authorUrl);
    const addAccount=editor.getByRole("button",{name:"Add account",exact:true});
    await addAccount.click();
    assert.equal(await authorUrls.count(),2);
    assert.equal(await authorUrls.nth(1).inputValue(),"");
    const extraAccount=editor.locator(".provider-rows > fieldset").nth(1);
    await extraAccount.getByRole("button",{name:"Cancel adding account",exact:true}).click();
    assert.equal(await authorUrls.count(),1);
    assert.equal(await authorUrls.inputValue(),authorUrl);
    assert.equal(await editor.getByRole("button",{name:"Cancel adding account",exact:true}).count(),0);
    await page.locator("#connector-editor").getByLabel("Download media",{exact:true}).selectOption("none");
    assert.equal(await editor.getByLabel("Replies",{exact:true}).isChecked(),true);
    // Verify the new author form sends only the monitoring reason. Seed an
    // explicitly authored old research-interest value to exercise consolidation.
    const configurePath="**/api/v2/collections/reference/connectors/configure";
    await page.route(configurePath,route=>{
      const data=route.request().postDataJSON(),account=data.definition.settings.accounts[0];
      assert.equal(account.policy.classifier?.research_interests??null,null);
      account.policy.classifier={...account.policy.classifier,research_interests:"Prior distinct research context"};
      return route.continue({postData:JSON.stringify(data)});
    });
    try{
      await page.getByRole("button",{name:"Save connector",exact:true}).click();
      await page.locator("#connector-list").getByRole("heading",{name:"X / Twitter",exact:true}).waitFor();
    }finally{await page.unroute(configurePath);}
    const twitter=cli("connectors","list").items.find(x=>x.definition.kind==="twitter");
    assert.equal(twitter.definition.settings.accounts.length,1);
    assert.equal(twitter.definition.settings.accounts[0].media,"none");
    assert.equal(twitter.definition.settings.accounts[0].include_replies,true);
    assert.equal(twitter.definition.settings.accounts[0].reply_criteria,"selective");
    assert.equal(twitter.definition.settings.accounts[0].policy.admission,"automatic");
    assert.equal(twitter.definition.settings.accounts[0].image_max_bytes,2*mib);
    assert.equal(twitter.definition.settings.accounts[0].video_max_bytes,16*mib);
    assert.equal(twitter.definition.settings.accounts[0].initial_mode,"from_now");
    assert.equal(twitter.definition.settings.accounts[0].monitoring_reason,"Fixture hardware specialist");
    // Canonical source management uses the same real connector definitions.
    // Cosmetic profile lookups must not contact live fixture accounts or
    // websites; verify the endpoint row against deterministic metadata instead.
    let profileRequests=0;
    await page.route("**/sources/profiles",route=>{
      profileRequests++;
      return route.fulfill({json:{pending:false,items:[
        {platform:"twitter",locator:"https://x.com/fixture",display_name:"Fixture Public Name",description:"Public profile bio",statuses_count:321},
        {platform:"rss",locator:"https://example.org/feed",icon:"data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA3sAAAAASUVORK5CYII="}
      ]}});
    });
    await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
    await page.locator('[data-directory="details"]').click();
    const sourcePage=page.locator("#sources-page");
    const sourceCard=name=>sourcePage.locator(".source-directory-card").filter({
      has:page.getByRole("heading",{name,exact:true})});
    await sourceCard("@fixture").getByText("Fixture hardware specialist",{exact:true}).waitFor();
    const profileRow=sourceCard("@fixture").locator(".source-directory-endpoint");
    await profileRow.locator('.status-title > .source-routing-badge[data-routing="archive-forward"]').filter({hasText:"Archive & forward"}).waitFor();
    await profileRow.getByText("Fixture Public Name",{exact:true}).waitFor();
    assert.equal(await profileRow.getByRole("img",{name:"X / Twitter",exact:true}).count(),1);
    await profileRow.getByText("321 total posts",{exact:true}).waitFor();
    assert.equal(await profileRow.getByText("Public profile bio",{exact:true}).count(),1);
    assert.equal(await profileRow.getByRole("link",{name:"https://x.com/fixture",exact:true}).count(),1);
    await sourceCard("example.org").getByRole("img",{name:"Website favicon",exact:true}).waitFor();
    assert.equal(await sourcePage.locator('#source-directory-options option[value="Fixture Public Name"]').count(),1);
    const confirmedProfileRequests=profileRequests;
    assert.ok(confirmedProfileRequests>=1);
    await page.locator("#dashboard-nav").getByRole("button",{name:"Capture",exact:true}).click();
    await page.locator("#dashboard-nav").getByRole("button",{name:"Sources",exact:true}).click();
    await profileRow.getByText("Fixture Public Name",{exact:true}).waitFor();
    await profileRow.getByText("Public profile bio",{exact:true}).waitFor();
    // Let a mistakenly started background profile request reach the route.
    await page.waitForTimeout(150);
    assert.equal(profileRequests,confirmedProfileRequests,"Reopening Sources reuses cached profile metadata");
    assert.equal(await sourcePage.getByRole("button",{name:"Refresh",exact:true}).count(),0);
    assert.equal(await sourcePage.getByLabel("Group by",{exact:true}).inputValue(),"priority");
    assert.deepEqual(await page.evaluate(()=>{
      const cache=new Map(),otherCache=new Map(),now=1000000;
      const ep={platform:"twitter",locator:"https://x.com/cache-test",status:"monitoring"},
        other={platform:"twitter",locator:"https://x.com/new-cache-test",status:"monitoring"};
      const key=sourceProfileKey(ep),keys=sourceProfileKeys([ep]),both=sourceProfileKeys([ep,other]);
      const profile={...ep,display_name:"Cached profile"};
      cacheSourceProfiles(cache,keys,{items:[profile],pending:true},now);
      const pending=sourceProfilesFresh(cache,keys,now);
      cacheSourceProfiles(cache,keys,{items:[profile],pending:false},now);
      const fresh=sourceProfilesFresh(cache,keys,now+1);
      const newEndpoint=sourceProfilesFresh(cache,both,now+1);
      const differentScope=sourceProfilesFresh(otherCache,keys,now+1);
      const expired=sourceProfilesFresh(cache,keys,now+SOURCE_PROFILE_SUCCESS_MS);
      cacheSourceProfiles(cache,both,{items:[],pending:false},now+SOURCE_PROFILE_SUCCESS_MS);
      const retained=cache.get(key).profile.display_name;
      const negativeFresh=sourceProfilesFresh(cache,both,now+SOURCE_PROFILE_SUCCESS_MS+1);
      const negativeExpired=sourceProfilesFresh(cache,both,now+SOURCE_PROFILE_SUCCESS_MS+SOURCE_PROFILE_FAILURE_MS);
      const removed=sourceProfileKeys([{...ep,status:"removed"}]).size;
      return {pending,fresh,newEndpoint,differentScope,expired,retained,negativeFresh,negativeExpired,removed};
    }),{pending:false,fresh:true,newEndpoint:false,differentScope:false,expired:false,
      retained:"Cached profile",negativeFresh:true,negativeExpired:false,removed:0});
    await sourceCard("@fixture").getByRole("button",{name:"Edit",exact:true}).click();
    const sourceEdit=sourcePage.locator(".source-directory-editor");
    await sourceEdit.getByLabel("Name",{exact:true}).fill("Fixture analyst");
    await sourceEdit.getByLabel("Type",{exact:true}).selectOption("person");
    const researchPriority=sourceEdit.getByLabel("Research priority",{exact:true});
    assert.equal(await researchPriority.inputValue(),"standard");
    await researchPriority.selectOption("high");
    await sourceEdit.getByLabel("Aliases (one per line)",{exact:true}).fill("Alt Fixture");
    const newCategory=sourceEdit.getByRole("textbox",{name:"New category",exact:true});
    for(const name of ["Macro","Crypto"]){
      await newCategory.fill(name);
      await newCategory.press("Enter");
    }
    await sourceEdit.getByRole("button",{name:"Save",exact:true}).click();
    await sourceEdit.waitFor({state:"detached"});
    assert.equal(await sourceCard("Fixture analyst").count(),1);
    assert.equal(await sourceCard("Fixture analyst").first().getByText("High research priority",{exact:true}).count(),1);
    await sourceCard("Fixture analyst").getByRole("button",{name:"High research priority",exact:true}).click();
    assert.equal(await sourcePage.getByLabel("Research priority",{exact:true}).inputValue(),"high");
    assert.equal(await sourceCard("example.org").count(),0);
    await sourcePage.getByLabel("Research priority",{exact:true}).selectOption("");
    await sourcePage.getByLabel("Group by",{exact:true}).selectOption("category");
    assert.equal(await sourceCard("Fixture analyst").count(),2);
    assert.equal(await sourceCard("Fixture analyst").first().locator(".status-title > .source-category-badge").count(),2);
    assert.equal(await sourcePage.locator('#source-directory-options option[value="Alt Fixture"]').count(),1);
    // Enter inline renaming through its documented keyboard action; double
    // clicks on a details summary can toggle the group between clicks.
    await sourcePage.locator(".source-category-name").filter({hasText:"Macro"}).press("F2");
    const renameCategory=sourcePage.getByLabel("Rename category",{exact:true});
    await renameCategory.fill("Global Macro");
    await renameCategory.press("Enter");
    await renameCategory.waitFor({state:"detached"});
    assert.equal(await sourcePage.locator(".source-category-name").filter({hasText:"Global Macro"}).count(),1);
    await sourcePage.locator('[data-directory="table"]').click();
    const directoryTable=sourcePage.locator(".directory-table");
    await directoryTable.getByRole("button",{name:"Endpoints",exact:true}).waitFor();
    const analystRow=directoryTable.getByRole("row").filter({hasText:"Fixture analyst"});
    assert.match(await analystRow.getByRole("cell").nth(3).textContent(),/^\d+$/);
    const categoryCell=analystRow.locator(".source-categories");
    assert.equal(await categoryCell.getByRole("button").count(),2);
    await categoryCell.getByRole("button",{name:"Global Macro",exact:true}).click();
    assert.equal(await sourcePage.getByLabel("Category",{exact:true}).inputValue(),"tag:global macro");
    await sourcePage.locator(".source-category-name").filter({hasText:"Global Macro"}).waitFor();
    const selectedSource=sourceCard("Fixture analyst");
    await selectedSource.getByRole("button",{name:"Crypto",exact:true}).click();
    assert.equal(await sourcePage.getByLabel("Category",{exact:true}).inputValue(),"tag:crypto");
    assert.equal(await sourcePage.locator(".source-directory-group").count(),1);
    assert.equal(await sourcePage.locator(".source-category-name").textContent(),"Crypto");
    assert.equal(await sourcePage.locator(".source-category-name").evaluate(el=>document.activeElement===el),true);
    await selectedSource.getByRole("button",{name:"Global Macro",exact:true}).press("Enter");
    assert.equal(await sourcePage.getByLabel("Category",{exact:true}).inputValue(),"tag:global macro");
    await selectedSource.getByRole("button",{name:"Merge",exact:true}).click();
    const rssSource=cli("sources","list").items.find(s=>s.name==="example.org");
    await sourceEdit.getByLabel("Source to merge",{exact:true}).selectOption(rssSource.id);
    await sourceEdit.getByRole("button",{name:"Merge sources",exact:true}).click();
    await sourceEdit.waitFor({state:"detached"});
    await selectedSource.getByText("https://example.org/feed",{exact:true}).waitFor();
    await sourcePage.getByLabel("Find a source",{exact:true}).fill("Alt Fixture");
    assert.equal(await selectedSource.count(),1);
    assert.equal(await sourcePage.locator("#source-directory-count").innerText(),"1 source · 2 configured endpoints");
    const sourceId=cli("sources","list").items.find(s=>s.name==="Fixture analyst").id;
    const librarySearch=page.waitForResponse(r=>r.url().includes("/library/search")&&r.request().postDataJSON()?.monitored_source===sourceId);
    await selectedSource.getByRole("button",{name:"Library",exact:true}).click();
    assert.equal((await librarySearch).status(),200);
    await page.getByText("Source: Fixture analyst · All 2 endpoints",{exact:true}).waitFor();
    assert.ok(page.url().includes("monitored-source="+sourceId));
    await page.getByRole("button",{name:"Clear source",exact:true}).click();
    await page.locator("#library-source-scope").waitFor({state:"hidden"});
    await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
    await page.locator('[data-directory="details"]').click();
    const stagedSearch=page.waitForResponse(r=>r.url().includes("/staging?")&&new URL(r.url()).searchParams.get("monitored_source")===sourceId);
    await selectedSource.getByRole("button",{name:"Staging",exact:true}).click();
    assert.equal((await stagedSearch).status(),200);
    await page.locator("#stage-source-label").filter({hasText:"Source: Fixture analyst"}).waitFor();
    const auditSearch=page.waitForResponse(r=>r.url().includes("/staging/classifier-audit?")&&new URL(r.url()).searchParams.get("monitored_source")===sourceId);
    await page.getByRole("button",{name:"Classifier audit",exact:true}).click();
    assert.equal((await auditSearch).status(),200);
    await page.getByRole("button",{name:"Clear source",exact:true}).click();
    await page.locator("#stage-source-scope").waitFor({state:"hidden"});
    await page.getByRole("button",{name:"Inbox",exact:true}).click();
    await page.locator('#dashboard-nav [data-panel="sources-page"]').click();
    await page.locator('[data-directory="details"]').click();
    await selectedSource.waitFor();
    await page.setViewportSize({width:390,height:844});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
    await page.setViewportSize({width:1280,height:900});
    const withoutDirectory=definition=>({...definition,settings:{...definition.settings,
      accounts:definition.settings.accounts.map(({source_identity,monitoring_reason,research_priority,...account})=>account)}});
    const sourceEditedTwitter=cli("connectors","list").items.find(x=>x.id===twitter.id).definition;
    assert.equal(sourceEditedTwitter.settings.accounts[0].research_priority,"high");
    assert.deepEqual(withoutDirectory(sourceEditedTwitter),withoutDirectory(twitter.definition));
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    const twitterRow=page.locator('#connector-list > [data-connector-kind="twitter"]');
    const twitterTab=connectorTabs.getByRole("tab",{name:"X / Twitter",exact:true});
    const rssTab=connectorTabs.getByRole("tab",{name:"RSS",exact:true});
    const twitterCard=page.locator('#connector-list > [data-connector-kind="twitter"]');
    const rssCard=page.locator('#connector-list > [data-connector-kind="rss"]');
    await twitterTab.waitFor();
    assert.equal(await twitterTab.locator("svg.source-platform-icon").count(),1);
    await rssTab.click();
    assert.equal(await rssCard.isVisible(),true);
    assert.equal(await twitterCard.isHidden(),true);
    assert.equal(await twitterCard.count(),1,"Tabs retain the existing hidden card, rather than destroying it");
    // Both endpoints share this canonical alias. Selecting an explicit
    // completion jumps to that provider instead of silently choosing one.
    await sourceFinder.fill("Alt Fixture");
    await finderMatches.getByRole("option").filter({hasText:"X / Twitter"}).waitFor();
    assert.equal(await finderMatches.getByRole("option").count(),2);
    await finderMatches.getByRole("option").filter({hasText:"X / Twitter"}).click();
    await dismissInspector();
    assert.equal(await twitterTab.getAttribute("aria-selected"),"true");
    assert.equal(await twitterCard.isVisible(),true);
    assert.equal(await rssCard.isHidden(),true);
    assert.equal(await sourceFinder.inputValue(),"");
    await page.setViewportSize({width:390,height:844});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
    assert.ok(await finderClearOfTabs(),"Wrapped provider tabs stay clear of the finder");
    await page.setViewportSize({width:1280,height:900});
    await overviewTab.click();
    assert.equal(await rssCard.isHidden(),true);
    assert.equal(await twitterCard.isHidden(),true);
    await page.locator("#connector-collection-status").waitFor();
    await providerHealth.getByRole("button",{name:"RSS",exact:true}).waitFor();
    await providerHealth.getByRole("button",{name:"RSS",exact:true}).click();
    assert.equal(await rssTab.getAttribute("aria-selected"),"true");
    await overviewTab.click();
    await providerHealth.getByRole("button",{name:"X / Twitter",exact:true}).waitFor();
    await providerHealth.getByRole("button",{name:"X / Twitter",exact:true}).click();
    assert.equal(await twitterTab.getAttribute("aria-selected"),"true");
    await overviewTab.click();
    await collectionActivity.getByRole("button",{name:"24h",exact:true}).click();
    await connectorChart.waitFor();
    await page.locator("#connector-classifier").waitFor();
    const schedulerStatus=page.locator("#connector-scheduler-status");
    await schedulerStatus.getByText("Scheduler",{exact:true}).waitFor();
    const quotaTable=schedulerStatus.locator(".scheduler-quota-table");
    const xQuota=quotaTable.getByRole("row").filter({has:page.getByRole("button",{name:"FxTwitter",exact:true})});
    assert.equal(await xQuota.locator("svg.source-platform-icon").count(),1);
    await xQuota.getByText("720 requests per hour (10%)",{exact:true}).waitFor();
    await xQuota.getByText(/7\D?200 combined requests per hour/).waitFor();
    await quotaTable.getByRole("columnheader",{name:"Live requests this hour",exact:true}).waitFor();
    assert.equal(await xQuota.getByText("Live requests this hour",{exact:true}).count(),0);
    await xQuota.getByRole("button",{name:"Edit archive quota",exact:true}).click();
    const xQuotaDialog=page.getByRole("dialog",{name:"FxTwitter archive quota"});
    await xQuotaDialog.getByText(/Live and archive requests share this hourly limit/).waitFor();
    await xQuotaDialog.getByRole("button",{name:"Cancel",exact:true}).click();
    await xQuota.getByRole("button",{name:"FxTwitter",exact:true}).click();
    assert.equal(await twitterTab.getAttribute("aria-selected"),"true");
    const overviewPath="**/collections/reference/overview?days=all";
    await page.route(overviewPath,async route=>{
      const response=await route.fetch(),data=await response.json();
      for(const pulse of Object.values(data.periods))pulse.connectors=pulse.connectors.map(item=>item.kind==="twitter"?{
        ...item,enabled:true,active:2,failed_sources:2,failure_count:3,
        poll_health:{state:"degraded",active:2,on_schedule:0,persistent_overdue:2,retrying:2}}:item);
      await route.fulfill({response,json:data});
    });
    try{
      await page.getByRole("button",{name:"Overview",exact:true}).click();
      await page.evaluate(()=>overview());
      const attention=page.locator('#overview .overview-alert[data-provider="twitter"]');
      const provider=attention.getByRole("button",{name:"X / Twitter",exact:true});
      await provider.waitFor();
      assert.equal(await provider.locator(".source-platform-icon").count(),1);
      await provider.click();
      assert.equal(await twitterTab.getAttribute("aria-selected"),"true");
      await overviewTab.click();
    }finally{await page.unroute(overviewPath);}
    // Finder remains available from the collection-only overview.
    await sourceFinder.fill("Alt Fixture");
    await finderMatches.getByRole("option").filter({hasText:"X / Twitter"}).click();
    await dismissInspector();
    assert.equal(await page.locator("#connector-overview").isHidden(),true);
    assert.equal(await rssCard.isHidden(),true);
    await assertConnectorPanels(twitterCard);
    await assertConnectorFilters(twitterCard,"authors");
    assert.ok(!(await page.locator("#connector-list").innerText()).includes("reference-twitter"));
    const networkStatus=twitterRow.locator(':scope > [aria-label="Network and polling status"]');
    const networkFact=label=>networkStatus.locator(":scope > .connector-facts > div")
      .filter({has:page.getByText(label,{exact:true})}).locator("dd");
    for(const label of ["Last successful page","Last attempt"]){
      assert.equal(await networkFact(label).textContent(),"Never");
    }
    assert.equal(await networkStatus.locator(".connector-last-error").count(),0);
    assert.equal(await networkStatus.locator(".connector-activity-column").last().getAttribute("aria-pressed"),"true");
    const priorityCard=twitterRow.locator(".watched-author").first();
    await priorityCard.getByLabel("Archive options").selectOption("full");
    const xArchiveDialog=page.getByRole("dialog",{name:"Archive history"});
    await xArchiveDialog.getByText("Archive only. Save locally without classification or delivery.",{exact:true}).waitFor();
    await xArchiveDialog.getByRole("button",{name:"Start archive",exact:true}).click();
    await priorityCard.getByRole("heading",{name:"Historical archival",exact:true}).waitFor();
    const authorActions=priorityCard.locator(".panel-stat-section").filter({hasText:"Historical archival"});
    await authorActions.getByRole("button",{name:"Pause archive",exact:true}).click();
    await authorActions.getByRole("button",{name:"Resume archive",exact:true}).waitFor();
    assert.equal(await authorActions.getByRole("button",{name:"Cancel archive",exact:true}).count(),0);
    await authorActions.getByRole("button",{name:"Resume archive",exact:true}).click();
    await authorActions.getByRole("button",{name:"Cancel archive",exact:true}).click();
    await authorActions.locator("option[value=full]").waitFor({state:"attached"});
    const latestArchive=()=>cli("connectors","list").items.find(x=>x.definition.kind==="twitter").authors[0].archive;
    const cancelled=latestArchive();
    assert.equal(cancelled.status,"cancelled");
    await authorActions.getByRole("button",{name:"Restore checkpoint",exact:true}).click();
    await authorActions.locator(".archive-receipt").filter({hasText:"Checkpoint restored"}).waitFor();
    assert.equal(latestArchive().status,"paused");
    assert.equal(latestArchive().job_id,cancelled.job_id);
    await authorActions.getByRole("button",{name:"Resume archive",exact:true}).click();
    await authorActions.getByRole("button",{name:"Cancel archive",exact:true}).click();
    await authorActions.getByRole("button",{name:"Restore checkpoint",exact:true}).waitFor();
    const tier=priorityCard.getByRole("combobox",{name:"Polling tier",exact:true});
    await tier.selectOption("high");
    await priorityCard.locator(".state-pill").filter({hasText:/^High tier$/}).waitFor();
    const filters=twitterRow.getByRole("group",{name:"Filter monitored authors"});
    const priorityFilter=filters.getByRole("button",{name:"High tier",exact:true});
    assert.equal(await priorityFilter.locator(".nav-count").textContent(),"1");
    assert.match(await filters.getByRole("button",{name:"Awaiting review",exact:true}).getAttribute("title"),/Staging’s review workflow/);
    await priorityFilter.click();
    assert.equal(await twitterRow.locator(".watched-author").count(),1);
    await filters.getByRole("button",{name:"All authors",exact:true}).click();
    assert.equal(cli("connectors","list").items.find(x=>x.definition.kind==="twitter").definition.settings.accounts[0].poll_tier,"high");
    await tier.selectOption("low");
    await priorityCard.locator(".state-pill").filter({hasText:/^Low tier$/}).waitFor();
    assert.equal(await filters.getByRole("button",{name:"Low tier",exact:true}).locator(".nav-count").textContent(),"1");
    assert.equal(cli("connectors","list").items.find(x=>x.definition.kind==="twitter").definition.settings.accounts[0].poll_tier,"low");
    await tier.selectOption("standard");
    await priorityCard.locator(".state-pill").filter({hasText:/^Standard tier$/}).waitFor();
    const afterPriority=cli("connectors","list").items.find(x=>x.id==="reference-twitter");
    const connectorInline=twitterRow.locator(":scope > .connector-header-card > .connector-inline-editor");
    const authorAddInline=twitterRow.locator(":scope > .connector-members-card > .connector-inline-editor");
    await twitterRow.getByRole("button",{name:"Connector settings",exact:true}).click();
    assert.equal(await connectorInline.getByLabel("Connector name",{exact:true}).count(),0);
    assert.equal(await connectorInline.getByLabel("Kind",{exact:true}).isVisible(),false);
    assert.equal(await connectorInline.getByLabel("Maximum archive pages",{exact:true}).count(),0);
    await connectorInline.getByLabel("Minimum poll interval (minutes)",{exact:true}).fill("10");
    assert.equal(await connectorInline.getByLabel("Author profile URL",{exact:true}).count(),0);
    const refreshed=page.waitForResponse(r=>r.url().endsWith("/connectors/status")&&r.status()===200);
    await refreshed;
    assert.equal(await connectorInline.getByLabel("Minimum poll interval (minutes)",{exact:true}).inputValue(),"10");
    assert.equal(await editor.locator("form").count(),0);
    await connectorInline.getByRole("button",{name:"Cancel",exact:true}).click();
    await connectorInline.locator("form").waitFor({state:"detached"});
    const unchanged=cli("connectors","list").items.find(x=>x.id==="reference-twitter");
    assert.equal(unchanged.revision,afterPriority.revision);
    assert.deepEqual(unchanged.definition,afterPriority.definition);
    // Update the shared settings and read them back through the common CLI/core.
    await twitterRow.getByRole("button",{name:"Connector settings",exact:true}).click();
    const gap=connectorInline.getByLabel("Minimum gap between polls (seconds)",{exact:true});
    await gap.fill("9");
    assert.equal(await gap.evaluate(input=>input.validity.rangeUnderflow),true);
    await gap.fill("20");
    await connectorInline.getByLabel("Standard page target",{exact:true}).press("ArrowRight");
    await connectorInline.getByLabel("Low page target",{exact:true}).press("ArrowRight");
    await connectorInline.getByLabel("Priority poll interval (minutes)",{exact:true}).fill("7");
    await connectorInline.getByLabel("Priority author limit",{exact:true}).fill("3");
    await connectorInline.getByLabel("Initial backoff (seconds)",{exact:true}).fill("45");
    await connectorInline.getByLabel("Maximum backoff (seconds)",{exact:true}).fill("180");
    await connectorInline.getByRole("button",{name:"Save connector",exact:true}).click();
    await connectorInline.locator("form").waitFor({state:"detached"});
    const pacing=cli("connectors","list").items.find(x=>x.id==="reference-twitter");
    assert.equal(pacing.definition.settings.priority_interval_seconds,420);
    assert.equal(pacing.definition.settings.target_page_percent,50);
    assert.equal(pacing.definition.settings.low_target_page_percent,80);
    assert.equal(pacing.definition.settings.priority_author_limit,3);
    assert.equal(pacing.definition.settings.page_gap_seconds,20);
    assert.equal(pacing.definition.settings.backoff_initial_seconds,45);
    assert.equal(pacing.definition.settings.backoff_max_seconds,180);
    assert.equal(pacing.provider_schedule.page_budget_per_hour,180);
    const firstAuthor=twitterRow.locator('.watched-author').filter({hasText:"@fixture"});
    await firstAuthor.getByRole("button",{name:"Edit",exact:true}).click();
    const authorInline=firstAuthor.locator(".connector-inline-editor");
    assert.equal(await authorInline.locator("fieldset").count(),1);
    assert.equal(await authorInline.getByText("Provider settings",{exact:true}).count(),0);
    assert.equal(await authorInline.getByLabel("Priority poll interval (minutes)",{exact:true}).isVisible(),false);
    assert.equal(await authorInline.locator(".author-provider-fields").evaluate(el=>getComputedStyle(el).borderTopWidth),"0px");
    for(const name of ["Author initial collection","Author backfill days"])
      assert.equal(await authorInline.getByLabel(name,{exact:true}).count(),0,name+" removed");
    assert.equal(await authorInline.getByLabel("Replies",{exact:true}).isDisabled(),false);
    assert.equal(await authorInline.getByLabel("Replies",{exact:true}).isChecked(),true);
    assert.equal(await authorInline.getByLabel("Monitor author",{exact:true}).count(),0);
    assert.equal(await authorInline.getByRole("button",{name:"Correct handle capitalization",exact:true}).count(),0);
    assert.equal(await authorInline.locator(".provider-rows>fieldset").evaluate(el=>getComputedStyle(el).borderWidth),"0px");
    const handle=authorInline.getByLabel("Author profile URL",{exact:true});
    assert.equal(await handle.isEnabled(),true);
    await handle.fill("https://x.com/different");
    assert.equal(await handle.evaluate(el=>el.validity.valid),false);
    await handle.fill("https://x.com/Fixture");
    assert.equal(await handle.evaluate(el=>el.validity.valid),true);
    assert.ok(await authorInline.locator(".classifier-policy-editor").evaluate(el=>{
      const box=el.getBoundingClientRect(),owner=el.closest("fieldset").getBoundingClientRect();
      return box.width>owner.width-40;
    }),"Author rubric occupies the full form width");
    assert.equal(await authorInline.getByLabel("Author processing",{exact:true}).evaluate(el=>getComputedStyle(el.parentElement).alignItems),"stretch");
    assert.equal(await authorInline.locator(".classifier-criteria").count(),0);
    await authorInline.getByLabel("Archive policy",{exact:true}).selectOption("all_relevant");
    assert.equal(await authorInline.getByLabel("Reply criteria",{exact:true}).inputValue(),"selective");
    await authorInline.getByText("Classification examples",{exact:true}).waitFor();
    assert.equal(await authorInline.getByLabel("Inherit negative examples",{exact:true}).count(),0);
    assert.equal(await authorInline.getByLabel("Inherit research interests",{exact:true}).count(),0);
    assert.equal(await authorInline.getByLabel("Research interests",{exact:true}).count(),0);
    assert.equal(await authorInline.getByLabel("Monitoring reason (used by classifier)",{exact:true}).inputValue(),"Fixture hardware specialist\n\nPrior distinct research context");
    const negativeExamples=authorInline.locator(".classifier-example-group").filter({hasText:"Negative examples"});
    assert.equal(await authorInline.getByRole("button",{name:"Choose from posts",exact:true}).count(),3);
    const examplesPattern=/\/staging\/examples\?/;
    await page.route(examplesPattern,route=>{
      const state=new URL(route.request().url()).searchParams.get("state");
      return route.fulfill({json:{items:state==="rejected"?[{candidate_id:"fixture",
        state:"rejected",classification:"irrelevant",format:"text",excerpt:"Synthetic off-topic post",truncated:false}]:
        state==="saved"?[{source_id:"fixture-saved",state:"saved",format:"markdown",
          excerpt:"**Bold** FC\\-BGA 1\\.0",preview_nodes:[["p",[["strong",["Bold"]]," FC-BGA 1.0"]]],truncated:false}]:[]}});
    });
    try{
      await negativeExamples.getByRole("button",{name:"Choose from posts",exact:true}).click();
      const initialPicker=page.getByRole("dialog",{name:"Choose classification example"});
      assert.equal(await initialPicker.getByRole("button",{name:"Rejected",exact:true}).getAttribute("aria-pressed"),"true");
      assert.equal(await initialPicker.evaluate(el=>{
        const style=getComputedStyle(el),reference=getComputedStyle(document.getElementById("library-action-dialog"));
        return style.borderWidth==="1px"&&style.borderColor===reference.borderColor&&style.borderRadius===reference.borderRadius;
      }),true,"Picker reuses existing dialog styling");
      await initialPicker.getByRole("button",{name:"Use as example",exact:true}).click();
      assert.equal(await authorInline.getByLabel("Negative examples excerpt",{exact:true}).inputValue(),"Synthetic off-topic post");
      await negativeExamples.getByRole("button",{name:"Choose from posts",exact:true}).click();
      const picker=page.getByRole("dialog",{name:"Choose classification example"});
      await picker.getByRole("button",{name:"Saved",exact:true}).click();
      await picker.getByRole("searchbox",{name:"Search saved posts"}).waitFor();
      await picker.locator(".rendered-markdown strong").filter({hasText:"Bold"}).waitFor();
      assert.equal(await picker.locator(".rendered-markdown").innerText(),"Bold FC-BGA 1.0");
      await page.keyboard.press("Escape");
      await picker.waitFor({state:"detached"});
      await negativeExamples.getByRole("button",{name:"Choose from posts",exact:true}).click();
      await picker.waitFor({state:"visible"});
      await page.mouse.click(1,1);
      await picker.waitFor({state:"detached"});
    }finally{await page.unroute(examplesPattern);}
    await authorInline.getByLabel("Archive policy",{exact:true}).selectOption("all");
    assert.equal(await authorInline.locator(".classifier-criteria").count(),0);
    await authorInline.getByLabel("Archive policy",{exact:true}).selectOption("all_relevant");
    await authorInline.getByLabel("Download media",{exact:true}).selectOption("all");
    assert.equal(await authorInline.getByLabel("Max image size",{exact:true}).locator("..").locator("output").textContent(),"2M");
    await authorInline.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("AI hardware and accelerators\n\nPrior distinct research context");
    await authorInline.getByLabel("Reply criteria",{exact:true}).selectOption("normal");
    await authorInline.getByRole("button",{name:"Save changes",exact:true}).click();
    await twitterRow.locator(".monitoring-reason").filter({hasText:"AI hardware and accelerators"}).waitFor();
    const consolidated=cli("connectors","list").items.find(x=>x.id==="reference-twitter").definition.settings.accounts[0];
    assert.equal(consolidated.monitoring_reason,"AI hardware and accelerators\n\nPrior distinct research context");
    assert.equal(consolidated.include_replies,true);
    assert.equal(consolidated.reply_criteria,"normal");
    assert.equal(consolidated.policy.classifier.research_interests??null,null);
    const addTop=twitterRow.locator('button[data-author-add="top"]');
    const addBottom=twitterRow.locator('button[data-author-add="bottom"]');
    assert.equal(await addTop.count(),1);
    assert.equal(await addBottom.count(),1);
    await addTop.click();
    // Both toggles refer to one author draft and can close it; neither
    // opens another draft while this one is active.
    assert.equal(await addTop.getAttribute("aria-expanded"),"true");
    assert.equal(await addBottom.getAttribute("aria-expanded"),"true");
    assert.equal(await addBottom.isDisabled(),false);
    await addBottom.click();
    await authorAddInline.waitFor({state:"detached"});
    await addBottom.click();
    assert.equal(await addTop.getAttribute("aria-expanded"),"true");
    assert.equal(await addBottom.getAttribute("aria-expanded"),"true");
    assert.equal(await authorAddInline.count(),1);
    assert.equal(await authorAddInline.evaluate(el=>el.previousElementSibling.dataset.authorAdd),"bottom");
    const newAuthor=authorAddInline.locator(".provider-rows>fieldset");
    assert.equal(await authorAddInline.locator("fieldset").count(),1);
    assert.equal(await authorAddInline.getByText("Provider settings",{exact:true}).count(),0);
    assert.equal(await authorAddInline.locator(".author-provider-fields").evaluate(el=>getComputedStyle(el).borderTopWidth),"0px");
    await newAuthor.getByLabel("Author profile URL",{exact:true}).fill("https://x.com/second");
    await newAuthor.getByLabel("Start historical archival").check();
    await newAuthor.getByLabel("Archive scope").selectOption("date");
    await newAuthor.getByLabel("Archive back to").fill("2020-01-01");
    await newAuthor.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("AI model testing");
    assert.equal(await newAuthor.getByLabel("Monitor author",{exact:true}).count(),0);
    await authorAddInline.getByRole("button",{name:"Add author",exact:true}).click();
    await authorAddInline.locator("form").waitFor({state:"detached"});
    await twitterRow.waitFor();
    assert.equal(await addTop.isEnabled(),true);
    assert.equal(await addBottom.isEnabled(),true);
    assert.equal(cli("connectors","list").items.find(x=>x.id==="reference-twitter").definition.settings.accounts[1].enabled,true);
    await assertRapidPollTiers(page,twitterRow);
    await assertPollTierFailureFeedback(page,twitterRow);
    // The classifier uses the same model picker and preserves exact
    // persisted budget values across unrelated edits.
    await overviewTab.click();
    const classifierPanel=page.locator("#connector-classifier");
    await classifierPanel.getByRole("button",{name:"Classifier settings",exact:true}).and(page.locator(":enabled")).waitFor();
    await classifierPanel.getByRole("button",{name:"Classifier settings",exact:true}).click();
    const classifierForm=classifierPanel.locator("form");
    assert.equal(await classifierForm.getByLabel("Allow hosted text inference for this collection",{exact:true}).count(),0);
    for(const name of ["Model","Inference limits","Daily budget","Confidence thresholds"])
      assert.equal(await classifierForm.getByRole("heading",{name,exact:true}).count(),1);
    const modelPath="**/api/v2/models/codex";
    await page.route(modelPath,route=>route.fulfill({status:200,contentType:"application/json",
      body:JSON.stringify({source:"cache",models:[{id:"fixture-admission",value:"codex:fixture-admission",
        display_name:"Fixture Admission",reasoning_efforts:["low","high"],default_reasoning_effort:"low"}]})}));
    try{
      await classifierForm.locator("#classifier-model-refresh:enabled").waitFor();
      await classifierForm.locator("#classifier-model-refresh").click();
      await classifierForm.locator("#classifier-model-catalog-status").filter({hasText:"1 model IDs"}).waitFor();
      await classifierForm.locator("#classifier-model").fill("codex:fixture-admission");
      await classifierForm.locator("#classifier-model-options").getByRole("option").first().click();
      await classifierForm.locator("#classifier-reasoning").selectOption("low");
      const batch=classifierForm.getByLabel("Items per batch",{exact:true});
      assert.equal(await batch.getAttribute("type"),"range");
      assert.equal(await batch.getAttribute("aria-valuetext"),"8");
      await batch.focus();await batch.press("ArrowRight");
      assert.equal(await batch.getAttribute("aria-valuetext"),"16");
      assert.equal(await classifierForm.getByLabel("Relevant",{exact:true}).getAttribute("aria-valuetext"),"80%");
      const policy=classifierForm.locator(".classifier-policy-fields");
      assert.equal(await policy.getByLabel("Processing",{exact:true}).inputValue(),"review");
      assert.equal(await policy.getByLabel("Allow delivery",{exact:true}).evaluate(el=>getComputedStyle(el.parentElement).alignItems),"stretch");
      assert.equal(await classifierForm.getByLabel("Research interests",{exact:true}).isVisible(),false);
      await classifierForm.getByLabel("Archive policy",{exact:true}).selectOption("relevant_and_durable");
      await classifierForm.getByLabel("Processing",{exact:true}).selectOption("automatic");
      await classifierForm.getByLabel("Allow delivery",{exact:true}).selectOption("false");
      await classifierForm.getByLabel("Research interests",{exact:true}).fill("Synthetic test research");
      // New authors preview the unsaved parent, while their inherited
      // values stay null. Closing either draft must not persist the other.
      await twitterTab.click();
      assert.equal(await classifierForm.isHidden(),true);
      assert.equal(await classifierForm.count(),1);
      await addBottom.click();
      const pendingAuthor=authorAddInline;
      assert.equal(await pendingAuthor.getByLabel("Author processing",{exact:true}).inputValue(),"");
      assert.equal(await pendingAuthor.getByLabel("Author processing",{exact:true}).locator("option").first().textContent(),
        "Inherit · Automatic — apply policies (unsaved collection default)");
      await pendingAuthor.getByRole("button",{name:"Cancel",exact:true}).click();
      // Collection and author configuration are independent drafts.
      await firstAuthor.getByRole("button",{name:"Edit",exact:true}).click();
      const alongside=firstAuthor.locator(".connector-inline-editor");
      assert.equal(await alongside.getByLabel("Research interests",{exact:true}).count(),0);
      await alongside.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("Author-specific monitoring context");
      assert.equal(await alongside.getByLabel("Relevance boundaries",{exact:true}).inputValue(),"");
      await alongside.getByLabel("Relevance boundaries",{exact:true}).fill("Exclude off-topic jokes");
      await alongside.getByLabel("Allow delivery",{exact:true}).selectOption("true");
      assert.equal(await alongside.getByLabel("Inherit research interests",{exact:true}).count(),0);
      await alongside.getByRole("button",{name:"Save changes",exact:true}).click();
      await alongside.waitFor({state:"detached"});
      await overviewTab.click();
      assert.equal(await classifierForm.getByLabel("Research interests",{exact:true}).inputValue(),"Synthetic test research");
      await twitterTab.click();
      await firstAuthor.getByRole("button",{name:"Edit",exact:true}).click();
      await alongside.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("Unsaved author draft");
      const inheritingAuthor=twitterRow.locator(".watched-author").filter({hasText:"@second"});
      await inheritingAuthor.getByRole("button",{name:"Edit",exact:true}).click();
      const inherited= inheritingAuthor.locator(".connector-inline-editor");
      assert.equal(await inherited.getByLabel("Archive policy",{exact:true}).inputValue(),"");
      assert.equal(await inherited.getByLabel("Archive policy",{exact:true}).locator("option").first().textContent(),"Inherit · Archive relevant material worth keeping long-term (unsaved collection default)");
      await overviewTab.click();
      assert.equal(await alongside.isHidden(),true);
      assert.equal(await alongside.count(),1,"Switching to Overview retains the provider draft");
      await classifierForm.getByLabel("Processing",{exact:true}).selectOption("review");
      assert.equal(await inherited.getByLabel("Author processing",{exact:true}).locator("option").first().textContent(),
        "Inherit · Manual approval (collection default)");
      await classifierForm.getByLabel("Processing",{exact:true}).selectOption("automatic");
      assert.equal(await inherited.getByLabel("Author processing",{exact:true}).locator("option").first().textContent(),
        "Inherit · Automatic — apply policies (unsaved collection default)");
      // All test connectors remain paused; no hosted request is made.
      await classifierForm.getByLabel("Enable admission classifier",{exact:true}).check();
      await classifierForm.getByRole("button",{name:"Save classifier settings",exact:true}).click();
      await classifierForm.waitFor({state:"detached"});
      await twitterTab.click();
      assert.equal(await alongside.getByLabel("Monitoring reason (used by classifier)",{exact:true}).inputValue(),"Unsaved author draft");
      assert.equal(await inherited.getByLabel("Archive policy",{exact:true}).inputValue(),"");
      assert.equal(await inherited.getByLabel("Archive policy",{exact:true}).locator("option").first().textContent(),"Inherit · Archive relevant material worth keeping long-term (collection default)");
      await inheritingAuthor.locator(".connector-author-policy").filter({hasText:/Automatic · Archive relevant material worth keeping long-term$/}).waitFor();
      await inheritingAuthor.locator('.status-title > .source-routing-badge[data-routing="archive-only"]').filter({hasText:"Archive only"}).waitFor();
      await firstAuthor.locator('.status-title > .source-routing-badge[data-routing="archive-forward"]').filter({hasText:"Archive & forward"}).waitFor();
      await firstAuthor.locator(".connector-author-policy").filter({hasText:/Automatic · Archive all relevant documents$/}).waitFor();
      await inherited.getByRole("button",{name:"Cancel",exact:true}).click();
      await inherited.waitFor({state:"detached"});
      await alongside.getByRole("button",{name:"Cancel",exact:true}).click();
      await alongside.waitFor({state:"detached"});
      const accountConfig=cli("connectors","list").items.find(x=>x.id==="reference-twitter")
        .definition.settings.accounts[0];
      assert.equal(accountConfig.monitoring_reason,"Author-specific monitoring context");
      assert.equal(accountConfig.policy.classifier.research_interests??null,null);
      assert.equal(accountConfig.policy.classifier.relevance_boundaries,"Exclude off-topic jokes");
      const config=cli("connectors","classifier");
      assert.equal(config.config.model,"codex:fixture-admission@low");
      assert.equal(config.config.enabled,true);
      assert.equal(config.config.allow_hosted,true);
      assert.equal(config.config.batch_size,16);
      assert.equal(config.config.daily_requests,100);
      assert.equal(config.config.daily_tokens,1000000);
      await overviewTab.click();
      await classifierPanel.getByRole("button",{name:"Classifier settings",exact:true}).click();
      await classifierForm.getByLabel("Enable admission classifier",{exact:true}).uncheck();
      await classifierForm.getByRole("button",{name:"Save classifier settings",exact:true}).click();
      await classifierForm.waitFor({state:"detached"});
      await twitterTab.click();
    }finally{await page.unroute(modelPath);}
    const secondAuthor=twitterRow.locator(".watched-author").filter({hasText:"@second"});
    await twitterRow.getByRole("button",{name:"Connector settings",exact:true}).click();
    await connectorInline.getByRole("button",{name:"Customize connector policy",exact:true}).click();
    await connectorInline.getByLabel("Default processing",{exact:true}).selectOption("review");
    await connectorInline.getByLabel("Archive policy",{exact:true}).selectOption("all");
    await connectorInline.getByLabel("Allow delivery",{exact:true}).selectOption("true");
    await connectorInline.getByLabel("Default download media",{exact:true}).selectOption("videos");
    await connectorInline.getByRole("button",{name:"Save connector",exact:true}).click();
    await connectorInline.locator("form").waitFor({state:"detached"});
    await secondAuthor.locator(".connector-author-policy").filter({hasText:/Review · Archive everything$/}).waitFor();
    await secondAuthor.locator('.status-title > .source-routing-badge[data-routing="archive-forward"]').waitFor();
    await firstAuthor.locator(".connector-author-policy").filter({hasText:/Automatic · Archive all relevant documents$/}).waitFor();
    await secondAuthor.getByRole("button",{name:"Pause author",exact:true}).click();
    const pausedAuthors=twitterRow.locator(".paused-authors");
    await pausedAuthors.locator("h4").filter({hasText:"Paused authors (1)"}).waitFor();
    await secondAuthor.getByRole("button",{name:"Resume author",exact:true}).waitFor();
    await secondAuthor.getByRole("button",{name:"Edit",exact:true}).click();
    const pausedEditor=secondAuthor.locator(".connector-inline-editor");
    assert.equal(await pausedEditor.getByLabel("Download media",{exact:true}).inputValue(),"");
    assert.equal(await pausedEditor.getByLabel("Download media",{exact:true}).locator("option").first().textContent(),"Inherit · Videos");
    assert.equal(await pausedEditor.getByLabel("Archive policy",{exact:true}).inputValue(),"");
    assert.equal(await pausedEditor.getByLabel("Author processing",{exact:true}).locator("option").first().textContent(),
      "Inherit · Manual approval (connector default)");
    await firstAuthor.getByRole("button",{name:"Edit",exact:true}).click();
    const simultaneous=firstAuthor.locator(".connector-inline-editor");
    await simultaneous.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("AI hardware and accelerator research");
    await pausedEditor.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("AI model testing and evaluations");
    await simultaneous.getByRole("button",{name:"Save changes",exact:true}).click();
    await simultaneous.waitFor({state:"detached"});
    assert.equal(await pausedEditor.getByLabel("Monitoring reason (used by classifier)",{exact:true}).inputValue(),"AI model testing and evaluations");
    assert.equal(await pausedEditor.getByLabel("Monitor author",{exact:true}).count(),0);
    await pausedEditor.getByLabel("Monitoring reason (used by classifier)",{exact:true}).fill("AI model testing and evaluations");
    await pausedEditor.getByRole("button",{name:"Save changes",exact:true}).click();
    await secondAuthor.locator(".monitoring-reason").filter({hasText:"AI model testing and evaluations"}).waitFor();
    await secondAuthor.getByRole("button",{name:"Resume author",exact:true}).waitFor();
    const corrected=cli("connectors","list").items.find(x=>x.id==="reference-twitter");
    assert.equal(corrected.generation,twitter.generation);
    assert.equal(corrected.definition.settings.accounts[0].author_url,"https://x.com/Fixture");
    assert.equal(corrected.definition.settings.accounts[0].monitoring_reason,"AI hardware and accelerator research");
    assert.equal(corrected.definition.settings.accounts[1].initial_mode,"from_now");
    assert.equal(corrected.definition.settings.accounts[1].enabled,false);
    await twitterRow.locator(".monitoring-reason").filter({hasText:"AI model testing"}).waitFor();
    await page.getByRole("button",{name:"New connector",exact:true}).click();
    assert.equal(await editor.getByLabel("Kind",{exact:true}).locator('option[value="twitter"]').count(),0);
    assert.equal(await editor.getByLabel("Kind",{exact:true}).locator('option[value="rss"]').count(),0);
    await editor.getByRole("button",{name:"Cancel",exact:true}).click();
    // Deliberately slow the first poll response, exposing live read-only
    // progress and automatic continuation without a real provider request.
    const pollPath="**/collections/reference/connectors/reference-twitter/actions";
    const progressPath="**/collections/reference/connectors/status";
    let finishFirstPoll,pollCalls=0,pollPhase=0;
    const holdFirstPoll=new Promise(resolve=>{finishFirstPoll=resolve;});
    const pollResult=(phase)=>({...corrected,
      last_attempt:new Date().toISOString(),coverage:phase===3?"provider_window":phase===2?"continuation":null,
      counts:phase===3?{replayed:0}:phase===2?{saved:3,replayed:0}:{},
      window_summary:phase>=2?{begin:"2026-01-01T00:00:00Z",end:"2026-01-02T00:00:00Z",
        initial_backfill:true,pages:phase-1,counts:{saved:3,replayed:0}}:null,
      intake_totals:phase>=2?{saved:3}:{},
      intake_progress:{discovered:phase>=2?3:0,settled:phase>=2?3:0,pending:0},
      authors:corrected.authors.map((author,index)=>index?author:{...author,
        coverage:phase===3?"provider_window":"continuation",
        counts:phase>=2?{saved:3,replayed:0}:{},
        intake_totals:phase>=2?{saved:3}:{},
        intake_progress:{discovered:phase>=2?3:0,settled:phase>=2?3:0,pending:0},
        window_summary:phase>=2?{begin:"2026-01-01T00:00:00Z",end:"2026-01-02T00:00:00Z",
          initial_backfill:true,pages:phase-1,counts:{saved:3,replayed:0}}:null}),
      progress:phase===1?{
        phase:"admitting",completed:1,total:3,counts:{saved:1},page:1,account:"https://x.com/Fixture",
        account_number:1,accounts:1
      }:{phase:"idle",completed:0,total:null,counts:{}}});
    await page.route(progressPath,async route=>{
      const response=await route.fetch();
      const data=await response.json();
      if(pollPhase)data.items=data.items.map(item=>item.id==="reference-twitter"?pollResult(pollPhase):item);
      await route.fulfill({status:response.status(),contentType:"application/json",body:JSON.stringify(data)});
    });
    await page.route(pollPath,async route=>{
      const input=route.request().postDataJSON();
      assert.equal(input.action,"poll");
      assert.equal(input.generation,corrected.generation);
      assert.equal(input.author_url,"https://x.com/Fixture");
      pollCalls++;
      if(pollCalls===1){pollPhase=1;await holdFirstPoll;pollPhase=2;}
      else pollPhase=3;
      await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(pollResult(pollPhase))});
    });
    try{
      const busyAuthor=twitterRow.locator(".watched-author").filter({hasText:"@Fixture"});
      assert.equal(await busyAuthor.locator("details").count(),0);
      await busyAuthor.getByRole("button",{name:"Poll now",exact:true}).click();
      await busyAuthor.getByLabel("Poll progress").getByText(/1 of .* processed/).waitFor();
      assert.equal(await busyAuthor.getByRole("progressbar").count(),0);
      assert.equal(await busyAuthor.getByRole("button",{name:"Poll now",exact:true}).isDisabled(),true);
      assert.equal(await busyAuthor.getByRole("button",{name:"Edit",exact:true}).isEnabled(),true);
      assert.equal(await twitterRow.locator('button[data-author-add="bottom"]').isEnabled(),true);
      await twitterRow.locator('button[data-author-add="bottom"]').click();
      await authorAddInline.getByLabel("Author profile URL",{exact:true}).fill("https://x.com/duringpoll");
      await authorAddInline.getByRole("button",{name:"Cancel",exact:true}).click();
      finishFirstPoll();
      await busyAuthor.getByRole("button",{name:"Poll now",exact:true}).and(page.locator(":enabled")).waitFor();
      assert.equal(pollCalls,2);
      const summary=busyAuthor.locator(".connector-window-summary");
      await summary.filter({hasText:"Last backfill"}).waitFor();
      assert.equal(await summary.count(),1);
      assert.ok((await summary.locator("h5").textContent()).includes("2 pages · 3 processed"));
      assert.ok((await summary.locator(".window-details").textContent()).includes("3 saved · 0 already processed"));
      assert.ok((await summary.textContent()).includes("Last completed page:"));
      assert.equal(await busyAuthor.locator(".count-strip").count(),1);
      assert.equal(await twitterRow.locator(":scope > .connector-collection-metrics").getByText("Collection reliability",{exact:true}).count(),1);
      assert.equal(await twitterRow.getByText("Collection watch-list totals",{exact:true}).count(),0);
      assert.equal(await busyAuthor.getByText("Recorded author intake",{exact:true}).count(),0);
      // An enabled connector checks one page per Poll now. The committed
      // poll reply must update coverage while the next status read is slow.
      await page.unroute(progressPath);
      await page.unroute(pollPath);
      const currentTime=Date.now(),checkedThrough=new Date(currentTime).toISOString();
      const previousCutoff=new Date(currentTime-7200000).toISOString();
      const coverageSnapshot=(phase)=>{
        const complete=phase===2,continuation=phase===1;
        const stats={coverage:continuation?"continuation":"provider_window",last_success:phase?checkedThrough:previousCutoff,
          live_checked_at:phase?checkedThrough:previousCutoff,live_status:phase?"current":"overdue",
          last_completed_end:complete?checkedThrough:previousCutoff,coverage_lag_seconds:complete?0:7200,
          window_begin:continuation?previousCutoff:null,window_end:continuation?checkedThrough:null};
        const snapshot=pollResult(3);
        return {...snapshot,...stats,enabled:true,status_at:new Date(currentTime+phase*1000).toISOString(),
          authors:snapshot.authors.map((a,index)=>index?a:{...a,...stats,enabled:true,overdue_seconds:phase?0:3600})};
      };
      let coveragePolls=0,releaseCoverageReads;
      const holdCoverageReads=new Promise(resolve=>{releaseCoverageReads=resolve;});
      await page.route(progressPath,async route=>{
        const snapshot=coverageSnapshot(coveragePolls);
        if(coveragePolls)await holdCoverageReads;
        const response=await route.fetch(),data=await response.json();
        data.items=data.items.map(item=>item.id===snapshot.id?snapshot:item);
        await route.fulfill({response,json:data});
      });
      await page.route(pollPath,route=>{
        assert.equal(route.request().postDataJSON().action,"poll");
        return route.fulfill({json:coverageSnapshot(++coveragePolls)});
      });
      try{
        const check=busyAuthor.locator(":scope > .connector-facts dd").first();
        await check.filter({hasText:"1h 0m overdue"}).waitFor();
        const pollNow=busyAuthor.getByRole("button",{name:"Poll now",exact:true});
        await pollNow.click();
        const pollNotice=page.locator("#status");
        await pollNotice.filter({hasText:"Page processed. More pages remain in this window."}).waitFor();
        await busyAuthor.getByText("Continuing",{exact:true}).waitFor();
        assert.equal(await check.locator("time").getAttribute("datetime"),checkedThrough);
        assert.doesNotMatch(await check.innerText(),/overdue/);
        await pollNow.click();
        await pollNotice.filter({hasText:"Polling window finished through"}).waitFor();
        assert.equal(await check.locator("time").getAttribute("datetime"),checkedThrough);
        assert.equal(coveragePolls,2);
      }finally{releaseCoverageReads();}
      // The header must surface a background failure even if a different
      // author just succeeded, and retain the error after recovery.
      const stamp=new Date().toISOString();
      const diagnostic={at:stamp,code:"invalid_or_incomplete_provider_result",
        detail:"timeline provider returned invalid JSON",author_url:"https://x.com/fixture",phase:"discovery"};
      const activity={since:new Date(Date.now()-86400000).toISOString(),
        buckets:Array.from({length:24},(_,i)=>({start:new Date(Date.now()-(24-i)*3600000).toISOString(),
          ok:i===23?8:0,failed:i===22?3:0,poll_errors:i===22?2:0,
          latency_samples:i===22?3:0,latency_total_ms:i===22?1500:0,latency_max_ms:i===22?900:null,
          errors:i===22?[{...diagnostic,scope:"poll",author_key:"fixture",count:2},
            {at:stamp,scope:"request",author_key:"second",code:"http_503",detail:"HTTP 503",count:3}]:[],
          unlisted_errors:0}))};
      const healthFixture={...pollResult(3),status_at:stamp,enabled:true,last_poll_error:diagnostic,poll_activity:activity,
        poll_health:{state:"stalled",on_schedule:1,active:2,persistent_overdue:1,retrying:0,last_success:stamp},
        timeline_reliability:{trend:"normal",requests:100,ok:70,http_404:20,http_500:9,other:1,baseline_requests:500,baseline_ok:340,
          baseline_days:7,efficiency:{first:60,first_failed:10,continuation:40,continuation_failed:20,
            pages:70,new_posts:140,usable:560,windows:50,empty:20}},
        intake_progress:{discovered:6,settled:5,pending:1},intake_totals:{saved:3,staged:1,duplicate:1},
        acceptance:{accepted:4,discovered:6,unattributed:0,saved_only:1,saved_and_forwarded:2,forwarded_only:1,discarded:0,pending_review:0,set_aside:0,evicted:0},
        authors:corrected.authors.map((a,index)=>({...a,enabled:true,last_attempt:stamp,
          due_at:index?new Date(Date.parse(stamp)+1800000).toISOString():new Date(Date.parse(stamp)-5400000).toISOString(),
          coverage_lag_seconds:index?60:600,live_status:index?"current":"overdue",live_checked_at:index?stamp:previousCutoff,
          live_due_at:index?new Date(Date.parse(stamp)+1800000).toISOString():new Date(Date.parse(stamp)-5400000).toISOString(),
          intake_progress:{discovered:index?0:3,settled:index?0:3,pending:0},
          acceptance:index?{accepted:0,discovered:0,unattributed:0,saved_only:0,saved_and_forwarded:0,forwarded_only:0,discarded:0,pending_review:0,set_aside:0,evicted:0}:{accepted:2,discovered:3,unattributed:0,saved_only:0,saved_and_forwarded:1,forwarded_only:1,discarded:0,pending_review:1,set_aside:0,evicted:0},
          last_completed_end:stamp,discovery:index?{}:{latest_published_at:stamp,last_new_at:stamp},
          last_success:index?stamp:null,error_code:index?null:diagnostic.code,
          overdue_seconds:index?0:36420,failure_count:index?0:3}))};
      // Replace the status fixture alone; no manual poll should be needed.
      await page.unroute(progressPath);
      let health={...healthFixture,poll_health:{...healthFixture.poll_health,state:"recovering",persistent_overdue:0},
        authors:healthFixture.authors.map(a=>({...a,failure_count:a.error_code?1:0}))};
      await page.route(progressPath,async route=>{
        const response=await route.fetch(),data=await response.json();
        data.items=data.items.map(item=>item.id==="reference-twitter"?health:item);
        await route.fulfill({response,json:data});
      });
      await providerView(twitterRow,"telemetry");
      await networkStatus.getByText("Recovering",{exact:true}).waitFor();
      const summaryLabels=networkStatus.locator(":scope > .connector-facts dt");
      const recoveryFields=await summaryLabels.allTextContents();
      assert.ok(recoveryFields.includes("Last attempt"));
      assert.ok(recoveryFields.includes("Live poll overdue"));
      assert.match(await networkStatus.locator(".timeline-reliability").innerText(),/70.0% successful · 68.0% previous 7 days/);
      const efficiency=await networkStatus.locator(".timeline-reliability").innerText();
      assert.match(efficiency,/71.4\/day over the previous 7 days/);
      assert.match(efficiency,/2.00 new posts per successful page · 25.0% page utilization · 40.0% empty windows/);
      assert.match(efficiency,/First page 16.7% failed .*Continuation 50.0% failed/);
      assert.match(await networkStatus.innerText(),/20 HTTP 404 · 9 HTTP 500 · 1 other failure/);
      const hasErrorBorder=()=>networkStatus.evaluate(el=>
        getComputedStyle(el).borderTopColor!==getComputedStyle(el.parentElement.querySelector(".connector-header-card")).borderTopColor);
      assert.equal(await networkStatus.getAttribute("data-persistent-error"),"false");
      assert.equal(await hasErrorBorder(),false,"An isolated failure changes the badge, not the card border");
      health=healthFixture;
      await networkStatus.and(page.locator('[data-persistent-error="true"]')).waitFor();
      assert.equal(await hasErrorBorder(),true,"A stalled connector accents the card");
      await providerView(twitterRow,"details");
      const watchSort=twitterRow.getByRole("combobox",{name:"Sort monitored authors",exact:true});
      health={...healthFixture,authors:healthFixture.authors.map((author,index)=>({...author,overdue_seconds:index?72000:36420}))};
      await page.evaluate(()=>refreshConnectors());
      await watchSort.selectOption("overdue-desc");
      assert.equal(await twitterRow.locator(".watched-authors .watched-author").first().getAttribute("data-author"),
        health.authors[1].author_url);
      await watchSort.selectOption("configured");
      health=healthFixture;
      await page.evaluate(()=>refreshConnectors());
      await providerView(twitterRow,"telemetry");
      const metrics=twitterRow.locator(":scope > .connector-collection-metrics");
      await metrics.getByText("Collection reliability",{exact:true}).waitFor();
      await assertConnectorPanels(twitterRow);
      assert.equal(await metrics.locator(".count-strip").count(),1);
      for(const [name,count] of [["Discovered","6"],["Saved directly","3"],["Sent to staging","1"],["Library duplicates","1"],["Awaiting intake","1"]]){
        const metric=metrics.locator(".count-strip>div").filter({has:page.getByText(name,{exact:true})});
        assert.equal(await metric.locator("strong").textContent(),count);
      }
      assert.ok((await metrics.textContent()).includes("4 / 6"));
      assert.equal(await metrics.locator(".connector-accepted-metric strong").textContent(),"4 / 6 (67%)");
      await metrics.locator(".count-strip").evaluate(strip=>{
        const [short,long]=strip.querySelectorAll('[data-metric="discovered"],[data-metric="transient"]');
        const label=long.firstElementChild;
        label.style.width="4em";
        try{
          if(label.offsetHeight<=short.firstElementChild.offsetHeight)throw Error("Expected a wrapped metric label");
          if(Math.abs(short.querySelector("strong").getBoundingClientRect().top-long.querySelector("strong").getBoundingClientRect().top)>1)
            throw Error("Metric values in the same row should align beneath wrapped labels");
        }finally{label.style.removeProperty("width");}
      });
      assert.ok((await metrics.locator(".connector-accepted-metric").textContent()).includes("1 saved only · 2 saved & forwarded · 1 forwarded only"));
      assert.ok((await busyAuthor.textContent()).includes("2 / 3"));
      assert.equal(await metrics.getByText("Settled",{exact:true}).count(),0);
      assert.equal(await metrics.getByText("Unsettled",{exact:true}).count(),0);
      assert.equal(await metrics.getByText("67% accepted",{exact:true}).count(),0);
      assert.equal(await metrics.getByText("Review yield",{exact:true}).count(),0);
      assert.equal(await busyAuthor.getByText("Review yield",{exact:true}).count(),0);
      assert.equal(await metrics.locator(".connector-accepted-metric").count(),1);
      assert.equal(await busyAuthor.locator(".connector-accepted-metric").count(),1);
      assert.ok((await busyAuthor.locator(".connector-accepted-metric").textContent()).includes("1 awaiting review"));
      assert.equal(await busyAuthor.getByText("Latest post",{exact:true}).count(),1);
      assert.doesNotMatch(await busyAuthor.textContent(),/10 min behind|1h 30m overdue/);
      assert.match(await busyAuthor.textContent(),/10h 7m overdue/);
      assert.equal(await busyAuthor.getByText("Last new discovery",{exact:true}).count(),0);
      assert.ok((await networkStatus.textContent()).includes("500 ms avg · 900 ms max"));
      assert.ok((await networkStatus.textContent()).includes("1 of 2 authors with unresolved poll errors"));
      assert.ok((await networkStatus.textContent()).includes("Live poll overdue"));
      assert.ok((await networkStatus.textContent()).includes("3 consecutive failures (@Fixture)"));
      assert.equal(await networkStatus.locator(".connector-last-error").count(),0);
      assert.ok(!(await networkStatus.textContent()).includes("Scheduled retry"));
      assert.ok(!(await networkStatus.textContent()).includes("Transport outcomes"));
      assert.ok(!(await metrics.textContent()).includes("excluding replays"));
      const activityChart=networkStatus.locator(".connector-activity");
      await activityChart.getByText("Connector activity · last 24h",{exact:true}).waitFor();
      const chartTotals=activityChart.locator(".connector-activity-totals");
      assert.equal(await chartTotals.getByText("8 requests OK",{exact:true}).count(),1);
      assert.equal(await chartTotals.getByText("3 failed requests",{exact:true}).count(),1);
      assert.equal(await chartTotals.getByText("2 poll errors",{exact:true}).count(),1);
      assert.equal(await activityChart.locator(".connector-activity-column").last().getAttribute("aria-pressed"),"true");
      assert.equal(await activityChart.locator(".connector-activity-column[title]").count(),0);
      assert.equal(await activityChart.locator(".connector-activity-column").count(),24);
      assert.equal(await activityChart.locator('.connector-activity-column[data-ok="8"] > .connector-activity-ok').count(),1);
      assert.equal(await activityChart.locator('.connector-activity-column[data-failed="3"] > .connector-activity-failed').count(),1);
      const hourDetail=activityChart.locator(".connector-activity-detail");
      await hourDetail.getByText("No errors recorded in this slot.",{exact:true}).waitFor();
      const failedColumn=activityChart.locator('.connector-activity-column[data-failed="3"]');
      await failedColumn.click();
      assert.equal(await hourDetail.locator("li").count(),2);
      assert.ok((await hourDetail.textContent()).includes("@fixture — timeline provider returned invalid JSON"));
      assert.ok((await hourDetail.textContent()).includes("2 poll errors"));
      assert.ok((await hourDetail.textContent()).includes("@second — Provider HTTP 503"));
      assert.ok((await hourDetail.textContent()).includes("3 requests"));
      await hourDetail.getByRole("button",{name:/@second — Provider HTTP 503/}).click();
      const pollFailure=page.getByRole("dialog",{name:"Polling error details",exact:true});
      await pollFailure.getByText("@second",{exact:true}).waitFor();
      await pollFailure.getByRole("button",{name:"Close",exact:true}).click();
      assert.equal(await twitterTab.getAttribute("aria-selected"),"true");
      assert.equal(await failedColumn.getAttribute("aria-pressed"),"true");
      // Idle updates must not recreate the historical chart selection.
      assert.ok(await page.evaluate(()=>{
        const item=connectorItems.find(x=>x.definition.kind==="twitter");
        const selector='.connector-activity-column[data-generation="'+item.generation+'"][aria-pressed=true]';
        const chart=document.querySelector(selector);
        const time=Date.parse(item.status_at);
        const next={...item,status_at:new Date(time+1).toISOString(),provider_next_at:new Date(time+1).toISOString()};
        renderConnectors(connectorItems.map(x=>x.id===item.id?next:x));
        return chart===document.querySelector(selector)&&chart?.dataset.failed==="3";
      }));
      await activityChart.locator(".connector-activity-column").last().click();
      await hourDetail.getByText(/Current slot/).waitFor();
      await hourDetail.getByText("No errors recorded in this slot.",{exact:true}).waitFor();
      await providerView(twitterRow,"details");
      await busyAuthor.getByRole("button",{name:"timeline provider returned invalid JSON · 3 consecutive failures",exact:true}).waitFor();
      await providerView(twitterRow,"telemetry");
      assert.equal(await networkStatus.locator(".connector-last-error").count(),0);
      for(const label of ["Last successful page","Last attempt"]){
        assert.equal(await networkFact(label).locator("time").getAttribute("datetime"),stamp);
      }
      health={...health,provider_backoff_until:new Date(Date.now()+120000).toISOString(),
        poll_health:{...health.poll_health,state:"healthy",persistent_overdue:0,active:1},
        authors:health.authors.map(a=>({...a,enabled:a.error_code?false:a.enabled}))};
      await networkStatus.getByText("Healthy",{exact:true}).waitFor();
      assert.deepEqual(await summaryLabels.allTextContents(),recoveryFields);
      assert.equal(await networkFact("Live poll overdue").textContent(),"0 of 1 author");
      assert.ok((await networkStatus.textContent()).includes("Retrying after"));
      assert.equal(await networkStatus.getAttribute("data-persistent-error"),"false",
        "A paused failing author does not accent the connector");
      assert.equal(await hasErrorBorder(),false);
      health={...health,provider_backoff_until:null,provider_pause_until:new Date(Date.now()+600000).toISOString(),
        poll_health:{...health.poll_health,state:"recovering",active:2},
        authors:health.authors.map(a=>({...a,enabled:true,failure_count:a.error_code?1:0}))};
      await networkStatus.getByText("Provider rate limited",{exact:true}).waitFor();
      assert.ok((await networkStatus.textContent()).includes("Provider cooldown until"));
      assert.equal(await hasErrorBorder(),false,"A transient provider cooldown only changes the badge");
      health={...health,provider_pause_until:null,poll_health:{...health.poll_health,state:"healthy",on_schedule:2},
        authors:health.authors.map(a=>({...a,error_code:null,
        failure_count:0,last_success:stamp,overdue_seconds:0}))};
      await networkStatus.getByText("Healthy",{exact:true}).waitFor();
      assert.equal(await networkFact("Live poll overdue").textContent(),"0 of 2 authors");
      assert.equal(await hasErrorBorder(),false,"Successful recovery clears the card accent despite recorded errors");
      assert.equal(await busyAuthor.locator(".connector-author-error").count(),0);
      await failedColumn.click();
      assert.ok((await hourDetail.textContent()).includes("@fixture — timeline provider returned invalid JSON"));
      // Running polls leave policy and author edits enabled; duplicate
      // polling and connector deletion still respect the active lease.
      await page.unroute(pollPath);
      const healthyIdle=health;
      health={...health,enabled:true,lease_until:new Date(Date.now()+600000).toISOString(),
        progress:{phase:"discovering",account:"https://x.com/Fixture"},
        live_polls:[{id:"scheduled-test",origin:"scheduled",source:"https://x.com/fixture",page:1,started_at:stamp,
          steps:[{phase:"timeline",at:stamp,host:"api.fxtwitter.com",number:1,seconds:60}]}]};
      await twitterRow.getByText("Running",{exact:true}).first().waitFor();
      const livePoll=twitterRow.locator(":scope > .connector-poll-status + .connector-live-polls");
      const inlinePoll=livePoll.getByText("Fetching timeline",{exact:true});
      await inlinePoll.waitFor();
      const liveSource=livePoll.getByRole("link",{name:"@Fixture",exact:true});
      await liveSource.click();
      const liveEditor=busyAuthor.locator(":scope > .connector-inline-editor");
      await liveEditor.getByRole("heading",{name:"Edit @Fixture",exact:true}).waitFor();
      await liveEditor.getByRole("button",{name:"Cancel",exact:true}).click();
      await liveEditor.waitFor({state:"detached"});
      await dismissInspector();
      assert.ok((await livePoll.textContent()).includes("GET api.fxtwitter.com"));
      assert.equal(await networkStatus.getByRole("progressbar").count(),0);
      const scheduledNotice=page.locator("#operation-notices .operation-notice > div > strong").filter({hasText:/^X \/ Twitter polling$/});
      assert.equal(await scheduledNotice.isVisible(),false);
      await page.getByRole("button",{name:"Settings",exact:true}).click();
      await settingsTab(page,"General");
      const debugPolls=page.getByRole("checkbox",{name:"Show scheduled connector poll notifications"});
      assert.equal(await debugPolls.isChecked(),false);
      await debugPolls.check();
      await scheduledNotice.waitFor();
      await debugPolls.uncheck();
      await scheduledNotice.waitFor({state:"hidden"});
      await page.getByRole("button",{name:"Connectors",exact:true}).click();
      await providerView(twitterRow,"telemetry");
      await inlinePoll.waitFor();
      await providerView(twitterRow,"details");
      assert.equal(await twitterRow.getByRole("button",{name:"Connector settings",exact:true}).isEnabled(),true);
      assert.equal(await twitterRow.locator('button[data-author-add="top"]').isEnabled(),true);
      assert.equal(await twitterRow.locator('button[data-author-add="bottom"]').isEnabled(),true);
      await page.route(configurePath,route=>{
        const input=route.request().postDataJSON();
        assert.equal(input.revision,health.revision);
        assert.equal(input.definition.settings.accounts.at(-1).author_url,"https://x.com/duringpoll");
        const due=health.status_at||new Date(Date.now()-1000).toISOString();
        health={...health,revision:health.revision+1,definition:input.definition,pending_configuration:null,
          authors:[...health.authors,{author_url:"https://x.com/duringpoll",enabled:true,priority:false,
            due_at:due,live_due_at:due,live_status:"awaiting",last_attempt:null,last_success:null,last_completed_end:null,
            interval_seconds:900,initial_mode:"from_now",counts:{},intake_totals:{},failure_count:0,overdue_seconds:0}]};
        return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(health)});
      });
      try{
        await twitterRow.locator('button[data-author-add="bottom"]').click();
        await authorAddInline.getByLabel("Author profile URL",{exact:true}).fill("https://x.com/duringpoll");
        const [active]=health.live_polls;
        health={...health,live_polls:[{...active,steps:[{...active.steps[0],ended_at:stamp,status:200,duration_ms:218},
          {phase:"page",at:stamp,total:3,replayed:0},{phase:"intake",at:stamp,action:"save",index:2,counts:{saved:1}}]}]};
        await providerView(twitterRow,"telemetry");
        await livePoll.getByText("Saving item 2",{exact:true}).waitFor();
        await livePoll.getByText(/1 of 3 processed/).waitFor();
        await providerView(twitterRow,"details");
        assert.equal(await authorAddInline.getByLabel("Author profile URL",{exact:true}).inputValue(),"https://x.com/duringpoll");
        await authorAddInline.getByRole("button",{name:"Add author",exact:true}).click();
        const added=twitterRow.locator(".watched-author").filter({hasText:"@duringpoll"});
        await added.getByText("Awaiting first poll",{exact:true}).waitFor();
        await added.getByText("Waiting for current poll",{exact:true}).waitFor();
        assert.equal(await added.getByRole("button",{name:"Edit",exact:true}).isEnabled(),true);
        assert.equal(await twitterRow.locator('button[data-author-add="bottom"]').isEnabled(),true);
      }finally{await page.unroute(configurePath);}
      assert.equal(await twitterRow.getByRole("button",{name:"Run once",exact:true}).isDisabled(),true);
      assert.equal(await twitterRow.getByRole("button",{name:"Delete connector",exact:true}).isEnabled(),true);
      assert.equal(await twitterRow.getByRole("button",{name:"Pause",exact:true}).isEnabled(),true);
      let pausedDuringPoll=false;
      await page.route(pollPath,route=>{
        const input=route.request().postDataJSON();
        assert.equal(input.action,"pause");
        assert.equal(input.revision,health.revision);
        pausedDuringPoll=true;
        health={...health,enabled:false,revision:health.revision+1,lease_until:null,progress:{phase:"idle"},live_polls:[]};
        return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(health)});
      });
      await twitterRow.getByRole("button",{name:"Pause",exact:true}).click();
      await twitterRow.getByRole("button",{name:"Connector settings",exact:true}).and(page.locator(":enabled")).waitFor();
      assert.equal(pausedDuringPoll,true);
      await page.unroute(pollPath);
      // A watch-list pass must visit every enabled author, even if a prior
      // author fails. Paused connector continuations rotate behind others.
      const sweepRevision=health.revision;
      health={...healthyIdle,revision:sweepRevision};
      const swept=[];
      health={...health,enabled:false,error_code:null,pending_batch:false,poll_health:{state:"paused",active:0,retrying:0},
        authors:health.authors.map(a=>({...a,enabled:true,pending_batch:false}))};
      // The previous paused snapshot still contains the author added during the poll.
      await waitUntil(()=>page.evaluate(()=>connectorItems.find(item=>item.id==="reference-twitter")?.authors.length===2),
        "watch-list status after resetting the sweep fixture");
      await providerView(twitterRow,"telemetry");
      await networkStatus.locator(".state-pill").filter({hasText:/^Paused$/}).waitFor();
      let blockSweep=false;
      await page.route(pollPath,async route=>{
        const input=route.request().postDataJSON();
        assert.equal(input.action,"poll");
        assert.equal(input.revision,sweepRevision);
        assert.equal(input.generation,corrected.generation);
        swept.push(input.author_url);
        const first=input.author_url==="https://x.com/Fixture";
        const error=blockSweep?(first?"admission_blocked":null):!first?"http_503":null;
        const continuation=first&&swept.length===1&&!blockSweep;
        health={...health,error_code:error,pending_batch:blockSweep,
          coverage:continuation?"continuation":"provider_window",
          authors:health.authors.map(a=>a.author_url===input.author_url?
            {...a,error_code:error,pending_batch:blockSweep&&first}:a)};
        await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(health)});
      });
      await twitterRow.getByRole("button",{name:"Run once",exact:true}).click();
      await page.locator("#status").filter({hasText:"Watch-list poll: 2/2 authors attempted · 1 completed · 1 failed · 0 with more pages"}).waitFor();
      assert.deepEqual(swept,["https://x.com/Fixture","https://x.com/second","https://x.com/Fixture"]);
      // Retained pages do not block the remaining authors.
      swept.length=0;blockSweep=true;
      await twitterRow.getByRole("button",{name:"Run once",exact:true}).click();
      await page.locator("#status").filter({hasText:"2/2 authors attempted · 1 completed · 1 failed"}).waitFor();
      assert.deepEqual(swept,["https://x.com/Fixture","https://x.com/second"]);
      await twitterRow.getByRole("button",{name:"Run once",exact:true}).and(page.locator(":enabled")).waitFor();
    }finally{
      finishFirstPoll();
      await page.unroute(pollPath);
      await page.unroute(progressPath);
    }
    // Reload when switching back to the real connector. Only the mocks had
    // the higher revisions and the pending batch from the simulated poll.
    await page.reload();
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    await twitterTab.click();
    await twitterRow.getByRole("button",{name:"Delete connector",exact:true}).click();
    await twitterTab.waitFor({state:"detached"});
    await page.locator("#undo-actions .undo-action[aria-label='Deleting connector']").waitFor({state:"attached"});
    await page.locator("#routine-status").filter({hasText:"Connector deleted."}).waitFor({timeout:45000});
    assert.equal(cli("connectors","list").items.some(x=>x.id==="reference-twitter"),false);
    await page.getByRole("button",{name:"Operations",exact:true}).click();
    await page.locator("#ops").filter({hasText:"Recovery status"}).waitFor();
    assert.equal(await page.locator("#ops pre").count(),0);
    await page.getByRole("button",{name:"Capture",exact:true}).click();
    await page.locator("#content").fill("  https://x.com/fixture/status/42  ");
    assert.match(await page.locator("#input-detection").textContent(),/URL detected/);
    await page.locator("#content").fill("An article at https://example.org/");
    assert.match(await page.locator("#input-detection").textContent(),/Text detected/);
    await page.locator("#capture-options summary").click();
    assert.equal(await page.locator('#kind option[value="bookmark"]').count(),0);
    await page.locator("#content").fill("https://example.org/");
    await page.locator("#kind").selectOption("text");
    assert.match(await page.locator("#input-detection").textContent(),/Text detected/);
    await page.locator("#kind").selectOption("auto");
    await page.locator("#content").fill("A staged browser input");
    await page.locator("#handling").selectOption("stage");
    assert.equal(await page.locator("#confidence").count(),0);
    const reason="<script>private_marker()</script>\nA second line";
    await page.locator("#capture-note").fill(reason);
    let releaseCapture;
    const holdCapture=new Promise(resolve=>{releaseCapture=resolve;});
    const capturePattern="**/collections/reference/captures";
    await page.route(capturePattern,async route=>{
      if(route.request().method()!=="POST"){await route.continue();return;}
      await holdCapture;await route.continue();
    });
    const submitted=page.waitForResponse(r=>r.url().endsWith("/collections/reference/captures")&&r.request().method()==="POST"&&r.status()===202);
    await page.getByRole("button",{name:"Send to staging",exact:true}).click();
    try{
      await page.locator("#capture-feedback progress").waitFor();
      assert.equal(await page.locator("#capture-submit").isDisabled(),true);
      await page.getByRole("button",{name:"Operations",exact:true}).click();
      assert.equal(await page.locator("#operation-notices").isHidden(),true);
      await page.locator("#activity").click();
      const ongoingCapture=page.locator("#activity-log .activity-line").filter({hasText:"Capture"});
      await ongoingCapture.locator("progress").waitFor();
      assert.equal(await ongoingCapture.locator("progress").getAttribute("value"),null);
      await page.keyboard.press("Escape");
      await page.getByRole("button",{name:"Capture",exact:true}).click();
      await page.locator("#capture-feedback progress").waitFor();
    }finally{releaseCapture();}
    await submitted;
    await page.unroute(capturePattern);
    await page.locator("#capture-feedback").filter({hasText:"Ready for review"}).waitFor();
    await page.locator("#capture-results .capture-receipt").first().waitFor();
    await page.locator("#capture-feedback").getByRole("button",{name:"Open staging",exact:true}).click();
    const staged=page.locator("#results .stage-card").first();
    await staged.locator(".stage-document .rendered-markdown").filter({hasText:"A staged browser input"}).waitFor();
    assert.match(await staged.locator(".stage-card-heading h3").textContent(),/A staged browser input/);
    await assertDocumentCopy(page,staged,/A staged browser input/);
    await page.locator("#staging-nav-count").filter({hasText:/^1$/}).waitFor();
    assert.equal(await staged.locator(".stage-document .rendered-markdown").count(),1);
    assert.equal(await staged.getByRole("button",{name:/Read acquired content/}).count(),0);
    assert.equal(await staged.locator(".stage-toggle").count(),0);
    assert.equal(await staged.locator("footer a").count(),0);
    assert.equal(await staged.locator("footer").getByRole("button",{name:"Classification overrides",exact:true}).count(),0);
    await staged.locator(".stage-details summary").click();
    await staged.locator(".stage-details").getByRole("link",{name:"Download Acquired Markdown",exact:true}).waitFor();
    const annotation=staged.locator(".stage-details .rendered-markdown");
    await annotation.filter({hasText:"private_marker()"}).waitFor();
    assert.equal(await annotation.innerText(),reason);
    await staged.getByRole("button",{name:"Add user context",exact:true}).click();
    const stageNote=staged.getByRole("textbox",{name:"User context",exact:true});
    assert.equal(await stageNote.inputValue(),"");
    await staged.getByRole("button",{name:"Use capture note",exact:true}).click();
    assert.equal(await stageNote.inputValue(),reason);
    await stageNote.fill("");
    await staged.getByRole("button",{name:"Hide user context",exact:true}).click();
    assert.equal(await staged.locator("script").count(),0);
    assert.equal(await staged.getByRole("button",{name:/^(Close review|Review) [a-f0-9]{32}$/}).count(),0);
    assert.equal(await staged.locator(".stage-document .rendered-markdown").isVisible(),true);
    const aside=page.waitForResponse(r=>r.url().endsWith("/actions")&&r.status()===200);
    await staged.getByRole("button",{name:"Set aside",exact:true}).click();
    await aside;
    await page.locator("#routine-status").filter({hasText:"Moved to Set aside."}).waitFor();
    await staged.waitFor({state:"detached"});
    await page.locator("#staging-nav-count").waitFor({state:"hidden"});
    await page.getByRole("group",{name:"Staging views"}).getByRole("button",{name:"Set aside",exact:true}).click();
    await staged.getByRole("button",{name:"Restore to inbox",exact:true}).waitFor();
    await staged.locator(".stage-document .rendered-markdown").filter({hasText:"A staged browser input"}).waitFor();
    assert.equal(await page.locator('[data-stage-view="filtered"]').getAttribute("aria-pressed"),"true");
    const restore=page.waitForResponse(r=>r.url().endsWith("/actions")&&r.status()===200);
    await staged.getByRole("button",{name:"Restore to inbox",exact:true}).click();
    await restore;
    await page.locator("#routine-status").filter({hasText:"Restored to Inbox."}).waitFor();
    await staged.waitFor({state:"detached"});
    await page.getByRole("group",{name:"Staging views"}).getByRole("button",{name:"Inbox",exact:true}).click();
    await staged.locator(".stage-document .rendered-markdown").filter({hasText:"A staged browser input"}).waitFor();
    const action=page.waitForResponse(r=>r.url().endsWith("/actions")&&r.status()===200);
    await staged.getByRole("button",{name:"Save",exact:true}).click();
    await action;
    await page.locator("#activity").click();
    await page.locator("#activity-save").getByRole("button",{name:"Saved to library. · Open in Library",exact:true}).click();
    await page.locator("#library-results .rendered-markdown").filter({hasText:"A staged browser input"}).waitFor();
    await page.locator("#staging-nav-count").waitFor({state:"hidden"});
    await page.locator("#library-nav-count").filter({hasText:/^1$/}).waitFor();
    const libraryCard=page.locator("#library-results>section").first();
    await libraryCard.locator(".library-source-body .rendered-markdown").filter({hasText:"A staged browser input"}).waitFor();
    assert.ok(!(await libraryCard.locator(".library-source-body .rendered-markdown").textContent()).includes("private_marker"));
    assert.equal(await libraryCard.getByRole("button",{name:/^(Versions|Manage source|Read saved content|Hide content|Withdraw access|Artifacts)$/}).count(),0);
    const libraryFooter=libraryCard.locator("footer");
    assert.deepEqual(await libraryFooter.locator("button").allTextContents(),["Forward","Delete","Correct metadata","Reindex"]);
    await libraryFooter.getByRole("button",{name:"Correct metadata",exact:true}).click();
    await page.locator("#library-action-dialog").getByRole("button",{name:"Save metadata",exact:true}).waitFor();
    await page.locator("#library-action-dialog").getByRole("button",{name:"Cancel",exact:true}).click();
    assert.equal(await libraryCard.locator(".library-source-body .rendered-markdown").isVisible(),true);
    await libraryFooter.getByRole("button",{name:"Reindex",exact:true}).click();
    await page.locator("#library-reindex-dialog").waitFor({state:"visible"});
    assert.equal(await page.locator("#reindex-model").inputValue(),"codex");
    await page.locator("#reindex-reasoning").waitFor({state:"visible"});
    assert.equal(await page.locator("#reindex-reasoning").inputValue(),"");
    await page.locator("#library-reindex-cancel").click();
    await page.locator("#library-reindex-dialog").waitFor({state:"hidden"});
    assert.equal(await libraryCard.locator(".library-source-body .rendered-markdown").isVisible(),true);
    const downloaded=page.waitForEvent("download");
    await libraryFooter.getByRole("link",{name:"Download Markdown",exact:true}).click();
    const download=await downloaded;
    assert.ok(fs.readFileSync(await download.path(),"utf8").includes("A staged browser input"));
    assert.equal(await libraryCard.getByRole("link",{name:"Open in Obsidian",exact:true}).count(),0);
    // Force the remote Settings refresh to complete after the local vault
    // fields are edited. It must not reset browser-local routing inputs.
    const settingsPattern="**/collections/reference/settings";
    let releaseSettings;
    const holdSettings=new Promise(resolve=>{releaseSettings=resolve;});
    await page.route(settingsPattern,async route=>{await holdSettings;await route.continue();});
    try {
      await page.getByRole("button",{name:"Settings",exact:true}).click();
      await settingsTab(page,"Storage");
      await page.getByLabel("Obsidian vault ID",{exact:true}).fill("ef6ca3e3b524d22f");
      await page.getByLabel("Library folder within vault",{exact:true}).fill("Research/Docsrc");
      assert.equal(await page.locator("#max-items").isDisabled(),true);
    }finally{releaseSettings();}
    await page.locator("#max-items:enabled").waitFor({state:"attached"});
    await page.unroute(settingsPattern);
    assert.equal(await page.locator("#obsidian-vault").inputValue(),"ef6ca3e3b524d22f");
    assert.equal(await page.locator("#obsidian-prefix").inputValue(),"Research/Docsrc");
    await page.getByRole("button",{name:"Save Obsidian routing",exact:true}).click();
    await page.locator("#obsidian-routing-status").filter({hasText:"Routing configured"}).waitFor();
    await page.getByRole("button",{name:"Library",exact:true}).click();
    const obsidian=libraryCard.getByRole("link",{name:"Open in Obsidian",exact:true});
    const uri=new URL(await obsidian.getAttribute("href"));
    assert.equal(uri.protocol,"obsidian:");
    assert.equal(uri.searchParams.get("vault"),"ef6ca3e3b524d22f");
    assert.ok(uri.searchParams.get("file").startsWith("Research/Docsrc/"));
    assert.ok(uri.searchParams.get("file").endsWith(".md"));
    await page.getByRole("button",{name:"Settings",exact:true}).click();
    await page.getByRole("button",{name:"Clear Obsidian routing",exact:true}).click();
    // Owner dashboard research uses the same verified source corpus.
    await page.locator('#dashboard-nav [data-panel="index-page"]').click();
    await page.locator("#index-progress").filter({hasText:"0 / 1"}).waitFor();
    assert.equal(await page.locator("#index-progress .index-coverage-strip > div").count(),6);
    const indexingActivity=page.locator("#index-activity");
    await indexingActivity.locator(".overview-chart-column").first().waitFor();
    assert.equal(await indexingActivity.locator(".overview-chart-column").count(),24);
    await indexingActivity.getByRole("button",{name:"7d",exact:true}).click();
    await waitUntil(async()=>await indexingActivity.locator(".overview-chart-column").count()===7,"7-day indexing activity");
    await indexingActivity.getByRole("button",{name:"30d",exact:true}).click();
    await waitUntil(async()=>await indexingActivity.locator(".overview-chart-column").count()===30,"30-day indexing activity");
    await indexingActivity.getByRole("button",{name:"24h",exact:true}).click();
    await waitUntil(async()=>await indexingActivity.locator(".overview-chart-column").count()===24,"24-hour indexing activity");
    assert.equal(await page.getByRole("tab",{name:"Indexing",exact:true}).getAttribute("aria-selected"),"true");
    const wideIndexViewport=page.viewportSize();
    await page.setViewportSize({width:320,height:568});
    const indexTags=page.locator("#index-tags");
    await indexTags.fill("");
    await page.locator("#index-kind").focus();
    await indexTags.evaluate(tags=>window.scrollBy(0,tags.getBoundingClientRect().top-10));
    await page.keyboard.press("Shift+Tab");
    await waitUntil(()=>indexTags.evaluate(tags=>tags===document.activeElement&&
      tags.getBoundingClientRect().top>=document.querySelector("#index-navigation").getBoundingClientRect().bottom),
      "focused indexing field is visible below the sticky tabs");
    await page.setViewportSize(wideIndexViewport);
    await page.getByRole("button",{name:"Review author identities",exact:true}).click();
    await page.getByRole("button",{name:"Scan authors",exact:true}).click();
    await page.locator("#author-review-summary").filter({hasText:"0 unresolved name groups"}).waitFor();
    await page.locator('[data-index-tab="index-build-view"]').click();
    // Inspect a deterministic activity fixture using the actual renderer.
    // No inference or writes: restore the live status before continuing.
    const activity=await page.evaluate(()=>{
      const job={id:"a".repeat(32),kind:"classify",model:"codex:fixture",state:"running",
        created_at:"2026-01-01T00:00:00Z",elapsed_seconds:12,source_count:4,indexed_count:0};
      const run={run_id:"b".repeat(32),state:"running",refresh:true,model:job.model,
        selected:10,indexed:3,max_batches:null,completed_batches:1,attempted_batches:2,
        section_batches:0,elapsed_seconds:20,documents_per_minute:9,input_tokens:100,
        output_tokens:20,input_measured_batches:1,output_measured_batches:1,
        job_id:job.id,last_job_id:job.id,stop_requested:false};
      const fixture={...indexState,manual_run:run,running_job:job,recent_jobs:[job],pending_reindex_documents:3};
      const snapshot=()=>{
        const panel=field("index-run-status");
        return {total:panel.querySelector(".run-total-meter strong").textContent,
          totalSize:parseFloat(getComputedStyle(panel.querySelector(".run-total-meter strong")).fontSize),
          batch:panel.querySelector(".run-count-metric strong").textContent,
          batchLabel:panel.querySelector(".run-count-metric span").textContent,
          actions:[...panel.querySelectorAll("button")].map(el=>el.textContent)};
      };
      try{
        renderManualRun(fixture);
        const running=snapshot();
        renderManualRun({...fixture,running_job:null,
          manual_run:{...run,state:"completed",indexed:10,job_id:null,reason:"scope_exhausted"},
          recent_jobs:[{...job,state:"succeeded",indexed_count:4}]});
        const completed=snapshot();
        renderManualRun({...fixture,running_job:null,manual_run:{...run,job_id:null},
          recent_jobs:[{...job,state:"succeeded",indexed_count:4}]});
        return {running,completed,between:snapshot()};
      }finally{renderManualRun(indexState);}
    });
    assert.equal(activity.running.total,"3 / 10");
    assert.ok(activity.running.totalSize>=24);
    assert.equal(activity.running.batch,"0 / 4");
    assert.equal(activity.running.batchLabel,"Documents completed (current batch)");
    assert.deepEqual(activity.running.actions,["Cancel run"]);
    assert.equal(activity.completed.total,"10 / 10");
    assert.equal(activity.completed.batch,"4 / 4");
    assert.equal(activity.completed.batchLabel,"Documents completed (last batch)");
    assert.deepEqual(activity.completed.actions,[]);
    assert.deepEqual(activity.between.actions,["Cancel run"]);
    await page.locator("#index-model").fill("openai:fixture");
    // The exact Codex IDs are suggestions, not a restrictive select; a
    // previously typed OpenAI or custom model must survive refresh.
    const catalogPath="**/api/v2/models/codex";
    await page.route(catalogPath,route=>route.fulfill({status:200,contentType:"application/json",
      body:JSON.stringify({source:"cache",configured_model:null,configured_reasoning_effort:"low",fetched_at:null,
        models:[{id:"fixture-sol",value:"codex:fixture-sol",display_name:"Fixture Sol",
          default_reasoning_effort:"low",reasoning_efforts:["low","high"]}]})}));
    try {
      await page.locator("#index-model-refresh:enabled").waitFor();
      await page.locator("#index-model-refresh").click();
      await page.locator("#index-model-catalog-status").filter({hasText:"1 model IDs"}).waitFor();
      assert.equal(await page.locator("#index-model").inputValue(),"openai:fixture");
      assert.equal(await page.locator("#index-reasoning-field").isVisible(),false);
      await page.locator("#index-model").fill("codex:");
      const suggestions=page.locator("#index-model-options");
      await suggestions.getByRole("option").filter({hasText:"codex:fixture-sol"}).waitFor({state:"visible"});
      await suggestions.getByRole("option").filter({hasText:"codex:fixture-sol"}).click();
      assert.equal(await page.locator("#index-model").inputValue(),"codex:fixture-sol");
      assert.equal(await suggestions.isVisible(),false);
      await page.locator("#index-model-catalog-status").filter({hasText:"Configured reasoning: low"}).waitFor();
      assert.deepEqual(await page.locator("#index-reasoning option").evaluateAll(options=>options.map(o=>o.value)),["","low","high"]);
      await page.locator("#index-reasoning").selectOption("high");
      await page.locator("#index-model-catalog-status").filter({hasText:"Selected reasoning: high"}).waitFor();
      await page.locator("#index-model").fill("codex:fixture");
      await suggestions.getByRole("option").waitFor({state:"visible"});
      await page.locator("#index-model").press("ArrowDown");
      await page.locator("#index-model").press("Enter");
      assert.equal(await page.locator("#index-model").inputValue(),"codex:fixture-sol");
      assert.equal(await suggestions.isVisible(),false);
    }finally{await page.unroute(catalogPath);}
    await page.locator("#index-reasoning").selectOption("high");
    await page.locator("#index-all").check();
    await page.getByRole("button",{name:"Check selection",exact:true}).click();
    await page.locator("#index-scope-result").filter({hasText:"1 ready to index"}).waitFor();
    assert.equal(await page.locator("#index-total-documents").inputValue(),"20");
    assert.equal(await page.locator("#index-batches").inputValue(),"");
    await page.getByRole("button",{name:"Run limited",exact:true}).waitFor();
    await page.getByRole("button",{name:"Run all matching documents",exact:true}).waitFor();
    let buildRequest=null,runDialog=false;
    const unexpectedRunDialog=dialog=>{runDialog=true;void dialog.dismiss();};
    const buildPattern="**/index/build";
    await page.route(buildPattern,async route=>{
      buildRequest=route.request().postDataJSON();
      await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({state:"idle",reason:"already_indexed"})});
    });
    page.on("dialog",unexpectedRunDialog);
    await page.getByRole("button",{name:"Run limited",exact:true}).click();
    await page.locator("#status").filter({hasText:"All matching documents already indexed."}).waitFor();
    assert.equal(buildRequest.allow_hosted,true);
    assert.equal(buildRequest.model,"codex:fixture-sol@high");
    assert.equal(runDialog,false,"Starting a run must not open a browser dialog");
    page.off("dialog",unexpectedRunDialog);await page.unroute(buildPattern);
    assert.equal(await page.locator("#index-run-card + #index-schedule-card").count(),1);
    await page.locator("#index-interval-unit").selectOption("3600");
    await page.locator("#index-interval").fill("6");
    await page.getByRole("button",{name:"Save schedule from run settings",exact:true}).click();
    await page.locator("#status").filter({hasText:"Schedule saved and paused."}).waitFor();
    const configured=cli("index","status").schedule;
    assert.equal(configured.enabled,false);
    assert.equal(configured.model,"codex:fixture-sol@high");
    assert.equal(configured.interval_seconds,21600);
    // Exercise the actual server-side manual configuration without inference.
    // An empty matching scope still records the explicitly requested settings.
    await page.locator("#index-all").uncheck();
    await page.locator("#index-tags").fill("fixture-nonexistent");
    await page.locator("#index-model").fill("codex:manual-fixture");
    await page.locator("#index-reasoning").selectOption("medium");
    await page.locator("#index-input").fill("30000");
    await page.locator("#index-output").fill("4096");
    await page.locator("#index-documents").fill("7");
    await page.locator("#index-total-documents").fill("13");
    await page.locator("#index-batches").fill("2");
    await page.getByRole("button",{name:"Run limited",exact:true}).click();
    await page.locator("#status").filter({hasText:"No matching documents."}).waitFor();
    await page.reload();
    await waitUntil(()=>page.locator("#index-model").inputValue().then(value=>value==="codex:manual-fixture"),"restored manual indexing settings");
    assert.equal(await page.locator("#index-reasoning").inputValue(),"medium");
    for(const [id,value] of [["index-tags","fixture-nonexistent"],["index-input","30000"],
      ["index-output","4096"],["index-documents","7"],["index-total-documents","13"],["index-batches","2"]])
      assert.equal(await page.locator("#"+id).inputValue(),value);
    assert.equal(await page.locator("#index-all").isChecked(),false);
    assert.deepEqual(cli("index","status").schedule,configured);
    await page.locator('[data-index-tab="index-search-view"]').click();
    await page.locator("#research-query").fill("staged browser input");
    await page.getByRole("button",{name:"Search corpus",exact:true}).click();
    await page.locator("#research-results").filter({hasText:"Supplied text"}).waitFor();
    await page.locator("#research-coverage").filter({hasText:"Scoped documents indexed"}).waitFor();
    await page.locator("#research-results .research-result-card").filter({hasText:"Supplied text"}).waitFor();
    assert.equal(await page.locator("#research-author").getAttribute("list"),"research-author-options");
    assert.equal(await page.getByRole("tab",{name:"Research",exact:true}).getAttribute("aria-selected"),"true");
    const corpusDownload=page.waitForEvent("download");
    await page.getByRole("button",{name:"Download research Markdown",exact:true}).click();
    const corpus=await corpusDownload;
    assert.ok(fs.readFileSync(await corpus.path(),"utf8").includes("A staged browser input"));
    assert.ok(!fs.readFileSync(await corpus.path(),"utf8").includes("private_marker"));
    // Explicit review of a synthetic result through the same CLI/HTTP writer:
    // no real provider calls or credentials.
    await page.getByRole("button",{name:"Settings",exact:true}).click();
    await settingsTab(page,"Indexing");
    await page.locator("#semantic-review-mode").waitFor({state:"visible"});
    assert.equal(await page.locator("#semantic-review-mode").inputValue(),"review-new");
    await page.locator("#semantic-review-mode").selectOption("review-new");
    await page.getByRole("button",{name:"Save review mode",exact:true}).click();
    await page.locator("#status").filter({hasText:"Review mode saved."}).waitFor();
    assert.equal(cli("index","status").review_mode,"review-new");
    await page.locator('#dashboard-nav [data-panel="index-page"]').click();
    const failedBatch=cli("index","prepare","--model","codex","--max-documents","1");
    cli("index","fail",failedBatch.batch.id,"--expect-installation",failedBatch.installation_id,
      "--code","provider_error","--diagnostic",JSON.stringify({provider_detail:"codex_rate_limit",provider_exit_status:1}));
    await page.locator('[data-index-tab="index-history-view"]').click();
    await page.locator("#index-history").filter({hasText:"Codex reported a quota or rate limit."}).waitFor();
    assert.equal(await page.locator("#index-history th").filter({hasText:"Docs/min"}).count(),1);
    assert.equal(await page.locator("#index-history th").filter({hasText:"Elapsed"}).count(),1);
    assert.ok((await page.locator("#index-history").textContent()).includes(failedBatch.batch.id));
    await page.locator('[data-index-tab="index-review-view"]').click();
    const batch=cli("index","prepare","--model","codex","--max-documents","1");
    const responseFile=path.join(root,"semantic-fixture.json");
    fs.writeFileSync(responseFile,JSON.stringify({response:{new_topics:[
      {path:"funding",label:"Funding",description:"Funding scope",aliases:["USD funding"]},
      {path:"obsolete",label:"Obsolete",description:"Redundant scope",aliases:[]}],
      documents:batch.payload.documents.map(d=>({version_id:d.version_id,
        topics:["funding","obsolete"],summary:"Synthetic funding summary."}))},
      input_tokens:10,output_tokens:10,cost:null}));
    assert.equal(cli("index","complete",batch.batch.id,"--expect-installation",batch.installation_id,
      "--response",responseFile).state,"succeeded");
    cli("index","publish");
    await page.getByRole("button",{name:"Search review queue",exact:true}).click();
    const reviewRow=page.locator("#semantic-review-documents > section").first();
    await reviewRow.filter({hasText:"Synthetic funding summary."}).waitFor();
    await assertDocumentCopy(page,reviewRow,/^A staged browser input\s*$/);
    await reviewRow.locator(".review-tag-group[data-kind=assigned]").filter({hasText:"Assigned tags"}).waitFor();
    await reviewRow.locator(".review-tag-group[data-kind=proposed]").filter({hasText:"Proposed tags"}).waitFor();
    assert.equal(await reviewRow.locator('[data-kind=assigned] .semantic-tag-chip').count(),0);
    assert.equal(await reviewRow.locator('[data-kind=proposed] .semantic-tag-chip').count(),2);
    await reviewRow.locator(".review-model").filter({hasText:"codex"}).waitFor();
    await reviewRow.getByRole("button",{name:"Reindex",exact:true}).click();
    await page.locator("#library-reindex-dialog").waitFor({state:"visible"});
    assert.equal(await page.locator("#reindex-model").inputValue(),"codex:manual-fixture");
    assert.equal(await page.locator("#reindex-reasoning").inputValue(),"medium");
    await page.locator("#library-reindex-cancel").click();
    await page.locator("#library-reindex-dialog").waitFor({state:"hidden"});
    assert.equal(await page.locator("#index-review-view").isVisible(),true);
    // Source bodies are expanded on arrival, rendered as safe DOM, and
    // do not contain generated metadata or fetch embedded media.
    const sourcePreview=reviewRow.locator(".review-source-preview .rendered-markdown");
    try{
      await sourcePreview.filter({hasText:"A staged browser input"}).waitFor();
    }catch(error){
      // Only synthetic fixture data. Include inline error/status to distinguish
      // a rendering failure from a stale review queue or authorization issue.
      console.error("Review preview diagnostics:",await reviewRow.locator(".review-source-preview").textContent(),
        "status:",await page.locator("#status").textContent());
      throw error;
    }
    assert.ok(!(await sourcePreview.textContent()).includes("docsrc_source_id"));
    assert.ok(!(await sourcePreview.textContent()).startsWith("---"));
    assert.equal(await sourcePreview.getAttribute("contenteditable"),null);
    assert.equal(await sourcePreview.locator("script,img").count(),0);
    assert.equal(await sourcePreview.evaluate(el=>getComputedStyle(el).overflowY),"visible");
    assert.equal(await page.locator("#index-run-status").isVisible(),false);
    assert.equal(await page.getByRole("button",{name:/^(Collapse all sources|Expand all sources|Hide source|Read source)$/}).count(),0);
    assert.equal(await reviewRow.locator("footer").getByRole("link",{name:"Download original note",exact:true}).count(),1);
    // Reauthenticate on the next explicit review refresh; source content
    // is never hidden to trigger a read.
    const previousReviewRow=await reviewRow.elementHandle();
    const refreshPattern=/\/index\/reviews\?/;
    let releaseRefresh;
    const heldRefresh=new Promise(resolve=>{releaseRefresh=resolve;});
    await page.route(refreshPattern,async route=>{await heldRefresh;await route.continue();},{times:1});
    try{
      await page.context().clearCookies();
      const refreshRequested=page.waitForRequest(refreshPattern);
      await page.getByRole("button",{name:"Search review queue",exact:true}).click();
      await refreshRequested;
      assert.equal(await previousReviewRow.evaluate(row=>row.isConnected&&!!row.closest("[inert]")),true);
    }finally{releaseRefresh();}
    if(!trusted){
      await page.getByLabel("Access token").waitFor({state:"visible"});
      await page.getByLabel("Access token").fill(owner.token);
      await page.getByRole("button",{name:"Connect",exact:true}).click();
      await page.locator("#status").filter({hasText:"Signed in."}).waitFor();
      await page.getByRole("button",{name:"Search review queue",exact:true}).click();
    }
    // The old preview stays visible while the queue refresh is in flight.
    // Wait for the replacement before opening its inline editor.
    await waitUntil(async()=>!await previousReviewRow.evaluate(row=>row.isConnected),"review queue refresh");
    await previousReviewRow.dispose();
    await sourcePreview.filter({hasText:"A staged browser input"}).waitFor();
    assert.equal(await page.locator("#status").filter({hasText:"authentication required"}).count(),0);
    // Inline rename preserves the provisional definition and all assignments.
    await reviewRow.getByRole("button",{name:"Edit tag funding",exact:true}).click();
    await reviewRow.locator(".topic-inline-editor").getByLabel("Tag path",{exact:true}).fill("dollar-funding");
    await reviewRow.locator(".topic-inline-editor").getByRole("button",{name:"Save changes",exact:true}).click();
    await reviewRow.getByRole("button",{name:"Edit tag dollar-funding",exact:true}).waitFor();
    assert.equal(cli("index","topics").items.find(t=>t.path==="dollar-funding").provisional,true);
    await reviewRow.getByRole("button",{name:"Remove obsolete",exact:true}).click();
    await reviewRow.getByRole("button",{name:"Remove dollar-funding",exact:true}).click();
    // Alias filtering is entirely local; the canonical path is selected.
    const tagInput=reviewRow.getByRole("combobox",{name:"Search existing tags or type a new path…"});
    await tagInput.fill("USD funding");
    await reviewRow.getByRole("option").filter({hasText:"dollar-funding"}).waitFor();
    await tagInput.press("ArrowDown");await tagInput.press("Enter");
    await reviewRow.getByRole("button",{name:"Edit tag dollar-funding",exact:true}).waitFor();
    await tagInput.fill("finance/research");
    await reviewRow.getByRole("option").filter({hasText:'Create "finance/research"'}).click();
    let approvalDialog=false;
    const unexpectedApprovalDialog=dialog=>{approvalDialog=true;void dialog.dismiss();};
    page.on("dialog",unexpectedApprovalDialog);
    await reviewRow.getByRole("button",{name:"Save / approve document tags",exact:true}).click();
    await page.locator("#status").filter({hasText:"Review saved"}).waitFor();
    page.off("dialog",unexpectedApprovalDialog);
    assert.equal(approvalDialog,false,"Approval must not open a browser dialog");
    assert.equal(cli("index","status").pending_review_documents,0);
    const finalTags=cli("index","reviews","--all").items[0].approved;
    assert.deepEqual(finalTags,["dollar-funding","finance/research"]);
    // Exercise the same review UI with a synthetic replacement proposal;
    // the writer/approval transaction is independently tested in Python.
    const existing=cli("index","reviews","--all").items[0];
    const fixtureProposal={...existing,job_id:"a".repeat(32),mode:"review-all",summary:"New fixture summary.",
      pending:["finance/research","new-topic"],reindex:{state:"pending",before_model:"old-model",model:"new-model",
        before_summary:existing.summary,proposed_summary:"New fixture summary.",before_tags:existing.approved,
        proposed_tags:["finance/research","new-topic"],approved_tags:null}};
    const reviewPattern=/\/index\/reviews\?/;
    let currentProposal=fixtureProposal;
    let submittedReplacement=null;
    const approvalPattern="**/index/review-documents";
    await page.route(reviewPattern,async route=>{
      const response=await route.fetch();
      const data=await response.json();
      await route.fulfill({response,json:{...data,items:[currentProposal],next_offset:null,
        pending_review_documents:1,pending_reindex_documents:1}});
    });
    await page.route(approvalPattern,async route=>{
      submittedReplacement=route.request().postDataJSON();
      await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({publication:{published:0,pending:0}})});
    });
    try{
      currentProposal={...fixtureProposal,approved:[],reindex:{...fixtureProposal.reindex,
        before_model:null,before_summary:null,before_tags:[]}};
      await page.locator("#semantic-review-scope").selectOption("reindex");
      await page.getByRole("button",{name:"Search review queue",exact:true}).click();
      const fullSummary=reviewRow.locator(".review-split > .review-summary-full");
      await fullSummary.waitFor();
      assert.equal(await reviewRow.locator(".review-split > .review-ai-summary").count(),1);
      assert.equal(await reviewRow.getByText("Previous summary",{exact:true}).count(),0);
      assert.equal(await fullSummary.getByRole("textbox",{name:"Proposed summary",exact:true}).inputValue(),"New fixture summary.");
      assert.equal(await fullSummary.getByRole("radio",{name:"Proposed summary",exact:true}).isChecked(),true);
      assert.ok(await reviewRow.locator(".review-split").evaluate(grid=>{
        const [summary,source,tags]=[...grid.children].map(el=>el.getBoundingClientRect());
        const close=(a,b)=>Math.abs(a-b)<2;
        return close(summary.left,source.left)&&close(summary.right,tags.right)&&
          close(source.top,tags.top)&&source.top>=summary.bottom&&tags.left>source.left&&close(source.width,tags.width);
      }),"New proposals span both summary columns while source and tags stay side by side");
      currentProposal=fixtureProposal;
      await page.getByRole("button",{name:"Search review queue",exact:true}).click();
      await reviewRow.locator('[data-kind=added]').filter({hasText:"new-topic"}).waitFor();
      await reviewRow.locator('[data-kind=removed]').filter({hasText:"dollar-funding"}).waitFor();
      await reviewRow.locator('section.review-tag-group[data-kind=assigned]').getByRole("button",{name:"Edit tag finance/research",exact:true}).waitFor({state:"visible"});
      assert.equal(await reviewRow.locator("details.review-tag-group, .review-tag-group summary").count(),0);
      assert.equal(await reviewRow.getByText("Reindex proposal · not yet applied",{exact:true}).count(),0);
      // Both the editable review and retained history expose all three
      // membership groups without an expansion step.
      assert.deepEqual(await page.evaluate(()=>{
        const root=document.createElement("div");
        renderSnapshotTags(root,["shared","old"],["shared","new"]);
        return [...root.querySelectorAll(".review-tag-group")].map(group=>[
          group.tagName,group.dataset.kind,group.querySelector(".semantic-tag-path").textContent]);
      }),[["SECTION","added","new"],["SECTION","removed","old"],["SECTION","assigned","shared"]]);
      await reviewRow.getByRole("checkbox",{name:"Select document",exact:true}).check();
      await page.locator("#semantic-review-bulk").getByRole("button",{name:"Reindex selected",exact:true}).waitFor({state:"visible"});
      const borderless=await page.evaluate(()=>{
        // Navigation and tab groups indicate selection with a fill and keyboard focus with an outline.
        const navigation=".dashboard-shell-compact .dashboard-nav button, .dashboard-tabs button:is([aria-pressed],[aria-selected])";
        return [...document.querySelectorAll("button")].filter(el=>el.getClientRects().length&&!el.matches(navigation)).filter(el=>{
          const style=getComputedStyle(el);
          return ["none","hidden"].includes(style.borderTopStyle)||parseFloat(style.borderTopWidth)===0||
            style.borderTopColor==="transparent"||/^rgba\([^)]*,\s*0(?:\.0+)?\)$/.test(style.borderTopColor);
        }).map(el=>el.textContent.trim()||el.getAttribute("aria-label")||el.id);
      });
      assert.deepEqual(borderless,[],"Visible dashboard action buttons must retain visible borders");
      await reviewRow.getByRole("checkbox",{name:"Select document",exact:true}).uncheck();
      assert.equal(await reviewRow.getByRole("textbox",{name:"Proposed summary",exact:true}).inputValue(),"New fixture summary.");
      assert.equal(await reviewRow.getByRole("radio",{name:"Proposed summary",exact:true}).isChecked(),true);
      await reviewRow.locator(".review-reading-pane").waitFor();
      const summaryLayout=await reviewRow.locator(".review-split").evaluate(grid=>{
        const [a,b,left,right]=[...grid.children].map(x=>x.getBoundingClientRect());
        const close=(x,y)=>Math.abs(x-y)<2;
        const tags=grid.querySelector(".review-tags-pane");
        const groups=[...tags.querySelectorAll(".review-tag-group")];
        const paneStyle=getComputedStyle(tags);
        return {aligned:close(a.top,b.top)&&close(a.bottom,b.bottom)&&close(left.top,right.top)&&
          left.top>=Math.max(a.bottom,b.bottom)&&close(a.x,left.x)&&close(b.x,right.x)&&
          close(a.width,left.width)&&close(b.width,right.width)&&b.x>a.x&&
          groups.length===3&&groups.every(g=>close(g.getBoundingClientRect().x,b.x)&&close(g.getBoundingClientRect().width,b.width)),
          noDivider:paneStyle.borderLeftWidth==="0px"&&paneStyle.paddingLeft==="0px",
          borders:groups.every(g=>getComputedStyle(g).borderTopStyle==="solid"&&getComputedStyle(g).borderTopWidth==="1px"),
          muted:getComputedStyle(grid.querySelector(".source-summary")).color!==getComputedStyle(grid.querySelector(".rendered-markdown")||grid).color};
      });
      assert.ok(summaryLayout.aligned,"Both rows share exactly the same two grid columns, including tag group edges");
      assert.ok(summaryLayout.noDivider,"Source and tags need no additional separator or inset");
      assert.ok(summaryLayout.borders,"Added, removed and unchanged tag groups all retain borders");
      assert.ok(summaryLayout.muted,"Summary is visually subordinate to the body");
      const focusStyles=await page.evaluate(()=>{
        const root=document.documentElement,theme=root.dataset.theme;
        const input=document.querySelector("#semantic-review-query");
        const summary=document.querySelector('.review-summary-option:has(.review-summary-choice:checked) textarea');
        function style(el){
          const s=getComputedStyle(el);
          return [s.outlineWidth,s.outlineStyle,s.outlineColor,s.outlineOffset,s.borderTopLeftRadius];
        }
        try{
          return ["light","dark"].map(value=>{
            root.dataset.theme=value;
            input.focus();const ordinary=style(input);
            summary.focus();const editing=style(summary);
            const card=summary.closest(".review-summary-option"),label=card.querySelector(".summary-label"),
              model=card.querySelector(".review-model");
            const bodyStyle=getComputedStyle(summary),labelStyle=getComputedStyle(label),modelStyle=getComputedStyle(model);
            const textLeft=el=>{
              const s=getComputedStyle(el);
              return el.getBoundingClientRect().left+parseFloat(s.paddingLeft)+parseFloat(s.borderLeftWidth);
            };
            return {ordinary,editing,cardColor:getComputedStyle(card).borderTopColor,
              aligned:Math.abs(textLeft(label)-textLeft(summary))<1&&Math.abs(textLeft(model)-textLeft(summary))<1,
              hierarchy:parseFloat(labelStyle.fontWeight)>parseFloat(bodyStyle.fontWeight)&&
                parseFloat(modelStyle.fontSize)<parseFloat(bodyStyle.fontSize)&&
                new Set([labelStyle.color,modelStyle.color,bodyStyle.color]).size===3,
              spacing:summary.getBoundingClientRect().top-model.getBoundingClientRect().bottom>=6};
          });
        }finally{
          if(theme===undefined)delete root.dataset.theme;else root.dataset.theme=theme;
          summary.blur();
        }
      });
      for(const {ordinary,editing,cardColor,aligned,hierarchy,spacing} of focusStyles){
        assert.deepEqual(editing,ordinary,"Summary editing uses the shared control focus style");
        assert.deepEqual(editing,["1px","solid",cardColor,"2px","5px"],"Focus is thin, rounded and matches the selected card");
        assert.ok(aligned,"Summary text, label and model attribution share a left edge");
        assert.ok(hierarchy,"Title, quiet model attribution and readable summary have distinct typography");
        assert.ok(spacing,"A subtle gap separates model attribution from the summary");
      }
      await page.setViewportSize({width:390,height:844});
      const stacked=await reviewRow.locator(".review-split").evaluate(el=>{
        const boxes=[...el.children].map(x=>x.getBoundingClientRect());
        return boxes.every((box,i)=>i===0||(Math.abs(box.x-boxes[0].x)<2&&box.top>=boxes[i-1].bottom));
      });
      assert.ok(stacked,"Narrow review stacks summaries, source and tags");
      await page.setViewportSize({width:1280,height:900});
      let retryRequest=null;
      const retryPattern="**/index/reindex";
      await page.route(retryPattern,async route=>{
        retryRequest=route.request().postDataJSON();
        await route.fulfill({status:200,contentType:"application/json",
          body:JSON.stringify({state:"blocked",reason:"blocked_sources"})});
      });
      try{
        await reviewRow.getByRole("button",{name:"Reindex",exact:true}).click();
        await page.locator("#library-reindex-dialog").waitFor({state:"visible"});
        await page.locator("#reindex-model").fill("codex:review-fixture");
        await page.locator("#reindex-reasoning").selectOption("high");
        await page.locator("#library-reindex-start").click();
        await page.locator("#library-reindex-dialog").waitFor({state:"hidden"});
        await waitUntil(()=>retryRequest!==null,"review reindex request");
        assert.deepEqual(retryRequest.items,[{source_id:fixtureProposal.source_id,version_id:fixtureProposal.version_id}]);
        assert.equal(retryRequest.model,"codex:review-fixture@high");
        assert.equal(await page.locator("#index-review-view").isVisible(),true);
        await reviewRow.locator('[data-kind=added]').filter({hasText:"new-topic"}).waitFor();
      }finally{await page.unroute(retryPattern);}
      const previous=reviewRow.getByRole("textbox",{name:"Previous summary",exact:true});
      const proposed=reviewRow.getByRole("textbox",{name:"Proposed summary",exact:true});
      const previousCard=reviewRow.locator(".review-split > .review-ai-summary").first();
      const proposedCard=reviewRow.locator(".review-split > .review-ai-summary").nth(1);
      await previous.fill("Edited previous summary.");
      await proposed.fill("Edited proposed summary.");
      await previousCard.getByText("Previous summary",{exact:true}).click();
      assert.equal(await reviewRow.getByRole("radio",{name:"Previous summary",exact:true}).isChecked(),true);
      const selectedBorder=await previousCard.evaluate(el=>getComputedStyle(el).borderTopColor);
      await proposedCard.getByText("Proposed summary",{exact:true}).click();
      assert.equal(await reviewRow.getByRole("radio",{name:"Proposed summary",exact:true}).isChecked(),true);
      assert.equal(await proposedCard.evaluate(el=>getComputedStyle(el).borderTopColor),selectedBorder);
      assert.notEqual(await previousCard.evaluate(el=>getComputedStyle(el).borderTopColor),selectedBorder);
      assert.equal(await previous.inputValue(),"Edited previous summary.");
      assert.equal(await proposed.inputValue(),"Edited proposed summary.");
      await previousCard.getByText("Previous summary",{exact:true}).click();
      const restoreTag=reviewRow.getByRole("button",{name:"Restore dollar-funding",exact:true});
      const removeTag=reviewRow.getByRole("button",{name:"Remove new-topic",exact:true});
      assert.equal(await restoreTag.textContent(),"↶");
      assert.equal(await restoreTag.getAttribute("title"),"Restore dollar-funding");
      for(const action of [restoreTag,removeTag]){
        const style=await action.evaluate(el=>{
          const s=getComputedStyle(el);
          return [s.width,s.height,s.borderTopWidth,s.borderTopStyle];
        });
        assert.deepEqual(style,["24px","24px","1px","solid"]);
      }
      await restoreTag.click();
      await removeTag.click();
      await reviewRow.getByRole("button",{name:"Approve replacement",exact:true}).click();
      await waitUntil(()=>submittedReplacement!==null,"replacement review submission");
      await page.locator("#status").filter({hasText:"Review saved"}).waitFor();
      assert.deepEqual(submittedReplacement.edits[0].tags,["dollar-funding","finance/research"]);
      assert.equal(submittedReplacement.edits[0].job_id,fixtureProposal.job_id);
      assert.equal(submittedReplacement.edits[0].summary,"Edited previous summary.");
      // The selected-document toolbar must carry the same per-document draft.
      submittedReplacement=null;
      await reviewRow.getByRole("textbox",{name:"Proposed summary",exact:true}).fill("Bulk edited proposal.");
      await reviewRow.getByRole("checkbox",{name:"Select document",exact:true}).check();
      await page.locator("#semantic-review-bulk").getByRole("button",{name:"Save / approve selected documents",exact:true}).click();
      await waitUntil(()=>submittedReplacement!==null,"bulk replacement review submission");
      await page.locator("#status").filter({hasText:"Review saved"}).waitFor();
      assert.equal(submittedReplacement.edits[0].summary,"Bulk edited proposal.");
    }finally{
      await page.unroute(reviewPattern);await page.unroute(approvalPattern);
    }
    await page.locator("#semantic-review-scope").selectOption("1");
    await page.getByRole("button",{name:"Search review queue",exact:true}).click();
    await page.locator("#semantic-review-documents").filter({hasText:"No documents in this review view."}).waitFor();
    // Removing a proposal from one source does not implicitly delete it globally.
    await page.locator('[data-index-tab="index-taxonomy-view"]').click();
    const proposedBadge=page.locator("#index-topics .state-pill").filter({hasText:"Proposed"}).first();
    assert.equal(await proposedBadge.evaluate(el=>getComputedStyle(el).whiteSpace),"nowrap");
    assert.ok(await proposedBadge.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    await page.getByRole("button",{name:"Edit topic obsolete",exact:true}).click();
    await page.getByRole("button",{name:"Reject globally",exact:true}).waitFor();
    await page.getByRole("button",{name:"Reject globally",exact:true}).click();
    await page.locator("#index-confirmation").getByRole("button",{name:"Reject topic",exact:true}).click();
    await page.getByRole("button",{name:"Edit topic obsolete",exact:true}).waitFor({state:"detached"});
    await page.getByRole("button",{name:"Add topics",exact:true}).click();
    await page.getByLabel("Topic paths (one per line)",{exact:true}).fill("geopolitics \n\n geopolitics/energy \n"+
      Array.from({length:140},(_,i)=>"zz-fixture/topic-"+i+"  ").join("\n"));
    await page.locator("#taxonomy-editor").filter({hasText:"142 unique paths"}).waitFor();
    await page.getByRole("button",{name:"Create topics",exact:true}).click();
    await page.getByRole("button",{name:"Edit topic geopolitics/energy",exact:true}).waitFor();
    const seededTopics=cli("index","topics").items;
    assert.equal(seededTopics.find(t=>t.path==="geopolitics/energy").direct_sources,0);
    assert.equal(seededTopics.filter(t=>t.path.startsWith("zz-fixture/")).length,140);
    assert.equal(await page.locator("#index-topics tbody tr").count(),seededTopics.length);
    const seededLeaf=page.getByRole("button",{name:"Edit topic zz-fixture/topic-139",exact:true});
    assert.equal(await seededLeaf.textContent(),"topic-139");
    assert.equal(await seededLeaf.locator("..").locator("p").count(),0);
    // Deep, long unbroken taxonomy paths must wrap instead of widening the page.
    const longTopic="zz-wrap/"+ "longcomponent".repeat(6)+"/"+ "deepcomponent".repeat(5);
    await page.getByRole("button",{name:"Add topics",exact:true}).click();
    await page.getByLabel("Topic paths (one per line)",{exact:true}).fill(longTopic);
    await page.getByRole("button",{name:"Create topics",exact:true}).click();
    await page.locator("#index-topic-filter").fill(longTopic);
    const longTopicButton=page.getByRole("button",{name:"Edit topic "+longTopic,exact:true});
    await longTopicButton.waitFor();
    await page.setViewportSize({width:768,height:900});
    assert.ok(await longTopicButton.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
    await page.setViewportSize({width:1280,height:900});
    await page.locator("#index-topic-filter").fill("");
    await page.getByRole("button",{name:"Edit topic dollar-funding",exact:true}).click();
    await page.locator("#taxonomy-editor").getByLabel("Tag path",{exact:true}).fill("dollar-liquidity");
    await page.locator("#taxonomy-editor").getByRole("button",{name:"Save changes",exact:true}).click();
    await page.getByRole("button",{name:"Edit topic dollar-liquidity",exact:true}).waitFor();
    assert.deepEqual(cli("index","reviews","--all").items[0].approved,["dollar-liquidity","finance/research"]);
    await page.locator('[data-index-tab="index-review-view"]').click();
    await page.locator("#semantic-review-status").filter({hasText:"0 provisional topics"}).waitFor();
    assert.equal(cli("index","status").jobs.succeeded,1);
    await page.reload();
    await page.locator("#index-review-view").waitFor({state:"visible"});
    await page.locator("#semantic-review-status").filter({hasText:"0 provisional topics"}).waitFor();
    await page.locator('[data-index-tab="index-build-view"]').click();
    await page.locator("#index-recent").filter({hasText:"succeeded"}).waitFor();
    // The earlier persistence fixture deliberately saved an empty scope.
    await page.locator("#index-tags").fill("");
    await page.locator("#index-all").check();
    await page.getByRole("button",{name:"Check selection",exact:true}).click();
    await page.locator("#index-scope-result").filter({hasText:"All matching documents already indexed"}).waitFor();
    await page.getByRole("button",{name:"Enable / refresh topic views",exact:true}).click();
    await page.locator("#routine-status").filter({hasText:"Generated author and topic views refreshed."}).waitFor();
    await page.getByRole("button",{name:"Library",exact:true}).click();
    const rows=cli("library","list");
    assert.equal(rows.length,1);
    assert.equal(rows[0].metadata.title,"Supplied text");
    await page.getByRole("button",{name:"Delete",exact:true}).click();
    const undo=page.locator('#undo-actions .undo-action[aria-label="Deleting Supplied text"]').locator("button");
    await undo.waitFor({state:"attached"});
    assert.equal(await page.locator("#library-action-dialog").isVisible(),false);
    assert.equal(cli("library","list").length,1);
    await page.locator("#undo-count").click();
    await undo.click();
    await page.getByRole("button",{name:"Delete",exact:true}).click();
    await undo.waitFor({state:"attached"});
    await page.locator("#routine-status").filter({hasText:"Managed document deleted."}).waitFor({timeout:45000});
    assert.equal(cli("library","list").length,0);
    // Adding a second collection exposes the selector and binds all views
    // to an explicit URL scope. No existing reference data is retargeted.
    await page.locator('#dashboard-nav [data-panel="settings-page"]').click();
    await settingsTab(page,"Collections");
    await page.locator("#collection-create-name").fill("Biology");
    await page.locator("#collection-create button").click();
    await page.locator("#current-collection").filter({hasText:"Biology"}).waitFor();
    const biology=new URLSearchParams(new URL(page.url()).hash.slice(1)).get("collection");
    assert.match(biology,/^[0-9a-f-]{36}$/);
    assert.equal(new URLSearchParams(new URL(page.url()).hash.slice(1)).get("collection"),biology);
    await page.getByRole("button",{name:"Capture",exact:true}).click();
    await page.locator("#content").fill("Biology-only fixture");
    await page.locator("#handling").selectOption("retain");
    await page.getByRole("button",{name:"Save to library",exact:true}).click();
    await page.locator("#capture-feedback").filter({hasText:"Saved to library"}).waitFor();
    await page.locator("#status").getByRole("button",{name:/Saved to library.*Open in Library/}).click();
    await page.locator("#library-results .rendered-markdown").filter({hasText:"Biology-only fixture"}).waitFor();
    assert.equal(cli("--collection",biology,"library","list").length,1);
    assert.equal(cli("--collection","reference","library","list").length,0);
    const countPattern=`**/collections/${biology}/navigation-counts`;
    await page.route(countPattern,route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({library:12400,staging:0})}));
    try{
      await page.locator("#library-nav-count").filter({hasText:"12.4k"}).waitFor();
      assert.equal(await page.locator("#library-nav-count").getAttribute("title"),"12,400 active documents");
    }finally{await page.unroute(countPattern);}
    await page.locator("#library-nav-count").filter({hasText:/^1$/}).waitFor();
    // The capture producer intentionally escapes supplied plain text.
    // Use a real Markdown document to qualify formatting in the preview.
    const markdownFixture=path.join(root,"preview.md");
    fs.writeFileSync(markdownFixture,"---\ntitle: Markdown preview fixture\n---\n\n**Bold evidence** and *emphasis*.\n\n- First item\n- Second item\n\n> Quoted source\n\n<script>preview_marker()</script>\n\n![Remote image](https://example.invalid/preview.png)\n");
    cli("--collection",biology,"add",markdownFixture,"--profile","document","--tag","markdown-preview-test");
    const markdownBatch=cli("--collection",biology,"index","prepare","--model","codex","--tag","markdown-preview-test","--max-documents","1");
    assert.equal(markdownBatch.payload.documents.length,1);
    fs.writeFileSync(responseFile,JSON.stringify({response:{new_topics:[
      {path:"markdown-evidence",label:"Markdown evidence",description:"Fixture scope",aliases:[]}],
      documents:markdownBatch.payload.documents.map(d=>({version_id:d.version_id,topics:["markdown-evidence"],summary:"Synthetic Markdown summary."}))},
      input_tokens:10,output_tokens:10,cost:null}));
    assert.equal(cli("--collection",biology,"index","complete",markdownBatch.batch.id,"--expect-installation",markdownBatch.installation_id,
      "--response",responseFile).state,"succeeded");
    cli("--collection",biology,"index","publish");
    await page.locator('#dashboard-nav [data-panel="index-page"]').click();
    await page.locator('[data-index-tab="index-review-view"]').click();
    const rendered=page.locator("#semantic-review-documents .rendered-markdown");
    await rendered.locator("strong").filter({hasText:"Bold evidence"}).waitFor();
    await rendered.locator("em").filter({hasText:"emphasis"}).waitFor();
    assert.equal(await rendered.locator("li").count(),2);
    assert.equal(await rendered.locator("blockquote").count(),1);
    assert.equal(await rendered.locator("script,img").count(),0);
    assert.ok((await rendered.textContent()).includes("<script>preview_marker()</script>"));
    assert.ok(!(await rendered.textContent()).includes("docsrc_source_id"));
    // Real batch deletion: only selected filtered sources, one confirmation,
    // with the existing accepted versions and unrelated library rows retained.
    const batchFiles=["First","Second"].map(name=>{
      const file=path.join(root,"batch-"+name.toLowerCase()+".md");
      fs.writeFileSync(file,"---\ntitle: Batch "+name+" fixture\n---\n\nSynthetic "+name+" batch document.\n");
      cli("--collection",biology,"add",file,"--profile","document","--tag",
        name==="First"?"batch-delete-fixture/region/europe/hungary":"batch-delete-fixture/region/asia/japan");
      return file;
    });
    assert.equal(cli("--collection",biology,"library","list").length,4);
    await page.getByRole("button",{name:"Library",exact:true}).click();
    await page.locator("#library-page .reader-heading select").selectOption("feed");
    // The tag browser uses the same real scoped catalog and source cards.
    await page.locator('[data-library-tab="tags"]').click();
    const tagTree=page.locator("#library-tag-tree");
    const tagPath="batch-delete-fixture/region/europe/hungary";
    await tagTree.getByRole("button",{name:"Select tag batch-delete-fixture",exact:true}).waitFor();
    const parentTag=tagTree.getByRole("button",{name:"Select tag batch-delete-fixture",exact:true});
    const leafTag=tagTree.getByRole("button",{name:"Select tag "+tagPath,exact:true});
    await leafTag.waitFor();
    assert.equal(await parentTag.locator(".library-tag-count").textContent(),"2");
    assert.equal(await leafTag.locator(".library-tag-count").textContent(),"1");
    assert.equal(await parentTag.locator(".library-tag-count").getAttribute("title"),"2 documents including descendants");
    assert.equal(await tagTree.getByRole("button",{name:/^Expand /}).count(),0);
    await page.locator("#library-tag-origin").selectOption("semantic");
    await tagTree.getByRole("button",{name:"Select tag batch-delete-fixture",exact:true}).waitFor({state:"detached"});
    await page.locator("#library-all-tags .library-tag-count").filter({hasText:/^0$/}).waitFor();
    await page.locator('[data-library-tab="sources"]').click();
    await page.locator("#library-filter-toggle").click();
    await page.locator("#library-source-tag-origin").selectOption("semantic");
    await page.locator("#library-results").filter({hasText:"No matching saved documents."}).waitFor();
    await page.locator("#library-source-tag-origin").selectOption("all");
    await page.locator("#library-results>section").filter({hasText:"Batch First fixture"}).waitFor();
    await page.locator('[data-library-tab="tags"]').click();
    await page.locator("#library-tag-origin").selectOption("manual");
    await tagTree.getByRole("button",{name:"Select tag "+tagPath,exact:true}).waitFor();
    await page.locator("#library-tag-search").fill("hungary");
    await tagTree.getByRole("button",{name:"Select tag "+tagPath,exact:true}).waitFor();
    assert.equal(await tagTree.getByRole("button",{name:/Select tag .*japan$/}).count(),0);
    assert.equal(await parentTag.locator(".library-tag-count").textContent(),"2");
    await tagTree.getByRole("button",{name:"Select tag "+tagPath,exact:true}).click();
    await page.locator("#library-results>section").filter({hasText:"Batch First fixture"}).waitFor();
    assert.equal(await page.locator("#library-results>section").count(),1);
    await tagTree.getByRole("button",{name:"Select tag batch-delete-fixture",exact:true}).click();
    await page.locator("#library-results>section").filter({hasText:"Batch Second fixture"}).waitFor();
    assert.equal(await page.locator("#library-results>section").count(),2);
    await page.locator("#library-tag-search").fill("nonexistent-tag");
    await page.locator("#library-tag-status").filter({hasText:"No matching tags."}).waitFor();
    await page.locator("#library-tag-search").fill("");
    await tagTree.getByRole("checkbox",{name:"Select branch batch-delete-fixture",exact:true}).check();
    assert.equal(await tagTree.getByRole("checkbox",{name:"Select branch "+tagPath,exact:true}).isChecked(),true);
    await page.locator("#library-tag-destination").fill("updated-batch-fixture");
    await page.getByRole("button",{name:"Update selected tag",exact:true}).click();
    const tagConfirm=page.locator("#library-tag-browser #library-tag-confirmation");
    const tagUpdateUndo=page.locator('#undo-actions .undo-action[aria-label="Updating selected tag branch"]').locator("button");
    await tagUpdateUndo.waitFor({state:"attached"});
    await page.locator("#undo-count").click();
    await tagUpdateUndo.click();
    await tagTree.getByRole("checkbox",{name:"Select branch batch-delete-fixture",exact:true}).check();
    await page.locator("#library-tag-destination").fill("updated-batch-fixture");
    await page.getByRole("button",{name:"Update selected tag",exact:true}).click();
    await tagUpdateUndo.waitFor({state:"attached"});
    await tagConfirm.getByText(/Updated .* tag paths\. No documents deleted\./).waitFor({timeout:45000});
    await tagTree.getByRole("button",{name:"Select tag updated-batch-fixture/region/europe/hungary",exact:true}).waitFor();
    await tagTree.getByRole("checkbox",{name:"Select branch updated-batch-fixture/region/asia",exact:true}).check();
    await page.getByRole("button",{name:"Delete selected tags",exact:true}).click();
    await page.locator('#undo-actions .undo-action[aria-label="Deleting selected tag branches"]').locator("button").waitFor({state:"attached"});
    await page.locator("#routine-status").filter({hasText:"Deleted 1 tag paths. No documents deleted."}).waitFor({timeout:45000});
    assert.equal(await tagTree.getByRole("button",{name:"Select tag updated-batch-fixture/region/asia/japan",exact:true}).count(),0);
    assert.equal(await tagTree.getByRole("button",{name:"Select tag updated-batch-fixture",exact:true}).locator(".library-tag-count").textContent(),"1");
    assert.equal(cli("--collection",biology,"library","list").length,4);
    await page.locator('[data-library-tab="sources"]').click();
    const libraryFilters=page.locator("#library-filter-options");
    if(await libraryFilters.isHidden())await page.locator("#library-filter-toggle").click();
    await page.locator("#library-keyword").fill("batch");
    await page.locator("#library-filters").getByRole("button",{name:"Search",exact:true}).click();
    await page.locator("#library-results>section").filter({hasText:"Batch First fixture"}).waitFor();
    await page.locator("#library-results>section").filter({hasText:"Batch Second fixture"}).waitFor();
    assert.equal(await page.locator("#library-page .reader-heading").getByRole("button",{name:"Select",exact:true}).count(),0);
    await page.getByLabel("Select loaded documents",{exact:true}).check();
    assert.equal(await page.locator("#library-selected-count").textContent(),"2 selected");
    await page.getByRole("button",{name:"Reindex selected",exact:true}).click();
    await page.locator("#library-reindex-dialog").waitFor({state:"visible"});
    assert.match(await page.locator("#library-reindex-scope").textContent(),/2 selected/);
    await page.locator("#library-reindex-cancel").click();
    await page.locator("#library-reindex-dialog").waitFor({state:"hidden"});
    assert.equal(await page.locator("#library-selected-count").textContent(),"2 selected");
    await page.getByRole("button",{name:"Delete selected",exact:true}).click();
    const batchUndo=page.locator('#undo-actions .undo-action[aria-label="Deleting 2 documents"]').locator("button");
    await batchUndo.waitFor({state:"attached"});
    assert.equal(cli("--collection",biology,"library","list").length,4);
    await page.locator("#undo-count").click();
    await batchUndo.click();
    await page.getByLabel("Select loaded documents",{exact:true}).check();
    await page.getByRole("button",{name:"Delete selected",exact:true}).click();
    await batchUndo.waitFor({state:"attached"});
    await page.locator("#routine-status").filter({hasText:"Deleted 2 of 2 selected documents."}).waitFor({timeout:45000});
    await page.locator("#library-results").filter({hasText:"No matching saved documents."}).waitFor();
    assert.equal(cli("--collection",biology,"library","list").length,2);
    assert.ok(batchFiles.every(file=>fs.existsSync(file)));
    await page.locator("#library-keyword").fill("");
    await page.locator("#current-collection").click();
    await page.locator("#current-collection").filter({hasText:"reference"}).waitFor();
    await page.getByRole("button",{name:"Library",exact:true}).click();
    await page.locator("#library-results").filter({hasText:"No matching saved documents."}).waitFor();
    await page.locator('[data-library-tab="tags"]').click();
    await page.locator("#library-tag-status").filter({hasText:"No assigned tags yet."}).waitFor();
    assert.equal(await page.locator("#library-tag-tree").getByRole("button").count(),0);
    await page.locator('[data-library-tab="sources"]').click();
    await page.locator("#library-page .reader-heading select").selectOption("feed");
    // Synthetic retained-timeline summary tests the inbox without opening
    // each review or making a provider request. Core HTTP tests cover the
    // real verified evidence read and authorization.
    const stagingPattern=/\/collections\/reference\/staging\?/;
    const tweetText="Already retained tweet <script>fixture()</script>\n"+("A line of retained evidence.\n".repeat(160));
    const preview={author:"Fixture Writer",handle:"fixture",published_at:"2026-01-01T12:00:00Z",
      text:tweetText,url:"https://x.com/fixture/status/42",truncated:false,has_media:true,media_mode:"none",include_thread:false,
      reply_to:{id:"40",handle:"parent",url:"https://x.com/parent/status/40"},
      quote:{author:"Other Writer",handle:"other",published_at:"2026-01-01T11:00:00Z",
        text:"Quoted fixture post",url:"https://x.com/other/status/41",truncated:false,has_media:false}};
    let tweetSaved=false;
    const savedSource="b".repeat(32),savedVersion="c".repeat(32);
    const earlierVersion="7".repeat(32);
    const threadNodes=[["blockquote",[["p",["Original parent from another author"]]]],["p",["Author's deep reply"]]];
    const savedRow={source_id:savedSource,version_id:savedVersion,kind:"tweet",version_count:1,
      metadata:{title:"Saved thread",authors:["@fixture"],source_url:preview.url,tags:[]},coverage:"partial",
      accepted_at:"2026-01-01T12:00:00Z",preview:{nodes:threadNodes,truncated:false}};
    const librarySearchPattern="**/collections/reference/library/search";
    const suggestionsPattern="**/collections/reference/library/suggestions";
    await page.route(suggestionsPattern,route=>route.fulfill({json:{authors:["Fixture Writer","Fixture Writer"],
      author_aliases:{"Fixture Writer":["Former byline","Alternate profile"]},
      tags:["economics","economics/credit"],kinds:["tweet","document","book"],file_types:[".pdf",".txt"]}}));
    const longRow={...savedRow,kind:"document",source_id:"f".repeat(32),metadata:{...savedRow.metadata,title:"Long fixture document"},
      preview:{nodes:Array.from({length:140},(_,n)=>["p",["Paragraph "+n+" "+("Long evidence. ".repeat(12))]]),truncated:false}};
    const secondRow={...savedRow,source_id:"1".repeat(32),metadata:{...savedRow.metadata,title:"Automatically appended fixture"}};
    const libraryOffsets=[],libraryQueries=[];
    const versionsPattern="**/collections/reference/library/"+savedSource+"/versions";
    const versionPreviewPattern=versionsPattern+"/"+savedVersion+"/preview";
    const earlierPreviewPattern=versionsPattern+"/"+earlierVersion+"/preview";
    const savedImages=["thread.png","chart.png","photo.png"].map(name=>({role:"media",name}));
    const earlierImage={role:"media",name:"earlier.png"};
    const savedPreview={...savedRow.preview,images:savedImages};
    await page.route(librarySearchPattern,route=>{
      const query=route.request().postDataJSON();
      assert.equal(query.dashboard_previews,true);libraryOffsets.push(query.offset);libraryQueries.push(query.query);
      return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(query.offset?
        {items:[secondRow],next_offset:null,unindexed:0}:
        {items:[{...savedRow,preview:savedPreview},{...savedRow,source_id:"d".repeat(32),version_count:2,metadata:{...savedRow.metadata,title:"Older versions"}},{...savedRow,kind:"book",source_id:"e".repeat(32),metadata:{...savedRow.metadata,title:"Fixture book"}},longRow],next_offset:25,unindexed:0})});
    });
    await page.route(versionsPattern,route=>route.fulfill({status:200,contentType:"application/json",
      body:JSON.stringify({items:[{...savedRow,is_current:true},{...savedRow,version_id:earlierVersion,is_current:false}]})}));
    await page.route(versionPreviewPattern,route=>route.fulfill({status:200,contentType:"application/json",
      body:JSON.stringify(savedPreview)}));
    await page.route(earlierPreviewPattern,route=>route.fulfill({json:{...savedRow.preview,images:[earlierImage]}}));
    const disabledAssessment={reason:"classifier_disabled",policy:{archive:"all_relevant"},proposed:null,outcome:"review",
      effective:{relevance:{label:"uncertain",confidence:0},archival_value:{label:"uncertain",confidence:0},time_sensitivity:{label:"uncertain",confidence:0}}};
    const tweetDetailPattern="**/collections/reference/staging/"+"a".repeat(32);
    const imageId="3".repeat(64),readyImageId="4".repeat(64);
    const imagePattern=tweetDetailPattern+"/image";
    const imageGetPattern=new RegExp("/collections/reference/staging/"+"a".repeat(32)+"/image\\?");
    const pixels=Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l/QAAAAASUVORK5CYII=","base64");
    const largeImage=Buffer.from(await page.evaluate(()=>{
      const canvas=document.createElement("canvas");canvas.width=800;canvas.height=600;
      const context=canvas.getContext("2d");context.fillStyle="#8757ac";context.fillRect(0,0,800,600);
      return canvas.toDataURL().split(",")[1];
    }),"base64");
    const libraryImagePattern=new RegExp("/collections/reference/library/"+savedSource+"/versions/("+savedVersion+"|"+earlierVersion+")/image\\?");
    await page.route(libraryImagePattern,route=>{
      const url=new URL(route.request().url());
      const historical=url.pathname.includes(earlierVersion);
      const expected=historical?[earlierImage]:savedImages;
      assert.deepEqual(Object.fromEntries(url.searchParams),expected.find(image=>image.name===url.searchParams.get("name")));
      return route.fulfill({contentType:"image/png",body:historical?pixels:largeImage});
    });
    let imagePosts=0;
    await page.route(imagePattern,route=>{
      assert.equal(route.request().method(),"POST");
      assert.deepEqual(route.request().postDataJSON(),{revision:1,image:imageId});
      imagePosts++;
      return route.fulfill({json:{ready:true}});
    });
    await page.route(imageGetPattern,route=>{
      const id=new URL(route.request().url()).searchParams.get("image");
      assert.ok(id===readyImageId||id===imageId&&imagePosts===1);
      return route.fulfill({status:200,contentType:"image/png",body:pixels});
    });
    let detailCalls=0;
    await page.route(tweetDetailPattern,route=>route.fulfill({status:200,contentType:"application/json",
      body:JSON.stringify({candidate_id:"a".repeat(32),state:"inbox",retrieval:"unacquired",revision:++detailCalls===1?2:1,
        auto_acquire:false,input:{locator:preview.url,profile:"tweet"},tweet_preview:preview,
        images:[{id:readyImageId,output:null,ready:true},{id:imageId,output:null,ready:imagePosts>0}],
        classifications:[Object.fromEntries(Object.entries(disabledAssessment).reverse())]})}));
    const parentPattern="**/collections/reference/staging/"+"a".repeat(32)+"/reply-context";
    let parentCalls=0;
    await page.route(parentPattern,route=>{
      parentCalls++;assert.equal(route.request().postDataJSON().revision,1);
      return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({retained:false,
        post:{author:"Parent Writer",handle:"parent",published_at:"2026-01-01T10:00:00Z",
          text:"Immediate parent only",url:"https://x.com/parent/status/40",truncated:false,has_media:false}})});
    });
    const missingId="9".repeat(32),missingPattern="**/collections/reference/staging/"+missingId;
    const missingPreview={...preview,author:"Missing Context Writer",handle:"missing",url:"https://x.com/missing/status/99",is_reply:true,has_media:false,reply_to:undefined,quote:undefined};
    const actualAssessment={...disabledAssessment,policy:{archive:"none",delivery_enabled:false},reason:null,proposed:{relevance:{label:"relevant",confidence:.95}},effective:{relevance:{label:"relevant",confidence:.95}},rationale:"Synthetic contextual assessment."};
    const missingItem={candidate_id:missingId,state:"inbox",retrieval:"unacquired",revision:1,auto_acquire:false,
      input:{locator:missingPreview.url,profile:"tweet"},tweet_preview:missingPreview,classifications:[actualAssessment]};
    let missingCalls=0;
    let forwarded=false,forwardFailed=false;
    function currentMissing(){
      return forwarded?{...missingItem,revision:4,retrieval:"none",state:"forwarded"}:
        forwardFailed?{...missingItem,revision:2,retrieval:"uncertain"}:missingItem;
    }
    await page.route(missingPattern,route=>route.fulfill({json:currentMissing()}));
    const forwardPattern=missingPattern+"/actions";
    await page.route(forwardPattern,route=>{
      const action=route.request().postDataJSON();
      assert.equal(action.action,"deliver");assert.equal(action.revision,forwardFailed?2:1);
      assert.equal(action.allow_hosted_vision,false);
      assert.ok(!action.labels||Object.keys(action.labels).length===0);
      if(!forwardFailed){
        forwardFailed=true;
        return route.fulfill({status:500,json:{detail:"Internal service error (error fixture). See Operations or the service log."}});
      }
      forwarded=true;
      return route.fulfill({json:{status:"delivery_approved",revision:4,matched_subscriptions:1,items:[]}});
    });
    const missingParentPattern=missingPattern+"/reply-context";
    await page.route(missingParentPattern,route=>{missingCalls++;return route.fulfill({json:{post:null,retained:false}});});
    const tweetActionPattern="**/collections/reference/staging/"+"a".repeat(32)+"/actions";
    await page.route(tweetActionPattern,route=>{
      assert.equal(route.request().postDataJSON().action,"archive_only");
      assert.equal(route.request().postDataJSON().media,"none");
      tweetSaved=true;
      return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({status:"promoted",revision:3,
        outputs:[{source_id:savedSource,version_id:savedVersion}]})});
    });
    await page.route(stagingPattern,route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({
      items:tweetSaved?[]:[{candidate_id:"a".repeat(32),state:"inbox",retrieval:"unacquired",revision:1,auto_acquire:false,
        input:{locator:preview.url,profile:"tweet"},tweet_preview:preview,classifications:[disabledAssessment]},...(forwarded?[]:[currentMissing()])],
      capacity:{items:tweetSaved?0:1,max_items:1000,bytes:1024,max_bytes:1048576,overflow_policy:"oldest-first"},next_offset:null})}));
    try{
      await page.locator('#dashboard-nav [data-panel="staging-page"]').click();
      await page.locator("#staging-page .reader-heading select").selectOption("feed");
      const tweet=page.locator('#results .stage-card[data-candidate="'+"a".repeat(32)+'"]');
      // An inconsistent detail response followed by an unchanged summary
      // must offer a retry, not leave an inert or endlessly refreshing card.
      const retrySource=tweet.getByRole("button",{name:"Retry document",exact:true});
      await retrySource.waitFor();
      assert.match(await tweet.innerText(),/Candidate details still differ/);
      assert.equal(detailCalls,1);
      await retrySource.click();
      await tweet.getByRole("button",{name:"Save",exact:true}).waitFor();
      assert.equal(detailCalls,2);
      await tweet.locator(".staged-tweet-preview > div .staged-tweet-text").waitFor();
      assert.ok(tweetText.startsWith(await tweet.locator(".staged-tweet-preview > div .staged-tweet-text").textContent()));
      assert.equal(await tweet.locator(".staged-quote-context .staged-tweet-text").textContent(),"Quoted fixture post");
      await tweet.locator(".staged-reply-context .staged-tweet-text").filter({hasText:"Immediate parent only"}).waitFor();
      assert.equal(parentCalls,1);
      assert.equal(await tweet.locator(".source-title .state-pill").textContent(),"Reply");
      assert.equal(await tweet.locator(".stage-classification").innerText(),"Not classified · Admission classifier was disabled for this collection");
      assert.equal(await tweet.locator(".assessment-dimension").count(),0);
      const missing=page.locator("#results .stage-card").filter({hasText:"Missing Context Writer"});
      await waitUntil(()=>missingCalls===1,"missing-parent lookup");
      assert.equal(await missing.locator(".staged-reply-context").isVisible(),false);
      assert.equal(await missing.locator(".source-title .state-pill").textContent(),"Reply");
      assert.deepEqual(await missing.locator(".assessment-label").allTextContents(),["Relevance","Archival value","Time sensitivity"]);
      assert.deepEqual(await missing.locator(".assessment-value").allTextContents(),["95%","Disabled","Disabled"]);
      assert.ok(await missing.locator(".stage-classification").evaluate(el=>el.previousElementSibling.classList.contains("stage-card-body")&&el.nextElementSibling.tagName==="FOOTER"));
      assert.equal(await missing.getByText("Replied-to post unavailable",{exact:true}).count(),0);
      assert.equal(await tweet.getByText("Tweet text available",{exact:true}).count(),0);
      await tweet.getByRole("button",{name:"Expand",exact:true}).click();
      for(const viewport of [{width:1280,height:900},{width:390,height:844}]){
        await page.setViewportSize(viewport);
        await tweet.evaluate(el=>window.scrollTo(0,el.getBoundingClientRect().top+window.scrollY+800));
        const discard=tweet.getByRole("button",{name:"Set aside",exact:true});
        const layout=await discard.evaluate(el=>{
          const rect=el.getBoundingClientRect(),card=el.closest(".stage-card").getBoundingClientRect();
          const collapse=el.closest(".stage-card").querySelector(".source-reading-toggle button");
          const collapseRect=collapse.getBoundingClientRect();
          return {canClick:el.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2)),
            canCollapse:collapse.contains(document.elementFromPoint(collapseRect.x+collapseRect.width/2,collapseRect.y+collapseRect.height/2)),
            remaining:card.bottom-innerHeight};
        });
        assert.ok(layout.remaining>100&&layout.canClick&&layout.canCollapse,JSON.stringify(layout));
      }
      await page.setViewportSize({width:1280,height:900});
      await tweet.locator(".stage-details summary").click();
      await tweet.getByRole("button",{name:"Discard",exact:true}).click();
      const discardUndo=page.locator('#undo-actions .undo-action[aria-label="Discarding 1 item"]').locator("button");
      await discardUndo.waitFor({state:"attached"});
      assert.equal(await tweet.isVisible(),false);
      assert.equal(tweetSaved,false);
      await page.locator("#undo-count").click();
      await discardUndo.click();
      await tweet.waitFor({state:"visible"});
      assert.equal(await tweet.locator("script").count(),0);
      await tweet.locator("footer").getByRole("button",{name:"Save",exact:true}).waitFor({state:"visible"});
      const cachedPreview=tweet.getByRole("img",{name:"Staged image 1",exact:true});
      await cachedPreview.scrollIntoViewIfNeeded();
      await waitUntil(()=>cachedPreview.evaluate(img=>img.complete&&img.naturalWidth===1),"already cached image");
      assert.equal(imagePosts,0);
      await tweet.getByRole("button",{name:"Load image 2",exact:true}).click();
      const loadedPreview=tweet.getByRole("img",{name:"Staged image 2",exact:true});
      await loadedPreview.scrollIntoViewIfNeeded();
      await waitUntil(()=>loadedPreview.evaluate(img=>img.complete&&img.naturalWidth===1),"image loaded on demand");
      assert.equal(imagePosts,1);
      assert.equal(await tweet.getByRole("button",{name:"Save + media",exact:true}).count(),1);
      assert.equal(await missing.getByRole("button",{name:"Save + media",exact:true}).count(),0);
      await missing.locator("footer").getByRole("button",{name:"Forward",exact:true}).click();
      const failure=missing.locator(".stage-action-feedback");
      await failure.getByText(/Acquisition was interrupted/).waitFor();
      assert.equal(await failure.getByRole("button",{name:"Inspect operations",exact:true}).isVisible(),true);
      assert.equal(await missing.locator("footer").getByRole("button",{name:"Forward",exact:true}).isDisabled(),true);
      assert.equal(await missing.getByRole("checkbox").isDisabled(),true);
      await failure.getByRole("button",{name:"Refresh item",exact:true}).click();
      await missing.locator("footer").getByRole("button",{name:"Forward",exact:true}).click();
      await missing.waitFor({state:"detached"});
      assert.equal(forwarded,true);
      await tweet.locator("footer").getByRole("button",{name:"Save & forward",exact:true}).waitFor({state:"visible"});
      assert.deepEqual((await tweet.locator("footer button").allTextContents()).map(label=>label.trim()),
        ["Save","Save + media","Forward","Save & forward","Set aside"]);
      assert.ok(!(await tweet.getByRole("button",{name:"Set aside",exact:true}).getAttribute("class")||"").includes("quiet"));
      assert.equal(await tweet.getByRole("button",{name:"Review "+"a".repeat(32),exact:true}).count(),0);
      await tweet.getByRole("checkbox").check();
      assert.equal(await page.getByRole("button",{name:"Save selected",exact:true}).isVisible(),true);
      assert.equal(await page.getByRole("button",{name:"Forward selected",exact:true}).isVisible(),true);
      await tweet.getByRole("button",{name:"Save",exact:true}).click();
      await tweet.waitFor({state:"detached"});
      assert.equal(tweetSaved,true);
      await page.locator("#activity").click();
      await page.locator("#activity-save").getByRole("button",{name:"Saved to library. · Open in Library",exact:true}).click();
      const inline=page.locator("#library-results>section").filter({hasText:"Saved thread"});
      await inline.locator(".rendered-markdown").filter({hasText:"Author's deep reply"}).waitFor();
      const savedPreviewImage=inline.getByRole("img",{name:"Saved image 1",exact:true});
      await savedPreviewImage.scrollIntoViewIfNeeded();
      await waitUntil(()=>savedPreviewImage.evaluate(img=>img.complete&&img.naturalWidth===800),"retained Library image");
      const thumbnail=await savedPreviewImage.boundingBox();
      const second=await inline.getByRole("img",{name:"Saved image 2",exact:true}).boundingBox();
      assert.ok(thumbnail.height<=110&&second.y===thumbnail.y&&second.x>thumbnail.x,"Large images render in one compact row");
      const openImage=inline.getByRole("button",{name:"Open saved image 1",exact:true});
      const viewer=page.getByRole("dialog",{name:"Image viewer",exact:true});
      await openImage.click();
      const enlarged=viewer.getByRole("img",{name:"Saved image 1",exact:true});
      await waitUntil(()=>enlarged.evaluate(img=>img.complete&&img.clientHeight>200),"enlarged image");
      await viewer.getByRole("button",{name:"Next image",exact:true}).click();
      await viewer.getByRole("img",{name:"Saved image 2",exact:true}).waitFor();
      await page.keyboard.press("ArrowLeft");
      await enlarged.waitFor();
      await page.keyboard.press("Escape");
      await viewer.waitFor({state:"hidden"});
      assert.ok(await openImage.evaluate(el=>el===document.activeElement),"Closing restores focus to the thumbnail");
      const desktop=page.viewportSize();
      await page.setViewportSize({width:390,height:740});
      try{
        const gallery=inline.locator(".source-images");
        assert.ok(await gallery.evaluate(el=>el.scrollWidth>el.clientWidth),"Images scroll sideways on a narrow screen");
        await openImage.click();
        const viewerBox=await viewer.boundingBox();
        assert.ok(viewerBox.x>=0&&viewerBox.x+viewerBox.width<=390&&viewerBox.height<=740);
        await viewer.getByRole("button",{name:"Close",exact:true}).click();
        await viewer.waitFor({state:"hidden"});
        await openImage.click();
        await page.mouse.click(3,3);
        await viewer.waitFor({state:"hidden"});
      }finally{await page.setViewportSize(desktop);}
      assert.equal(await inline.locator("blockquote").textContent(),"Original parent from another author");
      assert.equal(await inline.getByRole("button",{name:"Versions",exact:true}).count(),0);
      assert.equal(await page.locator("#library-results>section").filter({hasText:"Older versions"})
        .getByRole("button",{name:"Versions",exact:true}).count(),0);
      assert.equal(await inline.locator("footer").getByRole("button",{name:"Correct metadata",exact:true}).count(),1);
      const book=page.locator("#library-results>section").filter({hasText:"Fixture book"});
      await book.locator(".source-title").getByText("Book",{exact:true}).waitFor();
      assert.equal(await book.locator(".library-source-body").count(),0);
      const long=page.locator("#library-results>section").filter({hasText:"Long fixture document"});
      await long.getByRole("button",{name:"Expand",exact:true}).waitFor();
      assert.ok((await long.locator(".source-reading-clipped").textContent()).length<=1800);
      const beforeHeight=await long.boundingBox();
      await long.getByRole("button",{name:"Expand",exact:true}).click();
      assert.ok((await long.boundingBox()).height>beforeHeight.height*2);
      const libraryNav=page.getByRole("navigation",{name:"Dashboard sections"});
      const reopenLibrary=async()=>{
        await libraryNav.getByRole("button",{name:"Overview",exact:true}).click();
        await waitUntil(()=>page.evaluate(()=>dashboardVisit===null),"overview navigation");
        await libraryNav.getByRole("button",{name:"Library",exact:true}).click();
        await waitUntil(()=>page.evaluate(()=>dashboardVisit===null),"library navigation");
      };
      await long.evaluate(el=>window.scrollTo({top:window.scrollY+el.getBoundingClientRect().top+410,behavior:"instant"}));
      const withinExpanded=(await long.boundingBox()).y;
      await reopenLibrary();
      assert.equal(await long.getByRole("button",{name:"Collapse",exact:true}).count(),1);
      assert.ok(Math.abs((await long.boundingBox()).y-withinExpanded)<3,"an expanded document retains its reading position");
      await page.setViewportSize({width:390,height:740});
      try{
        await long.locator(".library-select input").check();
        const bulk=page.getByRole("group",{name:"Library batch selection"});
        for(const offset of [240,640]){
          await long.evaluate((el,offset)=>window.scrollTo(0,el.getBoundingClientRect().top+window.scrollY+offset),offset);
          assert.ok(await bulk.evaluate(el=>Math.abs(el.getBoundingClientRect().top)<1),
            "The Library batch toolbar stays at the top on mobile");
        }
        await bulk.getByRole("button",{name:"Clear selection",exact:true}).click();
      }finally{await page.setViewportSize(desktop);}
      await long.evaluate(el=>window.scrollTo(0,el.getBoundingClientRect().top+window.scrollY+900));
      const collapse=long.getByRole("button",{name:"Collapse",exact:true});
      const box=await collapse.boundingBox();
      assert.ok(box.y>=0&&box.y+box.height<=await page.evaluate(()=>innerHeight),"Collapse remains in viewport");
      await collapse.click();
      assert.equal(await long.getByRole("button",{name:"Expand",exact:true}).count(),1);
      // The sentinel appends the next page without displacing existing cards
      // or replacing the scrolled list.
      await page.locator("#library-sentinel").evaluate(el=>el.scrollIntoView({block:"end"}));
      const appended=page.getByRole("heading",{name:"Automatically appended fixture",exact:true});
      await appended.waitFor();
      await appended.evaluate(el=>el.scrollIntoView({block:"end",behavior:"instant"}));
      const appendedPosition=()=>appended.evaluate(el=>el.getBoundingClientRect().top-visibleViewportTop());
      const appendedTop=await appendedPosition();
      await reopenLibrary();
      await appended.waitFor();
      await waitUntil(async()=>Math.abs(await appendedPosition()-appendedTop)<3,"position in appended library results");
      assert.ok(libraryOffsets.includes(25));
      assert.equal(await inline.count(),1);
      assert.equal(await long.count(),1);
      assert.equal(await page.getByRole("button",{name:"Next documents",exact:true}).count(),0);
      await openQueueFilters(page,"library");
      const search=page.getByRole("combobox",{name:"Search library",exact:true});
      const options=page.getByRole("listbox",{name:"Library search suggestions"});
      await search.fill("Former byline");
      const author=options.getByRole("option",{name:/Fixture Writer.*Former byline.*Author/});
      await author.waitFor();
      assert.equal(await author.count(),1);
      const aliasRequest=page.waitForRequest(request=>request.url().endsWith("/library/search"));
      await search.press("ArrowDown");
      await search.press("Enter");
      assert.equal((await aliasRequest).postDataJSON().query,'from:"Fixture Writer"');
      assert.equal(await page.locator("#library-filter-options").isVisible(),true);
      await search.fill("pdf");
      await options.getByRole("option",{name:"PDF File format",exact:true}).click();
      await waitUntil(()=>libraryQueries.some(q=>q?.includes("type:file:.pdf")),"original file type filter");
      await search.fill("credit");
      const tagRequest=page.waitForRequest(request=>request.url().endsWith("/library/search"));
      await options.getByRole("option",{name:"economics/credit Tag",exact:true}).click();
      const combined=(await tagRequest).postDataJSON();
      assert.equal(combined.query,'from:"Fixture Writer" type:file:.pdf tag:economics/credit');
      await page.goBack();
      await page.getByRole("button",{name:"Remove tag filter: economics/credit",exact:true}).waitFor({state:"hidden"});
      await page.getByRole("button",{name:"Remove type filter: PDF",exact:true}).waitFor();
      await page.goForward();
      await page.getByRole("button",{name:"Remove tag filter: economics/credit",exact:true}).waitFor();
      const withdrawn=page.getByRole("group",{name:"Library views"}).getByRole("button",{name:"Withdrawn",exact:true});
      await withdrawn.click();
      assert.equal(await withdrawn.getAttribute("aria-pressed"),"true");
      assert.equal(await page.locator("#library-filters").isHidden(),true);
      assert.equal(new URLSearchParams(new URL(page.url()).hash.slice(1)).get("library"),"withdrawn");
      await page.getByRole("button",{name:"Documents",exact:true}).click();
      await inline.waitFor();
      await page.evaluate(({source,version})=>openCapturedDocument(source,version),{source:savedSource,version:earlierVersion});
      const historical=page.locator('#library-results>section[data-version-id="'+earlierVersion+'"]');
      await historical.getByText("Historical capture",{exact:true}).waitFor();
      const historicalImage=historical.getByRole("img",{name:"Saved image 1",exact:true});
      await historicalImage.scrollIntoViewIfNeeded();
      await waitUntil(()=>historicalImage.evaluate(img=>img.complete&&img.naturalWidth===1),"retained historical image");
      assert.match(await historicalImage.getAttribute("src"),/name=earlier\.png$/);
    }finally{
      for(const pattern of [stagingPattern,tweetDetailPattern,tweetActionPattern,parentPattern,imagePattern,imageGetPattern,librarySearchPattern,versionsPattern,versionPreviewPattern,earlierPreviewPattern,libraryImagePattern,suggestionsPattern,missingPattern,missingParentPattern,forwardPattern])
        await page.unroute(pattern);
    }
    const pubmedFile=path.join(root,"pubmed-panels.json");
    fs.writeFileSync(pubmedFile,JSON.stringify({kind:"pubmed",collection:"reference",settings:{query:"synthetic panel fixture"}}));
    cli("connectors","configure",pubmedFile);
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    await page.getByRole("tab",{name:"PubMed",exact:true}).click();
    const pubmedCard=page.locator('#connector-list > [data-connector-kind="pubmed"]');
    await assertConnectorPanels(pubmedCard);
    await assertConnectorFilters(pubmedCard,"searches");
    await assertConsumerDeliveryControls(page,cli,root,origin);
    if(!trusted) {
      await page.getByRole("button",{name:"Sign out",exact:true}).click();
      await page.getByLabel("Access token").waitFor();
    } else {
      assert.equal(await page.locator("#connect").isVisible(),false);
    }
    assert.deepEqual(errors,[]);
    console.log("Real Chromium dashboard capture/review/version/download/delete flow passed ("+(lan?"LAN HTTP":"loopback HTTP")+")");
  }finally {
    if(browser)await browser.close();
    if(service&&service.exitCode===null) {
      service.kill("SIGTERM");
      await new Promise(resolve=>{
        const timer=setTimeout(()=>{service.kill("SIGKILL");resolve();},5000);
        service.once("exit",()=>{clearTimeout(timer);resolve();});
      });
    }
    fs.rmSync(root,{recursive:true,force:true});
  }
})().catch(error=>{console.error("Dashboard integration fixture failed:",error.stack||error.message);process.exitCode=1;});
