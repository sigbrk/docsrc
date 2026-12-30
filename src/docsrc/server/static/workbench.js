// Navigation, search and reading controls. All mutations go through the existing
// dashboard handlers, including their scope, version and confirmation checks.
const desk=(()=>{
  const queues={}, mobile=matchMedia("(max-width:780px)");
  const el=(parent,tag,name,text="")=>{const node=append(parent,tag,text);node.className=name;return node;};
  const visible=node=>node&&!node.closest("[hidden],[inert]")&&node.getClientRects().length;
  const scoped=key=>"docsrc-desk:"+undoScope()+":"+key;
  function read(key,otherwise=null){
    try{return JSON.parse(localStorage.getItem(key))??otherwise;}catch{return otherwise;}
  }
  function write(key,value){
    try{localStorage.setItem(key,JSON.stringify(value));return true;}catch{return false;}
  }
  const preference=name=>read(scoped(name),"");
  const undoTimeoutStorage="docsrc-undo-seconds";
  const defaultUndoSeconds=30,minUndoSeconds=5,maxUndoSeconds=300;
  function undoSeconds(){
    const seconds=read(undoTimeoutStorage);
    return Number.isInteger(seconds)&&seconds>=minUndoSeconds&&seconds<=maxUndoSeconds?seconds:defaultUndoSeconds;
  }
  const shortcutStorage="docsrc-shortcuts";
  const shortcutActions={
    commands:["Navigate the site","c"],find:["Find a destination","f"],collections:["Switch collection","Shift+c"],search:["Search this page","/"],
    next:["Next item","ArrowDown"],previous:["Previous item","ArrowUp"],
    fullscreen:["Toggle fullscreen reader","Space","Enter"],exit:["Exit fullscreen or close navigation","Escape"],
    original:["Open original in a new tab","o"],select:["Select item","x"],save:["Save to Library","s"],
    forward:["Forward item","Shift+f"],setAside:["Set aside in Staging, discard from Set aside, or delete in Library","d"],
    restoreInbox:["Restore to Inbox from Set aside","i"],
    bookmark:["Toggle Library bookmark","b"],undo:["Undo latest available action","u"],help:["Show keyboard shortcuts","?"]
  };
  const defaults=()=>Object.fromEntries(Object.entries(shortcutActions).map(([action,[, ...keys]])=>[action,keys]));
  function loadShortcuts(){
    const saved=read(shortcutStorage),bindings=defaults();
    const assigned=new Set(),pending=[];
    for(const [action,keys] of Object.entries(bindings)){
      const stored=saved?.[action];
      keys.forEach((fallback,slot)=>{
        const key=Array.isArray(stored)?stored[slot]:undefined;
        // The old default used f to forward. Existing custom keys take
        // precedence over new defaults, including when Shift+f is in use.
        const legacyForward=action==="forward"&&key==="f"&&!Array.isArray(saved?.find);
        if(!legacyForward&&(key===null||typeof key==="string"&&key.length>0&&key.length<=60)){
          keys[slot]=key;
          if(key)assigned.add(key);
        }else pending.push({keys,slot,fallback});
      });
    }
    for(const {keys,slot,fallback} of pending){
      keys[slot]=assigned.has(fallback)?null:fallback;
      if(keys[slot])assigned.add(keys[slot]);
    }
    const all=Object.values(bindings).flat().filter(Boolean);
    return new Set(all).size===all.length?bindings:defaults();
  }
  let shortcutsByAction=loadShortcuts();
  const shortcutLabel=key=>key?.replaceAll("Arrow","").replace("Control+","Ctrl+")||"";
  function updateShortcutControl(control){
    const keys=shortcutsByAction[control.dataset.deskShortcut].filter(Boolean);
    if(keys.length)control.setAttribute("aria-keyshortcuts",keys.join(" "));
    else control.removeAttribute("aria-keyshortcuts");
    const hint=control.querySelector("kbd");
    if(hint){
      const label=shortcutLabel(keys[0]);
      if(hint.hasAttribute("data-key"))hint.dataset.key=label;
      else hint.textContent=label;
      hint.hidden=!keys.length;
    }
    const title=control.dataset.shortcutTitle;
    if(title)control.title=keys.length?title+" ("+keys.map(shortcutLabel).join(" / ")+")":title;
  }
  function shortcutControl(control,action,title){
    control.dataset.deskShortcut=action;
    if(title)control.dataset.shortcutTitle=title;
    updateShortcutControl(control);
    return control;
  }
  const recent=new Map();
  function dialog(title,kind=""){
    const panel=field("desk-dialog"),body=field("desk-content");
    field("desk-heading").textContent=title;panel.dataset.kind=kind;
    body.replaceChildren();
    if(!panel.open)DardaUI.openDialog(panel);
    return body;
  }
  function icon(parent,label,glyph,run){
    const control=button(parent,glyph,run,"quiet desk-icon");
    control.title=label;control.setAttribute("aria-label",label);return control;
  }
  function rail(value){
    field("dashboard").dataset.rail=String(value);
    const toggle=field("rail");
    toggle.textContent=value?"»":"«";toggle.setAttribute("aria-pressed",String(value));
    toggle.title=value?"Expand navigation":"Collapse navigation";
    toggle.setAttribute("aria-label",toggle.title);
  }
  let stored=null,saveEpoch=0;
  function localViews(){
    const pins=read(scoped("views"),[]);
    return Array.isArray(pins)?pins.filter(p=>typeof p?.name==="string"&&typeof p.hash==="string"&&
      new URLSearchParams(p.hash.slice(1)).get("collection")===selectedCollection):[];
  }
  function savedViews(){
    return [...(stored?.views||[]),...localViews().map(pin=>({...pin,local:true}))];
  }
  async function loadViews(){
    const scope=undoScope(),epoch=++saveEpoch;
    stored=null;renderPins();
    if(!selectedCollection)return;
    try{
      const data=await call("/api/v2/saved-searches");
      if(epoch===saveEpoch&&scope===undoScope()){stored=data;renderPins();}
    }catch{ /* The save dialog offers a retry if storage is unavailable. */ }
  }
  async function saveViews(views){
    const scope=undoScope(),epoch=++saveEpoch;
    const result=await call("/api/v2/saved-searches",{revision:stored.revision,views});
    if(epoch!==saveEpoch||scope!==undoScope())return;
    stored=result;renderPins();
  }
  function visit(pin){
    if(pin.hash===location.hash)return restoreDashboardRoute(new URLSearchParams(pin.hash.slice(1)));
    location.hash=pin.hash;
  }
  function renderPins(){
    const panel=field("pins"),pins=savedViews();panel.replaceChildren();panel.hidden=!pins.length;
    if(!pins.length)return;
    el(panel,"span","nav-group","Saved searches");
    for(const pin of pins){
      const row=el(panel,"div","desk-tools");
      const go=button(row,pin.name,()=>visit(pin),"desk-fill");go.title=pin.name;
      go.setAttribute("aria-pressed",String(viewHash()===pin.hash));
      icon(row,"Manage "+pin.name,"…",()=>pinView(pin));
    }
  }
  function viewHash(){
    const params=new URLSearchParams(location.hash.slice(1)),q=currentQueue();
    if(q)params.set(q.prefix+"-sort",q.stage?stageSort:librarySearch.sort||"");
    return "#"+params;
  }
  async function pinView(pin=null){
    const scope=undoScope(),hash=currentQueue()?.loaded?viewHash():null;
    if(!stored)await loadViews();
    if(scope!==undoScope())return;
    if(!stored)throw Error("Cannot load saved searches. Check the connection and retry.");
    const body=dialog(pin?"Manage saved search":"Save search");
    const form=append(body,"form","");
    const name=append(append(form,"label","Name "), "input","");
    name.required=true;name.maxLength=60;name.autocomplete="off";name.value=pin?.name||"";
    const params=new URLSearchParams((pin?.hash||hash||"").slice(1));
    quietText(body,params.get("library-query")||params.get("stage-query")||"Current view");
    const error=quietText(body,"");
    const apply=async action=>{
      if(scope!==undoScope())return;
      const value=name.value.trim();
      if(!value&&action!=="delete")return;
      const views=stored.views.slice();
      const index=views.indexOf(pin);
      const next={name:value,hash:action==="update"?hash:pin?.hash||hash};
      if(action!=="delete"&&views.some((p,i)=>p.name.toLowerCase()===value.toLowerCase()&&(i!==index||action==="copy"))){
        error.textContent="Choose a different search name.";return;
      }
      if(action==="delete"&&index>=0)views.splice(index,1);
      else if(action!=="delete"){
        if(!next.hash){error.textContent="Wait for the results to load.";return;}
        if(index<0||action==="copy")views.push(next);else views[index]=next;
      }
      try{
        if(index>=0||action!=="delete")await saveViews(views);
        if(scope!==undoScope())return;
        if(pin?.local&&action!=="copy")write(scoped("views"),localViews().filter(p=>p.name!==pin.name));
        renderPins();field("desk-dialog").close();
      }catch(exc){error.textContent=exc.message;}
    };
    const save=append(form,"button",pin&&!pin.local?"Rename":"Save search");save.className="primary";
    if(pin){
      if(hash&&hash!==pin.hash)button(form,"Update with current filters",()=>apply("update"));
      button(form,"Save a copy",()=>apply("copy"));
      button(form,"Delete search",()=>apply("delete"),"danger");
    }
    quietText(body,pin?.local?"This browser pin can be saved to the collection.":"Saved on the server for this collection. Changes to filters do not overwrite saved searches.");
    form.onsubmit=event=>{event.preventDefault();void apply("save");};
    name.focus();
  }
  const settingGroups=new Map();
  let group="General";
  function settingsView(name,navigate=true){
    group=settingGroups.has(name)?name:"General";
    if(navigate)rememberNavigation();
    for(const [label,{control,cards}] of settingGroups){
      control.setAttribute("aria-pressed",String(label===group));
      for(const card of cards)card.hidden=label!==group;
    }
    if(group==="Acquisition"&&activePage==="settings-page")void refreshVideoInventory(new Event("refresh"));
    if(group==="Storage"){void loadServerTransferStorage();void loadGitLibrary();}
    if(group==="Credentials")void loadProviderCredentials();
    if(group==="Collections")void loadCollectionSettings();
  }
  function undoSettings(){
    const card=document.createElement("section");card.className="card";
    append(card,"h4","Undo");
    quietText(card,"Applies to new actions in this browser.");
    const form=append(card,"form","");form.className="form-grid";
    const slider=DardaUI.choiceSlider(form,"Undo timeout",
      [...DardaUI.powersOfTwo(minUndoSeconds,maxUndoSeconds),10,15,defaultUndoSeconds,60,120],undoSeconds(),
      seconds=>seconds+" sec",seconds=>seconds+" seconds");
    const save=append(form,"button","Save undo timeout");save.type="submit";
    form.onsubmit=report(()=>{
      if(!write(undoTimeoutStorage,slider.read()))throw Error("Could not save the undo timeout in this browser.");
      announce("Undo timeout saved.");
    });
    return card;
  }
  function setupSettings(){
    const panel=field("settings-page"),grid=el(panel,"div","settings-grid card-grid");
    function add(name,...cards){
      for(const card of cards)grid.append(card);
      const control=button(field("settings-tabs"),name,()=>visitDashboardView(()=>settingsView(name)));
      settingGroups.set(name,{cards,control});
    }
    const card=id=>field(id).closest(".card");
    function jump(title,label,page,tab){
      const root=el(grid,"section","card");
      append(root,"h4",title);
      button(root,label,async()=>{
        await showPage(page,{tab});
        if(activePage!==page)return;
        const target=page==="consumers-page"?"delivery-retention":"connector-classifier";
        field(target).scrollIntoView({block:"start"});
      });
      return root;
    }
    add("General",undoSettings(),card("scheduled-poll-notifications"),card("settings-source-grouping"),card("author-signal-form"),card("gpt-subscription-form"));
    add("Appearance",field("appearance"));
    add("Shortcuts",shortcutSettings());
    const collections=card("settings-collections-title");
    add("Collections",collections);
    grid.after(collections);
    add("Acquisition",card("manual-media"),card("video-retention-form"),card("video-inventory"),card("tag-form"));
    add("Staging",card("staging-limits"));
    add("Classification",jump("Collection defaults and examples","Open admission classifier","connectors-page","overview"));
    add("Indexing",card("semantic-review-mode-form"));
    add("Delivery",jump("Retention and recovery","Open delivery settings","consumers-page"));
    add("Storage",field("git-library"),field("server-transfer-storage"),card("obsidian-routing"),field("settings"));
    add("Credentials",field("provider-keys"),field("provider-cookies"),field("settings-installation").parentElement);
    for(const id of ["settings-browser-preferences","settings-collection-preferences"])field(id).parentElement.remove();
    const index=[];
    for(const [name,{cards}] of settingGroups){
      for(const node of cards.flatMap(card=>[...card.querySelectorAll("h3,h4,label")])){
        const title=node.firstChild?.textContent.trim()||node.lastChild?.textContent.trim();
        if(title)index.push({label:title,detail:name,node});
      }
      index.push({label:name,detail:"Settings"});
    }
    const input=field("find-setting");
    function select(item){
      if(!item.node){void visitDashboardView(()=>settingsView(item.label));input.value="";return;}
      settingsView(item.detail);
      input.value="";
      const node=item.node?.querySelector("input,select,textarea,button")||item.node;
      if(node){node.scrollIntoView({block:"nearest"});node.focus({preventScroll:true});}
    }
    const matching=q=>index.filter(item=>(item.label+" "+item.detail).toLowerCase().includes(q.toLowerCase()));
    DardaUI.bindSearchSuggestions(input,field("setting-choices"),{suggest:matching,choose:select});
    input.addEventListener("keydown",event=>{
      if(event.key==="Enter"&&!event.defaultPrevented&&matching(input.value).length)select(matching(input.value)[0]);
    });
    settingsView(group,false);
  }
  // Use the same canonical vocabulary, chips and form handlers as the visual filters.
  function queuePage(prefix){return prefix==="stage"?"staging-page":"library-page";}
  const currentQueue=()=>activePage==="staging-page"?queues.stage:activePage==="library-page"?queues.library:null;
  const mobileReader=()=>mobile.matches||document.documentElement.clientWidth<960;
  function setupQueue(prefix){
    const page=field(queuePage(prefix)),stage=prefix==="stage",panel=field(stage?"results":"library-results");
    const sentinel=field(prefix+"-sentinel"),form=field(stage?"filters":"library-filters");
    const heading=el(page,"div","reader-heading");page.prepend(heading);
    heading.append(page.querySelector("h2"),page.querySelector(".dashboard-tabs"));
    page.classList.add("reader-page");
    const content=el(page,"div","workspace-content reader-content");
    content.append(...Array.from(page.children).slice(1,-1));
    new ResizeObserver(alignNotificationDock).observe(heading);
    const tools=el(heading,"div","desk-tools");
    const mode=append(tools,"select","");mode.setAttribute("aria-label","Reading layout");
    for(const layout of ["Split","List","Feed"])mode.add(new Option(layout,layout.toLowerCase()));
    const toolbar=field(prefix+"-filter-toggle").parentElement;
    const pin=icon(toolbar,"Save search","☆",()=>pinView());
    field(prefix+"-filter-toggle").after(pin);
    const search=field(prefix+"-keyword");
    search.title="Tab cycles suggestions or accepts a single match. Enter picks the highlight. Escape closes suggestions. Stack filters with Space. Click to edit. Select all to edit the full query. Use from:, -from:, tag:, type:, source:, sort:"+(stage?"":" site:, indexed:, origin:, has:, is:, since:, until:, added:");
    const container=el(panel.parentElement,"div","desk-split reading-queue");
    panel.before(container);
    const list=el(container,"div","desk-list");list.setAttribute("role","region");list.setAttribute("aria-label",stage?"Staging items":"Documents");
    const rows=el(list,"div","reader-rows"),selection=field(prefix+"-selection");
    rows.before(selection);list.append(sentinel);
    const grip=el(container,"div","desk-grip");
    grip.setAttribute("aria-label","List width");grip.setAttribute("aria-controls",panel.id);
    DardaUI.bindSplitPane(container,grip,"docsrc-"+prefix+"-width");
    const reader=el(container,"div","desk-reader"),bar=el(reader,"div","desk-bar");
    const count=el(bar,"span","reader-count muted");
    const space=el(bar,"span","desk-fill");
    const prev=shortcutControl(icon(bar,"Previous item","↑",()=>move(q,-1)),"previous","Previous item");
    const next=shortcutControl(icon(bar,"Next item","↓",()=>move(q,1)),"next","Next item");
    const info=button(bar,"",()=>details(q),"quiet");
    info.setAttribute("aria-label","Details");info.title="Details";
    el(info,"span","details-label","Details");el(info,"span","details-icon","ⓘ");
    const fullscreen=shortcutControl(button(bar,"",()=>toggleReader(q),"quiet desk-icon"),"fullscreen");
    reader.append(panel);
    const q=queues[prefix]={prefix,stage,page,panel,mode,tools,container,list,rows,selection,sentinel,reader,bar,heading,count,space,prev,next,info,fullscreen,
      items:[],key:null,full:false,loaded:false,positions:new Map(),rowCache:new WeakMap(),seen:new Set()};
    if(stage){
      bar.classList.add("reader-task-header");heading.classList.add("reader-task-header");
      q.progress=meter(bar,"Forwarding staged items",0,null);
      q.progress.classList.add("meter-strip");q.progress.hidden=true;
    }
    q.observer=new IntersectionObserver(records=>markSeen(q,records));
    document.addEventListener("visibilitychange",()=>{
      if(!document.hidden&&currentQueue()===q)observeUnread(q,q.items);
    });
    mode.onchange=()=>{
      write(scoped(prefix+"-layout"),mode.value);q.returnTo=null;q.full=false;layout(q);reveal(q);
    };
    list.addEventListener("scroll",()=>{
      if(list.scrollHeight-list.clientHeight-list.scrollTop<180)more(q);
    },{passive:true});
    DardaUI.bindReaderSwipe(panel,
      ()=>mobileReader()&&currentQueue()===q&&q.page.dataset.reading==="focus"?active(q)?.card:null,
      step=>move(q,step));
    panel.addEventListener("scroll",()=>rememberPosition(q),{passive:true});
    panel.addEventListener("focusin",event=>focusFeed(q,event));
    panel.addEventListener("pointerdown",event=>focusFeed(q,event));
    if(stage){
      const badge=(view,id)=>{
        const count=el(page.querySelector('[data-stage-view="'+view+'"]'),"span","nav-count");
        count.id=id;count.hidden=true;count.setAttribute("aria-hidden","true");
      };
      badge("inbox","queue-inbox");badge("filtered","queue-aside");
    }
    const sort=field(prefix+"-sort");
    sort.addEventListener("change",()=>rememberOrder(prefix));
    form.addEventListener("submit",()=>{q.full=false;});
  }
  function focusFeed(q,event){
    if(q.mode.value!=="feed")return;
    const item=q.items.find(entry=>entry.card.contains(event.target));
    if(item&&item.key!==q.key)choose(q,item,false);
  }
  // Follow the focal document only. Rendered text can contain links to
  // quoted posts, reply parents, attachments or unrelated sites.
  function originalLink(card){
    const item=card.documentItem||card.auditItem;
    if(!item)return null;
    for(const candidate of [item.tweet_preview?.url,item.metadata?.source_url,item.source_url,
        item.outputs?.[0]?.metadata?.source_url,item.input?.locator]){
      const url=typeof candidate==="string"&&captureURL(candidate);
      if(url)return link(document.createDocumentFragment(),url,url);
    }
    return null;
  }
  function details(q){
    const row=active(q)?.card;
    if(!row)return;
    const content=dialog("Document details");
    const item=row.documentItem||row.auditItem,meta=item?.metadata||item?.outputs?.[0]?.metadata||{};
    const url=originalLink(row)||item?.input?.locator;
    const published=meta.published_at||item?.tweet_preview?.published_at||item?.published_at||item?.date_key;
    const received=item?.received_at||item?.accepted_at||item?.created_at;
    const fields=[["Title",meta.title],["Author",meta.authors?.join(", ")],["Published",published&&dateStamp(published)],
      ["Received",received&&dateStamp(received)],["Type",item?.kind||item?.input?.kind],
      ["Coverage",item?.coverage],["Versions",item?.version_count],["Source",url],["State",item?.state]].filter(([,value])=>value);
    if(fields.length)detailList(content,fields);
    const evidence=row.querySelector(".stage-details");
    if(evidence){
      button(content,"Source details & evidence",()=>{
        field("desk-dialog").close();evidence.open=true;evidence.scrollIntoView({block:"nearest"});
      });
    }
    if(!fields.length&&!evidence)quietText(content,"No additional details for this entry.");
  }

  function more(q){
    if(!q.loaded||currentQueue()!==q||q.sentinel.hidden)return;
    return q.stage?loadMoreStage():loadMoreLibrary();
  }
  const active=q=>q?.items.find(row=>row.key===q.key);
  // Highlighting a row in List (including on phones) doesn't show the document.
  function observeUnread(q,entries){
    q.observer.disconnect();
    for(const entry of entries)if(entry.seenKey&&!entry.row.dataset.seen)q.observer.observe(entry.card);
  }
  function markSeen(q,records){
    if(document.hidden||currentQueue()!==q||!q.loaded)return;
    let changed=false;
    for(const {target,isIntersecting,intersectionRect} of records){
      if(!isIntersecting||!intersectionRect.height||!target.isConnected)continue;
      const entry=q.rowCache.get(target);
      if(!entry||!q.items.includes(entry))continue;
      q.observer.unobserve(target);
      entry.row.dataset.seen="true";
      if(!q.seen.has(entry.seenKey)){
        q.seen.add(entry.seenKey);changed=true;
      }
    }
    if(!changed)return;
    // Bound local history. Store opaque candidate/version IDs only.
    while(q.seen.size>10000)q.seen.delete(q.seen.values().next().value);
    write(scoped(q.prefix+"-seen"),[...q.seen]);
  }
  function listEntry(q,card){
    if(q.rowCache.has(card))return q.rowCache.get(card);
    const item=card.documentItem||card.auditItem||{},meta=item.metadata||item.outputs?.[0]?.metadata||{};
    const tweet=item.tweet_preview;
    const key=card.dataset.candidate||card.dataset.sourceId||card.dataset.scrollKey;
    const acquiredArticle=item.outputs?.[0]?.provenance?.producer==="native-x-article";
    const title=((acquiredArticle?meta.title:tweet?.article?.title)||(!tweet?.article&&!acquiredArticle&&tweet?.text?.trim())||meta.title||item.title||card.querySelector(".source-title h3")?.textContent||
      item.input?.locator||"Document").replace(/\s+/g," ").slice(0,220);
    const url=meta.source_url||item.input?.locator;
    let host="";
    try{host=new URL(url).hostname.replace(/^www\./,"");}catch{}
    const website=tweet?"X":host;
    const author=tweet?.handle?"@"+tweet.handle:meta.authors?.[0]||item.authors?.[0]||item.author_key;
    const byline=[website,author||item.kind||item.input?.kind].filter(Boolean);
    const row=document.createElement("div");row.className="desk-row";
    const check=card.querySelector(".stage-select input,.library-select input");
    let box;
    if(check){
      box=append(row,"input","");box.type="checkbox";box.setAttribute("aria-label","Select "+title);
      box.className="reader-checkbox";
      queueRanges[q.prefix].bind(box,check);
    }
    const seenKey=card.dataset.versionId||card.dataset.candidate||item.request_id;
    const entry={row,card,key,check,box,seenKey,title,byline:byline.join(" · ")};
    if(q.seen.has(seenKey))row.dataset.seen="true";
    const itemLabel=el(row,"div","desk-fill");
    const open=button(itemLabel,"",()=>choose(q,entry,true,true),"open-item desk-row-action");
    open.title=title;open.setAttribute("aria-label","Read "+title);
    append(open,"strong",title);
    const metaRow=el(itemLabel,"div","item-meta");
    const authorLine=append(metaRow,"small","");
    if(author){
      if(website)authorLine.append(website+" · ");
      documentFacet(authorLine,q.prefix,"author",author);
    }else authorLine.textContent=byline.join(" · ")||humanLabel(item.state||item.action||"Document");
    const captured=field(q.prefix+"-sort").value.startsWith("captured-");
    const publishedDate=!captured&&(meta.published_at||tweet?.published_at||item.published_at||item.date_key);
    const date=publishedDate||item.received_at||item.accepted_at||item.created_at||item.acted_at||meta.published_at;
    if(date){
      const dateLabel=append(metaRow,"small","");
      dateLabel.title=publishedDate?"Published":item.acted_at?"Action date":"Captured";
      const filterDate=!q.stage&&publishedDate?documentDate(item.date_key||publishedDate):"";
      documentFacet(dateLabel,q.prefix,"date",filterDate,dateStamp(date));
    }
    const heading=card.querySelector(".stage-card-heading");
    if(heading&&byline.length){
      const source=el(heading,"div","muted");
      const line=append(source,"small","");
      line.append(...[...authorLine.childNodes].map(node=>node.cloneNode(true)));
      if(date)line.append(" · ",dateStamp(date));
      heading.prepend(source);
    }
    q.rowCache.set(card,entry);return entry;
  }
  function rememberPosition(q){
    if(!q.loaded||!q.route||!q.key||currentQueue()!==q)return;
    const top=visibleViewportTop();
    // In Feed the visible document is independent of the split reader's selection.
    const feed=q.page.dataset.reading==="feed"&&window.scrollY>0?q.items.filter(({card})=>{
      const rect=card.getBoundingClientRect();
      return rect.height&&rect.bottom>top&&rect.top<window.innerHeight;
    }):[];
    const entry=feed[0]||active(q);
    if(!entry)return;
    q.positions.set(q.route,{key:entry.key,offset:q.panel.scrollTop,list:q.list.scrollTop,index:q.items.indexOf(entry),full:q.full,
      feedOffset:feed.length?entry.card.getBoundingClientRect().top-top:null,
      feedThrough:feed.length?q.items.indexOf(feed.at(-1)):null});
    if(q.positions.size>80)q.positions.delete(q.positions.keys().next().value);
  }
  function restoreFeedPosition(q,entry,position){
    // Staging cards initially have a short placeholder. Reapply the anchor
    // when its preview expands to the height it had when the view was saved.
    const pending=q.stage&&["queued","loading"].includes(stageCards.get(entry.key)?.state);
    q.feedRestore=pending?position:null;
    window.scrollTo({top:window.scrollY+entry.card.getBoundingClientRect().top-visibleViewportTop()-position.feedOffset,behavior:"instant"});
  }
  function captureReaderPosition(route){
    const q=currentQueue();
    if(q?.route!==route)return;
    if(q.resume||q.feedRestore)return q.resume||q.feedRestore;
    rememberPosition(q);
    return q.positions.get(route);
  }
  function restoreReaderPosition(route,position){
    currentQueue()?.positions.set(route,position);
  }
  function cancelFeedRestore(){
    const q=currentQueue();
    if(q)q.feedRestore=null;
  }
  function placeUndo(q){
    const controls=field("undo-controls");
    if(q?.loaded&&["focus","split"].includes(q.page.dataset.reading)){
      if(controls.parentElement!==q.bar)q.space.before(controls);
    }else if(q?.prefix==="library"&&q.page.dataset.reading!=="feed"&&!mobileReader()){
      if(controls.parentElement!==q.tools.parentElement)q.tools.before(controls);
    }else if(q?.prefix==="library"&&mobile.matches){
      // Feed headings scroll away. Keep the existing Undo group in the fixed navigation.
      const shortcuts=field("dashboard-shortcuts");
      if(controls.parentElement!==shortcuts)shortcuts.append(controls);
    }else if(mobile.matches){
      const menu=field("section-picker");
      if(controls.parentElement!==menu.parentElement)menu.before(controls);
    }else if(controls.parentElement!==field("undo-home"))field("undo-home").append(controls);
  }
  function stageSubject(card){
    if(!card)return;
    const {key,title,byline}=listEntry(queues.stage,card);
    return {key,title,byline,focus:queues.stage.full,state:card.documentItem.state};
  }
  // Advance immediately but leave the card intact until the server confirms.
  function nextStageItem(q,entry){
    return q.items.slice(q.items.indexOf(entry)+1).find(({key})=>!stageItemBusy(key));
  }
  function advanceStage(card,{forward=false}={}){
    const q=queues.stage,entry=listEntry(q,card);
    const subject=stageSubject(card);
    const view=q.page.dataset.reading;
    if(q===currentQueue()&&active(q)===entry&&(["focus","split"].includes(view)||forward&&view==="feed")){
      const next=nextStageItem(q,entry);
      if(next)choose(q,next,true);
      else if(forward&&!q.sentinel.hidden){q.forwardAdvance=entry.key;void more(q);}
    }
    return subject;
  }
  function cancelStageAdvance(key){
    if(queues.stage.forwardAdvance===key)queues.stage.forwardAdvance=null;
  }
  function libraryDeleteSubject(record){
    return {key:record.source_id,focus:queues.library.full,byline:record.metadata?.authors?.join(", ")};
  }
  function returnOnUndo(subject,page="staging-page"){
    const q=currentQueue();
    if(!subject||!q?.loaded||q.page.id!==page)return;
    if(q.stage&&!["all",subject.state].includes(stageView))return;
    // Navigation or a later Undo supersedes this one. Only a refresh after
    // confirmation may select the document, never a stale pre-move row.
    const pending={...subject,confirmed:false};
    q.returnTo=pending;
    return pending;
  }
  function layout(q){
    const special=!q.stage&&!["sources","bookmarks","notes"].includes(activeLibraryTab);
    const mode=special?"feed":q.mode.value;
    const split=mode==="split"&&!mobileReader();
    const full=!!active(q)&&q.full;
    const view=!q.items.length||mode==="feed"&&!full?"feed":full?"focus":split?"split":"list";
    q.page.dataset.reading=view;
    if(currentQueue()===q)placeUndo(q);
    q.tools.dataset.available=String(!special);
    DardaUI.setReaderFullscreen(q.fullscreen,full);
    q.bar.hidden=view==="feed";q.list.hidden=["feed","focus"].includes(view);
    q.reader.hidden=view==="list";q.container.dataset.layout=view;
    const items=view==="feed"?q.panel:q.rows;
    if(q.selection.nextElementSibling!==items)items.before(q.selection);
    if(q.stage){
      const postHeader=view==="feed"?active(q)?.card.querySelector(".stage-card-header.reader-task-header"):null;
      const header=postHeader||(view==="feed"||view==="list"?q.heading:q.bar);
      if(q.progress.parentElement!==header)header.append(q.progress);
    }
    if(view==="feed"){
      if(q.container.nextElementSibling!==q.sentinel)q.container.after(q.sentinel);
    }else if(q.sentinel.parentElement!==q.list)q.list.append(q.sentinel);
    const index=q.items.findIndex(item=>item.key===q.key);
    const total=Number(field(q.prefix+"-match-count").dataset.total)||q.items.length;
    q.count.textContent=formatNumber(index+1)+" / "+formatNumber(total);
    q.prev.disabled=index<=0;q.next.disabled=index===q.items.length-1&&q.sentinel.hidden;
    for(const entry of q.items){
      const current=entry.key===q.key;
      entry.card.classList.toggle("current-item",current);
      entry.row.setAttribute("aria-current",String(current));
      if(entry.box){
        entry.box.disabled=entry.check.disabled;entry.box.checked=entry.check.checked;
      }
      if(current||view==="feed")readingText(entry.card,view!=="feed");
    }
  }
  function readingText(card,full){
    for(const reader of card.querySelectorAll(".source-reading")){
      if(!reader.fullText||reader.classList.contains("expanded"))continue;
      if(full&&reader.clip.parentNode)reader.clip.replaceWith(reader.fullText);
      if(!full&&reader.fullText.parentNode)reader.fullText.replaceWith(reader.clip);
    }
  }
  function openItem(prefix,card){
    const q=queues[prefix];
    q.loaded=true;refresh(q);
    choose(q,q.items.find(item=>item.card===card),true,true);
  }
  function ready(card){
    const q=currentQueue();
    if(q?.feedRestore&&q.page.dataset.reading==="feed"&&q.route===location.hash){
      const position=q.feedRestore,entry=q.items.find(item=>item.key===position.key);
      if(entry?.card===card)queueMicrotask(()=>{
        if(currentQueue()===q&&q.feedRestore===position&&q.route===location.hash&&card.isConnected)
          restoreFeedPosition(q,entry,position);
      });
    }
    if(q&&active(q)?.card===card&&q.page.dataset.reading!=="feed"){
      readingText(card,true);
      if(q.restoreOffset){q.panel.scrollTop=q.restoreOffset;q.restoreOffset=0;}
    }
  }
  function reveal(q){
    const entry=active(q);if(!entry)return;
    if(q.page.dataset.reading==="feed"){entry.card.scrollIntoView({block:"start"});return;}
    if(q.list.hidden)return;
    const row=entry.row.getBoundingClientRect(),list=q.list.getBoundingClientRect();
    if(row.top<list.top)q.list.scrollTop+=row.top-list.top;
    else if(row.bottom>list.bottom)q.list.scrollTop+=row.bottom-list.bottom;
  }
  function choose(q,item,scroll=false,open=false){
    if(!item||!q.loaded)return;
    q.returnTo=null;q.forwardAdvance=null;
    const changed=q.key!==item.key;
    q.key=item.key;
    if(open&&(mobileReader()||q.mode.value==="list"))q.full=true;
    q.resume=null;
    if(changed){q.panel.scrollTop=0;q.restoreOffset=0;}
    layout(q);
    if(scroll)reveal(q);
    if(open&&q.full)q.fullscreen.focus({preventScroll:true});
    rememberPosition(q);
    if(item===q.items.at(-1)&&q.page.dataset.reading!=="feed")void more(q);
  }
  async function move(q,step){
    const i=q.items.indexOf(active(q));
    if(i<0)return;
    const focused=q.rows.contains(document.activeElement),key=q.key;
    if(step>0&&i===q.items.length-1)await more(q);
    if(currentQueue()!==q||q.key!==key)return;
    choose(q,q.items[q.items.indexOf(active(q))+step],true);
    if(focused)active(q)?.row.querySelector("button").focus({preventScroll:true});
  }
  function toggleReader(q){
    if(!q.full&&q.page.dataset.reading==="feed"&&!readable(q,active(q)?.card))
      choose(q,q.items.find(({card})=>readable(q,card)));
    q.returnTo=null;q.full=!q.full;layout(q);
    if(!q.full)reveal(q);
    rememberPosition(q);
    const target=q.reader.hidden?active(q)?.row.querySelector(".open-item"):q.fullscreen;
    if(visible(target))target.focus({preventScroll:true});
  }
  function refresh(q){
    if(!q?.loaded||currentQueue()!==q)return;
    const route=location.hash,changed=q.route!==route,old=active(q),pos=changed?q.positions.get(route):null;
    const index=pos?.index??q.items.indexOf(old);
    const entries=[...q.panel.children].filter(card=>card.matches(".library-card,.stage-card")&&!card.hasAttribute("data-undo-pending")).map(card=>listEntry(q,card));
    if(changed){queueRanges[q.prefix].reset();q.resume=null;q.feedRestore=null;q.forwardAdvance=null;q.returnTo=null;q.full=false;q.route=route;}
    const restored=q.returnTo?.confirmed&&entries.find(entry=>entry.key===q.returnTo.key&&(!q.stage||entry.card.documentItem?.state===q.returnTo.state));
    if(restored){
      if(!old&&q.returnTo.focus)q.full=true;
      q.resume=null;q.returnTo=null;
    }
    const desired=restored?.key||pos?.key||(changed?null:q.key);
    const item=entries.find(entry=>entry.key===desired)||entries[Math.max(0,Math.min(changed&&!pos?0:index,entries.length-1))];
    if(changed&&pos&&item?.key===pos.key)q.full=!!pos.full;
    if(!item)q.full=false;
    if(changed||entries.length!==q.items.length||entries.some((entry,i)=>entry!==q.items[i])){
      const atTop=q.list.scrollTop===0;
      const anchor=old?.row.isConnected?old.row.getBoundingClientRect().top:null;
      observeUnread(q,entries);
      // Reconcile by identity to retain focus, checkboxes and scroll while polling.
      for(const entry of q.items){
        if(!entry.card.isConnected||entry.card.hasAttribute("data-undo-pending")){
          entry.card.classList.remove("current-item");entry.row.remove();
        }
      }
      entries.forEach(({row},i)=>{if(q.rows.children[i]!==row)q.rows.insertBefore(row,q.rows.children[i]||null);});
      while(q.rows.children.length>entries.length)q.rows.lastElementChild.remove();
      if(!changed&&atTop)q.list.scrollTop=0;
      else if(!changed&&old&&entries.includes(old)&&anchor!=null)q.list.scrollTop+=old.row.getBoundingClientRect().top-anchor;
    }
    q.items=entries;q.key=item?.key;
    layout(q);
    if(changed||item!==old){
      const offset=pos&&pos.key===q.key?pos.offset:!changed&&old?.key===q.key?q.panel.scrollTop:0;
      q.restoreOffset=offset;q.panel.scrollTop=offset;
      if(changed)q.list.scrollTop=pos?.list||0;
      if(q.page.dataset.reading!=="feed"&&!(pos&&pos.key===q.key)&&old?.key!==q.key)reveal(q);
      if(changed&&pos&&pos.key===q.key&&pos.feedOffset!=null)restoreFeedPosition(q,item,pos);
      if(changed&&pos&&(pos.feedThrough??index)>=entries.length&&entries.length){
        q.resume=pos;
      }
    }
    if(q.resume){
      const found=entries.find(entry=>entry.key===q.resume.key);
      const hasMore=entries.length<=(q.resume.feedThrough??q.resume.index)&&!q.sentinel.hidden;
      // Even when the top row is present, the next page may be needed to
      // make the saved scroll offset reachable without clamping at the end.
      if(found&&!(q.resume.feedThrough!=null&&hasMore)){
        const pos=q.resume;q.resume=null;q.full=!!pos.full;
        choose(q,found,pos.feedOffset==null);q.restoreOffset=pos.offset;q.panel.scrollTop=pos.offset;
        if(pos.feedOffset!=null)restoreFeedPosition(q,found,pos);
      }else if(hasMore)void more(q);
      else q.resume=null;
    }
    if(q.forwardAdvance){
      const pending=active(q);
      if(pending?.key!==q.forwardAdvance)q.forwardAdvance=null;
      else{
        const next=nextStageItem(q,pending);
        if(next)choose(q,next,true);
        else if(!q.sentinel.hidden)void more(q);
      }
    }
  }
  let queued=false;
  function queueChanged(){
    if(queued)return;
    queued=true;queueMicrotask(()=>{queued=false;refresh(currentQueue());});
  }
  function rememberOrder(prefix){
    write(scoped(prefix+"-sort"),field(prefix+"-sort").value);
  }
  function loading(prefix,clear=false){
    const q=queues[prefix];
    if(!q||(!clear&&q.route===location.hash))return;
    rememberPosition(q);q.loaded=false;q.resume=null;
    if(clear){
      q.observer.disconnect();q.items=[];q.key=null;q.full=false;
      q.rows.replaceChildren();layout(q);
    }
    q.panel.setAttribute("aria-busy","true");
  }
  function loaded(prefix){
    const q=queues[prefix];q.loaded=true;q.panel.removeAttribute("aria-busy");
    if(q.route!==location.hash)renderPins();
    const hash=location.hash;
    if(currentQueue()===q&&new URLSearchParams(hash.slice(1)).has(prefix+"-query")){
      const name=(q.stage?"Staging":"Library")+" · "+(q.stage?stageApplied:librarySearch).query;
      recent.delete(hash);recent.set(hash,{name,hash});
      if(recent.size>6)recent.delete(recent.keys().next().value);
    }
    queueChanged();
  }
  function leave(){
    document.querySelector("dialog.source-inspector[open]")?.close();
    const q=currentQueue();if(q)rememberPosition(q);
  }
  function navigate(page){
    for(const q of Object.values(queues)){
      q.loaded=false;q.resume=null;q.feedRestore=null;q.forwardAdvance=null;q.route=null;
      if(q.page.id===page)q.panel.setAttribute("aria-busy","true");
    }
    placeUndo(currentQueue());
    renderPins();
    if(page==="settings-page")settingsView(group,false);
  }
  function collection(){
    lastSave=null;recent.clear();providers.clear();tableOrders.clear();
    field("settings-tabs").hidden=field("find-setting").hidden=false;
    setDirectory(preference("directory")||"table");
    settingsView("General",false);
    for(const q of Object.values(queues)){
      q.observer.disconnect();
      const ids=read(scoped(q.prefix+"-seen"),[]);
      q.seen=new Set(Array.isArray(ids)?ids:[]);
      q.mode.value=preference(q.prefix+"-layout")||"split";
      if(!q.mode.value)q.mode.value="split";
      q.positions.clear();q.items=[];q.rows.replaceChildren();q.key=null;q.panel.replaceChildren();
    }
    const sort=restoreRouteOption("library-sort",preference("library-sort"));
    librarySearch.sort=sort;
    stageSort=restoreRouteOption("stage-sort",preference("stage-sort"));
    void loadViews();activity();
    field("activity").hidden=!selectedCollection;
    if(!selectedCollection){
      field("settings-tabs").hidden=true;
      field("find-setting").hidden=true;
      rail(false);field("settings-page").hidden=false;
      settingsView("Collections",false);
    }
  }
  let activitySnapshot=null;
  // Keep the actionable destination for the last save without covering the
  // next document. Only retain the two identifiers needed to open it.
  let lastSave=null;
  function saved(message,outputs){
    lastSave={scope:undoScope(),message,outputs:(outputs||[]).map(({source_id,version_id})=>({source_id,version_id}))};
    announce(message);renderSave();
  }
  function renderSave(){
    const result=field("activity-save");
    if(!result||lastSave?.scope!==undoScope())return;
    savedNotice(lastSave.message,lastSave.outputs,result);
    result.onclick=event=>{if(event.target.closest("button"))field("desk-dialog").close();};
  }
  function activity(){
    const notices=[...progressNotices.values()].filter(n=>n.scope===undoScope());
    const pending=notices.filter(n=>["running","waiting"].includes(n.state));
    const running=pending.length;
    const strip=queues.stage?.progress;
    if(strip){
      const forwards=pending.filter(n=>n.stageForward);
      strip.hidden=!forwards.length;
      if(forwards.length){
        const total=forwards.every(n=>n.total!=null)?forwards.reduce((sum,n)=>sum+n.total,0):null;
        updateMeter(strip,forwards.reduce((sum,n)=>sum+n.value,0),total);
      }
    }
    const issues=activitySnapshot?.scope===undoScope()?activitySnapshot.issues:[];
    const trigger=field("activity");
    trigger.textContent="Activity"+(running?" · "+running:"")+(issues.length?" ! "+issues.length:"");
    trigger.classList.toggle("needs-attention",!!issues.length);
    const pane=field("desk-dialog");
    if(!pane.open||pane.dataset.kind!=="activity")return;
    const log=field("activity-log");if(!log)return;
    log.replaceChildren();
    for(const {heading,message,row,state,time} of notices){
      const line=el(log,"div","activity-line");
      append(line,"strong",heading.textContent);
      quietText(line,[humanLabel(state),message.textContent].filter(Boolean).join(" · "));
      line.append(time.cloneNode(true));
      const progress=row.querySelector("progress");
      if(progress&&!row.hidden)line.append(progress.cloneNode(true));
      if(row===progressNotices.get("reclassification")?.row&&stageClassificationResult?.processed&&
          !["running","pausing"].includes(state)){
        const runId=stageClassificationResult.id;
        button(line,"Reclassification results",()=>{pane.close();showClassificationResults(runId);},"quiet");
      }
    }
    if(!notices.length)quietText(log,"No current task notifications.");
  }
  async function activityView(){
    const scope=undoScope(),body=dialog("Activity","activity");
    const alerts=el(body,"div","activity-alerts");
    function showAlerts(issues){
      alerts.replaceChildren();
      for(const issue of issues){
        const line=el(alerts,"div","activity-line");
        append(line,"strong",issue.title);quietText(line,issue.detail);
        if(issue.run)button(line,issue.action||"Inspect",()=>{field("desk-dialog").close();return issue.run();});
      }
    }
    if(activitySnapshot?.scope===scope)showAlerts(activitySnapshot.issues);
    const status=quietText(body,"Checking activity…");
    append(body,"div","").id="activity-save";renderSave();
    const log=append(body,"div","");log.id="activity-log";
    const actions=el(body,"div","desk-tools");
    for(const [label,page] of [["Polling","connectors-page"],["Indexing","index-page"],["Operations","operations-page"]])
      button(actions,label,()=>{field("desk-dialog").close();return showPage(page);});
    activity();
    try{
      const data=await call("/api/v2/overview");
      if(!alerts.isConnected||!field("desk-dialog").open||scope!==undoScope())return;
      const issues=overviewIssues(data,Date.parse(data.activity.as_of));
      activitySnapshot={scope,issues};showAlerts(issues);activity();
      status.textContent=plural(data.staging.inbox_items,"inbox item")+" · "+
        plural(data.index.pending_review_documents,"document")+" awaiting index review · "+
        "Pending deliveries "+formatNumber(data.activity.consumers.reduce((n,c)=>n+(c.counts?.pending||0),0));
    }catch{status.textContent="Could not refresh activity. Showing last known status.";}
  }
  function readable(q,card){
    if(!visible(card))return false;
    if(q.page.dataset.reading!=="feed")return true;
    const rect=card.getBoundingClientRect();
    return rect.top<innerHeight&&rect.bottom>0;
  }
  function latestUndo(){return document.querySelector("#undo-latest:enabled");}
  function shortcutSettings(){
    const card=document.createElement("section");card.className="card shortcut-settings-card";
    append(card,"h3","Keyboard shortcuts");
    const instructions=quietText(card,"Focus a field and press a shortcut. Use Clear to disable a binding. Browser and extension shortcuts may take priority.");
    instructions.id="shortcut-instructions";
    const grid=el(card,"div","shortcut-bindings"),inputs=[];
    const status=quietText(card,"");status.id="shortcut-status";status.setAttribute("role","status");
    function render(){
      for(const {action,slot,input,clear} of inputs){
        input.value=shortcutLabel(shortcutsByAction[action][slot]);
        clear.disabled=!input.value;
      }
      for(const control of document.querySelectorAll("[data-desk-shortcut]"))updateShortcutControl(control);
    }
    function save(bindings){
      const stored=write(shortcutStorage,bindings);
      shortcutsByAction=bindings;
      status.textContent=stored?"Shortcuts updated.":"Save keyboard shortcuts. Browser storage is unavailable, so the changes apply only in this tab. Allow site storage to keep them.";
      render();
    }
    function set(action,slot,key){
      const conflict=key&&Object.keys(shortcutsByAction).find(other=>
        shortcutsByAction[other].some((value,index)=>value===key&&(action!==other||slot!==index)));
      if(conflict){status.textContent=shortcutLabel(key)+" is already assigned to "+shortcutActions[conflict][0]+".";return;}
      const keys=[...shortcutsByAction[action]];keys[slot]=key;
      save({...shortcutsByAction,[action]:keys});
    }
    for(const [action,[label,...keys]] of Object.entries(shortcutActions))keys.forEach((_,slot)=>{
      const row=el(grid,"div","shortcut-binding");
      const name=slot?label+" (alternate)":label;
      const input=append(append(row,"label",name),"input","");
      input.readOnly=true;input.placeholder="Unassigned";input.setAttribute("aria-describedby",instructions.id);
      input.addEventListener("keydown",event=>{
        const key=DardaUI.shortcutFromEvent(event);
        if(!key||event.repeat)return;
        event.preventDefault();event.stopPropagation();set(action,slot,key);
      });
      const clear=button(row,"Clear",()=>{input.focus();set(action,slot,null);},"quiet");
      clear.setAttribute("aria-label","Clear "+name);
      inputs.push({action,slot,input,clear});
    });
    button(card,"Restore default shortcuts",()=>save(defaults()),"quiet");
    window.addEventListener("storage",event=>{if(event.key===shortcutStorage){shortcutsByAction=loadShortcuts();render();}});
    render();return card;
  }
  function shortcuts(){
    const body=dialog("Keyboard shortcuts");
    for(const [action,[label]] of Object.entries(shortcutActions)){
      const line=el(body,"div","shortcut-line");
      append(line,"span",label);append(line,"kbd",shortcutsByAction[action].filter(Boolean).map(shortcutLabel).join(" / ")||"Unassigned");
    }
    quietText(body,"Shortcuts pause in form fields and dialogs. New actions can be undone for "+undoSeconds()+" seconds. Select the count beside Undo to choose an action.");
    button(body,"Edit shortcuts",()=>{field("desk-dialog").close();return showPage("settings-page",{tab:"Shortcuts"});},"quiet");
  }
  function navigationEntry(label,run){
    return {label,open:()=>void report(run,"Open "+label)(new Event("navigate"))};
  }
  function collectionDirectory(collection){
    const local=collection===selectedCollection;
    const target=(label,page,params={})=>navigationEntry(label,()=>{
      const route=new URLSearchParams({collection,page,...params});
      if(!browserSession?.collections.includes(collection)||sessionSuspended)throw Error("This collection is no longer available.");
      if(collection!==selectedCollection)return switchCollection(collection,{destination:route});
      return showPage(page,{route,captureInput:page==="capture-page"&&!params.anchor});
    });
    const read=path=>call("/api/v2/collections/"+encodeURIComponent(collection)+path);
    const tabs=(page,selector,param,data)=>[...field(page).querySelectorAll(selector)].map(control=>
      target(control.title||control.firstChild.textContent.trim(),page,{[param]:control.dataset[data]}));
    const sections=(page,entries,params={})=>entries.map(([label,anchor])=>target(label,page,{...params,anchor}));
    const connectors="connectors-page",sources="sources-page",index="index-page";
    const connectorOverview=target("Overview",connectors,{connector:"overview"});
    connectorOverview.children=sections(connectors,[
      ["Collection activity","connector-collection-status"],["Connector health","connector-health-summary"],
      ["Scheduler","connector-scheduler-status"],["Admission classifier","connector-classifier"],
    ],{connector:"overview"});
    const pages={
      "overview-page":sections("overview-page",[
        ["Operational status","overview-health"],["Collection reliability","overview-intake"],["Connector health","overview-connectors"],
        ["Consumer delivery","overview-consumers"],["Semantic indexing","overview-index"],
        ["Private staging","overview-staging"],["Library totals","overview-library"],["Installation and recovery details","overview-recovery"],
      ]),
      "capture-page":sections("capture-page",[["Recent captures","capture-results"]]),
      "staging-page":tabs("staging-page","[data-stage-view]","stage","stageView"),
      "library-page":tabs("library-page","[data-library-tab]","library","libraryTab"),
      [sources]:[
        ...tabs(sources,"[data-directory]","source-view","directory"),
        {label:"Source records",children:async()=>{
          const {items}=await read("/sources");
          return items.filter(item=>!local||!undoPending("directory:"+item.id))
            .map(item=>({...target(local?sourceDisplayName(item):item.name,sources,{"source-view":"table","source-record":item.id}),
              keywords:[item.name,...item.aliases,...(item.search_terms||[]),...item.endpoints.map(ep=>ep.label)],
              detail:[...new Set(item.endpoints.map(ep=>sourcePlatforms[ep.platform]))].filter(Boolean).join(" · ")}))
            .sort((a,b)=>a.label.localeCompare(b.label));
        }},
      ],
      [index]:tabs(index,"[data-index-tab]","index","indexTab").map((entry,i)=>{
        if(i===0)entry.children=sections(index,[
          ["Indexing activity","index-activity"],["Run indexing","index-run-card"],["Recurring indexing","index-schedule-card"],
          ["Recent indexing activity","index-recent"],["Author coverage","index-author-coverage"],
        ],{index:"index-build-view"});
        return entry;
      }),
      [connectors]:async()=>{
        const data=local&&connectorViewScope===undoScope()&&connectorKinds.length?
          {items:connectorItems,source_choices:connectorSourceChoices}:local?await loadConnectorCatalogue(undoScope()):await read("/connectors");
        const entries=connectorFinderEntries({items:data.items,choices:data.source_choices||[],local});
        return [connectorOverview,...configuredConnectorTabs(data.items,local).slice(1).map(kind=>{
          const route={connector:kind},provider=target(connectorProviderName(kind),connectors,route);
          const modes=[target("Sources",connectors,{...route,section:"sources"}),target("Telemetry",connectors,{...route,section:"telemetry"})];
          if(isWatchKind(kind))modes.push(target("Source details",connectors,{...route,section:"details"}));
          provider.children=[...modes,...entries.filter(entry=>entry.kind===kind).sort((a,b)=>a.name.localeCompare(b.name))
            .map(entry=>({...target(entry.name,connectors,{...route,"connector-entry":entry.generation,
              ...(entry.author_key?{"connector-locator":entry.author_key}:{})}),detail:entry.secondary,keywords:entry.terms,searchPriority:1}))];
          return provider;
        })];
      },
      "consumers-page":[
        ...sections("consumers-page",[["Add subscription","consumer-create"],["Waiting for consumer","consumer-waiting"],
          ["Consumer audit","consumer-audit"],["Retention settings","delivery-retention"]]),
        {label:"Subscriptions",children:async()=>{
          const {items}=await read("/consumers");
          return sections("consumers-page",items.map(item=>[item.name,"consumer:"+item.id]));
        }},
      ],
      "settings-page":[...settingGroups.keys()].map(label=>target(label,"settings-page",{settings:label})),
      "operations-page":sections("operations-page",[["Recovery status","operations-recovery"],
        ["Capture diagnostics","operations:capture-diagnostics"],["Connector errors","http-response-errors"],...Object.entries(operationGroupNames).map(([key,label])=>[label,"operations:"+key])]),
    };
    const entries=[...field("dashboard-nav").querySelectorAll("[data-panel]")].map(control=>{
      const page=control.dataset.panel;
      return {...target(control.title,page),children:pages[page]};
    });
    if(local){
      const view=pin=>navigationEntry(pin.name,()=>visit(pin));
      const pinned=savedViews(),history=[...recent.values()].reverse();
      if(pinned.length)entries.push({label:"Saved views",children:pinned.map(view)});
      if(history.length)entries.push({label:"Recent views",children:history.map(view)});
      entries.push(navigationEntry("Activity",activityView),navigationEntry("Keyboard shortcuts",shortcuts));
    }
    return entries;
  }
  function setupSiteNavigation(){
    const open=DardaUI.bindDirectoryBrowser(field("site-navigation"),{searchAll:true});
    function browse({collections=false,find=false}={}){
      const choices=collectionChoices();
      const branch=choices.findIndex(({id})=>id===selectedCollection);
      const children=choices.map(({id,label})=>({
        ...navigationEntry(label,()=>switchCollection(id)),
        detail:id===selectedCollection?"Current collection":"",
        keywords:[id],
        children:()=>collectionDirectory(id),
      }));
      const selected=[...field("dashboard-nav").querySelectorAll("[data-panel]")].findIndex(control=>control.dataset.panel===activePage);
      const other=choices.findIndex(({id})=>id!==selectedCollection);
      open({label:"Collections",children},{branch:collections?-1:branch,preferredBranch:branch,selected,
        rootSelected:collections?Math.max(0,other):Math.max(0,branch),startFinding:find});
    }
    field("site-navigator").onclick=()=>browse();
    shortcutControl(field("current-collection"),"collections","Switch collection").onclick=report(()=>{
      const alternatives=collectionChoices().filter(({id})=>id!==selectedCollection);
      if(alternatives.length===1)return switchCollection(alternatives[0].id);
      if(alternatives.length>1)browse({collections:true});
    });
    return browse;
  }
  function keydown(event,browseSite){
    if(event.defaultPrevented||event.isComposing||
        sessionSuspended||field("dashboard").hidden||document.querySelector("dialog[open]"))return;
    if(event.key==="Escape"&&event.target.matches("#library-keyword,#stage-keyword,#find-setting,#connector-source-finder")){
      event.target.blur();return;
    }
    if(event.target.isContentEditable||event.target.closest("input,textarea,select,[contenteditable=true],[role=textbox]"))return;
    const key=DardaUI.shortcutFromEvent(event);
    if(!key)return;
    const action=Object.keys(shortcutsByAction).find(name=>shortcutsByAction[name].includes(key));
    if(!action||(!selectedCollection&&!["commands","collections","find"].includes(action)))return;
    const step=action==="next"?1:action==="previous"?-1:0;
    if(event.repeat&&!step)return;
    const q=currentQueue(),item=active(q);
    if(step){
      if(q?.loaded&&item){event.preventDefault();void move(q,step);}
      return;
    }
    let run;
    if(action==="commands")run=()=>field("site-navigator").click();
    if(action==="find")run=()=>browseSite({find:true});
    if(action==="collections"&&!field("current-collection").disabled)run=()=>field("current-collection").click();
    if(action==="help")run=shortcuts;
    if(action==="exit"&&field("section-picker").getAttribute("aria-expanded")==="true")run=()=>field("section-picker").click();
    if(action==="undo"&&latestUndo())run=()=>latestUndo().click();
    if(action==="search"){
      const target=[...field(activePage).querySelectorAll('input[type=search]')].find(visible);
      run=()=>target?target.focus():field("site-navigator").click();
    }
    if(q?.loaded&&item&&!q.panel.closest("[inert]")){
      if(action==="exit"&&q.full)run=()=>toggleReader(q);
      if(action==="fullscreen"&&(!["Space","Enter"].includes(key)||
          !event.target.closest("button,a,summary,[role=button]")||event.target.matches(".open-item")))
        run=()=>{
          if(event.target.matches(".open-item"))choose(q,q.items.find(({row})=>row.contains(event.target)));
          toggleReader(q);
        };
      if(action==="select"&&item.check)run=()=>item.check.click();
      // Never perform a disposition on an item hidden behind the mobile list.
      if(readable(q,item.card)){
        if(action==="original"){
          const source=originalLink(item.card);
          if(source)run=()=>source.click();
        }
        const control=item.card.querySelector(`[data-desk-shortcut="${action}"]`);
        if(visible(control)&&!control.disabled)run=()=>control.click();
      }
    }
    if(run){event.preventDefault();void run();}
  }

  function overviewStatus(data,issues,root,{preview=false}={}){
    if(!preview){activitySnapshot={scope:undoScope(),issues};activity();}
    const strip=el(root,"div","overview-jumps");
    const connectors=data.activity.connectors;
    const jobs=connectors.filter(c=>["discovering","admitting"].includes(c.phase));
    const consumers=data.activity.consumers.filter(c=>c.state!=="revoked");
    const pending=consumers.reduce((count,c)=>count+(c.counts?.pending||0),0);
    const queue=(page,extra={})=>restoreDashboardRoute(new URLSearchParams({collection:selectedCollection,page,...extra}));
    for(const [label,value,go] of [
      ["Inbox",data.staging.inbox_items,()=>queue("staging-page")],
      ["Saved",data.documents,()=>queue("library-page")],
      ...(connectors.length?[["Polling",jobs.length,()=>showPage("connectors-page",{tab:jobs[0]?.kind||"overview"})]]:[]),
      ...(consumers.length?[["Pending delivery",pending,()=>showPage("consumers-page")]]:[]),
      ["Review",data.index.pending_review_documents,()=>showPage("index-page",{tab:"index-review-view"})]
    ]){
      const control=button(strip,"",go,"quiet");
      el(control,"span","desk-label",label);append(control,"strong",formatNumber(value||0));
    }
  }
  // Keep header choices through the dashboard's background redraws.
  const tableOrders=new Map();
  function sortTable(table,key,options={}){
    DardaUI.bindTableSort(table,{...options,order:tableOrders.get(key),
      onChange:order=>order.length?tableOrders.set(key,order):tableOrders.delete(key)});
  }
  const providers=new Map();
  function providerState(item){
    if(!providers.has(item.generation)){
      const key="provider-"+item.generation;
      const saved=preference(key)||{};
      const column=name=>name==="Last success"?"Last live check":name==="Next poll"?"Next live poll":name;
      providers.set(item.generation,{key,selected:new Set(),mode:["telemetry","details"].includes(saved.mode)?saved.mode:"sources",
        backend:saved.backend||"overview",sort:(saved.sort||[]).map(([key,dir])=>[column(key),dir]),
        hide:(saved.hide||["Review","Added","Failures","Routing"]).map(column),
        widths:Object.fromEntries(Object.entries(saved.widths||{}).map(([name,n])=>[column(name),n])),left:0,busy:false});
      if(saved.filter&&!connectorSourceFilters.has(item.generation))connectorSourceFilters.set(item.generation,saved.filter);
      if(saved.order)connectorWatchOrder.set(item.generation,saved.order);
    }
    return providers.get(item.generation);
  }
  function rememberProvider(item){
    const state=providerState(item),{key,sort,hide,widths}=state;
    const value={sort,hide,widths,mode:state.mode,backend:state.backend,filter:connectorSourceFilters.get(item.generation),order:connectorWatchOrder.get(item.generation)};
    const encoded=JSON.stringify(value);
    if(state.snapshot!==encoded&&write(scoped(key),value))state.snapshot=encoded;
  }
  function providerMode(row,item,mode,navigate=true){
    const state=providers.get(item.generation);
    if(!state)return;
    state.mode=mode;
    row.dataset.view=mode;
    for(const b of row.querySelectorAll("[data-provider-view]"))
      b.setAttribute("aria-pressed",String(b.dataset.providerView===mode));
    if(mode==="sources"){
      const table=row.querySelector(".monitor-table .desk-grid");
      if(table&&table.clientWidth)table.scrollLeft=state.left;
    }
    sourceDrafts(row);
    if(navigate){
      rememberProvider(item);
      rememberNavigation();
    }
  }
  function sourceDrafts(row){
    // A hidden editor still holds a configuration draft. Keep it reachable
    // when the dialog is dismissed, including from the Telemetry tab.
    const tabs=row.querySelector(".provider-tabs");
    for(const button of tabs.querySelectorAll(".resume-source"))button.remove();
    if(row.dataset.view==="details")return;
    for(const {panel} of authorDrafts.values()){
      const card=panel.closest(".watched-author");
      if(!card||!row.contains(card)||card.closest("dialog"))continue;
      const label=card.querySelector("h3")?.textContent||card.dataset.author;
      const resume=button(tabs,"Resume edit · "+label,()=>showSource(row,card.dataset.author),"quiet resume-source");
      resume.setAttribute("aria-haspopup","dialog");
    }
  }
  // Move the actual source card, including any editor, into the modal.
  // A provider refresh rebuilds the underlying list but keeps the dialog alive.
  function inspectCard(panel,card){
    if(!card){panel.close();return;}
    const previous=panel.querySelector(".watched-author"),scroll=panel.scrollTop;
    const focus=previous?.contains(document.activeElement)?document.activeElement:null;
    const slot=document.createElement("div");
    slot.style.height=card.offsetHeight+"px";
    card.before(slot);panel.slotMarker=slot;
    panel.classList.toggle("inspection-sheet",!!card.inspectAuthor);
    card.inspectAuthor?.(panel);
    if(previous){
      // Restore before measuring. The chart is filled from the dialog's
      // cached trace against the new window, never a previous window's DOM.
      const open=new Set([...previous.querySelectorAll("details[open][data-scroll-key]")].map(d=>d.dataset.scrollKey));
      for(const d of card.querySelectorAll("details[data-scroll-key]"))d.open=open.has(d.dataset.scrollKey);
      previous.replaceWith(card);
    }else panel.append(card);
    if(focus){
      const key=viewportKey(focus);
      const controls=[...card.querySelectorAll("button,select,input,summary")];
      const next=card.contains(focus)?focus:key?card.querySelector(key):controls.find(c=>c.localName===focus.localName&&c.textContent===focus.textContent);
      (next||panel.querySelector(".dialog-close")).focus({preventScroll:true});
    }
    panel.scrollTop=scroll;
  }
  function showSource(row,locator){
    const card=[...row.querySelectorAll(".connector-members-card .watched-author")].find(c=>c.dataset.author===locator);
    if(!card||card.hasAttribute("data-undo-pending"))throw Error("This source is no longer available.");
    const opener=document.activeElement;
    const panel=el(row,"dialog","source-inspector");
    panel.locator=locator;
    panel.setAttribute("aria-label","Source details");
    el(panel,"p","desk-label","Source details");
    el(panel,"p","inspector-error").setAttribute("role","alert");
    inspectCard(panel,card);
    panel.onclose=()=>{
      const content=panel.querySelector(".watched-author");
      if(content&&panel.slotMarker.isConnected)panel.slotMarker.replaceWith(content);
      panel.remove();
      if(!row.isConnected||row.hidden||activePage!=="connectors-page")return;
      if(content?.inspectAuthor)renderConnectors(connectorItems,true);
      sourceDrafts(row);
      const trigger=opener.isConnected?opener:[...row.querySelectorAll(".source-open")].find(b=>b.title===locator);
      (trigger||row.querySelector('[data-provider-view][aria-pressed=true]'))?.focus({preventScroll:true});
    };
    DardaUI.openDialog(panel);
    syncLivePolls(connectorItems);
    panel.querySelector(".author-edit-trigger")?.focus({preventScroll:true});
    return panel;
  }
  async function configure(item,state,members,patch){
    if(state.busy||!members.length)return;
    const scope=undoScope(),kind=item.definition.kind,key=watchMemberField(kind),desired=editableConnectorDefinition(item);
    const current=connectorItems.find(c=>c.generation===item.generation);
    if(!current||editableConnectorRevision(current)!==editableConnectorRevision(item))
      throw Error("Source settings changed. Review your selection and try again.");
    const sources=desired.settings[key].map(source=>members.some(m=>sameWatchMember(kind,source,m))?{...source,...patch}:source);
    state.busy=true;
    try{
      const updated=await call("/api/v2/connectors/configure",{definition:{...desired,settings:{...desired.settings,[key]:sources}},revision:editableConnectorRevision(item)});
      if(scope!==undoScope()||sessionSuspended)return;
      ++connectorStatusLoad;
      state.selected.clear();
      connectorItems=connectorItems.map(c=>c.generation===updated.generation?newestConnectorSnapshot(c,updated):c);
      if(updated.pending_configuration)field("status").textContent="Source changes queued for the next poll.";
      else announce("Source settings saved.");
    }finally{
      state.busy=false;
      if(scope===undoScope()&&activePage==="connectors-page")renderConnectors(connectorItems,true);
    }
  }
  function tableView(parent,item,state,sources){
    const kind=item.definition.kind,desired=editableConnectorDefinition(item).settings[watchMemberField(kind)];
    const columns=[
      ["Source",s=>isFeedKind(kind)?rssFeedName(s.endpoint,kind):
        kind==="twitter"?sourceEndpointName(twitterEndpoint(s)):connectorHandle(s)||s.endpoint],
      ["Status",s=>s.queued_addition?"Queued":s.protected?"Protected":s.error_code?"Failed":s.pending_batch?"Pending":!s.enabled||!item.enabled?"Paused":
        s.backend_active||item.progress?.account===s.author_url&&["discovering","admitting"].includes(item.progress.phase)?"Polling":s.overdue_seconds>0?"Live poll overdue":s.live_status==="initial_backfill"?"Initial backfill":"Enabled"],
      ...(kind==="twitter"?[
        ["Freshness",s=>freshnessInfo(s).label],
        ["Tier",s=>xPollTier(s)],
      ]:[]),
      ["Latest post",s=>s.discovery?.latest_published_at],
      ["Last live check",s=>s.live_checked_at],
      ["Next live poll",s=>s.live_due_at],
      ...(kind==="twitter"?[
        ["Next freshness check",s=>s.configured_backend!=="twexapi"&&!s.queued_addition&&!s.protected&&
          (s.error_code||s.freshness?.status==="suspected")?nextTwexVerification(item,s):null],
      ]:[]),
      ["Historical coverage",historySummary],
      ["Discovered",s=>s.intake_progress?.discovered??s.acceptance?.discovered],
      ["Accepted",s=>s.acceptance?.discovered?s.acceptance.accepted/s.acceptance.discovered:null],
      ["Review",s=>s.acceptance?.pending_review],
      ["Added",s=>s.monitoring_started_at],
      ["Failures",s=>s.failure_count],
      ["Routing",s=>humanLabel(sourceRouting(s,item).mode||"")],
    ];
    if(item.backend_telemetry?.length>1){
      const label=id=>id==="adaptive"?"Adaptive":item.backend_telemetry.find(b=>b.id===id)?.label||"—";
      columns.splice(2,0,["Backend",s=>label(s.configured_backend)+(s.backend_override?" · override":" · default")],
        ["Last used",s=>label(s.last_backend)+(s.last_backend&&s.configured_backend!=="adaptive"&&s.last_backend!==s.configured_backend?" · fallback":"")]);
    }
    const ordered=orderWatchMembers(sources,connectorWatchOrder.get(item.generation));
    const root=el(parent,"div","monitor-table");
    const tools=el(root,"div","desk-tools");
    const summary=el(tools,"span","muted desk-fill",plural(sources.length,"source"));
    const edit=button(tools,"Columns",()=>{
      const form=dialog("Source columns");
      for(const [name] of columns){
        const line=el(form,"div","shortcut-line"),label=append(line,"label","");
        const box=append(label,"input","");box.type="checkbox";box.checked=!state.hide.includes(name);box.disabled=name==="Source";
        label.append(name);
        const size=append(line,"select","");size.setAttribute("aria-label",name+" width");
        for(const [label,value] of [["Auto",""],["Narrow","120"],["Medium","180"],["Wide","280"]])size.add(new Option(label,value));
        size.value=state.widths[name]||"";
        box.onchange=()=>{state.hide=box.checked?state.hide.filter(n=>n!==name):[...state.hide,name];};
        size.onchange=()=>{state.widths[name]=size.value;};
      }
      button(form,"Done",()=>field("desk-dialog").close(),"primary");
      field("desk-dialog").addEventListener("close",()=>{rememberProvider(item);renderConnectors(connectorItems,true);},{once:true});
    },"quiet");
    edit.setAttribute("aria-haspopup","dialog");
    const reset=button(tools,"Reset sort",()=>resetSort(),"quiet");
    reset.hidden=!state.sort.length;
    const bulk=el(root,"div","desk-tools monitor-bulk");
    const scroll=el(root,"div","desk-grid");
    scroll.tabIndex=0;scroll.setAttribute("role","region");scroll.setAttribute("aria-label","Monitored sources");
    const table=append(scroll,"table",""),head=append(append(table,"thead",""),"tr",""),body=append(table,"tbody","");
    const all=append(append(head,"th",""),"input","");all.type="checkbox";all.setAttribute("aria-label","Select visible sources");
    const visible=columns.filter(([name])=>!state.hide.includes(name));
    // Derive widths from the column definition, never the current values.
    const widths={"Source":185,"Status":125,"Freshness":166,"Next freshness check":165,"Backend":145,"Last used":145,"Tier":105,
      "Last live check":150,"Next live poll":165,"Latest post":150,"Historical coverage":190,"Added":150,"Routing":150};
    const cols=document.createElement("colgroup");
    table.prepend(cols);
    let total=44;
    append(cols,"col","").style.width=total+"px";
    for(const [name] of visible){
      append(head,"th",name);
      const width=Number(state.widths[name])||widths[name]||130;
      append(cols,"col","").style.width=width+"px";
      total+=width;
    }
    table.style.minWidth=total+"px";
    const boxes=new Map();
    function update(){
      const selected=[...boxes.keys()].filter(s=>state.selected.has(s.author_url));
      summary.textContent=plural(sources.length,"source")+(selected.length?" · "+selected.length+" selected":"");
      bulk.replaceChildren();bulk.hidden=!selected.length;
      all.checked=!!selected.length&&selected.length===boxes.size;all.disabled=!boxes.size;
      all.indeterminate=!!selected.length&&!all.checked;
      for(const [s,box] of boxes)box.checked=state.selected.has(s.author_url);
      if(!selected.length)return;
      const action=(label,patch)=>{
        const control=button(bulk,label,()=>configure(item,state,selected,patch));
        control.disabled=state.busy;
      };
      action("Pause selected",{enabled:false});action("Resume selected",{enabled:true});
      if(kind==="twitter")for(const [value,label] of xPollTiers)action(label+" tier",{poll_tier:value,priority:value==="high"});
      button(bulk,"Clear",()=>{state.selected.clear();update();},"quiet");
    }
    all.onchange=()=>{for(const s of boxes.keys())if(all.checked)state.selected.add(s.author_url);else state.selected.delete(s.author_url);update();};
    for(const source of ordered){
      const tr=append(body,"tr","");tr.dataset.scrollKey="monitor:"+item.generation+":"+source.author_url;
      tr.dataset.undoKey="author:"+item.generation+":"+source.author_url;
      tr.source=source;
      const box=append(append(tr,"td",""),"input","");box.type="checkbox";box.setAttribute("aria-label","Select "+connectorHandle(source));
      const configured=desired.find(m=>sameWatchMember(kind,m,source));
      box.disabled=!configured||source.queued_addition;
      if(!box.disabled)boxes.set(source,box);
      box.onchange=()=>{if(box.checked)state.selected.add(source.author_url);else state.selected.delete(source.author_url);update();};
      for(const [name,get] of visible){
        const value=get(source),cell=append(tr,"td","");
        if(name==="Source"){
          const go=button(cell,value,()=>showSource(parent.parentElement,source.author_url),"quiet");
          go.title=source.author_url;
          if(source.protected)protectedLock(go);
          go.classList.add("source-open");go.setAttribute("aria-haspopup","dialog");
        }else if(name==="Status"){
          const label=!configured?"Removal queued":configured.enabled!==source.enabled?configured.enabled?"Resume queued":"Pause queued":value;
          tr.statusLabel=label;
          const pill=badge(cell,label,label==="Failed"?"danger":label==="Enabled"?"good":["Live poll overdue","Protected"].includes(label)?"warn":"neutral");
          if(source.error_code)pill.title=connectorDiagnostic(source.error_code,source.last_poll_error?.detail);
        }else if(name==="Freshness"){
          const {tone,reason}=freshnessInfo(source);
          badge(cell,value,tone).title=reason;
        }else if(name==="Next freshness check"){
          if(value?.dateTime)value.title="Eligible for TwexAPI verification from "+value.title+". Provider pacing may delay the request.";
          cell.append(value??"—");
        }else if(name==="Next live poll"){
          cell.append(nextLivePoll(item,source,source.backend_active||item.progress?.account===source.author_url&&["discovering","admitting"].includes(item.progress.phase)));
        }else if(name==="Last live check"){
          cell.append(liveCheckValue(source));cell.title=liveCheckHelp(source);
          const time=cell.querySelector("time");
          if(time)time.title+=" · "+cell.title;
          if(source.overdue_seconds>0)cell.classList.add("warning-text");
        }else if(name==="Latest post"){
          cell.append(latestPostValue(source));
          const time=cell.querySelector("time");
          if(time)cell.title=time.title=latestPostHelp(source);
        }
        else if(name==="Added")cell.append(value?compactStamp(value):"—");
        else if(name==="Accepted"&&value!=null)cell.textContent=Math.round(value*100)+"%";
        else cell.textContent=value??"—";
      }
    }
    const getters=new Map(columns);
    const resetSort=DardaUI.bindTableSort(table,{
      multiple:true,order:state.sort,
      value:(row,name)=>{
        const value=getters.get(name)?.(row.source);
        if(name==="Tier")return -xPollTiers.findIndex(([tier])=>tier===value);
        if(name==="Status")return row.statusLabel??value;
        if(name==="Next freshness check")return Date.parse(value?.dateTime);
        if(["Last live check","Next live poll","Latest post","Added"].includes(name))return Date.parse(value);
        return value;
      },
      onChange:order=>{
        state.sort=order;reset.hidden=!order.length;rememberProvider(item);
      }
    });
    update();
    scroll.scrollLeft=state.left;scroll.onscroll=()=>{state.left=scroll.scrollLeft;};
  }
  function provider(row,item,members,sources){
    const state=providerState(item),header=row.querySelector(".connector-header-card");
    const tabs=el(row,"nav","desk-tabs provider-tabs");header.after(tabs);
    tabs.setAttribute("aria-label",connectorProviderName(item.definition.kind)+" sections");
    for(const [id,label] of [["sources","Sources"],["telemetry","Telemetry"],["details","Source details"]]){
      if(id==="details"&&!sources)continue;
      const tab=button(tabs,label,()=>visitDashboardView(()=>providerMode(row,item,id)));tab.dataset.providerView=id;
    }
    if(sources){
      const failed=sources.filter(s=>s.error_code);
      if(failed.length){
        const errors=el(row,"div","monitor-alert desk-tools");tabs.after(errors);
        el(errors,"span","desk-fill",plural(failed.length,"source")+" with errors · "+connectorDiagnostic(failed[0].error_code,failed[0].last_poll_error?.detail));
        button(errors,"Inspect "+connectorHandle(failed[0]),()=>showSource(row,failed[0].author_url),"quiet");
      }
      tableView(members,item,state,sources);
    }
    providerMode(row,item,state.mode,false);
    const panel=row.querySelector("dialog.source-inspector[open]");
    if(panel){
      const cards=members?.querySelectorAll(".watched-author")||[];
      inspectCard(panel,[...cards].find(card=>card.dataset.author===panel.locator));
    }
    rememberProvider(item);
  }
  function directory(parent,items,visibleEndpoints){
    const root=el(parent,"div","desk-grid directory-table");
    const table=append(root,"table",""),columns=append(table,"colgroup","");
    const head=append(append(table,"thead",""),"tr","");
    for(const title of ["Source","Priority","Platforms","Endpoints","Category"]){
      const column=append(columns,"col",""),header=append(head,"th",title);
      header.scope="col";
      if(title==="Endpoints"){
        column.className="table-compact-column";
        header.setAttribute("aria-description","Actively monitored endpoints");
      }
    }
    const body=append(table,"tbody",""),priorities=Object.keys(sourcePriorities);
    for(const item of items){
      const row=append(body,"tr",""),endpoints=visibleEndpoints(item);
      row.dataset.undoKey="directory:"+item.id;
      row.toggleAttribute("data-undo-pending",undoPending(row.dataset.undoKey));
      const open=button(append(row,"td",""),sourceDisplayName(item),()=>openSourceDirectoryInspector(item,open),"quiet source-open");
      open.setAttribute("aria-haspopup","dialog");
      if(endpoints.some(e=>e.protected))protectedLock(open);
      const priority=item.research_priority||"standard";
      append(row,"td",sourcePriorities[priority]).dataset.sortValue=priorities.length-priorities.indexOf(priority);
      append(row,"td",[...new Set(endpoints.map(e=>sourcePlatforms[e.platform]))].join(", ")||"—");
      const count=endpoints.filter(e=>e.status==="monitoring").length;
      append(row,"td",formatNumber(count)).dataset.sortValue=count;
      const cell=append(row,"td",item.categories.length?"":"—");
      cell.className="source-categories table-cell-actions";
      cell.dataset.sortValue=item.categories.join(", ");
      sourceCategoryButtons(cell,item);
    }
    sortTable(table,"source-directory");
  }
  function setDirectory(mode){
    const fromLibrary=mode==="library";
    field("source-directory-list").dataset.mode=mode;
    for(const id of ["source-directory-filters","source-directory-count","source-directory-list"])field(id).hidden=fromLibrary;
    field("source-library-view").hidden=!fromLibrary;
    for(const tab of document.querySelectorAll("[data-directory]"))tab.setAttribute("aria-pressed",String(tab.dataset.directory===mode));
    write(scoped("directory"),mode);
  }
  function mount(){
    for(const nav of document.querySelectorAll("#dashboard-nav [data-panel]")){
      nav.title=nav.querySelector("span").textContent;nav.setAttribute("aria-label",nav.title);
    }
    el(field("dashboard-nav"),"div","desk-wide").id="pins";
    field("server-host").textContent=location.host;
    rail(read("docsrc-rail",false));
    field("rail").onclick=()=>{const value=field("dashboard").dataset.rail!=="true";rail(value);write("docsrc-rail",value);};
    shortcutControl(field("site-navigator"),"commands","Navigate the site");
    shortcutControl(field("undo-latest"),"undo");
    field("activity").onclick=activityView;

    for(const name of ["stage","library"])setupQueue(name);
    const tabs=field("source-directory-views");
    for(const [key,name] of [["table","Table"],["details","Details"],["library","From library"]])button(tabs,name,()=>{
      setDirectory(key);
      if(key==="library")return loadSourceLibrary();
    }).dataset.directory=key;
    setupSettings();
    const browseSite=setupSiteNavigation();
    document.addEventListener("keydown",event=>keydown(event,browseSite));
    window.addEventListener("resize",()=>{const q=currentQueue();if(q?.loaded)layout(q);else placeUndo();});
  }
  function currentProvider(){
    const item=connectorItems.find(c=>c.definition.kind===activeConnectorTab);
    if(!item)return {};
    const row=[...field("connector-list").children].find(node=>node.dataset.generation===item.generation);
    return {item,row,state:providers.get(item.generation)};
  }
  function inspectedSource(){
    if(activePage!=="connectors-page")return;
    const {row}=currentProvider();
    const panel=row?.querySelector(":scope > .source-inspector[open]");
    return panel&&{generation:row.dataset.generation,locator:panel.locator,offset:panel.scrollTop};
  }
  function restoreSource(source){
    if(activePage!=="connectors-page"||document.querySelector("dialog[open]"))return;
    const {row}=currentProvider();
    if(row?.dataset.generation!==source.generation)return;
    const card=[...row.querySelectorAll(".connector-members-card .watched-author")].find(card=>card.dataset.author===source.locator);
    if(card&&!card.hasAttribute("data-undo-pending"))showSource(row,source.locator).scrollTop=source.offset;
  }
  function restoreProvider(params){
    const {item,row}=currentProvider();
    if(!row||params.get("connector")!==activeConnectorTab)return;
    const mode=params.get("section")||"sources";
    if(mode==="telemetry")row.selectBackend?.(params.get("backend")||"overview");
    const ref=params.get("member");
    const member=ref&&item.authors?.find(a=>a.source_ref===ref);
    const detail=member&&[...row.querySelectorAll(".watched-author")].some(c=>c.dataset.author===member.author_url);
    providerMode(row,item,["telemetry","details"].includes(mode)&&row.querySelector('[data-provider-view="'+mode+'"]')?
      mode:"sources",false);
    rememberProvider(item);
    if(detail)showSource(row,member.author_url);
    rememberNavigation("replace");
  }
  function route(params){
    if(activePage==="settings-page")params.set("settings",group);
    if(activePage!=="connectors-page")return;
    const {state}=currentProvider();
    if(state&&state.mode!=="sources")params.set("section",state.mode);
    if(state?.mode==="telemetry"&&state.backend&&state.backend!=="overview")params.set("backend",state.backend);
  }
  return {dialog,mount,leave,navigate,collection,stageSubject,advanceStage,cancelStageAdvance,libraryDeleteSubject,returnOnUndo,saved,route,settingsView,activity,overviewStatus,shortcutControl,undoSeconds,
    restoreProvider,inspectedSource,restoreSource,captureReaderPosition,restoreReaderPosition,cancelFeedRestore,
    rememberOrder,loading,loaded,queueChanged,ready,openItem,provider,providerState,rememberProvider,showSource,sortTable,directory,setDirectory,preference};
})();
