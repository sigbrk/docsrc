const field = id => document.getElementById(id);
let pending, csrf, selectedCollection;
let browserSession=null,sessionRenewal=null,sessionSuspended=false,dashboardStarting=false;
let collectionNames=new Map();
const collectionLabel=id=>collectionNames.get(id)||id;

function refreshCollectionLabels(){
  const chip=field("current-collection");
  const count=browserSession?.collections.length??0;
  chip.textContent=selectedCollection?collectionLabel(selectedCollection):"Choose collection";
  chip.disabled=count<2;
  chip.setAttribute("aria-haspopup",count>2||count===2&&!selectedCollection?"dialog":"false");
  chip.setAttribute("aria-label","Switch collection · "+chip.textContent);
  for(const option of field("dest").options)option.textContent=collectionLabel(option.value);
}
function collectionHistory(){
  try{
    const ids=JSON.parse(sessionStorage.getItem("docsrc-collections:"+browserSession.installation));
    if(Array.isArray(ids))return ids.filter(id=>browserSession.collections.includes(id));
  }catch{}
  return [];
}
function collectionChoices(){
  const ids=browserSession?.collections||[];
  const ordered=[...new Set([...collectionHistory(),...ids.slice().sort((a,b)=>collectionLabel(a).localeCompare(collectionLabel(b)))])];
  const counts=new Map();
  for(const id of ids){
    const label=collectionLabel(id);
    counts.set(label,(counts.get(label)||0)+1);
  }
  return ordered.map(id=>{
    const name=collectionLabel(id);
    return {id,label:counts.get(name)>1?name+" · "+id:name};
  });
}
const SESSION_CHECK_MS=5*60*1000;
let librarySourceScope=null,stageSourceScope=null;
let activePage = "overview-page", activeIndexTab="index-build-view", activeLibraryTab="sources", libraryNext, captureNext;
const selectedStage = new Map();
// randomUUID requires a secure context; getRandomValues is also available on
// explicitly selected private HTTP origins. Keep cryptographic UUIDv4 IDs.
function requestId() {
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
  const h=Array.from(bytes,b=>b.toString(16).padStart(2,"0")).join("");
  return [h.slice(0,8),h.slice(8,12),h.slice(12,16),h.slice(16,20),h.slice(20)].join("-");
}
field("lan-warning").hidden=location.protocol!=="http:"||["127.0.0.1","localhost"].includes(location.hostname);
function scopedPath(path) {
  if(selectedCollection && path.startsWith("/api/v2/") &&
     !path.startsWith("/api/v2/session") && path!=="/api/v2/access" && path!=="/api/v2/models/codex" && path.split("?")[0]!=="/api/v2/collections" &&
     path!=="/api/v2/settings/server-transfers" && path!=="/api/v2/settings/credentials" && path!=="/api/v2/settings/twexapi/balance" && path!=="/api/v2/settings/manual-media" &&
     !path.startsWith("/api/v2/collections/")) {
    return "/api/v2/collections/"+selectedCollection+path.slice("/api/v2".length);
  }
  return path;
}
function sessionDetails(session) {
  csrf=session.csrf;
  collectionNames=new Map(Object.entries(session.collection_names||{}));
  browserSession={authentication:session.authentication,mode:session.session_mode,
    installation:session.installation_id,collections:session.collections||[],checkedAt:Date.now(),
    expiresAt:Date.now()+Math.max(0,session.expires_in)*1000};
  refreshCollectionLabels();
  field("logout").hidden=session.session_mode==="trusted";
  field("session-label").textContent=session.session_mode==="trusted"?"Trusted local access":"Owner session";
}
function requireSignIn(message="Your session is no longer valid. Sign in again to continue.") {
  closeDashboardDialogs();closeSourceMenu();sessionSuspended=true;cancelPendingUndo();
  activitySnapshots.clear();
  clearOverviewPreviews();
  clearProgressNotices();
  field("dashboard").hidden=true;field("login-brand").hidden=false;
  field("reconnect-card").hidden=true;field("connect").hidden=false;
  field("notice").classList.remove("error");
  field("status").textContent=message;
}
function requireReconnect(message,reload=false) {
  closeDashboardDialogs();closeSourceMenu();sessionSuspended=true;cancelPendingUndo();
  activitySnapshots.clear();
  clearProgressNotices();
  field("dashboard").hidden=true;field("login-brand").hidden=false;field("connect").hidden=true;
  field("reconnect-card").hidden=false;field("reconnect-message").textContent=message;
  field("reconnect").textContent=reload?"Reload workspace":"Retry connection";
  field("reconnect").onclick=reload?()=>location.reload():()=>{void startDashboard();};
}
async function request(path,body,authorization) {
  const headers={"Content-Type":"application/json"};
  if(path.endsWith("/connectors/status")){
    const focus=desk.inspectedSource();
    const member=focus&&connectorItems.find(i=>i.generation===focus.generation)?.authors?.find(a=>a.author_url===focus.locator);
    if(member?.source_ref)headers["X-Docsrc-Source"]=member.source_ref;
  }
  if(authorization)headers.Authorization="Bearer "+authorization;
  if(csrf&&body!==undefined)headers["X-CSRF-Token"]=csrf;
  if(browserSession&&path!=="/api/v2/access")
    headers["X-Docsrc-Installation"]=browserSession.installation;
  try{
    return await fetch(scopedPath(path),{method:body===undefined?"GET":"POST",
      cache:"no-store",credentials:"same-origin",redirect:"error",headers,
      body:body===undefined?undefined:JSON.stringify(body)});
  }catch(error){
    throw Object.assign(Error("The dashboard lost contact with Docsrc.",{cause:error}),{
      recovery:body===undefined?"Check the server connection and reload this view.":
        "Reconnect and check the current item before repeating the action."});
  }
}
async function sessionResponse(response) {
  if(response.status===409&&browserSession){
    requireReconnect("The workspace has changed. Reload before continuing.",true);
    throw Error("Workspace changed. Reload before continuing.");
  }
  if(!response.ok)throw Error("Could not contact this workspace. Retry when the service is available.");
  return response.json();
}
async function refreshBrowserSession() {
  if(!browserSession||sessionSuspended)throw Error("Reconnect to your workspace first.");
  if(!sessionRenewal){
    const previous=browserSession,collection=selectedCollection;
    sessionRenewal=(async()=>{
      // Valid sessions renew without changing the opaque cookie or CSRF.
      // This also picks up a new cookie established in another browser tab.
      let response=await request("/api/v2/session");
      if(response.status===401){
        if(previous.mode!=="trusted"){
          requireSignIn();
          throw Error("Your session is no longer valid. Sign in again to continue.");
        }
        // Only an explicitly trusted session may reconnect without a token.
        // Access discovery is installation-level and must never be scoped.
        const access=await sessionResponse(await request("/api/v2/access"));
        if(access.authentication==="required"){
          requireSignIn("This listener now requires an owner token. Sign in again.");
          throw Error("Sign in again to continue.");
        }
        if(access.authentication!=="trusted")throw Error("Could not verify listener access policy.");
        response=await request("/api/v2/session",{});
      }
      const session=await sessionResponse(response);
      if(session.installation_id!==previous.installation||
          (collection&&!session.collections.includes(collection))){
        requireReconnect("Workspace or collection access changed. Reload before continuing.",true);
        throw Error("Workspace changed. Reload before continuing.");
      }
      if(previous.mode==="credential"&&session.session_mode!=="credential"){
        requireSignIn("Owner credential access changed. Sign in again.");
        throw Error("Sign in again to continue.");
      }
      if(!["trusted","credential"].includes(session.session_mode))throw Error("Could not verify owner session.");
      sessionDetails(session);
    })().finally(()=>{sessionRenewal=null;});
  }
  return sessionRenewal;
}
function sessionCheckDue(){
  return browserSession&&(Date.now()-browserSession.checkedAt>=SESSION_CHECK_MS||
    Date.now()>=browserSession.expiresAt-SESSION_CHECK_MS);
}
async function checkBrowserSession(force=false){
  if(!browserSession||sessionSuspended||dashboardStarting)return;
  if(!force&&!sessionCheckDue())return;
  try{await refreshBrowserSession();}
  catch(error){
    // An unavailable service or a laptop waking from sleep is not proof of
    // lost authentication. Preserve the current page and retry on the next
    // heartbeat, focus or action; only confirmed credential rejection signs out.
    if(!sessionSuspended)field("status").textContent=actionFailure("Refresh workspace session",error,{subject:{title:collectionLabel(selectedCollection)}});
  }
}
async function call(path, body, authorization, asText=false) {
  const sessionRoute=path.startsWith("/api/v2/session")||path==="/api/v2/access";
  const target=scopedPath(path);
  if(!sessionRoute&&sessionSuspended)throw Error("Reconnect to your workspace first.");
  if(!sessionRoute&&browserSession&&(sessionRenewal||sessionCheckDue()))
    await refreshBrowserSession();
  const issuedCsrf=csrf;
  let response=await request(target,body,authorization);
  let staleCsrf=false;
  if(!sessionRoute&&body!==undefined&&response.status===403&&browserSession){
    try{staleCsrf=(await response.clone().json()).detail==="invalid CSRF token";}catch{}
  }
  if(!sessionRoute&&browserSession&&(response.status===401||staleCsrf)){
    if(sessionSuspended)throw Error("Reconnect to your workspace first.");
    if(issuedCsrf===csrf||sessionRenewal)await refreshBrowserSession();
    if(body===undefined)response=await request(target);
    else throw Error("Session renewed. Retry the action.");
  }
  if(response.ok&&asText)return response.text();
  let result;
  try{result=await response.json();}
  catch(error){
    throw Object.assign(Error("Docsrc returned an unreadable response (HTTP "+response.status+").",{cause:error}),{
      recovery:body===undefined?"Reload this view. If the problem continues, check the service log.":
        "Check Operations or the item’s current status before repeating the action."});
  }
  if(!response.ok){
    const error=new Error(typeof result?.detail==="string"?result.detail:"Docsrc returned HTTP "+response.status+".");
    error.code=response.headers.get("X-Docsrc-Error");
    if(!error.code){
      error.recovery=({400:"Check the fields in this form and try again.",401:"Sign in to the workspace again.",
        403:"Check that your account has access to this collection and action.",
        404:"Check that the item still exists in the selected collection, then reload the view.",
        409:"Reload the affected view and check the latest status before retrying.",
        413:"Reduce the size of the submission before trying again.",422:"Review the inputs and settings for this action before retrying.",
        429:"Wait for the service to accept more requests before retrying."})[response.status];
    }
    throw error;
  }
  return result;
}
const dashboardAreas={"overview-page":"Overview","staging-page":"Staging","library-page":"Library","capture-page":"Captures",
  "connectors-page":"Connectors","consumers-page":"Consumers","index-page":"Indexing","settings-page":"Settings",
  "sources-page":"Sources","operations-page":"Operations"};
function report(fn,label) {
  return async event => {
    event.preventDefault();
    field("notice").classList.remove("error");
    const control=event.submitter||event.currentTarget;
    const area=activePage==="staging-page"&&stageView==="audit"?"Classifier audit":dashboardAreas[activePage]||"Workspace";
    const card=control?.parentElement?.closest("tr,.stage-card,.library-card,[data-author],.connector-header-card,dialog");
    const target=card?.documentItem?.metadata?.title||card?.auditItem?.title||
      card?.querySelector(".source-title h3,h2,h3,td:first-child")?.textContent?.trim()||card?.dataset.author;
    const fieldLabel=control?.getAttribute?.("aria-label")||control?.labels?.[0]?.textContent?.trim();
    const action=label||fieldLabel||((control?.matches?.("button,a"))?control.textContent?.trim():null)||"Update "+area;
    const alert=event.target?.closest?.(".source-inspector")?.querySelector(".inspector-error");
    if(alert)alert.textContent="";
    try { await fn(); } catch (error) {
      const message=error?.actionNotice?error.message:actionFailure(action,error,{subject:target?{title:target}:null,area});
      field("notice").classList.add("error");field("status").textContent=message;
      if(alert)alert.textContent=message;
    }
  };
}
// Preserve the currently visible document/card across synchronous DOM
// replacement, not the position captured before an asynchronous request.
// Native scroll anchoring can select a disappearing editor or notification;
// use durable row identities instead, and never anchor to overlays.
const viewportRows="[data-scroll-key],[data-undo-key],[data-candidate],[data-source-id],:scope > [id]";
let viewportMutationDepth=0;
function viewportKey(el){
  for(const attr of ["data-scroll-key","data-undo-key","data-candidate","data-source-id","id"]){
    const value=el?.getAttribute(attr);
    if(value)return "["+attr+"="+JSON.stringify(value)+"]";
  }
  return null;
}
function visibleViewportTop(){
  const bar=document.querySelector(".topbar");
  let top=Math.max(0,bar?.getBoundingClientRect().bottom||0);
  const navigationId={"connectors-page":"connector-navigation","index-page":"index-navigation","library-page":"library-bulk"}[activePage];
  if(navigationId){
    const navigation=field(navigationId);
    const rect=navigation.getBoundingClientRect();
    const inset=Math.max(top,parseFloat(getComputedStyle(navigation).top)||0);
    if(!navigation.hidden&&rect.height>0&&rect.top<=inset+1)top=Math.max(top,rect.bottom);
  }
  return top+8;
}
// The inspector scrolls independently of the document. Restore only after
// the timeline, disclosures and run history have all been put back.
function sourceReadingPosition(){
  if(activePage!=="connectors-page")return;
  const panel=field("connector-list").querySelector("dialog.source-inspector[open]");
  if(!panel)return;
  const scroll=panel.scrollTop;
  const top=panel.getBoundingClientRect().top+panel.clientTop;
  const rows=()=>[...panel.querySelectorAll("[data-reading-key],.watched-author > [data-scroll-key]")];
  const covered=panel.querySelector(".sheet-head")?.offsetHeight||0;
  const visible=scroll>0?rows().flatMap(node=>{
    const rect=node.getBoundingClientRect();
    if(rect.bottom<=top+covered+1||rect.top>=top+panel.clientHeight||!rect.height)return [];
    return [{key:node.dataset.readingKey||node.dataset.scrollKey,offset:rect.top-top}];
  }).sort((a,b)=>Math.abs(a.offset-covered)-Math.abs(b.offset-covered)):[];
  return ()=>{
    if(!panel.open||!panel.isConnected)return;
    let desired=scroll;
    if(visible.length){
      const current=new Map(rows().map(node=>[node.dataset.readingKey||node.dataset.scrollKey,node]));
      const edge=panel.getBoundingClientRect().top+panel.clientTop;
      for(const {key,offset} of visible){
        const rect=current.get(key)?.getBoundingClientRect();
        if(!rect||rect.height<=Math.max(0,-offset))continue;
        desired=panel.scrollTop+rect.top-edge-offset;
        break;
      }
    }
    if(Math.abs(panel.scrollTop-desired)>.5)panel.scrollTop=desired;
  };
}
function preserveViewport(change,{closing=null,returnTo=null}={}){
  if(viewportMutationDepth)return change();
  const page=field(activePage);
  if(!page||page.hidden||field("dashboard").hidden)return change();
  const restoreSource=sourceReadingPosition();
  const y=window.scrollY,top=visibleViewportTop(),focus=document.activeElement;
  // Use the closest visible stable row, preferring the topmost visible
  // content to a large enclosing list. Keep alternatives when a row is removed.
  const anchors=[...page.querySelectorAll(viewportRows)].map(el=>({el,key:viewportKey(el),rect:el.getBoundingClientRect()}))
    .filter(a=>a.key&&a.rect.height>0&&a.rect.bottom>top&&a.rect.top<window.innerHeight&&!a.el.closest("dialog"))
    .sort((a,b)=>{
      const aAbove=a.rect.top<=top,bAbove=b.rect.top<=top;
      return aAbove!==bAbove?(aAbove?-1:1):aAbove?b.rect.top-a.rect.top:a.rect.top-b.rect.top;
    });
  const closedRect=closing?.getBoundingClientRect();
  // If the content under the viewport itself is being collapsed, return to
  // its own control. If the user has scrolled elsewhere during a save,
  // preserve that location instead.
  const returnHere=!!(returnTo&&closedRect&&closedRect.top<top&&closedRect.bottom>top);
  const restoreFocus=!!(closing&&(closing.contains(focus)||returnTo&&focus?.matches(returnTo)));
  viewportMutationDepth++;
  try{return change();}
  finally{
    viewportMutationDepth--;
    restoreSource?.();
    if(page.isConnected&&!page.hidden&&page===field(activePage)){
      const target=returnTo&&page.querySelector(returnTo);
      let desired=y;
      if(returnHere&&target?.getClientRects().length)
        desired=window.scrollY+target.getBoundingClientRect().top-top;
      else if(y>0){
        for(const anchor of anchors){
          const current=anchor.el.isConnected&&page.contains(anchor.el)?anchor.el:page.querySelector(anchor.key);
          if(!current?.getClientRects().length)continue;
          const rect=current.getBoundingClientRect();
          if(rect.height<=0)continue;
          // A shortened card may no longer contain the previous offset.
          // In that case keep the next surviving visible row, not a random
          // position below it.
          if(anchor.rect.top<top&&rect.height<=top-anchor.rect.top)continue;
          desired=window.scrollY+rect.top-anchor.rect.top;
          break;
        }
      }
      if(restoreFocus&&target?.getClientRects().length)target.focus({preventScroll:true});
      else if(focus?.isConnected&&focus!==document.body&&document.activeElement===document.body&&focus.getClientRects().length)
        focus.focus({preventScroll:true});
      const max=Math.max(0,document.scrollingElement.scrollHeight-window.innerHeight);
      desired=Math.min(max,Math.max(0,desired));
      if(Math.abs(window.scrollY-desired)>0.5)window.scrollTo({top:desired,behavior:"instant"});
    }
  }
}
function removeNotice(node){
  preserveViewport(()=>{if(node.contains(document.activeElement))document.activeElement.blur();node.remove();});
}
// Mouse interaction with a transient overlay should not move focus to an
// element that is about to disappear. Keyboard activation remains supported.
const notificationDock=field("notification-dock");
const dashboardTopbar=document.querySelector(".topbar");
function alignNotificationDock(){
  const toolbar=document.querySelector(".dashboard-page[data-reading]:not([hidden],[data-reading=feed]) .reader-heading");
  const bottom=toolbar?Math.ceil(toolbar.getBoundingClientRect().bottom):getComputedStyle(dashboardTopbar).position==="sticky"?
    Math.ceil(dashboardTopbar.getBoundingClientRect().bottom):0;
  notificationDock.style.setProperty("--notification-header-bottom",bottom+"px");
}
window.addEventListener("scroll",alignNotificationDock,{passive:true});
notificationDock.addEventListener("mousedown",event=>{
  if(event.target.closest("button")&&event.button===0)event.preventDefault();
});
const notificationScroll=field("notification-scroll"),notificationStack=field("notification-stack"),
  notificationPages=field("notification-pages"),earlierNotifications=field("notifications-earlier"),
  laterNotifications=field("notifications-later");
function updateNotificationPages(){
  const overflow=notificationStack.scrollHeight>notificationDock.clientHeight;
  const hidden=!overflow;
  if(notificationPages.hidden!==hidden){
    notificationPages.hidden=hidden;
    notificationScroll.tabIndex=overflow?0:-1;
    if(overflow)window.addEventListener("wheel",scrollNotifications,{passive:false,capture:true});
    else window.removeEventListener("wheel",scrollNotifications,true);
  }
  earlierNotifications.disabled=notificationScroll.scrollTop<=1;
  laterNotifications.disabled=notificationScroll.scrollTop+notificationScroll.clientHeight>=notificationScroll.scrollHeight-1;
}
const notificationResize=new ResizeObserver(updateNotificationPages);
notificationResize.observe(notificationDock);
notificationResize.observe(notificationStack);
notificationScroll.addEventListener("scroll",updateNotificationPages);
earlierNotifications.onclick=()=>notificationScroll.scrollBy(0,-notificationScroll.clientHeight*.8);
laterNotifications.onclick=()=>notificationScroll.scrollBy(0,notificationScroll.clientHeight*.8);
// The text is click-through, so a wheel event there lands on the workspace.
// Route vertical scrolling inside an overflowing dock to its list.
function scrollNotifications(event){
  if(event.ctrlKey||Math.abs(event.deltaX)>=Math.abs(event.deltaY)||
     notificationScroll.contains(event.target)||event.target.closest?.("dialog[open],[popover]"))return;
  const rect=notificationScroll.getBoundingClientRect();
  if(event.clientX<rect.left||event.clientX>=rect.right||event.clientY<rect.top||event.clientY>=rect.bottom)return;
  const mode=event.deltaMode;
  const unit=mode===WheelEvent.DOM_DELTA_PAGE?notificationScroll.clientHeight:
    mode===WheelEvent.DOM_DELTA_LINE?parseFloat(getComputedStyle(notificationScroll).lineHeight):1;
  event.preventDefault();notificationScroll.scrollBy(0,event.deltaY*unit);
}

// Defer irreversible actions; the original fenced request is sent only
// after the undo window. Pending server mutations survive reloads.
const undoActions=new Map();
function undoScope(){return browserSession?.installation+"|"+selectedCollection;}
function undoPending(key){return [...undoActions.values()].some(a=>a.scope===undoScope()&&a.keys.includes(key));}
function syncUndoRows(){
  desk.queueChanged();
  preserveViewport(()=>{
    for(const row of document.querySelectorAll("[data-candidate],[data-source-id],[data-undo-key]")){
      const key=row.dataset.undoKey||(row.dataset.candidate?"stage:"+row.dataset.candidate:"library:"+row.dataset.sourceId);
      if(row.toggleAttribute("data-undo-pending",undoPending(key)))row.closest("dialog.source-inspector")?.close();
    }
    for(const row of document.querySelectorAll("#classification-results [data-result-audit]"))syncResultUndo(row);
  });
}
function cancelPendingUndo(){
  for(const action of [...undoActions.values()])if(!action.submitted)action.cancel();
}
window.addEventListener("pagehide",cancelPendingUndo);
// The history and the toolbar share the same actions. Only the dialog needs
// a clock. Each request retains its own deadline, including across reloads.
let undoSequence=0,undoTicker;
function announce(message){field("routine-status").textContent=message;}
function undoCountdown(){
  for(const action of undoActions.values()){
    if(action.submitted)continue;
    const seconds=Math.max(0,Math.ceil((action.deadline-Date.now())/1000));
    action.time.textContent=(action.keys.length?"Executes in ":"Undo expires in ")+seconds+"s";
  }
}
function syncUndoControls(){
  const count=field("undo-count"),latest=field("undo-latest"),history=field("undo-actions");
  const size=history.childElementCount;
  count.textContent=String(size);
  count.title="Undo history ("+size+")";
  count.setAttribute("aria-label",count.title);
  latest.title=size?"Undo (u) · "+history.firstElementChild.getAttribute("aria-label"):"No actions to undo";
  count.disabled=latest.disabled=!size;
  if(!size)field("undo-dialog").close();
}
field("undo-count").onclick=()=>{
  undoCountdown();
  DardaUI.openDialog(field("undo-dialog"));
  clearInterval(undoTicker);undoTicker=setInterval(undoCountdown,1000);
};
field("undo-dialog").addEventListener("close",()=>clearInterval(undoTicker));
field("undo-latest").onclick=()=>field("undo-actions").querySelector("button")?.click();
function registerUndo(label,keys,cancel,reverse,{id,deadline,order=++undoSequence,subject}){
  undoSequence=Math.max(undoSequence,order);
  const row=document.createElement("div"),body=append(row,"div","");
  row.className="undo-action";row.setAttribute("aria-label",label);
  append(body,"span",label);
  if(subject){
    if(subject.title)append(body,"strong",subject.title);
    if(subject.byline)append(body,"small",subject.byline);
  }
  const time=append(body,"small","");
  const action={scope:undoScope(),keys,cancel,row,time,deadline,order,submitted:false,subject};
  button(row,"Undo",()=>{
    if(action.submitted||undoActions.get(id)!==action||action.scope!==undoScope()||sessionSuspended||Date.now()>=deadline)return;
    field("undo-dialog").close();
    return reverse();
  },"quiet");
  // Requests may finish out of order. The last action taken wins.
  const history=field("undo-actions");
  let before=null;
  for(const prior of undoActions.values()){
    if(!prior.submitted&&prior.order<order&&(!before||before.order<prior.order))before=prior;
  }
  history.insertBefore(row,before?.row||null);
  undoActions.set(id,action);
  if(field("undo-dialog").open)undoCountdown();
  syncUndoControls();
  return action;
}
function actionFailure(label,error,{subject,area}={}){
  const heading=subject?.title&&label!==subject.title?label+" · "+subject.title:label;
  const detail=error?.code==="workspace_conflict"&&area?
    "This request no longer matches the current state. Open "+area+" and check the latest status before trying again.":
    error?.message||"No specific reason was available. Check the latest status in "+(area||"the current view")+" before retrying.";
  return heading+" · Not confirmed. "+detail+(error?.recovery?" "+error.recovery:"");
}
function deferDestructive(label,keys,run,refresh,options){
  if(keys.some(undoPending))throw Error("This item already has a pending action.");
  const {deadline,id,persisted=false,onFinish=()=>{},onUndo=()=>{}}=options;
  const scope=undoScope();
  const finish=(forget=true)=>preserveViewport(()=>{
    clearTimeout(timer);undoActions.delete(id);if(forget)onFinish();action.row.remove();syncUndoControls();syncUndoRows();
    if(activePage==="library-page")syncLibrarySelection();
  });
  const action=registerUndo(label,keys,()=>finish(!persisted),()=>{onUndo();finish();},{...options,id,deadline});
  const timer=setTimeout(async()=>{
    if(scope!==undoScope()||sessionSuspended){finish(!persisted);return;}
    action.submitted=true;action.row.remove();syncUndoControls();
    for(const row of document.querySelectorAll("#classification-results [data-result-audit]"))syncResultUndo(row);
    try{await run();}
    catch(error){
      if(scope===undoScope()&&!sessionSuspended){
        field("notice").classList.add("error");field("status").textContent=actionFailure(label,error,options);
      }
    }
    finally{
      // Keep the row hidden until the authoritative refresh has completed.
      // Unhiding then removing it causes a layout jump above the viewport.
      if(scope===undoScope()&&!sessionSuspended)try{await refresh();}catch{/* next refresh reconciles */}
      finish(!persisted||scope===undoScope()&&!sessionSuspended);
    }
  },Math.max(0,deadline-Date.now()));
  syncUndoRows();
  if(deadline>Date.now())announce(label+". Press u to cancel.");
}
function offerUndo(label,undo,options){
  const {deadline,id,persisted=false,onFinish=()=>{}}=options;
  const finish=(forget=true)=>{
    clearTimeout(timer);undoActions.delete(id);if(forget)onFinish();action.row.remove();syncUndoControls();
  };
  const action=registerUndo(label,[],()=>finish(!persisted),async()=>{
    finish();
    try{await undo();}
    catch(error){throw Object.assign(Error(actionFailure("Undo · "+label,error,options)),{actionNotice:true});}
  },{...options,id,deadline});
  const timer=setTimeout(()=>finish(),Math.max(0,deadline-Date.now()));
  action.forget=finish;
}
function append(parent, tag, text) {
  const element = document.createElement(tag);
  if(text instanceof Node)element.append(text);
  else element.textContent=text;
  parent.append(element);
  return element;
}
function button(parent,label,fn,kind="") {
  const el=append(parent,"button",label);el.type="button";el.className=kind;
  if(/^(delete|discard|purge|revoke|withdraw|reject topic|reject globally|remove (author|account|example|subscription|source|tag|mapping|policy))\b/i.test(label))el.classList.add("danger");
  el.onclick=report(fn,typeof label==="string"?label:undefined);return el;
}
function withoutDocumentImages(markdown){
  if(!/!\[|\[View image on X\]|<img\b/i.test(markdown))return markdown;
  const imageFile=/\.(?:avif|bmp|gif|hei[cf]|jpe?g|png|svg|tiff?|webp)(?:[?#].*)?$/i;
  const referenceName=value=>value.trim().replace(/\s+/g," ").toLowerCase();
  const definition=/^ {0,3}\[([^\]\r\n]+)\]:/;
  const source=markdown.split("\n");
  const definitions=new Set(), fenced=new Set();
  let fence="";
  for(const [index,line] of source.entries()){
    const marks=line.match(/^(?: {0,3}>[ \t]?)* {0,3}(`{3,}|~{3,})([^\r]*)/);
    if(marks||fence){
      fenced.add(index);
      if(!fence)fence=marks[1];
      else if(marks&&marks[1][0]===fence[0]&&marks[1].length>=fence.length&&!marks[2].trim())fence="";
    }else{
      const match=line.match(definition);
      if(match)definitions.add(referenceName(match[1]));
    }
  }
  const removedReferences=new Set();
  function closing(line,at,open,close){
    let depth=1;
    for(let i=at+1;i<line.length;i++){
      if(line[i]==="\\")i++;
      else if(open==="("&&depth===1&&line[i]==="<"&&/^\s*$/.test(line.slice(at+1,i))){
        i=line.indexOf(">",i+1);
        if(i<0)return -1;
      }
      else if(open==="("&&depth===1&&/["']/.test(line[i])&&/\s/.test(line[i-1])){
        const quote=line[i];
        for(i++;i<line.length&&line[i]!==quote;i++)if(line[i]==="\\")i++;
      }
      else if(line[i]===open)depth++;
      else if(line[i]===close&&!--depth)return i+1;
    }
    return -1;
  }
  const lines=[],protectedLines=new Set();
  for(const [index,line] of source.entries()){
    if(fenced.has(index)){
      protectedLines.add(lines.length);
      lines.push(line);continue;
    }
    const markers=/\\.|`+|!\[\[|!\[|\[View image on X\]|<img\b/gi;
    let next, cursor=0, text="";
    while((next=markers.exec(line))){
      const start=next.index,token=next[0],tail=markers.lastIndex;
      let end=-1;
      if(token[0]==="\\")continue;
      if(token[0]==="`"){
        const close=line.indexOf(token,tail);
        if(close!==-1)markers.lastIndex=close+token.length;
        continue;
      }
      if(token==="![["){
        const close=line.indexOf("]]",tail);
        const target=line.slice(tail,close).split("|",1)[0].trim();
        if(close>=0&&(imageFile.test(target)||/^docsrc-asset:[a-f0-9]{64}$/i.test(target)))end=close+2;
      }else if(token[0]==="<"){
        const tag=line.slice(start).match(/^<img\b(?:[^>"']|"[^"]*"|'[^']*')*>/i);
        if(tag)end=start+tag[0].length;
      }else{
        const label=token==="!["?closing(line,start+1,"[","]"):tail;
        if(label>=0&&line[label]==="(")end=closing(line,label,"(",")");
        else if(token==="!["&&label>=0){
          const explicit=line[label]==="["?closing(line,label,"[","]"):label;
          const reference=referenceName((explicit>label?line.slice(label+1,explicit-1):"")||line.slice(tail,label-1));
          if(explicit>=0&&definitions.has(reference)){
            end=explicit;
            removedReferences.add(reference);
          }
        }
      }
      if(end<0)continue;
      text+=line.slice(cursor,start);
      cursor=markers.lastIndex=end;
    }
    text+=line.slice(cursor);
    if(!cursor||text.trim())lines.push(text);
  }
  if(!removedReferences.size)return lines.join("\n");
  // A reference can be shared by an image and an ordinary link. Keep that
  // definition if anything in the copied body still uses it.
  const remainingReferences=new Set(lines.flatMap((line,index)=>protectedLines.has(index)?[]:
    [...line.matchAll(/\[([^\]\r\n]+)\](?![:(])/g)].map(match=>referenceName(match[1]))));
  return lines.filter((line,index)=>{
    if(protectedLines.has(index))return true;
    const match=line.match(definition);
    const label=match&&referenceName(match[1]);
    return !removedReferences.has(label)||remainingReferences.has(label);
  }).join("\n");
}
async function copyPlainText(content){
  if(navigator.clipboard?.write&&typeof ClipboardItem==="function"){
    const data=content.then(value=>new Blob([value],{type:"text/plain"}));
    await Promise.all([data,navigator.clipboard.write([new ClipboardItem({"text/plain":data})])]);
  }else{
    const value=await content;
    if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(value);
    else{
      const input=append([...document.querySelectorAll("dialog[open]")].at(-1)||document.body,"textarea","");input.value=value;input.readOnly=true;
      input.className="clipboard-copy-buffer";
      try{input.select();if(!document.execCommand("copy"))throw Error("Clipboard access is unavailable.");}
      finally{input.remove();}
    }
  }
}
function documentCopyControl(parent,title,read){
  const control=button(parent,"",async()=>{
    const scope=undoScope();
    const content=Promise.resolve(read()).then(value=>{
      if(scope!==undoScope())throw Error("Collection changed. Open the document and retry.");
      const text=withoutDocumentImages(value);
      if(!text.trim())throw Error("This document has no text to copy.");
      return text;
    });
    control.disabled=true;
    try{
      await copyPlainText(content);
      announce("Text copied.");
      control.dataset.copied="true";
      clearTimeout(control.copyTimer);
      control.copyTimer=setTimeout(()=>delete control.dataset.copied,1500);
    }finally{control.disabled=false;}
  },"document-copy icon-button");
  control.title="Copy text";control.setAttribute("aria-label","Copy text for "+title);
  const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
  svg.setAttribute("viewBox","0 0 20 20");svg.setAttribute("aria-hidden","true");
  const path=document.createElementNS(svg.namespaceURI,"path");
  path.setAttribute("d","M7 7h10v10H7zM13 7V3H3v10h4");svg.append(path);control.append(svg);
}
async function savedDocumentText(version){
  const value=await call(version+"/markdown",undefined,undefined,true);
  return value.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n(?:\r?\n)?/,"");
}
const {closeDialogs:closeDashboardDialogs,openDialog:showDashboardDialog}=DardaUI;
function confirmDashboardAction(title,message,accept,{destructive=false}={}){
  const dialog=append(document.body,"dialog","");
  dialog.setAttribute("aria-label",title);
  append(dialog,"h3",title);
  append(dialog,"p",message);
  const actions=panelActions(dialog);
  button(actions,"Cancel",()=>dialog.close()).setAttribute("autofocus","");
  button(actions,accept,()=>dialog.close("confirmed"),destructive?"danger":"primary");
  return new Promise(resolve=>{
    dialog.addEventListener("close",()=>{
      dialog.remove();
      resolve(dialog.returnValue==="confirmed");
    },{once:true});
    showDashboardDialog(dialog);
  });
}
function clearableSearch(input,onClear=null){
  if(input.parentElement.classList.contains("clearable-search"))return;
  if(!input.hasAttribute("placeholder"))input.placeholder=" ";
  const wrap=document.createElement("span");wrap.className="clearable-search";
  input.before(wrap);wrap.append(input);
  const clear=button(wrap,"",()=>{
    input.value="";input.dispatchEvent(new Event("input",{bubbles:true}));
    input.dispatchEvent(new Event("change",{bubbles:true}));input.focus();
    if(onClear)onClear();else input.form?.requestSubmit();
  },"search-clear");
  const icon=append(clear,"span","");icon.className="search-clear-icon";icon.setAttribute("aria-hidden","true");
  const name=input.getAttribute("aria-label")||input.closest("label")?.firstChild?.textContent.trim()||"search";
  clear.setAttribute("aria-label","Clear "+name.toLowerCase());clear.title="Clear "+name.toLowerCase();
}
function panelToggleState(control,expanded,label,closeLabel){
  control.classList.add("panel-toggle");
  control.setAttribute("aria-expanded",String(expanded));
  control.textContent=expanded?closeLabel:label;
}
function link(parent,label,url,download=false) {
  const a=append(parent,"a",label);a.href=scopedPath(url);
  if(download)a.download="";else {a.target="_blank";a.rel="noopener noreferrer";}
  parent.append(document.createTextNode(" "));
  return a;
}



function humanLabel(value) {
  const text=String(value).replace(/_/g," ");
  return text.charAt(0).toUpperCase()+text.slice(1);
}
const formatNumber=n=>Number(n??0).toLocaleString();
function compactCount(n){
  const units=["","k","m","b","t"];
  let value=n,index=0;
  while(value>=1000&&index<units.length-1){value/=1000;index++;}
  if(!index)return formatNumber(n);
  value=Math.round(value*10)/10;
  if(value>=1000&&index<units.length-1){value/=1000;index++;}
  return String(value)+units[index];
}
let navigationCountRequest=0,navigationCountBusy=false,navigationCountCollection=null;
let navigationStagingConfirmed=null,navigationReconcileQueued=false;
const navigationPendingDiscards=new Map();
function invalidateNavigationCount(){
  navigationCountRequest++;navigationCountBusy=false;
}
function reconcileNavigationSoon(){
  if(navigationReconcileQueued)return;
  navigationReconcileQueued=true;
  queueMicrotask(()=>{navigationReconcileQueued=false;void refreshNavigationCounts(true);});
}
function clearNavigationCounts(){
  navigationStagingConfirmed=null;
  for(const section of ["staging","library"]){
    setNavigationCount(section,"",0,"");
  }
}
function setNavigationCount(section,label,count,title){
  if(section==="staging"&&field("queue-inbox")){
    field("queue-inbox").hidden=!count;field("queue-inbox").textContent=label;
  }
  for(const location of ["nav","shortcut"]){
    const el=field(section+"-"+location+"-count");
    el.textContent=label;el.hidden=!count;el.title=title;
  }
}
function pendingNavigationDiscards(){
  return [...navigationPendingDiscards.values()].filter(entry=>entry.scope===undoScope()&&!entry.committed);
}
function renderNavigationStaging(){
  if(navigationStagingConfirmed===null||navigationCountCollection!==selectedCollection)return null;
  const pending=pendingNavigationDiscards().filter(entry=>entry.inbox).length;
  const n=Math.max(0,navigationStagingConfirmed-pending);
  setNavigationCount("staging",formatNumber(n),n,
    formatNumber(n)+" inbox candidates (ignores search filters"+(pending?"; excludes "+formatNumber(pending)+" pending discards":"")+")");
  return n;
}
function projectStageDiscards(job){
  for(const {candidate_id,state} of job.data?.requests||job.requests){
    if(state==="filtered")continue; // Set aside is not part of the badge.
    const key=job.scope+"|"+candidate_id;
    if(!navigationPendingDiscards.has(key))navigationPendingDiscards.set(key,
      {job:job.id,scope:job.scope,id:candidate_id,inbox:state==="inbox",committed:false});
  }
  invalidateNavigationCount();renderNavigationStaging();
  if(navigationStagingConfirmed===null)reconcileNavigationSoon();
}
function confirmStageDiscard(job,candidate){
  const entry=navigationPendingDiscards.get(job.scope+"|"+candidate);
  if(!entry||entry.committed||entry.scope!==undoScope())return;
  // Move a confirmed decrement from the projection to the base count,
  // unless a more recent snapshot already observed the item leaving Inbox.
  if(entry.inbox&&navigationCountCollection===selectedCollection&&navigationStagingConfirmed!==null)
    navigationStagingConfirmed=Math.max(0,navigationStagingConfirmed-1);
  entry.committed=true;entry.inbox=false;
  invalidateNavigationCount();renderNavigationStaging();
}
function finishStageDiscardProjection(job){
  for(const [key,entry] of navigationPendingDiscards)if(entry.job===job.id)navigationPendingDiscards.delete(key);
  invalidateNavigationCount();renderNavigationStaging();
  reconcileNavigationSoon();
}
async function refreshNavigationCounts(force=false){
  const collection=selectedCollection;
  if(collection!==navigationCountCollection){
    navigationCountCollection=collection;invalidateNavigationCount();clearNavigationCounts();
  }
  if(!collection||sessionSuspended||document.hidden||navigationCountBusy&&!force)return;
  const request=++navigationCountRequest;
  const pending=pendingNavigationDiscards();
  navigationCountBusy=true;
  try{
    const options={};
    if(pending.length)options.pending_discards=pending.map(entry=>entry.id);
    if(activePage==="library-page")options.include_library_sequence=true;
    if(activePage==="staging-page"&&stageView!=="audit")options.staging_view=stageView;
    const deliveries=pendingDeliveryCards();
    if(deliveries.length)options[deliveries[0].kind+"_delivery"]=deliveries.map(entry=>entry.id);
    const counts=await call("/api/v2/navigation-counts",Object.keys(options).length?options:undefined);
    if(request!==navigationCountRequest||collection!==selectedCollection||sessionSuspended)return;
    if(Number.isSafeInteger(counts.staging)&&counts.staging>=0&&(!pending.length||Array.isArray(counts.pending_inbox))){
      navigationStagingConfirmed=counts.staging;
      if(pending.length){
        const matched=new Set(counts.pending_inbox);
        for(const entry of pending)entry.inbox=matched.has(entry.id);
      }
    }
    if(Number.isSafeInteger(counts.library)&&counts.library>=0){
      setNavigationCount("library",compactCount(counts.library),counts.library,formatNumber(counts.library)+" active documents");
    }
    if(Number.isSafeInteger(counts.library_sequence))void refreshOpenLibrary(counts.library_sequence);
    refreshDeliveryBadges(deliveries,counts);
    const displayed=renderNavigationStaging();
    if(typeof counts.staging_snapshot==="string")void refreshOpenStage(options.staging_view,counts.staging_snapshot);
    return displayed===null?counts:{...counts,staging:displayed};
  }catch{/* Do not replace the last confirmed count with a guessed zero. */}
  finally{if(request===navigationCountRequest)navigationCountBusy=false;}
}
setInterval(()=>{
  void refreshNavigationCounts();
  void refreshStageClassification();
  if(activePage==="consumers-page"&&selectedCollection&&!document.hidden&&!sessionSuspended&&
     !field("consumer-audit-results").hasAttribute("aria-busy"))
    void consumerAudit(consumerAuditOffset,{background:true});
},3000);

function pendingDeliveryCards(){
  const library=activePage==="library-page";
  if(!library&&activePage!=="staging-page")return [];
  const panel=field(library?"library-results":"results"),items=[];
  for(const card of panel.querySelectorAll(library?".library-card[data-source-id]":".stage-card[data-candidate]")){
    const item=card.documentItem;
    const state=library?item.forwarding_state:item.delivery;
    const pending=library?["queued","waiting"].includes(state):state?.pending||state?.waiting;
    if(!pending)continue;
    const rect=card.getBoundingClientRect();
    if(!rect.height||rect.bottom<=0||rect.top>=innerHeight)continue;
    items.push({card,item,state,kind:library?"library":"staging",id:library?item.source_id:item.candidate_id});
    if(items.length===100)break;
  }
  return items;
}
function refreshDeliveryBadges(deliveries,counts){
  const changes=[];
  for(const {card,item,state,kind,id} of deliveries){
    const values=counts[kind+"_delivery"];
    if(activePage!==kind+"-page"||!card.isConnected||!values||!Object.hasOwn(values,id))continue;
    const next=values[id];
    if(kind==="library"){
      const badge=card.querySelector(".library-forward-status");
      if(badge&&item.forwarding_state===state&&next!==state&&!libraryForwarding.has(libraryForwardingKey(undoScope(),item)))
        changes.push(()=>{item.forwarding_state=next;showLibraryForwardStatus(badge,next);});
    }else if(item.delivery===state&&JSON.stringify(state)!==JSON.stringify(next)&&!stageItemBusy(id)){
      const badges=card.querySelector(".stage-delivery-badges");
      if(badges)changes.push(()=>{
        item.delivery=next;badges.replaceChildren();deliveryBadges(badges,next,item.forwarding_approved||item.state==="forwarded");
      });
    }
  }
  if(changes.length)preserveViewport(()=>changes.forEach(update=>update()));
}
function formatBytes(n) {
  if(!Number.isFinite(n)||n<0)return "—";
  const units=["B","KiB","MiB","GiB","TiB"];
  let i=0;
  while(n>=1024&&i<units.length-1){n/=1024;i++;}
  return n.toLocaleString(undefined,{maximumFractionDigits:i?1:0})+" "+units[i];
}
const shortDateFormat=new Intl.DateTimeFormat(undefined,{dateStyle:"medium",timeStyle:"short"});
const exactDateFormat=new Intl.DateTimeFormat(undefined,{dateStyle:"medium",timeStyle:"medium"});
function absoluteDate(value) {
  if(!value)return "—";
  const date=new Date(value);
  return Number.isNaN(date.getTime())?String(value):shortDateFormat.format(date);
}
function shortDate(value,now=Date.now()){
  if(!value)return "—";
  const seconds=Math.floor((now-new Date(value).getTime())/1000);
  if(!(seconds>=0&&seconds<86400))return absoluteDate(value);
  if(seconds===0)return "Just now";
  if(seconds<60)return seconds+" sec ago";
  const minutes=Math.floor(seconds/60),hours=Math.floor(minutes/60),remainder=minutes%60;
  return (hours?hours+" h"+(remainder?" "+remainder+" min":""):minutes+" min")+" ago";
}
// Keep frequently refreshed table cells to one short time unit. Exact
// timestamps and ordering still come from the underlying <time> element.
function compactTime(value,now=Date.now(),slot=false){
  const delta=new Date(value).getTime()-now;
  if(!Number.isFinite(delta))return "—";
  if(slot&&delta<=0)return "Now";
  if(!slot&&delta<=-86400000)return absoluteDate(value);
  const seconds=Math.abs(delta)/1000;
  if(seconds<1)return "Now";
  const [scale,unit]=seconds<60?[1,"sec"]:seconds<3600?[60,"min"]:seconds<86400?[3600,"h"]:[86400,"d"];
  const duration=Math.max(1,Math.floor(seconds/scale))+" "+unit;
  return delta>0?"in "+duration:duration+" ago";
}
function compactStamp(value,before="",after=""){
  return dateStamp(value,before,after,"compact");
}
function slotStamp(value,before=""){
  return dateStamp(value,before,"","slot");
}
function dateStamp(value,before="",after="",mode=""){
  // A calendar date without a clock has no reliable age in hours.
  if(typeof value==="string"&&!/\d{1,2}:\d{2}/.test(value))return before+(value||"—")+after;
  const date=new Date(value);
  if(!value||!Number.isFinite(date.getTime()))return before+absoluteDate(value)+after;
  const node=document.createElement("time");
  node.dateTime=date.toISOString();node.dataset.relative=mode;node.title=exactDateFormat.format(date);
  node.textContent=mode?compactTime(date,Date.now(),mode==="slot"):shortDate(date);
  if(!before&&!after)return node;
  const fragment=document.createDocumentFragment();fragment.append(before,node,after);return fragment;
}
setInterval(()=>{
  if(document.hidden)return;
  const now=Date.now();
  for(const node of document.querySelectorAll("time[data-relative]")){
    const mode=node.dataset.relative;
    const text=mode?compactTime(node.dateTime,now,mode==="slot"):(node.dataset.prefix||"")+shortDate(node.dateTime,now);
    if(node.textContent!==text)node.textContent=text;
  }
},1000);
function badge(parent,value,tone) {
  const el=append(parent,"span",humanLabel(value));
  el.className="state-pill";
  el.dataset.tone=tone||(["active","enabled","saved","succeeded","ready","acked","healthy","complete","committed","approved"].includes(value)?"good":
    ["failed","uncertain","error","blocked","revoked"].includes(value)?"danger":
    ["pending","staged","inbox","partial","running","leased","provisional","review-new","review-all","continuation"].includes(value)?"warn":"neutral");
  return el;
}
function quietText(parent,text) { const p=append(parent,"p",text);p.className="muted";return p; }
function documentDate(value){
  const day=value?.slice(0,10);
  return day&&/^\d{4}-\d{2}-\d{2}$/.test(day)?day:"";
}
function documentFacet(parent,view,facet,value,label=value){
  if(!value){parent.append(label);return;}
  const facetLink=append(parent,"a",label);
  facetLink.setAttribute("aria-label","Filter by "+facet+" "+value);
  if(view==="research"||view==="review"){
    facetLink.href=view==="research"?"#research-form":"#semantic-review-filter";
    facetLink.onclick=report(async()=>{
      if(view==="review"){
        if(!await canReloadReview())return;
        field("semantic-review-query").value="author:"+value;
        await reviewPanel();
      }else{
        if(facet==="author")field("research-author").value=value;
        else field("research-since").value=field("research-until").value=value;
        await researchSearch();
      }
    });
    return;
  }
  const route=new URLSearchParams(location.hash.slice(1));
  if(view==="library"&&activeLibraryTab==="tags"){
    route.set("library","sources");
    if(librarySelectedTag)route.set("library-tag",librarySelectedTag);
    if(libraryTagOrigin()!=="all")route.set("library-origin",libraryTagOrigin());
    route.delete("tag-path");route.delete("tag-origin");
  }
  if(facet==="author")route.set(view+"-author",value);
  else{route.set("library-since",value);route.set("library-until",value);}
  facetLink.href="#"+route;
}
function documentMetaLine(parent,view,authors,date,filterDate=date){
  const line=quietText(parent,"");
  if(date)documentFacet(line,view,"date",view==="review"?null:documentDate(filterDate),dateStamp(date));
  for(const author of authors){
    if(line.hasChildNodes())line.append(" · ");
    documentFacet(line,view,"author",author);
  }
}
function emptyState(parent,text) { const el=append(parent,"p",text);el.className="empty-state";return el; }
function detailList(parent,entries) {
  const dl=append(parent,"dl","");dl.className="detail-list";
  for(const [key,value] of entries){
    append(dl,"dt",key);
    append(dl,"dd",value==null||value===""?"—":typeof value==="boolean"?(value?"Yes":"No"):value);
  }
  return dl;
}
function collapsible(parent,title) {
  const el=append(parent,"details","");el.className="disclosure";
  append(el,"summary",title);return el;
}
function tableRows(parent,label,headers,rows,decorate) {
  const wrap=append(parent,"div","");wrap.className="table-scroll";
  wrap.tabIndex=0;
  wrap.setAttribute("role","region");
  wrap.setAttribute("aria-label",label);
  dataTable(wrap,label,headers,rows,decorate);
  return wrap;
}
// Keep numeric and timestamp comparisons independent of presentation, including
// localized counts, relative elapsed times and cells containing extra controls.
const sortCell=(display,key)=>({display,key});
const tableCount=n=>sortCell(formatNumber(n),n);
function dataTable(parent,label,headers,rows,decorate){
  const table=append(parent,"table",""),head=append(append(table,"thead",""),"tr","");
  headers.forEach(h=>append(head,"th",h));
  const body=append(table,"tbody","");
  rows.forEach((values,i)=>{
    const row=append(body,"tr","");
    for(const value of values){
      if(value&&Object.hasOwn(value,"display")){
        append(row,"td",value.display??"—").sortKey=value.key;
      }else append(row,"td",value??"—");
    }
    decorate?.(row,i);
  });
  for(const time of table.querySelectorAll('time[data-relative=""]')){
    time.dataset.relative="compact";
    time.textContent=compactTime(time.dateTime);
  }
  desk.sortTable(table,label,{value:(row,name,index)=>{
    const cell=row.cells[index];
    if("sortKey" in cell)return cell.sortKey;
    const stamp=cell.querySelector("time[datetime]");
    return stamp?Date.parse(stamp.dateTime):cell.textContent.trim();
  }});
}
function tagList(parent,tags) {
  if(!tags?.length){quietText(parent,"No tags.");return;}
  const box=append(parent,"div","");box.className="tag-list";
  tags.forEach(tag=>{append(box,"span",tag).className="tag";});
}
function countsRow(parent,counts,labels={}) {
  if(!counts||!Object.keys(counts).length)return;
  const box=append(parent,"div","");box.className="count-strip";
  for(const [key,n] of Object.entries(counts)){
    const metric=append(box,"div","");metric.dataset.metric=key;
    append(metric,"span",labels[key]||humanLabel(key));
    append(append(metric,"div",""),"strong",formatNumber(n));
  }
  return box;
}
function panelHeading(parent,title,tag="h3"){
  const header=append(parent,"div","");header.className="panel-heading";
  const identity=append(header,"div","");identity.className="status-title";
  append(identity,tag,title);
  return {header,identity};
}
function statSection(parent,title,{secondary=false,flat=false}={}){
  const section=append(parent,"section","");section.className="panel-stat-section";
  if(secondary)section.classList.add("secondary-stat-section");
  if(flat)section.classList.add("stat-section-flat");
  append(section,"h4",title);
  return section;
}
function panelActions(parent){
  const actions=append(parent,"div","");actions.className="toolbar panel-actions";
  return actions;
}
function metricCard(parent,label,value,caption,tone,action) {
  const card=append(parent,"section","");card.className="metric-card";card.dataset.tone=tone||"neutral";
  append(card,"p",label).className="metric-label";
  append(card,"strong",String(value)).className="metric-value";
  quietText(card,caption);
  if(action)button(card,action[0],action[1],"quiet");
  return card;
}
const {createMeter:meter,updateMeter}=DardaUI;
const progressNotices=new Map();
function noticeTime(node,at,label){
  const date=new Date(at);
  node.dateTime=date.toISOString();
  node.title=exactDateFormat.format(date);
  node.dataset.relative="";
  node.dataset.prefix=label+" ";
  node.textContent=node.dataset.prefix+shortDate(date);
  node.className="notice-time";
}
// Keep the timestamp on the notice content so replacing it cannot accidentally
// carry a previous task's timestamp over to an unrelated message.
const statusTime=append(field("status").parentElement,"time","");
new MutationObserver(()=>{
  const status=field("status"),event=status.firstElementChild?.dataset;
  if(status.textContent)noticeTime(statusTime,event?.noticeAt||Date.now(),event?.noticeLabel||"Shown");
}).observe(field("status"),{childList:true,characterData:true,subtree:true});
function progressNotice(id,title,{value=0,total=null,detail="",state="running",scope=undoScope(),stageForward=false,at=null,timeLabel="Updated"}={}){
  if(scope!==undoScope()||sessionSuspended)return;
  let notice=progressNotices.get(id);
  if(!notice){
    const card=append(field("operation-notices"),"section","");card.className="operation-notice";
    const body=append(card,"div","");
    const heading=append(body,"strong",title),message=quietText(body,"");message.setAttribute("role","status");
    const row=meter(body,title,value,total);
    const dismiss=button(card,"×",()=>{
      if(card.contains(document.activeElement))document.activeElement.blur();
      notice.dismissed=true;card.hidden=true;
    });
    dismiss.setAttribute("aria-label","Dismiss "+title+" notification");
    const time=append(body,"time","");
    notice={card,heading,message,row,dismiss,time,scope,dismissed:false};progressNotices.set(id,notice);
  }
  if(notice.heading.textContent!==title){
    notice.heading.textContent=title;
    notice.dismiss.setAttribute("aria-label","Dismiss "+title+" notification");
    notice.row.querySelector("progress").setAttribute("aria-label",title);
  }
  if(notice.state!==state||notice.message.textContent!==detail||notice.at!==at){
    noticeTime(notice.time,at||Date.now(),at?timeLabel:"Shown");
    notice.at=at;
  }
  Object.assign(notice,{state,value,total,stageForward});notice.card.dataset.state=state;
  // Routine progress belongs in Activity. Keep failures and explicit polling alerts visible.
  notice.card.hidden=notice.dismissed||!(["failed","blocked"].includes(state)||id==="scheduled-poll");
  if(notice.message.textContent!==detail)notice.message.textContent=detail;
  notice.message.hidden=!detail;
  notice.row.hidden=total==null&&state!=="running";
  updateMeter(notice.row,value,total);desk.activity();
}
function removeProgressNotice(id){
  const notice=progressNotices.get(id);
  if(notice){removeNotice(notice.card);progressNotices.delete(id);desk.activity();}
}
function clearProgressNotices(){
  for(const id of progressNotices.keys())removeProgressNotice(id);
}
function progressIsActive(prefix){
  return [...progressNotices].some(([id,notice])=>id.startsWith(prefix)&&notice.scope===undoScope()&&
    ["running","waiting"].includes(notice.state));
}
function overviewAction(parent,label,page,tab) {
  button(parent,label,()=>showPage(page,{tab}),"quiet");
}
function retainedCapacityBreakdown(capacity){
  return [[capacity.inbox_items,"Inbox"],[capacity.set_aside_items,"set aside"],
    [capacity.transient_items,"delivery copies"],[capacity.other_candidate_items,"in progress"]]
    .filter(([count])=>count>0).map(([count,label])=>formatNumber(count)+" "+label).join(" · ");
}
function renderStagingCapacity(capacity){
  const panel=field("staging-capacity");
  panel.replaceChildren();
  const stats=append(panel,"dl","");
  const metric=(label,value)=>{
    const group=append(stats,"div","");
    append(group,"dt",label);append(group,"dd",value);
  };
  metric("Retained items",formatNumber(capacity.items)+" / "+formatNumber(capacity.max_items));
  metric("Storage",formatBytes(capacity.bytes)+" / "+formatBytes(capacity.max_bytes));
  metric("Overflow",capacity.overflow_policy==="oldest-first"?"Evict Set aside first, then Inbox":"Reject overflow");
  if(capacity.evicted_count)metric("Evicted",formatNumber(capacity.evicted_count));
  const breakdown=retainedCapacityBreakdown(capacity),reason=stagingCapacityReasons(capacity);
  if(breakdown)append(panel,"div",breakdown);
  if(reason)append(panel,"div",reason).className="warning-text";
}
function stagingCapacityReasons(capacity){
  const labels={
    items:"Retained item limit reached",
    collection_bytes:"Collection storage limit reached",
    installation_bytes:"Installation staging storage limit reached",
    free_disk:"Installation disk space is low"
  };
  return (capacity.capacity_reasons||[]).map(reason=>labels[reason]).filter(Boolean).join(" · ");
}
let overviewDays=1,overviewLifetime=false;
let overviewRendered=null;
const ACTIVITY_REFRESH_MS=15000;
const activitySnapshots=new Map();
function activitySnapshot(path){
  const scope=undoScope();
  if(activitySnapshots.get(path)?.scope!==scope)
    activitySnapshots.set(path,{path,scope,data:null,loading:false,at:0,error:null});
  return activitySnapshots.get(path);
}
function currentActivitySnapshot(snapshot){
  return activitySnapshots.get(snapshot.path)===snapshot&&snapshot.scope===undoScope()&&!sessionSuspended;
}
function loadActivitySnapshot(snapshot,force){
  if(snapshot.loading)return snapshot.loading;
  if(!force&&Date.now()-snapshot.at<ACTIVITY_REFRESH_MS)return null;
  snapshot.at=Date.now();
  return snapshot.loading=(async()=>{
    try{
      const data=await call(snapshot.path+"?days=all");
      if(!currentActivitySnapshot(snapshot))return false;
      snapshot.data=data;snapshot.error=null;
    }catch(error){
      if(!currentActivitySnapshot(snapshot))return false;
      snapshot.error=error;
    }finally{snapshot.loading=false;}
    return true;
  })();
}
const overviewChartSelections=new Map();
const overviewPeriod=days=>days==="lifetime"?"Lifetime":days===1?"Last 24 hours":`Last ${days} days`;
const overviewSum=(buckets,key)=>buckets.reduce((sum,b)=>sum+(b[key]||0),0);
function overviewAge(stamp,now){
  return stamp?shortDate(stamp,now):"Never";
}
function overviewDuration(seconds){
  const minutes=Math.floor(seconds/60);
  return minutes>=1440?Math.floor(minutes/1440)+"d "+Math.floor(minutes%1440/60)+"h":connectorMinutes(minutes);
}
function overviewDue(stamp,now){
  if(!stamp)return "Not scheduled";
  const delta=Math.floor((Date.parse(stamp)-now)/1000);
  return delta<0?overviewDuration(-delta)+" overdue":delta<60?"Due now":"In "+overviewDuration(delta+59);
}
function overviewPanel(parent,key,title,action){
  const panel=append(parent,"section","");panel.className="card overview-panel";panel.dataset.scrollKey="overview-"+key;
  const heading=panelHeading(panel,title);
  if(action){const control=button(heading.header,action[0],action[1],"quiet");control.dataset.overviewFocus=key+"-action";}
  return {panel,...heading};
}
function overviewConnectorAction(kind){return ()=>showPage("connectors-page",{tab:kind});}
function openConnectorProvider(kind){
  return visitDashboardView(()=>{
    selectConnectorTab(kind);
    field("connector-tab-"+kind)?.focus({preventScroll:true});
  });
}
function connectorProviderButton(parent,kind,run){
  const label=connectorProviderName(kind);
  const control=button(parent,label,run,"quiet");
  control.classList.add("icon-label-button");
  control.setAttribute("aria-label",label);
  control.title=label;
  const icon=connectorProviderIcon(kind);
  icon.classList.add("icon-label-button-icon");
  control.replaceChildren(icon);
  append(control,"span",label).className="icon-label-button-label";
  return control;
}
function overviewConsumerDelayed(item,now){
  // A configured subscription is not a heartbeat; only actionable due work
  // on an active subscription can establish a delayed queue.
  return item.state==="active"&&item.oldest_due_at&&now-Date.parse(item.oldest_due_at)>=3600000;
}
const persistentPollFailures=3;
function temporaryProviderError(code){
  return /^(?:http_(?:408|500|502|503|504|52[0-4])|network_(?:dns|timeout|connection|io))$/.test(code);
}
function routineTimelineFailure(kind,code){
  return kind==="twitter"&&(temporaryProviderError(code)||/^http_(404|5\d\d)$/.test(code));
}
function transientFailure(code,count){
  return count>0&&count<persistentPollFailures&&temporaryProviderError(code);
}
function retryWarning(source){
  return !source.pending_batch&&source.last_poll_error?.phase!=="admission"&&
    transientFailure(source.error_code,source.failure_count);
}
function pollFailureBadge(item,source){
  if(source.provider_retry)return source.persistent_overdue?["Coverage delayed","warn"]:["Retry scheduled","neutral"];
  if(!retryWarning(source))return ["Poll failed","danger"];
  return [item.enabled&&source.enabled!==false?"Retry pending":"Temporary failure","warn"];
}
function xHealthBadge(health){
  if(health.state==="healthy"&&health.active&&health.initial_backfills===health.active)return ["Initial backfill","neutral"];
  return ({healthy:["Healthy","good"],recovering:["Recovering","info"],degraded:["Degraded","warn"],
    stalled:["Stalled","danger"],blocked:["Blocked","danger"],paused:["Paused","neutral"]})[health.state];
}
function xHealthDetail(health){
  if(health.blocked_by)return ({scheduler:"Scheduler check failed",credentials:"Access required",
    intake:"Intake remains blocked"})[health.blocked_by];
  if(health.state==="stalled")return "No successful live checks for multiple polling intervals";
  if(health.persistent_overdue)return plural(health.persistent_overdue,"author")+" at least one full interval overdue";
  return "";
}
function overviewRetryWarning(item){
  return retryWarning(item)&&item.error_codes?.every(temporaryProviderError);
}
function overviewConnectorState(item,now){
  if(!item.enabled||!item.active)return ["Paused","neutral"];
  if(item.poll_health)return xHealthBadge(item.poll_health);
  if(item.provider_pause_until&&Date.parse(item.provider_pause_until)>now)return ["Provider rate limited","danger"];
  if(item.failed_sources)return overviewRetryWarning(item)?["Retry pending","warn"]:["Polling errors","danger"];
  if(item.phase==="retry_pending")return ["Pending batch","warn"];
  if(item.provider_backoff_until&&Date.parse(item.provider_backoff_until)>now)return ["Provider backoff","warn"];
  if(item.persistent_overdue_sources)return ["Polling overdue","warn"];
  if(item.phase==="discovering"||item.phase==="admitting")return ["Polling","info"];
  if(!item.live_checked_at)return [item.initial_backfills?"Initial backfill":"Awaiting first live check","neutral"];
  return ["OK","good"];
}
const overviewIndexFailures=new Set(["provider_error","invalid_response","prepare_failed","publication_failed","blocked_sources","missing_credential","interrupted"]);
let toolCheckTimer;
function watchToolCheck(){
  clearTimeout(toolCheckTimer);
  const scope=undoScope();
  toolCheckTimer=setTimeout(async()=>{
    if(scope!==undoScope()||activePage!=="overview-page"||sessionSuspended)return;
    try{
      const health=await call("/api/v2/tool-health");
      if(scope!==undoScope()||activePage!=="overview-page")return;
      if(health.checking)watchToolCheck();
      else await overview();
    }catch{/* The next overview update will retry. */}
  },2000);
}
function showToolRemedy(issue,checked){
  const body=desk.dialog(issue.tool+" · "+issue.feature,"tool-health"),scope=undoScope();
  append(body,"strong",issue.problem);
  if(checked)quietText(body,dateStamp(checked,"Checked "));
  const list=append(body,"ol","");
  append(list,"li","Use the account and environment that run the Docsrc server.");
  append(list,"li",issue.remedy);
  if(issue.verify){
    const step=append(list,"li","Verify the command runs successfully with ");
    append(step,"code",issue.verify);
  }
  append(list,"li","Restart Docsrc if you changed its environment or PATH. Then check again.");
  const status=quietText(body,"");status.setAttribute("role","status");
  const retry=button(body,"Check again",async()=>{
    retry.disabled=true;
    status.textContent="Checking server tools…";
    try{
      let result=await call("/api/v2/tool-health",{});
      while(result.checking){
        await new Promise(resolve=>setTimeout(resolve,1000));
        if(scope!==undoScope()||!status.isConnected||!field("desk-dialog").open)return;
        result=await call("/api/v2/tool-health");
      }
      const current=result.issues.find(i=>i.tool===issue.tool);
      status.textContent=current?current.problem:issue.tool+" passed the availability check.";
      if(scope===undoScope())await overview();
    }catch{
      status.textContent="Could not check the server. Reconnect and try again.";
    }finally{retry.disabled=false;}
  });
}
function overviewIssues(data,now){
  const pulse=data.activity,index=data.index,issues=[];
  const add=(title,detail,action,run,tone="warn",provider=null)=>issues.push({title,detail,action,run,tone,provider});
  const ops=()=>showPage("operations-page",{tab:"Recovery"}),openIndex=()=>showPage("index-page");
  if(data.uncertain_vision_attempts)add("Uncertain vision requests",formatNumber(data.uncertain_vision_attempts)+" requests require explicit resolution.","Inspect operations",ops,"danger");
  if(index.catalog_missing)add("Library reconciliation needed",index.catalog_missing===1?"One document lacks a verified catalog projection.":
    formatNumber(index.catalog_missing)+" documents lack a verified catalog projection.","Inspect operations",ops,"danger");
  if(data.staging.backpressure)add("Staging capacity",stagingCapacityReasons(data.staging)||"New staging work may be blocked.","Staging limits",()=>showPage("settings-page",{tab:"Staging"}));
  const heartbeat=data.scheduler_status;
  if(data.enabled_connectors&&(heartbeat.error_code||heartbeat.delayed))add("Connector scheduler · "+(heartbeat.error_code?"check failed":"check delayed"),
    heartbeat.delayed?"Last check is delayed; the shared writer may be busy.":"Inspect the current operations and connector status.","Connectors",()=>showPage("connectors-page"),heartbeat.error_code?"danger":"warn");
  for(const item of pulse.connectors){
    if(!item.enabled)continue;
    if(item.poll_health){
      const health=item.poll_health,[state,tone]=xHealthBadge(health);
      if(health.behind||health.suspected)
        add("X / Twitter · Post freshness",freshnessSummary(health),null,overviewConnectorAction(item.kind),"warn",item.kind);
      if(tone==="danger"||tone==="warn")
        add("X / Twitter · "+state,xHealthDetail(health),null,overviewConnectorAction(item.kind),tone,item.kind);
      else if(Date.parse(item.provider_pause_until)>now)
        add("X / Twitter · Rate limited","Retry after "+shortDate(item.provider_pause_until),null,overviewConnectorAction(item.kind),"warn",item.kind);
      continue;
    }
    const parts=[];
    const failed=item.failure_count>=2&&!overviewRetryWarning(item),overdue=item.persistent_overdue_sources>0,blocked=item.phase==="retry_pending"&&!!item.error_code;
    const rateLimited=item.provider_pause_until&&Date.parse(item.provider_pause_until)>now;
    if(!(failed||overdue||blocked||rateLimited))continue;
    if(item.failed_sources)parts.push(formatNumber(item.failed_sources)+" failing · "+item.failure_count+" consecutive failures (worst)");
    if(item.overdue_sources)parts.push(formatNumber(item.overdue_sources)+" overdue · worst "+connectorMinutes(Math.ceil(item.worst_overdue_seconds/60)));
    if(blocked)parts.push("Frozen batch awaiting retry");
    if(rateLimited)parts.push("Provider cooldown until "+shortDate(item.provider_pause_until));
    add(failed?"Repeated poll failures":blocked?"Pending batch blocked":rateLimited?"Rate limited":"Polling overdue",
      parts.join(" · "),null,overviewConnectorAction(item.kind),failed||blocked||rateLimited?"danger":"warn",item.kind);
  }
  const classifier=pulse.classifier;
  if(pulse.connectors.length&&classifier.enabled&&["failed","uncertain"].includes(classifier.last_run?.state))
    add("Admission classifier · last run "+classifier.last_run.state,humanLabel(classifier.last_run.error_code||classifier.last_run.state)+" · "+overviewAge(classifier.last_run.started_at,now),"Classifier settings",overviewConnectorAction("overview"),"warn");
  if(index.schedule&&overviewIndexFailures.has(index.schedule.last_status))
    add("Automatic indexing · "+humanLabel(index.schedule.last_status),index.schedule.enabled?"Inspect the indexing schedule.":"Schedule paused; inspect the last result before resuming.","Indexing & research",openIndex,"danger");
  else if(index.schedule?.enabled&&!index.running_job&&index.schedule.due_at&&now-Date.parse(index.schedule.due_at)>=Math.max(900,index.schedule.interval_seconds*2)*1000)
    add("Automatic indexing · check overdue",overviewDue(index.schedule.due_at,now),"Indexing & research",openIndex);
  else if(index.manual_run&&["failed","blocked"].includes(index.manual_run.state)&&
      (!pulse.last_indexed_batch||Date.parse(index.manual_run.finished_at)>=Date.parse(pulse.last_indexed_batch)))
    add("Indexing run · "+index.manual_run.state,humanLabel(index.manual_run.reason||index.manual_run.state),"Indexing & research",openIndex);
  if(index.publication_intents&&!index.running_job)add("Semantic publication pending",formatNumber(index.publication_intents)+" unfinished publication operations.","Inspect operations",ops);
  for(const consumer of pulse.consumers)if(overviewConsumerDelayed(consumer,now)){
    add(consumer.name+" · delivery backlog aging",formatNumber(consumer.counts.pending||0)+" pending · oldest eligible item "+overviewDue(consumer.oldest_due_at,now),"Consumers",()=>showPage("consumers-page"));
  }
  for(const issue of data.tool_health?.issues||[]){
    issues.push({tool:issue.tool,title:issue.tool,detail:issue.feature+" · "+issue.problem,action:"How to fix",
      tone:"warn",run:()=>showToolRemedy(issue,data.tool_health.checked_at)});
  }
  return issues.sort((a,b)=>Number(b.tone==="danger")-Number(a.tone==="danger"));
}
function renderOverviewHealth(parent,data,now,preview){
  const issues=overviewIssues(data,now);
  if(!preview&&data.tool_health?.checking)watchToolCheck();
  desk.overviewStatus(data,issues,parent,{preview});
  const {panel,identity}=overviewPanel(parent,"health",issues.length?"Needs attention":"No operational alerts",["Inspect operations",()=>showPage("operations-page")]);
  panel.classList.add("overview-health");panel.dataset.tone=issues.length?"warn":"good";
  panel.hidden=!issues.length;
  if(issues.length)badge(identity,`${issues.length} ${issues.length===1?"issue":"issues"}`,"warn");
  for(const issue of issues){
    const row=append(panel,"div","");row.className="overview-alert";row.dataset.tone=issue.tone;
    const marker=append(row,"span","!");marker.className="overview-alert-marker";marker.setAttribute("aria-hidden","true");
    const body=append(row,"div","");
    if(issue.tool){
      const action=button(body,issue.title,issue.run,"quiet");
      action.disabled=preview;
      action.dataset.overviewFocus="tool-"+issue.title;
      action.title="How to fix "+issue.title;
      row.dataset.tool=issue.title;
      const fix=button(row,issue.action,issue.run,"quiet");
      fix.disabled=preview;
      fix.setAttribute("aria-label","How to fix "+issue.title);
      fix.dataset.overviewFocus="fix-"+issue.title;
    }else if(issue.provider){
      row.dataset.provider=issue.provider;
      const title=append(body,"div","");title.className="status-title";
      const action=connectorProviderButton(title,issue.provider,issue.run);
      action.dataset.overviewFocus="issue-provider-"+issue.provider;
      append(title,"strong",issue.title);
    }else{
      append(body,"strong",issue.title);
      if(issue.action!=="Inspect operations"){
        const action=button(row,issue.action,issue.run,"quiet");action.dataset.overviewFocus="issue-"+issue.title;
      }
    }
    quietText(body,issue.detail);
  }
}
const overviewIntakeSeries=[
  {key:"accepted",label:"Accepted",value:b=>b.accepted},
  {key:"rejected",label:"Set aside / discarded",value:b=>b.set_aside+b.discarded+b.evicted},
  {key:"pending",label:"Awaiting review",value:b=>b.pending_review},
  {key:"not-admitted",label:"Duplicates / suppressed",value:b=>b.not_admitted},
  {key:"other",label:"Other / unresolved",value:b=>b.unaccepted},
];
function renderOverviewChart(parent,pulse,key,title,series,unit,{compact=false,collapseEmpty=false}={}){
  const buckets=pulse.buckets,chart=append(parent,"div","");chart.className="overview-chart";
  if(compact)chart.classList.add("overview-chart-compact");
  const header=append(chart,"div","");header.className="overview-chart-heading";
  append(header,"h4",title).className="dashboard-section-label";
  const values=buckets.map(b=>series.map(s=>s.value(b)||0));
  const peak=Math.max(0,...values.map(v=>v.reduce((a,n)=>a+n,0)));
  if(!peak&&collapseEmpty){
    chart.classList.add("overview-chart-empty");
    quietText(chart,"No activity in the last "+(pulse.days===1?"24 hours":pulse.days+" days")+".");
    return;
  }
  quietText(header,unit+" / "+(pulse.bucket_seconds===3600?"hour":"day"));
  const legendItems=collapseEmpty?series.filter((_,index)=>values.some(row=>row[index]>0)):series;
  const describe=index=>series.map((item,i)=>!collapseEmpty||values[index][i]?
    formatNumber(values[index][i])+" "+item.label.toLowerCase():null).filter(Boolean).join(" · ")||"No activity";
  // Use a round integer scale without implying activity where there is none.
  const magnitude=10**Math.floor(Math.log10(Math.max(1,peak)));
  const max=Math.max(2,Math.ceil(peak/magnitude)*magnitude);
  const grid=append(chart,"div","");grid.className="overview-chart-grid";
  const scale=append(grid,"div","");scale.className="overview-chart-scale";
  append(scale,"span",formatNumber(max));append(scale,"span",formatNumber(0));
  const plot=append(grid,"div","");plot.className="overview-chart-plot";plot.style.gridTemplateColumns=`repeat(${buckets.length},minmax(0,1fr))`;
  plot.setAttribute("role","group");plot.setAttribute("aria-label",title+". Select a time slot for details.");
  const selectionKey=undoScope()+":"+pulse.days+":"+key,selectedStamp=overviewChartSelections.get(selectionKey);
  const contains=(b,stamp)=>Date.parse(b.start)<=stamp&&stamp<Date.parse(b.start)+pulse.bucket_seconds*1000;
  let selected=selectedStamp==null?buckets.length-1:buckets.findIndex(b=>contains(b,selectedStamp));
  if(selected<0)selected=buckets.length-1;
  const columns=[];
  const slotLabel=b=>absoluteDate(b.start)+" – "+absoluteDate(new Date(Date.parse(b.start)+pulse.bucket_seconds*1000));
  for(let i=0;i<buckets.length;i++){
    const column=append(plot,"button","");column.className="overview-chart-column";column.type="button";
    column.dataset.overviewFocus=key+"-slot-"+i;column.dataset.bucket=String(i);
    column.setAttribute("aria-label",slotLabel(buckets[i])+" · "+describe(i));
    for(let j=series.length-1;j>=0;j--)if(values[i][j]){
      const bar=append(column,"span","");bar.className="overview-chart-bar";bar.dataset.series=series[j].key;
      bar.style.height=(values[i][j]/max*100)+"%";
    }
    column.onclick=()=>select(i,true);
    column.onkeydown=event=>{
      const next={ArrowLeft:i-1,ArrowRight:i+1,Home:0,End:buckets.length-1}[event.key];
      if(next===undefined)return;event.preventDefault();
      const target=Math.max(0,Math.min(columns.length-1,next));select(target,true);columns[target].focus({preventScroll:true});
    };
    columns.push(column);
  }
  const axis=append(chart,"div","");axis.className="overview-chart-axis";
  append(axis,"span",pulse.days===1?"24h ago":pulse.days+"d ago");append(axis,"span",pulse.days===1?"12h ago":"");append(axis,"span","Now");
  if(series.length>1&&legendItems.length){const legend=append(chart,"div","");legend.className="overview-chart-legend";
    for(const s of legendItems){const item=append(legend,"span","");append(item,"i","").dataset.series=s.key;append(item,"span",s.label);}}
  const detail=quietText(chart,"");detail.classList.add("overview-chart-detail");
  detail.setAttribute("aria-live","polite");
  function select(i,remember=false){
    if(remember){if(i===buckets.length-1)overviewChartSelections.delete(selectionKey);
      else overviewChartSelections.set(selectionKey,Date.parse(buckets[i].start)+pulse.bucket_seconds*500);}
    columns.forEach((column,index)=>{column.setAttribute("aria-pressed",String(i===index));column.tabIndex=i===index?0:-1;});
    detail.textContent=(i===buckets.length-1?"Current slot · ":"")+slotLabel(buckets[i])+" · "+describe(i);
  }
  select(selected);
}
const activityDays=[1,7,30];
function activityPeriods(header,selected,onPeriod,includeLifetime=false){
  const periods=append(header,"div","");periods.className="dashboard-tabs overview-periods";periods.setAttribute("role","group");periods.setAttribute("aria-label","Activity period");
  let pending=null;
  for(const days of includeLifetime?[...activityDays,"lifetime"]:activityDays){
    const control=button(periods,days==="lifetime"?"Lifetime":days===1?"24h":days+"d",async()=>{
      if(pending?.button===control)return;
      pending?.button.removeAttribute("aria-busy");
      const request={button:control};pending=request;
      control.setAttribute("aria-busy","true");
      try{await onPeriod(days);}
      finally{if(pending===request){pending=null;control.removeAttribute("aria-busy");}}
    },"period-choice");
    control.setAttribute("aria-pressed",String(days===selected));control.dataset.overviewFocus="period-"+days;
  }
}
function renderIntakeActivity(panel,pulse,chartKey,{showPending=false,breakdownOpen=false}={}){
  const sum=key=>overviewSum(pulse.buckets,key),discovered=sum("discovered"),accepted=sum("accepted"),both=sum("saved_and_forwarded");
  const classified=sum("classified"),rejected=sum("set_aside")+sum("discarded")+sum("evicted");
  const saved=sum("saved_only")+both,forwarded=sum("forwarded_only")+both;
  const waiting=pulse.connectors.reduce((s,c)=>s+c.awaiting_intake,0),captions=pulse.connectors.reduce((s,c)=>s+c.waiting_captions,0);
  const hasActivity=[discovered,classified,accepted,rejected,saved,forwarded].some(Boolean);
  const labels={rejected:"Set aside / discarded",awaiting_intake:"Awaiting intake",forwarded:"Approved for forwarding"};
  if(hasActivity||showPending){
    quietText(panel,"Completed discoveries and their current outcomes").classList.add("overview-context");
    const counts=countsRow(panel,showPending?{discovered,classified,accepted,rejected,saved,forwarded,awaiting_intake:waiting}:
      {discovered,accepted,saved,forwarded},labels);
    counts.classList.add("overview-intake-strip");
    if(!showPending)counts.classList.add("overview-key-metrics");
    if(discovered)append(counts.querySelector('[data-metric="accepted"] > div'),"span",
      Math.round(100*accepted/discovered)+"% of discovered").className="metric-caption";
    if(accepted)counts.querySelector('[data-metric="accepted"] strong').classList.add("good-text");
    if(showPending&&waiting)counts.querySelector('[data-metric="awaiting_intake"] strong').classList.add("warning-text");
    counts.querySelector('[data-metric="forwarded"]').title="Includes automatic and manual approval. Some approved documents are also saved.";
  }
  renderOverviewChart(panel,pulse,chartKey,"Discovery activity",overviewIntakeSeries,"Revisions",{collapseEmpty:!showPending});
  if(hasActivity||showPending){
    let target=panel;
    if(!showPending){
      target=collapsible(panel,"Activity breakdown");
      target.classList.add("overview-breakdown");
      target.dataset.scrollKey="overview-activity-breakdown";
      target.open=breakdownOpen;
      target.firstElementChild.dataset.overviewFocus="activity-breakdown";
      countsRow(target,{classified,rejected},labels);
    }
    target.querySelector('[data-metric="classified"]').title="Connector revisions with a retained model assessment. Includes assessed staging retries.";
    const section=statSection(target,"Accepted breakdown",{secondary:true});
    countsRow(section,{saved_only:sum("saved_only"),saved_and_forwarded:both,forwarded_only:sum("forwarded_only")},
      {saved_and_forwarded:"Saved & approved for forwarding",forwarded_only:"Approved for forwarding only"});
  }
  if((!showPending&&waiting)||captions){
    const backlog=[!showPending&&waiting?formatNumber(waiting)+" awaiting intake":null,
      captions?formatNumber(captions)+" waiting for captions or replay":null];
    quietText(panel,backlog.filter(Boolean).join(" · "));
  }
}
function renderCollectionReliability(panel,pulse,chartKey,options){
  if(pulse.lifetime){
    quietText(panel,"All retained discoveries, including outstanding intake and captions").classList.add("overview-context");
    connectorIntakeRow(panel,pulse.lifetime);
  }else renderIntakeActivity(panel,pulse,chartKey,options);
}
function renderOverviewIntake(parent,pulse,breakdownOpen){
  if(!pulse.connectors.length)return;
  const {panel,header}=overviewPanel(parent,"intake","Collection reliability");
  panel.classList.add("overview-reliability");
  activityPeriods(header,pulse.lifetime?"lifetime":pulse.days,selectOverviewActivityPeriod,true);
  renderCollectionReliability(panel,pulse,"intake",{breakdownOpen});
  const classifier=pulse.classifier;
  if(!classifier.enabled&&!classifier.last_run)return;
  const footer=append(panel,"div","");footer.className="overview-classifier";
  const {header:classifierHeader,identity}=panelHeading(footer,"Admission classifier","h4");badge(identity,classifier.enabled?"Enabled":"Disabled",classifier.enabled?"good":"neutral");
  const run=classifier.last_run;
  const facts=[["Last run",run?dateStamp(run.started_at,""," · "+humanLabel(run.state)):"Never"]];
  if(classifier.enabled)facts.push(["Requests today",formatNumber(classifier.usage.requests||0)+" / "+formatNumber(classifier.daily_requests)],
    ["Input / output tokens today",formatNumber(classifier.usage.input_tokens||0)+" / "+formatNumber(classifier.usage.output_tokens||0)]);
  if(classifier.enabled||run)connectorFacts(footer,facts);
  const control=button(classifierHeader,"Classifier settings",overviewConnectorAction("overview"),"quiet");control.dataset.overviewFocus="classifier";
}
function connectorHealthBadge(identity,pulse,now){
  const degradation=pulse.connectors.filter(c=>["warn","danger"].includes(overviewConnectorState(c,now)[1])).length;
  if(degradation)badge(identity,`${degradation} degraded`,"warn");
}
function renderOverviewConnectors(parent,pulse,heartbeat,now){
  if(!pulse.connectors.length)return;
  const {panel,identity}=overviewPanel(parent,"connectors","Source connectors",["Manage connectors",overviewConnectorAction("overview")]);
  connectorHealthBadge(identity,pulse,now);
  const scheduler=append(panel,"div","");scheduler.className="overview-inline-status";
  const enabled=pulse.connectors.some(c=>c.enabled&&c.active);
  const state=!enabled?"Idle":heartbeat.error_code?"Check failed":heartbeat.delayed?"Check delayed":!heartbeat.last_check?"Starting":"Active";
  append(scheduler,"strong","Scheduler");badge(scheduler,state,!enabled||!heartbeat.last_check?"neutral":heartbeat.error_code?"danger":heartbeat.delayed?"warn":"good");
  quietText(scheduler,heartbeat.last_completed_check?dateStamp(heartbeat.last_completed_check,"Last completed check: "):"Last completed check: Never");
  quietText(scheduler,overviewPeriod(pulse.lifetime?"lifetime":pulse.days)).classList.add("overview-connector-period");
  renderConnectorHealthTable(panel,pulse,now,overviewConnectorAction);
}
function renderConnectorHealthTable(panel,pulse,now,openProvider){
  if(!pulse.connectors.length){emptyState(panel,"No source connectors configured.");return;}
  const sorted=[...pulse.connectors].sort((a,b)=>(b.worst_overdue_seconds||0)-(a.worst_overdue_seconds||0)||
    (b.overdue_sources||0)-(a.overdue_sources||0));
  const rows=sorted.map(item=>{
    const node=document.createElement("div"),title=append(node,"div","");title.className="status-title";
    const action=connectorProviderButton(title,item.kind,openProvider(item.kind));action.dataset.overviewFocus="connector-"+item.kind;
    const [state,tone]=overviewConnectorState(item,now);badge(title,state,tone);
    if(state!=="Polling"&&["discovering","admitting"].includes(item.phase))badge(title,"Polling","info");
    const parts=[`${item.active} / ${item.monitored} active`];
    if(item.poll_health?.retrying)parts.push(item.poll_health.retrying+" retrying");
    if(item.poll_health?.behind||item.poll_health?.suspected)parts.push(freshnessSummary(item.poll_health));
    if(item.initial_backfills)parts.push(plural(item.initial_backfills,"initial backfill"));
    if(item.overdue_sources)parts.push(item.overdue_sources+" overdue");
    if(item.awaiting_intake)parts.push(item.awaiting_intake+" awaiting intake");
    if(item.waiting_captions)parts.push(item.waiting_captions+" waiting for captions/replay");
    quietText(node,parts.join(" · "));
    const success=item.live_checked_at;
    const times=document.createElement("div");append(times,"strong",success?compactStamp(success):"Never");
    quietText(times,!item.enabled||!item.active?"Paused":item.live_due_at?
      (Date.parse(item.live_due_at)<=now?"Due now":slotStamp(item.live_due_at)):
      item.initial_backfills?"Initial backfill":"After current work");
    const totals=item.totals,n=totals.discovered||0,a=totals.accepted||0;
    const minimum=totals.unattributed?"≥":"";
    const value=document.createElement("div");append(value,"strong",minimum+formatNumber(a));quietText(value,n?minimum+Math.round(100*a/n)+"%":"—");
    return [sortCell(node,connectorProviderName(item.kind)),sortCell(times,Date.parse(success)),tableCount(n),sortCell(value,a)];
  });
  const table=tableRows(panel,"Connector activity",["Connector","Last live check / next live poll","Discovered","Accepted"],rows);table.classList.add("overview-connector-table");
}
function renderOverviewConsumers(parent,pulse,now){
  const active=pulse.consumers.filter(c=>c.state!=="revoked");
  if(!active.length)return;
  const {panel,identity}=overviewPanel(parent,"consumers","Consumer delivery",["Manage consumers",()=>showPage("consumers-page")]);
  const delayed=active.some(c=>overviewConsumerDelayed(c,now));
  if(delayed)badge(identity,"Delayed","warn");
  const counts=countsRow(panel,{acknowledged:overviewSum(pulse.buckets,"acknowledged"),pending:active.reduce((n,c)=>n+(c.counts.pending||0),0),leased:active.reduce((n,c)=>n+(c.counts.leased||0),0)},
    {acknowledged:"Acknowledged · "+(pulse.days===1?"24h":pulse.days+"d"),pending:"Pending now",leased:"In progress"});
  counts.classList.add("overview-secondary-strip");
  renderOverviewChart(panel,pulse,"acked","ACK activity",[{key:"accepted",label:"Acknowledged",value:b=>b.acknowledged}],"Deliveries",{compact:true,collapseEmpty:true});
  for(const consumer of active){
    const row=append(panel,"div","");row.className="overview-consumer-row";
    const left=append(row,"div",""),title=append(left,"div","");title.className="status-title";append(title,"h4",consumer.name);badge(title,consumer.state);
    const lastAck=consumer.state==="paused"?"Intentionally paused · Last ACK: ":"Last ACK: ";
    quietText(left,consumer.last_ack_at?dateStamp(consumer.last_ack_at,lastAck):lastAck+"Never");
    const right=append(row,"div","");right.className="overview-consumer-counts";const pending=append(right,"strong",formatNumber(consumer.counts.pending||0)+" pending");
    if(overviewConsumerDelayed(consumer,now))pending.classList.add("warning-text");
    quietText(right,formatNumber(consumer.counts.leased||0)+" in progress · "+formatNumber(consumer.acknowledged)+" acknowledged");
  }
  quietText(panel,"ACKs count subscription receipts, including notices, not unique documents.").classList.add("overview-history-note");
}
const indexedActivitySeries=[{key:"index",label:"Completed",value:b=>b.indexed}];
function renderOverviewIndex(parent,index,pulse,now,preview=false){
  if(!preview&&(index.running_job||["running","stopping"].includes(index.manual_run?.state)))syncIndexProgressNotices(index);
  const {panel,identity}=overviewPanel(parent,"index","Semantic indexing",["Manage indexing",()=>showPage("index-page")]);
  const schedule=index.schedule,failed=schedule&&overviewIndexFailures.has(schedule.last_status);
  badge(identity,failed?"Needs attention":index.running_job?"Running":schedule?.enabled?"Scheduled":schedule?"Paused":"Not scheduled",failed?"warn":index.running_job?"info":schedule?.enabled?"good":"neutral");
  meter(panel,"Indexed documents",index.indexed,index.active_sources,formatNumber(index.indexed)+" / "+formatNumber(index.active_sources)+(index.active_sources?" · "+Math.round(index.indexed/index.active_sources*100)+"%":""));
  quietText(panel,formatNumber(index.unindexed)+" unindexed · "+formatNumber(index.partial_sources)+" partial · "+formatNumber(index.pending_publication)+" awaiting publication");
  const stats=countsRow(panel,{indexed:overviewSum(pulse.buckets,"indexed"),pending_tag_reviews:index.pending_review_documents,topics:index.topics},
    {indexed:"Indexed · "+(pulse.days===1?"24h":pulse.days+"d")});stats.classList.add("overview-secondary-strip");
  renderOverviewChart(panel,pulse,"indexed","Indexing activity",indexedActivitySeries,"Document passes",{compact:true,collapseEmpty:true});
  quietText(panel,"Last successful classification job: "+overviewAge(pulse.last_indexed_batch,now)+(schedule?.enabled?" · Next check: "+overviewDue(schedule.due_at,now):""));
  if(index.pending_review_documents||index.provisional_topics){
    const actions=panelActions(panel);quietText(actions,formatNumber(index.provisional_topics)+" provisional topics");
    overviewAction(actions,"Review topics","index-page","index-review-view");
  }
  if(index.pending_reindex_documents)quietText(panel,formatNumber(index.pending_reindex_documents)+" reindex proposals awaiting review");
  overviewAction(panel,"Open research","index-page","index-search-view");
}
function restoreOverviewFocus(root,key){
  if(key)[...root.querySelectorAll("[data-overview-focus]")]
    .find(control=>control.dataset.overviewFocus===key)?.focus({preventScroll:true});
}
function overviewWorkspacePanels(root){
  const workspace=append(root,"div","");workspace.className="overview-grid card-grid";
  return {
    staging:overviewPanel(workspace,"staging","Private staging",["Review staging",()=>showPage("staging-page")]),
    library:overviewPanel(workspace,"library","Library",["Browse library",()=>showPage("library-page")]),
  };
}
function renderOverviewShell(root,error){
  root.replaceChildren();
  const {panel}=overviewPanel(root,"health","Operational status",["Inspect operations",()=>showPage("operations-page")]);
  if(error){
    emptyState(panel,"Could not load overview: "+error.message);
    button(panel,"Retry",()=>overview(),"quiet");
  }else quietText(panel,"Checking for operational alerts…");
  const workspace=overviewWorkspacePanels(root);
  quietText(workspace.staging.panel,error?"Staging capacity unavailable.":"Loading staging capacity…");
  quietText(workspace.library.panel,error?"Library totals unavailable.":"Loading library totals…");
  field("overview-updated").textContent=error?"Status unavailable":"Loading status…";
}
function renderOverviewPeriod(root,data){
  const {activity:pulse,index,scheduler_status:heartbeat}=data,now=Date.parse(pulse.as_of);
  const focus=root.contains(document.activeElement)?document.activeElement.dataset.overviewFocus:null;
  const breakdownOpen=root.querySelector('[data-scroll-key="overview-activity-breakdown"]')?.open||false;
  const replacement=document.createDocumentFragment();
  renderOverviewIntake(replacement,pulse,breakdownOpen);
  renderOverviewConnectors(replacement,pulse,heartbeat,now);
  renderOverviewConsumers(replacement,pulse,now);
  renderOverviewIndex(replacement,index,pulse,now);
  preserveViewport(()=>{
    for(const panel of [...replacement.children]){
      root.querySelector('[data-scroll-key="'+panel.dataset.scrollKey+'"]')?.replaceWith(panel);
    }
    restoreOverviewFocus(root,focus);
  });
}
function renderOverview(data,{preview=false}={}){
  const root=field("overview"),pulse=data.activity,index=data.index,now=Date.parse(pulse.as_of);
  const focused=root.contains(document.activeElement)?document.activeElement.dataset.overviewFocus:null;
  delete root.dataset.stale;
  const detailsOpen=root.querySelector('[data-scroll-key="overview-recovery"]')?.open||false;
  const breakdownOpen=root.querySelector('[data-scroll-key="overview-activity-breakdown"]')?.open||false;
  preserveViewport(()=>{
    root.replaceChildren();renderOverviewHealth(root,data,now,preview);
    renderOverviewIntake(root,pulse,breakdownOpen);
    if(data.bookmarks?.length){
      const {panel:bookmarks,identity}=overviewPanel(root,"bookmarks","Bookmarks",["View bookmarks",()=>{
        resetLibraryFilters();activeLibraryTab="bookmarks";return showPage("library-page");
      }]);
      badge(identity,formatNumber(data.bookmark_count??data.bookmarks.length));
      const saved=append(bookmarks,"div","");saved.className="overview-bookmarks";
      for(const item of data.bookmarks){
        const control=button(saved,item.title,()=>openCapturedDocument(item.source_id,null),"quiet");
        if(preview)control.disabled=true;
        else control.dataset.overviewFocus="bookmark:"+item.source_id;
      }
    }
    renderOverviewConnectors(root,pulse,data.scheduler_status,now);
    const automation=append(root,"div","");automation.className="overview-grid card-grid";
    renderOverviewConsumers(automation,pulse,now);renderOverviewIndex(automation,index,pulse,now,preview);
    const {staging:{panel:capacity,identity},library:{panel:library}}=overviewWorkspacePanels(root);
    badge(identity,formatNumber(data.staging.inbox_items)+" inbox",data.staging.backpressure?"warn":"neutral");
    meter(capacity,"Retained items",data.staging.items,data.staging.max_items);
    const breakdown=retainedCapacityBreakdown(data.staging);if(breakdown)quietText(capacity,breakdown);
    meter(capacity,"Collection storage",data.staging.bytes,data.staging.max_bytes,formatBytes(data.staging.bytes)+" / "+formatBytes(data.staging.max_bytes));
    quietText(capacity,formatBytes(data.staging.free_bytes)+" free disk space · "+formatBytes(data.staging.installation_bytes)+" installation staging usage");
    button(capacity,"Staging limits",()=>showPage("settings-page",{tab:"Staging"}),"quiet");
    countsRow(library,{saved_documents:data.documents,accepted_versions:data.versions});
    if(data.withdrawn_documents)quietText(library,formatNumber(data.withdrawn_documents)+" withdrawn documents");
    const technical=collapsible(root,"Installation and recovery details");technical.dataset.scrollKey="overview-recovery";technical.open=detailsOpen;
    const summary=technical.querySelector("summary");summary.dataset.overviewFocus="recovery";
    badge(summary,data.recovery_required?"Pending operations":"No recovery required",data.recovery_required?"warn":"good");
    detailList(technical,[["Collection",data.collection],["Library",data.library],["Installation ID",data.installation_id],
      ["Transfer",data.transfer?humanLabel(data.transfer.state):"None"],["Transfer ID",data.transfer?.transfer_id],
      ["Pending saves",data.pending_saves],["Save cleanup",data.pending_save_cleanup],["Pending acquisitions",data.pending_acquisition_groups],
      ["Uncertain vision attempts",data.uncertain_vision_attempts],["Pending deletions",data.pending_deletions],
      ["Staging cleanup",data.pending_stage_payload_cleanup],["Pending staging reviews",data.pending_reviews],
      ["Independent reviews",data.pending_independent_reviews],["Transient cleanup",data.pending_transient_cleanup],
      ["Frozen connector batches",data.pending_connector_batches],["Semantic note intents",data.pending_semantic_note_intents]]);
    if(data.tool_health){
      const tools=data.tool_health;
      quietText(technical,tools.checking?"Checking server tools…":
        dateStamp(tools.checked_at,"Server tools · "+tools.issues.length+" issues · Checked "));
    }
    quietText(technical,"Open operations can be normal in-flight work. Activity reflects retained receipts; deleted connector history and purged evidence are not reconstructed.");
    overviewAction(technical,"Inspect operations","operations-page");
    restoreOverviewFocus(root,focused);
  });
}
function selectOverviewActivityPeriod(days){
  if(days===(overviewLifetime?"lifetime":overviewDays))return;
  overviewLifetime=days==="lifetime";
  if(!overviewLifetime)overviewDays=days;
  const snapshot=activitySnapshot("/api/v2/overview");
  if(snapshot.data)renderOverviewSnapshot(snapshot,{periodOnly:true});
  else return overview();
}
// Keep only the last displayed period in this tab. It can reserve the entire
// view on reload, but must never satisfy a data request or drive notifications.
const overviewPreviewPrefix="docsrc-overview-v1:";
const overviewPreviewKey=collection=>overviewPreviewPrefix+browserSession.installation+":"+collection;
function clearOverviewPreviews(){
  try{
    for(const key of Object.keys(sessionStorage))if(key.startsWith(overviewPreviewPrefix))sessionStorage.removeItem(key);
  }catch{/* Browser storage can be blocked. */}
}
function forgetOverviewPreview(collection){
  try{sessionStorage.removeItem(overviewPreviewKey(collection));}catch{}
}
function rememberOverviewPreview(view){
  const {activity,index,tool_health,bookmarks,transfer}=view;
  const fields=(item,keys)=>item&&Object.fromEntries(keys.map(key=>[key,item[key]]));
  // Omit local paths, document identifiers, tool remedies and job payloads.
  const preview={
    ...fields(view,["collection","installation_id","documents","versions","withdrawn_documents",
      "staging","recovery_required","scheduler_status","bookmark_count","uncertain_vision_attempts",
      "pending_deletions","pending_saves","pending_save_cleanup","pending_acquisition_groups",
      "pending_stage_payload_cleanup","pending_reviews","pending_independent_reviews",
      "pending_transient_cleanup","pending_connector_batches","pending_semantic_note_intents"]),
    transfer:fields(transfer,["state"]),
    bookmarks:bookmarks?.map(({title})=>({title})),
    tool_health:tool_health&&{...fields(tool_health,["checking","checked_at"]),
      issues:tool_health.issues.map(item=>fields(item,["tool","feature","problem"]))},
    index:{
      ...fields(index,["indexed","active_sources","pending_review_documents","topics","unindexed",
        "partial_sources","pending_publication","pending_reindex_documents","provisional_topics",
        "publication_intents","catalog_missing"]),
      running_job:!!index.running_job,
      manual_run:fields(index.manual_run,["state","finished_at","reason"]),
      schedule:fields(index.schedule,["enabled","last_status","due_at","interval_seconds"])
    },
    activity:{
      ...fields(activity,["as_of","days","bucket_seconds","buckets","connectors","last_indexed_batch","lifetime"]),
      consumers:activity.consumers.filter(item=>item.state!=="revoked"),
      classifier:{...fields(activity.classifier,["enabled","daily_requests","usage"]),
        last_run:fields(activity.classifier?.last_run,["state","error_code","started_at"])}
    }
  };
  try{sessionStorage.setItem(overviewPreviewKey(selectedCollection),JSON.stringify(preview));}
  catch{forgetOverviewPreview(selectedCollection);}
}
function restoreOverviewPreview(root){
  try{
    const view=JSON.parse(sessionStorage.getItem(overviewPreviewKey(selectedCollection)));
    if(!view||view.collection!==selectedCollection||view.installation_id!==browserSession.installation||
        !activityDays.includes(view.activity.days))return false;
    const activity=projectConnectorActivity(view.activity);
    renderOverview({...view,activity,enabled_connectors:activity.connectors.some(item=>item.enabled)},{preview:true});
    for(const choice of root.querySelectorAll(".overview-periods button"))choice.disabled=true;
    field("overview-updated").replaceChildren(dateStamp(activity.as_of,"Cached "));
    root.setAttribute("aria-busy","true");
    overviewDays=activity.days;
    overviewLifetime=!!activity.lifetime;
    restoreDashboardPosition();
    return true;
  }catch{
    forgetOverviewPreview(selectedCollection);
    return false;
  }
}
function renderOverviewSnapshot(snapshot,{periodOnly=false,projectionChanged=false}={}){
  const root=field("overview"),{data,error}=snapshot;
  const sameView=overviewRendered?.snapshot===snapshot;
  const sameData=sameView&&overviewRendered.data===data;
  if(!periodOnly&&!projectionChanged&&sameData&&overviewRendered.error===error)return;
  if(!sameView){
    overviewChartSelections.clear();
    const saved=dashboardPositions.get(navigationHash);
    if(saved?.scope===snapshot.scope){
      for(const [key,time] of Object.entries(saved.charts||{}))
        if(Number.isFinite(time))overviewChartSelections.set(key,time);
    }
    delete root.dataset.stale;
    if(data)root.replaceChildren();
  }
  root.removeAttribute("aria-busy");
  let preview=false;
  if(!data){
    preview=error?sameView&&overviewRendered.preview:restoreOverviewPreview(root);
    if(!preview)renderOverviewShell(root,error);
    else if(error){
      root.dataset.stale="true";
      const status=field("overview-updated");
      status.textContent="Could not refresh overview: "+error.message+" · Showing cached information ";
      button(status,"Retry",()=>overview(),"quiet");
    }
  }else if(periodOnly||projectionChanged||!sameData){
    const period=data.periods[overviewDays],lifetime=data.lifetime_intake;
    const activity=overviewLifetime?{...period,lifetime:lifetime.lifetime,connectors:lifetime.connectors}:period;
    const projected=projectConnectorActivity(activity);
    const view={...data,activity:projected,enabled_connectors:projected.connectors.some(item=>item.enabled)};
    if(periodOnly)renderOverviewPeriod(root,view);
    else{
      renderOverview(view);
      field("overview-updated").replaceChildren(dateStamp(activity.as_of,"Updated "));
    }
    rememberOverviewPreview(view);
  }
  if(data&&error){
    root.dataset.stale="true";
    const health=root.querySelector(".overview-health");health.hidden=false;
    health.querySelector(".status-title h3").textContent="Status unavailable";
    field("overview-updated").textContent="Status unavailable · showing last confirmed information";
  }
  overviewRendered={snapshot,data,error,preview};
}
async function overview(force=true,{entry=false}={}){
  if(!selectedCollection||sessionSuspended)return;
  const snapshot=activitySnapshot("/api/v2/overview");
  const visible=()=>activePage==="overview-page"&&currentActivitySnapshot(snapshot);
  if(visible())renderOverviewSnapshot(snapshot);
  if(entry&&snapshot.data)return;
  const load=loadActivitySnapshot(snapshot,force);
  if(load&&await load&&visible())renderOverviewSnapshot(snapshot);
}
setInterval(()=>{
  if(activePage==="overview-page"&&selectedCollection&&!document.hidden&&!sessionSuspended)void overview(false);
},ACTIVITY_REFRESH_MS);
function connectorErrorSource(error){
  const source=error?.author_url||error?.author_key;
  if(!source)return null;
  if(isFeedKind(error.kind))return source.includes("://")?rssFeedName(source,error.kind):source;
  if(source.includes("://"))return connectorHandle({author_url:source});
  return error.kind==="twitter"?"@"+source:error.kind==="youtube"?youtubeChannelName({channel_id:source}):source;
}
function archiveErrorInfo(kind,source){
  const job=source.archive;
  return job?.last_error?{...job.last_error,kind,scope:"archive",state:job.status,author_url:source.author_url}:null;
}
function providerErrorMessage(record){
  if(record.body_text)return record.body_text;
  if(!record.body_json)return "";
  let data;
  try{data=JSON.parse(record.body_json);}catch{return "";}
  const candidates=[data?.message,data?.error?.message,data?.detail,data?.error?.detail,data?.reason,
    data?.description,data?.errors?.[0]?.message,data?.error,data?.errors?.[0],data];
  return candidates.find(value=>typeof value==="string"&&value.trim()&&value!=="[redacted]")||"";
}
function intakeAction(action){
  return ({save:"Saving",stage:"Staging",delivery:"Forwarding",filter:"Filtering"})[action]||"Processing";
}
function apiLabel(record){
  return record.host==="api.twexapi.io"?"TwexAPI":"FxTwitter API";
}
function connectorFailureDialog(error,record){
  const dialog=append(document.body,"dialog","");dialog.className="dashboard-dialog-wide";
  const archival=error?.scope==="archive"||record?.lane==="archive";
  const title=record?.api_status?apiLabel(record)+" "+record.api_status+" response details":
    record?.status===null?"Transport failure":record?"HTTP "+record.status+" response details":archival?"Historical archival error details":"Polling error details";
  const time=record?.at||error?.at;
  const source=connectorErrorSource(error)||record?.source||record?.host;
  const phase=error?.phase;
  const step=error?.step||({preparation:archival?"Preparing archive step":"Preparing poll",request:"Provider request",processing:"Processing response",
    credentials:"Reading the local subscriber session",discovery:"Discovery",admission:"Admission"})[phase];
  const stoppedLocally=phase==="credentials"||error?.code==="substack_archive_checkpoint_incompatible";
  const videoId=typeof error?.video_id==="string"&&/^[A-Za-z0-9_-]{11}$/.test(error.video_id)?error.video_id:null;
  const video=videoId?link(document.createDocumentFragment(),"Open video ("+videoId+")",
    "https://www.youtube.com/watch?v="+videoId):null;
  dialog.setAttribute("aria-label",title);
  append(dialog,"h3",title);
  const cause=error?.code||error?.detail?
    append(dialog,"p",error.code?connectorDiagnostic(error.code,error.detail):error.detail):null;
  if(cause)cause.className="failure-cause";
  if(error?.next_action)append(dialog,"p",error.next_action).className="failure-remedy";
  detailList(dialog,[...(error?.retry_at?[["Retry eligible",dateStamp(error.retry_at)]]:[]),
    ["Connector",connectorProviderName(record?.kind||error?.kind)],
    ...(source?[["Source",source]]:[]),
    ["Operation",archival?"Historical archival":error?.task||"Live polling"],
    ...(time?[["Time",dateStamp(time)]]:[]),
    ...(archival&&error?.state?[["Archive status",humanLabel(error.state)]]:[]),
    ...(step?[["Step",step]]:[]),
    ...(error?.page?[["Poll page",String(error.page)]]:[]),
    ...(error?.item_index?[["Item",error.item_index+(error.item_total?" of "+error.item_total:"")],
      ["Action",intakeAction(error.intake_action)]]:[]),
    ...(video?[["Video",video]]:[]),
    ...(error?.code==="youtube_output_limit"&&error.phase==="admission"?[["Batch","Retained for retry"]]:[]),
    ...(error?.failure_site?[["Failure location",error.failure_site]]:[]),
    ...(!record?[["HTTP response",stoppedLocally?"No request was sent":error?.response_id?
      "Details expired or unavailable.":error?.phase==="admission"?"No HTTP error recorded for this item":"Unavailable for this failure"]]:[])]);
  if(record)detailList(dialog,[["Request",(record.host==="api.twexapi.io"&&record.endpoint!=="/balance"?"POST ":"GET ")+(record.host||"")+(record.endpoint||"")],
    ...(record.status!=null?[["HTTP status",String(record.http_status??record.status)]]:[]),
    ...(record.api_status?[[apiLabel(record)+" status",String(record.api_status)]]:[]),
    ...(record.sort!==undefined?[["Sort",record.sort]]:[]),
    ...(record.continuation!==undefined?[["Page",record.continuation?"Continuation":"First page"]]:[]),
    ...(record.page_size?[["Requested posts",String(record.page_size)]]:[]),
    ...(record.with_replies!==undefined?[["Include replies",record.with_replies?"Yes":"No"]]:[]),
    ...(record.offset!==undefined?[["Offset",record.offset]]:[]),
    ...(record.limit!==undefined?[["Limit",record.limit]]:[]),
    ...(record.subscriber_request!==undefined?[["Access",record.subscriber_request?"Subscriber session":"Public"]]:[]),
    ...(record.content_type?[["Response type",record.content_type]]:[]),
    ...(record.content_length!==undefined?[["Response length",formatNumber(record.content_length)+" bytes"]]:[]),
    ...(record.retry_after_seconds!==undefined?[["Retry after",formatNumber(record.retry_after_seconds)+" seconds"]]:[]),
    ...(record.retry_after_at?[["Retry after",dateStamp(record.retry_after_at)]]:[]),
    ...(record.cloudflare_ray?[["Cloudflare Ray ID",record.cloudflare_ray]]:[])]);
  if(record){
    const message=providerErrorMessage(record);
    if(message){
      append(dialog,"h4","Provider message");
      append(dialog,"p",message).className="connector-provider-message";
    }
    if(record.host==="api.fxtwitter.com"&&message==="PRIVATE_TWEET")
      quietText(dialog,"FxTwitter could not serve this post. A thread lookup can include a parent by another author. This response does not establish whether the monitored account is private.");
    if(!message&&record.host==="api.fxtwitter.com"&&record.status===500)
      quietText(dialog,"No provider explanation is available. This response cannot confirm whether there are new posts.");
    if(record.body_json){
      append(dialog,"h4","Response body");
      const body=append(dialog,"pre","");body.className="connector-response-body";body.tabIndex=0;
      body.setAttribute("aria-label","JSON response body");
      append(body,"code",record.body_json);
    }else if(record.host==="api.twexapi.io"&&(record.api_status||record.status)===429){
      quietText(dialog,"TwexAPI throttled this request. Balance checks and page reads share the account limit. Docsrc will wait before retrying.");
    }else if(!message)quietText(dialog,record.body_note||(record.host==="api.twexapi.io"&&(record.api_status||record.status)===401?
      "TwexAPI rejected authentication. Check the API key in Settings → Credentials.":"No error message was recorded for this response."));
  }
  const publication=error?.author_url||error?.author_key;
  if(error?.kind==="substack"&&publication?.startsWith("https://")&&
     (phase==="credentials"||["substack_access_unverified","substack_session_rejected"].includes(error.code))){
    const actions=append(dialog,"div","");actions.className="toolbar";
    const result=quietText(dialog,"");result.setAttribute("role","status");result.hidden=true;
    const check=button(actions,"Check local session",async()=>{
      check.disabled=true;result.hidden=false;result.textContent="Checking the session file on the Docsrc server…";
      try{
        const current=await call("/api/v2/connectors/substack/session-check?"+new URLSearchParams({source:publication}));
        result.textContent=current.detail;
        if(phase==="credentials"&&cause){
          if(current.status==="readable")cause.hidden=true;
          else{cause.hidden=false;cause.textContent=current.detail;result.hidden=true;}
        }
      }catch(error){result.textContent=actionFailure("Check Substack session",error,{subject:{title:publication},area:"Connectors"});}
      finally{check.disabled=false;}
    },"quiet");
  }
  dialog.addEventListener("close",()=>dialog.remove(),{once:true});showDashboardDialog(dialog);
}
function httpFailuresPanel(panel,records,archiveErrors){
  const group=append(panel,"section","");group.className="card operation-group";group.id="http-response-errors";
  append(group,"h3","Connector errors");
  if(!records.length&&!archiveErrors.length){quietText(group,"No recent HTTP errors or archive failures.");return;}
  const archivesByResponse=new Map(archiveErrors.filter(e=>e.response_id).map(e=>[e.response_id,e]));
  const responseIds=new Set(records.map(r=>r.id));
  const entries=[...records.map(record=>[record,archivesByResponse.get(record.id)]),
    ...archiveErrors.filter(e=>!responseIds.has(e.response_id)).map(e=>[null,e])];
  entries.sort(([a,ae],[b,be])=>(b?.at||be?.at||"").localeCompare(a?.at||ae?.at||""));
  tableRows(group,"Connector errors",["When","Connector","Source","Operation","Error"],entries.map(([record,archiveError])=>{
    const time=record?.at||archiveError?.at;
    const message=record?.api_status?apiLabel(record)+" "+record.api_status:
      record?(record.status===200||record.status==null)&&record.body_note?record.body_note:"HTTP "+record.status:connectorDiagnostic(archiveError.code,archiveError.detail);
    const action=connectorFailureLine(document.createDocumentFragment(),message,
      archiveError?{...archiveError,scope:"archive"}:null,record);
    return [time?dateStamp(time):null,connectorProviderName(record?.kind||archiveError.kind),
      connectorErrorSource(archiveError)||record?.source||record?.host,
      archiveError||record?.lane==="archive"?"Historical archival":"Live polling",action];
  }));
}
let connectorFailureRequest=0;
async function inspectConnectorFailure(error,record){
  const request=++connectorFailureRequest,scope=undoScope(),page=activePage,tab=activeConnectorTab;
  if(!record&&error?.response_id){
    try{record=await call("/api/v2/connectors/errors/"+error.response_id);}catch{}
  }
  if(request===connectorFailureRequest&&scope===undoScope()&&page===activePage&&tab===activeConnectorTab)
    connectorFailureDialog(error,record);
}
const operationGroupNames={semantic_notes:"Semantic note publication",deliveries:"Pending consumer deliveries",connectors:"Connector runtime",
  saves:"Pending saves",acquisitions:"Pending acquisitions",deletions:"Pending deletions",reviews:"Review operations",
  independent_reviews:"Pending forwarding and archive approvals"};
const operationTabs={
  Recovery:["operations-recovery"],
  Captures:["operations:capture-diagnostics"],
  Connectors:["http-response-errors","operations:connectors"],
  Library:["operations:saves","operations:acquisitions","operations:deletions","operations:semantic_notes"],
  Reviews:["operations:reviews","operations:independent_reviews"],
  Deliveries:["operations:deliveries"],
};
let operationTab="Recovery",operationGeneration=0;
function selectOperationTab(name,anchor){
  operationTab=Object.keys(operationTabs).find(key=>operationTabs[key].includes(anchor))||
    (Object.hasOwn(operationTabs,name)?name:"Recovery");
  for(const control of field("operations-tabs").children)
    control.setAttribute("aria-pressed",String(control.textContent===operationTab));
  for(const card of field("ops").children)
    card.hidden=!operationTabs[operationTab].includes(card.id||card.dataset.scrollKey);
}
for(const name of Object.keys(operationTabs)){
  button(field("operations-tabs"),name,()=>visitDashboardView(()=>{
    selectOperationTab(name);rememberNavigation();
  }));
}
field("operations-refresh").onclick=report(()=>operations());
async function operations(data) {
  const generation=++operationGeneration,scope=undoScope();
  data=data||await call("/api/v2/operations");
  if(generation!==operationGeneration||scope!==undoScope()||activePage!=="operations-page")return;
  const panel=field("ops");panel.replaceChildren();
  const state=append(panel,"section","");state.className="card";state.dataset.scrollKey="operations-recovery";
  const stateTitle=append(state,"div","");stateTitle.className="status-title";
  append(stateTitle,"h3","Recovery status");
  badge(stateTitle,data.recovery_required?"Recovery required":"No recovery required",data.recovery_required?"warn":"good");
  countsRow(state,{saves:data.pending_saves,acquisitions:data.pending_acquisition_groups,deletions:data.pending_deletions,
    staging_cleanup:data.pending_stage_payload_cleanup,semantic_notes:data.pending_semantic_note_intents,
    pending_reviews:data.pending_reviews,independent_reviews:data.pending_independent_reviews,transient_cleanup:data.pending_transient_cleanup,frozen_batches:data.pending_connector_batches,uncertain_vision:data.uncertain_vision_attempts});
  const actions=append(state,"div","");actions.className="toolbar";
  button(actions,"Recover committed file operations (installation-wide)",async()=>{
    if(!await confirmDashboardAction("Recover interrupted file operations",
      "Run recovery across this installation without starting new retrieval.","Recover"))return;
    await operations(await call("/api/v2/operations/recover",{}));
    field("status").textContent="Recovery executed; pending items are shown above.";
  },"primary");
  button(actions,"Reconcile library index",async()=>{
    const result=await call("/api/v2/library/reconcile",{});
    const report=append(state,"section","");report.className="card";
    append(report,"h3","Reconciliation result");
    countsRow(report,{indexed:result.indexed,issues:result.issues.length});
    if(result.issues.length)tableRows(report,"Reconciliation issues",["Document","Version","Issue"],result.issues.map(r=>[r.source_id,r.version_id,r.error]));
    else quietText(report,"All selected catalog projections verified.");
    field("status").textContent=result.indexed+" indexed · "+result.issues.length+" issues";
  });
  const diagnostics=append(panel,"section","");diagnostics.className="card operation-group";
  diagnostics.dataset.scrollKey="operations:capture-diagnostics";
  append(diagnostics,"h3","Capture diagnostics");
  const records=data.operations.capture_diagnostics||[];
  if(!records.length)quietText(diagnostics,"No recent capture issues.");
  for(const record of records){
    const row=append(diagnostics,"article","");
    const title=append(row,"div","");title.className="status-title";
    badge(title,record.outcome,record.outcome==="Warning"?"warn":"danger");
    append(title,"strong",record.action==="retain"?"Save":humanLabel(record.action));
    if(record.at)quietText(title,dateStamp(record.at));
    append(row,"p",record.detail);
    if(record.capture_id)quietText(row,"Capture "+record.capture_id);
  }
  httpFailuresPanel(panel,data.operations.http_failures||[],data.operations.archive_failures||[]);
  for(const [key,items] of Object.entries(data.operations)){
    if(key==="capture_diagnostics"||key==="http_failures"||key==="archive_failures")continue;
    const group=append(panel,"section","");group.className="card operation-group";group.dataset.scrollKey="operations:"+key;
    const title=operationGroupNames[key]||humanLabel(key);
    append(group,"h3",title);
    if(!items.length){quietText(group,"No entries.");continue;}
    quietText(group,"Showing "+items.length+(items.length===1?" entry":" entries")+(items.length===data.page_limit?" (page limit)":""));
    const headers=Object.keys(items[0]).filter(k=>key!=="connectors"||k!=="id");
    tableRows(group,title,headers.map(humanLabel),items.map(row=>headers.map(k=>k==="enabled"?(row[k]?"Enabled":"Paused"):
      key==="connectors"&&k==="kind"?connectorProviderName(row[k]):
      /(?:_at|_until)$/.test(k)?dateStamp(row[k]):row[k])));
    if(key==="reviews")for(const item of items){
      if(item.action==="promote"&&item.status==="pending"&&item.state==="promoting")button(group,"Resume promotion "+item.candidate_id,async()=>{
        await reviewAction({...item,revision:item.revision-1},"promote",false,item.request_id);await operations();
      });
    }
  }
  selectOperationTab(operationTab);
}
// Vault identity is client-local, never inferred from server paths or the
// last active vault. An explicitly selected ID is required for every link.
function obsidianRelative(value,allowEmpty=false){
  if(value===""&&allowEmpty)return true;
  return typeof value==="string"&&value.length<=2048&&!/[\\:\x00-\x1f\x7f#?]/.test(value)&&
    value.split("/").every(part=>part&&part!=="."&&part!=="..");
}
function obsidianKey(){return "docsrc-obsidian:"+browserSession?.installation;}
function obsidianMapping(){
  if(!browserSession?.installation)return null;
  try{
    const m=JSON.parse(localStorage.getItem(obsidianKey()));
    if(m&&/^[0-9a-f]{16}$/.test(m.vault)&&obsidianRelative(m.prefix,true))return m;
  }catch{}
  return null;
}
function obsidianLink(parent,record){
  const mapping=obsidianMapping(),path=record.visible_markdown_path;
  if(!mapping||!obsidianRelative(path)||!path.toLowerCase().endsWith(".md"))return;
  const relative=mapping.prefix?mapping.prefix+"/"+path:path;
  if(!obsidianRelative(relative))return;
  const a=append(parent,"a","Open in Obsidian");
  a.href="obsidian://open?vault="+encodeURIComponent(mapping.vault)+"&file="+encodeURIComponent(relative);
  a.rel="noopener noreferrer";
  parent.append(document.createTextNode(" "));
}
function loadObsidianRouting(){
  const mapping=obsidianMapping();
  field("obsidian-vault").value=mapping?.vault||"";
  field("obsidian-prefix").value=mapping?.prefix||"";
  field("obsidian-routing-status").textContent=mapping?
    "Routing configured for this vault ID. The local vault must contain the corresponding synced files.":
    "No vault mapping; Obsidian links are disabled.";
}
field("obsidian-routing").onsubmit=report(()=>{
  const vault=field("obsidian-vault").value.trim().toLowerCase(),prefix=field("obsidian-prefix").value.trim();
  if(!browserSession?.installation||!/^[0-9a-f]{16}$/.test(vault)||!obsidianRelative(prefix,true))
    throw Error("Enter an exact Obsidian vault ID and a relative library folder (no absolute paths or parent traversal).");
  localStorage.setItem(obsidianKey(),JSON.stringify({vault,prefix}));
  loadObsidianRouting();
});
field("obsidian-clear").onclick=report(()=>{
  localStorage.removeItem(obsidianKey());loadObsidianRouting();
});
// The subscription is an installation-scoped browser preference, not an
// authorization to use hosted inference or a change to any collection budget.
const gptPlans={
  plus:{label:"Plus",credits:null,hint:"Weekly allowance is not published. Enter your own estimate."},
  pro100:{label:"Pro 100",credits:8500,hint:"8,500 is a provisional estimate (half the supplied Pro 200 estimate), not a published allowance."},
  pro200:{label:"Pro 200",credits:17000,hint:"17,000 is the supplied reverse-engineered estimate, not a published allowance."},
  pro500:{label:"Pro 500",credits:null,hint:"Weekly allowance is not published. Enter your own estimate."},
  other:{label:"Other / unknown",credits:null,hint:"Enter your weekly estimate, or leave it blank to show credits only."}
};
function gptSubscriptionKey(){return "docsrc-gpt-subscription:"+browserSession?.installation;}
function gptSubscription(){
  try{
    const value=JSON.parse(localStorage.getItem(gptSubscriptionKey()));
    if(value&&Object.hasOwn(gptPlans,value.plan)&&(value.credits===null||
      Number.isSafeInteger(value.credits)&&value.credits>=1&&value.credits<=1000000000))return value;
  }catch{}
  return {plan:"pro100",credits:gptPlans.pro100.credits};
}
function loadGptSubscription(){
  const {plan,credits}=gptSubscription();
  field("gpt-subscription").value=plan;field("gpt-weekly-credits").value=credits??"";
  field("gpt-subscription-hint").textContent=gptPlans[plan].hint;
}
field("gpt-subscription").onchange=()=>{
  const plan=gptPlans[field("gpt-subscription").value];
  field("gpt-weekly-credits").value=plan.credits??"";
  field("gpt-subscription-hint").textContent=plan.hint;
};
field("gpt-subscription-form").onsubmit=report(()=>{
  const plan=field("gpt-subscription").value,raw=field("gpt-weekly-credits").value,
    credits=raw===""?null:Number(raw);
  if(!browserSession?.installation||!Object.hasOwn(gptPlans,plan)||
    credits!==null&&(!Number.isSafeInteger(credits)||credits<1||credits>1000000000))
    throw Error("Enter a valid plan and estimated weekly credit allowance.");
  localStorage.setItem(gptSubscriptionKey(),JSON.stringify({plan,credits}));
  classifierEditPanel?.querySelector("form")?.dispatchEvent(new Event("subscriptionchange"));
  announce("Subscription estimate saved.");
});
const defaultAuthorSignal={high:60,noise:20,minimum:10};
function authorSignalKey(){return "docsrc-author-signal:"+browserSession?.installation;}
function validAuthorSignal(value){
  return value&&Number.isInteger(value.high)&&Number.isInteger(value.noise)&&
    value.noise>=0&&value.high<=100&&value.high>value.noise&&
    Number.isSafeInteger(value.minimum)&&value.minimum>=1&&value.minimum<=1000000;
}
function authorSignalSettings(){
  try{const value=JSON.parse(localStorage.getItem(authorSignalKey()));if(validAuthorSignal(value))return value;}catch{}
  return {...defaultAuthorSignal};
}
function loadAuthorSignal(){
  const value=authorSignalSettings();
  field("author-high-signal").value=value.high;field("author-high-noise").value=value.noise;
  field("author-min-resolved").value=value.minimum;
}
field("author-signal-form").onsubmit=report(()=>{
  const value={high:field("author-high-signal").valueAsNumber,noise:field("author-high-noise").valueAsNumber,
    minimum:field("author-min-resolved").valueAsNumber};
  if(!browserSession?.installation||!validAuthorSignal(value))throw Error("Enter valid thresholds: High signal must exceed High noise, with at least one resolved item.");
  localStorage.setItem(authorSignalKey(),JSON.stringify(value));
  connectorSignature="";
  announce("Author signal thresholds saved.");
});
function scheduledPollNotificationKey(){
  return "docsrc-scheduled-poll-notifications:"+browserSession?.installation;
}
function scheduledPollNotificationsEnabled(){
  try{return !!browserSession?.installation&&localStorage.getItem(scheduledPollNotificationKey())==="true";}
  catch{return false;}
}
field("scheduled-poll-notifications").onchange=report(async()=>{
  const control=field("scheduled-poll-notifications");
  try{localStorage.setItem(scheduledPollNotificationKey(),String(control.checked));}
  catch(error){control.checked=scheduledPollNotificationsEnabled();throw error;}
  if(control.checked)await refreshConnectors();
  else removeProgressNotice("scheduled-poll");
});
let videoRetention;
function renderVideoRetention(value) {
  const toggle=field("auto-delete-videos"),days=field("video-retention-days");
  days.replaceChildren();
  const slider=choiceSlider(days,"Delete after",[...powersOfTwo(1,365),3,7,14,30,60,90,180],value.days??7,
    count=>count===1?"1 day":count+" days");
  toggle.disabled=false;toggle.checked=value.days!==null;
  const display=()=>{days.hidden=!toggle.checked;slider.input.disabled=!toggle.checked;};
  toggle.onchange=display;display();
  field("save-video-retention").disabled=false;
  field("plan-video-purge").disabled=false;
  videoRetention={revision:value.revision,read:()=>toggle.checked?slider.read():null};
}
field("video-retention-form").onsubmit=report(async()=>{
  const work=videoRetention,submit=field("save-video-retention");
  if(!work||submit.disabled)return;
  submit.disabled=true;
  try {
    renderVideoRetention(await call("/api/v2/settings/video-retention",{revision:work.revision,days:work.read()}));
    announce("Video retention saved.");
  } finally {submit.disabled=false;}
});
let videoPurgePlan;
let videoInventoryNext,videoInventoryPrevious,videoInventoryCheck=0;
async function loadVideoInventory(offset=0){
  const check=++videoInventoryCheck;
  const summary=field("video-inventory-summary");
  summary.textContent="Checking video storage…";
  let value;
  try{
    value=await call("/api/v2/settings/videos?offset="+offset);
  }catch(error){
    if(check===videoInventoryCheck)summary.textContent="Video storage unavailable. Refresh videos to retry.";
    throw error;
  }
  if(check!==videoInventoryCheck||activePage!=="settings-page")return;
  if(offset&&!value.items.length)return loadVideoInventory(0);
  videoInventoryNext=value.next_offset;videoInventoryPrevious=value.previous_offset;
  summary.textContent=formatNumber(value.files)+(value.files===1?" video · ":" videos · ")+
    formatBytes(value.bytes)+" total · "+formatNumber(value.retained)+(value.retained===1?" transcription copy · ":" transcription copies · ")+
    formatNumber(value.archived)+" archived"+(value.queued?" · "+formatNumber(value.queued)+" queued for purge":"");
  if(value.cleanup_error)summary.textContent+=" · "+value.cleanup_error;
  const panel=field("video-inventory");panel.replaceChildren();
  if(value.items.length){
    const table=append(panel,"table","");
    const columns=append(append(table,"thead",""),"tr","");
    for(const name of ["Video","Collection","Size","Saved","Storage"])append(columns,"th",name).scope="col";
    const rows=append(table,"tbody","");
    const statuses={retained:"Transcription copy",archived:"Library version",queued:"Purge queued"};
    for(const item of value.items){
      const row=append(rows,"tr","");
      const title=append(row,"td","");
      if(/^\d{1,24}$/.test(item.status_id))link(title,item.title||"X post","https://x.com/i/status/"+item.status_id);
      else title.textContent=item.title||"Video";
      append(row,"td",collectionLabel(item.collection));
      append(row,"td",formatBytes(item.size)).title=formatNumber(item.size)+" bytes";
      append(row,"td",dateStamp(item.saved_at));
      append(row,"td",statuses[item.custody]);
    }
  }
  field("video-inventory-previous").hidden=!offset;
  field("video-inventory-next").hidden=videoInventoryNext===null;
  if(value.queued&&!value.cleanup_error)setTimeout(()=>{
    if(check===videoInventoryCheck&&activePage==="settings-page"&&!panel.closest("[hidden]"))
      void report(()=>loadVideoInventory(offset),"Refresh videos")(new Event("refresh"));
  },2000);
}
const refreshVideoInventory=report(()=>loadVideoInventory(),"Refresh videos");
field("video-inventory-refresh").onclick=refreshVideoInventory;
field("video-inventory-previous").onclick=report(()=>videoInventoryPrevious===null?undefined:loadVideoInventory(videoInventoryPrevious));
field("video-inventory-next").onclick=report(()=>videoInventoryNext===null?undefined:loadVideoInventory(videoInventoryNext));
field("plan-video-purge").onclick=report(async()=>{
  const dialog=field("video-purge-dialog");
  const plan=await call("/api/v2/settings/video-purge/plan",{});
  if(activePage!=="settings-page"||dialog.open)return;
  if(!plan.files){announce("No eligible transcription copies to purge.");return;}
  videoPurgePlan=plan;
  field("video-purge-summary").textContent="Queue "+formatNumber(plan.files)+(plan.files===1?" video copy":" video copies")+
    " ("+formatBytes(plan.bytes)+" total) for permanent removal across collections. Transcripts and videos attached to Library versions are kept. Shared files may free less space.";
  dialog.showModal();field("cancel-video-purge").focus();
});
field("cancel-video-purge").onclick=()=>field("video-purge-dialog").close();
field("confirm-video-purge").onclick=report(async()=>{
  const button=field("confirm-video-purge"),dialog=field("video-purge-dialog");
  if(!dialog.open||!videoPurgePlan||button.disabled)return;
  button.disabled=true;
  try{
    await call("/api/v2/settings/video-purge",{digest:videoPurgePlan.digest});
    dialog.close();announce("Retained videos queued for removal.");
    await loadVideoInventory();
  } catch(error){dialog.close();throw error;} finally {button.disabled=false;}
});
async function settings() {
  const scope=undoScope(), vocabularyEpoch=pathTagEpoch;
  field("settings-source-grouping").value=defaultSourceGrouping();
  const vocabulary=field("tag-vocabulary");
  if(vocabulary.dataset.scope!==scope){
    vocabulary.dataset.scope=scope;
    vocabulary.replaceChildren();
    field("tag-input").value="";
  }
  syncPathTagControls();
  const controls=document.querySelectorAll("#staging-limits :is(input,select,button),#manual-media :is(input,button)");
  for(const control of controls)control.disabled=true;
  const [data,index]=await Promise.all([call("/api/v2/settings"),call(indexEndpoint("status"))]);
  preserveViewport(()=>{
  reviewSavedMode=null;updateReviewStatus(index);
  const access=field("installation-access"),paths=field("installation-paths");
  access.replaceChildren();paths.replaceChildren();
  detailList(access,[["Service origin",data.origin],["Authentication",humanLabel(data.authentication)],["Private LAN HTTP",data.lan_http]]);
  detailList(paths,[["Library",data.library],["State directory",data.state_directory],["Installation ID",data.installation_id]]);
  if(data.manual_media)renderManualMedia(data.manual_media);
  field("max-items").value=String(data.staging.max_items);
  field("max-bytes").value=String(data.staging.max_bytes);
  field("staging-overflow").value=data.staging.overflow_policy||"oldest-first";
  for(const control of controls)control.disabled=false;
  if(data.video_retention)renderVideoRetention(data.video_retention);
  if(scope===undoScope()&&vocabularyEpoch===pathTagEpoch){renderPathTags(data.tag_vocabulary);syncPathTagControls();}
  const panel=field("credentials");panel.replaceChildren();
  for(const credential of data.credentials) {
    const row=append(panel,"section","");
    const title=append(row,"div","");title.className="status-title";
    append(title,"h3",credential.label);
    badge(title,credential.revoked_at?"revoked":"active");
    quietText(row,humanLabel(credential.role)+(credential.collection?" · "+credential.collection:""));
    const credentialDetails=collapsible(row,"Credential details");credentialDetails.dataset.scrollKey="credential-details:"+credential.credential_id;
    detailList(credentialDetails,[["Credential ID",credential.credential_id],["Revoked",dateStamp(credential.revoked_at)]]);
    row.dataset.undoKey="credential:"+credential.credential_id;
    if(!credential.revoked_at)button(row,"Revoke",()=>{
      const path=scopedPath("/api/v2/settings/credentials/"+credential.credential_id+"/revoke");
      queueRequest("Revoking "+credential.label,[row.dataset.undoKey],path,{},"settings-page","Credential revoked.");
    },"danger");
  }
  if(!data.credentials.length)quietText(panel,"No credentials configured.");syncUndoRows();
  });
}
function renderManualMedia({media_mib,audio_minutes,effective}){
  field("manual-media-mib").value=media_mib;
  field("manual-audio-minutes").value=audio_minutes;
  const mib=bytes=>bytes/1048576+" MiB";
  const capped=effective.artifact_bytes<media_mib*1048576;
  field("manual-media-effective").textContent="Current limits · "+mib(effective.packet_bytes)+" per capture, "+
    mib(effective.artifact_bytes)+" per file. Up to "+mib(effective.download_bytes)+
    " per X attachment or YouTube audio file after reserving space for text and metadata."+
    (capped?" Server storage caps apply. Check DOCSRC_MAX_PACKET_MIB and DOCSRC_MAX_ARTIFACT_MIB on the server.":"");
}
field("manual-media").onsubmit=report(async()=>{
  const data=await call("/api/v2/settings/manual-media",{media_mib:field("manual-media-mib").valueAsNumber,
    audio_minutes:field("manual-audio-minutes").valueAsNumber});
  renderManualMedia(data);
  announce("Media limits saved for all collections.");
});
field("staging-limits").onsubmit=report(async()=>{
  await call("/api/v2/settings/staging-limits",{max_items:Number(field("max-items").value),
    max_bytes:Number(field("max-bytes").value),overflow_policy:field("staging-overflow").value});
  await settings();announce("Staging limits saved.");
});
function balanceControls(parent,info={},credentials=false){
  if(info.checked_at)quietText(parent,dateStamp(info.checked_at,"Last balance check · "));
  if(info.next_check)quietText(parent,slotStamp(info.next_check,"Paid requests suspended · Next balance check "));
  if(info.check_error)quietText(parent,info.check_error).classList.add("warning-text");
  const check=button(panelActions(parent),"Check balance now",async()=>{
    check.disabled=true;
    try{
      const result=await call("/api/v2/settings/twexapi/balance",{});
      const message=result.exhausted?"TwexAPI credits exhausted. Paid requests remain suspended.":
        "TwexAPI balance · "+formatNumber(result.credits)+" credits";
      if(credentials)await loadProviderCredentials(message);
      else await refreshConnectors();
      announce(message);
    }finally{check.disabled=false;}
  },"quiet");
  check.disabled=!twexReady;
  const f=info.forecast;
  if(!f)return;
  if(credentials){
    quietText(parent,"Estimated remaining · "+formatNumber(f.remaining)+" credits");
    return;
  }
  append(parent,"h4","Estimated use of "+formatNumber(f.remaining)+" remaining credits");
  connectorFacts(parent,[["Timeline pages only",formatNumber(f.pages)],
    ["Pages with typical lookups",f.pages_with_lookups==null?"No page history":formatNumber(f.pages_with_lookups)],
    ["Thread or status lookups",formatNumber(f.lookups)],["Dated search results",formatNumber(f.search_results)]]);
  quietText(parent,"Each estimate uses the whole balance. "+(f.page_samples?
    "Based on "+formatNumber(f.page_samples)+" paid timeline pages and observed lookup costs.":
    "Assumes 20 results per timeline page until page history is available."));
  const rows=[["paid_live","If all timeline polls used TwexAPI"],["adaptive","FxTwitter with TwexAPI fallback only"],
    ["live","Current live polling"],["combined","All activity including archival"]];
  tableRows(parent,"TwexAPI balance projections",["Usage","Credits / day","Days left"],rows.map(([key,label])=>
    [label,formatNumber(f.daily[key]),f.days[key]==null?"—":f.days[key]>0&&f.days[key]<0.1?"<0.1":formatNumber(f.days[key])]));
  quietText(parent,"Installation-wide estimates over "+f.days_sampled+(f.days_sampled===1?" day":" days")+", up to 7. The first row adds the estimated cost of free pages for authors using FxTwitter with TwexAPI fallback. A dash means no paid use was observed. Other clients and billing adjustments are excluded.");
}
const providerCredentialPath="/api/v2/settings/credentials";
let providerCredentialLoad=0;
async function loadProviderCredentials(message=""){
  const generation=++providerCredentialLoad,scope=undoScope();
  const status=field("provider-credential-status"),keys=field("provider-key-list"),cookies=field("provider-cookie-list");
  status.textContent="Loading credentials…";
  try{
    const data=await call(providerCredentialPath);
    if(generation!==providerCredentialLoad||scope!==undoScope()||sessionSuspended)return;
    setTwexReady(data.twexapi_ready);
    const direct=field("direct-key-list");
    keys.replaceChildren();direct.replaceChildren();cookies.replaceChildren();
    quietText(cookies,"Service state directory · "+data.state_directory).style.overflowWrap="anywhere";
    for(const item of data.items){
      const cookie=["youtube","substack"].includes(item.provider);
      const label=({twexapi:"TwexAPI",openai:"OpenAI",openrouter:"OpenRouter",youtube:"YouTube",
        substack:item.host==="substack.com"?"Substack · shared":item.host})[item.provider];
      const saved=item.revision&&item.revision!=="missing";
      const group=cookie?cookies:item.provider==="twexapi"?keys:direct;
      const row=append(group,"section",""),heading=append(row,"div","");
      heading.className="status-title";
      append(heading,"strong",label);
      const state=item.status||(item.blocked?"read only":saved?"saved":"not configured");
      badge(heading,state,state==="readable"?"good":state==="unreadable"?"danger":undefined);
      if(cookie&&item.location)quietText(row,item.location).style.overflowWrap="anywhere";
      if(item.provider==="twexapi"&&data.twexapi_ready)balanceControls(row,data.twexapi,true);
      if(item.blocked){quietText(row,item.blocked);continue;}
      const actions=panelActions(row);
      const edit=(saved?"Replace ":"Add ")+label+(cookie?" cookies":" key");
      button(actions,edit,()=>editProviderCredential(item,label,data.youtube_limit));
      if(saved)button(actions,"Remove",async()=>{
        if(!await confirmDashboardAction("Remove "+label+"?",
          "This deletes the saved credential for every collection on this installation. It does not revoke it with the provider.",
          "Remove",{destructive:true}))return;
        if(scope!==undoScope())return;
        await call(providerCredentialPath,{provider:item.provider,host:item.host,revision:item.revision,action:"remove"});
        await loadProviderCredentials(label+" removed.");
      },"danger").setAttribute("aria-label","Remove "+label);
    }
    if(!data.items.find(i=>i.provider==="substack")?.blocked)
      button(panelActions(cookies),"Add publication cookie",()=>editProviderCredential(
        {provider:"substack",host:"",revision:"missing"},"Substack publication",data.youtube_limit));
    status.textContent=message;
  }catch(error){
    if(generation===providerCredentialLoad)status.textContent=error.message;
  }
}
field("refresh-provider-credentials").onclick=()=>void loadProviderCredentials();

function editProviderCredential(item,label,limit){
  const scope=undoScope(),youtube=item.provider==="youtube",substack=item.provider==="substack";
  const dialog=append(document.body,"dialog","");
  dialog.className="dashboard-dialog";
  const title=(item.revision==="missing"?"Add ":"Replace ")+label;
  dialog.setAttribute("aria-label",title);
  append(dialog,"h3",title);
  quietText(dialog,"Used across all collections on this installation. Saved values cannot be displayed again.");
  if(!field("lan-warning").hidden)
    append(dialog,"p","This connection uses unencrypted LAN HTTP. Anyone monitoring the network could read this credential.").className="warning-text";
  const form=append(dialog,"form","");form.className="form-grid";form.autocomplete="off";
  function input(title,tag="input"){
    const container=append(form,"label",title);
    container.className="capture-wide";
    const control=append(container,tag,"");
    control.autocomplete="off";control.spellcheck=false;
    return control;
  }
  let host;
  if(substack&&!item.host){
    host=input("Publication hostname");host.placeholder="newsletter.example.org";host.required=true;
  }
  const help=youtube?"Export only YouTube cookies in Netscape format. Choose a file or paste its contents. Saving enables authenticated retrieval for completed uploads.":
    substack?"Paste substack.sid=VALUE or connect.sid=VALUE from your signed-in browser. Separate both with a semicolon if needed.":
    "Paste the key alone, without a Bearer prefix.";
  quietText(form,help).classList.add("capture-wide");
  const secret=input(youtube?"Netscape cookie text":substack?"Session cookie":"API key",youtube?"textarea":"input");
  if(youtube)secret.rows=5;
  else{secret.type="password";secret.autocomplete="new-password";secret.required=true;}
  let file;
  if(youtube){
    file=input("YouTube cookie file");file.type="file";
    file.onchange=()=>{if(file.files.length)secret.value="";};
    secret.oninput=()=>{file.value="";};
  }
  const error=append(form,"p","");error.setAttribute("role","alert");error.className="warning-text capture-wide";
  const actions=panelActions(form);actions.classList.add("capture-wide");
  const cancel=button(actions,"Cancel",()=>dialog.close());
  const save=append(actions,"button","Save credential");save.type="submit";save.className="primary";
  form.onsubmit=async event=>{
    event.preventDefault();
    if(save.disabled||scope!==undoScope())return;
    save.disabled=cancel.disabled=true;error.textContent="";
    try{
      if(host?.value.trim().toLowerCase()==="substack.com")throw Error("Use the shared Substack row for a .substack.com session.");
      const source=file?.files[0];
      if(source&&source.size>limit)throw Error("Choose a cookie file no larger than "+formatBytes(limit)+".");
      const value=source?await source.text():secret.value.trim();
      if(!value)throw Error("Enter a credential before saving.");
      if(!dialog.open||scope!==undoScope())return;
      await call(providerCredentialPath,{provider:item.provider,host:host?host.value.trim().toLowerCase():item.host,
        revision:item.revision,action:"save",value});
      dialog.close();
      if(scope===undoScope())await loadProviderCredentials(label+" saved.");
    }catch(exc){
      error.textContent=exc.message;
    }finally{save.disabled=cancel.disabled=false;}
  };
  dialog.addEventListener("close",()=>{form.reset();dialog.remove();},{once:true});
  showDashboardDialog(dialog);
  (host||secret).focus();
}

let serverTransferStorageBusy=false,serverTransferRevision,serverTransferExpiry;
async function loadServerTransferStorage(update){
  if(serverTransferStorageBusy)return;
  serverTransferStorageBusy=true;
  const status=field("server-transfer-storage-status"),save=field("save-server-transfer-retention");
  const refresh=field("refresh-server-transfer-storage"),endpoint="/api/v2/settings/server-transfers";
  const settings=field("server-transfer-expiry-control");
  save.disabled=refresh.disabled=true;
  if(serverTransferExpiry)serverTransferExpiry.input.disabled=true;
  status.textContent=update?"Saving expiry…":"Loading server transfers…";
  try{
    if(update)await call(endpoint,update);
    const data=await call(endpoint);
    if(data.revision!==serverTransferRevision){
      settings.replaceChildren();
      serverTransferRevision=data.revision;
      serverTransferExpiry=choiceSlider(settings,"Expire after inactivity",
        [null,...powersOfTwo(1,365),7,14,30,60,90,180],data.retention_days,
        days=>days===null?"No expiry":days===1?"1 day":days+" days");
    }
    field("server-transfer-storage-total").textContent="Total workspace size · "+formatBytes(data.total_bytes);
    const list=field("server-transfer-workspaces");
    list.replaceChildren();
    if(data.workspaces.length){
      const states={activated:"Activated",ready:"Ready to send",preparing:"Preparation incomplete",
        unconfirmed:"Activation unconfirmed",unavailable:"Unavailable"};
      const stamp=value=>sortCell(dateStamp(value),value?Date.parse(value):null);
      tableRows(list,"Server transfer workspaces",["Split","Status","Size","Prepared","Last used","Expires"],
        data.workspaces.map(item=>[
          item.display_name||item.workspace,
          states[item.status],
          sortCell(formatBytes(item.bytes),item.bytes),
          stamp(item.prepared_at),
          stamp(item.last_used_at),
          item.expires_at?stamp(item.expires_at):"—",
        ]), (row,index)=>{row.cells[0].title=data.workspaces[index].workspace;});
    }else quietText(list,"No server transfer workspaces.");
    status.textContent=update?"Expiry saved.":"";
  }catch(error){
    status.textContent=actionFailure(update?"Save transfer expiry":"Load transfer workspaces",error,{area:"Settings"});
  }finally{
    serverTransferStorageBusy=false;
    refresh.disabled=false;
    save.disabled=!serverTransferExpiry;
    if(serverTransferExpiry)serverTransferExpiry.input.disabled=false;
  }
}
field("server-transfer-retention").addEventListener("submit",event=>{
  event.preventDefault();
  if(serverTransferExpiry)void loadServerTransferStorage({
    revision:serverTransferRevision,retention_days:serverTransferExpiry.read(),
  });
});
field("refresh-server-transfer-storage").onclick=()=>void loadServerTransferStorage();
let pathTagEpoch=0;
const pathTagWrites=new Set();
function renderPathTags(tags,focusIndex=null){
  const panel=field("tag-vocabulary"),scope=undoScope();
  preserveViewport(()=>{
    panel.replaceChildren();
    tags.forEach((tag,index)=>{
      const chip=append(panel,"span","");chip.className="tag";
      append(chip,"span",tag);
      const remove=button(chip,"×",()=>{if(scope===undoScope())return updatePathTags([tag],true,index);},
        "danger tag-chip-action");
      remove.setAttribute("aria-label","Remove "+tag+" from approved path tags");
      remove.title="Remove "+tag;
      remove.disabled=pathTagWrites.has(scope);
    });
    if(focusIndex!==null)
      (panel.querySelectorAll("button")[Math.min(focusIndex,tags.length-1)]||field("tag-input")).focus({preventScroll:true});
  });
}
function syncPathTagControls(){
  const busy=pathTagWrites.has(undoScope());
  field("tag-add").disabled=busy;
  for(const control of field("tag-vocabulary").querySelectorAll("button"))control.disabled=busy;
}
async function updatePathTags(tags,remove,focusIndex=null){
  const scope=undoScope();
  if(!tags.length||field("tag-vocabulary").dataset.scope!==scope||pathTagWrites.has(scope))return;
  const draft=field("tag-input").value;
  pathTagWrites.add(scope);pathTagEpoch++;syncPathTagControls();
  try{
    const data=await call("/api/v2/settings/tag-vocabulary",{tags,remove});
    pathTagWrites.delete(scope);
    if(scope!==undoScope())return;
    pathTagEpoch++;
    renderPathTags(data.tags,focusIndex);
    if(!remove&&field("tag-input").value===draft)field("tag-input").value="";
    announce(remove?"Approved path tag removed.":"Approved path tags updated.");
  }finally{pathTagWrites.delete(scope);syncPathTagControls();}
}
field("tag-form").onsubmit=report(()=>{
  const tags=field("tag-input").value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
  return updatePathTags(tags,false);
});
async function canLeaveCollection() {
  if(libraryBatchBusy||stageBatchCount)throw Error("Finish the batch operation before switching collections.");
  if(pending||captureBusy)throw Error("Resolve the pending capture before switching collections.");
  if(sourceDirectoryBusy)throw Error("Finish saving the source before switching collections.");
  const sourceEdits=sourceDirectoryEditor||sourceDirectoryRename;
  const connectorEdits=connectorEditPanel?.querySelector("form")?.isConnected||classifierEditPanel?.isConnected||authorDrafts.size;
  if(sourceEdits||connectorEdits){
    const edits=sourceEdits&&connectorEdits?"source directory and connector":sourceEdits?"source directory":"connector";
    return confirmDashboardAction("Leave this collection?","This discards unsaved "+edits+" edits.","Discard edits and continue");
  }
  return true;
}
async function switchCollection(value,{traversal=false,destination}={}) {
  if(value===selectedCollection)return true;
  if(!await canLeaveCollection())return false;
  rememberCollectionView();
  if(!traversal){
    const saved=readCollectionView(value);
    const page=selectedCollection&&navigationHash?activePage:"overview-page";
    history.pushState(null,"",destination?"#"+destination:saved?.hash||"#"+new URLSearchParams({collection:value,page}));
  }
  location.reload();
  return true;
}
let collectionInventoryEpoch=0;
async function loadCollectionSettings(){
  const epoch=++collectionInventoryEpoch,installation=browserSession?.installation;
  if(!installation||sessionSuspended)return;
  const status=field("collections-status"),container=field("collections-list");
  const current=()=>epoch===collectionInventoryEpoch&&installation===browserSession?.installation&&!sessionSuspended;
  if(!container.hasChildNodes()){
    status.hidden=false;
    status.textContent="Loading collections…";
  }
  let result;
  try{
    result=await call("/api/v2/collections?view=inventory");
  }catch(error){
    if(current()){status.hidden=false;status.textContent=actionFailure("Load collections",error,{area:"Settings"});}
    return;
  }
  if(!current())return;
  browserSession.collections=result.items.map(item=>item.id);
  collectionNames=new Map(result.items.map(item=>[item.id,item.display_name]));
  refreshCollectionLabels();
  const table=document.createElement("table");
  const head=append(append(table,"thead",""),"tr","");
  for(const label of ["Collection","Library","Staging inbox","Actions"])append(head,"th",label).scope="col";
  const body=append(table,"tbody","");
  const rows=result.items.sort((a,b)=>a.display_name.localeCompare(b.display_name)||a.id.localeCompare(b.id));
  for(const item of rows){
    const row=append(body,"tr","");
    const cell=append(row,"td","");
    const title=append(cell,"div","");title.className="status-title";
    append(title,"strong",item.display_name);
    if(item.id===selectedCollection)badge(title,"Active","info");
    if(item.transfer_state)badge(title,{frozen:"Transfer frozen",retired:"Retired",incoming:"Awaiting activation"}[item.transfer_state],"warn");
    const details=append(cell,"details","");
    append(details,"summary","Details");
    detailList(details,[["Collection ID",item.id],["Vault folder","library/"+item.vault_folder+"/"]]);
    if(item.delete_blocker)append(details,"p",item.delete_blocker).className="muted";
    append(row,"td",formatNumber(item.library));
    append(row,"td",formatNumber(item.staging));
    const actions=append(append(row,"td",""),"div","");actions.className="toolbar";
    const open=button(actions,"Open",()=>switchCollection(item.id),"quiet");
    open.disabled=item.id===selectedCollection;
    const rename=button(actions,"Rename",()=>openCollectionRename(item.id),"quiet");
    const split=button(actions,"Split",()=>openCollectionSplit(item.id),"quiet");
    rename.disabled=split.disabled=!!item.transfer_state;
    const remove=button(actions,"Delete",()=>deleteCollection(item),"danger");
    remove.disabled=!!item.delete_blocker;
    if(item.delete_blocker)remove.title=item.delete_blocker;
  }
  container.replaceChildren(table);
  status.hidden=true;
}
async function deleteCollection(item){
  const active=item.id===selectedCollection;
  if(active&&!await canLeaveCollection())return;
  if(!await confirmDashboardAction("Delete collection?",
    "Permanently delete the empty collection “"+item.display_name+"” ("+item.id+")?",
    "Delete collection",{destructive:true}))return;
  try{
    await call("/api/v2/collections/"+encodeURIComponent(item.id)+"/delete",{revision:item.revision});
  }catch(error){
    await loadCollectionSettings();
    throw error;
  }
  forgetOverviewPreview(item.id);
  try{sessionStorage.removeItem(collectionViewKey(item.id));}catch{}
  if(active){
    history.replaceState(null,"","#page=settings-page&settings=Collections");
    location.reload();
    return;
  }
  await loadCollectionSettings();
  announce("Collection deleted.");
}
let collectionCreateDraft=null;
field("collection-create").onsubmit=report(async()=>{
  if(pending||captureBusy)throw Error("Resolve the pending capture before creating another collection.");
  const input=field("collection-create-name"),submit=field("collection-create").querySelector("button");
  if(submit.disabled)return;
  const name=input.value.trim();
  if(collectionCreateDraft?.display_name!==name)collectionCreateDraft={display_name:name,request_id:requestId()};
  input.disabled=submit.disabled=true;
  try{
    const result=await call("/api/v2/collections",collectionCreateDraft);
    if(await switchCollection(result.id))collectionCreateDraft=null;
    else await loadCollectionSettings();
  }finally{input.disabled=submit.disabled=false;}
});
let renameCollectionDraft=null,renameCollectionEpoch=0,renameCollectionSaving=false;
function collectionRenameControls(ready,saving=false){
  field("collection-rename-save").disabled=!ready;
  field("collection-rename-name").disabled=!ready;
  field("collection-rename-close").disabled=saving;
}
async function openCollectionRename(id){
  const dialog=field("collection-rename-dialog"),input=field("collection-rename-name"),status=field("collection-rename-status");
  const path="/api/v2/collections/"+encodeURIComponent(id)+"/name",epoch=++renameCollectionEpoch;
  renameCollectionDraft=null;
  input.value="";
  field("collection-rename-id").textContent=id;
  status.textContent="Loading collection name…";
  collectionRenameControls(false);
  showDashboardDialog(dialog);
  try{
    const record=await call(path);
    if(epoch!==renameCollectionEpoch)return;
    renameCollectionDraft={...record,path};
    input.value=record.display_name;
    status.textContent="";
    collectionRenameControls(true);
    input.focus();
    input.select();
  }catch(error){
    if(epoch===renameCollectionEpoch)status.textContent=actionFailure("Load collection name",error,{subject:{title:collectionLabel(id)},area:"Settings"});
  }
}
field("collection-rename-close").onclick=()=>field("collection-rename-dialog").close();
field("collection-rename-dialog").addEventListener("cancel",event=>{
  if(renameCollectionSaving)event.preventDefault();
});
field("collection-rename-dialog").addEventListener("close",()=>{
  renameCollectionEpoch++;
  renameCollectionDraft=null;
  renameCollectionSaving=false;
});
field("collection-rename-form").onsubmit=async event=>{
  event.preventDefault();
  const draft=renameCollectionDraft,epoch=renameCollectionEpoch,status=field("collection-rename-status");
  if(!draft||renameCollectionSaving)return;
  const name=field("collection-rename-name").value.trim();
  if(!name){status.textContent="Enter a collection name.";return;}
  renameCollectionSaving=true;
  collectionRenameControls(false,true);
  try{
    const result=await call(draft.path,{display_name:name,revision:draft.revision});
    if(epoch!==renameCollectionEpoch)return;
    collectionNames.set(result.id,result.display_name);
    refreshCollectionLabels();
    field("collection-rename-dialog").close();
    announce("Collection renamed.");
    void loadCollectionSettings();
  }catch(error){
    if(epoch!==renameCollectionEpoch)return;
    renameCollectionSaving=false;
    collectionRenameControls(true);
    status.textContent=actionFailure("Rename collection",error,{subject:{title:draft.display_name},area:"Settings"});
  }
};
async function connected(session) {
  const resume=sessionSuspended&&browserSession?.installation===session.installation_id&&
    selectedCollection&&session.collections.includes(selectedCollection);
  sessionDetails(session);sessionSuspended=false;
  document.body.classList.add("connected");
  field("login-brand").hidden=true;
  field("reconnect-card").hidden=true;
  field("token").value="";field("connect").hidden=true;field("dashboard").hidden=false;
  if(resume){
    field("status").textContent="Signed in. Your unsaved edits are unchanged.";
    for(const [key,edit] of pollTierEdits)if(edit.error)notifyPollTierFailure(key,edit);
    if(activePage==="connectors-page"){
      syncPollingTierControls(field("connector-list"),connectorItems);void connectors();
    }else if(activePage==="overview-page"){
      void overview(false);
      warmConnectors();
    }
    for(const p of reviewPreviews)if(p.state==="error")queueReviewPreview(p);
    for(const card of stageCards.values())if(card.state==="error")card.state="queued";
    restorePendingActions();void pumpReviewPreviews();void pumpStageCards();
    void refreshStageClassification();
    return;
  }
  const available=session.collections||[];
  const route=new URLSearchParams(location.hash.slice(1));
  const requested=route.get("collection");
  selectedCollection=available.length===1?available[0]:available.includes(requested)?requested:null;
  if(selectedCollection)try{
    const recent=[...new Set([selectedCollection,...collectionHistory()])];
    sessionStorage.setItem("docsrc-collections:"+browserSession.installation,JSON.stringify(recent));
  }catch{}
  field("dashboard-nav").hidden=!selectedCollection;
  field("dashboard-shortcuts").hidden=!selectedCollection;
  field("skip-dashboard").hidden=!selectedCollection;
  field("dest").replaceChildren(...(selectedCollection?[new Option(selectedCollection,selectedCollection)]:[]));
  refreshCollectionLabels();desk.collection();
  field("capture").hidden=!selectedCollection;
  if(selectedCollection) {
    restorePendingActions();
    void refreshStageClassification();
    const saved=readCollectionView(selectedCollection);
    const resume=saved?.hash===location.hash?saved:null;
    if(resume?.dashboard)dashboardPositions.set(resume.hash,resume.dashboard);
    const pageLoad=restoreDashboardRoute(route,{reader:resume?.reader});
    await pageLoad;
    if(activePage==="overview-page")warmConnectors();
  }
  else {
    navigationHash=location.hash;
    for(const p of document.querySelectorAll(".dashboard-page"))p.hidden=p.id!=="settings-page";
    field("section-picker").setAttribute("aria-expanded","true");
    field("status").textContent="Choose a collection to continue.";
  }
}
field("connect").onsubmit=report(async()=>connected(await call("/api/v2/session",{},field("token").value)));
field("logout").onclick=report(async()=>{await call("/api/v2/session/logout",{});clearOverviewPreviews();location.reload();});
let navigationHash=null,navigationInProgress=null,dashboardVisit=null;
const dashboardPositions=new Map();
const dashboardDisclosures="details[data-scroll-key]";
const collectionViewKey=collection=>"docsrc-collection-view:"+browserSession.installation+":"+collection;
function readCollectionView(collection){
  try{
    const saved=JSON.parse(sessionStorage.getItem(collectionViewKey(collection)));
    const route=new URLSearchParams(saved?.hash?.slice(1));
    return route.get("collection")===collection?saved:null;
  }catch{return null;}
}
function rememberCollectionView(){
  if(!selectedCollection||!browserSession||sessionSuspended||!navigationHash)return;
  rememberDashboardPosition();
  try{
    sessionStorage.setItem(collectionViewKey(selectedCollection),JSON.stringify({
      hash:navigationHash,dashboard:dashboardPositions.get(navigationHash),reader:desk.captureReaderPosition(navigationHash)
    }));
  }catch{/* Navigation also works when browser storage is unavailable. */}
}
window.addEventListener("pagehide",()=>{
  if(location.hash===navigationHash)rememberCollectionView();
});
// Restore after the route's data renders, when its anchor can be found again.
history.scrollRestoration="manual";
for(const event of ["wheel","touchmove","pointerdown","keydown"]){
  window.addEventListener(event,()=>{
    if(dashboardVisit)dashboardVisit.interacted=true;
    desk.cancelFeedRestore();
  },{capture:true,passive:true});
}
function rememberDashboardPosition(){
  const page=field(activePage);
  if(!navigationHash||dashboardVisit&&!dashboardVisit.interacted||page.hidden||field("dashboard").hidden)return;
  const position=DardaUI.captureViewScroll(page,{selector:viewportRows,
    key:element=>element.closest("dialog")?null:viewportKey(element),inset:visibleViewportTop()});
  const disclosures=[...page.querySelectorAll(dashboardDisclosures+"[open]")]
    .filter(details=>details.getClientRects().length&&!details.closest("dialog")).map(details=>details.dataset.scrollKey);
  dashboardPositions.delete(navigationHash);
  const charts=activePage==="overview-page"?Object.fromEntries(overviewChartSelections):undefined;
  dashboardPositions.set(navigationHash,{position,disclosures,charts,source:desk.inspectedSource(),scope:undoScope()});
  if(dashboardPositions.size>80)dashboardPositions.delete(dashboardPositions.keys().next().value);
}
function restoreDashboardPosition({source=false,initial=false}={}){
  const page=field(activePage),saved=dashboardPositions.get(navigationHash);
  if(!saved||saved.scope!==undoScope()){
    if(initial)DardaUI.restoreViewScroll(page,null);
    return;
  }
  const open=new Set(saved.disclosures);
  for(const details of page.querySelectorAll(dashboardDisclosures))
    if(details.getClientRects().length&&!details.closest("dialog"))details.open=open.has(details.dataset.scrollKey);
  DardaUI.restoreViewScroll(page,saved.position,visibleViewportTop());
  if(source&&saved.source)desk.restoreSource(saved.source);
}
async function visitDashboardView(change,{restore=true}={}){
  rememberDashboardPosition();
  const visit={scope:undoScope(),previous:navigationHash,interacted:false};dashboardVisit=visit;
  try{return await change();}
  finally{
    if(dashboardVisit===visit){
      dashboardVisit=null;
      if(restore&&!sessionSuspended&&undoScope()===visit.scope&&!visit.interacted)
        restoreDashboardPosition({source:true,initial:visit.previous!==navigationHash});
    }
  }
}
const dashboardTagOrigins=["all","manual","automated","semantic"];
const searchRouteLimits={query:4096,author:200,kind:32,tag:512};
function readSearchRoute(route,prefix){
  return Object.fromEntries(Object.entries(searchRouteLimits).map(([name,length])=>[name,(route.get(prefix+"-"+name)||"").slice(0,length)]));
}
function restoreRouteOption(id,value){
  const select=field(id),index=[...select.options].findIndex(option=>option.value===value);
  select.selectedIndex=Math.max(0,index);
  return select.value;
}
function restoreDashboardRoute(route,{reader}={}){
  const requested=route.get("page"),page=requested&&field(requested)?.classList.contains("dashboard-page")?requested:"overview-page";
  return showPage(page,{focus:false,navigate:"replace",route,reader});
}
function restoreDashboardParameters(page,route){
  if(page==="library-page"){
    if(libraryBatchBusy)throw Error("Finish the library operation first.");
    const view=route.get("library");
    resetTagSelection();
    activeLibraryTab=["tags","bookmarks","notes","withdrawn"].includes(view)?view:"sources";
    if(activeLibraryTab==="tags"){
      librarySelectedTag=(route.get("tag-path")||"").slice(0,512);
      restoreRouteOption("library-tag-origin",route.get("tag-origin"));
      libraryTagsLoaded=false;
    }
    if(["sources","bookmarks","notes"].includes(activeLibraryTab)){
      const origin=route.get("library-origin");
      librarySearch={...readSearchRoute(route,"library"),origin:dashboardTagOrigins.includes(origin)?origin:"all",
        sort:restoreRouteOption("library-sort",route.get("library-sort")??desk.preference("library-sort")),
        reposts:restoreRouteOption("library-reposts",route.get("library-reposts")),
        indexed:restoreRouteOption("library-indexed",route.get("library-indexed")),
        website:(route.get("library-website")||"").slice(0,253),
        since:(route.get("library-since")||"").slice(0,10),until:(route.get("library-until")||"").slice(0,10)};
      restoreLibrarySearch();
    }
    setMonitoredScope("library",activeLibraryTab==="sources"?readMonitoredScope(route):null);
    closeQueueFilters("library");
  }
  if(page==="staging-page"){
    const view=route.get("stage");
    stageApplied=readSearchRoute(route,"stage");
    stageSort=restoreRouteOption("stage-sort",route.get("stage-sort")??desk.preference("stage-sort"));
    restoreRouteOption("classifier-audit-days",route.get("audit-days"));
    restoreRouteOption("classifier-audit-outcome",route.get("audit-outcome"));
    setMonitoredScope("stage",readMonitoredScope(route));
    setStageView(["inbox","filtered","all","audit"].includes(view)?view:"inbox",{navigate:false});
    restoreQueueSearch("stage",stageApplied);
    clearStageSelection();
    closeQueueFilters("stage");
  }
}
function restoreConnectorRoute(route,tab){
  const generation=route.get("connector-generation");
  const entry=route.get("connector-entry");
  if(entry&&selectedCollection===route.get("collection")){
    desk.restoreProvider(route);
    focusConnectorSource({kind:tab,generation:entry,author_key:route.get("connector-locator")});
    return true;
  }
  if(!generation)desk.restoreProvider(route);
  else if(selectedCollection===route.get("collection")){
    if(route.has("section"))desk.restoreProvider(route);
    const connector=connectorItems.find(item=>item.generation===generation&&item.definition.kind===tab);
    const member=connector?.authors?.find(author=>author.source_ref===route.get("connector-source"));
    if(!connector||connector.authors&&!member)throw Error("The monitored source is no longer configured.");
    focusConnectorSource({kind:tab,generation,author_key:member?.author_url},{openEditor:true});
  }
}
const followDashboardHistory=report(async()=>{
  const hash=location.hash;
  if(!browserSession||sessionSuspended||hash===navigationHash||hash===navigationInProgress)return;
  const previous=navigationHash,route=new URLSearchParams(hash.slice(1)),collection=route.get("collection");
  navigationInProgress=hash; // A traversal can dispatch both popstate and hashchange.
  try{
    if(collection&&collection!==selectedCollection&&browserSession.collections.includes(collection)){
      if(await switchCollection(collection,{traversal:true}))return;
      if(location.hash===hash&&navigationHash===previous)history.replaceState(null,"",previous);
      return;
    }
    if(!selectedCollection)return;
    await restoreDashboardRoute(route);
  }catch(error){
    if(previous&&location.hash===hash&&navigationHash===previous)history.replaceState(null,"",previous);
    throw error;
  }finally{
    if(navigationInProgress===hash)navigationInProgress=null;
  }
});
window.addEventListener("popstate",followDashboardHistory);
window.addEventListener("hashchange",followDashboardHistory);
function rememberNavigation(mode="push") {
  if(!selectedCollection)return;
  field("brand-home").href="#"+new URLSearchParams({collection:selectedCollection,page:"overview-page"});
  const route=new URLSearchParams({collection:selectedCollection,page:activePage});
  if(activePage==="operations-page")route.set("operations",operationTab);
  if(activePage==="index-page")route.set("index",activeIndexTab);
  if(activePage==="connectors-page")route.set("connector",activeConnectorTab);
  if(activePage==="library-page"){
    route.set("library",activeLibraryTab);
    if(["sources","bookmarks","notes"].includes(activeLibraryTab)){
      for(const [name,value] of Object.entries(librarySearch))
        if(value&&(name!=="origin"||value!=="all"))route.set("library-"+name,value);
    }else if(activeLibraryTab==="tags"){
      if(librarySelectedTag)route.set("tag-path",librarySelectedTag);
      const origin=libraryTagOrigin();if(origin!=="all")route.set("tag-origin",origin);
    }
  }
  const scope=activePage==="staging-page"?stageSourceScope:activePage==="library-page"&&activeLibraryTab==="sources"?librarySourceScope:null;
  if(scope){route.set("monitored-source",scope.id);route.set("monitored-source-name",scope.name);}
  if(activePage==="staging-page"){
    route.set("stage",stageView);
    for(const [name,value] of Object.entries(stageApplied))
      if(value)route.set("stage-"+name,value);
    if(stageSort!=="newest")route.set("stage-sort",stageSort);
    if(stageView==="audit"){
      route.set("audit-days",field("classifier-audit-days").value);
      route.set("audit-outcome",field("classifier-audit-outcome").value);
    }
  }
  desk.route(route);
  const hash="#"+route.toString();
  if(location.hash!==hash){
    if(mode==="push")rememberDashboardPosition();
    history[mode==="replace"?"replaceState":"pushState"](null,"",hash);
  }
  navigationHash=hash;
}
function showPage(page,options={}){
  if(selectedCollection)return visitDashboardView(()=>displayDashboardPage(page,options),{restore:!options.captureInput});
}
function focusDashboardAnchor(page,anchor){
  const root=field(page),node=field(anchor);
  const target=node&&root.contains(node)?node:root.querySelector('[data-scroll-key="'+CSS.escape(anchor)+'"],[data-undo-key="'+CSS.escape(anchor)+'"]');
  if(!target||target.closest("[hidden]"))return false;
  if(target.matches("details"))target.open=true;
  const focus=target.matches("details")?target.querySelector("summary"):target;
  if(!focus.hasAttribute("tabindex")&&!focus.matches("summary,button,a,input,select,textarea"))focus.tabIndex=-1;
  focus.focus({preventScroll:true});
  target.scrollIntoView({block:"center",behavior:"instant"});
  return true;
}
async function displayDashboardPage(page,{focus=true,captureInput=false,navigate="push",tab,route,reader}={}) {
  const visit=dashboardVisit;
  const anchor=route?.get("anchor");
  closeSourceMenu();desk.leave();
  if(route){
    restoreDashboardParameters(page,route);
    if(page==="index-page"){
      const index=route.get("index");
      tab=index&&field(index)?.hasAttribute("data-index-view")?index:"index-build-view";
    }else if(page==="connectors-page")tab=route.get("connector")||"overview";
    else if(page==="settings-page")tab=route.get("settings")||"General";
    else if(page==="sources-page"&&["table","details","library"].includes(route.get("source-view")))desk.setDirectory(route.get("source-view"));
  }
  if(page==="operations-page")selectOperationTab(route?.get("operations")||tab||operationTab,anchor);
  if(page==="index-page"&&tab)activeIndexTab=tab;
  if(page==="settings-page"&&tab)desk.settingsView(tab,false);
  if(page==="connectors-page"&&tab){
    if(connectorTabScope===undoScope()&&connectorViewScope===connectorTabScope&&connectorKinds.length){
      selectConnectorTab(configuredConnectorTabs().includes(tab)?tab:"overview",{scroll:false,navigate:false});
    }else{
      connectorTabScope=undoScope();
      activeConnectorTab=tab;
    }
  }
  if(activePage==="staging-page"&&page!=="staging-page"){
    ++stageGeneration;stageListBusy=false;resetStagePagination();
  }
  if(activePage==="library-page"&&page!=="library-page"){
    ++libraryLoadEpoch;libraryLoading=false;resetLibraryPagination();resetTagSelection();clearLibrarySelection();
  }
  cancelIndexConfirmation();activePage=page;rememberNavigation(navigate);
  for(const p of document.querySelectorAll(".dashboard-page"))p.hidden=p.id!==page;
  for(const b of document.querySelectorAll("#dashboard-nav [data-panel]")){
    const current=b.dataset.panel===page;b.setAttribute("aria-pressed",String(current));
    if(current){b.setAttribute("aria-current","page");field("page-label").textContent=b.querySelector("span").textContent.trim();}
    else b.removeAttribute("aria-current");
  }
  for(const b of field("dashboard-shortcuts").querySelectorAll("[data-shortcut]")){
    if(b.dataset.shortcut===page)b.setAttribute("aria-current","page");
    else b.removeAttribute("aria-current");
  }
  field("section-picker").setAttribute("aria-expanded","false");
  desk.navigate(page);
  if(reader)desk.restoreReaderPosition(navigationHash,reader);
  if(captureInput)window.scrollTo({top:0,behavior:"instant"});
  else restoreDashboardPosition({initial:true});
  if(focus){
    const heading=field(page).querySelector("h2");
    heading.tabIndex=-1;
    (captureInput&&!field("capture").hidden?field("content"):heading).focus({preventScroll:true});
  }
  void refreshNavigationCounts();
  if(page==="overview-page"){
    const load=overview(false,{entry:true});
    if(anchor||dashboardPositions.has(navigationHash))await load;
  }
  else if(page==="capture-page")await captures(captureOffset);
  else if(page==="staging-page"){await list();}
  else if(page==="library-page")await library();
  else if(page==="index-page"){await indexDashboard(true);if(dashboardVisit===visit)await showIndexTab(activeIndexTab);}
  else if(page==="sources-page"){
    await Promise.all([loadSourceDirectory(),field("source-library-view").hidden?null:loadSourceLibrary()]);
    const record=route?.get("source-record");
    if(record&&dashboardVisit===visit&&!visit.interacted){
      const item=sourceDirectoryItems.find(item=>item.id===record&&!undoPending("directory:"+item.id));
      if(!item)throw Error("This source is no longer available.");
      const trigger=field("source-directory-list").querySelector('.directory-table [data-undo-key="'+CSS.escape("directory:"+record)+'"] .source-open');
      openSourceDirectoryInspector(item,trigger||field(page).querySelector("h2"));
      visit.interacted=true;
    }
  }
  else if(page==="connectors-page"){
    await connectors();
    if(route&&dashboardVisit===visit&&connectorKinds.length){
      if(route.get("connector-entry")){
        if(!visit.interacted&&restoreConnectorRoute(route,tab))visit.interacted=true;
      }else restoreConnectorRoute(route,tab);
    }
    if(activeConnectorTab==="overview"&&dashboardPositions.has(navigationHash))await refreshConnectorActivity();
  }
  else if(page==="consumers-page")await consumers();
  else if(page==="settings-page"){
    // Routing is browser-local. Initialize synchronously on navigation, not
    // after remote settings calls that may overwrite in-progress edits.
    loadObsidianRouting();loadGptSubscription();loadAuthorSignal();
    field("scheduled-poll-notifications").checked=scheduledPollNotificationsEnabled();
    await settings();
  }
  else if(page==="operations-page")await operations();
  if(anchor&&dashboardVisit===visit&&!visit.interacted){
    if(focusDashboardAnchor(page,anchor))visit.interacted=true;
    else announce("This section is unavailable in the current view.");
  }
}
for(const b of document.querySelectorAll("[data-panel]"))b.onclick=report(()=>showPage(b.dataset.panel));
for(const b of document.querySelectorAll("[data-shortcut]"))b.onclick=report(()=>showPage(b.dataset.shortcut));
DardaUI.bindSectionPicker(field("section-picker"),{
  controls:field("workspace-controls"),mobileHost:field("mobile-workspace-controls"),
});
field("skip-dashboard").onclick=event=>{
  event.preventDefault();field("dashboard-content").focus();
};
field("brand-home").onclick=event=>{
  if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  return report(()=>showPage("overview-page"))(event);
};
field("overview-capture").onclick=report(()=>showPage("capture-page",{captureInput:true}));
field("dismiss-status").onclick=()=>preserveViewport(()=>{
  if(field("notice").contains(document.activeElement))document.activeElement.blur();
  field("status").textContent="";field("notice").classList.remove("error");
});
DardaUI.mountAppearance({themeSelect:field("theme-select"),layoutSelect:field("layout-select"),storagePrefix:"docsrc",defaultTheme:"hackerman"});
let retentionRevision=0;
const consumerFilters=[["all_admitted","All forwarded documents"],["relevant","Relevant documents"],
  ["time_sensitive","Relevant and time-sensitive"],["archived","Archived documents only"]];
const deliveryHorizons={hours:86400,days:604800,weeks:2419200};
const consumerHelp={
  name:"A name for this independent pull queue, not the external program or Git repository.",
  backfill:"New documents only starts with future offers. Include current archived documents also offers existing eligible archive versions.",
  filter:"Narrow the source-authorized stream. Relevant and time-sensitive filters require matching confident classifier labels. Archive everything bypasses classification; use All forwarded documents or Archived documents only for those sources.",
  age:"Maximum time an unacknowledged offer may wait, measured from when it enters this queue. Blank means no queue-age limit. Expiry does not delete the archive or recall delivered content.",
  grace:"Keep transient payloads for this many hours after all delivery offers settle, unless an unresolved review still needs them. No archive files are affected.",
  recovery:"Keep automatically filtered or uncertain posts privately in Staging for this long; default 14 days. Manually submitted or reviewed items are protected. Blank disables automatic expiry."
};
function help(control,description){
  control.title=description;
  if(control.parentElement?.tagName==="LABEL")control.parentElement.title=description;
}
function horizonHelp(values=deliveryHorizons){
  return "Expire confident time-sensitive items relative to their publication time: hours → "+deliveryAge(values.hours)+
    ", days → "+deliveryAge(values.days)+", weeks → "+deliveryAge(values.weeks)+
    ". Timeless, unclassified and unknown-horizon posts are not affected. Unknown publication time adds no deadline. A separate maximum queue age can still expire any unacknowledged offer.";
}
for(const [id,key] of [["consumer-name","name"],["consumer-backfill","backfill"],["consumer-filter","filter"],
  ["consumer-ttl","age"],["transient-grace","grace"],["recovery-ttl","recovery"]])
  help(field(id),consumerHelp[key]);
help(field("consumer-horizon"),horizonHelp());
function deliveryAge(seconds){
  if(!seconds)return null;
  for(const [unit,size] of [["day",86400],["hour",3600],["minute",60],["second",1]])
    if(seconds%size===0){const n=seconds/size;return n+" "+unit+(n===1?"":"s");}
  return String(seconds)+" seconds";
}
function copyConsumerValue(parent,label,value,{secret=false}={}){
  const input=append(parent,"textarea","");input.value=value;input.readOnly=true;input.rows=secret?2:5;
  input.setAttribute("aria-label",label);input.className="consumer-copy-value";
  button(parent,secret?"Copy token":"Copy command",async()=>{
    if(navigator.clipboard?.writeText){
      try{await navigator.clipboard.writeText(input.value);field("status").textContent=secret?"Token copied.":"Command copied.";return;}catch{}
    }
    input.focus();input.select();field("status").textContent="Press Ctrl+C or Command+C to copy.";
  },"quiet");
}
const consumerAuditLabels={delivered:"Acknowledged",pending:"Delivery pending",expired:"Delivery expired",cancelled:"Delivery cancelled"};
let consumerAuditRequest=0,consumerAuditOffset=0,consumerAuditSnapshot=null;
async function consumerAudit(offset=0,{background=false}={}){
  const request=++consumerAuditRequest,scope=undoScope(),panel=field("consumer-audit-results");
  const current=()=>request===consumerAuditRequest&&scope===undoScope()&&activePage==="consumers-page"&&!sessionSuspended;
  const query=new URLSearchParams({days:field("consumer-audit-days").value,
    outcome:field("consumer-audit-outcome").value,offset:String(offset)});
  const subscription=field("consumer-audit-feed").value;
  if(subscription)query.set("subscription",subscription);
  panel.setAttribute("aria-busy","true");
  try{
    const data=await call("/api/v2/consumers/audit?"+query);
    if(!current())return;
    if(offset&&!data.items.length)return await consumerAudit(Math.max(0,offset-25),{background});
    consumerAuditOffset=offset;
    const snapshot=JSON.stringify([scope,query.toString(),data]);
    if(snapshot===consumerAuditSnapshot)return;
    preserveViewport(()=>{
      const focused=panel.contains(document.activeElement)?document.activeElement.dataset.auditFocus:null;
      panel.replaceChildren();
      if(!data.items.length)emptyState(panel,"No matching delivery records.");
      else tableRows(panel,"Audit results",["Document","Feed","Status","When","Attempts"],data.items.map(row=>{
        const title=row.title||"Document unavailable";
        const documentControl=row.library_available?button(document.createDocumentFragment(),title,
          ()=>openCapturedDocument(row.source_id,row.version_id),"quiet"):title;
        if(row.library_available)documentControl.dataset.auditFocus=row.subscription_id+":"+row.event_id;
        const tone=row.status==="delivered"?"info":row.status==="pending"?"warn":"neutral";
        return [documentControl,row.consumer,badge(document.createDocumentFragment(),consumerAuditLabels[row.status],tone),
          dateStamp(row.at,row.status==="pending"?"Due ":row.status==="cancelled"?"Last scheduled ":""),row.attempts];
      }));
      if(offset||data.next_offset!==null){
        const actions=panelActions(panel);
        if(offset)button(actions,"Previous",()=>consumerAudit(Math.max(0,offset-25)),"quiet").dataset.auditFocus="previous";
        if(data.next_offset!==null)button(actions,"Next",()=>consumerAudit(data.next_offset),"quiet").dataset.auditFocus="next";
      }
      if(focused)panel.querySelector("[data-audit-focus="+JSON.stringify(focused)+"]")?.focus({preventScroll:true});
    });
    consumerAuditSnapshot=snapshot;
  }catch(error){
    if(current()&&!background)preserveViewport(()=>{
      consumerAuditSnapshot=null;
      panel.replaceChildren();quietText(panel,"Could not load consumer audit. "+error.message);
      button(panel,"Retry",()=>consumerAudit(offset),"quiet");
    });
  }finally{if(request===consumerAuditRequest)panel.removeAttribute("aria-busy");}
}
field("consumer-audit-filters").onsubmit=report(()=>consumerAudit());
for(const id of ["consumer-audit-feed","consumer-audit-days","consumer-audit-outcome"])
  field(id).onchange=report(()=>consumerAudit());
async function openConsumerDelivery(section){
  const scope=undoScope();
  field("dismiss-status").click();
  if(section==="consumer-audit"){
    field("consumer-audit-feed").value="";
    field("consumer-audit-outcome").value="all";
    consumerAuditOffset=0;
  }
  await showPage("consumers-page");
  if(activePage!=="consumers-page"||scope!==undoScope()||sessionSuspended)return;
  const target=field(section),heading=target.querySelector("h3");
  heading.tabIndex=-1;heading.focus({preventScroll:true});
  target.scrollIntoView({block:"start"});
}
let waitingRequest=0,consumerWaitingOffset=0;
async function waitingForConsumer(feeds,offset=0){
  const request=++waitingRequest,scope=undoScope(),panel=field("consumer-waiting-results");
  const data=await call("/api/v2/consumers/waiting?offset="+offset);
  if(request!==waitingRequest||scope!==undoScope()||activePage!=="consumers-page")return;
  if(offset>=data.total&&offset>0)return waitingForConsumer(feeds,Math.max(0,offset-50));
  consumerWaitingOffset=offset;
  preserveViewport(()=>{
    const sameScope=panel.dataset.waitingScope===scope;
    const previousFeed=sameScope?panel.querySelector("select")?.value:"";
    const previousItems=new Set(sameScope?[...panel.querySelectorAll("[data-undo-key] input:checked")].map(box=>box.value):[]);
    panel.dataset.waitingScope=scope;
    panel.replaceChildren();
    quietText(panel,data.total?formatNumber(data.total)+" waiting · "+
      formatNumber(data.transient_items)+" of "+formatNumber(data.max_items)+" temporary holds used":"No documents are waiting for a subscription.");
    if(data.blocked_staging){
      quietText(panel,formatNumber(data.blocked_staging)+" kept in staging. Retry Forward after making space or adding a matching subscription.");
      button(panel,"Open Inbox",()=>{setStageView("inbox");return showPage("staging-page");},"quiet");
    }
    if(data.items.length){
      const targets=feeds.filter(item=>item.state!=="revoked");
      const actions=panelActions(panel);
      const feed=append(actions,"select","");
      feed.setAttribute("aria-label","Destination subscription");
      feed.replaceChildren(new Option(targets.length?"Choose a subscription":"Create a subscription first",""),
        ...targets.map(item=>new Option(item.name,item.id)));
      feed.value=targets.some(item=>item.id===previousFeed)?previousFeed:targets.length===1?targets[0].id:"";
      feed.disabled=!targets.length;
      const selected=()=>data.items.filter((row,i)=>boxes[i].checked).map(row=>row.event_id);
      const route=button(actions,"Route selected",async()=>{
        const target=targets.find(item=>item.id===feed.value);
        if(!target)return;
        route.disabled=true;
        try{
          const receipt=await call("/api/v2/consumers/waiting/actions",{events:selected(),subscription:target.id,revision:target.revision});
          await consumers();
          field("status").textContent=receipt.queued+" queued."+(receipt.filtered?" "+receipt.filtered+" still waiting because of the filter.":"")+
            (receipt.expired?" "+receipt.expired+" still waiting because of the expiry policy.":"")+
            (receipt.unavailable?" "+receipt.unavailable+" no longer available.":"");
        }finally{update();}
      },"primary");
      const dismiss=button(actions,"Dismiss selected",()=>{
        const events=selected();
        queueRequest("Dismissing waiting forwards",events.map(id=>"waiting:"+id),
          "/api/v2/consumers/waiting/actions",{events},"consumers-page","Waiting forwards dismissed.");
        update();
      },"danger");
      const update=()=>{
        const ids=selected(),pending=ids.some(id=>undoPending("waiting:"+id));
        route.disabled=!feed.value||!ids.length||pending;
        dismiss.disabled=!ids.length||pending;
        selectAll.checked=ids.length===boxes.length;
        selectAll.indeterminate=ids.length>0&&!selectAll.checked;
      };
      const selectionRow=append(panel,"div","");selectionRow.className="reader-selection";
      const selectionLabel=append(selectionRow,"label","");
      const selectAll=append(selectionLabel,"input","");selectAll.type="checkbox";selectAll.className="reader-checkbox";
      selectionLabel.append("Select shown forwards");
      const boxes=[];
      const selection=DardaUI.createRangeSelection(
        ()=>boxes.filter(box=>!undoPending("waiting:"+box.value)),
        (range,checked)=>{for(const box of range)box.checked=checked;update();},
      );
      selectAll.onchange=()=>{selection.reset();for(const box of boxes)box.checked=selectAll.checked;update();};
      tableRows(panel,"Waiting forwards",["Document","Approved","Reason held"],data.items.map(row=>{
        const title=row.title||row.source_url||row.version_id;
        const label=document.createElement("label");
        label.dataset.undoKey="waiting:"+row.event_id;
        const checkbox=append(label,"input","");
        checkbox.type="checkbox";checkbox.className="reader-checkbox";checkbox.value=row.event_id;checkbox.checked=previousItems.has(row.event_id);
        selection.bind(checkbox);boxes.push(checkbox);
        append(label,"span",title);
        return [label,dateStamp(row.approved_at),row.reason==="no_subscription"?"No subscription":"No matching subscription"];
      }));
      feed.onchange=update;update();syncUndoRows();
      if(offset||offset+data.items.length<data.total){
        const pages=panelActions(panel);
        if(offset)button(pages,"Previous",()=>waitingForConsumer(feeds,Math.max(0,offset-50)),"quiet");
        if(offset+data.items.length<data.total)button(pages,"Next",()=>waitingForConsumer(feeds,offset+50),"quiet");
      }
    }
    const settings=append(panel,"details","");append(settings,"summary","Temporary holding limit");
    const form=append(settings,"form","");
    const limit=choiceSlider(form,"Maximum temporary holds",powersOfTwo(1,100000),data.max_items,formatNumber);
    const save=append(form,"button","Save limit");save.type="submit";
    form.onsubmit=report(async()=>{
      await call("/api/v2/consumers/waiting/settings",{revision:data.revision,max_items:limit.read()});
      await waitingForConsumer(feeds,offset);
      announce("Temporary holding limit saved.");
    });
  });
}
async function consumers() {
  const data=await call("/api/v2/consumers");
  const listener=data.listener_origin||location.origin;
  preserveViewport(()=>{
  const panel=field("consumer-list");
  const open=new Set([...panel.querySelectorAll("details[data-scroll-key][open]")].map(el=>el.dataset.scrollKey));
  panel.replaceChildren();
  for(const item of data.items) {
    const row=append(panel,"section","");row.dataset.subscriptionId=item.id;row.dataset.undoKey="consumer:"+item.id;
    row.classList.add("consumer-card");
    const {identity:heading}=panelHeading(row,item.name);badge(heading,item.state);
    const filterLabel=consumerFilters.find(([value])=>value===item.filter)?.[1]||humanLabel(item.filter);
    connectorFacts(row,[["Receives",filterLabel],["Initial delivery",item.backfill==="from_now"?"New documents only":"Includes current archived documents"],
      ["Expiry",[deliveryAge(item.max_age_seconds),item.horizon_seconds?"Publication age (time-sensitive only)":null].filter(Boolean).join(" · ")||"None"]]);
    const delivery=statSection(row,"Delivery status");
    const counts={pending:0,leased:0,acked:0,expired:0,...item.counts};
    if(Object.values(counts).some(Boolean))countsRow(delivery,counts,{acked:"Acknowledged",leased:"In progress"});
    else quietText(delivery,"No delivery activity yet.");
    const act=async(action)=>{
      await call("/api/v2/consumers/"+item.id+"/actions",{revision:item.revision,action});
      await consumers();
      field("status").textContent=action==="resume"?"Subscription active.":action==="pause"?"Subscription paused.":"Subscription revoked.";
    };
    const actions=panelActions(row);
    button(actions,"Delivery audit",()=>{
      field("consumer-audit-feed").value=item.id;
      field("consumer-audit").scrollIntoView({block:"start"});
      return consumerAudit();
    },"quiet");
    if(item.state!=="revoked") {
      button(actions,item.state==="active"?"Pause":"Activate",()=>act(item.state==="active"?"pause":"resume"),item.state==="active"?"":"primary");
      button(actions,"Revoke",()=>queueRequest("Revoking "+item.name,[row.dataset.undoKey],"/api/v2/consumers/"+item.id+"/actions",{revision:item.revision,action:"revoke"},"consumers-page","Subscription revoked."),"danger");
      const settings=collapsible(row,"Delivery settings");settings.classList.add("consumer-disclosure");
      settings.dataset.scrollKey="consumer-settings:"+item.id;settings.open=open.has(settings.dataset.scrollKey);
      const form=append(settings,"form","");form.className="form-grid consumer-form";
      const receive=append(form,"label","Receive ");
      const filter=append(receive,"select","");filter.setAttribute("aria-label","Receive");
      for(const [value,label] of consumerFilters){const option=append(filter,"option",label);option.value=value;}
      filter.value=item.filter;
      help(filter,consumerHelp.filter);
      const ageLabel=append(form,"label","Maximum queue age (days, optional) ");
      const age=append(ageLabel,"input","");age.type="number";age.min=String(1/86400);age.max="365";age.step="any";
      age.value=item.max_age_seconds===null?"":item.max_age_seconds/86400;
      const horizonLabel=append(form,"label","");horizonLabel.className="consumer-check";
      const horizon=append(horizonLabel,"input","");horizon.type="checkbox";horizon.checked=!!item.horizon_seconds;
      horizonLabel.append(" Expire stale time-sensitive posts");
      help(age,consumerHelp.age);help(horizon,horizonHelp(item.horizon_seconds||deliveryHorizons));
      const save=append(form,"div","");save.className="toolbar";
      const submit=append(save,"button","Save future delivery settings");submit.type="submit";
      form.onsubmit=report(async()=>{
        await call("/api/v2/consumers/"+item.id+"/settings",{revision:item.revision,filter:filter.value,
          max_age_seconds:age.value?Math.round(Number(age.value)*86400):null,
          horizon_seconds:horizon.checked?(item.horizon_seconds||deliveryHorizons):null});
        await consumers();announce("Future delivery settings saved.");
      });
      const connect=collapsible(row,"Connect an external consumer");connect.classList.add("consumer-disclosure");
      connect.dataset.scrollKey="consumer-connect:"+item.id;connect.open=open.has(connect.dataset.scrollKey);
      detailList(connect,[["Subscription ID",item.id],["Collection ID",item.collection],["Installation ID",browserSession?.installation],["Docsrc endpoint",listener]]);
      const hasToken=append(connect,"p",item.credential_configured?"Consumer token configured.":browserSession?.authentication==="required"?"Consumer token required.":"Trusted access: token optional.");
      const tokenBox=append(connect,"div","");
      const issue=button(connect,item.credential_configured?"Replace consumer token":"Create consumer token",async()=>{
        if(item.credential_configured&&!await confirmDashboardAction("Replace consumer token?",
          "The old token will stop working.","Replace token"))return;
        issue.disabled=true;
        try{
          const result=await call("/api/v2/consumers/"+item.id+"/token",{});
          item.credential_configured=true;issue.textContent="Replace consumer token";
          hasToken.textContent="Consumer token configured.";
          tokenBox.replaceChildren();
          quietText(tokenBox,"Copy this token now; it will not be shown again. Store it privately in the receiver. For the Git adapter, set DOCSRC_CONSUMER_TOKEN.");
          copyConsumerValue(tokenBox,"Consumer token",result.token,{secret:true});
          button(tokenBox,"Done",()=>tokenBox.replaceChildren(),"quiet");
        }finally{issue.disabled=false;}
      });
      append(connect,"h4","Git adapter");
      if(listener!==location.origin)quietText(connect,"Run the Git adapter where it can reach the Docsrc listener shown above.");
      quietText(connect,"Create and clone a separate private repository outside the archive. Run this command from your Docsrc checkout after replacing the clone path and remote URL. The consumer stays running, checks for new deliveries every five seconds, and reports successful commits. Stop with Ctrl-C.");
      const command=["python clients/git-delivery/consume.py",
        "--docsrc "+listener,"--installation "+browserSession?.installation,
        "--collection "+item.collection,"--subscription "+item.id,
        '--repo "/path/to/private-feed-clone"','--remote "PRIVATE_GIT_URL"',"--branch main","--confirm-private-destination"].join(" ");
      copyConsumerValue(connect,"Git adapter command",command);
    }
    const remove=button(actions,"Delete feed",()=>queueRequest("Deleting feed "+item.name,[row.dataset.undoKey],
      "/api/v2/consumers/"+item.id+"/actions",{revision:item.revision,action:"delete"},"consumers-page","Subscription deleted."),"danger");
    remove.title="Permanently remove the feed, its credentials and its delivery history. Already delivered copies remain with the consumer.";
    row.append(actions);
  }
  if(!data.items.length)emptyState(panel,"No subscriptions yet. Add one to deliver approved documents to a consumer.");syncUndoRows();
  const feed=field("consumer-audit-feed"),selected=feed.value;
  feed.replaceChildren(new Option("All feeds",""),...data.items.map(item=>new Option(item.name,item.id)));
  if(data.items.some(item=>item.id===selected))feed.value=selected;
  else if(selected)consumerAuditOffset=0;
  });
  await Promise.all([consumerAudit(consumerAuditOffset),waitingForConsumer(data.items,consumerWaitingOffset)]);
  const retention=await call("/api/v2/consumers/retention");
  retentionRevision=retention.revision;
  field("transient-grace").value=retention.grace_seconds/3600;
  field("recovery-ttl").value=retention.recovery_seconds===null?"":retention.recovery_seconds/86400;
}
field("consumer-create").onsubmit=report(async()=>{
  const result=await call("/api/v2/consumers",{name:field("consumer-name").value,backfill:field("consumer-backfill").value,
    filter:field("consumer-filter").value,
    max_age_seconds:field("consumer-ttl").value?Math.round(Number(field("consumer-ttl").value)*86400):null,
    horizon_seconds:field("consumer-horizon").checked?deliveryHorizons:null});
  field("consumer-name").value="";
  await consumers();
  field("status").textContent=result.state==="active"?"Subscription active.":"Existing subscription is paused. Resume it to start delivery.";
});
field("delivery-retention").onsubmit=report(async()=>{
  const result=await call("/api/v2/consumers/retention",{revision:retentionRevision,
    grace_seconds:Number(field("transient-grace").value)*3600,
    recovery_seconds:field("recovery-ttl").value?Number(field("recovery-ttl").value)*86400:null});
  retentionRevision=result.revision;
  announce("Retention settings saved.");
});
let connectorKinds=[];
let connectorLoad=0,connectorStatusLoad=0,connectorSignature="",connectorItems=[];
let connectorCatalogue=null,connectorViewScope=null;
let connectorTabScope=null,activeConnectorTab="overview";
let connectorEditPanel=null,classifierEditPanel=null,connectorScheduler=null,connectorClassifier=null,classifierSignature="";
let connectorArchiveQuotas=[];
let twexReady=false;
function setTwexReady(ready){
  twexReady=!!ready;
  for(const option of document.querySelectorAll("option[value='twexapi'],option[value='adaptive'],option[data-twex-search]"))option.disabled=!twexReady;
  for(const recover of document.querySelectorAll("[data-recover-paused]"))recover.disabled=!twexReady;
}
let readCollectionDraft=null;
const authorDrafts=new Map();
let authorSaveBusy=null;
// X handles are case-insensitive; native YouTube channel IDs are not.
const authorDraftKey=(item,url)=>item.generation+":"+(item.definition.kind!=="twitter"?(url||""):(url||"").toLowerCase());
const isFeedKind=kind=>kind==="rss"||kind==="substack";
const isWatchKind=kind=>["twitter","youtube","reddit","rss","substack"].includes(kind);
const watchMemberField=kind=>kind==="youtube"?"channels":isFeedKind(kind)?"feeds":"accounts";
const watchMemberNoun=kind=>kind==="youtube"?"channel":kind==="substack"?"publication":isFeedKind(kind)?"feed":kind==="reddit"?"account":"author";
function sameWatchMember(kind,a,b){
  return !!a&&!!b&&(kind==="youtube"?a.channel_id===b.channel_id:isFeedKind(kind)?a.endpoint===b.endpoint:a.author_url.toLowerCase()===b.author_url.toLowerCase());
}
const connectorBusy=new Set(),connectorPollAuthor=new Map(),connectorActivitySelection=new Map();
const connectorControlsBusy=new Set(),archiveControlsBusy=new Map();
const connectorCountLabels={replayed:"Already processed",staged:"Sent to staging",duplicate:"Library duplicates",
  saved:"Saved",transient:"Admitted for delivery",discarded:"Discarded",suppressed:"Suppressed"};
function connectorError(code){
  if(!code)return "";
  if(/^http_\d{3}$/.test(code)){
    const status=code.slice(5);
    return "Provider HTTP "+status+(status==="404"?" — account or upstream timeline unavailable.":".");
  }
  return ({temporary:"Poll failed; provider or processing error.",network_dns:"DNS resolution failed.",
    network_tls:"TLS negotiation or certificate verification failed.",network_timeout:"Provider request timed out.",
    network_connection:"Provider connection failed.",network_io:"Provider transport failed.",
    rate_limited:"Provider rate limited the request (HTTP 429).",credential_required:"Provider denied access (HTTP 401 or 403).",
    invalid_or_incomplete_provider_result:"Provider returned an invalid or incomplete page.",
    timeline_pagination_stalled:"Timeline pagination stalled; collection window incomplete.",
    legacy_lookup_limit:"The previous post lookup limit has been removed.",
    legacy_archive_limit:"The previous archive page limit has been removed.",
    budget_exceeded:"Safety budget reached; the current cursor has not advanced.",
    scheduler_configuration:"Could not apply the queued settings. Review and save the connector configuration.",
    scheduler_storage:"Could not prepare the poll. Check installation storage and permissions.",
    scheduler_validation:"The connector failed validation. Check its configuration and recovery status.",
    scheduler_preparation:"Could not start the poll. Check installation recovery status.",
    admission_blocked:"A discovered item could not be admitted; the current batch is retained.",
    archive_storage_io:"Local archive storage I/O failed. Check disk space and access to the Docsrc state and library folders, then resume.",
    youtube_output_limit:"YouTube retrieval exceeded a local output limit.",
    youtube_retrieval_failed:"Transcript retrieval failed; the current batch is retained.",
    youtube_auth_required:"YouTube authentication required; the current batch is retained.",
    substack_cookie_lookup_failed:"The local Substack subscriber session could not be read.",
    substack_session_rejected:"Substack rejected the subscriber session.",
    substack_archive_checkpoint_incompatible:"This archive uses an older Substack checkpoint.",
    substack_access_unverified:"Substack subscriber access or article coverage could not be verified.",
    conflict:"Connector state or provider revision conflicts.",
    reconciliation_required:"Reconciliation required before retry.",
    operator_discarded_pending:"Pending inputs explicitly discarded."})[code]||humanLabel(code);
}
let connectorStatusStale=false;
let connectorViewportMovedAt=-Infinity;
// Restoring an anchor after replacing cards calls scrollTo, which can
// interrupt a swipe or momentum scrolling. Let background redraws wait until
// the viewport is quiet. The touch events also cover the start of a swipe.
for(const type of ["scroll","touchstart","touchmove"]){
  window.addEventListener(type,()=>{
    if(activePage==="connectors-page")connectorViewportMovedAt=performance.now();
  },{passive:true});
}
field("connector-list").addEventListener("scroll",event=>{
  if(event.target.matches?.("dialog.source-inspector[open]"))connectorViewportMovedAt=performance.now();
},{capture:true,passive:true});
function connectorViewportMoving(){
  // A refresh between pointerdown and click can remove the summary before
  // the browser toggles it. A discarded background tick retries normally.
  return activePage==="connectors-page"&&(performance.now()-connectorViewportMovedAt<250||
    !!field("connector-list").querySelector("dialog.inspection-sheet[open] :is(summary,button,select):active"));
}
function renderConnectorScheduler(status,stale=false){
  return preserveViewport(()=>{
    connectorStatusStale=stale;
    renderConnectorSchedulerContent(status,stale);
    if(stale)syncLivePolls(connectorItems);
  });
}
function renderConnectorSchedulerContent(status,stale=false){
  const panel=field("connector-scheduler-status");
  const focus=panel.contains(document.activeElement)?document.activeElement.dataset.overviewFocus:null;
  const scroll=panel.querySelector(".scheduler-quota-table")?.scrollLeft||0;
  if(!stale)connectorScheduler=status||null;
  const current=connectorScheduler;
  const removalPending=connectorItems.length>0&&!visibleConnectors().length;
  panel.hidden=false;panel.replaceChildren();
  const [state,tone]=removalPending?["Removal pending","neutral"]:stale?["Status unavailable","warn"]:
    current?.paused?["Paused","neutral"]:!current?.last_check?["Starting","neutral"]:
    current.checking?[current.delayed?"Long-running check":"Checking","warn"]:
    current.error_code?["Check failed","danger"]:current.delayed?["Check delayed","warn"]:["Active","good"];
  const {identity:heading}=panelHeading(panel,"Scheduler");
  badge(heading,state,tone);
  if(removalPending)quietText(panel,"Polling stops when connector deletion takes effect.");
  else if(current?.paused)quietText(panel,"No source connectors configured in this collection.");
  else connectorFacts(panel,[["Last check",current?.last_check?dateStamp(current.last_check):"Not yet"],
    ["Last completed",current?.last_completed_check?dateStamp(current.last_completed_check):"Not yet"]]);
  if(stale)quietText(panel,"Could not refresh status. Showing last confirmed information.");
  else if(current?.delayed)quietText(panel,"Check delayed by at least 60 seconds; the shared writer may be busy.");
  if(current?.error_code)quietText(panel,"Scheduler check failed. Inspect recovery status.");
  const quotas=connectorArchiveQuotas.filter(q=>visibleConnectors().some(i=>i.definition.kind===q.provider||(q.provider==="twexapi"&&i.definition.kind==="twitter"&&(twexReady||i.twexapi))));
  if(!quotas.length)return;
  quietText(panel,"Live and archive requests share each backend’s hourly limit across all collections. The archive share sets how often history gets a turn during live catch-up.");
  const now=Date.now();
  const rows=quotas.map(q=>{
    const twitter=q.provider==="twitter"||q.provider==="twexapi";
    const kind=twitter?"twitter":q.provider;
    const label=twitter?(q.provider==="twexapi"?"TwexAPI":"FxTwitter"):connectorProviderName(kind),provider=document.createElement("div");
    const action=connectorProviderButton(provider,kind,()=>openConnectorProvider(kind));
    if(twitter){
      action.querySelector("span.icon-label-button-label").textContent=label;
      action.title=label;action.setAttribute("aria-label",label);
    }
    action.dataset.overviewFocus="quota-provider-"+q.provider;
    const capacity=formatNumber(q.effective_requests_per_hour??q.requests_per_hour);
    const allocation=document.createElement("div");
    append(allocation,"strong",formatNumber(q.archive_limit)+" requests per hour ("+q.share_percent+"%)");
    const edit=button(allocation,"Edit archive quota",()=>editArchiveQuota(q,label),"quiet");
    edit.classList.add("scheduler-quota-edit");
    edit.dataset.overviewFocus="quota-edit-"+q.provider;
    if(twitter&&q.archive_limit)quietText(allocation,"Can use unused live request slots.");
    if(q.pause_until&&Date.parse(q.pause_until)>now)quietText(provider,slotStamp(q.pause_until,"Cooldown · "));
    else if(!q.share_percent)quietText(provider,"Historical requests paused by quota.");
    else if(!q.archive_limit)quietText(provider,"Archive allocation below one request per hour. Increase the share or hourly capacity within provider pacing limits.");
    else quietText(provider,q.available_at&&Date.parse(q.available_at)>now?slotStamp(q.available_at,"Archive · "):"Archive · Now");
    return [sortCell(provider,label),tableCount(q.live_attempts),tableCount(q.archive_attempts),
      sortCell(allocation,q.archive_limit),sortCell(capacity+" combined requests per hour",q.effective_requests_per_hour??q.requests_per_hour)];
  });
  const table=tableRows(panel,"Scheduler request counts",["Connector","Live requests this hour","Archive requests this hour","Archive allocation","Hourly limit"],rows);
  table.classList.add("overview-connector-table","scheduler-quota-table");
  table.dataset.overviewFocus="scheduler-quota-table";
  table.scrollLeft=scroll;
  if(focus){
    const target=[...panel.querySelectorAll("[data-overview-focus]")].find(control=>control.dataset.overviewFocus===focus);
    target?.focus({preventScroll:true});
  }
}
function rateText(hourly){
  return formatNumber(hourly)+"/h"+(hourly>=360?" · "+Number((hourly/3600).toFixed(3))+"/s":"");
}
function editArchiveQuota(q,label,pollOnly=false){
  const scope=undoScope();
  const dialog=append(document.body,"dialog","");dialog.className="dashboard-dialog-wide";
  const title=label+(pollOnly?" request limit":" archive quota");
  dialog.setAttribute("aria-label",title);
  append(dialog,"h3",title);
  const twitter=q.provider==="twitter"||q.provider==="twexapi";
  quietText(dialog,(pollOnly?"The hourly limit applies across all collections.":"Live and archive requests share this hourly limit across all collections. The archive share sets the hourly allocation. FxTwitter gives live polling at least nine of every ten contested turns.")+
    (twitter?" X history can also use unused live request slots.":""));
  const form=append(dialog,"form","");form.className="form-grid";
  const auto=q.rate.automatic,manual=q.rate.overrides;
  // Only limits are saved. Group plans with identical limits so reopening
  // the editor never appears to select a different plan.
  const presets=[];
  const presetValues=plan=>[plan.requests_per_hour,plan.concurrency,...Object.keys(auto.endpoints||{}).map(name=>plan.endpoints[name])];
  for(const [key,plan] of Object.entries(auto.presets||{})){
    const values=presetValues(plan);
    const match=presets.find(p=>p.values.every((v,i)=>v===values[i]));
    if(match)match.label+=" / "+humanLabel(key);
    else presets.push({key,label:humanLabel(key),values});
  }
  const preset=presets.length?connectorControl(form,"Plan preset","",{choices:[
    ["","Custom limits"],["auto","Automatic"],...presets.map(({key,label,values})=>
      [key,label+" · "+values[0]/3600+" QPS"])]}):null;
  if(preset)quietText(form,"Select the plan shown in your provider dashboard. A preset sets the hourly limit, search limit and concurrency. QPS counts request starts per second.");
  const rates=[null,1,5,10,20,30,60,120,240,360,480,720,960,1800,3600,7200,10800,14400,18000,28800,36000,54000,72000];
  function limitSlider(label,choices,current,display){
    const values=[null,...new Set([...choices,current].filter(v=>v!=null).sort((a,b)=>a-b))];
    const slider=choiceSlider(form,label,values,current??null,display);
    return {...slider,set(value){
      const index=values.indexOf(value);
      if(index<0)throw new Error("Unsupported value for "+label);
      slider.input.value=String(index);
      slider.input.dispatchEvent(new Event("input"));
    }};
  }
  const rateSlider=(label,current,defaultValue)=>limitSlider(label,rates,current,
    v=>v==null?"Auto · "+rateText(defaultValue):rateText(v));
  const capacity=rateSlider("Hourly request limit",manual.requests_per_hour,auto.requests_per_hour);
  const parallel=limitSlider("Concurrent requests",q.provider==="twitter"?[1,2,3,4,5,6,7,8]:[1,2,3,4],manual.concurrency,
    v=>v==null?"Auto · "+auto.concurrency:String(v));
  const endpoints=Object.entries(auto.endpoints||{}).map(([name,value])=>
    [name,rateSlider(humanLabel(name)+" request limit",manual.endpoints?.[name],value)]);
  const share=pollOnly?{read:()=>0}:choiceSlider(form,"Archive allocation",[0,1,2,5,10,15,20,25,30,33,40,50,75,100],q.share_percent,v=>v+"%");
  const summary=quietText(form,"");
  const controls=[capacity,parallel,...endpoints.map(([,slider])=>slider)];
  const update=()=>{
    if(preset)preset.value=controls.every(s=>s.read()==null)?"auto":
      presets.find(p=>p.values.every((v,i)=>v===controls[i].read()))?.key||"";
    const hourly=capacity.read()??auto.requests_per_hour;
    const effective=q.rate.dynamic?hourly:Math.min(hourly,q.provider_pacing_limit??hourly);
    const notes=[];
    if(!pollOnly)notes.push(formatNumber(Math.floor(effective*share.read()/100))+" allocated archive requests per hour");
    if(share.read()>=50)notes.push("Live and archive requests alternate when both are ready");
    else if(share.read()>0)notes.push("About 1 in "+Number((100/share.read()).toFixed(1))+" request starts goes to archival when both are ready");
    if(effective<hourly)notes.push("Provider pacing limits capacity to "+formatNumber(effective)+"/h");
    if((q.rate.dynamic&&hourly>auto.requests_per_hour)||endpoints.some(([name,s])=>s.read()>auto.endpoints[name]))
      notes.push("Above the automatic rate. Check your plan to avoid throttling.");
    summary.textContent=notes.join(" · ");
  };
  for(const control of [...controls,share])control.input?.addEventListener("input",update);
  update();
  quietText(form,(twitter?"Concurrency applies across sources and independent X archive lookups. Pages stay in order. ":
    "Concurrency applies across sources. ")+"Cooldowns still apply."+
    (endpoints.length?" Endpoint limits also count toward the hourly limit.":""));
  const applyLimits=plan=>{
    const targets=plan?presetValues(plan):controls.map(()=>null);
    controls.forEach((slider,index)=>slider.set(targets[index]));
  };
  if(preset){
    preset.options[0].disabled=true;
    preset.onchange=()=>applyLimits(auto.presets[preset.value]);
  }
  const reset=button(form,"Use automatic limits",()=>applyLimits(null),"quiet");
  reset.type="button";
  const error=quietText(form,"");error.className="warning-text";
  const footer=panelActions(form);
  const save=append(footer,"button","Save");save.type="submit";save.className="primary";
  button(footer,"Cancel",()=>dialog.close());
  form.onsubmit=async e=>{
    e.preventDefault();
    if(scope!==undoScope()){dialog.close();return;}
    save.disabled=true;error.textContent="";
    try{
      await call("/api/v2/connectors/archive-quota",{provider:q.provider,requests_per_hour:capacity.read(),share_percent:share.read(),
        concurrency:parallel.read(),endpoints:Object.fromEntries(endpoints.map(([name,s])=>[name,s.read()]))});
      dialog.close();await refreshConnectors();
    }catch(e){error.textContent=actionFailure("Save archive quota",e,{subject:{title:connectorProviderName(q.provider)},area:"Connectors"});save.disabled=false;}
  };
  dialog.addEventListener("close",()=>dialog.remove(),{once:true});showDashboardDialog(dialog);
}
function connectorControl(parent,label,value,opts={}) {
  const wrap=append(parent,"label",label+" "),el=append(wrap,opts.choices?"select":opts.area?"textarea":"input","");
  el.setAttribute("aria-label",label);
  if(opts.choices)for(const [v,l] of opts.choices)el.append(new Option(l,v));
  else if(opts.type)el.type=opts.type;
  if(opts.min!==undefined)el.min=String(opts.min);if(opts.max!==undefined)el.max=String(opts.max);
  if(opts.maxLength!==undefined)el.maxLength=opts.maxLength;
  if(opts.area){el.rows=3;DardaUI.fitTextarea(el);}
  el.required=!!opts.required;
  if(opts.type==="checkbox")el.checked=!!value;else el.value=String(value??"");
  return el;
}
async function archiveAction(item,source,action,range=null,options=null){
  const scope=undoScope(),job=source.archive,key=item.generation+":"+source.author_url;
  if(archiveControlsBusy.has(key))return;
  if(action==="archive_resume"&&job?.options?.method==="search"&&!job.options.begin&&!job.options.joined_at&&
      !job.account_joined&&(!job.search||job.needs_join_date)){
    const joined=sourceJoinedAt(item,source);
    if(joined)options={joined_at:joined};
  }
  archiveControlsBusy.set(key,action);renderConnectors(connectorItems);
  try{
    const updated=await call("/api/v2/connectors/"+item.id+"/actions",{action,revision:item.revision,generation:item.generation,
      author_url:source.author_url,...(options?{archive_options:options}:{}),...(range?{archive_range:range}:{}),...(job?{archive_job_id:job.job_id,archive_revision:job.revision}:{})});
    if(scope!==undoScope()||sessionSuspended)return;
    // Display the action receipt immediately. Invalidate older status requests
    // so they cannot resurrect the preceding pause or its notification.
    ++connectorStatusLoad;
    connectorItems=connectorItems.map(current=>current.generation===updated.generation&&
      !(current.status_at>updated.status_at)?newestConnectorSnapshot(current,updated):current);
    syncConnectorProgressNotices(connectorItems);
    const member=updated.authors.find(a=>a.author_url===source.author_url);
    if(member?.archive)announce(archiveSummary(updated,member,true));
  }catch(error){
    if(scope===undoScope())await refreshConnectors().catch(()=>{});
    throw error;
  }finally{archiveControlsBusy.delete(key);if(scope===undoScope())renderConnectors(connectorItems);}
}
function archiveRangeFields(dialog,source,desired,start,selection=null){
  const box=append(dialog,"div","");box.className="form-grid";
  const now=new Date();
  const isoDay=d=>new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,10);
  const presets=[["1","Last 24 hours"],["7","Last 7 days"],["30","Last 30 days"]];
  if(source.timeline_checked?.twexapi)presets.push(["twex","Since last successful TwexAPI poll"]);
  const gaps=new Map();
  if(source.verify_since){
    gaps.set("gap",[source.verify_since,source.verify_until]);
    for(const pair of source.verify_remaining||[])gaps.set("gap-"+gaps.size,pair);
    presets.unshift(...Array.from(gaps,([id,[begin,end]])=>[id,"Unverified interval"+
      (gaps.size>1?" · "+connectorDateRange(begin,end):"")]));
  }
  if(selection){
    gaps.set("selected",[selection.begin,selection.end]);
    presets.unshift(["selected",selection.label]);
  }
  presets.push(["custom","Custom dates"]);
  const preset=connectorControl(box,"Period",selection?"selected":source.verify_since?"gap":"7",{choices:presets});
  const dates=append(box,"div","");dates.className="toolbar";
  const from=connectorControl(dates,"From",isoDay(new Date(selection?.begin??now-7*86400000)),{type:"date",min:"2006-01-01",max:isoDay(now)});
  const to=connectorControl(dates,"Through",isoDay(selection?new Date(Date.parse(selection.end)-1):now),{type:"date",min:"2006-01-01",max:isoDay(now)});
  const range=append(box,"p","");
  const options=append(box,"div","");options.className="toolbar";
  const replies=connectorControl(options,"Include replies",desired?.include_replies!==false,{type:"checkbox"});
  const reposts=connectorControl(options,"Include reposts",!!desired?.include_reposts,{type:"checkbox"});
  const normal=connectorControl(box,"Apply normal source processing",!!(selection&&source.archive?.options?.normal_processing),{type:"checkbox"});
  const processing=append(box,"p","");
  const estimate=append(box,"p","");estimate.className="muted";
  const warning=append(box,"p","");warning.setAttribute("role","status");
  const confirm=connectorControl(box,"Recheck overlapping dates",false,{type:"checkbox"});
  if(selection?.blocked)quietText(box,selection.blocked).classList.add("warning-text");
  let params;
  function update(event){
    start.disabled=false;params=null;
    dates.hidden=preset.value!=="custom";
    const gap=gaps.get(preset.value);
    let begin,end=now;
    if(preset.value==="custom"){
      begin=new Date(from.value+"T00:00:00");
      end=new Date(to.value+"T00:00:00");end.setDate(end.getDate()+1);
    }else if(gap){
      begin=new Date(gap[0]);end=new Date(gap[1]);
    }else if(preset.value==="twex")begin=new Date(source.timeline_checked.twexapi);
    else begin=new Date(now-Number(preset.value)*86400000);
    if(end>now&&!gap)end=now;
    processing.textContent=normal.checked?
      "Uses the source’s admission rules. This can run classification, add to Staging and forward recovered posts.":
      "Archive only. Save missing posts locally without classification or delivery.";
    if(event?.target!==confirm)confirm.checked=false;
    confirm.parentElement.hidden=true;warning.textContent="";estimate.textContent="";
    if(!(begin<end)||from.validity.badInput||to.validity.badInput){
      range.textContent="Choose a valid date range ending today or earlier.";start.disabled=true;return;
    }
    range.textContent=gap?exactDateFormat.format(begin)+" – "+exactDateFormat.format(end)+" · "+
      exactDateFormat.resolvedOptions().timeZone+" · End exclusive":connectorDateRange(begin,end)+" · Local time";
    range.title=gap?gap.join(" – "):"";
    const n=source.rate_per_day>0?Math.ceil(source.rate_per_day*(end-begin)/86400000):null;
    estimate.textContent=(n?"About "+formatNumber(n*15)+" search credits at the observed posting rate. ":"")+
      "TwexAPI charges 15 credits per search result, including known posts. Threads and lookups cost extra.";
    const overlap=source.archive?.recovery_history?.find(h=>h.status==="completed"&&Date.parse(h.begin)<end&&Date.parse(h.end)>begin);
    if(overlap||preset.value==="selected"&&selection.recheck){
      warning.textContent=(overlap?"Overlaps a completed recovery · "+connectorDateRange(overlap.begin,overlap.end):"This interval has prior coverage")+
        ". Searching again costs credits.";
      confirm.parentElement.hidden=false;start.disabled=!confirm.checked;
    }
    if(selection?.blocked)start.disabled=true;
    // Keep the scheduler's microsecond boundaries for an exact gap repair.
    params={begin:gap?.[0]??begin.toISOString(),
      end:gap?.[1]??end.toISOString(),include_replies:replies.checked,
      include_reposts:reposts.checked,normal_processing:normal.checked};
  }
  box.onchange=update;update();
  return ()=>start.disabled?null:params;
}
const timelineChoices=[["fxtwitter","FxTwitter"],["adaptive","FxTwitter with TwexAPI fallback"],["twexapi","TwexAPI with FxTwitter fallback"]];
const lookupChoices=[["false","Follow timeline backend"],["true","FxTwitter first"]];
function historyFields(parent,{job,route,optional=false,joined}={}){
  const options=job?.options||{};
  const area=append(parent,"div","");area.className="provider-wide history-fields";
  const enable=optional?connectorControl(area,"Start historical archival",false,{type:"checkbox"}):null;
  const box=append(area,"div","");box.className="form-grid";
  const searching=options.method==="search";
  const exhausted=job?.status==="completed"&&!job.target_reached;
  const method=route?connectorControl(box,"Archive method",exhausted?"search":job?(options.method||"timeline"):twexReady?"search":"timeline",
    {choices:[["search","Dated search · TwexAPI"],["timeline","Timeline pagination"]]}):null;
  if(method){
    method.options[0].dataset.twexSearch="";
    method.options[0].disabled=!twexReady;
  }
  const day=value=>{
    const date=new Date(value);
    return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,10);
  };
  const target=connectorControl(box,"Archive scope",options.begin?"date":"all",
    {choices:[["all","Entire available history"],["date","Back to a date"]]});
  const latest=options.begin||Math.min(Date.now(),...[job?.oldest_at,job?.resumed_from,job?.searched_to,
    job?.search?.window_begin,job?.search_buffer?.window_begin,job?.started_at].map(Date.parse).filter(Number.isFinite));
  const date=connectorControl(box,"Archive back to",options.begin?day(options.begin):"",{
    type:"date",min:route?"2006-01-01":undefined,max:day(latest)});
  const normal=connectorControl(box,"Apply normal source processing",!!options.normal_processing,{type:"checkbox"});
  const help=quietText(box,"");
  let backend,threads,methodHint;
  if(route){
    backend=connectorControl(box,"Archive timeline backend",options.backend??"",{choices:[["",""],...timelineChoices]});
    threads=connectorControl(box,"Archive post/thread lookup backend",options.hybrid_threads??"",{choices:[["",""],...lookupChoices]});
    methodHint=quietText(box,"");
    for(const option of Array.from(backend.options).slice(2))option.disabled=!twexReady;
  }
  const refresh=()=>{
    box.hidden=!!enable&&!enable.checked;
    target.disabled=box.hidden||!!job&&!route&&!options.begin||job?.status==="running"&&(searching||!options.begin);
    date.parentElement.hidden=target.value!=="date";
    date.disabled=target.disabled||date.parentElement.hidden;
    date.required=!date.disabled;
    normal.disabled=box.hidden||!!job;
    help.textContent=normal.checked?
      "Uses source rules, including classification, staging and delivery where enabled. Historical items may be forwarded.":
      "Archive only. Save locally without classification or delivery.";
    if(route){
      const current=route();
      const search=method.value==="search";
      method.disabled=box.hidden||searching||exhausted||job?.status==="running";
      backend.parentElement.hidden=search;
      backend.disabled=box.hidden||search;
      const reached=job?.searched_to||job?.oldest_at||job?.resumed_from;
      methodHint.textContent=search?
        (job&&!searching?"After resume, queued posts finish first. "+(reached?"Search continues from "+absoluteDate(reached)+". ":""):"")+
        "TwexAPI searches one day at a time. 15 credits per result, including duplicates. Empty requests cost up to 15 credits each and retry once. Lookups can cost extra. Search may miss posts."+
        (target.value==="all"&&!joined&&(!job?.search||job.needs_join_date)?" If the account creation date is unavailable, choose Back to a date.":""):
        (!twexReady?"Add a TwexAPI key in Settings → Credentials to enable dated search.":
          job?.status==="running"?"Pause this archive to switch to dated search.":"Timeline pages include reposts before filtering. TwexAPI charges 5 credits per result.");
      const from=target.value==="all"?joined||job?.account_joined:date.value&&date.value+"T00:00:00";
      if(target.disabled&&!box.hidden)methodHint.textContent+=" Pause the archive to change its scope.";
      if(!options.begin&&target.value==="date"&&job)methodHint.textContent+=" Choose "+day(latest)+" or earlier to keep the saved position.";
      const windows=Math.ceil(((reached?Date.parse(reached):Date.now())-Date.parse(from))/86400000);
      if(search&&windows>0)methodHint.textContent+=" About "+formatNumber(windows)+" daily windows remain.";
      if(job?.shared_backfill&&!normal.checked)help.textContent="Normal processing applies within "+connectorDateRange(job.shared_backfill.begin,job.shared_backfill.end)+". Older posts are archived only.";
      backend.options[0].textContent="Inherit · "+(current.backend==="fxtwitter"?"FxTwitter":"TwexAPI with FxTwitter fallback");
      threads.options[0].textContent="Inherit · "+(current.hybrid?"FxTwitter first":"Follow timeline backend");
    }
  };
  if(enable)enable.onchange=refresh;
  if(method)method.onchange=refresh;
  date.onchange=refresh;
  normal.onchange=target.onchange=refresh;
  refresh();
  if(job&&options.begin)quietText(box,"Choose an earlier date or all history. Saved items and the processing policy stay unchanged.");
  const read=()=>{
    if(box.hidden)return {};
    if(!date.disabled&&!date.reportValidity())throw Error("Choose a valid archive date.");
    const begin=target.value==="all"?null:options.begin&&date.value===day(options.begin)?options.begin:new Date(date.value+"T00:00:00").toISOString();
    if(job?.target_reached&&begin===options.begin)throw Error("Choose an earlier date or all history to extend this archive.");
    return {begin,normal_processing:normal.checked,...(route?{method:method.value,backend:method.value==="timeline"?backend.value||null:null,
      ...(method.value==="search"&&!begin&&joined?{joined_at:joined}:{}),
      hybrid_threads:threads.value===""?null:threads.value==="true"}:{})};
  };
  return {refresh,read,method,initial:()=>enable?.checked?{initial_archive:read()}:{}};
}
function continueSearchFields(dialog,source,desired,start){
  const job=source.archive,until=new Date(job.search_before);
  const day=d=>new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,10);
  const floor=job.options?.begin,minimum=floor?day(new Date(floor)):"2006-01-01";
  const date=connectorControl(dialog,"Search back to",day(new Date(Math.max(
    Date.parse(floor||"2006-01-01"),until-7*86400000))),{type:"date",min:minimum,max:day(until),required:true});
  const range=append(dialog,"p","");
  const policy=job.options?.normal_processing?"Normal source processing applies.":
    job.shared_backfill?"Normal source processing applies within "+connectorDateRange(job.shared_backfill.begin,job.shared_backfill.end)+". Older posts are archived only.":
    "Archive only.";
  quietText(dialog,policy+(job.options?.normal_processing||job.shared_backfill?" Normal processing may classify, stage or forward posts.":""));
  quietText(dialog,"Search works backwards one day at a time. It keeps the timeline cursor and reuses matching completed recoveries where possible. "+
    (desired.include_reposts?"Includes reposts.":"Excludes reposts.")+" Results may be incomplete.");
  const estimate=append(dialog,"p","");estimate.className="warning-text";
  const read=()=>{
    const begin=floor&&date.value===minimum?floor:new Date(date.value+"T00:00:00");
    start.disabled=!date.validity.valid||!(new Date(begin)<until);
    range.textContent=start.disabled?"Choose an earlier date.":connectorDateRange(begin,until)+" · Local time";
    const windows=Math.ceil((until-new Date(begin))/86400000);
    estimate.textContent=start.disabled?"":formatNumber(windows)+(windows===1?" daily window":" daily windows")+" before overlaps. "+
      "TwexAPI charges 15 credits per result, including known posts. Empty requests cost up to 15 credits each, including one retry. "+
      "If every window is empty, that’s up to "+formatNumber(30*windows)+" credits. Lookups can cost extra.";
    return start.disabled?null:{continue_history:true,begin:typeof begin==="string"?begin:begin.toISOString(),end:job.search_before,
      include_replies:true,include_reposts:!!desired.include_reposts,normal_processing:!!job.options?.normal_processing};
  };
  date.oninput=read;read();
  return read;
}
function confirmArchive(item,source,desired,dated=false,edit=false,selection=null){
  const dialog=append(document.body,"dialog","");dialog.className="dashboard-dialog-wide";
  dialog.setAttribute("aria-label","Archive history");
  const continuing=dated==="continue";
  append(dialog,"h3",selection?"Review dated search":continuing?"Continue with TwexAPI search":edit?"Edit historical archival":"Archive history");
  const twitter=item.definition.kind==="twitter",defaults=item.definition.settings||{};
  let action=edit?"archive_update":"archive_start",fields;
  if(!edit&&!dated&&source.archive?.can_restore)
    quietText(dialog,"Starting a new archive replaces your cancelled checkpoint and queued work. To keep them, close this dialog and choose Restore checkpoint.").classList.add("warning-text");
  if(dated){
    if(!continuing){
      append(dialog,"p","Recover date range · TwexAPI");
      if(selection)quietText(dialog,"No credits are spent until you start the search. Live monitoring keeps its own cursor.");
      if(source.archive?.status==="paused"&&!source.archive.recovery)quietText(dialog,"Full history will stay paused at its saved position.");
    }
  }else{
    const full=append(dialog,"div","");
    fields=historyFields(full,{job:edit?source.archive:null,joined:twitter&&source.author_url?sourceJoinedAt(item,source):null,route:twitter?()=>({
      backend:desired.backend||defaults.backend||"fxtwitter",hybrid:desired.hybrid_threads??defaults.hybrid_threads}):null});
    if(twitter)quietText(full,"Local archival includes posts and replies. Normal processing uses the source’s reply rules. "+
      (desired?.include_reposts?"Reposts are included.":"Reposts are excluded."));
    else quietText(dialog,desired.acquisition==="subscriber"?"Uses the configured subscriber session for gated articles.":"Subscriber-only articles will be skipped. Enable subscriber retrieval in publication settings to include them.");
    if(!edit&&twitter&&source.archive_resume_at){
      const resume=source.archive_resume_at;
      const label=append(full,"label","");label.className="check";
      const choice=append(label,"input","");choice.type="checkbox";choice.checked=!!resume;
      append(label,"span","Continue from saved position · "+new Date(resume).toLocaleDateString());
      quietText(full,"Uses the saved date for search or the matching cursor for pagination. Clear to scan from the newest post.");
      choice.onchange=()=>{action=choice.checked?"archive_start":"archive_start_full";};
    }else if(!edit&&twitter&&source.archive_search_before){
      const older=connectorControl(full,"Search before the oldest saved post",true,{type:"checkbox"});
      const refresh=()=>{
        older.parentElement.hidden=fields.method.value!=="search";
        action=older.checked&&!older.parentElement.hidden?"archive_start":"archive_start_full";
      };
      fields.method.addEventListener("change",refresh);
      older.onchange=refresh;refresh();
    }
  }
  if(edit&&source.archive.status!=="running")quietText(dialog,"Saving keeps this archive paused. Choose Resume archive to continue.");
  if(!item.enabled)quietText(dialog,"The job will wait until the connector is resumed.");
  const footer=panelActions(dialog);
  const start=button(footer,continuing||selection?"Start paid search":edit?"Save archive changes":"Start archive",async()=>{
    const range=readRange?.();
    if(dated&&!range)return;
    const options=fields?.read();
    dialog.close();await archiveAction(item,source,range?"archive_start_range":action,range,options);
  },"primary");
  const readRange=continuing?continueSearchFields(dialog,source,desired,start):dated?archiveRangeFields(dialog,source,desired,start,selection):null;
  dialog.append(footer);
  button(footer,"Cancel",()=>dialog.close());
  dialog.addEventListener("close",()=>dialog.remove(),{once:true});showDashboardDialog(dialog);
}
function recoverySummary(counts){
  return [["saved","saved"],["existing","already known"],["staged","staged"],["filtered","set aside"],
    ["transient","forwarded"],["skipped","skipped"]].filter(([k])=>k==="saved"||counts[k])
    .map(([k,label])=>formatNumber(counts[k])+" "+label).join(" · ");
}
function archiveEstimate(total,sample,includeReposts,costs){
  const known=Number.isSafeInteger(total)&&total>=0;
  const share=sample.returned?sample.reposts/sample.returned:null;
  const originals=!known?null:total===0?0:share==null?null:
    Math.round(total*(sample.returned-sample.reposts)/sample.returned);
  const searchRows=includeReposts&&known?total:originals;
  const timeline=known?total*costs.page:null;
  const search=searchRows==null?null:searchRows*costs.search;
  return {share,originals,reposts:originals==null?null:total-originals,timeline,search};
}
function archiveEstimatePanel(parent,item,source,desired){
  const sample=source.timeline_sample,costs=item.twex_result_costs;
  if(!sample||!costs)return;
  const profileTotal=sourceProfile(twitterEndpoint(source)).statuses_count??source.statuses_count;
  const sampleOnly=profileTotal==null&&sample.returned>0;
  const total=sampleOnly?sample.returned:profileTotal;
  const include=!!desired?.include_reposts;
  const {share,originals,reposts,timeline,search}=archiveEstimate(total,sample,include,costs);
  const box=append(parent,"section","");
  box.className="archive-estimate";
  const title=sampleOnly?"TwexAPI · sample cost comparison":"TwexAPI · full history estimate";
  box.setAttribute("aria-label",title);
  const heading=append(box,"h5",title);
  if(timeline&&search){
    const diff=Math.abs(timeline-search);
    const comparison=diff?(search<timeline?"Dated search":"Timeline crawl")+" saves about "+formatNumber(diff)+" credits":
      "Same estimated cost";
    append(heading,"span",comparison+(sampleOnly?" on this sample":""));
  }
  const detail=(value,note)=>{
    const pair=document.createDocumentFragment();
    pair.append(value);
    append(pair,"small",note);
    return pair;
  };
  const count=(n,unit)=>formatNumber(n)+" "+unit+(n===1?"":"s");
  const charge=n=>n==null?"—":formatNumber(n)+" credits";
  const onlyReposts=total>0&&search===0;
  connectorFacts(box,[
    ["Timeline sample",detail(count(sample.returned,"post")+" · "+count(sample.pages,"page"),
      share==null?"Awaiting timeline data":count(sample.reposts,"repost")+" ("+formatNumber(Math.round(share*1000)/10)+"%)")],
    [sampleOnly?"Sample breakdown":"Estimated breakdown",detail(reposts==null?"—":count(reposts,"repost"),
      timeline==null?"Profile total unavailable":originals==null?"Needs a repost sample":formatNumber(originals)+" originals + replies")],
    ["Timeline crawl",detail(charge(timeline),costs.page+" per post incl. reposts"),timeline!=null&&timeline<search?"good":null],
    ["Dated search",detail(onlyReposts?"≥"+charge(costs.search):charge(search),
      onlyReposts?"Only reposts sampled":costs.search+" per result "+(include?"incl. reposts":"excl. reposts")),
      search&&search<timeline?"good":null]
  ]);
  const basis=sampleOnly?"Account total unavailable. Costs cover only the sampled timeline posts.":
    profileTotal!=null?"Based on the last reported account total of "+count(profileTotal,"post")+".":"Awaiting an account total or timeline sample.";
  quietText(box,basis+" Listing only. Excludes lookups, retries and empty pages. The sample may differ from the full history.");
}
function latestArchiveEvent(job){
  return [job.last_control?.at,job.last_step_at].filter(Boolean).sort().at(-1);
}
function archivePending(job){
  return (job.pending||0)+(job.queued_items||0);
}
function archiveDrain(job){
  return job?.status==="running"&&!!job.pagination_pause;
}
function archiveLoopStopped(job){
  return job?.status==="paused"&&!job.last_error&&job.last_control?.action!=="archive_pause"&&job.replay_pause;
}
function archiveLoopReason(signature){
  return ({empty_pages:"empty page",cursor_rejected:"cursor rejected",cursor_loop:"repeated cursor"})[signature]||"repeated page";
}
function narrowedSearchRange(search){
  return exactDateFormat.format(new Date(search.begin))+" – "+exactDateFormat.format(new Date(search.end));
}
function archiveSummary(item,source,confirmed=false){
  const job=source.archive,control=job?.last_control;
  const busy=archiveControlsBusy.get(item.generation+":"+source.author_url);
  if(!confirmed&&busy)return ({archive_resume:"Sending resume request…",archive_restore:"Restoring checkpoint…",
    archive_cancel:"Cancelling…",archive_pause:"Pausing…",archive_update:"Saving changes…"})[busy]||"Sending request…";
  if(!job)return "";
  if(job.status==="running"){
    if(source.protected)return "On hold · protected account";
    const status=archiveProgressStatus(item,job);
    if(status!=="Running")return status;
    const run=item.live_polls?.find(r=>!r.outcome&&r.origin==="archive"&&requestMember(item,r)===source&&
      (!control||Date.parse(r.started_at)>=Date.parse(control.at)));
    if(run)return "Running · "+(livePollView(item,run).rows.at(-1)?.label||"Archive step");
    if(control&&Date.parse(control.at)>=Date.parse(job.last_step_at))return "Queued · waiting for the first step";
    return job.pending?"Running · "+plural(job.pending,"item")+" pending":"Running · between steps";
  }
  if(job.status==="paused"&&job.last_control?.action==="archive_pause")return "Paused manually";
  if(archiveLoopStopped(job))return "Paused · "+archiveLoopReason(job.replay_pause);
  return humanLabel(job.status);
}
function archiveReceipt(node,item,source){
  const job=source.archive;
  const control=job?.last_control;
  const action=({archive_retry:"Timeline retry requested",archive_resume:"Resume requested",archive_restore:"Checkpoint restored",
    archive_pause:"Paused manually",archive_cancel:"Cancelled",archive_start_range:"Recovery requested",
    archive_start:"Start requested",archive_start_full:"Start requested",archive_start_older:"Search requested",
    archive_update:"Settings saved",archive_skip:"Skip and resume requested"})[control?.action];
  const compact=node.closest(".inspection-sheet");
  const when=at=>compact&&new Date(at).toDateString()===new Date().toDateString()?pollTime(at):exactDateFormat.format(new Date(at));
  const time=job?.status==="paused"?job.paused_at:job?.status==="cancelled"?control?.at||job.due_at:job?.last_step_at;
  const lines=[action&&action+" · "+when(control.at)];
  if(time&&(!control||Date.parse(time)>Date.parse(control.at)||job.status==="paused"&&control.action==="archive_restore")){
    const label=job.status==="paused"?(control?.action==="archive_restore"?"Previous pause":"Paused"):
      job.status==="cancelled"?"Cancelled":"Last step";
    lines.push(label+" · "+when(time));
  }
  const status=archiveSummary(item,source);
  const text=lines.filter(Boolean).join("   /   ");
  if(compact)node.title=[control?.at,time].filter(Boolean).map(at=>exactDateFormat.format(new Date(at))).join(" / ");
  if(node.firstChild?.textContent===status&&node.lastChild.textContent===text)return;
  node.replaceChildren();
  append(node,"strong",status);
  append(node,"span",text);
}
function archiveStatus(parent,item,source,desired){
  if(!Object.prototype.hasOwnProperty.call(source,"archive"))return;
  const job=source.archive;
  const section=statSection(parent,"Historical archival");
  section.classList.add("source-archive");
  section.dataset.readingKey="archive";
  if(job||archiveControlsBusy.has(item.generation+":"+source.author_url)){
    const receipt=append(section,"div","");
    receipt.className="archive-receipt";receipt.setAttribute("role","status");
    archiveReceipt(receipt,item,source);
  }
  archiveControls(panelActions(section),item,source,desired);
  if(job?.can_restore)quietText(section,[
    job.has_cursor?"Saved cursor retained.":"No continuation cursor was saved.",
    job.checkpoint_retained?"Queued work was retained.":"Older cancellations discarded any queued work. Date recovery can cover missed posts.",
    "Restore checkpoint keeps this job paused and makes no provider requests."
  ].join(" "));
  if(item.definition.kind==="twitter")archiveEstimatePanel(section,item,source,desired);
  if(archiveDrain(job)){
    const retry=job.pagination_pause.retry_until;
    const page=job.replay_page?.number||job.pages+job.queued_pages+(job.replay_pause==="cursor_loop"?0:1);
    const reason=archiveLoopReason(job.replay_pause)+(/^[a-f0-9]{12}$/.test(job.replay_pause)?" #"+job.replay_pause:"");
    quietText(section,"Pagination paused · "+reason+" on page "+page+". "+
      (retry?"After the buffer clears, TwexAPI will retry the remaining range once, ending at "+
        exactDateFormat.format(new Date(retry))+" (exclusive). This costs credits.":
        "The archive will stay paused after the buffer clears.")).classList.add("warning-text");
  }else if(job?.status==="paused"&&job.pagination_pause&&archivePending(job)){
    quietText(section,"Pagination paused · "+plural(archivePending(job),"buffered post")+
      " retained. Resume archive to continue processing.").classList.add("warning-text");
  }else if(job?.status==="paused"&&job.replay_pause&&(job.search||job.recovery)&&/^[a-f0-9]{12}$/.test(job.replay_pause)){
    const page=job.replay_page;
    const lookahead=page?.lookahead??(job.pending>0&&!!job.search);
    const previous=page?.matches_previous||(page==null&&!job.queued_pages&&job.last_page?.signature===job.replay_pause);
    const context=[lookahead?"Dated search lookahead":"Dated search",page&&"page "+page.number,
      page?.window_begin&&connectorDateRange(page.window_begin,page.window_end),
      page&&(page.request_cursor_id?"continuation":"first page")].filter(Boolean).join(" · ");
    const warning=quietText(section,context+". TwexAPI returned the same post IDs as "+(previous?"the previous":"an earlier")+
      " page (#"+job.replay_pause+") and advertised another page. The duplicate was rejected. "+
      (archivePending(job)?plural(archivePending(job),"pending item")+" retained. ":"")+
      (job.narrowed_search&&job.narrowed_search.end===page?.window_end?"The narrower search also repeated. ":"")+
      "Resume retries the search and may cost credits.");
    warning.classList.add("warning-text");
  }else if(job?.status==="paused"&&job.replay_pause)
    quietText(section,job.search_before&&job.searched_to?"Search reached "+absoluteDate(job.searched_to)+". Retrying the original timeline may overlap these dates.":
      replayWarning(job.replay_pause,"archive")+(job.search_before?" To switch the remaining archive, choose Edit archive → Archive method → Dated search.":"")).classList.add("warning-text");
  if(!job)return;
  if(!source.protected&&["running","paused"].includes(job.status)){
    if(job.shared_backfill)quietText(section,"Live polling continues independently.");
    else if(item.definition.kind==="twitter"&&!job.recovery&&source.enabled&&source.initial_mode==="backfill"&&(!source.last_completed_end||source.history_retry))
      quietText(section,"Full history will share the backfill. Normal source rules apply inside its window and may forward posts.");
  }
  if(job.has_paused_archive)quietText(section,"Finish or cancel recovery to restore the saved archive position.");
  const status=source.protected&&job.status==="running"?"On hold · protected":archiveProgressStatus(item,job);
  const capacityWait=job.wait?.reason==="staging_capacity";
  const next=job.wait?job.wait.until:job.last_error||job.verification_pending?job.due_at:null;
  const failure=archiveErrorInfo(item.definition.kind,source);
  const error=failure&&{...failure,retry_at:job.status==="running"?next:null};
  const statusLink=error?connectorFailureLine(document.createDocumentFragment(),status,error):status;
  const run=job.recovery||job.search;
  const search=job.options?.method==="search";
  connectorFacts(section,[["Status",statusLink],
    ...(item.definition.kind==="twitter"&&!job.recovery?[["Archive method",search?"Dated search · TwexAPI":job.dated?"Dated search":"Timeline pagination"]]:[]),
    ...(run?[[job.search?"Archive range":"Recovery range",connectorDateRange(run.begin,run.end)],
      ["Processing",run.normal_processing?"Normal source processing":run.by_date||job.shared_backfill?"By date":"Archive only"],
      ...(run.continue_history?[[job.search_buffer?"Processing window":"Search window",connectorDateRange(run.window_begin,run.window_end)],
        ["Empty after retry",formatNumber(run.empty_ends)],["Reused intervals",formatNumber(run.reused_intervals)]]:[]),
      ["Search",formatNumber(run.scanned)+" results · "+formatNumber(job.pages)+" pages"+(job.search?" total":"")],
      ["Estimated credits",formatNumber(run.estimated_credits)]]:[]),
    ...(!run&&!job.dated?[["History",job.options?.begin?"Back to "+new Date(job.options.begin).toLocaleDateString():"Entire available history"],
      ["Pages",formatNumber(job.pages||0)],["Processing",job.options?.normal_processing?"Normal source processing":job.shared_backfill?"By date":"Archive only"]]:[]),
    ...(job.shared_backfill&&!job.options?.normal_processing?[["Normal processing",connectorDateRange(job.shared_backfill.begin,job.shared_backfill.end)],["Older posts","Archive only"]]:[]),
    ...(item.definition.kind==="twitter"?[
    ...(job.narrowed_search?[["Last automatic retry",narrowedSearchRange(job.narrowed_search)+
      " · "+archiveLoopReason(job.narrowed_search.reason)+" on page "+job.narrowed_search.page]]:[]),
    ...(job.search_buffer?[["TwexAPI search",archiveBufferStatus(job)],
      ["Oldest buffered window",job.search_buffer.window_begin?
        connectorDateRange(job.search_buffer.window_begin,job.search_buffer.window_end):"—"]]:
      [["Pages buffered",job.prefetch_failed?"Paused · "+job.prefetch_failed:formatNumber(job.queued_pages||0)+" ahead"]]),
    ["Paid lookup retries",formatNumber(job.paid_retries||0)],
    ["Last request",!job.last_backend?"—":job.last_backend==="twexapi"?"TwexAPI":"FxTwitter"],
    ["Backend fallback",job.fallback_reason?connectorFailureLine(document.createDocumentFragment(),job.fallback_reason,
      {kind:item.definition.kind,scope:"archive",state:job.status,author_url:source.author_url,
       detail:job.fallback_reason,warning:true,...job.fallback_error}):"—"]]:[]),
    (run||job.shared_backfill||job.options?.normal_processing)?["Results",recoverySummary(job.counts)]:["Archived",formatNumber(job.counts.saved)+" saved · "+formatNumber(job.counts.existing)+" already saved · "+formatNumber(job.counts.skipped)+" skipped"],
    ["Oldest processed",job.oldest_at?compactStamp(job.oldest_at):"—"],
    [capacityWait?"Space recheck":"Next check",job.status==="running"&&item.enabled?
      (Date.parse(next)>Date.now()?slotStamp(next):job.wait?"Waiting":"Now"):"—"],
    ...(item.definition.kind==="twitter"?[
      ["Resumed from",job.resumed_from?compactStamp(job.resumed_from):"—"],
      ["History verification",job.verification_pending?"TwexAPI will recheck FxTwitter pages when available":"—"],
      ["Pagination",job.searched_to?"Searched back to "+absoluteDate(job.searched_to):job.cursor_restarted?"Restarted after a rejected cursor · saved posts are reused":
        job.restored_backfill?"Restored original backfill cursor":"—"]]:[])]);

  if(capacityWait){
    const capacity=job.wait.capacity;
    const detail=capacity?[stagingCapacityReasons(capacity),
      formatNumber(capacity.items)+" / "+formatNumber(capacity.max_items)+" retained items",
      retainedCapacityBreakdown(capacity)].filter(Boolean).join(" · "):"";
    const action=capacity?.capacity_reasons?.includes("free_disk")?"Free disk space on the server.":
      "Free space in Staging or raise the applicable limit.";
    quietText(section,[detail,action+" The archive checks for space every 30 seconds and resumes automatically."].filter(Boolean).join(". ")).classList.add("warning-text");
  }
  if(item.definition.kind==="twitter"){
    const page=job.last_page;
    if(job.search_buffer&&job.prefetch_failed)quietText(section,"Lookahead stopped · "+job.prefetch_failed+
      ". Retained pages will finish before retrying.").classList.add("warning-text");
    if(page)quietText(section,[timelineDetails(page,true),
      formatNumber(page.selected)+" selected for processing"].filter(Boolean).join(" · "));
  }
  if(job.recovery_history?.length){
    const history=collapsible(section,"Recovery history · "+job.recovery_history.length);
    history.dataset.scrollKey="recovery-history:"+item.generation+":"+source.author_url;
    tableRows(history,"Recovery history",["Finished","Dates","Mode","Scanned","Results","Est. credits"],
      job.recovery_history.map(h=>[dateStamp(h.finished_at,""," · "+humanLabel(h.status)),connectorDateRange(h.begin,h.end),
        (h.continue_history?"Continuation · ":"")+(h.normal_processing?"Normal":h.by_date?"By date":"Archive only")+(h.include_replies?" · Replies":"")+(h.include_reposts?" · Reposts":""),
        formatNumber(h.scanned),recoverySummary(h.counts)+(h.empty_ends?" · "+h.empty_ends+" windows ended empty after retry":"")+
          (h.reused_intervals?" · "+h.reused_intervals+" intervals reused":""),formatNumber(h.estimated_credits)]));
  }
  if(job.status==="running")sourceLadder(section,item,source,true,{
    key:"archive",label:run?"Recovering posts":"Archiving history",tone:"info",at:item.status_at||job.started_at,
    detail:status!=="Running"?status:job.pending?formatNumber(job.pending)+" awaiting processing":"Preparing next step…"
  });
  if(job.focal_only)quietText(section,formatNumber(job.focal_only)+" "+(job.focal_only===1?"post":"posts")+" saved from verified timeline evidence because thread retrieval was unavailable.");
  if(job.counts.skipped>(job.skipped_failed||0))quietText(section,item.definition.kind==="twitter"?"Skipped posts include exclusions and previously removed items.":"Skipped: gated posts without subscriber acquisition, or previously removed sources.");
  if(job.skipped_failed)quietText(section,formatNumber(job.skipped_failed)+" failed "+(job.skipped_failed===1?"post":"posts")+" skipped manually.");
  if(error)connectorFailureLine(section,connectorDiagnostic(error.code,error.detail),error);
}
function archiveBufferState(job){
  const b=job.search_buffer;
  if(!b)return "";
  const message=({full:"Search waiting for processing",ready:"Search ready to fetch ahead",confirm:"Empty page retry queued",
    fetching:"Fetching next search page",draining:"Finishing retained pages",processing:"Loading buffered page",
    pagination_paused:"Pagination paused",
    target:"Final window fetched",next:"No pages ahead",byte_limit:"Search waiting for buffer space",
    staging_capacity:"Search waiting for Staging space",
    exhausted:"TwexAPI credits exhausted",auth_failed:"Check TwexAPI key",key_missing:"Add a TwexAPI key",
    waiting:archiveWaitLabel(b.wait?.reason,"twexapi")})[b.state]||humanLabel(b.state);
  return message;
}
function archiveBufferStatus(job){
  const b=job.search_buffer;
  return b?archiveBufferState(job)+" · "+b.used+"/"+b.limit+" pages buffered":"";
}
function archiveProgressStatus(item,job){
  if(job.status!=="running")return humanLabel(job.status);
  if(!item.enabled)return "Waiting for connector resume";
  if(archiveDrain(job)){
    if(job.wait)return "Pagination paused · "+archiveWaitLabel(job.wait.reason,job.wait.backend,null,job.wait.endpoint);
    if(job.last_error)return "Pagination paused · Waiting to retry processing";
    const policy=job.pagination_pause.thread_policy;
    const provider=policy!=="off"&&threadPreference(policy);
    return "Processing buffered posts"+(provider?" · "+provider:"");
  }
  if(job.wait?.reason==="live_poll_active"&&job.pending)return "Archive saves waiting for live intake";
  if(job.wait)return archiveWaitLabel(job.wait.reason,job.wait.backend,null,job.wait.endpoint);
  return job.last_error?"Waiting to retry":"Running";
}
function archiveWaitLabel(reason,backend,limit,endpoint){
  const provider=backend==="twexapi"?"TwexAPI":backend==="fxtwitter"||backend==="twitter"?"FxTwitter":backend==="substack"?"Substack":"";
  const spacing=limit&&["twitter","fxtwitter","twexapi"].includes(backend)?" ("+formatNumber(limit)+"/h)":"";
  const message=({
    allocation_disabled:"Archive allocation is off",
    allocation_too_small:"Archive allocation is below one request per hour",
    hourly_cutoff:"Hourly request cutoff reached",
    hourly_allocation:"Hourly archive allocation used",
    live_slots_reserved:"Waiting for an unused live request slot",
    provider_cooldown:"Provider rate-limit cooldown",
    provider_backoff:"Waiting after a provider error",
    archive_retry:"Waiting to retry",
    staging_capacity:"Staging full",
    provider_pacing:"Waiting for provider request spacing",
    archive_pacing:"Archive request spacing"+spacing,
    live_poll:"Next slot reserved for a scheduled poll",
    live_poll_due:"Live polling has the next turn",
    live_poll_active:"Live poll in progress",
    live_batch:"Waiting for live intake to finish"
  })[reason]||(reason?"Waiting · "+humanLabel(reason):"Waiting for archive scheduler");
  if(endpoint==="lookup"&&provider){
    if(reason==="live_poll_due"||reason==="live_poll")return "Thread lookups waiting · "+provider+" reserved for live polling";
    return "Thread lookups waiting · "+provider+" · "+message;
  }
  return [provider,message].filter(Boolean).join(" · ");
}
function connectorFailureLine(parent,message,error,record=null){
  const control=button(parent,message,()=>inspectConnectorFailure(error,record),"connector-author-error connector-error-control");
  if(error?.routine)control.dataset.tone="neutral";
  else if(error?.warning)control.dataset.tone="warn";
  control.setAttribute("aria-haspopup","dialog");
  return control;
}
function replayWarning(signature,kind){
  if(signature==="cursor_loop")
    return "TwexAPI returned a previously used cursor. The posts were retained. Resume to retry the search. This may cost credits.";
  if(signature==="cursor_rejected")
    return "TwexAPI rejected the saved cursor. The archive paused to avoid paying to restart from the newest post.";
  if(signature==="empty_pages")
    return "TwexAPI returned no posts and could not confirm more history. The saved cursor was kept. Retrying may cost credits.";
  return "Repeated page #"+signature+". Resume "+kind+" to retry the saved cursor. The retry may cost credits.";
}
// A saved pause belongs on the author card. Alert only on a new transition.
const observedPauseKeys=new Map();
function syncConnectorProgressNotices(items){
  const seenArchives=new Set();
  if(visibleConnectors(items).some(item=>item.twexapi?.exhausted)){
    progressNotice("twexapi-credits","TwexAPI credits exhausted",{state:"blocked",
      detail:"X is using FxTwitter. After topping up, use Check balance now in Settings → Credentials or wait for the daily check."});
  }else removeProgressNotice("twexapi-credits");
  const showScheduled=scheduledPollNotificationsEnabled();
  let scheduled=null;
  for(const item of visibleConnectors(items)){
    const id="poll:"+item.generation,manual=progressNotices.get(id),phase=item.progress||{};
    const polling=["discovering","admitting"].includes(phase.phase);
    if(polling&&manual?.state==="running"){
      const detail=phase.total==null?"Retrieving provider page…":formatNumber(phase.completed)+" / "+formatNumber(phase.total)+" items processed";
      progressNotice(id,manual.heading.textContent,{detail,value:manual.targets==null?phase.completed:manual.attempted,total:manual.targets??phase.total});
    }else if(showScheduled&&polling&&!connectorBusy.has(item.generation)&&!scheduled)scheduled=item;
    const previousPauses=observedPauseKeys.get(item.generation),pauses=new Set();
    observedPauseKeys.set(item.generation,pauses);
    for(const source of item.authors||[]){
      const job=source.archive;
      for(const [kind,signature] of [["backfill",source.history_retry?.replay_pause],
          ["archive",archiveLoopStopped(job)]]){
        if(!signature)continue;
        const at=kind==="archive"?job.paused_at:source.history_retry.paused_at;
        const key=["archive:replay",kind,item.generation,source.source_ref,signature,at].join(":");
        pauses.add(key);
        seenArchives.add(key);
        if(!previousPauses||previousPauses.has(key)||Date.parse(at)<performance.timeOrigin||
            kind==="archive"&&job.last_control?.action==="archive_restore")continue;
        progressNotice(key,connectorHandle(source)+" "+kind+" paused",{state:"blocked",detail:replayWarning(signature,kind),
          at,timeLabel:"Paused"});
      }
      if(!job||archiveLoopStopped(job))continue;
      const key="archive:"+item.generation+":"+source.author_url;
      seenArchives.add(key);
      if(progressNotices.has(key)&&progressNotices.get(key).jobId!==job.job_id)removeProgressNotice(key);
      if(job.status!=="running"&&!progressNotices.has(key))continue;
      const status=source.protected&&job.status==="running"?"On hold · protected":archiveProgressStatus(item,job),waiting=job.status==="running"&&status!=="Running";
      const saved=job.recovery?recoverySummary(job.counts):formatNumber(job.counts.saved)+" saved";
      const title="Archiving "+(item.definition.kind==="twitter"?connectorHandle(source):rssFeedName(source.endpoint,item.definition.kind));
      progressNotice(key,title,{state:waiting?"waiting":job.status,detail:status+" · "+saved,
        at:job.status==="paused"?job.paused_at:latestArchiveEvent(job)});
      const notice=progressNotices.get(key);if(notice)notice.jobId=job.job_id;
    }
  }
  for(const id of progressNotices.keys())if(id.startsWith("archive:")&&!seenArchives.has(id))removeProgressNotice(id);
  if(scheduled){
    const phase=scheduled.progress;
    progressNotice("scheduled-poll",connectorProviderName(scheduled.definition.kind)+" polling",{
      at:scheduled.live_polls?.find(run=>!run.outcome&&run.origin!=="archive")?.started_at,timeLabel:"Started",
      value:phase.completed,total:phase.total,detail:phase.total==null?"Retrieving provider page…":"Processing discovered items"});
  }else removeProgressNotice("scheduled-poll");
}
function archiveControls(tools,item,source,desired){
  const job=source.archive;
  const busy=archiveControlsBusy.has(item.generation+":"+source.author_url);
  const action=(label,name)=>{const b=button(tools,label,()=>archiveAction(item,source,name));b.disabled=!desired||busy;return b;};
  if(source.protected){
    if(job?.status==="running")action("Pause archive","archive_pause");
    if(job?.status==="running")action("Cancel archive","archive_cancel");
    if(job?.can_restore)action("Restore checkpoint","archive_restore");
    return;
  }
  if(job?.can_restore){
    const restore=action("Restore checkpoint","archive_restore");
    restore.classList.add("primary");
    restore.title="Restore this archive in a paused state. No requests will be sent.";
  }
  if(source.history_retry?.replay_pause)action("Resume backfill","archive_resume_backfill");
  const idle=!job||["completed","cancelled"].includes(job.status);
  const exhausted=item.definition.kind==="twitter"&&job?.status==="completed"&&!job.target_reached&&
    !job.dated&&!job.recovery&&(job.oldest_at||job.resumed_from);
  if(job&&!job.recovery&&(!job.dated||job.search)&&(job.options?.begin||item.definition.kind==="twitter")&&
      (!idle||exhausted||job.target_reached&&job.status==="completed"&&job.options?.begin)){
    const edit=button(tools,exhausted?"Continue with dated search…":idle?"Extend archive…":"Edit archive…",()=>confirmArchive(item,source,desired,false,true));
    edit.disabled=!desired||busy||!!exhausted&&!twexReady;
    if(exhausted&&!twexReady)edit.title="Add a TwexAPI key in Settings → Credentials to continue with search.";
  }
  if(item.definition.kind==="twitter"&&(idle||!job.recovery)){
    const keyHint="Add a TwexAPI key in Settings → Credentials to recover a date range.";
    if(idle){
      const menu=append(tools,"select","");
      menu.setAttribute("aria-label","Archive options");
      menu.append(new Option("Archive options…",""),new Option(job?.can_restore?"Replace checkpoint with new archive…":"Archive history…","full"),
        new Option("Date range · TwexAPI","twexapi"));
      menu.options[0].disabled=true;
      menu.options[2].disabled=!twexReady;
      menu.disabled=!desired||busy;
      menu.title=twexReady?"Choose an archive to configure.":keyHint;
      menu.onchange=()=>{const dated=menu.value==="twexapi";menu.value="";confirmArchive(item,source,desired,dated);};
      return;
    }
    if(job.search_before){
      const search=button(tools,"Search a limited range…",()=>confirmArchive(item,source,desired,"continue"));
      search.disabled=!desired||busy||!twexReady;
      if(desired&&!busy)search.dataset.recoverPaused="";
      search.title=twexReady?"Search backwards from "+absoluteDate(job.search_before)+" using TwexAPI credits.":keyHint;
    }
    const recover=button(tools,"Recover date range…",()=>confirmArchive(item,source,desired,true));
    recover.dataset.archiveExtra="";
    recover.disabled=!desired||busy||job.status==="running"||!twexReady;
    if(job.status==="paused"&&desired&&!busy)recover.dataset.recoverPaused="";
    recover.title=!twexReady?keyHint:job.status==="running"?"Pause full history to recover a date range.":
      "Choose a period to recover with TwexAPI. Full history stays paused.";
  }
  if(idle){
    const start=action(job?"Archive again":"Archive history","archive_start");
    start.title="Save available historical articles locally without classification or delivery. Subscriber posts require subscriber acquisition.";
    start.onclick=report(()=>confirmArchive(item,source,desired));
  }else{
    const target=job.recovery?"recovery":"archive";
    action(job.search_before?"Retry timeline":(job.status==="running"?"Pause ":"Resume ")+target,
      job.status==="running"?"archive_pause":"archive_resume").dataset.archivePrimary="";
    if(job.can_skip){
      const skip=action("Skip failed post & resume","archive_skip");
      skip.title="Leave this failed post out of this job and continue with the next post. Starting a new job can retry it.";
    }
    if(job.status==="running"||item.definition.kind!=="twitter"||job.dated&&!job.recovery&&!job.search){
      const cancel=action("Cancel "+target,"archive_cancel");
      cancel.dataset.archiveExtra="";
      cancel.title=item.definition.kind==="twitter"&&!job.recovery&&(!job.dated||job.search)?
        "Stop this job and retain the checkpoint and buffered posts.":"Stop this historical job. Already saved documents remain.";
    }else if(job.recovery){
      action(job.has_paused_archive?"End recovery and return to archive":"End recovery","archive_cancel");
    }
  }
}
let connectorProfileRequest=null,connectorProfileTimer=null;
function twitterEndpoint(author){
  return {platform:"twitter",locator:author.author_url.toLowerCase(),label:"@"+author.author_url.split("/").pop()};
}
// Remember just the creation date for this monitored account, so a service
// restart or partial profile response cannot remove a known archive target.
// Membership and generation prevent carrying dates over to a re-added handle.
function sourceJoinedAt(item,source){
  const job=source.archive;
  const joined=source.account_joined||sourceProfile(twitterEndpoint(source)).joined_at||job?.options?.joined_at||
    (!job?.join_estimated&&(job?.account_joined||(!job?.options?.begin&&!job?.needs_join_date&&job?.search?.begin)))||null;
  if(!item.generation||!source.source_ref||!source.monitoring_started_at)return joined;
  const key=["docsrc-x-joined",undoScope(),item.generation,source.source_ref,source.monitoring_started_at].join(":");
  try{
    const previous=localStorage.getItem(key);
    if(Number.isFinite(Date.parse(joined))){
      if(previous!==joined)localStorage.setItem(key,joined);
    }else if(Number.isFinite(Date.parse(previous)))return previous;
  }catch{/* Browser storage is optional. */}
  return joined;
}
function profilePostCount(endpoint,retained){
  const count=sourceProfile(endpoint).statuses_count??retained;
  return Number.isSafeInteger(count)&&count>=0?formatNumber(count)+(count===1?" total post":" total posts"):null;
}
function ensureConnectorProfiles(){
  const platform=activeConnectorTab==="twitter"?"twitter":"youtube";
  const item=connectorItems.find(i=>i.definition.kind===platform);
  const endpoints=!item?[]:platform==="twitter"?item.authors.map(twitterEndpoint):
    editableConnectorDefinition(item).settings.channels.map(youtubeEndpoint);
  if(!endpoints.length){connectorProfileRequest=null;clearTimeout(connectorProfileTimer);return;}
  const scope=undoScope(),load=connectorLoad,cache=sourceProfileCache(scope);
  const keys=sourceProfileKeys(endpoints);
  if(sourceProfilesFresh(cache,keys)){connectorProfileRequest=null;clearTimeout(connectorProfileTimer);return;}
  const signature=JSON.stringify([scope,load,[...keys].sort()]);
  if(connectorProfileRequest?.signature===signature&&Date.now()<connectorProfileRequest.expires)return;
  clearTimeout(connectorProfileTimer);
  const request={signature,expires:Date.now()+15*60*1000};
  connectorProfileRequest=request;
  const current=()=>connectorProfileRequest===request&&scope===undoScope()&&load===connectorLoad&&!sessionSuspended;
  async function refresh(){
    if(!current())return;
    if(activePage!=="connectors-page"){connectorProfileRequest=null;return;}
    try{
      const data=await call("/api/v2/sources/profiles?platform="+platform);
      if(!current())return;
      const changed=cacheSourceProfiles(cache,keys,data);
      if(activePage==="connectors-page"){
        if(changed&&!connectorViewportMoving())renderConnectors(connectorItems);
        if(data.pending)connectorProfileTimer=setTimeout(()=>void refresh(),2000);
      }else connectorProfileRequest=null;
    }catch{/* Profile metadata never blocks connector management. */}
  }
  void refresh();
}
let explicitConnectorRefresh=null;
async function refreshConnectors({background=false}={}){
  // A timer tick must not invalidate an explicit refresh of a just-finished recovery.
  if(background&&explicitConnectorRefresh!==null)return;
  const scope=undoScope(),generation=connectorLoad,request=++connectorStatusLoad;
  if(!background)explicitConnectorRefresh=request;
  const current=()=>scope===undoScope()&&!sessionSuspended&&generation===connectorLoad&&request===connectorStatusLoad;
  try{
    const data=await call("/api/v2/connectors/status");
    if(!current())return;
    if(!Array.isArray(data.items))throw Error("Invalid connector status.");
    // New forms can use current source metadata while the visible list waits.
    connectorSourceChoices=data.source_choices||[];
    seedSourceProfiles(data.profiles);
    // The reader can start scrolling after the status request is sent.
    if(background&&connectorViewportMoving())return;
    const items=data.items.map(next=>newestConnectorSnapshot(connectorItems.find(item=>item.generation===next.generation),next));
    const configurationChanged=data.classifier?.revision!==connectorClassifier?.revision||
      items.some(next=>{
        const previous=connectorItems.find(item=>item.generation===next.generation);
        return !previous||previous.revision!==next.revision||editableConnectorRevision(previous)!==editableConnectorRevision(next);
      });
    connectorItems=items;
    connectorArchiveQuotas=data.archive_quotas||[];
    setTwexReady(data.twexapi_ready);
    syncConnectorProgressNotices(items);
    if(activePage!=="connectors-page")return;
    preserveViewport(()=>{
    renderConnectorScheduler(data.scheduler);
    renderConnectorClassifier(data.classifier);
    // Parent edits must refresh every card and inherited field even when
    // another author has an unsaved draft. Reattach those live forms.
    renderConnectors(items,configurationChanged&&authorDrafts.size>0);
    });
    ensureConnectorProfiles();
  }catch(error){
    if(activePage==="connectors-page"&&current()&&
       !(background&&connectorViewportMoving()))renderConnectorScheduler(null,true);
    throw error;
  }finally{if(explicitConnectorRefresh===request)explicitConnectorRefresh=null;}
}
function showConnectorRemoval(generation,scope){
  if(scope!==undoScope()||sessionSuspended)return;
  ++connectorStatusLoad;
  connectorCatalogue=null;
  connectorItems=connectorItems.filter(item=>item.generation!==generation);
  removeProgressNotice("poll:"+generation);
  for(const key of pollTierEdits.keys())if(key.startsWith(generation+":")){
    pollTierEdits.delete(key);removeProgressNotice("poll-tier:"+key);
  }
  const card=[...field("connector-list").children].find(row=>row.dataset.generation===generation);
  for(const [key,draft] of authorDrafts)if(card?.contains(draft.panel))authorDrafts.delete(key);
  if(card?.contains(connectorEditPanel))connectorEditPanel=null;
  card?.remove();
  syncConnectorProgressNotices(connectorItems);
  forgetOverviewPreview(selectedCollection);
  activitySnapshots.delete("/api/v2/overview");
  activitySnapshots.delete("/api/v2/connectors/activity");
  delete field("connector-collection-status").dataset.scope;
  if(activePage==="connectors-page"&&!connectorItems.length)renderConnectorScheduler({paused:true});
  if(activePage==="overview-page")void overview();
}
function visibleConnectors(items=connectorItems){
  return items.filter(item=>!undoPending("connector:"+item.generation));
}
function projectConnectorActivity(pulse){
  return {...pulse,connectors:visibleConnectors(pulse.connectors)};
}
function syncConnectorRemovalProjection(){
  if(!selectedCollection||sessionSuspended)return;
  syncConnectorProgressNotices(connectorItems);
  connectorActivityRendered=null;
  if(connectorViewScope===undoScope()&&connectorKinds.length){
    renderConnectorScheduler(connectorScheduler);
    renderConnectorClassifier(connectorClassifier);
    renderConnectors(connectorItems,true);
  }
  if(activePage==="overview-page")
    renderOverviewSnapshot(activitySnapshot("/api/v2/overview"),{projectionChanged:true});
  else if(overviewRendered)overviewRendered={...overviewRendered,data:null};
}
function queueConnectorRemoval(item,source=null){
  const generation=item.generation,provider=item.definition.kind;
  queuePendingAction("Deleting connector",["connector:"+generation],"connector_remove",{
    path:scopedPath("/api/v2/connectors/"+item.id+"/actions"),
    body:{revision:editableConnectorRevision(item),generation,action:source?"remove_source":"delete",
      ...(source?{author_url:source}:{})},
    returnTo:activeConnectorTab===provider?provider:null
  },{subject:{title:connectorProviderName(provider)}});
}
function removeWatchMember(item,source,label,key){
  const members=editableConnectorDefinition(item).settings[watchMemberField(item.definition.kind)];
  if(members.length===1)return queueConnectorRemoval(item,source);
  queuePendingAction("Removing "+label,[key],"author_remove",
    {generation:item.generation,revision:editableConnectorRevision(item),author_url:source});
}
function loadConnectorCatalogue(scope){
  if(connectorCatalogue?.scope===scope)return connectorCatalogue.promise;
  const catalogue={scope};
  catalogue.promise=call("/api/v2/connectors").then(data=>{
    if(!Array.isArray(data.kinds)||!data.kinds.length||!Array.isArray(data.items))
      throw Error("No connector catalogue returned by the service.");
    return data;
  }).catch(error=>{
    if(connectorCatalogue===catalogue)connectorCatalogue=null;
    throw error;
  });
  connectorCatalogue=catalogue;
  return catalogue.promise;
}
function warmConnectors(){
  const scope=undoScope();
  if(!selectedCollection||sessionSuspended||connectorViewScope===scope&&connectorKinds.length)return;
  // Keep private data in the current dashboard document. A visit during
  // preloading joins this request; a failed preload can be retried on entry.
  void loadConnectorCatalogue(scope).catch(()=>{});
}
function resetConnectorView(scope){
  connectorViewScope=scope;++connectorLoad;
  connectorScheduler=null;connectorArchiveQuotas=[];connectorClassifier=null;classifierSignature="";readCollectionDraft=null;
  if(modelPickers.classifier){pickerControls.remove("classifier");}
  for(const id of ["connector-scheduler-status","connector-classifier","connector-collection-status","connector-health-summary"])
    field(id).hidden=true;
  field("connector-new").disabled=true;
  connectorKinds=[];connectorItems=[];
  const panel=field("connector-list");panel.replaceChildren();
  panel.removeAttribute("aria-busy");
  field("connector-navigation").hidden=true;closeConnectorFinder();
  field("connector-overview").hidden=true;panel.hidden=false;
  field("connector-editor").replaceChildren();field("connector-editor").hidden=false;
  delete field("connector-editor").dataset.connectorDraftTab;connectorEditPanel=null;classifierEditPanel=null;
}
async function connectors() {
  const scope=undoScope();
  if(connectorViewScope!==scope)resetConnectorView(scope);
  if(connectorKinds.length){
    applyConnectorTab();ensureConnectorProfiles();return;
  }
  const panel=field("connector-list");
  if(!panel.hasAttribute("aria-busy")){
    panel.replaceChildren();quietText(panel,"Loading connector catalogue…");
    panel.setAttribute("aria-busy","true");
  }
  if(activeConnectorTab==="overview")void refreshConnectorActivity(false,{preload:true});
  const current=()=>scope===undoScope()&&!sessionSuspended&&activePage==="connectors-page";
  const request=loadConnectorCatalogue(scope);
  let data;
  try{
    data=await request;
  }catch(error){
    if(!current())return;
    panel.replaceChildren();
    quietText(panel,"Could not load connectors: "+error.message);
    button(panel,"Retry",()=>connectors());
    return;
  }finally{
    if(connectorViewScope===scope)panel.removeAttribute("aria-busy");
  }
  if(!current()||connectorKinds.length)return;
  if(connectorCatalogue?.promise!==request)return connectors();
  connectorCatalogue=null;
  connectorKinds=data.kinds;
  connectorItems=data.items.map(next=>newestConnectorSnapshot(connectorItems.find(item=>item.generation===next.generation),next));
  connectorArchiveQuotas=data.archive_quotas||[];
  setTwexReady(data.twexapi_ready);
  connectorSourceChoices=data.source_choices||[];
  seedSourceProfiles(data.profiles);
  syncConnectorProgressNotices(connectorItems);
  connectorSignature="";
  renderConnectorScheduler(data.scheduler);
  renderConnectorClassifier(data.classifier);
  renderConnectors(connectorItems);
  ensureConnectorProfiles();
}
const archiveChoices=[
  ["all","Archive everything","No admission LLM call. Automatic processing archives all discoveries; manual review still requires approval."],
  ["all_relevant","Archive all relevant documents","Includes relevant short-lived updates."],
  ["relevant_and_durable","Archive relevant material worth keeping long-term","Keep material with lasting reference value."],
  ["none","Never archive automatically","Explicit owner archival is still possible."]
];
const classifierDisabledNotice="Admission classifier is off for this collection. Items that need classification go to Staging. Enable it in Classifier settings.";
const rubricFields=[["research_interests","Research interests"],["relevance_boundaries","Relevance boundaries"],
  ["archival_criteria","Archival criteria"],["time_sensitivity_criteria","Time-sensitivity criteria"]];
const monitoringReasonLabel="Monitoring reason (used by classifier)";
const rubricHelp={research_interests:"Topics and questions that matter to this collection or source.",
  relevance_boundaries:"What to exclude, even if the author is otherwise useful.",
  archival_criteria:"What you would keep permanently for reference, independent of immediate actionability.",
  time_sensitivity_criteria:"What loses usefulness as it ages; describe typical hours, days or weeks and give examples."};
const exampleGroups=[["positive_examples","Positive examples"],["negative_examples","Negative examples"],
  ["borderline_examples","Borderline examples"]];
const basePolicy={admission:"review",archive:"all",delivery_enabled:true,classifier:
  Object.fromEntries([...rubricFields.map(([k])=>[k,""]),...exampleGroups.map(([k])=>[k,[]])])};
function collectionPolicy(){return connectorClassifier?.config?.defaults||basePolicy;}
// Preview unsaved defaults in editors only. Cards and actual intake always
// use committed policy. An author still saves null for an inherited field.
function collectionPolicyForEditor(){return {...collectionPolicy(),...readCollectionDraft?.()};}
function refreshInheritedEditors(){
  for(const editor of document.querySelectorAll("#connector-list .classifier-policy-editor,#connector-editor .classifier-policy-editor"))
    editor.dispatchEvent(new Event("policyrefresh"));
}
function legacySourcePolicy(value){
  return value==="auto_save"?{admission:"automatic",archive:"all"}:value?{admission:"review"}:{};
}
function resolveSourcePolicy(parent,override){
  const fields=Object.fromEntries(Object.entries(override||{}).filter(([k,v])=>k!=="classifier"&&v!=null));
  const addition=override?.classifier||{},rubric={...parent.classifier};
  for(const [key] of rubricFields)rubric[key]=[rubric[key],addition[key]].filter(v=>v?.trim()).join("\n\n");
  for(const [key] of exampleGroups)rubric[key]=[...(rubric[key]||[]),...(addition[key]||[])];
  return {...parent,...fields,classifier:rubric};
}
function editableConnectorDefinition(item){return item.pending_configuration?.definition||item.definition;}
function editableConnectorRevision(item){return item.pending_configuration?.revision??item.revision;}
function newestConnectorSnapshot(current,next){
  if(!current)return next;
  const before=editableConnectorRevision(current),after=editableConnectorRevision(next);
  return after>before||after===before&&next.revision>=current.revision?next:current;
}
function twitterSettingSpec(key){
  const spec=connectorKinds.find(model=>model.kind==="twitter")?.settings_schema?.properties?.[key];
  if(!spec)throw Error("Twitter settings schema is unavailable. Refresh Connectors.");
  return spec;
}
function twitterSetting(values,key){return values[key]??twitterSettingSpec(key).default;}
function hasConnectorOverrides(policy){
  return ["admission","archive","delivery_enabled"].some(key=>policy[key]!=null)||
    Object.values(policy.classifier||{}).some(value=>Array.isArray(value)?value.length>0:!!value?.trim());
}
function connectorOverrides(definition){return definition.policy??legacySourcePolicy(definition.admission_default);}
function priorityPolicy(parent,rules,priority){
  const archive=rules?.[priority];
  return archive?{...parent,archive}:parent;
}
function connectorPolicy(definition,parent=collectionPolicy(),source=null){
  const policy=resolveSourcePolicy(parent,connectorOverrides(definition));
  return source?priorityPolicy(policy,definition.archive_by_priority,source.research_priority||"standard"):policy;
}
function collectionInheritance(key){
  return collectionPolicyForEditor()[key]!==collectionPolicy()[key]?"unsaved collection default":"collection default";
}
function authorInheritance(override,key){
  return override?.[key]!=null?"connector default":collectionInheritance(key);
}
function policyLine(policy,{routing=true}={}){
  const parts=[policy.admission==="automatic"?"Automatic":"Review"];
  if(routing||policy.archive!=="none")parts.push(archiveChoices.find(([key])=>key===policy.archive)[1]);
  if(routing)parts.push(policy.delivery_enabled?"Delivery allowed":"No delivery");
  return parts.join(" · ");
}
function routingMode(policy){
  if(!policy||!archiveChoices.some(([key])=>key===policy.archive)||typeof policy.delivery_enabled!=="boolean")return null;
  return policy.archive==="none"?(policy.delivery_enabled?"forward-only":"neither"):
    policy.delivery_enabled?"archive-forward":"archive-only";
}
const routingLabels={
  "archive-only":["Archive only","Archival is permitted; forwarding is disabled."],
  "forward-only":["Forward only","Forwarding is permitted; automatic archival is disabled."],
  "archive-forward":["Archive & forward","Archival and forwarding are permitted, subject to admission and archival criteria."],
  "neither":["No archive or forwarding","Automatic archival and forwarding are both disabled."]
};
function routingBadge(parent,policy,mixed=false){
  const mode=routingMode(policy);
  if(!mode)return;
  const [label,help]=routingLabels[mode];
  const tag=badge(parent,mixed?"Mixed routing":label,"neutral");
  tag.classList.add("source-routing-badge");tag.dataset.routing=mixed?"mixed":mode;
  tag.title=mixed?"Feed default: "+label+". Author-specific routing policies differ.":help;
  return tag;
}
function classifierControl(parent,label,value,options={}){
  const wrap=append(parent,"label",label);
  wrap.className=options.type==="checkbox"?"classifier-check":"classifier-field";
  const input=append(wrap,options.choices?"select":options.area?"textarea":"input","");
  input.setAttribute("aria-label",label);
  if(options.choices)for(const [key,name] of options.choices)input.append(new Option(name,key));
  else if(options.type)input.type=options.type;
  if(options.type==="checkbox"){input.checked=!!value;wrap.prepend(input);}else input.value=String(value??"");
  if(options.area){input.rows=3;input.maxLength=options.maxLength||4096;DardaUI.fitTextarea(input);}
  if(options.type==="number"){input.step=options.step||"1";if(options.min!=null)input.min=options.min;if(options.max!=null)input.max=options.max;}
  if(options.required)input.required=true;
  return input;
}
function chooseClassificationExample(source,key,choose){
  const dialog=append(document.body,"dialog","");dialog.className="dashboard-dialog-wide";
  dialog.setAttribute("aria-label","Choose classification example");
  append(dialog,"h3","Choose classification example");
  const toolbar=append(dialog,"div","");toolbar.className="toolbar";
  const group=append(toolbar,"div","");group.className="toolbar";
  const search=append(toolbar,"form","");search.className="toolbar";
  const input=append(search,"input","");input.type="search";input.maxLength=200;input.placeholder="Search saved posts";input.setAttribute("aria-label","Search saved posts");
  clearableSearch(input);
  const submit=append(search,"button","Search");submit.type="submit";
  const results=append(dialog,"div","");results.className="classification-example-results";
  const status=append(dialog,"p","");status.className="muted";status.setAttribute("role","status");
  const more=button(dialog,"Load more",()=>load(next,true),"quiet");more.hidden=true;
  let state=key==="positive_examples"?"saved":key==="negative_examples"?"rejected":"inbox",next=null,epoch=0,appliedQuery="";
  const tabs=new Map();
  for(const [value,label] of [["saved","Saved"],["rejected","Rejected"],["filtered","Set aside"],["inbox","Inbox"]]){
    const tab=button(group,label,()=>{state=value;appliedQuery="";input.value="";return load(0);},"quiet");
    tabs.set(value,tab);
  }
  search.onsubmit=report(()=>{appliedQuery=input.value.trim();return load(0);});
  async function load(offset=0,appendPage=false){
    const request=++epoch;
    for(const [value,tab] of tabs)tab.setAttribute("aria-pressed",String(state===value));
    search.hidden=state!=="saved";more.hidden=true;more.disabled=true;
    if(!appendPage){results.replaceChildren();results.scrollTop=0;}
    status.textContent="Loading posts…";
    try{
      const data=await call("/api/v2/staging/examples?"+new URLSearchParams({...source,state,offset:String(offset),query:state==="saved"?appliedQuery:""}));
      if(!dialog.open||request!==epoch)return;
      for(const item of data.items){
        const row=append(results,"div","");row.className="rubric-example-choice";
        if(item.title&&state==="saved"&&!item.title.startsWith("Tweet by "))append(row,"strong",item.title);
        if(item.published_at)quietText(row,dateStamp(item.published_at));
        else if(item.rejected_at)quietText(row,dateStamp(item.rejected_at,"Rejected "));
        const content=append(row,"div","");content.className="classification-example-content";
        if(item.preview_nodes)renderSourceMarkdown(content,item.preview_nodes);
        else append(content,"p",item.excerpt).className="staged-tweet-text reading-text";
        if(item.truncated)quietText(row,"Truncated excerpt");
        button(row,"Use as example",()=>{
          try{
            choose({...item,excerpt:item.preview_nodes?content.innerText.trim().slice(0,2048):item.excerpt});
            dialog.close();
          }catch(error){status.textContent=actionFailure("Use post as classification example",error,{subject:{title:item.title||source.author},area:"Classifier settings"});}
        },"quiet");
      }
      next=data.next_offset??null;more.hidden=next===null;
      status.textContent=results.children.length?"":"No matching posts.";
    }catch(error){if(dialog.open&&request===epoch)status.textContent=actionFailure("Load classification examples",error,{subject:{title:source.author},area:"Classifier settings"});}
    finally{if(request===epoch)more.disabled=false;}
  }
  dialog.addEventListener("close",()=>{epoch++;dialog.remove();},{once:true});
  showDashboardDialog(dialog);void load();
}
function classifierPolicyEditor(parent,value,parentPolicy,{baseline=false,prefix="",exampleSource=null,
  inheritanceScope=collectionInheritance,onEffectiveArchive=null}={}){
  value=value||{};
  const panel=append(parent,"div","");panel.className="classifier-policy-editor";
  append(panel,"h4",baseline?"Collection defaults":prefix==="Account"?"Author policy":prefix==="Author"?"Feed author policy":prefix==="Feed"?"Feed policy":"Connector defaults");
  const fields=append(panel,"div","");fields.className="classifier-policy-fields";
  const controls=[];
  function pick(key,label,choices){
    const initial=value[key]??(baseline?parentPolicy()[key]:"");
    const input=classifierControl(fields,label,initial,{choices:baseline?choices:[["","Inherit"],...choices]});
    controls.push({key,input,choices});return input;
  }
  const admission=pick("admission",baseline?"Processing":prefix==="Default"?"Default processing":prefix==="Feed"?"Feed processing":"Author processing",[
    ["automatic","Automatic — apply policies"],["review","Manual approval"]]);
  help(admission,"Automatic applies archival and forwarding policies without waiting for review. Manual approval stages documents for your decision before archival or delivery. Inherit uses the parent policy.");
  const delivery=pick("delivery_enabled","Allow delivery",[["true","Yes"],["false","No"]]);
  help(delivery,"Authorize delivery to consumer subscriptions independently of archival. Manual approval still applies. Each consumer can narrow the authorized stream.");
  const archive=pick("archive","Archive policy",archiveChoices.map(([k,label])=>[k,label]));
  archive.parentElement.classList.add("classifier-archive-field");
  help(archive,"Choose what is worth saving permanently. Archive everything skips admission inference, including relevance and time-sensitivity labels. Never archive automatically still permits delivery and manual archival.");
  const description=quietText(panel,"");
  const classifierNotice=baseline?null:quietText(panel,classifierDisabledNotice);
  if(classifierNotice){classifierNotice.classList.add("warning-text");classifierNotice.setAttribute("role","status");}
  const rubric=value.classifier||{},editors=[];
  // A collection/connector can supply inherited criteria to a selective
  // child even when its own default bypasses classification.
  let sharedEditing=false;
  const sharedEdit=exampleSource?null:button(panel,"Edit shared criteria for selective overrides",()=>{
    sharedEditing=true;refresh();
  },"quiet");
  const criteria=document.createElement("div");criteria.className="classifier-criteria";
  const effectiveArchive=()=>archive.value||parentPolicy().archive;
  function syncCriteriaVisibility(){
    const archiveAll=effectiveArchive()==="all";
    onEffectiveArchive?.(effectiveArchive());
    if(!archiveAll)sharedEditing=false;
    criteria.hidden=archiveAll&&!sharedEditing;
    if(criteria.hidden)criteria.remove();
    else if(criteria.parentElement!==panel)panel.append(criteria);
    if(sharedEdit)sharedEdit.hidden=!criteria.hidden;
    for(const input of criteria.querySelectorAll('textarea[aria-label$=" excerpt"]'))input.required=!criteria.hidden;
  }
  archive.addEventListener("change",syncCriteriaVisibility);
  archive.addEventListener("input",syncCriteriaVisibility);
  syncCriteriaVisibility();
  append(criteria,"h5","Classification criteria");
  if(!baseline)quietText(criteria,prefix==="Account"?"Add author-specific criteria only when needed. The monitoring reason, collection and connector criteria and examples always apply.":exampleSource?"Add only author-specific guidance. Collection and connector criteria and examples always apply.":
    "Add only connector-specific guidance. Collection criteria and examples always apply.");
  for(const [key,fieldLabel] of rubricFields){
    // X authors already have a monitoring reason, so they need no second
    // research-interest input. RSS authors have no separate description.
    if(key==="research_interests"&&prefix==="Account")continue;
    const label=key==="research_interests"&&prefix==="Author"?monitoringReasonLabel:fieldLabel;
    const group=append(criteria,"div","");group.className="classifier-rubric-field";
    const header=append(group,"div","");header.className="row-heading";
    append(header,"strong",label);
    const input=append(group,"textarea","");input.rows=3;input.maxLength=4096;input.setAttribute("aria-label",label);
    input.value=rubric[key]??"";
    DardaUI.fitTextarea(input);
    help(input,rubricHelp[key]);header.title=rubricHelp[key];
    editors.push({key,read:()=>input.value});
  }
  const examples=append(criteria,"div","");examples.className="classifier-examples-section";
  append(examples,"h5","Classification examples");
  for(const [key,label] of exampleGroups){
    const group=append(examples,"div","");group.className="classifier-example-group";
    const header=append(group,"div","");header.className="row-heading";append(header,"strong",label);
    const body=append(group,"div","");body.className="classifier-examples";
    let entries=[];
    const readExamples=()=>entries.map(e=>e.read());
    function addExample(example={}){
      const row=append(body,"div","");row.className="classifier-example";
      const excerpt=classifierControl(row,label+" excerpt",example.excerpt||"",{area:true,maxLength:2048,required:true});
      excerpt.parentElement.classList.add("classifier-example-text");
      const select=(name,key,labels)=>classifierControl(row,name,example[key]||"",{choices:[["","Unspecified"],...labels.map(k=>[k,humanLabel(k)])]});
      const relevance=select("Expected relevance","relevance",["relevant","irrelevant","uncertain"]);
      const archival=select("Expected archival value","archival_value",["durable","ephemeral","uncertain"]);
      const time=select("Expected time sensitivity","time_sensitivity",["time_sensitive","not_time_sensitive","uncertain"]);
      const horizon=select("Expected horizon","horizon",["hours","days","weeks","unknown"]);
      help(horizon,"How long a time-sensitive example remains useful after publication. Choose unknown if no reasonable horizon can be determined.");
      const explanation=classifierControl(row,"Example explanation",example.explanation||"",{area:true,maxLength:512});
      explanation.parentElement.classList.add("classifier-example-text");
      function horizonState(){horizon.disabled=time.value!=="time_sensitive";if(horizon.disabled)horizon.value="";}
      time.onchange=horizonState;horizonState();
      const entry={row,read:()=>({excerpt:excerpt.value,relevance:relevance.value||null,
        archival_value:archival.value||null,time_sensitivity:time.value||null,
        horizon:horizon.disabled?null:horizon.value||null,explanation:explanation.value})};
      entries.push(entry);button(row,"Remove example",()=>{entries=entries.filter(x=>x!==entry);row.remove();},"quiet danger");
    }
    for(const example of rubric[key]||[])addExample(example);
    button(body,"Add example",()=>{if(entries.length>=12)throw Error("Maximum 12 examples per group.");addExample();});
    if(exampleSource){
      const browse=button(body,"Choose from posts",()=>{
        const source=exampleSource();
        if(!source.author.trim())throw Error("Enter an author first.");
        if(entries.length>=12)throw Error("Maximum 12 examples per group.");
        chooseClassificationExample(source,key,item=>{
          if(!body.isConnected||JSON.stringify(source)!==JSON.stringify(exampleSource()))throw Error("Author changed; reopen the example picker.");
          if(entries.length>=12)throw Error("Maximum 12 examples per group.");
          if(readExamples().some(example=>example.excerpt===item.excerpt))throw Error("This example is already included.");
          addExample({excerpt:item.excerpt,relevance:key==="positive_examples"?"relevant":key==="negative_examples"?"irrelevant":"uncertain"});
        });
      });
      help(browse,"Choose a saved, rejected, set-aside or inbox post from this exact author. The example is saved when you save the editor.");
    }
    editors.push({key,read:readExamples});
  }
  function refresh(){
    syncCriteriaVisibility();
    const inherited=parentPolicy();
    if(!baseline)for(const {key,input,choices} of controls)
      input.options[0].textContent="Inherit · "+(choices.find(([k])=>String(inherited[key])===k)?.[1]||String(inherited[key]))+
        " ("+inheritanceScope(key)+")";
    const selectedArchive=archive.value||inherited.archive;
    description.textContent=archiveChoices.find(([k])=>k===selectedArchive)?.[2]||"";
    if(classifierNotice)classifierNotice.hidden=selectedArchive==="all"||connectorClassifier?.config?.enabled!==false;
    syncCriteriaVisibility();
  }
  // A newly entered connector override also updates its author's inherited
  // labels. Ignore events from a removed provider editor.
  const refreshAttached=()=>{if(panel.isConnected)refresh();};
  panel.closest("form")?.addEventListener("input",refreshAttached);
  panel.closest("form")?.addEventListener("change",refreshAttached);
  panel.addEventListener("policyrefresh",refreshAttached);
  refresh();
  const readOperational=()=>({admission:admission.value||null,archive:archive.value||null,
    delivery_enabled:delivery.value===""?null:delivery.value==="true"});
  const read=()=>{
    const rubric=criteria.hidden?(baseline?JSON.parse(JSON.stringify(value.classifier||parentPolicy().classifier)):value.classifier?{...value.classifier}:null):Object.fromEntries(editors.map(e=>[e.key,e.read()]));
    // Previous author interests are editable in the monitoring reason;
    // saving the author leaves no duplicate field, even with hidden criteria.
    if(prefix==="Account"&&rubric)delete rubric.research_interests;
    return {...readOperational(),classifier:rubric};
  };
  read.operational=readOperational;
  return read;
}
function classificationCounts(parent,classification){
  const outcomes=classification?.outcomes||{};
  const labels={archive:"Archive",review:"Review",filter:"Set aside",delivery_pending:"Delivery pending"};
  const section=statSection(parent,"Classification decisions",{secondary:true});
  section.title="Policy and classifier decisions can include retries. Intake outcomes count processed items.";
  countsRow(section,Object.fromEntries(Object.keys(labels).map(key=>[key,outcomes[key]||0])),labels);
}
function admissionReason(code){
  return ({archive_all_bypasses_classifier:"Source policy was Archive everything",
    classifier_disabled:"Admission classifier was disabled for this collection",
    rubric_not_configured:"No research interests or monitoring reason configured",
    candidate_changed:"Item changed or left the Inbox",acquisition_in_progress:"Content acquisition still running",
    classification_eligibility_changed:"Item no longer eligible for this classification action",
    review_action_pending:"Another Staging action is pending for the item",
    source_policy_unavailable:"The monitored source’s current policy is unavailable",
    insufficient_evidence:"No verified text available for classification",
    classifier_text_limit:"Verified text, including any reply or quote, exceeds the classifier’s Document text limit",
    article_body_unavailable:"X Article body unavailable. Retry acquisition in Staging.",
    classifier_configuration_changed:"Classifier settings changed during processing. Retry with the current settings.",
    photo_only:"Picture-only X post · No model call",
    staged_input_unavailable:"Staged content could not be used for classification",
    explicit_staging:"Submitted directly to Staging for review",
    manual_approval:"Source policy requires manual approval",
    prior_review:"A previous manual review protects this item from automatic processing",
    waiting_for_consumer_full:"Waiting for consumer capacity is full. Check Consumers before retrying.",
    disposition_requires_review:"Automatic processing could not finish. Review this item in Staging."})[code]||humanLabel(code);
}
function renderConnectorClassifier(value){return preserveViewport(()=>renderConnectorClassifierContent(value));}
function renderConnectorClassifierContent(value){
  const revision=connectorClassifier?.revision;
  if(value&&(revision==null||value.revision>=revision))connectorClassifier=value;
  if(connectorClassifier?.revision!==revision)refreshInheritedEditors();
  const panel=field("connector-classifier");
  if(!connectorClassifier){panel.hidden=true;return;}
  if(classifierEditPanel?.isConnected)return;
  const hasConnectors=visibleConnectors().length>0,removalPending=connectorItems.length>0&&!hasConnectors;
  const signature=JSON.stringify([connectorClassifier,!!connectorEditPanel,hasConnectors,removalPending]);
  if(signature===classifierSignature&&!panel.hidden)return;
  classifierSignature=signature;panel.hidden=false;panel.replaceChildren();
  const config=connectorClassifier.config;
  const {header:heading,identity:title}=panelHeading(panel,"Admission classifier");
  const state=config.enabled?(hasConnectors?"Enabled":removalPending?"Removal pending":"Paused"):"Disabled";
  badge(title,state,state==="Enabled"?"good":"neutral");
  const edit=button(heading,"Classifier settings",()=>classifierEditor(panel));edit.dataset.scrollKey="classifier-settings";edit.disabled=!!connectorEditPanel;
  panelToggleState(edit,false,"Classifier settings","Close settings");
  quietText(panel,policyLine(config.defaults));
  if(config.enabled&&config.defaults.archive==="all")
    quietText(panel,"Sources that inherit Archive everything skip classification. Choose a different archive policy to classify them.");
  const usage=connectorClassifier.usage||{},last=connectorClassifier.last_run;
  const facts=[["Model",config.model],["Last run",last?dateStamp(last.started_at):"Never"],
    ["Requests today",formatNumber(usage.requests||0)+" / "+formatNumber(config.daily_requests)],
    ["Input / output tokens today",formatNumber(usage.input_tokens||0)+" / "+formatNumber(usage.output_tokens||0)]];
  if(config.daily_cost_usd!=null)facts.push(["Estimated budget cost","$"+Math.max(usage.reserved_cost||0,usage.reported_cost||0).toFixed(3)+" / $"+config.daily_cost_usd]);
  const usageFacts=connectorFacts(panel,facts);
  if(usage.budget_tokens!=null){
    const held=Math.max(0,usage.budget_tokens-(usage.input_tokens||0)-(usage.output_tokens||0));
    const budget=append(usageFacts.children[3].lastElementChild,"small","Budget: "+formatNumber(usage.budget_tokens)+" / "+formatNumber(config.daily_tokens));
    budget.className="classifier-budget-detail";
    budget.title="UTC day · Provider-reported usage for settled requests, plus "+formatNumber(held)+" tokens reserved for running or unreported requests. New calls must fit their estimated reservation within the remaining budget.";
    if(usage.budget_tokens>=config.daily_tokens)budget.classList.add("warning-text");
  }
  if(last?.error_code)quietText(panel,"Last classifier failure: "+humanLabel(last.error_code)).classList.add("warning-text");
  const reasons=Object.entries(connectorClassifier.reasons||{});
  if(!last&&reasons.length)
    quietText(panel,"Skipped classification · "+reasons.map(([reason,count])=>admissionReason(reason)+" ("+formatNumber(count)+")").join(" · "));
  classificationCounts(panel,connectorClassifier);
}
function classifierSection(form,title){
  const section=append(form,"section","");section.className="classifier-settings-section";
  append(section,"h4",title);
  const grid=append(section,"div","");grid.className="classifier-settings-grid";
  return grid;
}
const {choiceSlider,powersOfTwo}=DardaUI;
// Settings use the same compact byte notation, with binary units and exact
// byte values in the tooltip, accessibility text and serialized definition.
function compactByteLabel(value){
  const units=["B","K","M","G","T","P"];
  let i=0;
  while(value>=1024&&i<units.length-1){value/=1024;i++;}
  return value.toLocaleString(undefined,{maximumFractionDigits:i?1:0})+units[i];
}
function exactByteLabel(value){return value==null?"Server default":formatNumber(value)+" bytes";}
function byteSlider(parent,label,value,{min=1,max=Number.MAX_SAFE_INTEGER,optional=false,description=""}={}){
  const current=value??null;
  const choices=powersOfTwo(min,max).filter(n=>n===min||n===max||current==null
    ||n===current||compactByteLabel(n)!==compactByteLabel(current));
  const slider=choiceSlider(parent,label,optional?[null,...choices]:choices,current,
    v=>v==null?"Server default":compactByteLabel(v),exactByteLabel);
  if(description)help(slider.input,description);
  return slider;
}
function classifierTokenLabel(value){
  if(value>=1000000000)return (value/1000000000).toLocaleString(undefined,{maximumFractionDigits:1})+"B";
  if(value>=1000000)return (value/1000000).toLocaleString(undefined,{maximumFractionDigits:1})+"M";
  if(value>=1000)return (value/1000).toLocaleString(undefined,{maximumFractionDigits:1})+"k";
  return formatNumber(value);
}
function classifierTokenChoices(min,max,current){
  // Keep the exact stored value, but not a neighboring power of two that
  // would have the same or nearly the same compact label (1M vs 1,048,576).
  return powersOfTwo(min,max).filter(n=>n===min||n===max||n===current||Math.abs(n-current)/current>.05);
}
function appendClassifierModel(parent,value){
  // Reuse the same markup, suggestion cache, keyboard navigation and
  // reasoning selector as the established reindex model picker.
  const templates=[field("reindex-model-picker"),field("reindex-reasoning-field"),field("reindex-model-refresh").parentElement];
  for(const template of templates){
    const node=template.cloneNode(true);
    for(const el of [node,...node.querySelectorAll("*")]){
      for(const attr of ["id","for","aria-controls","aria-describedby","aria-activedescendant"]){
        if(el.hasAttribute(attr))el.setAttribute(attr,el.getAttribute(attr).replaceAll("reindex-","classifier-"));
      }
    }
    parent.append(node);
  }
  field("classifier-model-picker").querySelector("label").textContent="Classifier model";
  field("classifier-model-options").replaceChildren();
  field("classifier-model-refresh").disabled=false;
  initModelPicker("classifier");
  closeModelPicker(modelPickers.classifier);
  setModelSelection("classifier",value);
  updateModelCatalogHints();
  void loadCodexCatalog();
}
function classifierEditor(parent){
  const snapshot=connectorClassifier;
  if(!snapshot)throw Error("Classifier settings unavailable.");
  if(classifierEditPanel?.isConnected){
    if(classifierEditPanel.querySelector('[aria-busy="true"]'))return;
    return closeClassifierEditor();
  }
  const panel=append(parent,"div","");panel.className="connector-inline-editor";
  classifierEditPanel=panel;
  const launch=parent.querySelector('[data-scroll-key="classifier-settings"]');
  panelToggleState(launch,true,"Classifier settings","Close settings");
  append(panel,"h3","Collection admission classifier");
  const form=append(panel,"form","");form.className="classifier-settings-form";
  const config=snapshot.config;
  const model=classifierSection(form,"Model");
  const enabled=classifierControl(model,"Enable admission classifier",config.enabled,{type:"checkbox"});
  enabled.parentElement.classList.add("classifier-wide");
  enabled.title="Enabling sends permitted document text to the selected model provider.";
  appendClassifierModel(model,config.model);
  const limits=classifierSection(form,"Inference limits"),daily=classifierSection(form,"Daily budget");
  const numeric={};
  const budgetSliders={};
  for(const [key,label,min,max,display,host] of [
    ["batch_size","Items per batch",1,32,formatNumber,limits],
    ["max_item_bytes","Document text limit",512,65536,compactByteLabel,limits],
    ["max_input_tokens","Input tokens per batch",2048,1048576,classifierTokenLabel,limits],
    ["max_output_tokens","Output tokens per batch",1024,65536,classifierTokenLabel,limits],
    ["daily_requests","Requests per day",1,100000,formatNumber,daily],
    ["daily_tokens","Tokens per day",1024,1000000000,classifierTokenLabel,daily]
  ]){
    const isToken=display===classifierTokenLabel,choices=isToken?
      classifierTokenChoices(min,max,config[key]):powersOfTwo(min,max);
    const slider=display===compactByteLabel?byteSlider(host,label,config[key],{min,max}):
      choiceSlider(host,label,choices,config[key],display,isToken?v=>formatNumber(v)+" tokens":null);
    numeric[key]=slider.read;budgetSliders[key]=slider;
  }
  const estimates={},creditMeters={};
  for(const key of ["max_input_tokens","max_output_tokens","daily_tokens"]){
    const node=append(budgetSliders[key].input.parentElement,"span","");node.className="token-credit-estimate";
    node.setAttribute("aria-live","polite");estimates[key]=node;
    const bar=append(budgetSliders[key].input.parentElement,"progress","");bar.className="token-credit-meter";bar.value=0;
    bar.setAttribute("aria-label","Estimated share of weekly credits");creditMeters[key]=bar;
  }
  const creditHint=quietText(daily,"");
  creditHint.classList.add("classifier-wide");
  const refreshCredits=()=>{
    const modelId=field("classifier-model").value.trim(),model=modelId.split("@")[0].replace(/^codex:/,"");
    const rates=modelId.startsWith("codex:")?({
      "gpt-6.2-sol":[50,2.5,250],"gpt-6.1-terra":[25,1.25,125],"gpt-6-luna":[2.5,0.25,12.5]
    })[model]:null;
    const {plan,credits:quota}=gptSubscription();
    creditHint.textContent=gptPlans[plan].label+" · "+(quota?
      formatNumber(quota)+" estimated credits/week":"weekly allowance unknown")+
      ". Bounds assume no input caching; actual usage varies. Change estimate in Settings.";
    const format=credits=>credits.toLocaleString(undefined,{maximumFractionDigits:3})+" credits"+
      (quota?" · "+(100*credits/quota).toLocaleString(undefined,{maximumFractionDigits:3})+"% of weekly allowance":"");
    if(!rates){for(const node of Object.values(estimates))node.textContent="No estimate for this model.";for(const bar of Object.values(creditMeters))bar.hidden=true;return;}
    for(const bar of Object.values(creditMeters)){bar.hidden=!quota;if(quota)bar.max=quota;}
    const [input,cached,output]=rates,ins=numeric.max_input_tokens(),outs=numeric.max_output_tokens(),calls=numeric.daily_requests();
    const dailyTokens=Math.min(numeric.daily_tokens(),calls*(ins+outs));
    const maxOutput=Math.min(dailyTokens,calls*outs);
    const maxInput=dailyTokens-maxOutput;
    estimates.max_input_tokens.textContent=format(ins*input/1e6)+" per batch ("+format(ins*cached/1e6)+" if fully cached)";
    estimates.max_output_tokens.textContent=format(outs*output/1e6)+" per batch";
    estimates.daily_tokens.textContent="Up to "+format((maxInput*input+maxOutput*output)/1e6)+" per day";
    creditMeters.max_input_tokens.value=ins*input/1e6;
    creditMeters.max_output_tokens.value=outs*output/1e6;
    creditMeters.daily_tokens.value=(maxInput*input+maxOutput*output)/1e6;
  };
  form.addEventListener("input",refreshCredits);form.addEventListener("change",refreshCredits);form.addEventListener("subscriptionchange",refreshCredits);refreshCredits();
  const cap=choiceSlider(daily,"Estimated daily cost limit",[null,...powersOfTwo(1/64,10000)],config.daily_cost_usd,
    v=>v==null?"Off":"$"+v.toLocaleString(undefined,{maximumFractionDigits:6}));
  numeric.daily_cost_usd=cap.read;
  const priceFields=append(daily,"div","");priceFields.className="classifier-price-fields classifier-wide";
  for(const [key,label] of [["input_usd_per_million","Input USD / million tokens"],["output_usd_per_million","Output USD / million tokens"]]){
    const input=classifierControl(priceFields,label,config[key],{type:"number",min:0,max:10000,step:"any"});
    numeric[key]=()=>input.value===""?null:Number(input.value);
  }
  const updateCost=()=>{
    priceFields.hidden=cap.read()==null;
    for(const input of priceFields.querySelectorAll("input"))input.required=cap.read()!=null;
  };
  cap.input.addEventListener("input",updateCost);updateCost();
  const thresholdGrid=classifierSection(form,"Confidence thresholds");
  const thresholds={};
  for(const [key,label] of [["relevance_positive","Relevant"],["relevance_negative","Irrelevant"],
    ["archival","Archival value"],["time_sensitivity","Time sensitivity"]]){
    thresholds[key]=choiceSlider(thresholdGrid,label,Array.from({length:101},(_,i)=>i/100),
      config.thresholds[key],v=>(v*100).toLocaleString(undefined,{maximumFractionDigits:4})+"%").read;
  }
  const retentionGrid=classifierSection(form,"Audit and feedback");
  const recentFeedback=classifierControl(retentionGrid,"Use recent review feedback",config.use_recent_feedback??true,{type:"checkbox"});
  recentFeedback.parentElement.title="Add a few same-author manual corrections and discarded uncertain posts as weak examples. Does not retrain the model or change the rubric.";
  const auditDays=classifierControl(retentionGrid,"Keep audit entries (days)",config.audit_retention_days??14,
    {type:"number",min:1,max:365,required:true});
  auditDays.parentElement.title="How long the classifier audit retains excerpts and reasons. Does not change staging recovery, delivery expiry or library retention.";
  numeric.audit_retention_days=()=>Number(auditDays.value);
  const history=choiceSlider(retentionGrid,"Inbox runs to keep",Array.from({length:20},(_,i)=>i+1),
    config.inbox_history_runs??5,formatNumber);
  history.input.title="Keep results from the most recent classification and reclassification runs in this collection. Reducing this limit removes older runs when you save.";
  numeric.inbox_history_runs=history.read;
  const readPolicy=classifierPolicyEditor(form,config.defaults,()=>basePolicy,{baseline:true});
  readCollectionDraft=readPolicy.operational;
  const previewDefaults=event=>{
    if(event.target.matches(".classifier-policy-fields select"))refreshInheritedEditors();
  };
  form.addEventListener("input",previewDefaults);
  form.addEventListener("change",previewDefaults);
  refreshInheritedEditors();
  const actions=append(form,"div","");actions.className="toolbar";
  const save=append(actions,"button","Save classifier settings");save.type="submit";save.className="primary";
  const cancel=button(actions,"Cancel",closeClassifierEditor);
  form.onsubmit=report(async()=>{
    if(save.disabled)return;
    const updated={...config,enabled:enabled.checked,allow_hosted:enabled.checked,model:modelSelection("classifier"),
      use_recent_feedback:recentFeedback.checked,
      ...Object.fromEntries(Object.entries(numeric).map(([k,read])=>[k,read()])),
      thresholds:Object.fromEntries(Object.entries(thresholds).map(([k,read])=>[k,read()])),defaults:readPolicy()};
    save.disabled=cancel.disabled=launch.disabled=true;form.setAttribute("aria-busy","true");
    try{
      const committed=await call("/api/v2/connectors/classifier",{revision:snapshot.revision,config:updated});
      ++connectorStatusLoad; // invalidate a pre-commit status response
      renderConnectorClassifier(committed);
      try{await refreshConnectors();}catch{/* confirmed settings are already available */}
      closeClassifierEditor();announce("Classifier settings saved.");
    }finally{save.disabled=cancel.disabled=launch.disabled=false;form.removeAttribute("aria-busy");}
  });
}
function closeClassifierEditor(){
  const panel=classifierEditPanel;
  return preserveViewport(()=>{
  classifierEditPanel=null;readCollectionDraft=null;
  refreshInheritedEditors();
  if(modelPickers.classifier&&panel?.contains(modelPickers.classifier.container)){
    pickerControls.remove("classifier");
  }
  panel?.remove();classifierSignature="";connectorSignature="";
  renderConnectorClassifier(connectorClassifier);
  renderConnectors(connectorItems,true);
  },{closing:panel,returnTo:'[data-scroll-key="classifier-settings"]'});
}
function connectorProviderName(kind){
  return ({twitter:"X / Twitter",youtube:"YouTube",rss:"RSS",substack:"Substack",pubmed:"PubMed",reddit:"Reddit"})[kind]||humanLabel(kind);
}
// Tabs are a presentation-only projection over the same live connector cards.
function connectorTabKey(){return "docsrc-connector-tab:"+undoScope();}
function configuredConnectorTabs(items=connectorItems,local=true){
  const configured=new Set((local?visibleConnectors(items):items).map(item=>item.definition.kind));
  const kinds=["twitter","youtube","rss","substack","pubmed","reddit"].filter(kind=>configured.delete(kind));
  return ["overview",...kinds,...[...configured].sort()];
}
function applyConnectorTab(){
  const overview=field("connector-overview"),list=field("connector-list");
  overview.hidden=activeConnectorTab!=="overview";list.hidden=activeConnectorTab==="overview";
  const creation=field("connector-editor");
  if(connectorEditPanel===creation)
    creation.hidden=creation.dataset.connectorDraftTab!==activeConnectorTab;
  for(const control of field("connector-tabs").querySelectorAll("[data-connector-tab]")){
    const selected=control.dataset.connectorTab===activeConnectorTab;
    control.setAttribute("aria-selected",String(selected));control.tabIndex=selected?0:-1;
  }
  if(!list.hidden)list.setAttribute("aria-labelledby","connector-tab-"+activeConnectorTab);
  for(const card of list.querySelectorAll(":scope > .connector-group"))
    card.hidden=card.dataset.connectorKind!==activeConnectorTab||undoPending("connector:"+card.dataset.generation);
  if(!overview.hidden&&!document.hidden)void refreshConnectorActivity();
}
function selectConnectorTab(kind,{scroll=true,navigate=true}={}){
  if(!configuredConnectorTabs().includes(kind))throw Error("This connector is no longer configured.");
  if(kind===activeConnectorTab)return;
  if(kind!=="overview"){
    const editor=connectorEditPanel?.isConnected?connectorEditPanel.closest(".connector-group"):null;
    // Overview and its classifier draft are independent of provider forms.
    // Keep both drafts live; avoid hiding an open editor on another provider.
    if(editor&&editor.dataset.connectorKind!==kind||
        [...authorDrafts.values()].some(draft=>draft.panel.closest(".connector-group")?.dataset.connectorKind!==kind))
      throw Error("Save or cancel the open settings before switching connectors.");
  }
  activeConnectorTab=kind;
  try{localStorage.setItem(connectorTabKey(),kind);}catch{/* Private browsing may disable storage. */}
  applyConnectorTab();
  ensureConnectorProfiles();
  closeConnectorFinder();
  updateConnectorCreate();
  if(navigate&&activePage==="connectors-page")rememberNavigation();
  if(scroll)window.scrollTo({top:0,behavior:"auto"});
}
function renderConnectorNavigation(){
  const scope=undoScope(),kinds=configuredConnectorTabs(),tabs=field("connector-tabs");
  if(connectorTabScope!==scope){
    connectorTabScope=scope;activeConnectorTab="overview";
    try{activeConnectorTab=localStorage.getItem(connectorTabKey())||"overview";}catch{}
  }
  if(!kinds.includes(activeConnectorTab)){
    activeConnectorTab="overview";
    try{localStorage.setItem(connectorTabKey(),activeConnectorTab);}catch{}
  }
  const signature=JSON.stringify(kinds);
  if(tabs.dataset.signature!==signature){
    const focused=tabs.contains(document.activeElement);
    tabs.dataset.signature=signature;tabs.replaceChildren();
    for(const kind of kinds){
      const control=button(tabs,kind==="overview"?"Overview":connectorProviderName(kind),()=>visitDashboardView(()=>selectConnectorTab(kind)));
      control.id="connector-tab-"+kind;control.dataset.connectorTab=kind;
      control.setAttribute("role","tab");control.setAttribute("aria-controls",kind==="overview"?"connector-overview":"connector-list");
      if(kind!=="overview")control.prepend(connectorProviderIcon(kind));
    }
    if(focused)tabs.querySelector('[data-connector-tab="'+activeConnectorTab+'"]')?.focus({preventScroll:true});
  }
  field("connector-navigation").hidden=false;
  field("connector-source-finder").disabled=!visibleConnectors().length;
  applyConnectorTab();
  if(activePage==="connectors-page")rememberNavigation("replace");
  if(!field("connector-source-options").hidden)renderConnectorFinder();
}
field("connector-tabs").onkeydown=event=>{
  if(!["ArrowLeft","ArrowRight","Home","End"].includes(event.key))return;
  const kinds=configuredConnectorTabs(),index=kinds.indexOf(activeConnectorTab);
  const next=event.key==="Home"?0:event.key==="End"?kinds.length-1:
    (index+(event.key==="ArrowRight"?1:-1)+kinds.length)%kinds.length;
  event.preventDefault();
  void report(()=>visitDashboardView(()=>{
    selectConnectorTab(kinds[next]);
    field("connector-tab-"+kinds[next]).focus({preventScroll:true});
  }))(event);
};
// Account for sticky controls that wrap or disappear as the viewport changes.
const dashboardNavigationResize=new ResizeObserver(()=>{
  const top=getComputedStyle(dashboardTopbar).position==="sticky"?dashboardTopbar.offsetHeight:0;
  field("app").style.setProperty("--dashboard-header-height",top+"px");
  field("library-page").style.setProperty("--library-bulk-height",field("library-bulk").offsetHeight+"px");
  field("staging-page").style.setProperty("--staging-bulk-height",field("bulk").offsetHeight+"px");
  alignNotificationDock();
  for(const [pageId,navId] of [["connectors-page","connector-navigation"],["index-page","index-navigation"]]){
    const page=field(pageId),nav=field(navId);
    page.style.setProperty("--connector-sticky-top",top+"px");
    page.style.setProperty("--connector-nav-height",nav.offsetHeight+"px");
  }
});
for(const node of [dashboardTopbar,field("connector-navigation"),field("index-navigation"),field("library-bulk"),field("bulk"),field("lan-warning")])
  dashboardNavigationResize.observe(node);

// Native Tab scrolling can leave an already in-view control behind a sticky
// bar. Correct it after Tab without moving the page during focus restoration.
field("dashboard-content").addEventListener("keydown",event=>{
  if(event.key!=="Tab"||event.defaultPrevented)return;
  const previous=document.activeElement;
  requestAnimationFrame(()=>{
    const target=document.activeElement;
    if(target===previous||!target?.matches("#dashboard-content :focus-visible")||target.closest("dialog"))return;
    const {top,bottom}=target.getBoundingClientRect(),style=getComputedStyle(target);
    const inset=parseFloat(style.scrollMarginBlockStart);
    if(top<inset||bottom>window.innerHeight-parseFloat(style.scrollMarginBlockEnd)){
      // Older Chromium considers the field visible even when sticky tabs cover it.
      target.scrollIntoView({block:top<inset&&target.closest("[data-index-view]")?"start":"nearest",inline:"nearest",behavior:"instant"});
    }
    if(target.closest("[data-index-view]")){
      // A resize can wrap the tabs after the first frame. Use the rendered edge.
      requestAnimationFrame(()=>{
        if(document.activeElement!==target)return;
        const delta=target.getBoundingClientRect().top-visibleViewportTop();
        if(delta<0)window.scrollBy({top:Math.floor(delta),behavior:"instant"});
      });
    }
  });
});

function updateConnectorCreate(){
  const create=field("connector-new");
  const available=connectorKinds.some(kind=>!connectorItems.some(item=>item.definition.kind===kind.kind));
  const expanded=connectorEditPanel===field("connector-editor");
  panelToggleState(create,expanded&&!connectorEditPanel.hidden,
    expanded&&connectorEditPanel.hidden?"Resume new connector":"New connector","Close new connector");
  create.disabled=expanded?!!connectorEditPanel.querySelector('[aria-busy="true"]'):!available||!!connectorEditPanel||authorDrafts.size>0;
  create.title=available||expanded?"":"All supported connector types are already configured for this collection.";
}
function sourceLadder(parent,item,source,archive,fallback){
  const list=append(parent,"ol","");
  list.className="progress-ladder poll-steps source-steps";
  list.setAttribute("aria-label",archive?"Archive progress":"Poll progress");
  list.dataset.generation=item.generation;
  list.dataset.source=source?.author_url||"";
  list.dataset.operation=archive?"archive":"poll";
  list.fallbackStep=fallback;
  const viewport=archive?list:parent;
  viewport.tabIndex=0;
  viewport.dataset.ladder=JSON.stringify([item.generation,list.dataset.source,list.dataset.operation]);
}
function connectorProgress(parent,item,source,progress,running,pending=false){
  const status=append(parent,"div","");status.setAttribute("role","status");status.className="connector-progress";
  const batch=progress?.total!=null;
  const idle=!progress&&!running&&!pending;
  sourceLadder(status,item,source,false,idle?{
    key:"idle",at:source?.last_attempt||item.status_at,tone:"neutral",
    label:source?.last_attempt?"Last attempt":"Idle",detail:source?.enabled===false||!item.enabled?"Paused":"No poll in progress."
  }:{
    key:batch?"intake":"discovery",at:item.status_at||new Date().toISOString(),tone:running?"info":pending?"warn":"neutral",
    label:batch?(running?"Processing":"Current batch"):"Discovery",
    detail:batch?progress.completed+" of "+progress.total+" processed":
      running?"Retrieving provider page…":pending?"Pending batch requires attention":"Preparing poll…"
  });
  if(source)createRunHistory(parent,true).dataset.historyKey=status.dataset.ladder;
  if(batch){
    countsRow(status,progress.counts,connectorCountLabels);
    if(!running&&progress.pending_items?.length){
      const details=append(status,"section","");details.className="connector-window-summary";
      details.dataset.scrollKey="connector-pending:"+parent.closest("[data-undo-key]")?.dataset.undoKey;
      append(details,"h5","Uploads awaiting intake ("+progress.pending_items.length+")");
      const list=append(details,"ul","");
      for(const item of progress.pending_items)link(append(list,"li",""),item.title,item.url);
    }
  }
}
function connectorDateRange(begin,end){
  const a=new Date(begin),b=new Date(end);
  return absoluteDate(begin)+" – "+(a.toDateString()===b.toDateString()?
    b.toLocaleTimeString(undefined,{hour:"numeric",minute:"2-digit"}):absoluteDate(end));
}

function captionQueueSummary(queue,delaySeconds,now){
  if(!queue?.length)return "";
  const counts=queue.reduce((totals,upload)=>{
    const key=upload.reason==="initial_delay"&&Date.parse(upload.eligible_at)<=now?"initial_ready":upload.reason;
    totals[key]=(totals[key]||0)+1;return totals;
  },{});
  const delay=formatNumber(Math.round((delaySeconds??108000)/3600*100)/100)+" h";
  const reasons=[
    [counts.initial_delay,"awaiting first retrieval ("+delay+" initial delay)"],
    [counts.initial_ready,"ready for first retrieval"],
    [counts.captions,"without matching captions at last check"],
    [counts.replay,"awaiting a completed replay"]
  ].filter(([n])=>n>0).map(([n,label])=>formatNumber(n)+" "+label);
  const ready=queue.filter(upload=>Date.parse(upload.eligible_at)<=now).length;
  const earliest=Math.min(...queue.map(upload=>Date.parse(upload.eligible_at)));
  return reasons.join(" · ")+" · "+(ready?formatNumber(ready)+" eligible now":"Eligible from "+shortDate(new Date(earliest)));
}
function connectorCaptionQueue(parent,source,item){
  const queue=source.caption_queue;
  if(!source.pending_captions)return;
  const now=connectorNow(item),delay=item.definition.settings.caption_delay_seconds;
  const details=append(parent,"section","");details.className="connector-window-summary connector-caption-queue";
  details.dataset.scrollKey="connector-captions:"+parent.dataset.undoKey;
  const heading=append(details,"h5","");
  append(heading,"span","Caption retrieval").className="window-title";
  const missing=source.pending_captions-(queue?.length||0);
  const overview=[captionQueueSummary(queue,delay,now),missing>0?formatNumber(missing)+" without queue details":""].filter(Boolean).join(" · ");
  append(heading,"span",overview).className="window-overview";
  const content=append(details,"div","");content.className="window-details";
  quietText(content,"Poll now respects these times. Eligible uploads are attempted on the next poll.");
  const list=append(content,"ul","");list.className="connector-caption-items";
  for(const upload of queue||[]){
    const row=append(list,"li","");
    link(row,upload.title,upload.url);
    const reason=upload.reason==="initial_delay"?"First retrieval":upload.reason==="replay"?"Waiting for completed replay":"No matching captions at last check";
    const eligible=Date.parse(upload.eligible_at)<=now?"Eligible now":"Eligible from "+shortDate(upload.eligible_at);
    append(row,"span",reason+(upload.attempts?" · "+formatNumber(upload.attempts)+" prior check"+(upload.attempts===1?"":"s"):"")+" · "+eligible).className="muted";
  }
}
// A date frontier measures how far pagination has reached. Sparse days,
// filtered posts and gaps make a post-completeness percentage unknowable.
// Only query the open inspector. Its dialog survives card refreshes, including
// refreshes where an open editor temporarily holds the rest of the card still.
function syncAuthorTimeline(items){
  const host=field("connector-list").querySelector("dialog.source-inspector[open] .x-timeline-body");
  if(!host)return;
  const panel=host.closest("dialog");
  const item=items.find(i=>i.generation===panel.parentElement.dataset.generation);
  const source=item?.authors?.find(a=>a.author_url===panel.locator);
  if(!source)return;
  const scope=undoScope();
  const query=new URLSearchParams({generation:item.generation,source_ref:source.source_ref,
    started_at:source.monitoring_started_at}).toString();
  if(panel.timeline?.query!==query||panel.timeline.scope!==scope)panel.timeline={query,scope};
  const cache=panel.timeline;
  Object.assign(cache,{host,item,source});
  if(panel.classList.contains("inspection-sheet"))syncAuthorActivity(panel,item,source);
  const job=source.archive;
  const receipt=panel.querySelector(".source-archive .archive-receipt");
  if(receipt)archiveReceipt(receipt,item,source);
  const key=JSON.stringify([source.last_success,source.window_begin,source.live_checked_at,source.window_summary?.pages,
    source.verify_since,source.freshness?.catchup?.gap_end,source.freshness?.catchup?.pages,
    source.history_retry?.reached_at,job?.revision,job?.status,job?.job_id,
    job?.pages,job?.queued_pages,job?.oldest_at,job?.searched_to,job?.recovery_history?.[0]?.finished_at,source.acceptance?.saved_only,
    source.acceptance?.saved_and_forwarded,source.intake_totals?.saved]);
  renderAuthorTimeline(host,item,source,cache.data,cache.error);
  if(cache.loading||Date.now()<cache.after||cache.key===key&&Date.now()<cache.expires)return;
  cache.loading=true;
  cache.after=Date.now()+1500;
  call("/api/v2/connectors/twitter/timeline?"+query).then(data=>{
    cache.data=data;
    cache.error=false;
    cache.key=key;
    cache.expires=Date.now()+30000;
  }).catch(()=>{
    cache.error=true;
    cache.after=Date.now()+12000;
  }).finally(()=>{
    cache.loading=false;
    if(!panel.open||!cache.host.isConnected||panel.timeline!==cache||scope!==undoScope()||sessionSuspended)return;
    preserveViewport(()=>renderAuthorTimeline(cache.host,cache.item,cache.source,cache.data,cache.error));
  });
}
function timelineProvider(id){
  return id==="twexapi"?"TwexAPI":id==="twitter"||id==="fxtwitter"?"FxTwitter":"";
}
function timelineActivity(parent,item,source,data){
  const job=source.archive;
  const active=(item.live_polls||[]).filter(run=>!run.outcome&&requestMember(item,run)===source&&
    (run.origin!=="archive"||job?.status==="running"&&
      (!job.last_control||Date.parse(run.started_at)>=Date.parse(job.last_control.at))));
  const lanes=append(parent,"div","");
  lanes.className="xt-lanes";lanes.dataset.readingKey="activity";
  for(const archive of [false,true]){
    const lane=append(lanes,"div","");
    const runs=active.filter(run=>(run.origin==="archive")===archive);
    const blocked=archive?(job?archiveLoopStopped(job):source.history_retry?.replay_pause):source.protected||source.error_code;
    const paused=!item.enabled||(!archive&&!source.enabled);
    let status;
    if(runs.length)status="Working";
    else if(archive&&source.protected&&job?.status==="running")status="On hold · protected";
    else if(archive)status=blocked?"Paused · "+(blocked==="empty_pages"?"stalled on empty pages":archiveLoopReason(blocked)):job?archiveSummary(item,source):
      source.history_retry?"Backfill pending":"Not started";
    else status=source.protected?"Protected":paused?"Paused":data?.empty_retry?"Empty page · retry pending":
      source.error_code?"Waiting to retry":source.window_begin?"Window in progress":"Idle";
    const title=append(lane,"strong",(archive?job?.recovery?"Date recovery":"Archive ↑":"Live ↓")+" · "+status);
    if(blocked&&!runs.length)title.className="warning-text";
    for(const run of runs){
      const step=livePollView(item,run).rows.at(-1);
      append(lane,"small",[run.page?"Page "+run.page:"",step?.label,typeof step?.detail==="string"&&step.detail].filter(Boolean).join(" · "));
    }
    if(archive&&job){
      if(job.search_buffer){
        append(lane,"small",archiveBufferStatus(job));
        if(runs.length&&job.wait?.endpoint==="lookup")append(lane,"small",archiveProgressStatus(item,job));
      }
      const frontier=job.searched_to||job.oldest_at||job.resumed_from;
      append(lane,"small",[frontier?"Reached "+absoluteDate(frontier):"No processing date yet",plural(job.pages||0,"page"),
        !job.search_buffer&&job.queued_pages?job.queued_pages+" buffered":"",job.pending?job.pending+" pending":""].filter(Boolean).join(" · "));
      const when=job.status==="paused"?job.paused_at:job.status==="cancelled"?job.last_control?.at||job.due_at:
        latestArchiveEvent(job)||data?.last_step;
      if(when)append(lane,"small",(job.status==="paused"?(job.last_control?.action==="archive_restore"?"Previous pause ":"Paused "):
        job.status==="cancelled"?"Cancelled ":"Updated ")+exactDateFormat.format(new Date(when)));
    }else if(!archive){
      if(source.window_begin&&source.window_end)
        append(lane,"small","Open window · "+connectorDateRange(source.window_begin,source.window_end));
      append(lane,"small",source.live_checked_at?dateStamp(source.live_checked_at,"Last head check "):"No completed live check");
      if(!runs.length&&!paused&&!source.protected&&source.live_due_at)
        append(lane,"small",dateStamp(source.live_due_at,"Next poll "));
    }
    if(!data)continue;
    const positions=data.cursors.filter(c=>archive!==["Live","Gap check","TwexAPI catch-up"].includes(c.role));
    for(const c of positions){
      const state=c.role==="Paused archive"||c.role==="Parked"||c.role==="Backfill"&&job?"parked":
        c.role==="Buffer tail"?"buffered":archive&&job?.can_restore?"retained":blocked?"on hold":runs.length?"in use":"saved";
      const line=append(lane,"small",[c.role+" cursor",timelineProvider(c.backend),"#"+c.id,state,
        c.at?"near "+absoluteDate(c.at):"date unknown"].join(" · "));
      line.className="xt-cursor";
    }
    if(!positions.length&&(!archive||job))
      append(lane,"small",archive?"No saved continuation":[timelineProvider(source.effective_backend),
        data.empty_retry?"Newest page retry pending":"No saved cursor · starts at newest"].filter(Boolean).join(" · "));
  }
}
function reviewTimelineRange(item,source,segment,label,recheck){
  const desired=editableConnectorDefinition(item).settings?.accounts?.find(a=>sameWatchMember("twitter",a,source));
  const job=source.archive;
  const blocked=source.protected?"This account is protected.":
    !desired?"This author is no longer configured.":
    !twexReady?"Add a TwexAPI key in Settings → Credentials to start a search.":
    archiveControlsBusy.has(item.generation+":"+source.author_url)?"An archive change is pending. Reopen after it completes.":
    job?.recovery&&["paused","running"].includes(job.status)?"Finish or cancel the existing date recovery first.":
    job?.status==="running"?"Pause the archive and reopen this interval to start a separate search.":"";
  confirmArchive(item,source,desired,true,false,{begin:segment.begin,end:segment.end,label,recheck,blocked});
}
function renderAuthorTimeline(host,item,source,data,error=false){
  const content=document.createDocumentFragment();
  const sheet=host.closest(".inspection-sheet");
  if(sheet){
    const latest=sheet.querySelector(".author-latest-saved");
    const published=data?.latest_saved_published_at;
    latest.replaceChildren(published?dateStamp(published,"Latest saved "):error?"Latest saved unavailable":data?"Latest saved —":"Latest saved …");
    latest.title="Newest saved post by publication date"+(published?" · "+exactDateFormat.format(new Date(published)):"");
    latest.setAttribute("aria-label",latest.title);
    const diagnostics=sheet.querySelector(".author-positions");
    diagnostics.replaceChildren();
    timelineActivity(diagnostics,item,source,data);
  }else{
    append(content,"h4","Timeline").dataset.readingKey="timeline";
    timelineActivity(content,item,source,data);
  }
  if(error||!data)quietText(content,error?"Timeline details unavailable. Retrying…":"Loading coverage and cursors…");
  if(data){
    const job=source.archive;
    const confirmed=sourceJoinedAt(item,source);
    const estimated=job?.join_estimated&&!job.options?.joined_at&&(!confirmed||job.search&&
      Date.parse(job.search.begin)===Date.parse(job.account_joined));
    const joined=estimated?job.account_joined:confirmed;
    const full=job&&!job.options?.begin&&(!job.dated||job.search)&&!job.recovery||data.full_history;
    const labels={earlier:full?"Start of full archive":"Before monitoring",unexplored:"Unexplored",gap:"Unconfirmed gap",recovered:"Manual recovery",
      catchup:"Open gap · TwexAPI catch-up",verified:"Live verification",inferred:"Live monitoring",
      backfill:"Backfill",archive:"Archive",unverified:"Unverified interval",live:"Live monitoring",checking:"Open live window",pending:"Since last check"};
    const evidenceLabels={
      inferred:["Inferred","Only the last completed checkpoint survives for this period."],
      unknown:["Provider unknown","A scan was recorded, but the retained data cannot identify a single provider for these dates."],
      fxtwitter:["FxTwitter only","FxTwitter scanned this interval. No completed TwexAPI check is recorded."],
      twexapi:["TwexAPI verified","TwexAPI checked these dates. The provider may still have omitted posts."]};
    const day=new Intl.DateTimeFormat(undefined,{dateStyle:"medium"});
    const clock=new Intl.DateTimeFormat(undefined,{timeStyle:"medium"});
    const total=data.segments.reduce((sum,s)=>sum+s.posts,0);
    const totals=plural(total,"local post")+" · "+day.resolvedOptions().timeZone;
    if(sheet)pollText(sheet.querySelector(".author-total"),totals);
    else{
      const meta=append(content,"div","");
      meta.className="xt-heading";meta.dataset.readingKey="dates";
      append(meta,"strong","Post dates · oldest to newest");
      append(meta,"span",totals);
    }
    const flow=append(content,"ol","");
    flow.className="xt-flow";
    for(const segment of data.segments){
      const {begin,end,kind,posts}=segment;
      const first=!begin&&joined&&Date.parse(joined)<Date.parse(end);
      const from=first?joined:begin;
      const line=append(flow,"li","");
      line.dataset.kind=kind;
      line.dataset.readingKey="date:"+(begin||"start");
      const stamp=append(line,"div",from?day.format(new Date(from)):"Date unknown");
      if(begin)append(stamp,"small",clock.format(new Date(from)));
      append(line,"i","").setAttribute("aria-hidden","true");
      const detail=append(line,"div","");
      const at=value=>!!begin&&Date.parse(begin)===Date.parse(value);
      const frontier=data.archive_reached||job?.searched_to||job?.oldest_at||job?.resumed_from;
      const marker=!begin&&full?"Archive target start":first?(estimated?"Account created · estimated":"Account created"):at(data.head)?"Live monitoring started":at(frontier)?
        (data.archive_reached||job?.status==="paused"?"Archive paused here":job?.status==="cancelled"?"Last archive position":"Archive reached here"):
        at(data.archive_target||(!job?.recovery&&job?.options?.begin))?"Archive target start":null;
      const method=({search:"Dated search",pagination:"Timeline pagination"})[segment.method];
      const note=!begin&&full?(first?(estimated?"Estimated from account ID":"Account created")+" · Full history":"Full history · Account creation date unavailable"):
        kind==="pending"?(source.live_checked_at?"Since last check":"Awaiting first check"):method||labels[kind];
      const missing=["gap","unverified"].includes(kind);
      const showReason=missing||kind==="catchup";
      const heading=append(detail,"div","");
      heading.className="xt-interval";
      append(heading,"strong",showReason?note:marker||note);
      const evidence=segment.evidence||(kind==="inferred"?"inferred":
        kind==="verified"||kind==="recovered"||segment.method==="search"?"twexapi":
        kind==="live"||kind==="archive"?"unknown":null);
      if(evidenceLabels[evidence]){
        line.dataset.evidence=evidence;
        const [label,hint]=evidenceLabels[evidence];
        badge(heading,label,evidence==="twexapi"?"good":"neutral").title=hint;
      }
      const count=append(line,"span",plural(posts,"post"));
      if(begin&&end&&(missing||["unexplored","inferred","live","verified","recovered","archive"].includes(kind))){
        const recheck=!missing&&kind!=="unexplored";
        const action=recheck?"Recheck…":missing?"Recover gap…":"Search dates…";
        const open=button(count,action,()=>reviewTimelineRange(item,source,segment,note,recheck),"xt-recover");
        open.title="Review TwexAPI search · "+connectorDateRange(begin,end);
        open.setAttribute("aria-label",action+" "+exactDateFormat.format(new Date(begin))+" – "+exactDateFormat.format(new Date(end)));
        if(missing){
          line.classList.add("xt-gap");
          line.onclick=event=>{
            if(!event.target.closest("button")&&window.getSelection().isCollapsed)open.click();
          };
        }
      }
      const recovery=kind==="recovered"&&job?.recovery_history?.find(r=>r.status==="completed"&&
        Date.parse(r.begin)<=Date.parse(begin)&&Date.parse(r.end)>=Date.parse(end));
      const minutes=Math.floor((Date.parse(end)-Date.parse(begin))/60000);
      const duration=minutes>=1440?Math.floor(minutes/1440)+" d "+Math.floor(minutes/60%24)+" h":
        Math.floor(minutes/60)+" h "+minutes%60+" min";
      const gap=kind==="catchup"&&source.freshness?.catchup;
      append(detail,"small",[marker&&!marker.startsWith(note)?(showReason?marker:note):"",segment.handoff?"Switched to dated search here":"",
        end?"Until "+exactDateFormat.format(new Date(end)):"To now",
        showReason?duration:"",segment.reason,
        gap&&freshnessInfo(source).label,gap&&"Cursor saved",
        gap?.next_at&&Date.parse(gap.next_at)>Date.now()?"Next eligible "+absoluteDate(gap.next_at):"",
        recovery?"Run "+absoluteDate(recovery.finished_at)+" · "+formatNumber(recovery.estimated_credits)+" est. credits":"",
        at(data.head)&&source.monitoring_started_at&&!at(source.monitoring_started_at)?"Added "+exactDateFormat.format(new Date(source.monitoring_started_at)):""].filter(Boolean).join(" · "));
      for(const cursor of data.cursors){
        if(cursor.role==="TwexAPI catch-up"){
          if(kind!=="catchup"||!cursor.at||gap&&Date.parse(end)!==Date.parse(gap.gap_end))continue;
        }else if(!cursor.at||begin&&Date.parse(cursor.at)<Date.parse(begin)||end&&Date.parse(cursor.at)>=Date.parse(end))continue;
        append(detail,"small",["↳ "+cursor.role+" cursor",timelineProvider(cursor.backend),"#"+cursor.id,
          "near "+absoluteDate(cursor.at)].filter(Boolean).join(" · ")).className="xt-cursor";
      }
    }
    if(sheet){
      for(const cursor of data.cursors.filter(c=>!c.at)){
        append(content,"small",[cursor.role+" cursor",timelineProvider(cursor.backend),"#"+cursor.id,"Date unknown"].filter(Boolean).join(" · ")).className="xt-cursor";
      }
      if(!data.cursors.length)append(content,"small","No saved cursors.").className="xt-cursor";
    }
    quietText(content,"TwexAPI verified means the provider checked those dates. Any provider can miss posts. Counts show distinct dated posts in local intake, including posts in gaps."+
      (data.undated_receipts?" "+plural(data.undated_receipts,"undated receipt")+" excluded.":""));
    if(job?.status==="paused"&&job.replay_pause==="empty_pages")
      quietText(content,"An empty page stopped the archive. The cursor was kept, but that page had no posts to date.").classList.add("warning-text");
    const windowGroup=host.closest(".x-timeline")?.querySelector(".connector-window-summary");
    const chart=windowGroup?.querySelector(".live-window-chart");
    if(chart){
      chart.replaceChildren();
      const cost=host.closest(".x-timeline").querySelector(".live-window-cost");
      cost.textContent="";
      timelineWindow(chart,item,source,data.trace,cost);
    }else timelineWindow(content,item,source,data.trace);
  }
  host.replaceChildren(content);
}
function timelineWindow(parent,item,source,trace,cost=null){
  const summary=source.window_summary;
  if(cost&&trace&&(Date.parse(trace.begin)!==Date.parse(summary.begin)||Date.parse(trace.end)!==Date.parse(summary.end)))trace=null;
  if(summary?.end&&!summary.initial_backfill&&!summary.reconcile&&(!trace||Date.parse(summary.end)>Date.parse(trace.end))){
    // A legacy poll can lack request window bounds. Only use an unambiguous
    // sequence from this author after the window was frozen.
    const records=(item.backend_telemetry||[]).flatMap(b=>(b.recent||[]).filter(r=>r.lane==="live"&&
      r.source_ref===source.source_ref&&r.timeline&&Date.parse(r.at)>=Date.parse(summary.end))
      .map(r=>({...r.timeline,backend:b.id,at:r.at}))).sort((a,b)=>Date.parse(a.at)-Date.parse(b.at));
    const exact=records.filter(p=>Date.parse(p.window_begin)===Date.parse(summary.begin)&&Date.parse(p.window_end)===Date.parse(summary.end));
    const legacy=records.length===summary.pages&&records.every((p,i)=>!p.window_begin&&p.number===i+1);
    const pages=legacy?records:exact;
    trace={begin:summary.begin,end:summary.end,pages:pages.slice(-6),total:summary.pages,
      credits:pages.length===summary.pages?pages.reduce((sum,p)=>sum+p.estimated_credits,0):null};
  }
  if(!trace)return;
  const {begin,end,pages}=trace;
  const credits=trace.credits!=null?formatNumber(trace.credits)+" est. credits":"";
  const shown=trace.total>pages.length&&pages.length?"Showing last "+pages.length+" of "+trace.total+" pages":"";
  if(cost){
    cost.textContent=credits?" · "+credits:"";
    if(shown)quietText(parent,shown);
  }else{
    const heading=append(parent,"div","");
    heading.className="xt-heading";heading.dataset.readingKey="chart";
    append(heading,"strong",summary?.catchup?"TwexAPI catch-up":source.window_end===end?"Current live window":"Last live window");
    append(heading,"span",[shown,credits].filter(Boolean).join(" · "));
  }
  const times=[begin,end,...pages.flatMap(p=>[p.oldest,p.newest])].map(Date.parse).filter(Number.isFinite);
  const low=Math.min(...times),span=Math.max(1,Math.max(...times)-low);
  const pos=t=>100*(Date.parse(t)-low)/span;
  const axis=append(parent,"div","");
  axis.className="xt-axis";
  for(const fraction of [0,.5,1]){
    const time=new Date(low+span*fraction);
    append(axis,"span",span<3600000?time.toLocaleTimeString():absoluteDate(time));
  }
  function band(label,start,finish,description){
    const row=append(parent,"div","");
    row.className="xt-band";row.dataset.readingKey="band:"+label+":"+parent.querySelectorAll(".xt-band").length;
    append(row,"strong",label);
    const range=append(row,"div","");
    const track=append(range,"div","");
    track.className="xt-track";
    if(start&&finish&&label!=="Target"){
      const bar=append(track,"span","");
      bar.style.left=pos(start)+"%";
      bar.style.width=(pos(finish)-pos(start))+"%";
    }
    const target=append(track,"i","");
    target.style.left="clamp(2px, "+pos(begin)+"%, calc(100% - 2px))";
    target.style.width=(pos(end)-pos(begin))+"%";
    append(range,"small",[start&&finish?connectorDateRange(start,finish):"",description].filter(Boolean).join(" · "));
  }
  band("Target",begin,end,"");
  const reasons={continue:"Continued",crossed_window:"Stopped at window start",end:"End of results",sample_limit:"Verification sample ended",
    catchup:"TwexAPI catch-up queued",catchup_limit:"Catch-up limit reached · cursor saved",
    catchup_stalled:"Empty continuation · gap and cursor retained for manual retry",
    retry_empty:"Empty page · retry same cursor once",empty_end:"Empty page · stopped"};
  for(const page of pages){
    band("Page "+page.number,page.oldest,page.newest,[timelineProvider(page.backend),plural(page.returned,"post"),
      page.filtered_reposts+" RTs filtered",page.outside_window?formatNumber(page.outside_window)+" outside polling window":
        Date.parse(page.newest)<Date.parse(begin)?"Entire page before window":"",
      page.admitted!=null?plural(page.admitted,"intake item"):"",
      page.estimated_credits!=null?formatNumber(page.estimated_credits)+" est. credits":"",
      reasons[page.decision]].filter(Boolean).join(" · "));
  }
  quietText(parent,pages.length?"Stripes mark the requested window. Page spans include posts filtered before intake.":
    "Page dates unavailable for this window.");
}
function connectorWindowStats(parent,source,key,item){
  const summary=source.window_summary;
  const live=source.timeline_checked&&summary&&!summary.initial_backfill&&!summary.reconcile;
  const pollDetails=[
    ["Last successful page",source.last_success?compactStamp(source.last_success):"—"],
    ["Last attempt",source.last_attempt?compactStamp(source.last_attempt):"—"],
    ["Last completed window",source.last_completed_end?compactStamp(source.last_completed_end):"—"],
    ["Next page / retry",item&&(source.window_begin||source.error_code)?connectorDue(item,source,false,slotStamp)[1]:"—"]];
  if(source.timeline_checked){
    for(const [id,label] of [["twexapi","TwexAPI"],["twitter","FxTwitter"]]){
      const scan=source.timeline_checked[id];
      pollDetails.push([label+" last scan",scan?compactStamp(scan):"—"]);
    }
  }
  const group=append(parent,"section","");group.className="connector-window-summary";group.dataset.scrollKey="connector-window:"+key;
  const heading=append(group,"h5","");
  const label=source.history_retry?.replay_pause&&summary?.initial_backfill?"Paused backfill":summary?.history_retry&&source.history_retry?"Resuming backfill":summary?.reconcile?(source.window_begin?"Checking gap with TwexAPI":"Last gap check"):summary?(summary.initial_backfill?(source.window_begin?"Backfill window":"Last backfill"):
    summary.catchup?"TwexAPI catch-up":source.timeline_checked?(source.window_begin?"Current live window":"Last live window"):
    source.window_begin?"Current window":"Last window"):"Polling details";
  const queued=source.backfill_queued_pages;
  append(heading,"span",label+(queued?" · "+plural(queued,"page")+" buffered ahead":"")).className="window-title";
  function outcomes(counts){
    const entries=Object.entries(counts||{}).filter(([k,n])=>k!=="replayed"&&n>0);
    const labels={saved:"saved",staged:"staged",duplicate:"duplicates",suppressed:"suppressed",
      filtered:"set aside",promoted:"promoted",discarded:"discarded",deferred:"deferred for captions or replay"};
    const values=entries.map(([key,n])=>formatNumber(n)+" "+(labels[key]||humanLabel(key).toLowerCase()));
    if(!values.length)values.push(source.channel_id?"0 completed":"0 new");
    if(!live||counts?.replayed)values.push(formatNumber(counts?.replayed||0)+" already processed");
    return values.join(" · ");
  }
  const compact=summary?.initial_backfill&&source.timeline_checked&&summary.begin&&summary.end;
  const day=value=>new Date(value).toLocaleDateString(undefined,{year:"numeric",month:"short",day:"numeric"});
  const compactRange=(a,b)=>day(a)===day(b)?day(a):day(a)+" – "+day(b);
  const content=append(group,"div","");content.className="window-details";
  if(summary){
    const processed=Object.entries(summary.counts||{}).filter(([key])=>key!=="replayed"&&key!=="deferred").reduce((sum,[,n])=>sum+n,0);
    const windowScope=summary.initial_backfill&&source.backfill_uploads?"Up to "+source.backfill_uploads+" uploads":connectorDateRange(summary.begin,summary.end);
    const reached=(summary.initial_backfill||summary.reconcile)&&summary.reached_at?" · Reached "+absoluteDate(summary.reached_at):"";
    if(compact){
      group.classList.add("x-backfill");
      const dates=append(heading,"span",compactRange(summary.begin,summary.end));
      dates.className="window-overview";dates.title=windowScope;
      const span=Date.parse(summary.end)-Date.parse(summary.begin);
      const fraction=(Date.parse(summary.end)-Date.parse(summary.reached_at))/span;
      const percent=span>0&&Number.isFinite(fraction)?Math.max(0,Math.min(100,100*fraction)):null;
      connectorFacts(content,[["Reached",absoluteDate(summary.reached_at)],
        ["Window traversed",percent==null?"—":percent>0&&percent<1?"<1%":Math.floor(percent)+"%"],
        ["Pages",formatNumber(summary.pages)],["Processed",formatNumber(processed)]]).classList.add("window-progress");
    }else if(live){
      const overview=append(heading,"span",[windowScope,plural(summary.pages,"page"),
        summary.pages?outcomes(summary.counts):""].filter(Boolean).join(" · "));
      overview.className="window-overview";
      append(overview,"span","").className="live-window-cost";
    }else{
      append(heading,"span",windowScope+reached+" · "+formatNumber(summary.pages)+
        " page"+(summary.pages===1?"":"s")+(summary.pages?" · "+(processed?formatNumber(processed)+" processed":source.channel_id?"0 completed":"0 new"):"")).className="window-overview";
    }
  }
  const retry=source.history_retry;

  if(retry?.replay_pause){
    quietText(content,"Backfill paused · "+replayWarning(retry.replay_pause,"backfill")).classList.add("warning-text");
  }else if(retry){
    const progress=retry.reached_at?" · Reached "+absoluteDate(retry.reached_at):"";
    quietText(content,"Historical backfill · "+connectorDateRange(retry.begin,retry.end)+progress+" · "+
      (retry.blocked?"Pagination stopped. Review the remaining dates under Historical archival.":
        "Queued for regular TwexAPI profile pages after a successful live poll. No automatic dated search for this history."));
  }
  if(source.history_shortfall){
    const {begin,end}=source.history_shortfall;
    quietText(content,"Profile ended early · "+connectorDateRange(begin,end)+
      " remains unconfirmed. Use custom dates to search this period manually.");
  }
  function interval(label,begin,end,note){
    const line=append(content,"div","");line.className="coverage-interval";
    append(line,"strong",label);
    const dates=append(line,"span",compactRange(begin,end));dates.title=connectorDateRange(begin,end);
    append(line,"span",note);
  }
  const backfilling=summary?.initial_backfill&&source.window_begin&&source.timeline_checked&&!retry;
  if(backfilling){
    const reached=summary.reached_at;
    if(reached&&summary.backend==="twexapi"&&!source.verify_since)
      interval("Checked",reached,summary.end,"TwexAPI");
    if((reached||!summary.pages)&&summary.begin<(reached||summary.end))
      interval("Unexplored",summary.begin,reached||summary.end,"Pending regular backfill");
  }
  if(source.verify_since){
    const more=source.verify_remaining?.length||0;
    const range=connectorDateRange(source.verify_since,source.verify_until)+(more?" · "+more+" more in date recovery":"");
    if(backfilling)interval("Unverified",source.verify_since,source.verify_until,
      (more?more+" more gaps · ":"")+"Pending TwexAPI pagination. Manual recovery costs extra.");
    else quietText(content,"Unverified interval · "+range+" · "+(summary?.reconcile&&source.window_begin?
      "Checking with TwexAPI":
      "A successful TwexAPI poll schedules a dated search. Check the backend, key and credits if waiting."));
  }
  if(summary){
    const last=summary.pages>0&&Object.keys(source.counts||{}).length;
    if(live){
      const details=collapsible(content,"Page breakdown and timing");
      details.dataset.scrollKey="live-window-details:"+key;
      append(details,"div","").className="live-window-chart";
      if(summary.pages>1&&last)quietText(details,"Last completed page: "+outcomes(source.counts));
      connectorFacts(details,pollDetails);
      return;
    }else if(compact){
      connectorFacts(content,[["Window outcomes",outcomes(summary.counts)],
        ["Last completed page",last?outcomes(source.counts):"—"]]).classList.add("window-outcomes");
    }else{
      quietText(content,"Window outcomes: "+outcomes(summary.counts));
      quietText(content,"Last completed page: "+(last?outcomes(source.counts):"—"));
    }
  }
  connectorFacts(content,pollDetails);
}
function connectorDiagnostic(code,detail){
  if(detail&&(code==="admission_blocked"||code==="youtube_output_limit"||detail.startsWith("FxTwitter API ")))return detail;
  const message=connectorError(code);
  if(!detail||message.toLowerCase().includes(detail.toLowerCase()))return message;
  if(code?.startsWith("network_")||code?.startsWith("substack_")||code==="invalid_or_incomplete_provider_result")return detail;
  return message+" "+detail;
}
function protectedLock(parent){
  const icon=document.createElementNS("http://www.w3.org/2000/svg","svg");
  icon.setAttribute("viewBox","0 0 24 24");
  icon.setAttribute("role","img");icon.setAttribute("aria-label","Protected account");
  icon.classList.add("dashboard-inline-icon","protected-lock");
  const path=document.createElementNS(icon.namespaceURI,"path");
  path.setAttribute("d","M7 10V7a5 5 0 0 1 10 0v3M5 10h14v11H5zM12 14v3");
  path.setAttribute("fill","none");path.setAttribute("stroke","currentColor");path.setAttribute("stroke-width","2");
  icon.append(path);parent.append(icon);
}
function connectorHandle(source){
  if(source?.author_url?.startsWith("https://www.reddit.com/user/"))return "u/"+source.author_url.split("/").pop();
  return source?.author_url?source.author_url.startsWith("https://www.youtube.com/channel/")?
    youtubeChannelName(source):source.author_url.startsWith("https://x.com/")?"@"+source.author_url.split("/").pop():source.author_url:null;
}
const connectorErrorScroll=new Map();
function rememberErrorScroll(list){
  connectorErrorScroll.set(list.dataset.slot,list.scrollTop);
  if(connectorErrorScroll.size>100)connectorErrorScroll.delete(connectorErrorScroll.keys().next().value);
}
const plural=(n,word)=>formatNumber(n)+" "+word+(n===1?"":"s");
function timelineReliability(parent,data,mixed=false){
  const section=append(parent,"div","");section.className="timeline-reliability";
  const title=append(section,"div","");title.className="status-title";
  append(title,"h5",(mixed?"X timeline":"FxTwitter")+" reliability · last 24h");
  const [label,tone]=({learning:["Learning baseline","neutral"],normal:["Within normal range","neutral"],
    elevated:["Elevated failures","warn"],outage:["Possible outage","danger"]})[data.trend];
  badge(title,label,tone);
  const percent=(ok,total)=>(100*ok/total).toFixed(1)+"%";
  const summary=append(section,"div","");
  append(summary,"strong",data.requests?percent(data.ok,data.requests)+" successful":"No timeline requests");
  if(data.baseline_requests>=100)
    append(summary,"span"," · "+percent(data.baseline_ok,data.baseline_requests)+" previous 7 days");
  title.title="Timeline requests only. Comparison needs 30 recent requests and 100 from the preceding seven days.";
  if(!data.requests&&!data.efficiency&&!data.baseline_days)return;
  const counts=[plural(data.requests,"timeline request"),formatNumber(data.ok)+" OK"];
  if(data.baseline_days)counts.splice(1,0,formatNumber(Math.round(data.baseline_requests*10/data.baseline_days)/10)+
    "/day over the previous "+plural(data.baseline_days,"day"));
  if(data.http_404)counts.push(formatNumber(data.http_404)+" HTTP 404");
  if(data.http_500)counts.push(formatNumber(data.http_500)+" HTTP 500");
  if(data.other)counts.push(plural(data.other,"other failure"));
  quietText(section,counts.join(" · "));
  const e=data.efficiency;
  if(!e)return;
  const yieldStats=[];
  if(e.pages)yieldStats.push((e.new_posts/e.pages).toFixed(2)+" new posts per successful page");
  if(e.usable)yieldStats.push(percent(e.new_posts,e.usable)+" page utilization");
  if(e.windows)yieldStats.push(percent(e.empty,e.windows)+" empty windows");
  if(yieldStats.length)quietText(section,yieldStats.join(" · ")).title=
    "New posts divided by usable posts across validated pages, including older pages. Empty windows finished without any new posts. Failed polls stay open.";
  const failures=[];
  for(const [key,label] of [["first","First page"],["continuation","Continuation"]]){
    if(e[key])failures.push(label+" "+percent(e[key+"_failed"],e[key])+" failed ("+
      formatNumber(e[key+"_failed"])+"/"+formatNumber(e[key])+")");
  }
  if(failures.length)quietText(section,failures.join(" · ")).title=
    "Timeline request failures including retries. Reply, thread and archive requests are excluded.";
}
function connectorActivity(parent,activity,generation,focusedStamp=null,lastError=null,kind=null,sources=[]){
  if(!activity||!Array.isArray(activity.buckets)||activity.buckets.length!==24)return;
  const buckets=activity.buckets;
  const sum=key=>buckets.reduce((total,b)=>total+(b[key]||0),0);
  const ok=sum("ok"),failed=sum("failed"),pollErrors=sum("poll_errors"),archiveErrors=sum("archive_errors");
  const unresolvedArchives=sources.map(source=>archiveErrorInfo(kind,source)).filter(Boolean);
  const chart=append(parent,"div","");chart.className="connector-activity";
  if(kind==="twitter")chart.classList.add("timeline-activity");
  append(chart,"h5","Connector activity · last 24h");
  const totals=append(chart,"div","");totals.className="connector-activity-totals";

  const requestOK=n=>formatNumber(n)+" "+(n===1?"request":"requests")+" OK";
  const requestFailed=n=>formatNumber(n)+" failed "+(n===1?"request":"requests");
  const archiveCount=bucket=>bucket.archive_errors?" · "+plural(bucket.archive_errors,"archive error"):"";
  append(totals,"span",requestOK(ok)).className="connector-activity-ok";
  append(totals,"span",requestFailed(failed)).className="connector-activity-failed";
  const pollTotal=append(totals,"span",plural(pollErrors,"poll error"));
  if(pollErrors)pollTotal.className="connector-activity-failed";
  pollTotal.title="Poll errors include processing or admission failures after a successful discovery request.";
  if(archiveErrors)append(totals,"span",plural(archiveErrors,"archive error")).className="connector-activity-failed";
  if(unresolvedArchives.length){
    const unresolved=append(chart,"section","");unresolved.className="connector-archive-errors";
    unresolved.setAttribute("aria-label","Unresolved archive errors");
    append(unresolved,"h5","Unresolved archive errors");
    const list=append(unresolved,"ul","");
    for(const error of unresolvedArchives){
      connectorFailureLine(append(list,"li",""),connectorErrorSource(error)+" — "+
        connectorDiagnostic(error.code,error.detail),error);
    }
  }
  const samples=sum("latency_samples"),latency=ms=>ms>=1000?(ms/1000).toFixed(2)+" s":Math.round(ms)+" ms";
  if(samples){
    const max=Math.max(...buckets.map(b=>b.latency_max_ms||0));
    quietText(chart,"Request latency: "+latency(sum("latency_total_ms")/samples)+" avg · "+latency(max)+" max");
  }
  const plot=append(chart,"div","");plot.className="connector-activity-plot";
  plot.setAttribute("role","group");
  plot.setAttribute("aria-label","24-hour connector activity. Select an hourly column for details.");
  const peak=Math.max(1,...buckets.map(b=>b.ok+b.failed));
  const startMs=b=>Date.parse(b.start);
  const contains=(b,stamp)=>stamp!=null&&startMs(b)<=stamp&&stamp<startMs(b)+3600000;
  const columns=[],lastIndex=buckets.length-1;
  const range=b=>connectorDateRange(b.start,new Date(startMs(b)+3600000));
  for(const [index,bucket] of buckets.entries()){
    const column=append(plot,"button","");column.type="button";column.className="connector-activity-column";
    column.dataset.generation=generation;column.dataset.stamp=index===lastIndex?"current":String(startMs(bucket)+1800000);
    column.setAttribute("aria-label",(index===lastIndex?"Current slot · ":"")+range(bucket)+" · "+
      requestOK(bucket.ok)+" · "+requestFailed(bucket.failed)+" · "+plural(bucket.poll_errors,"poll error")+archiveCount(bucket));
    column.dataset.ok=String(bucket.ok);column.dataset.failed=String(bucket.failed);
    if(bucket.poll_errors)column.dataset.pollErrors=String(bucket.poll_errors);
    if(bucket.archive_errors)column.dataset.archiveErrors=String(bucket.archive_errors);
    column.onclick=()=>select(index,true);
    columns.push(column);
    if(bucket.failed){
      const bar=append(column,"span","");bar.className="connector-activity-failed";
      bar.style.height=(bucket.failed/peak*100)+"%";
    }
    if(bucket.ok){
      const bar=append(column,"span","");bar.className="connector-activity-ok";
      bar.style.height=(bucket.ok/peak*100)+"%";
    }
  }
  const axis=append(chart,"div","");axis.className="connector-activity-axis";
  append(axis,"span","24h ago");append(axis,"span","Now");
  const details=append(chart,"div","");details.className="connector-activity-detail";
  function select(index,remember=false){
    const bucket=buckets[index];
    if(remember){
      if(index===lastIndex)connectorActivitySelection.delete(generation);
      else connectorActivitySelection.set(generation,startMs(bucket)+1800000);
    }
    columns.forEach((column,i)=>column.setAttribute("aria-pressed",String(i===index)));
    details.replaceChildren();
    append(details,"h5",(index===lastIndex?"Current slot · ":"")+range(bucket));
    quietText(details,requestOK(bucket.ok)+" · "+requestFailed(bucket.failed)+" · "+plural(bucket.poll_errors,"poll error")+archiveCount(bucket));
    if(bucket.latency_samples)quietText(details,"Latency: "+latency(bucket.latency_total_ms/bucket.latency_samples)+
      " avg · "+latency(bucket.latency_max_ms)+" max");

    const errors=[...(bucket.errors||[])];
    // Older counters may lack details. The persisted last poll error can
    // account for one known occurrence, but never invent the others.
    const knownPolls=errors.filter(e=>e.scope==="poll").reduce((n,e)=>n+e.count,0);
    const authorKey=key=>!key?null:isFeedKind(kind)?key.replace(/^https?:\/\//,"").split("/")[0]:
      kind==="youtube"?key.split("/").pop():key.split("/").pop().toLowerCase();
    const lastAuthor=authorKey(lastError?.author_url);
    if(lastError&&contains(bucket,Date.parse(lastError.at))&&knownPolls<bucket.poll_errors&&
       !errors.some(e=>e.scope==="poll"&&e.code===lastError.code&&
         authorKey(e.author_url||e.author_key)===lastAuthor&&e.at===lastError.at))
      errors.push({...lastError,scope:"poll",author_key:lastAuthor,count:1});
    const pairs=new Map();
    for(const error of errors){
      const key=JSON.stringify([error.author_url||error.author_key,error.code,error.detail,error.phase,error.job_id,error.video_id]);
      const pair=pairs.get(key)||{...error,requests:0,polls:0,archives:0};
      if(error.scope==="request")pair.requests+=error.count;
      else if(error.scope==="archive")pair.archives+=error.count;
      else pair.polls+=error.count;
      if(error.failure_count)pair.failure_count=Math.max(pair.failure_count||0,error.failure_count);
      if(error.at>pair.at){pair.at=error.at;pair.response_id=error.response_id||pair.response_id;}
      pairs.set(key,pair);
    }
    if(pairs.size){
      const list=append(details,"ul","");
      for(const pair of [...pairs.values()].sort((a,b)=>b.at.localeCompare(a.at))){
        const li=append(list,"li","");
        const occurrences=[pair.requests?plural(pair.requests,"request"):"",pair.polls?
          plural(pair.polls,pair.phase==="admission"?"admission error":"poll error"):"",
          pair.archives?plural(pair.archives,"archive error"):""].filter(Boolean).join(" · ");
        const error={...pair,kind,routine:pair.phase==="discovery"&&!pair.archives&&routineTimelineFailure(kind,pair.code),
          warning:pair.phase==="discovery"&&!pair.archives&&
          temporaryProviderError(pair.code)&&(pair.failure_count||0)<persistentPollFailures};
        const author=connectorErrorSource(error);
        const message=(author?author+" — ":"")+connectorDiagnostic(pair.code,pair.detail);
        connectorFailureLine(li,message,error);
        const recovered=pair.polls&&sources.some(source=>!source.error_code&&
          (pair.author_url?sameConnectorSource(kind,source.author_url,pair.author_url):
            authorKey(source.author_url)===authorKey(pair.author_key))&&Date.parse(source.last_success)>Date.parse(pair.at));
        append(li,"span",dateStamp(pair.at,occurrences+" · ",recovered?" · Later poll succeeded":"")).className="connector-error-occurrences";
      }
      if(list.children.length>3){
        list.classList.add("connector-slot-errors");
        list.tabIndex=0;list.setAttribute("aria-label","Slot errors; scroll for older errors");
        const key=generation+":"+bucket.start;
        list.dataset.slot=key;
        // Measure during the viewport-preserving render, not afterwards:
        // a deferred height change would shift the author being reviewed.
        const last=list.children[2].getBoundingClientRect();
        list.style.maxHeight=Math.ceil(last.bottom-list.getBoundingClientRect().top+5)+"px";
        list.scrollTop=connectorErrorScroll.get(key)||0;
        list.onscroll=()=>{if(list.isConnected)rememberErrorScroll(list);};
      }
    }
    const unlisted=Math.max(0,bucket.failed+bucket.poll_errors+(bucket.archive_errors||0)-errors.reduce((n,e)=>n+e.count,0));
    if(unlisted)quietText(details,plural(unlisted,"outcome")+" without stored details.");
    if(!bucket.failed&&!bucket.poll_errors&&!bucket.archive_errors)quietText(details,activity.since&&Date.parse(activity.since)<startMs(bucket)+3600000?
      "No errors recorded in this slot.":"No recorded activity in this slot.");
  }
  const stamp=connectorActivitySelection.get(generation);
  let selected=buckets.findIndex(b=>contains(b,stamp));
  if(selected<0){
    connectorActivitySelection.delete(generation);
    selected=lastIndex;
  }
  select(selected);
  if(focusedStamp!=null){
    const focused=focusedStamp==="current"?lastIndex:buckets.findIndex(b=>contains(b,Number(focusedStamp)));
    if(focused>=0)columns[focused].focus({preventScroll:true});
  }
  if(activity.since&&Date.parse(activity.since)>Date.parse(buckets[0].start))
    quietText(chart,dateStamp(activity.since,"History since "));
}
function connectorNow(item){
  const stamp=Date.parse(item.status_at);
  return Number.isFinite(stamp)?stamp:Date.now();
}
function connectorMinutes(minutes){
  return minutes<60?minutes+" min":Math.floor(minutes/60)+"h "+minutes%60+"m";
}
function connectorDue(item,source,inProgress=false,stamp=null){
  const label=source.error_code?"Retry":source.window_begin?"Next page":"Next poll";
  if(inProgress)return [label,"In progress","warn"];
  if(source.protected)return ["Polling","Paused · protected","warn"];
  if(!item.enabled||(source.enabled===false&&!source.pending_batch))return [label,"Paused"];
  if(item.scheduler_error)return ["Scheduler retry",stamp?stamp(item.scheduler_error.retry_at):shortDate(item.scheduler_error.retry_at),"warn"];
  const now=connectorNow(item),due=Date.parse(source.due_at),gate=Date.parse(source.provider_next_at||item.provider_next_at);
  const pause=source.backend?source.provider_pause_until:item.provider_pause_until;
  const until=pause||item.provider_backoff_until;
  const cooldown=Date.parse(until);
  if(!Number.isFinite(due))return [label,"Not scheduled"];
  if((!source.pending_batch||pause)&&cooldown>now&&cooldown>=due)
    return [label,stamp?stamp(until,"Cooldown · "):"Cooldown until "+shortDate(until),"warn"];
  if(due>now)return [label,stamp?stamp(source.due_at):shortDate(source.due_at)];
  if(source.author_url&&["discovering","admitting"].includes(item.progress?.phase))
    return [label,"Waiting for current poll","warn"];
  if(!source.pending_batch&&gate>now){
    const backend=item.backend_telemetry?.find(b=>b.id===source.effective_backend);
    if(backend?.rate?.reason==="hourly_cutoff")return [label,stamp?stamp(backend.next_at,"Hourly limit · "):backend.label+" hourly limit · "+shortDate(backend.next_at),"warn"];
    return [label,"Due · provider pacing","warn"];
  }
  return [label,"Due now","warn"];
}
function connectorFacts(parent,entries){
  const list=append(parent,"dl","");list.className="connector-facts";
  for(const [label,value,tone] of entries){
    const pair=append(list,"div","");
    append(pair,"dt",label);
    const content=append(pair,"dd",value);
    if(tone==="warn")content.classList.add("warning-text");
    else if(tone==="good")content.classList.add("good-text");
  }
  return list;
}
function sameConnectorSource(kind,first,second){
  return kind==="twitter"?first?.toLowerCase()===second?.toLowerCase():first===second;
}
function discoveryRetryAt(item,due){
  // The source can become eligible before the shared provider gate opens.
  const now=connectorNow(item);
  for(const gate of [item.provider_next_at,item.provider_backoff_until,item.provider_pause_until])
    if(Date.parse(gate)>now&&Date.parse(gate)>Date.parse(due))due=gate;
  return due;
}
function connectorMemberFailure(parent,item,source){
  if(!source.error_code)return;
  const kind=item.definition.kind;
  const failure=[source.last_poll_error,item.last_poll_error].find(error=>error?.code===source.error_code&&
    sameConnectorSource(kind,error.author_url,source.author_url));
  const error={...failure,kind,author_url:source.author_url,code:source.error_code,at:failure?.at||source.last_attempt,
    routine:source.provider_retry&&!source.persistent_overdue,warning:source.provider_retry||retryWarning(source),retry_at:item.enabled&&source.enabled&&!source.protected&&
      (source.pending_batch?source.due_at:discoveryRetryAt(item,source.due_at))};
  connectorFailureLine(parent,connectorDiagnostic(error.code,error.detail)+" · "+source.failure_count+
    " consecutive failure"+(source.failure_count===1?"":"s"),error);
}
function threadPreference(policy){
  return ({off:"Off",free:"FxTwitter",free_first:"FxTwitter first",paid_first:"TwexAPI first"})[policy];
}
function freshnessSummary(health){
  return (health.suspected||0)+" suspected gaps · "+(health.behind||0)+" catching up · "+(health.recovered||0)+" with late posts";
}
function freshnessInfo(source){
  const f=source.freshness||{};
  const [label,tone,reason]=({
    learning:["Learning","neutral",f.intervals<20?"Observed "+plural(f.intervals,"posting interval")+". Estimates need 20 intervals and at least a day of history.":
      "Observed "+connectorMinutes(Math.floor((f.span_seconds||0)/60))+" of posting history. Estimates need at least 24 hours."],
    waiting:["Awaiting live data","neutral","Posting intervals are available. Waiting for a dated post from live monitoring."],
    normal:[f.quiet_hours?"Typical · Quiet hours":"Typical","good",f.quiet_hours?"This author usually posts less at this hour.":"The gap since the latest eligible post fits this author's recent posting pattern."],
    quiet:["Unusually quiet","neutral",f.expected_posts!=null?"After adjusting for time of day, this gap exceeds 95% of recent posting intervals.":"This gap exceeds 95% of recent posting intervals."],
    suspected:["Possible gap","warn",({empty:"Repeated empty timeline responses.",silence:f.expected_posts!=null?"After adjusting for time of day, this gap exceeds 99% of recent posting intervals.":"Longer silence than 99% of recent posting intervals.",
      failed_head:"FxTwitter repeatedly failed to load the newest timeline page.",
      catchup_failed:"TwexAPI could not continue from the saved cursor. Live polling and delayed verification remain available.",
      unchanged:"No new activity since the previous TwexAPI check.",
      profile:"The cached post count rose while the eligible timeline stood still. Reposts can also raise this count."})[f.reason]],
    verified:["Checked","good","The TwexAPI sample found no late posts. A single page cannot prove complete coverage."],
    inconclusive:["Inconclusive","warn","TwexAPI returned no eligible posts. The previous live checkpoint was kept."],
    behind:["Catching up","warn","TwexAPI found late posts. An earlier part of the window still needs checking."],
    recovered:["Late posts","warn","TwexAPI found previously unseen posts in a completed window. Check intake outcomes below."],
    protected:["Protected","neutral","Monitoring is on hold."]
  })[f.status]||["—","neutral","No activity sample yet."];
  if(f.catchup){
    const c=f.catchup;
    const state=f.catchup_pages<0?"Catch-up off":c.blocked?"Stalled · retry manually":c.failed?"Request failed":c.paused?"Page limit reached":
      c.next_at?"Catching up":"Catch-up paused";
    const next=c.next_at?c.paused?"Eligible again "+absoluteDate(c.next_at):"Next available slot":"Automatic continuation off";
    return {label:state,tone:"warn",reason:"TwexAPI catch-up · "+plural(c.pages,"page")+
      " checked in total. "+next+". The next cursor is saved."};
  }
  return {label,tone,reason};
}
const sweepLabels={queued:"Queued",checking:"Checking",continuing:"Catching up",current:"No missed posts found",
  recovered:"Missed posts recovered",caught_up:"Catch-up complete",partial:"Partial catch-up",inconclusive:"Inconclusive",
  private:"Private",unavailable:"Unavailable",error:"Failed",skipped:"Skipped",cancelled:"Cancelled"};
const sweepPending=r=>["queued","checking","continuing"].includes(r.status);
function freshnessReport(parent,item,job,open){
  const entries=Object.values(job.sources),sum=key=>entries.reduce((n,r)=>n+(r[key]||0),0);
  const counts={};
  for(const r of entries)for(const [key,n] of Object.entries(r.counts))counts[key]=(counts[key]||0)+n;
  const totals=values=>Object.entries(values).filter(([,n])=>n).map(([key,n])=>formatNumber(n)+" "+key).join(" · ");
  const failures=new Map();
  for(const [key,r] of Object.entries(job.sources)){
    if(!["error","unavailable"].includes(r.status))continue;
    let streak=1;
    for(const older of item.freshness_runs.slice(item.freshness_runs.indexOf(job)+1)){
      const prev=older.sources[key];
      if(!prev)continue;
      if(prev.membership!==r.membership||!["error","unavailable"].includes(prev.status))break;
      streak++;
    }
    if(streak>1)failures.set(r,streak);
  }
  const stats=append(parent,"div","");stats.className="freshness-stats";
  const metric=(label,n)=>{
    const cell=append(stats,"div","");
    append(cell,"span",label);
    append(cell,"strong",formatNumber(n));
    return cell;
  };
  metric("Sources",entries.length);
  metric("Late posts",sum("missed"));
  metric("Est. credits",sum("credits")).title="Timeline pages only. Lookups may cost extra.";
  for(const [key,n] of Object.entries(counts))if(n)metric(humanLabel(key),n);
  if(failures.size)metric("Repeated failures",failures.size);
  for(const [status,label] of Object.entries(sweepLabels)){
    const group=entries.filter(r=>r.status===status);
    if(!group.length)continue;
    const detail=append(parent,"details","");
    const summary=append(detail,"summary","");
    append(summary,"span",label);
    append(summary,"strong",formatNumber(group.length));
    detail.dataset.scrollKey="freshness:"+job.id+":"+status;
    const fill=()=>{
      if(!detail.open||detail.children.length>1)return;
      for(const entry of group){
        const line=append(detail,"div","");line.className="freshness-source";
        const author=item.authors.find(a=>a.author_url===entry.url&&a.monitoring_started_at===entry.membership);
        const handle=connectorHandle({author_url:entry.url});
        if(author)button(line,handle,()=>desk.showSource(line.closest(".connector-group"),entry.url),"quiet");
        else append(line,"strong",handle);
        append(line,"span",[plural(entry.pages,"page"),plural(entry.missed,"late post"),entry.credits+" est. credits",
          totals(entry.counts),failures.has(entry)&&failures.get(entry)+" consecutive failed checks",entry.error&&entry.phase+" · "+connectorError(entry.error)+" ("+entry.error+")",
          entry.reached_at&&"Reached "+absoluteDate(entry.reached_at)].filter(Boolean).join(" · "));
        if(entry.at)line.append(dateStamp(entry.at));
      }
    };
    detail.ontoggle=fill;
    detail.open=open.has(detail.dataset.scrollKey);fill();
  }
}
const pendingFreshness=new Set(),selectedFreshnessReports=new Map();
function bulkFreshnessButton(tools,item,open){
  const jobs=item.freshness_runs||[],job=jobs[0],actions=item.freshness_actions||{},id=item.generation;
  const active=job&&["running","paused"].includes(job.status);
  const send=async(action,digest)=>{
    if(pendingFreshness.has(id)||!connectorItems.some(c=>c.generation===id))return;
    pendingFreshness.add(id);
    try{
      const result=await call("/api/v2/connectors/"+item.id+"/actions",
        {action:"freshness_"+action,revision:item.revision,generation:id,digest});
      if(sessionSuspended||!connectorItems.some(c=>c.generation===id))return;
      ++connectorStatusLoad;
      connectorItems=connectorItems.map(c=>c.generation===id?newestConnectorSnapshot(c,result):c);
      if(action==="apply")field("status").textContent=result.pending_configuration?"Timeline changes queued.":"Recommended sources switched to TwexAPI.";
    }finally{
      pendingFreshness.delete(id);
      if(activePage==="connectors-page")renderConnectors(connectorItems,true);
    }
  };
  const launch=(parent,action,label)=>{
    const proposal=actions[action],n=proposal?.count||0;
    const check=button(parent,label+" ("+n+")",async()=>{
      const text=(action==="retry"?"Retry only unresolved sources from the last run. Completed sources are excluded. ":
        "Check all eligible freshness warnings across all filters, including previously checked warnings. ")+
        "The service continues after you close this page. Saved cursors and source page limits apply. TwexAPI costs about "+
        (item.twex_result_costs?.page??5)+" credits per returned post, including reposts. Lookups can cost extra."+
        (proposal.unlimited?" "+plural(proposal.unlimited,"source")+" with no page limit. This may spend substantial credits.":"");
      if(await confirmDashboardAction("Check freshness for "+plural(n,"source")+"?",text,"Verify and catch up"))
        await send(action,proposal.digest);
    },"quiet");
    check.disabled=!n||!item.enabled||pendingFreshness.has(id)||!!item.pending_configuration;
    check.title=!item.enabled?"Resume the connector first.":!n?"No eligible warnings. Check TwexAPI access, open windows and paused sources.":label;
  };
  if(!active)launch(tools,"start","Check freshness & catch up");
  if(actions.apply){
    const advice=actions.apply.sources;
    const cost=advice.every(a=>a.daily!=null)?"≈ "+formatNumber(advice.reduce((n,a)=>n+a.daily,0))+" credits/day":"Daily estimate unavailable";
    const section=document.createElement("section");tools.after(section);
    section.className="timeline-switches";
    section.setAttribute("aria-label","Recommended timeline switches");
    const head=append(section,"div","");head.className="switch-head";
    append(head,"h4","Recommended timeline switches");
    const info=append(head,"button","i");info.type="button";
    info.setAttribute("aria-label","How recommendations and costs are calculated");
    const tip=append(head,"div","");tip.id="switch-help-"+id;tip.setAttribute("role","tooltip");
    info.setAttribute("aria-describedby",tip.id);
    info.onclick=()=>info.focus({preventScroll:true});
    info.onkeydown=e=>{
      if(e.key==="Escape"){e.stopPropagation();info.blur();tip.hidden=true;}
    };
    info.onfocus=info.onmouseenter=()=>{tip.hidden=false;};
    append(tip,"strong","When to switch");
    append(tip,"p","Automatic, individual and bulk checks count for 30 days, plus ongoing outages. A source qualifies after two checks with misses, 10 missed posts in one check, or 48 hours of suspected staleness with confirmed misses.");
    append(tip,"strong","When it clears");
    append(tip,"p","Three consecutive clean checks and fresh FxTwitter activity clear the recommendation. Empty and inconclusive checks don’t count.");
    append(tip,"strong","Estimated daily cost");
    append(tip,"p","One timeline page per poll at current intervals and average page sizes, before subtracting existing checks. Extra pages and lookups cost more.");
    append(head,"span","FxTwitter → TwexAPI");
    const table=append(section,"table","");table.setAttribute("aria-label","Timeline switch estimates");
    const headings=["Source","Last confirmed miss","Late posts","Checks with misses","Clean streak","Credits/day"];
    const header=append(append(table,"thead",""),"tr","");
    for(const label of headings)append(header,"th",label).scope="col";
    const body=append(table,"tbody","");
    for(const a of advice){
      const row=append(body,"tr","");
      const source=append(row,"th","");source.scope="row";
      button(source,connectorHandle({author_url:a.url}),()=>desk.showSource(section.closest(".connector-group"),a.url),"quiet");
      if(a.hours>=48)append(source,"small","Suspected stale for "+a.hours+" h");
      const values=[dateStamp(a.last_miss),formatNumber(a.missed),formatNumber(a.incidents),
        formatNumber(a.clean_checks),a.daily==null?"—":formatNumber(a.daily)];
      values.forEach((value,i)=>{
        const cell=append(row,"td",value);cell.dataset.label=headings[i+1];
        if(i===1&&a.peak>=10&&a.incidents>1)append(cell,"small",a.peak+" in one check");
        if(i===3)cell.title=plural(a.clean_checks,"consecutive clean check");
      });
    }
    const footer=append(section,"div","");footer.className="switch-total";
    append(footer,"span",plural(advice.length,"source"));
    append(footer,"strong",cost);
    button(footer,"Apply recommendations",async()=>{
      if(await confirmDashboardAction("Switch "+plural(advice.length,"source")+" to TwexAPI?",
        "Change only the timeline backend for "+advice.map(a=>connectorHandle({author_url:a.url})).join(", ")+
        ". "+cost+" for first pages. Thread and archive settings stay unchanged.","Switch to TwexAPI"))
        await send("apply",actions.apply.digest);
    }).disabled=pendingFreshness.has(id)||!!item.pending_configuration;
  }
  if(!job)return;
  const panel=document.createElement("section");tools.after(panel);
  panel.className="freshness-progress";panel.setAttribute("aria-label","Bulk freshness progress");
  const selected=selectedFreshnessReports.get(id);
  if(selected?.latest!==job.id||selected.active!==active)selectedFreshnessReports.delete(id);
  const entries=Object.values(job.sources),done=entries.filter(r=>!sweepPending(r));
  const title=append(panel,"div","");title.className="freshness-heading";
  append(title,"h4",active?"Bulk freshness · "+(item.enabled?humanLabel(job.status):"Connector paused"):
    "Last freshness run · "+humanLabel(job.status));
  title.append(dateStamp(job.started_at,"Started "));
  if(job.finished_at)title.append(dateStamp(job.finished_at,"Finished "));
  if(active){
    meter(panel,"TwexAPI · Sources settled",done.length,entries.length);
    const current=entries.find(r=>r.status==="checking")||entries.find(r=>r.status==="continuing");
    const waiting=job.wait+(job.next_at?" · "+absoluteDate(job.next_at):"");
    const status=quietText(panel,job.wait?waiting:current?sweepLabels[current.status]+" "+connectorHandle({author_url:current.url})+
      " · "+plural(current.pages,"page")+" settled":"Waiting for next source");
    status.setAttribute("role","status");
    const recent=append(panel,"div","");recent.className="freshness-recent";
    for(const r of done.sort((a,b)=>b.at.localeCompare(a.at)).slice(0,3))
      append(recent,"span",connectorHandle({author_url:r.url})+" · "+sweepLabels[r.status]);
    const buttons=append(title,"div","");buttons.className="freshness-actions";
    for(const action of [job.status==="running"?"pause":"resume","cancel"]){
      const label=humanLabel(action)+" checks";
      const control=button(buttons,label,async()=>{
        if(action==="cancel"&&!await confirmDashboardAction("Cancel remaining checks?",
          "A request already in progress can finish. Completed results and saved cursors are kept.","Cancel checks"))return;
        await send(action,actions.control);
      },"quiet");
      control.disabled=pendingFreshness.has(id)||!item.enabled&&action==="resume";
    }
  }else if(actions.retry)launch(title,"retry","Retry unresolved sources");

  const reports=append(panel,"div","");
  const renderReport=()=>{
    const chosen=selectedFreshnessReports.get(id)?.run;
    const run=jobs.find(r=>r.id===chosen)||(active?job:null);
    reports.replaceChildren();
    if(!run)return;
    const bar=append(reports,"div","");bar.className="freshness-heading";
    append(bar,"h4","Run report");
    if(jobs.length>1){
      const picker=append(bar,"select","");
      picker.setAttribute("aria-label","Freshness report history");
      for(const r of jobs){
        const name=(r===job?"Latest · ":"")+absoluteDate(r.started_at)+" · "+humanLabel(r.status);
        picker.add(new Option(name,r.id,false,r===run));
      }
      picker.onchange=()=>{
        selectedFreshnessReports.set(id,{latest:job.id,active,run:picker.value});
        renderReport();
      };
    }
    freshnessReport(reports,item,run,open);
  };
  if(!active){
    const toggle=button(title,"View report",()=>{
      if(reports.childElementCount)selectedFreshnessReports.delete(id);
      else selectedFreshnessReports.set(id,{latest:job.id,active,run:job.id});
      renderReport();
      sync();
    },"quiet");
    function sync(){
      toggle.textContent=reports.childElementCount?"Close report":"View report";
      toggle.setAttribute("aria-expanded",String(!!reports.childElementCount));
    }
    renderReport();
    sync();
  }else renderReport();
}
function nextTwexVerification(item,source){
  const f=source.freshness||{};
  if(source.configured_backend==="twexapi")return "TwexAPI is primary";
  if(!f.verification_hours)return "Off";
  if(source.protected||!item.enabled||!source.enabled)return "Paused";
  if(!twexReady)return "API key required";
  if(item.twexapi?.exhausted)return "Out of credits";
  if(f.catchup)return f.catchup.blocked?"Catch-up stalled":"After catch-up";
  if(f.check_at)return slotStamp(f.check_at);
  return f.fx_recovery?"After current window":"No check scheduled";
}
function verificationDue(item,source){
  const at=source.freshness?.check_at;
  if(source.protected)return "On hold";
  if(source.configured_backend==="twexapi")return "Already polling TwexAPI";
  const hours=source.freshness?.verification_hours;
  if(!hours)return "Off";
  if(item.twexapi?.exhausted||!twexReady)return "Unavailable";
  return !at?"After "+hours+" h of suspected gaps":at>item.status_at?slotStamp(at):"Next eligible poll";
}
function connectorMemberDetails(parent,item,source,progress,inProgress,pending,desired){
  connectorMemberFailure(parent,item,source);
  connectorCollectionMetrics(parent,source);
  if(source.routing){
    const r=source.routing;
    const check=verificationDue(item,source);
    const retry=source.protected?"":r.until>item.status_at?slotStamp(r.until,"Retry FxTwitter "):
      r.until&&source.effective_backend==="twitter"?"FxTwitter retry first":"";
    connectorFacts(parent,[["Next timeline page",source.protected?"On hold":source.effective_backend==="twexapi"?"TwexAPI":"FxTwitter"],
      ...(source.thread_policy?[["Threads on paid pages",threadPreference(source.thread_policy)]]:[]),
      ["Paid verification",check],["Free retry",retry||"—"]]).classList.add("source-routing");
  }else if(source.configured_backend==="twexapi"&&source.thread_policy){
    connectorFacts(parent,[["Timeline","TwexAPI"],["Threads on paid pages",threadPreference(source.thread_policy)]]).classList.add("source-routing");
  }else if(item.definition.kind==="twitter"){
    connectorFacts(parent,[["Timeline","FxTwitter"],["Automatic paid check",verificationDue(item,source)]]).classList.add("source-routing");
  }
  if(item.definition.kind==="youtube")connectorCaptionQueue(parent,source,item);
  let windowParent=parent;
  if(item.definition.kind==="twitter"){
    windowParent=append(parent,"section","");
    windowParent.className="x-timeline";
    append(windowParent,"div","").className="x-timeline-body";
  }
  connectorWindowStats(windowParent,source,item.generation+":"+source.author_url,item);
  archiveStatus(parent,item,source,desired);
  const polling=append(parent,"section","");
  polling.className="source-polling";
  polling.dataset.readingKey="polling";
  append(polling,"h4","Live polling");
  connectorProgress(polling,item,source,progress,inProgress,pending);
}
// The provider group is structural only: each operational panel is a sibling
// card, sharing its connector identity, tab selection and pending-removal fence.
function connectorPanel(parent,item,name,before=null){
  const panel=append(parent,"section","");
  if(before)parent.insertBefore(panel,before);
  panel.className="card connector-"+name;
  panel.dataset.scrollKey="connector-"+name+":"+item.generation;
  return panel;
}
// A status reply may contain a poll that both began and ended between two
// refreshes. Reconcile its recorded milestones in one paint, without a replay
// timer or a temporary empty state.
const pollTimeFormat=new Intl.DateTimeFormat(undefined,{timeStyle:"medium"});
const pollTime=value=>pollTimeFormat.format(new Date(value));
function pollDelay(ms){
  const seconds=Math.max(0,Math.ceil(ms/1000));
  return seconds<60?seconds+" s":seconds<3600?Math.floor(seconds/60)+" min "+seconds%60+" s":
    Math.floor(seconds/3600)+" h "+Math.floor(seconds%3600/60)+" min";
}
function pollDue(at,now){
  const ms=Date.parse(at)-now;
  if(!Number.isFinite(ms))return "";
  return ms<=0?"Due now":ms>=86400000?shortDate(at):"in "+pollDelay(ms)+" · "+pollTime(at);
}
function livePollDuration(ms){
  return ms<1000?Math.round(ms)+" ms":ms<60000?(ms/1000).toFixed(1)+" s":pollDelay(ms);
}
function pollCounts(counts){
  const names={saved:"saved",staged:"in Inbox",filtered:"filtered",duplicate:"duplicates",transient:"for delivery",
    deferred:"deferred",promoted:"promoted",suppressed:"suppressed",discarded:"discarded",existing:"existing",skipped:"skipped"};
  return Object.entries(counts||{}).filter(([key,n])=>key!=="replayed"&&n)
    .map(([key,n])=>formatNumber(n)+" "+(names[key]||key)).join(" · ");
}
function timelineDetails(page,archive=false){
  const range=page.oldest&&page.newest?(page.oldest===page.newest?absoluteDate(page.oldest):
    connectorDateRange(page.oldest,page.newest)):"";
  return ["Page "+page.number+(page.signature?" · #"+page.signature:""),
    plural(page.returned,"post")+" returned",page.filtered_reposts+" RTs filtered",
    page.other_authors?formatNumber(page.other_authors)+" from other authors":"",
    page.outside_window?formatNumber(page.outside_window)+(archive?" outside the archive dates":" outside polling window"):"",
    page.filtered_replies?formatNumber(page.filtered_replies)+(page.filtered_replies===1?" reply filtered":" replies filtered"):"",
    page.page_duplicates?plural(page.page_duplicates,"duplicate")+" on this page":"",
    page.unavailable?formatNumber(page.unavailable)+" unavailable":"",
    page.has_more===true?"More pages advertised":page.has_more===false?"No next page":"",
    range?"Returned dates "+range:"",
    !archive&&page.outside_window&&page.window_begin&&page.window_end?
      "Poll window "+connectorDateRange(page.window_begin,page.window_end):"",
    formatNumber(page.estimated_credits)+" est. credits"].filter(Boolean).join(" · ");
}
function requestMember(item,run){
  const kind=item.definition.kind;
  const members=item.authors||[];
  const member=members.find(a=>run.source_ref?a.source_ref===run.source_ref:
    run.source&&sameConnectorSource(kind,a.author_url,run.source));
  // Older feed histories have only a hostname. A response ID or a unique
  // host match can identify the feed without guessing among multiple feeds.
  const hostMatches=!run.source_ref&&isFeedKind(kind)?members.filter(a=>new URL(a.author_url).hostname===run.source):[];
  return member||(run.response_id&&hostMatches.find(a=>a.last_poll_error?.response_id===run.response_id))||
    (hostMatches.length===1?hostMatches[0]:null);
}
function pollWaitLabel(item,run){
  const backend=item.backend_telemetry?.find(b=>b.id===(run.deferred_backend||run.quota_provider));
  const reason=run.wait_reason;
  const label=reason==="hourly_cutoff"?"Hourly limit reached":reason==="cooldown"?"Rate limited":
    reason==="provider_backoff"?"Provider backoff":reason==="adaptive_backoff"?"FxTwitter retry delay":"Provider pacing";
  const usage=reason==="hourly_cutoff"&&run.request_limit?run.request_count+" / "+run.request_limit:"";
  return [backend?.label,label,usage].filter(Boolean).join(" · ");
}
function livePollView(item,run,history=false){
  const now=connectorNow(item),kind=item.definition.kind,archive=run.origin==="archive";
  const watched=requestMember(item,run);
  const source=connectorErrorSource({kind,author_url:watched?.author_url||run.source})||connectorProviderName(kind);
  const enabled=item.enabled&&(archive||run.retained||!item.authors||!run.source||watched?.enabled);
  const steps=run.steps,find=key=>steps.find(step=>step.phase===key);
  const page=find("page"),intake=find("intake"),classifier=find("classifier");
  const counts=run.counts||intake?.counts||{};
  const completed=Object.entries(counts).reduce((n,[k,v])=>n+(k==="replayed"||k==="deferred"&&run.outcome!=="complete"?0:v),0);
  const rows=[];
  function row(key,at,label,detail,tone="good",progress=null,error=null){
    rows.push({key,at,label,detail,tone,progress,error:error&&{kind,author_url:run.source,at,page:run.page,
      scope:archive?"archive":"poll",task,state:run.archive_status,...error}});
  }
  const origin=archive?"Archive":run.origin==="manual"?"Manual":"Scheduled";
  const context=[origin,run.page?"Page "+run.page:""].filter(Boolean).join(" · ");
  let state=archive?"Preparing archive":"Discovering",tone="info";
  const checking=run.code?.startsWith("scheduler_");
  const routine=!archive&&!run.retained&&run.phase==="discovery"&&routineTimelineFailure(kind,run.code);
  const warning=run.outcome==="failed"&&!archive&&!run.retained&&run.phase==="discovery"&&
    (routine||transientFailure(run.code,run.failure_count));
  const retryAt=enabled&&run.due_at&&(!history&&run.phase==="discovery"?
    discoveryRetryAt(item,run.due_at):run.due_at);
  let explained=false;
  const duration=run.restart?"Last update "+shortDate(run.updated_at):
    run.finished_at?livePollDuration(Math.max(0,Date.parse(run.finished_at)-Date.parse(run.started_at)))+" total":
    pollDelay(Math.max(0,now-Date.parse(run.started_at)))+" elapsed";
  const route=find(archive?"archive_prepare":"discovery");
  const task=route?.lookahead?(archive?"Archive lookahead":"Backfill lookahead"):({backfill:"Backfill",live:"Live poll",gap:"Gap check",
    verification:"Freshness check",privacy:"Privacy check",catchup:"TwexAPI catch-up",recovery:"Date recovery",archive:"Archive step"})[route?.workload];
  const preference=threadPreference(route?.thread_policy);
  const buffer=!run.outcome&&route?.workload==="backfill"&&watched?.backfill_queued_pages!=null&&
    route.thread_policy==="free_first"&&item.definition.settings?.archive_buffer_pages;
  const occupancy=archive&&!run.outcome&&watched?.archive?.search_buffer?archiveBufferStatus(watched.archive):
    buffer>1?watched.backfill_queued_pages+" of "+(buffer-1)+" pages buffered ahead":"";
  row("start",run.started_at,task||(archive?"Archive step":checking?"Scheduler check":run.outcome==="deferred"?"Poll requested":"Poll started"),
      [history?context:"",route?.during_live_intake?"During live intake":"",occupancy,page?.resumed?"Resuming a retained batch":"",
        route?.empty_retry?"Retrying empty page at the same cursor":route?.boundary_check?"Checking for out-of-order posts after an older page":"",
        preference?"Threads · "+preference:"",duration].filter(Boolean).join(" · "));
  for(const step of steps){
    if(step.host){
      const slot=step.phase+"-"+step.host;
      const operation=({balance:"Balance",dated_search:"Dated search",status:"Post"})[step.operation]||
        ({profile:"Profile privacy",timeline:"Timeline",thread:"Thread",media:"Media",article:"Article",listing:"Archive listing",
        feed:"Feed",records:"Records",search:"Search",posts:"Posts",comments:"Comments",parents:"Parent post"})[step.phase]||"Provider";
      const suffix=step.number>1?" · Request "+step.number:"";
      if(step.failed){
        const previous=step.last_failure||"Request failed";
        row(slot+"-previous",step.last_failed_at||step.at,"Earlier attempts",
          step.failed+" failed · Latest "+previous,"warn",null,
          {step:operation+" request",detail:previous,response_id:step.last_response_id});
      }
      const pending=!step.ended_at&&!run.outcome;
      const elapsed=Math.max(0,now-Date.parse(step.at));
      const remaining=step.seconds*1000-elapsed;
      const method=step.host==="api.twexapi.io"&&step.phase!=="request"?"POST":"GET";
      const backend=kind==="twitter"?({"api.twexapi.io":"TwexAPI","api.fxtwitter.com":"FxTwitter"})[step.host]:null;
      let detail=(backend?backend+" · ":"")+method+" "+step.host+suffix;
      if(pending){
        state="Fetching "+operation.toLowerCase();
        detail+=" · "+pollDelay(elapsed)+" elapsed · "+(remaining>0?"Timeout in "+pollDelay(remaining):"Awaiting timeout result");
      }
      if(!step.ended_at&&run.restart)detail+=" · No response recorded";
      row(slot,step.at,operation+" request",detail,pending?"info":step.ended_at?"good":"warn");
      if(step.ended_at){
        const failed=step.error||step.api_status||(!step.redirected&&step.status!==200);
        const reason=step.api_status?apiLabel(step)+" "+step.api_status+" inside HTTP 200":
          step.status?"HTTP "+step.status:step.error||"Request failed";
        const same=run.outcome==="failed"&&failed&&(step.response_id?step.response_id===run.response_id:
          step.error&&step.error===run.detail);
        const soft=same&&warning||(!archive&&(!run.outcome||run.outcome==="complete")&&
          temporaryProviderError("http_"+(step.api_status||step.status)));
        const quiet=!archive&&step.phase==="timeline"&&
          (routineTimelineFailure(kind,"http_"+(step.api_status||step.status))||same&&routine);
        if(same&&warning)explained=true;
        row(slot+"-result",step.ended_at,failed?"Request failed":step.redirected?"Redirect":"HTTP 200",
            (failed?reason+" · ":"")+livePollDuration(step.duration_ms),failed?quiet?"neutral":soft?"warn":"danger":"good",null,
            failed?{step:operation+" request",detail:reason,response_id:step.response_id,warning:!!soft,routine:quiet,
              ...(same?{retry_at:retryAt,code:run.code,phase:run.phase}:{})}:null);
        if(step.timeline)row(slot+"-page",step.ended_at,"Timeline page",timelineDetails(step.timeline,archive));
        if(!page&&!archive)state="Reading response";
      }
    }else if(step.phase==="profile_check"){
      row("profile_check",step.at,"Profile check",step.detail,"warn");
    }else if(step.phase==="fallback"){
      const target=item.backend_telemetry?.find(b=>b.id===step.target)?.label||step.target;
      row("fallback",step.at,"Fallback",step.detail+" · Switching to "+target,"warn",null,
        {step:"Fallback",detail:step.detail,warning:true,...step.failure});
    }else if(step===page){
      row("page",step.at,step.resumed?"Batch resumed":"Page checked",
        step.resumed?plural(step.total,"item")+" in retained batch":
          plural(step.total+step.replayed,"item")+" · "+step.replayed+" already seen · "+step.total+" new");
      state="Preparing intake";
    }else if(step===classifier){
      const busy=step.pending&&!run.outcome;
      row("classifier",step.at,busy?"Classifying":"Classifier",
        [busy?step.pending+" in progress":"",step.assessed?step.assessed+" assessed":"",
          step.failed?step.failed+" failed":"",step.pending&&run.outcome?"Interrupted":""].filter(Boolean).join(" · "),
        busy?"info":step.failed||step.pending?"warn":"good",null,
        step.failed?{step:"Classification",detail:step.failed+" failed during classification."}:null);
      if(busy)state="Classifying";
    }else if(step===intake){
      const active=!run.outcome;
      state=step.action?intakeAction(step.action)+
        " item "+step.index:"Processing";
      row("intake",step.at,active?"Processing":run.retained&&step.action?intakeAction(step.action):"Intake",
        run.restart?[pollCounts(counts),state].filter(Boolean).join(" · "):
        pollCounts(counts),active?"info":run.retained||run.restart?"warn":"good",
        {count:completed,total:page.total});
    }else if(step.phase==="timeline_fallback"){
      row(step.phase,step.at,"Thread unavailable","Using the buffered post as a partial capture.","warn");
    }else if(step.phase==="archive_render"){
      state="Preparing document";
      row(step.phase,step.at,"Acquisition","Preparing archive document",!run.outcome?"info":run.outcome==="complete"?"good":"warn");
    }else if(step.phase==="archive_process"&&!run.outcome){
      state="Updating archive";
    }
  }
  const ended=run.finished_at;
  if(run.privacy_check){
    state="Privacy checked";
    row("end",ended,state,run.detail);
  }else if(run.code==="protected_account"){
    tone="warn";state="Protected";
    row("end",ended,state,run.detail,tone);
  }else if(run.narrowed_search){
    tone="warn";state="Search narrowed";
    row("end",ended,state,"Retrying "+narrowedSearchRange(run.narrowed_search)+" · Fresh search without a cursor",tone);
  }else if(run.replay_pause&&archive&&run.archive_status==="running"&&run.outcome==="complete"){
    tone="warn";state="Pagination paused";
    row("end",ended,state,archiveLoopReason(run.replay_pause)+" · Processing buffered posts",tone);
  }else if(run.replay_pause&&(!archive||run.outcome!=="failed")){
    tone="warn";state=archive?"Archive paused":"Backfill paused";
    row("end",ended,state,replayWarning(run.replay_pause,archive?"archive":"backfill"),tone);
  }else if(run.buffered){
    state="Page buffered";
    row("end",ended,state,archive?plural(run.queued_pages,"page")+" ahead · Saved for archive processing":
      "Saved for backfill. Progress advances after processing.");
  }else if(run.outcome==="complete"){
    tone="good";
    if(archive){
      state=run.archive_status==="completed"?"Archive complete":"Step complete";
      row("end",ended,state,[plural(run.pages,"page"),pollCounts(counts),run.pending+" pending"].filter(Boolean).join(" · "));
    }else{
      const more=run.coverage==="continuation";
      const noun=kind==="twitter"?"post":"item";
      state=more?"Page complete":"Complete";
      if(page&&!page.resumed)state=page.total===0?"No new "+noun+"s":plural(page.total,"new "+noun);
      row("end",ended,more?"Page complete":"Poll complete",
        [more?"More pages to fetch":
          run.coverage==="provider_window"?"Provider window finished":"Coverage updated",
          run.due_at&&enabled&&!history?"Next for this source "+pollDue(run.due_at,now):""].filter(Boolean).join(" · "));
    }
  }else if(run.outcome==="failed"){
    const wait=Date.parse(retryAt)-now;
    state=warning?history||!retryAt?"Temporary failure":wait>0?"Retry in "+pollDelay(wait):"Retry due":
      run.retained?"Intake blocked":archive?"Archive error":checking?"Scheduler error":"Poll failed";
    tone=routine?"neutral":warning?"warn":"danger";
    const reason=connectorDiagnostic(run.code,run.detail);
    const blocked=intake?.index?"Item "+intake.index+" blocked":warning?"Provider error":state;
    if(!explained)row("error",ended,blocked,reason,tone,null,
      {phase:run.phase,step:run.step,code:run.code,detail:run.detail,response_id:run.response_id,retry_at:retryAt,warning,routine,
       video_id:run.video_id,next_action:run.next_action,
       failure_site:run.failure_site,item_index:intake?.index,item_total:page?.total,intake_action:intake?.action});
    const pending=page?Math.max(0,page.total-completed):null;
    const retained=run.retained?(pending==null?"Batch retained":pending+" pending · Batch retained"):"";
    const when=!retryAt?"":history?shortDate(retryAt):warning&&wait>0&&wait<86400000?
      pollTime(retryAt):pollDue(retryAt,now);
    const coverage=routine&&retryAt&&!history&&watched?.overdue_seconds!=null?
      watched.overdue_seconds?"Live poll overdue":watched.live_checked_at?"Live polling on schedule":
      watched.live_status==="initial_backfill"?"Initial backfill":"Awaiting first live check":"";
    row("next",ended,retryAt?routine?"Retry scheduled":"Retry eligible":run.archive_status==="paused"?"Archive paused":"Paused",
        [retained,when||"No automatic retry",coverage].filter(Boolean).join(" · "),routine?"neutral":"warn");
  }else if(run.outcome==="deferred"){
    const waiting=connectorBusy.has(item.generation)&&!history&&!archive;
    state=waiting?"Waiting":archive?"Archive waiting":"Deferred";tone="warn";
    const reason=archive?archiveWaitLabel(run.wait_reason,run.quota_provider,run.request_limit,run.quota_endpoint):"";
    const timed=!["allocation_disabled","allocation_too_small","live_poll_due"].includes(run.wait_reason);
    const spacing=archive&&["archive_pacing","provider_pacing"].includes(run.wait_reason);
    if(spacing)tone="neutral";
    row("end",ended,archive?"Archive waiting":run.code==="provider_pacing"?pollWaitLabel(item,run):"No source due",
        [waiting?"Manual poll waiting":reason||(run.fallback_reason?"":"No request sent"),run.fallback_reason,
         timed&&Date.parse(run.due_at)>now?(run.wait_reason==="staging_capacity"?"Space recheck ":"Eligible ")+pollDue(run.due_at,now):""].filter(Boolean).join(" · "),tone,null,
        run.fallback_reason?{step:"Fallback",detail:run.fallback_reason,warning:true,...run.fallback_error}:null);
  }else if(run.outcome==="interrupted"){
    state="Interrupted";tone="warn";
    const checkpoint=({discovery:"During discovery",archive_prepare:"Preparing archive",archive_process:"Updating archive",
      archive_request:"Preparing archive request"})[steps.at(-1)?.phase];
    const detail=run.restart?[checkpoint,"No final result was recorded before restart."].filter(Boolean).join(" · "):
      "The operation ended without a confirmed result.";
    row("end",ended,state,detail,"warn",null,{detail,step:"Last checkpoint"});
  }
  return {source,watched,context,state,tone,rows,duration,task};
}

function liveSchedulerText(item,active,stale){
  if(stale)return "Updates unavailable · Showing the last confirmed status";
  const now=connectorNow(item),health=connectorScheduler;
  if(health?.error_code)return "Scheduler check failed · "+connectorError(health.error_code);
  if(health?.delayed&&!health.checking)return "Scheduler check delayed"+(health.last_check?" · Last check "+pollTime(health.last_check):"");
  const check=health?.checking?(health.delayed?"Long-running check":"Checking"):
    health?.last_completed_check?"Checked "+pollTime(health.last_completed_check):"Starting";
  if(active)return check;
  if(!item.enabled)return "Automatic polling paused";
  const wait=(label,at)=>label+" · "+pollDue(at,now);
  if(item.scheduler_error)return wait(connectorError(item.scheduler_error.code)+" Scheduler retry",item.scheduler_error.retry_at);
  if(Date.parse(item.provider_pause_until)>now)return wait("Provider rate limit ends",item.provider_pause_until);
  if(Date.parse(item.provider_backoff_until)>now)return wait("Provider backoff ends",item.provider_backoff_until);
  const job=item.authors?.find(a=>!a.protected&&a.archive?.status==="running")?.archive;
  const noPoll=!item.due_at||item.authors&&!item.authors.some(a=>!a.protected&&(a.enabled||a.pending_batch));
  if(noPoll&&job)return archiveProgressStatus(item,job)+(job.wait?.until?" · "+pollDue(job.wait.until,now):"");
  if(noPoll)return check+" · No poll scheduled";
  if(!item.pending_batch&&Date.parse(item.provider_next_at)>Math.max(now,Date.parse(item.due_at))){
    const gate=item.backend_telemetry?.find(b=>b.next_at===item.provider_next_at);
    return wait(gate?pollWaitLabel(item,{deferred_backend:gate.id,wait_reason:gate.rate?.reason}):"Provider pacing ends",item.provider_next_at);
  }
  if(Date.parse(item.due_at)>now)return check+" · Next poll "+pollDue(item.due_at,now);
  return check+" · Poll due";
}

function pollText(el,value){
  if(el.textContent!==value)el.textContent=value;
}
function pollDetail(element,text,error){
  if(!error){
    if(element.dataset.failure){delete element.dataset.failure;element.replaceChildren();}
    pollText(element,text);
    return;
  }
  const key=JSON.stringify(error);
  if(element.dataset.failure!==key){
    element.replaceChildren();
    connectorFailureLine(element,text,error);
    element.dataset.failure=key;
  }else pollText(element.firstElementChild,text);
}
function renderPollSteps(list,rows){
  const existing=new Map([...list.children].map(node=>[node.dataset.step,node]));
  let index=0;
  for(const step of rows){
    let line=existing.get(step.key);
    if(!line){
      line=append(list,"li","");line.dataset.step=step.key;
      append(line,"span","").setAttribute("aria-hidden","true");
      append(line,"time","");append(line,"strong","");
      const body=append(line,"div","");append(body,"span","");
    }
    existing.delete(step.key);
    if(list.children[index]!==line)list.insertBefore(line,list.children[index]);
    index++;
    const [mark,time,label,body]=line.children;
    if(line.dataset.tone!==step.tone)line.dataset.tone=step.tone;
    pollText(mark,({good:"✓",info:"●",neutral:"↻",warn:"◷",danger:"!"})[step.tone]);
    if(time.dateTime!==step.at){time.dateTime=step.at;pollText(time,pollTime(step.at));}
    pollText(label,step.label);
    const progress=step.progress;
    const detail=progress?[progress.count+" of "+progress.total+" processed",step.detail].filter(Boolean).join(" · "):step.detail;
    pollDetail(body.lastElementChild,detail,step.error);
    line.onclick=step.error?event=>{
      if(!event.target.closest("button"))body.lastElementChild.querySelector("button")?.click();
    }:null;
  }
  for(const line of existing.values())line.remove();
}
function createLivePollCard(parent,item){
  const card=connectorPanel(parent,item,"live-polls");
  card.setAttribute("aria-label","Live polling");
  const header=append(card,"div","");header.className="status-title";
  append(header,"h4","Live polling");
  badge(header,"Idle","neutral");
  append(header,"time","").className="poll-freshness";
  const viewport=append(card,"div","");viewport.className="poll-viewport";viewport.tabIndex=0;
  viewport.dataset.ladder=JSON.stringify([item.generation,"telemetry"]);
  emptyState(viewport,"").setAttribute("role","status");
  append(viewport,"div","").className="poll-runs";
  const health=append(card,"div","");health.className="poll-health";
  append(health,"span","Scheduler");append(health,"span","");
  createRunHistory(card).dataset.historyKey=viewport.dataset.ladder;
  return card;
}
function syncPollSource(element,item,view,openEditor=true){
  const kind=item.definition.kind,generation=item.generation,member=view.watched;
  if(item.authors&&!member){
    if(element.firstElementChild)element.textContent=view.source;
    else pollText(element,view.source);
    return;
  }
  const route=new URLSearchParams({collection:item.definition.collection,page:"connectors-page",connector:kind,
    "connector-generation":generation});
  const state=desk.providerState(item);
  if(state.mode==="telemetry"){
    route.set("section","telemetry");
    if(state.backend!=="overview")route.set("backend",state.backend);
  }
  if(member)route.set("connector-source",member.source_ref);
  const href="#"+route;
  let link=element.firstElementChild;
  if(link?.getAttribute("href")!==href){
    element.replaceChildren();
    link=append(element,"a",view.source);link.href=href;link.className="poll-source-link";
    link.title=openEditor?"Open source settings":"Open source details";
    const open=report(()=>focusConnectorSource({kind,generation,author_key:member?.author_url},{openEditor}));
    link.onclick=event=>{
      if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
      return open(event);
    };
  }else pollText(link,view.source);
}
function syncLivePollCard(card,item){
  const all=item.live_polls||[],active=all.filter(run=>!run.outcome);
  const stale=connectorStatusStale;
  const [header,viewport,health,recent]=card.children;
  const [idle,body]=viewport.children;
  const shown=active.length?active:all.slice(0,1);
  idle.hidden=shown.length>0;
  if(!idle.hidden)pollText(idle,stale?"Current poll status unavailable.":"No poll in progress.");
  const time=header.querySelector("time");
  if(item.status_at&&time.dateTime!==item.status_at){
    time.dateTime=item.status_at;
    pollText(time,"Updated "+pollTime(item.status_at));
  }
  const problem=stale?"Status unavailable":connectorScheduler?.error_code?"Check failed":
    connectorScheduler?.delayed&&!connectorScheduler.checking?"Check delayed":null;
  const state=problem|| (active.length?plural(active.length,"active poll"):item.enabled?"Idle":"Paused");
  const pill=header.querySelector(".state-pill");
  pollText(pill,state);pill.dataset.tone=problem?"warn":active.length?"info":"neutral";
  const entries=new Map([...body.children].map(el=>[el.dataset.run,el]));
  for(const run of shown){
    const view=livePollView(item,run);
    let entry=entries.get(run.id);
    if(!entry){
      entry=append(body,"div","");entry.dataset.run=run.id;
      const title=append(entry,"div","");title.className="poll-run-heading";
      append(title,"span","");append(title,"strong","");append(title,"span","");
      badge(title,"","neutral").setAttribute("role","status");
      append(entry,"ol","").className="progress-ladder poll-steps";
    }
    entries.delete(run.id);
    const title=entry.firstElementChild.children;
    pollText(title[0],run.outcome?"Last run":stale?"Last seen":"Now");
    syncPollSource(title[1],item,view);pollText(title[2],view.context);
    pollText(title[3],stale?"Unconfirmed":view.state);
    title[3].dataset.tone=stale?"neutral":view.tone;
    renderPollSteps(entry.lastElementChild,view.rows);
  }
  for(const entry of entries.values())entry.remove();
  const warning=stale||connectorScheduler?.delayed||connectorScheduler?.error_code;
  health.classList.toggle("warning-text",!!warning);
  const schedulerError=connectorScheduler?.error_code?
    {code:connectorScheduler.error_code,at:connectorScheduler.last_check}:
    !active.length&&item.enabled&&!connectorScheduler?.delayed?item.scheduler_error:null;
  pollDetail(health.lastElementChild,liveSchedulerText(item,active.length,stale),
    !stale&&schedulerError&&{kind:item.definition.kind,step:"Scheduler check",...schedulerError});
  syncRunHistory(recent,item,all.filter(run=>run.outcome));
}

function createRunHistory(parent,local=false){
  const recent=append(parent,"section","");
  recent.className="run-history "+(local?"source-history":"poll-history");
  const heading=append(recent,"h5","");
  append(heading,"strong","Recent polls");
  append(heading,"span","");
  const button=append(heading,"button","");
  button.type="button";button.hidden=true;
  const list=append(recent,"div","");
  list.tabIndex=0;
  list.setAttribute("aria-label","Recent poll history");
  button.onclick=()=>{list.scrollTop=0;recent.refresh();};
  list.onscroll=()=>{if(!list.scrollTop&&!button.hidden)recent.refresh();};
  return recent;
}

function syncRunHistory(recent,item,history){
  const list=recent.lastElementChild;
  const [,notice,button]=recent.firstElementChild.children;
  recent.refresh=()=>syncRunHistory(recent,item,history);
  const previous=new Map([...list.children].map(el=>[el.dataset.run,el]));
  // Keep the snapshot the reader is inspecting, even if the server has
  // already evicted the oldest visible entry.
  const sheet=recent.classList.contains("author-log");
  if(list.scrollTop>0&&previous.size){
    const count=history.filter(run=>!previous.has(run.id)).length;
    const finished=sheet&&history.some(run=>run.outcome&&previous.get(run.id)?.settled===false);
    button.hidden=!count&&!finished;
    if(!button.hidden)pollText(button,count?plural(count,"new run")+" ↑":"Updated runs ↑");
    return;
  }
  button.hidden=true;
  list.classList.toggle("no-polls",!history.length);
  const interrupted=history.find(run=>run.restart);
  notice.hidden=!interrupted;
  if(interrupted)pollText(notice,"Interrupted before restart · "+shortDate(interrupted.updated_at));
  history.forEach((run,index)=>{
    const view=livePollView(item,run,!!run.outcome);
    let record=previous.get(run.id);
    if(!record){
      record=append(list,"details","");
      record.dataset.run=run.id;
      record.open=sheet?!run.outcome:index===0;
      record.ontoggle=()=>{if(!record.open)record.autoOpen=false;};
      record.autoOpen=record.open;
      const summary=append(record,"summary","");
      append(summary,"time",pollTime(run.started_at));
      if(recent.classList.contains("poll-history")){
        syncPollSource(append(summary,"span",""),item,view);
      }
      if(sheet)append(summary,"span",activityLane(run)).className="activity-lane";
      append(summary,"span","");
      append(record,"ol","").className="progress-ladder poll-steps";
    }
    if(!record.settled){
      const summary=record.firstElementChild;
      const request=run.steps.find(s=>s.timeline)||run.steps.find(s=>s.host);
      const provider=run.code==="provider_pacing"?pollWaitLabel(item,run):({"api.twexapi.io":"TwexAPI","api.fxtwitter.com":"FxTwitter"})[request?.host]||request?.host;
      const credits=request?.timeline?.estimated_credits;
      const operation=sheet&&run.origin==="archive"?
        [view.task==="Archive lookahead"?"Lookahead":"",run.page?"Page "+run.page:""]:
        [sheet&&view.task==="Live poll"?"":view.task,view.context];
      pollText(summary.lastElementChild,[...operation,provider,view.state,credits!=null?formatNumber(credits)+" est. credits":"",
        view.duration].filter(Boolean).join(" · "));
      summary.dataset.tone=view.tone;
      renderPollSteps(record.lastElementChild,view.rows);
      record.settled=!!run.outcome;
    }
    if(index&&record.autoOpen&&run.outcome)record.open=false;
    if(list.children[index]!==record)list.insertBefore(record,list.children[index]);
    previous.delete(run.id);
  });
  for(const record of previous.values())record.remove();
}
function syncLivePolls(items){
  syncAuthorTimeline(items);
  const byGeneration=new Map(items.map(item=>[item.generation,item]));
  // Live changes bypass the main card render, including while an editor is open.
  const active=new Map(),bySource=new Map();
  for(const list of field("connector-list").querySelectorAll(".source-steps")){
    const item=byGeneration.get(list.dataset.generation);
    if(!item)continue;
    if(!active.has(item))active.set(item,(item.live_polls||[]).filter(run=>!run.outcome)
      .map(run=>({id:run.id,archive:run.origin==="archive",view:livePollView(item,run)})));
    const archive=list.dataset.operation==="archive";
    const matches=active.get(item).filter(entry=>entry.archive===archive&&
      (!list.dataset.source||entry.view.watched?.author_url===list.dataset.source));
    let visible=matches.flatMap(({id,view})=>view.rows.map(row=>({...row,key:id+"-"+row.key})));
    if(!archive&&list.dataset.source){
      if(!bySource.has(item)){
        const groups=new Map(),runs=new Map();
        for(const run of [...(item.source_runs||[]),...(item.live_polls||[])])
          if(run.outcome)runs.set(run.id,run);
        for(const run of [...runs.values()].sort((a,b)=>b.finished_at.localeCompare(a.finished_at))){
          const key=requestMember(item,run)?.author_url;
          if(!groups.has(key))groups.set(key,[]);
          if(groups.get(key).length<(item.history_limit||10))groups.get(key).push(run);
        }
        bySource.set(item,groups);
      }
      const history=bySource.get(item).get(list.dataset.source)||[];
      const panel=list.parentElement.nextElementSibling;
      if(panel?.classList.contains("source-history"))syncRunHistory(panel,item,history);
      const last=history.find(run=>run.origin!=="archive");
      if(!visible.length&&last)visible=livePollView(item,last,true).rows;
    }
    if(!visible.length&&list.fallbackStep)visible=[list.fallbackStep];
    list.hidden=!visible.length;
    renderPollSteps(list,visible);
  }
  for(const card of field("connector-list").querySelectorAll(".connector-live-polls")){
    const item=byGeneration.get(card.parentElement.dataset.generation);
    if(item)syncLivePollCard(card,item);
  }
}

function backendRates(body,b,item){
  const r=b.rate;
  if(!r)return;
  const auto=r.automatic,manual=r.overrides;
  connectorFacts(body,[
    ["Automatic rate",auto?.requests_per_hour?rateText(auto.requests_per_hour):"—"],
    ...(b.id==="twexapi"||auto&&"tier" in auto?[["Detected plan",auto?.tier?humanLabel(auto.tier):manual?.requests_per_hour?"Unknown · Manual limits":"Unknown · Starter defaults"],
      ["Reported limit",auto?.reported_per_minute?formatNumber(auto.reported_per_minute)+"/min":"—"]]:[]),
    ["Configured rate",rateText(r.configured_per_hour)+(manual?.requests_per_hour?" · Manual":" · Auto")],
    ["Effective rate",rateText(r.effective_per_hour)],
    ...Object.entries(r.endpoints||{}).flatMap(([name,value])=>[
      [humanLabel(name)+" limit",rateText(value)+(manual?.endpoints?.[name]?" · Manual":" · Auto")],
      ["Next "+name+" slot",r.endpoint_next_at?.[name]>item.status_at?slotStamp(r.endpoint_next_at[name]):"Now"]]),
    ...(!b.quota?[["Requests this hour",formatNumber(r.attempts)]]:[]),
    ["Configured page gap",r.page_gap_seconds?Number(r.page_gap_seconds.toFixed(3))+" s":"—"],
    ["Minimum request gap",r.interval_seconds?Number(r.interval_seconds.toFixed(2))+" s":"None"],
    ["Concurrent requests",r.concurrency+(manual?.concurrency?" · Manual":" · Auto")],
    ["Rate status",r.reason?humanLabel(r.reason):"Normal"],
    ["Recovery",r.level?r.successes+" / "+r.recovery_successes+" successes":"—"],
    ["Next request",b.next_at>item.status_at?slotStamp(b.next_at):"Now"]]);
  if(auto?.presets&&!auto.tier&&!manual?.requests_per_hour)
    quietText(body,"No plan detected. Using Starter limits. For Mini (1 QPS) or another plan, choose Edit request limit → Plan preset.");
  if(b.id==="twitter"&&manual?.requests_per_hour<auto?.requests_per_hour)
    quietText(body,"This manual cap includes thread and post lookups. Set Hourly request limit to Auto for "+
      formatNumber(auto.requests_per_hour)+" requests per hour. The profile page gap stays in effect.");
  button(body,"Edit request limit",()=>editArchiveQuota(b.quota||{
    provider:b.id,requests_per_hour:r.configured_per_hour,share_percent:0,rate:r},b.label,!b.quota),"quiet");
}
function backendTelemetry(row,item,before){
  const services=item.backend_telemetry;
  delete row.selectBackend;
  const provider=desk.providerState(item);
  if(!(services?.length>1))provider.backend="overview";
  if(!services?.length){delete row.dataset.backend;return;}
  const panel=connectorPanel(row,item,"backends",before);
  if(services.length===1){
    delete row.dataset.backend;
    append(panel,"h4","Request limits");
    backendRates(panel,services[0],item);
    return;
  }
  const tabs=append(panel,"nav","");tabs.className="desk-tabs";tabs.setAttribute("aria-label","Backend telemetry");
  const body=append(panel,"div","");
  const rate=c=>c.requests?((1-(c.failed||0)/c.requests)*100).toFixed(1)+"%":"—";
  const state=b=>b.rate?.reason==="hourly_cutoff"?"Hourly limit reached":b.pause_until?"Rate limited":b.backoff_until?"Backing off":
    item[b.id]?.exhausted?"Out of credits":item[b.id]?.problem==="key"?"Check key":
    b.active?"Polling":b.next_at>item.status_at?"Pacing":b.counts.requests?"Ready":"Idle";
  function select(id){
    const b=services.find(s=>s.id===id);
    provider.backend=row.dataset.backend=b?.id||"overview";
    for(const control of tabs.children)control.setAttribute("aria-pressed",String(control.dataset.service===row.dataset.backend));
    body.replaceChildren();
    if(!b){
      tableRows(body,"Backend comparison",["Backend","Status","Configured / effective per hour","Requests · 24h","Success","Live / archive · this hour","Next live slot","Credits"],
        services.map(s=>[s.label,state(s),s.rate?s.rate.configured_per_hour+" / "+s.rate.effective_per_hour:"—",s.counts.requests||0,rate(s.counts),
          s.quota?s.quota.live_attempts+" / "+s.quota.archive_attempts:"—",
          s.next_at>item.status_at?slotStamp(s.next_at):"Now",item[s.id]?.credits??"—"])).classList.add("backend-comparison");
      const routed=(item.authors||[]).filter(a=>a.routing);
      if(routed.length)tableRows(body,"FxTwitter with TwexAPI fallback · cumulative estimates",
        ["Author","Next route","Free pages","Est. credits avoided","Fallbacks","Checks","Late discoveries"],
        routed.map(a=>[a.author_url.split("/").pop(),a.effective_backend==="twexapi"?"TwexAPI":"FxTwitter",
          a.routing.fx_pages||0,a.routing.estimated_saved||0,a.routing.fallbacks||0,a.routing.checks||0,a.routing.missed||0]));
      if(routed.length)quietText(body,"Gross estimate at 5 credits per FxTwitter result. Checks and retries cost extra. Late discoveries may include edits.");
      const total=key=>services.reduce((sum,s)=>sum+(s.counts[key]||0),0);
      const n=total("fallbacks");
      quietText(body,"Fallback requests · "+n+" in 24h"+(n?" · "+(n-total("fallback_failed"))+" succeeded":""));
      return;
    }
    backendRates(body,b,item);
    const c=b.counts,q=b.quota,t=item[b.id];
    connectorFacts(body,[["Status",state(b)],["Configured sources",b.sources],["Success · 24h",rate(c)],
      ["Previous 7 days",rate(b.baseline)],["Mean latency",c.requests?livePollDuration(c.ms/c.requests):"—"],
      ["Live / archive · 24h",(c.live||0)+" / "+(c.archive||0)],["Fallback requests",c.fallbacks||0],
      ["Next live slot",b.next_at>item.status_at?slotStamp(b.next_at):"Now"],
      ...(q?[["Requests this hour",(q.live_attempts+q.archive_attempts)+" / "+q.effective_requests_per_hour],
             ["Archive this hour",q.archive_attempts+" / "+q.archive_limit],
             ["Archive eligibility",!q.wait_reason?"Now":q.available_at>item.status_at?
               slotStamp(q.available_at,humanLabel(q.wait_reason)+" · "):humanLabel(q.wait_reason)]]:[])]);
    if(b.id==="twexapi"){
      const line=quietText(body,(t?.credits==null?"Balance unavailable":formatNumber(t.credits)+" credits")+" · ");
      const topUp=append(line,"a","Top up at TwexAPI");topUp.href="https://twexapi.io/dashboard";topUp.target="_blank";topUp.rel="noopener noreferrer";
      balanceControls(body,t);
    }
    const end=Math.floor(Date.parse(item.status_at)/3600000);
    connectorActivity(body,{buckets:b.hourly.map((h,i)=>({start:new Date((end-23+i)*3600000).toISOString(),
      ok:(h.requests||0)-(h.failed||0),failed:h.failed||0,poll_errors:0}))},item.generation+"-"+b.id);
    const failures=Object.entries(c).filter(([key])=>key.startsWith("error/"));
    quietText(body,failures.length?failures.map(([key,n])=>key.slice(6)+" × "+n).join(" · "):"No failed requests").classList.add(failures.length?"warning-text":"muted");
    append(body,"h5","Recent requests");
    const requests=tableRows(body,"Recent backend requests",["When","Source","Lane","Operation","Result","Duration","Timeline page"],
      b.recent.map(r=>[dateStamp(r.at),r.source,humanLabel(r.lane)+(r.fallback?" · fallback":""),humanLabel(r.phase),
        r.error?connectorFailureLine(document.createDocumentFragment(),r.error,{...r,detail:r.error,scope:r.lane}):"OK",
        livePollDuration(r.duration_ms),r.timeline?timelineDetails(r.timeline,r.lane==="archive"):"—"]),(tr,index)=>{
          const request=b.recent[index];
          if(request.source)syncPollSource(tr.cells[1],item,{source:request.source,watched:requestMember(item,request)},!item.authors);
        });
    requests.classList.add("backend-requests");
    if(!b.recent.length)quietText(requests,"No requests recorded in the last 24 hours.");
  }
  for(const {id,label} of [{id:"overview",label:"Overview"},...services]){
    const control=button(tabs,label,()=>visitDashboardView(()=>{
      select(id);desk.rememberProvider(item);rememberNavigation();
    }));control.dataset.service=id;
  }
  row.selectBackend=select;
  select(provider.backend);
}
function connectorPollStatus(parent,item,running,focusedStamp=null,before=null){
  const authors=Array.isArray(item.authors)?item.authors:null;
  const noun=authors?watchMemberNoun(item.definition.kind):"source";
  const sources=authors||[item];
  const active=item.enabled?sources.filter(s=>s.enabled&&!s.protected):[];
  const errors=sources.filter(s=>s.error_code);
  const activeErrors=active.filter(s=>s.error_code);
  const overdue=active.filter(s=>s.overdue_seconds>0);
  const initial=active.filter(s=>s.live_status==="initial_backfill");
  const awaiting=active.filter(s=>!s.live_checked_at&&s.live_status!=="initial_backfill");
  const latest=key=>sources.map(s=>s[key]).filter(Boolean).sort().at(-1);
  const section=connectorPanel(parent,item,"poll-status",before);
  section.setAttribute("aria-label","Network and polling status");
  const heading=append(section,"div","");heading.className="status-title";
  append(heading,"h4","Network / polling status");
  const health=item.poll_health;
  const [state,tone]=health?xHealthBadge(health):item.scheduler_error?["Scheduler error","danger"]:item.provider_pause_until?["Provider rate limited","danger"]:
    activeErrors.some(source=>!retryWarning(source))?["Polling errors","danger"]:
    item.provider_backoff_until?["Provider backoff","warn"]:activeErrors.length?["Retry pending","warn"]:
    item.pending_batch?["Pending batch","warn"]:
    overdue.length?["Polling overdue","warn"]:running?["Polling","warn"]:
    !active.length?["Paused","neutral"]:initial.length===active.length?["Initial backfill","neutral"]:
    awaiting.length?["Awaiting first live check","neutral"]:
    ["OK","good"];
  // Routine polling, overdue coverage and an isolated error are visible in
  // the badge; reserve the card border for repeated unresolved active failures.
  section.dataset.persistentError=String(health?tone==="danger":activeErrors.some(source=>source.failure_count>=persistentPollFailures));
  badge(heading,state,tone);
  if(health&&item.provider_pause_until)badge(heading,"Provider rate limited","warn");
  const success=health?health.last_success:latest("last_success"),attempt=latest("last_attempt");
  const checked=active.map(s=>s.live_checked_at).filter(Boolean).sort().at(-1);
  const next=active.filter(s=>s.live_due_at).sort((a,b)=>Date.parse(a.live_due_at)-Date.parse(b.live_due_at))[0];
  const published=active.map(s=>s.discovery?.latest_published_at).filter(Boolean).sort().at(-1);
  const gaps=active.filter(hasHistoryGap).length;
  const importing=active.filter(s=>s.live_status==="initial_backfill"||s.history_retry||s.archive?.status==="running").length;
  const worstOverdue=Math.max(0,...overdue.map(source=>source.overdue_seconds));
  const monitored=active.length-initial.length;
  const facts=[
    ["Last live check",checked?compactStamp(checked):initial.length&&!monitored?"Initial backfill":"Never"],
    ["Next live poll",next?nextLivePoll(item,next,false):!active.length?"Paused":initial.length&&!monitored?
      "After backfill":active.length===1?nextLivePoll(item,active[0],running):"After current work"],
    ["Latest post",published?compactStamp(published):"—"],
    ["Historical coverage",importing+" importing · "+gaps+" with unverified dates"],
    ["Last successful page",success?compactStamp(success):"Never"],
    ["Last attempt",attempt?compactStamp(attempt):"Never"]];
  if(health)facts.push(["Retrying",plural(health.retrying,"author")]);
  if(health)facts.push(["Post freshness",freshnessSummary(health),health.suspected||health.behind?"warn":"neutral"]);
  facts.push(["Live poll overdue",monitored?overdue.length+" of "+plural(monitored,noun)+
    (worstOverdue?" · worst "+connectorMinutes(Math.ceil(worstOverdue/60)):""):initial.length?"Initial backfill":"No active sources",
    worstOverdue?"warn":null]);
  const pollFacts=connectorFacts(section,facts);
  pollFacts.lastElementChild.title="Time beyond each source’s allowed interval since its last live check or monitoring start. Excludes initial backfills, paused and protected sources.";
  const problems=[];
  if(health&&xHealthDetail(health))problems.push(xHealthDetail(health));
  const unresolvedSources=health?activeErrors.filter(s=>!s.provider_retry):errors;
  if(authors&&unresolvedSources.length)problems.push(unresolvedSources.length+" of "+plural((health?active:authors).length,noun)+" with unresolved poll errors");
  const worst=(health?unresolvedSources:sources).reduce((a,b)=>(b.failure_count||0)>(a?.failure_count||0)?b:a,null);
  if(worst)problems.push(worst.failure_count+" consecutive failure"+(worst.failure_count===1?"":"s")+
    (authors?" ("+connectorHandle(worst)+")":""));
  if(authors&&awaiting.length)problems.push(awaiting.length+" awaiting first live check");
  if(problems.length)quietText(section,problems.join(" · "));
  if(item.provider_pause_until)
    quietText(section,dateStamp(item.provider_pause_until,"Provider cooldown until ")).classList.add("warning-text");
  else if(item.provider_backoff_until)
    quietText(section,dateStamp(item.provider_backoff_until,"Retrying after ")).classList.add(health?"muted":"warning-text");
  if(item.scheduler_error)quietText(section,connectorError(item.scheduler_error.code)+
    (item.enabled?" Retrying "+shortDate(item.scheduler_error.retry_at)+".":"")).classList.add("warning-text");
  const unresolved=errors.slice().sort((a,b)=>(b.last_attempt||"").localeCompare(a.last_attempt||""))[0];
  const last=item.last_poll_error;
  if(!authors&&(last||unresolved)){
    const kind=item.definition.kind;
    const current=last&&errors.find(s=>s.error_code===last.code);
    const error=last?{...last,kind}:{kind,code:unresolved.error_code,at:unresolved.last_attempt};
    error.warning=temporaryProviderError(error.code)&&error.phase!=="admission"&&(!current||retryWarning(current));
    const who=connectorErrorSource(error);
    const time=last?.at?shortDate(last.at):unresolved?.last_attempt?"attempt "+shortDate(unresolved.last_attempt):null;
    const diagnostic=append(section,"div","");diagnostic.className="connector-last-error";
    append(diagnostic,"strong",(current||!last?"Last error":"Last recorded error")+
      (who?" · "+who:"")+(time?" · "+time:""));
    connectorFailureLine(diagnostic,connectorDiagnostic(error.code,error.detail),error);
    if(last?.phase==="admission")quietText(diagnostic,"Admission failed.");
    if(unresolved&&!current&&last)
      quietText(diagnostic,(connectorHandle(unresolved)||"Current error")+": "+connectorError(unresolved.error_code));
    const retry=current||unresolved;
    if(retry&&item.enabled&&(retry.enabled||retry.pending_batch)){
      const [label,value,tone]=connectorDue(item,retry);
      const line=quietText(diagnostic,label+(connectorHandle(retry)?" for "+connectorHandle(retry):"")+": "+value);
      if(tone==="warn")line.classList.add("warning-text");
    }
  }
  if(item.twexapi){
    const t=item.twexapi;
    const balance=t.credits==null?"Balance unavailable":formatNumber(t.credits)+" credits as of "+shortDate(t.checked_at);
    const line=quietText(section,"TwexAPI · "+balance);
    if(t.exhausted||t.problem==="key"){
      line.classList.add("warning-text");
      line.append(t.exhausted?" · Using FxTwitter. Top up at ":" · Using FxTwitter. Check the API key in Settings → Credentials. ");
      const link=append(line,"a","TwexAPI dashboard");
      link.href="https://twexapi.io/dashboard";link.target="_blank";link.rel="noopener noreferrer";
    }
  }
  if(item.timeline_reliability)timelineReliability(section,item.timeline_reliability,!!item.twexapi);
  connectorActivity(section,item.poll_activity,item.generation,focusedStamp,last,item.definition.kind,sources);
}
function liveCheckValue(source){
  const suffix=source.overdue_seconds>0?" · "+connectorMinutes(Math.ceil(source.overdue_seconds/60))+" overdue":"";
  if(source.live_checked_at)return compactStamp(source.live_checked_at,"",suffix);
  return source.live_status==="initial_backfill"?"Initial backfill":"Never"+suffix;
}
function liveCheckHelp(source){
  if(source.live_status==="initial_backfill")return "Live monitoring starts after the initial backfill.";
  const target=source.coverage_target_seconds;
  return "Cutoff of the latest validated live check, including empty results. Historical pages and intake retries do not advance it."+
    (source.window_begin?" A polling window is still open.":"")+
    (target?" Overdue after "+connectorMinutes(Math.ceil(target/60))+" without a live check while enabled.":"");
}
function nextLivePoll(item,source,running){
  if(source.protected)return "Paused · protected";
  if(source.queued_addition)return "—";
  if(!item.enabled||!source.enabled)return "Paused";
  if(source.live_status==="initial_backfill")return "After backfill";
  if(!source.live_due_at){
    if(source.window_summary?.reconcile&&source.window_begin)return "After gap check";
    if(source.pending_batch)return "After intake";
    if(source.window_begin)return running?"In progress":"After current window";
    return "Not scheduled";
  }
  if(source.live_due_at!==source.due_at)return slotStamp(source.live_due_at);
  return connectorDue(item,source,running,slotStamp)[1];
}
function latestPostValue(source){
  const at=source.discovery?.latest_published_at;
  return at?compactStamp(at):source.intake_progress?.discovered?"Date unavailable":"No posts discovered";
}
function latestPostHelp(source){
  const d=source.discovery||{};
  const origin={live:"live polling",history:"historical pagination",gap:"gap recovery",verification:"TwexAPI verification"}[d.latest_origin];
  const published=d.latest_published_at;
  return (published?"Published "+exactDateFormat.format(new Date(published)):"Publication time of the newest discovered post")+
    (origin&&d.latest_observed_at?" · Discovered "+exactDateFormat.format(new Date(d.latest_observed_at))+" during "+origin:
      ". This is the publication time. The discovery time was not recorded.");
}
function hasHistoryGap(source){
  return !!(source.verify_since||source.history_shortfall||source.gap_detected);
}
function historySummary(source){
  const scan=source.window_summary;
  const backfill=source.history_retry||scan?.initial_backfill&&source.window_begin;
  const archive=source.archive;
  const parts=[];
  if(backfill||source.live_status==="initial_backfill")parts.push(source.history_retry?.replay_pause?"Backfill paused":"Backfill");
  if(archive?.status)parts.push((archive.recovery?"Recovery":"Archive")+" · "+humanLabel(archive.status));
  const reached=[source.backfill_range?.reached_at,source.history_retry?.reached_at,
    scan?.initial_backfill&&scan.reached_at,archive?.oldest_at,archive?.searched_to].filter(Boolean).sort()[0];
  if(reached)parts.push("Reached "+documentDate(reached));
  if(hasHistoryGap(source))parts.push("Unverified dates");
  return parts.join(" · ")||"—";
}
function monitoringFacts(parent,item,source,running){
  const facts=connectorFacts(parent,[
    ["Last live check",liveCheckValue(source),source.overdue_seconds>0?"warn":null],
    ["Next live poll",nextLivePoll(item,source,running)],
    ["Latest post",latestPostValue(source)],
    ["Historical coverage",historySummary(source),hasHistoryGap(source)?"warn":null]]);
  facts.firstElementChild.title=liveCheckHelp(source);
}
function acceptedBreakdown(value){
  return [[value.saved_only,"saved only"],[value.saved_and_forwarded,"saved & forwarded"],[value.forwarded_only,"forwarded only"]]
    .filter(([n])=>n>0).map(([n,label])=>formatNumber(n)+" "+label).join(" · ");
}
function connectorIntakeRow(parent,source,summary=null){
  const progress=source.intake_progress;
  const ledger=source.intake_totals||{};
  // Consistent core headings keep adjacent connector/author cards comparable.
  const counts={saved:0,staged:0,filtered:0,transient:0,duplicate:0,discarded:0,suppressed:0};
  for(const key of Object.keys(counts))counts[key]=ledger[key]||0;
  for(const [key,value] of Object.entries(ledger))if(!(key in counts)&&value)counts[key]=value;
  const totals={...(progress?{discovered:progress.discovered}:{}),...counts,awaiting_intake:progress?.pending??0,
    ...(source.channel_id||source.definition?.kind==="youtube"||progress?.waiting_captions?{waiting_captions:progress?.waiting_captions||0}:{})};
  const combined=summary&&source.acceptance&&progress?.discovered===source.acceptance.discovered;
  if(combined)delete totals.discovered;
  const row=countsRow(parent,totals,{...connectorCountLabels,discovered:"Discovered",saved:"Saved directly",awaiting_intake:"Awaiting intake",waiting_captions:"Waiting for captions / replay"});
  row.classList.add("intake-strip");
  if(progress?.pending)row.querySelector('[data-metric="awaiting_intake"] strong').classList.add("warning-text");
  const acceptance=source.acceptance;
  if(acceptance){
    const metric=append(summary||row,"div","");metric.className="connector-accepted-metric";
    const {accepted,discovered,unattributed}=acceptance;
    append(metric,"span",combined?"Accepted / discovered":"Accepted");
    const values=append(metric,"div","");
    const rate=discovered?Math.round(100*accepted/discovered)+"%":"";
    const prefix=(unattributed?"≥":"")+formatNumber(accepted)+" / ";
    const percent=rate?" ("+(unattributed?"≥":"")+rate+")":"";
    if(combined){
      const ratio=append(values,"b",prefix);ratio.className="source-ratio";
      const denominator=append(ratio,"span","");denominator.dataset.metric="discovered";
      append(denominator,"strong",formatNumber(discovered));
      ratio.append(percent);
    }else append(values,"strong",prefix+formatNumber(discovered)+percent);
    if(acceptance.by_post_type){
      const breakdown=append(values,"div","");breakdown.className="acceptance-by-type";
      for(const [key,label] of [["post","Posts"],["reply","Replies"]]){
        const typed=acceptance.by_post_type[key];
        if(!typed)continue;
        const rate=typed.discovered?" ("+Math.round(100*typed.accepted/typed.discovered)+"%)":"";
        append(breakdown,"span",label);
        append(breakdown,"b",formatNumber(typed.accepted)+" / "+formatNumber(typed.discovered)+rate);
      }
      const missing=acceptance.by_post_type.unknown?.discovered||0;
      breakdown.title="Accepted / discovered revisions by verified focal post type."+
        (missing?" Breakdown covers "+formatNumber(discovered-missing)+" of "+formatNumber(discovered)+" discovered items; remaining source metadata is unavailable.":"");
      if(missing)append(values,"span","Type breakdown: "+formatNumber(discovered-missing)+" / "+formatNumber(discovered)).className="acceptance-type-coverage";
    }
    const reviewCounts=[[acceptance.discarded,"discarded"],[acceptance.pending_review,"awaiting review"],
      [acceptance.set_aside,"set aside"],[acceptance.evicted,"removed automatically"]]
      .filter(([count])=>count>0).map(([count,label])=>formatNumber(count)+" "+label);
    const savedOnly=summary&&accepted>0&&acceptance.saved_only===accepted&&accepted===counts.saved;
    const acceptedNotes=savedOnly?"":acceptedBreakdown(acceptance);
    if(acceptedNotes||reviewCounts.length){
      const notes=append(values,"div","");notes.className="acceptance-notes";
      if(acceptedNotes)append(notes,"span",acceptedNotes);
      if(reviewCounts.length)append(notes,"span",reviewCounts.join(" · "));
    }
    metric.title=(savedOnly?"All accepted items were saved without forwarding. ":"")+"Accepted out of all discovered item revisions, including uploads waiting for captions, pending intake, pending reviews, duplicates and suppressed items in the denominator. Forwarded counts delivery admission or approval, not consumer acknowledgment."+
      (unattributed?" "+formatNumber(unattributed)+" older item revisions lack complete author attribution.":"");
  }
  row.dataset.coreOnly=String(!!progress&&Object.keys(totals).length===6&&!!acceptance);
}
function connectorCollectionMetrics(parent,item,{flat=false}={}){
  const section=flat?connectorPanel(parent,item,"collection-metrics"):statSection(parent,"Collection reliability");
  section.classList.add("connector-collection-metrics");
  if(flat)panelHeading(section,"Collection reliability","h4");
  if(!flat){
    const columns=append(section,"div","");columns.className="source-results";
    const summary=item.acceptance?append(columns,"div",""):null;
    if(summary)summary.className="source-acceptance";
    const intake=statSection(columns,"Intake outcomes",{flat:true});
    connectorIntakeRow(intake,item,summary);
    if(connectorClassifier?.config?.enabled)classificationCounts(columns,item.classification);
    return section;
  }
  connectorIntakeRow(section,item);
  if(item.definition?.kind==="youtube"){
    const queue=item.authors.flatMap(channel=>channel.caption_queue||[]);
    if(queue.length)quietText(section,captionQueueSummary(queue,item.definition.settings.caption_delay_seconds,connectorNow(item)));
  }
  if(connectorClassifier?.config?.enabled)classificationCounts(section,item.classification);
  return section;
}
function connectorDisplaySignature(items){
  // Idle pacing timestamps, precise coverage ages and status timestamps
  // change every refresh even when nothing displayed changes. Avoid
  // replacing the interactive DOM for those invisible changes.
  const view=items.map(item=>{
    const {status_at,provider_next_at,live_polls,source_runs,...stable}=item;
    const dueState=source=>connectorDue(item,source);
    const future=value=>value>status_at?value:null;
    return {...stable,backend_telemetry:item.backend_telemetry?.map(b=>({...b,next_at:future(b.next_at),
      quota:b.quota&&{...b.quota,available_at:future(b.quota.available_at)}})),provider_next_at:Date.parse(provider_next_at)>connectorNow(item)?provider_next_at:null,
      due_state:dueState(item),authors:item.authors?.map(a=>({...a,provider_next_at:future(a.provider_next_at),due_state:dueState(a),
        caption_ready:a.caption_queue?.map(upload=>Date.parse(upload.eligible_at)<=connectorNow(item))})),
      twitter_totals:item.definition.kind==="twitter"?item.authors.map(a=>sourceProfile(twitterEndpoint(a))):null,
      feed_names:isFeedKind(item.definition.kind)?item.authors.map(a=>rssFeedName(a.endpoint,item.definition.kind)):null,
      youtube_profiles:item.definition.kind==="youtube"?editableConnectorDefinition(item).settings.channels.map(a=>sourceProfile(youtubeEndpoint(a))):null};
  });
  return JSON.stringify([view,twexReady,connectorClassifier?.revision,[...connectorBusy],[...connectorControlsBusy],
    [...archiveControlsBusy],[...connectorPollAuthor]],(key,value)=>
    key==="coverage_lag_seconds"&&value!=null?Math.floor(value/60):
      key==="overdue_seconds"&&value!=null?Math.ceil(value/60):value);
}
function beginConnectorEditor(panel,launch,openLabel,closeLabel){
  if(connectorEditPanel?.isConnected&&connectorEditPanel.querySelector("form")||authorDrafts.size)
    throw Error("Save or cancel the open connector editor first.");
  connectorEditPanel=panel;panel.replaceChildren();
  classifierSignature="";
  for(const control of document.querySelectorAll("#connector-list button:not([data-provider-view],.table-sort,.source-open,.dialog-close,.run-history button,.connector-live-polls button),#connector-new"))control.disabled=true;
  panelToggleState(launch,true,openLabel,closeLabel);launch.disabled=false;
  renderConnectorClassifier(connectorClassifier);
}
function closeConnectorEditor(){
  const panel=connectorEditPanel,returnTo=panel?.dataset.returnTo||"#connector-new";
  return preserveViewport(()=>{
    connectorEditPanel=null;panel?.replaceChildren();
    if(panel===field("connector-editor")){delete panel.dataset.connectorDraftTab;panel.hidden=false;}
    connectorSignature="";classifierSignature="";
    renderConnectorClassifier(connectorClassifier);
    renderConnectors(connectorItems);
    updateConnectorCreate();syncUndoRows();
  },{closing:panel,returnTo});
}
function renderConnectors(items,force=false){
  connectorItems=items;
  items=visibleConnectors(items);
  const panel=field("connector-list");
  if(activeConnectorTab==="twitter"&&(panel.querySelector(":is(.connector-poll-tier,[aria-label='Archive options'])"+pollTierInteraction)||
      !force&&[...pollTierEdits.values()].some(edit=>!edit.error&&edit.scope===undoScope()))){
    // Keep the open native control and optimistic selections in place.
    syncPollingTierControls(panel,items);preserveViewport(()=>syncLivePolls(items));return;
  }
  return preserveViewport(()=>{
    const offsets=new Map();
    for(const node of panel.querySelectorAll("[data-ladder]")){
      if(node.scrollTop)offsets.set(node.dataset.ladder,node.scrollTop);
    }
    // A full refresh replaces source cards, even inside an open inspector.
    // Reattach expanded history and restore its offset BEFORE deciding
    // whether to insert new runs or hold them for the reader.
    const histories=new Map();
    const focusedRun=document.activeElement?.closest("[data-history-key]")?document.activeElement:null;
    for(const node of panel.querySelectorAll("[data-history-key]")){
      histories.set(node.dataset.historyKey,{node,top:node.lastElementChild.scrollTop});
    }
    renderConnectorsContent(items,force);
    for(const current of panel.querySelectorAll("[data-history-key]")){
      const saved=histories.get(current.dataset.historyKey);
      if(!saved)continue;
      if(current!==saved.node)current.replaceWith(saved.node);
      if(saved.top)saved.node.lastElementChild.scrollTop=saved.top;
    }
    // Live state keeps updating while an editor holds the rest of the view.
    syncLivePolls(items);
    if(focusedRun?.isConnected&&document.activeElement!==focusedRun)focusedRun.focus({preventScroll:true});
    if(offsets.size)for(const node of panel.querySelectorAll("[data-ladder]")){
      if(offsets.has(node.dataset.ladder))node.scrollTop=offsets.get(node.dataset.ladder);
    }
  });
}

function watchListGroups(parent,item,noun){
  const group=append(parent,"div","");group.className="watched-authors";
  const pausedSection=append(parent,"section","");pausedSection.className="paused-authors";
  const pausedTitle=append(pausedSection,"h4","Paused "+noun);
  const pausedGroup=append(pausedSection,"div","");pausedGroup.className="watched-authors";
  return {group,pausedSection,pausedTitle,pausedGroup};
}
function refreshWatchDraft(draft){
  for(const editor of draft.panel.querySelectorAll(".classifier-policy-editor,.author-provider-fields"))
    editor.dispatchEvent(new Event("policyrefresh"));
}
function watchAddControl(item,row,position,container=row,anchor=container){
  const kind=item.definition.kind,noun=watchMemberNoun(kind);
  const add=button(container,"Add "+noun,()=>authorEditor(item,null,row,(container===row?add:anchor).nextSibling,position));
  add.classList.add("author-edit-trigger");
  add.dataset.authorAdd=position;add.dataset.scrollKey="author-add:"+item.generation+":"+position;
  add.dataset.memberNoun=noun;
  const key=authorDraftKey(item,null),draft=authorDrafts.get(key);
  const full=editableConnectorDefinition(item).settings[watchMemberField(kind)].length>=100;
  add.dataset.authorDraftKey=key;add.dataset.unavailable=String(full);
  add.title=full?"Maximum 100 watched "+noun+"s.":"";
  if(draft?.position===position){row.append(draft.panel);refreshWatchDraft(draft);}
  return add;
}
function watchSiteUrl(kind,member){
  const endpoint=kind==="youtube"?youtubeEndpoint(member):
    {platform:kind,locator:isFeedKind(kind)?member.endpoint:member.author_url};
  const site=isFeedKind(kind)?sourceProfile(endpoint).profile_url||new URL(endpoint.locator).origin:
    sourceEndpointUrl(endpoint);
  const url=new URL(site);
  if(!["http:","https:"].includes(url.protocol)||url.username||url.password)return null;
  return url.href;
}
function authorDebugControl(tools,item,author){
  const control=button(tools,"Copy debug info",async()=>{
    const scope=undoScope();
    const query=new URLSearchParams({generation:item.generation,source_ref:author.source_ref,
      started_at:author.monitoring_started_at});
    const content=call("/api/v2/connectors/twitter/debug?"+query).then(snapshot=>{
      if(sessionSuspended||scope!==undoScope())throw Error("Collection changed. Reopen the author card.");
      const profile=sourceProfile(twitterEndpoint(author));
      return JSON.stringify({...snapshot,time_zone:Intl.DateTimeFormat().resolvedOptions().timeZone,
        cached_profile:{statuses_count:profile.statuses_count??null,joined_at:sourceJoinedAt(item,author)??null}},null,2);
    });
    control.disabled=true;
    try{
      await copyPlainText(content);
      announce("Author debug info copied.");
      control.textContent="Debug info copied";
      clearTimeout(control.copyTimer);
      control.copyTimer=setTimeout(()=>{control.textContent="Copy debug info";},2000);
    }catch(error){
      // A denied clipboard permission should still allow a manual copy.
      const text=await content;
      if(sessionSuspended||scope!==undoScope())return;
      const dialog=append(document.body,"dialog","");
      dialog.setAttribute("aria-label","Author debug info");
      append(dialog,"h3","Author debug info");
      append(dialog,"p","Your browser blocked clipboard access. Copy the selected text with Ctrl+C or ⌘C.");
      const input=append(dialog,"textarea","");
      input.value=text;input.readOnly=true;input.rows=12;input.setAttribute("aria-label","Author debug info");
      button(panelActions(dialog),"Close",()=>dialog.close());
      dialog.addEventListener("close",()=>dialog.remove(),{once:true});
      showDashboardDialog(dialog);input.focus();input.select();
    }finally{control.disabled=false;}
  },"quiet");
  control.title="Copy local diagnostics including post IDs, dates, outcomes and cursor fingerprints. No API keys, cookies or post text. Review before sharing.";
}
// The dialog owns interaction state. Its source card can be replaced by any
// status response while a manual command is still waiting for its receipt.
async function authorCommand(card,action,send){
  const panel=card.closest("dialog.inspection-sheet");
  if(!panel)return send();
  if(panel.command?.pending)return;
  const command=panel.command={action,pending:true,at:new Date().toISOString(),
    message:({pause:"Pausing monitoring…",resume:"Resuming monitoring…",poll:"Poll requested…",verify:"Checking TwexAPI…"})[action]};
  preserveViewport(()=>showAuthorCommand(panel));
  try{
    command.message=await send()||"Request finished";
  }catch(error){
    command.message="Request failed · "+error.message;
    throw error;
  }finally{
    command.pending=false;
    command.at=new Date().toISOString();
    if(panel.open)preserveViewport(()=>showAuthorCommand(panel));
  }
}
function showAuthorCommand(panel){
  const command=panel.command;
  const receipt=panel.querySelector(".author-command");
  if(!command||!receipt)return;
  for(const b of panel.querySelectorAll("[data-author-command]")){
    if(command.pending){
      if(!b.hasAttribute("aria-busy"))b.wasDisabled=b.disabled;
      b.setAttribute("aria-busy",String(b.dataset.authorCommand===command.action));
      b.disabled=true;
    }else if(b.hasAttribute("aria-busy")){
      b.removeAttribute("aria-busy");
      b.disabled=b.wasDisabled;
    }
  }
  pollText(receipt,pollTime(command.at)+" · "+command.message);
}
function activityLane(run){
  if(run.steps.some(s=>s.workload==="recovery"))return "Recovery";
  return run.origin==="archive"?"Archive":"Live";
}
function authorActivityLog(parent,item,source){
  const recent=createRunHistory(parent,true);
  recent.classList.add("author-log");
  recent.dataset.historyKey=JSON.stringify([item.generation,source.source_ref,source.monitoring_started_at,"activity"]);
  const heading=recent.firstElementChild;
  heading.firstElementChild.textContent="Activity";
  const tabs=append(heading,"div","");
  tabs.className="sheet-tabs";tabs.setAttribute("role","group");tabs.setAttribute("aria-label","Filter activity");
  recent.dataset.lane="All";
  for(const lane of ["All","Live","Archive","Recovery"]){
    const tab=button(tabs,lane,()=>{
      if(recent.dataset.lane===lane)return;
      recent.dataset.lane=lane;
      for(const b of tabs.children)b.setAttribute("aria-pressed",String(b===tab));
      recent.lastElementChild.replaceChildren();
      recent.lastElementChild.scrollTop=0;
      recent.update();
    });
    tab.setAttribute("aria-pressed",String(lane==="All"));
  }
  const split=append(recent,"section","");
  split.className="sheet-split";
  heading.after(split);
  for(const name of ["listing","lookup"]){
    const cell=append(split,"div","");
    cell.className="activity-"+name;
    append(cell,"strong","");append(cell,"small","");
  }
  recent.lastElementChild.setAttribute("aria-label","Source activity and recent polls");
}
function syncAuthorActivity(panel,item,source){
  const recent=panel.querySelector(".author-log");
  const runs=new Map();
  for(const run of [...(item.source_runs||[]),...(item.live_polls||[])])
    if(requestMember(item,run)===source)runs.set(run.id,run);
  const job=source.archive,b=job?.search_buffer;
  const all=[...runs.values()],active=all.filter(r=>!r.outcome&&(r.origin!=="archive"||
    job?.status==="running"&&(!job.last_control||Date.parse(r.started_at)>=Date.parse(job.last_control.at))));
  const completed=all.filter(r=>r.outcome).sort((a,b)=>b.finished_at.localeCompare(a.finished_at));
  recent.update=()=>{
    const lane=recent.dataset.lane;
    const match=r=>lane==="All"||activityLane(r)===lane;
    syncRunHistory(recent,item,[...active.filter(match),...completed.filter(match).slice(0,item.history_limit||10)]);
  };
  recent.update();
  showAuthorCommand(panel);
  const busy=active.filter(r=>r.origin==="archive");
  const listing=busy.find(r=>r.steps.some(s=>s.lookahead||s.phase==="timeline"||s.phase==="search"));
  const lookup=busy.find(r=>!r.steps.some(s=>s.lookahead)&&r!==listing);
  const live=active.find(r=>r.origin!=="archive");
  const last=run=>run&&livePollView(item,run).rows.at(-1)?.label;
  const update=(name,label,note)=>{
    const cell=recent.querySelector(".activity-"+name);
    pollText(cell.firstElementChild,label);
    pollText(cell.lastElementChild,note||"—");
  };
  const wait=job?.wait?.endpoint==="lookup";
  const hold=source.protected||!item.enabled;
  if(b&&!hold){
    update("listing","TwexAPI · "+archiveBufferState(job),[b.used+"/"+b.limit+" pages buffered",
      b.window_begin&&"Buffered back to "+documentDate(b.window_begin)].filter(Boolean).join(" · "));
    const settings=item.definition.settings,account=settings.accounts.find(a=>a.author_url===source.author_url);
    const free=job.options?.hybrid_threads??account?.hybrid_threads??settings.hybrid_threads;
    const backend=timelineProvider(wait&&job.wait.backend)||timelineProvider(lookup?.steps.find(s=>s.phase==="thread")?.backend)||
      threadPreference(job.pagination_pause?.thread_policy)||(free?"FxTwitter first":"TwexAPI first");
    update("lookup",["Thread lookups",backend].filter(Boolean).join(" · "),wait?
      archiveWaitLabel(job.wait.reason,job.wait.backend,null,job.wait.endpoint).replace(/^Thread lookups waiting · /,"Waiting · "):
      lookup?last(lookup):job.status!=="running"?humanLabel(job.status):job.wait||job.last_error?archiveProgressStatus(item,job):
      archivePending(job)?plural(archivePending(job),"item")+" awaiting processing":"No lookups pending");
  }else{
    const progress=source.progress;
    update("listing","Live monitoring",last(live)||(progress?.total!=null?progress.completed+" of "+progress.total+" processed":
      source.protected?"Protected account":!source.enabled||!item.enabled?
      "Paused":source.error_code?connectorError(source.error_code):source.pending_batch?"Intake pending":"No poll in progress"));
    update("lookup",job?.recovery?"Date recovery":"Historical archive",last(listing)||last(lookup)||archiveSummary(item,source)||"Not started");
  }
}
function authorFold(parent,key,title,summary){
  const fold=collapsible(parent,title);
  fold.classList.add("sheet-fold");
  fold.dataset.scrollKey=key;
  fold.dataset.readingKey=key;
  if(summary)append(fold.firstElementChild,"small",summary);
  return fold;
}
function postingPattern(parent,key,f,now){
  const rates=f.hourly_rates,quiet=f.quiet_hours_utc||[];
  const current=new Date(now).getUTCHours();
  const fold=authorFold(parent,key+"pattern","Hourly posting pattern",rates?
    (quiet.includes(current)?"Quiet hour":"Active hour")+" · "+rates[current].toFixed(2)+" posts/h":"Learning");
  if(!rates){
    quietText(fold,"Waiting for enough posting history to estimate activity by hour.");
    return;
  }
  const zone=Intl.DateTimeFormat().resolvedOptions().timeZone;
  const offset=-new Date(now).getTimezoneOffset(),peak=Math.max(...rates);
  const hours=rates.map((rate,utc)=>({rate,utc,minutes:(utc*60+offset+1440)%1440})).sort((a,b)=>a.minutes-b.minutes);
  const clock=m=>String(Math.floor(m/60)%24).padStart(2,"0")+":"+String(m%60).padStart(2,"0");
  const chart=append(fold,"div","");chart.className="posting-pattern";
  chart.setAttribute("role","group");chart.setAttribute("aria-label","Expected posts per hour · "+zone);
  const readout=append(fold,"small","");readout.className="pattern-readout";
  let currentText;
  for(const {rate,utc,minutes} of hours){
    const cell=append(chart,"div","");
    const muted=quiet.includes(utc),active=utc===current;
    const text=clock(minutes)+"–"+clock(minutes+60)+" · "+rate.toFixed(2)+" posts/h"+
      (muted?" · Quiet":"")+(active?" · Now":"");
    cell.classList.toggle("quiet-hour",muted);
    if(active){cell.setAttribute("aria-current","time");currentText=text;}
    cell.tabIndex=0;cell.setAttribute("role","img");cell.setAttribute("aria-label",text);
    cell.onpointerenter=cell.onfocus=()=>{readout.textContent=text;};
    const bar=append(cell,"i","");
    bar.style.height=Math.max(1,rate/(peak||1)*96)+"%";
    append(cell,"span",clock(minutes).slice(0,2));
  }
  chart.onpointerleave=chart.onfocusout=()=>{readout.textContent=currentText;};
  readout.textContent=currentText;
  quietText(fold,zone+" · Outlined hour = now · Stripes = quiet · Peak "+peak.toFixed(2)+" posts/h");
  quietText(fold,"Quiet hours are those where this hour and the previous one each average less than half the usual hourly rate. "+
    (f.pattern_source==="polling"?"Live polling · At least "+plural(f.pattern_days,"day")+" of exposure per hour.":
      "Publication history · "+plural(f.pattern_days,"day")+"."));
}
function authorSnapshot(parent,title,status,tone,value,note,metrics){
  const column=append(parent,"section","");
  column.className="sheet-block";
  const heading=append(column,"div","");
  heading.className="sheet-title";
  append(heading,"h4",title);
  badge(heading,status,tone);
  append(column,"div",value).className="sheet-value";
  append(column,"div",note).className="sheet-note";
  const rows=connectorFacts(column,metrics);
  rows.className="sheet-rows";
  return column;
}
// Compose the open X inspector from the real controls and complete sections of
// the watch list. The inline list stays compact and makes no timeline queries.
function inspectXAuthor(panel,card,item,source,{poll,pause,remove,tier,status,inProgress,verify}){
  const job=source.archive,run=job?.search||job?.recovery,b=job?.search_buffer;
  const key="inspector:"+item.generation+":"+source.author_url+":";
  const header=card.querySelector(":scope > .panel-heading"),identity=header.firstElementChild;
  const actions=header.querySelector(".panel-actions");
  const details=card.querySelector(".source-archive");
  const metrics=card.querySelector(".connector-collection-metrics");
  const timeline=card.querySelector(".x-timeline");
  const polling=card.querySelector(".source-polling");
  const profile=card.querySelector(".watch-site");
  const routing=card.querySelector(".source-routing");
  const editor=card.querySelector(":scope > .connector-inline-editor");
  const extraBadges=[...identity.children].filter(el=>!el.matches("h3,.source-routing-badge,.protected-lock")&&el!==identity.querySelector(".state-pill"));
  const content=document.createDocumentFragment();
  header.classList.add("sheet-head");
  if(profile){
    const title=identity.querySelector("h3");
    const link=profile.cloneNode(false);
    link.textContent=title.textContent;link.title=profile.href;
    title.replaceChildren(link);
  }
  identity.prepend(connectorProviderIcon("twitter"));
  const accepted=source.acceptance;
  const rate=accepted?.discovered?Math.round(100*accepted.accepted/accepted.discovered):null;
  const lowerBound=accepted?.unattributed?"≥":"";
  const ratio=accepted?lowerBound+formatNumber(accepted.accepted)+" / "+formatNumber(accepted.discovered):"—";
  const percent=rate==null?"":lowerBound+rate+"%";
  const totals=append(header,"div","");
  totals.title="All-time source intake, including live monitoring and historical processing";
  append(totals,"div","Accepted / discovered").className="sheet-note";
  append(totals,"strong",ratio+(percent?" ("+percent+")":""));
  actions.before(totals);
  const menu=append(actions,"details","");
  menu.className="sheet-menu";menu.dataset.scrollKey=key+"actions";
  const trigger=append(menu,"summary","•••");
  trigger.setAttribute("aria-label","More author actions");trigger.title="More author actions";
  const choices=append(menu,"div","");
  choices.append(...(details?.querySelectorAll("[data-archive-extra]")||[]),remove);
  menu.addEventListener("click",event=>{if(event.target.closest("button"))menu.open=false;});
  panel.onkeydown=event=>{
    if(menu.open&&event.key==="Escape"){event.preventDefault();event.stopPropagation();menu.open=false;trigger.focus({preventScroll:true});}
  };
  panel.onpointerdown=event=>{if(!menu.contains(event.target))menu.open=false;};
  content.append(header);
  if(editor)content.append(editor);
  const warnings=append(content,"div","");
  warnings.className="author-alerts";warnings.dataset.readingKey="alerts";
  warnings.append(...card.querySelectorAll(":scope > .warning-text,:scope > .connector-author-error"));
  const summary=source.window_summary;
  const pair=append(content,"div","");
  pair.className="sheet-pair";pair.dataset.readingKey="summary";
  const checked=source.live_checked_at?compactStamp(source.live_checked_at,"Checked "):"No live check yet";
  const next=document.createDocumentFragment();
  next.append(!item.enabled?"Connector paused":!source.enabled?"Monitoring paused":"Next poll ",
    item.enabled&&source.enabled?nextLivePoll(item,source,inProgress):""," · ");
  append(next,"span","Latest saved …").className="author-latest-saved";
  const intake=source.live_totals||{};
  const liveCounts=append(next,"span"," · "+recoverySummary({...intake,saved:intake.saved||0})+
    " · "+(intake.estimated?"≥":"")+formatNumber((intake.replayed||0)+(intake.duplicate||0))+
    " already known · "+formatNumber(intake.pending||0)+" pending");
  liveCounts.className="live-intake-totals";
  liveCounts.title="Live intake including verification and catch-up. Already known counts repeat sightings."+
    (intake.estimated?" Earlier totals use dated intake records. Only the last window’s repeat count was available at upgrade.":"");
  const info=freshnessInfo(source),f=source.freshness||{};
  const fx=source.configured_backend!=="twexapi"&&f.fx_recovery;
  const recovering=fx&&item.enabled&&source.enabled&&!source.protected&&f.verification_hours;
  const fxState=({failed:"Request failed",empty:"Stale · no eligible posts",stale:"Stale · latest post missing",
    unconfirmed:"Recovery unconfirmed"})[fx];
  const live=authorSnapshot(pair,"Live monitoring",recovering?"Recovery mode":status==="Monitoring"&&source.privacy_unknown?"Access uncertain":
    status==="Monitoring"&&source.live_checked_at?"On schedule":status,
    recovering||source.privacy_unknown?"warn":identity.querySelector(".state-pill")?.dataset.tone,inProgress?"Checking timeline…":checked,next,[
      ["Post freshness",info.label+(f.catchup&&f.catchup_pages>=0?" · "+(f.catchup_pages===0?
        plural(f.catchup.used,"extra page")+" · no limit":f.catchup.used+"/"+f.catchup_pages+" extra pages"):
        f.missed&&["behind","recovered"].includes(f.status)?" · "+plural(f.missed,"late post"):""),info.tone],
      ["Expected since latest post",f.expected_posts==null?(f.latest_at?"Learning hourly pattern":"—"):
        f.expected_posts.toLocaleString(undefined,{minimumFractionDigits:1,maximumFractionDigits:1})+" posts"],
      [summary?.catchup?"TwexAPI catch-up":source.window_begin?"Current live window":"Last live window",summary&&!summary.initial_backfill&&!summary.reconcile?
        [plural(summary.pages,"page"),formatNumber(summary.counts?.saved||0)+" saved",
          summary.counts?.replayed&&formatNumber(summary.counts.replayed)+" already known"].filter(Boolean).join(" · "):"—"],
      ["FxTwitter timeline",source.protected?"Protected":fxState||(source.privacy_unknown?"Access uncertain":null)||(source.configured_backend==="twexapi"?"Fallback only":"No issue detected"),fx||source.privacy_unknown||source.protected?"warn":null],
      ["Next TwexAPI verification",nextTwexVerification(item,source)],
      ["Recent activity",source.rate_per_day==null?"—":formatNumber(Math.round(source.rate_per_day*10)/10)+" posts / day"],
      ["Timeline / threads",[timelineProvider(source.effective_backend)||"—",threadPreference(source.thread_policy)].filter(Boolean).join(" / ")]]);
  live.querySelector(".sheet-value").title=liveCheckHelp(source);
  live.querySelector(".sheet-rows dd").title=info.reason;
  if(fx)live.querySelector(".sheet-rows").children[2].title="FxTwitter needs to return a newer eligible post or match the newest post IDs confirmed by TwexAPI.";
  const discovered=source.discovery?.latest_published_at;
  const latest=append(live,"div",discovered?dateStamp(discovered,"Latest "):latestPostValue(source));
  latest.className="author-latest-discovered sheet-value";
  latest.title=discovered?latestPostHelp(source):latest.textContent;
  if(discovered)latest.querySelector("time").title=latest.title;
  latest.setAttribute("aria-label",latest.title);
  live.querySelector(".sheet-value").after(latest);
  const controls=panelActions(live);controls.classList.add("sheet-controls");
  poll.classList.add("primary");poll.dataset.authorCommand="poll";pause.dataset.authorCommand=pause.textContent.startsWith("Pause")?"pause":"resume";
  controls.append(poll,pause);
  const continuing=!!f.catchup&&f.catchup_pages>=0;
  const label=continuing?"Continue catch-up":"Verify freshness";
  const limit=f.catchup_pages??-1;
  const budget=limit===0?(continuing?"Continue from the saved TwexAPI cursor.":"Check the latest TwexAPI page.")+
    " Recover the entire gap with no page limit. This may spend substantial credits.":
    continuing?"Continue from the saved TwexAPI cursor for up to "+plural(f.catchup.paused?limit:limit-f.catchup.used,"page")+".":
    "Check one recent TwexAPI timeline page now."+(limit>0?" If posts were missed, allow up to "+plural(limit,"extra page")+".":"");
  const check=button(controls,label,async()=>{
    if(!await confirmDashboardAction(label+" for "+connectorHandle(source)+"?",
      budget+" This costs about "+(item.twex_result_costs?.page??5)+" credits per returned post, including reposts. New posts go through normal processing. Lookups can cost extra."+
      (limit>0&&f.verification_hours?" If unfinished, another batch can run after "+f.verification_hours+" h.":""),
      continuing?"Continue from cursor":limit>=0?"Verify and catch up":"Check one paid page"))return;
    if(panel.open)await authorCommand(panel.querySelector(".watched-author")||card,"verify",verify);
  },"quiet");
  check.dataset.authorCommand="verify";
  check.disabled=!f.can_verify||inProgress||poll.disabled;
  check.title=!twexReady?"Add a TwexAPI key to verify freshness.":item.twexapi?.exhausted?"TwexAPI credits exhausted.":
    source.protected?"Account protected.":f.catchup&&limit<0?"Enable TwexAPI catch-up pages to continue the saved gap.":
    check.disabled?"Available after the live window finishes.":budget;
  const feedback=append(live,"small",source.last_attempt?pollTime(source.last_attempt)+" · Last attempt":"Awaiting first attempt");
  feedback.className="author-command sheet-note";feedback.setAttribute("role","status");
  const held=source.protected||!item.enabled;
  const running=job?.status==="running";
  const state=!job?"Not started":!running?humanLabel(job.status):held?"On hold":job.wait?.reason==="staging_capacity"?"Staging full":
    archiveDrain(job)?"Pagination paused":
    b?.state==="full"?"Buffer full":job.wait?.endpoint==="lookup"?"Lookup waiting":job.wait?"Waiting":job.last_error?"Retry pending":"Running";
  const reached=job?.oldest_at;
  const frontier=job?.searched_to||reached||job?.resumed_from||source.history_retry?.reached_at||source.backfill_range?.reached_at;
  const start=job?.options?.begin||run?.begin||job?.account_joined||sourceJoinedAt(item,source);
  const day=value=>new Date(value).toLocaleDateString(undefined,{dateStyle:"medium"});
  const narrowed=running&&job.narrowed_search&&run?.window_end===job.narrowed_search.end;
  const position=run?.window_begin?(narrowed?"Narrowed search · ":running&&!held&&!job.wait&&!job.last_error?"Processing ":"Window · ")+day(run.window_begin):
    frontier?"Reached "+day(frontier):job?.recovery?"Date recovery":job?.options?.begin?"Date range":job?"Full history":"No archive yet";
  const buffer=b?formatNumber(b.used)+" / "+formatNumber(b.limit)+" pages":job?plural(job.queued_pages||0,"page")+" ahead":"—";
  const archive=authorSnapshot(pair,job?.recovery?"Date recovery":"Historical archive",state,
    state==="Running"||state==="Completed"?"good":running||job?.status==="paused"?"warn":"neutral",position,
    job?recoverySummary(job.counts)+" · "+formatNumber(archivePending(job))+" pending":"Choose a date range or the entire available history.",[
      ["Oldest processed",reached?absoluteDate(reached):"—"],
      [job?"Target start":"Account created",start?day(start)+(job?.join_estimated&&!job.options?.begin?" · Estimated":""):"—"],
      [b?"Buffer incl. active page":"Page buffer",buffer]]);
  if(b){
    const segments=append(archive.querySelector(".sheet-rows>div:last-child dd"),"span","");
    segments.className="buffer-slots";segments.setAttribute("aria-hidden","true");
    for(let i=0;i<b.limit;i++)append(segments,"i","").className=i<b.used?"filled":"";
  }
  if(running&&job.throughput){
    const t=job.throughput;
    const activity=source.protected?"Private account":held||job.wait||job.last_error||job.pagination_pause?archiveProgressStatus(item,job):
      t.listing?"Fetching page":t.workers?"Processing posts":b?.state==="waiting"?archiveBufferState(job):"Awaiting dispatch";
    const line=quietText(archive,formatNumber(t.posts)+" posts/min · "+formatNumber(t.requests)+" requests/min · "+
      plural(t.workers,"worker")+" active · "+activity);
    line.title="Last 60 seconds since service start. Posts include known and skipped items. Requests count provider reservations across both backends, excluding media.";
  }
  if(details){
    const tools=details.querySelector(".panel-actions");
    tools.classList.add("sheet-controls");
    const primary=tools.querySelector("[data-archive-primary]");
    if(primary)tools.prepend(primary);
    archive.append(tools);
    const receipt=details.querySelector(".archive-receipt");
    if(receipt){
      const response=append(archive,"div","");response.className="source-archive";response.append(receipt);
    }
    warnings.append(...details.querySelectorAll(":scope > .warning-text,:scope > .connector-author-error"));
    details.querySelector(".source-steps")?.remove();
  }
  const activity=append(content,"section","");
  activity.className="sheet-block author-activity";activity.dataset.readingKey="runs";
  authorActivityLog(activity,item,source);
  const cov=append(content,"section","");
  cov.className="sheet-block author-coverage";cov.dataset.readingKey="timeline";
  const title=append(cov,"div","");
  title.className="sheet-title xt-heading";
  append(title,"h4","Timeline coverage");
  append(title,"span","").className="author-total sheet-note";
  const toggle=button(title,"Show cursors",()=>{
    panel.showCursors=!panel.showCursors;
    syncCursors();
  },"quiet");
  toggle.dataset.scrollKey=key+"toggle";
  function syncCursors(){
    toggle.setAttribute("aria-pressed",String(!!panel.showCursors));
    pollText(toggle,panel.showCursors?"Hide cursors":"Show cursors");
    timeline.classList.toggle("show-cursors",!!panel.showCursors);
  }
  syncCursors();
  cov.append(timeline);
  const group=timeline.querySelector(".connector-window-summary");
  if(group){
    warnings.append(...group.querySelectorAll(".warning-text"));
    const heading=group.querySelector("h5");
    const fold=authorFold(timeline,key+"window",heading.firstElementChild.textContent);
    const overview=heading.querySelector(".window-overview");
    if(overview)append(fold.firstElementChild,"small","").append(overview);
    heading.remove();
    const nested=group.querySelector("details");
    if(nested)nested.replaceWith(...[...nested.children].slice(1));
    fold.append(group);
  }
  const estimate=details?.querySelector(".archive-estimate");
  if(details){
    const history=details.querySelector("details[data-scroll-key]");
    if(job){
      const checkpoints=authorFold(cov,key+"archive","Archive checkpoints",plural(job.pages||0,"page")+" · "+buffer);
      checkpoints.append(details);
    }
    if(history){
      history.classList.add("sheet-fold");history.dataset.readingKey="recoveries";
      cov.append(history);
    }
  }
  const freshness=authorFold(content,key+"freshness","Post freshness",info.label);
  quietText(freshness,info.reason);
  quietText(freshness,f.pattern_source==="polling"?"Hourly pattern · Live polling · At least "+plural(f.pattern_days,"day")+" of exposure per hour":
    f.pattern_source==="history"?"Hourly pattern · Publication history · "+plural(f.pattern_days,"day"):
    "Elapsed time only · Learning hourly pattern");
  if(f.expected_posts!=null)quietText(freshness,"Expected posts are estimated from this author’s usual activity by hour since the newest discovered post was published. The gaps below show elapsed time.");
  const gap=value=>value==null?"—":connectorMinutes(Math.round(value/60));
  connectorFacts(freshness,[
    ["Newest eligible post",f.latest_at?dateStamp(f.latest_at):"—"],
    ["Typical gap",gap(f.p50_seconds)],["95% of gaps within",gap(f.p95_seconds)],["99% of gaps within",gap(f.p99_seconds)],
    ["Sample",plural(f.samples||0,"post")],["Profile count change",f.profile_delta==null?"—":"+"+formatNumber(f.profile_delta)],
    ["Suspected since",f.suspect_since?dateStamp(f.suspect_since):"—"],
    ["Last TwexAPI check",f.verified_at?dateStamp(f.verified_at):"—"],
    ["Late posts found",f.missed==null?"—":formatNumber(f.missed)],["Automatic paid check",verificationDue(item,source)],
    ["TwexAPI catch-up",f.catchup_pages===0?"Entire gap · no limit":f.catchup_pages>0?plural(f.catchup_pages,"extra page")+" per batch":"Off"],
    ...(f.catchup?[["Remaining gap",connectorDateRange(f.catchup.gap_begin,f.catchup.gap_end)],
      ["Next catch-up",f.catchup_pages<0?"Off":f.catchup.next_at?slotStamp(f.catchup.next_at):"Manual"]]:[])]);
  quietText(freshness,"Posting intervals use live polls and dated local and archived posts. Only live checks advance monitoring. Profile totals include reposts. A quiet period alone cannot prove a gap.");
  postingPattern(content,key,f,connectorNow(item));
  const results=authorFold(content,key+"outcomes","Collection outcomes",accepted?[ratio+" accepted",percent].filter(Boolean).join(" · "):"");
  results.append(metrics);
  // A live batch can also contain counts and pending-item links that aren't ladder steps.
  results.append(...polling.querySelectorAll(".connector-progress > :not(.source-steps)"));
  if(estimate){
    const sample=source.timeline_sample;
    const proportion=sample.returned?Math.round(100*sample.reposts/sample.returned)+"% reposts in sample":"No sample yet";
    const cost=run?.estimated_credits;
    authorFold(content,key+"usage","Usage and estimates",(cost!=null?formatNumber(cost)+" est. credits so far · ":"")+proportion).append(estimate);
  }
  const settings=authorFold(content,key+"settings","Source and scheduling",
    [humanLabel(xPollTier(source))+" tier",profilePostCount(twitterEndpoint(source),source.statuses_count)].filter(Boolean).join(" · "));
  const line=append(settings,"div","");
  line.className="status-title";
  const note=tier.nextElementSibling,retry=note.nextElementSibling;
  line.append(tier,note,retry,...extraBadges);
  const route=authorFold(content,key+"routing","Routing and diagnostics",
    [source.routing?"FxTwitter with TwexAPI fallback":timelineProvider(source.effective_backend),threadPreference(source.thread_policy)].filter(Boolean).join(" · "));
  if(routing)route.append(routing);
  append(route,"div","").className="author-positions";
  polling.remove();
  if(details&&!job)details.remove();
  settings.append(...card.children);
  card.replaceChildren(content);
}

function watchEditControl(item,member,card,header,available=true){
  const site=watchSiteUrl(item.definition.kind,member);
  if(site){
    const profile=link(card,site,site);
    profile.className="watch-site";
    profile.title="Open source website in a new tab";
  }
  const tools=panelActions(header);
  const edit=button(tools,"Edit",()=>authorEditor(item,member,card,header.nextSibling));
  const key=authorDraftKey(item,member.author_url);
  edit.classList.add("author-edit-trigger");edit.dataset.scrollKey="author-edit:"+key;
  edit.dataset.authorDraftKey=key;edit.dataset.memberNoun=watchMemberNoun(item.definition.kind);
  edit.dataset.unavailable=String(!available);
  return edit;
}
function reattachWatchEditor(item,member,card,header){
  const draft=authorDrafts.get(authorDraftKey(item,member.author_url));
  if(draft){card.insertBefore(draft.panel,header.nextSibling);refreshWatchDraft(draft);}
}
const connectorSourceFilters=new Map(),connectorWatchOrder=new Map();
function authorHasCoverage(author){
  // A checked-through window may legitimately be empty (e.g. From now).
  // Historical Saves contribute to collection totals, independent of live coverage.
  const discovered=author.intake_progress?.discovered??author.acceptance?.discovered??0;
  return !!author.last_completed_end&&discovered>(author.historical_saved||0);
}
function watchPolicySource(author,item){
  const definition=author.queued_addition?editableConnectorDefinition(item):item.definition;
  return definition.settings[watchMemberField(definition.kind)].find(a=>sameWatchMember(definition.kind,a,author));
}
function effectiveWatchPolicy(author,item){
  const definition=author.queued_addition?editableConnectorDefinition(item):item.definition;
  if(!author.queued_addition&&item.classifier_revision===connectorClassifier?.revision&&author.effective_policy)
    return author.effective_policy;
  const source=watchPolicySource(author,item);
  return source?resolveSourcePolicy(connectorPolicy(definition,collectionPolicy(),source),source.policy??legacySourcePolicy(source.admission)):null;
}
function sourceRouting(author,item){
  const policy=item.definition.kind==="pubmed"?connectorPolicy(item.definition):effectiveWatchPolicy(author,item);
  const mode=routingMode(policy);
  if(!mode||!isFeedKind(item.definition.kind))return {policy,mode};
  const source=watchPolicySource(author,item);
  // A feed's byline overrides may permit a different custody/delivery route
  // from its default; don't present that default as universal.
  const mixed=source&&[...new Set([
    ...Object.keys(source.author_overrides||{}),...Object.keys(source.author_policies||{})
  ])].some(key=>{
    const override=source.author_overrides?.[key]??legacySourcePolicy(source.author_policies?.[key]);
    return routingMode({archive:override.archive??policy.archive,
      delivery_enabled:override.delivery_enabled??policy.delivery_enabled})!==mode;
  });
  return {policy,mode:mixed?"mixed":mode};
}
function filterConnectorSources(panel,item,sources,noun){
  const kind=item.definition.kind,plural=noun==="search"?"searches":noun+"s",settings=authorSignalSettings();
  const filters=[["all","All "+plural,"Show all monitored "+plural,()=>true]];
  if(kind==="twitter"){
    if(sources.some(a=>a.protected))filters.push(["protected","Protected","Polling and archival on hold",a=>a.protected]);
    filters.push(["suspected","Possible gap","Unusual silence, repeated empty pages or a changing profile count",a=>a.freshness?.status==="suspected","warn"],
      ["late-posts","Late posts","A verification found previously unseen posts in the past day or catch-up is pending",
        a=>["behind","recovered"].includes(a.freshness?.status),"warn"]);
    for(const [tier,label] of xPollTiers)
      filters.push(["tier-"+tier,label+" tier","Polling tier for this author",a=>xPollTier(a)===tier,"neutral"]);
  }else if(kind==="youtube")
    filters.push(["priority","Priority","Marked for priority monitoring",a=>!!a.priority,"neutral"]);
  for(const key of ["archive-only","forward-only","archive-forward"])
    filters.push([key,...routingLabels[key],(_,mode)=>mode===key]);
  if(isFeedKind(kind))filters.push(["mixed","Mixed routing","Author-specific routing policies differ",(_,mode)=>mode==="mixed"]);
  const resolved="At least "+formatNumber(settings.minimum)+" resolved items";
  filters.push(
    ["signal","High signal",resolved+" and ≥"+settings.high+"% accepted",a=>authorSignal(a,settings)>=settings.high/100,"good"],
    ["noise","High noise",resolved+" and ≤"+settings.noise+"% accepted",a=>authorSignal(a,settings)<=settings.noise/100,"warn"],
    ["behind","Live poll overdue","No successful live check within the allowed polling interval",
      a=>a.overdue_seconds>0,"warn"],
    ["failed","Poll failed","Unresolved poll error",a=>!a.protected&&!!a.error_code,"danger"],
    ["paused","Paused","Paused at source or connector",a=>!a.enabled||!item.enabled],
    ["pending","Pending batch","Retained work to process",a=>!!a.pending_batch],
    ["review","Awaiting review","At least one item from this "+noun+" is pending in Staging’s review workflow",a=>a.acceptance?.pending_review>0,"warn"],
    ["first","No coverage yet","No completed poll window or no live discoveries",a=>!authorHasCoverage(a),"neutral"]
  );
  const selected=filters.find(([key])=>key===connectorSourceFilters.get(item.generation))||filters[0];
  const counts=new Map(filters.map(([key])=>[key,0]));
  const routing=new Map(),matches=new Map();
  for(const source of sources){
    const route=sourceRouting(source,item);
    routing.set(source,route);
    matches.set(source,filters.filter(([key,,,predicate])=>{
      if(!predicate(source,route.mode))return false;
      counts.set(key,counts.get(key)+1);
      return true;
    }));
  }
  const filterBar=append(panel,"div","");filterBar.className="author-filter-bar";
  const compact=append(filterBar,"select","");
  compact.setAttribute("aria-label","Filter monitored "+plural);
  compact.onchange=()=>filterBar.querySelectorAll("button")[compact.selectedIndex].click();
  filterBar.setAttribute("role","group");filterBar.setAttribute("aria-label","Filter monitored "+plural);
  for(const [key,label,help] of filters){
    const id="connector-filter-"+item.generation+"-"+key;
    const control=button(filterBar,label,()=>{
      connectorSourceFilters.set(item.generation,key);renderConnectors(connectorItems,true);
      const next=field(id);
      if(next)(next.getClientRects().length?next:next.parentElement.querySelector("select")).focus({preventScroll:true});
    },"quiet");
    control.id=id;
    const count=counts.get(key),counter=append(control,"span",formatNumber(count));
    compact.add(new Option(label+" ("+formatNumber(count)+")",key,false,selected[0]===key));
    counter.className="nav-count library-count author-filter-count";
    counter.setAttribute("aria-hidden","true");
    control.title=help+" · "+formatNumber(count)+" matching "+(count===1?noun:plural);
    control.setAttribute("aria-description",control.title);
    control.setAttribute("aria-pressed",String(selected[0]===key));
  }
  const inspected=panel.closest(".connector-group")?.querySelector("dialog.source-inspector[open]")?.locator;
  const visible=sources.filter(source=>matches.get(source).includes(selected)||inspected&&source.author_url===inspected||
    source.author_url&&authorDrafts.has(authorDraftKey(item,source.author_url)));
  if(selected[0]!=="all"){
    if(kind==="pubmed"&&!visible.length)emptyState(panel,"No monitored "+plural+" match this filter.");
    else if(kind!=="pubmed"&&!visible.some(source=>source.enabled))quietText(panel,"No active "+plural+" match this filter.");
  }
  function sourceBadges(heading,source,status){
    const route=routing.get(source),routeBadge=routingBadge(heading,route.policy,route.mode==="mixed");
    const locator=kind==="pubmed"?item.definition.settings.query:kind==="twitter"?source.author_url?.toLowerCase():source.author_url;
    const priority=item.research_priorities?.[locator];
    researchPriorityBadge(heading,priority,()=>visitResearchPriority(priority));
    for(const [key,label,help,,tone] of matches.get(source)){
      if(!tone||label===status)continue;
      const tag=badge(heading,label,tone);
      tag.title=help;
      if(key.startsWith("tier-"))tag.classList.add("connector-poll-tier-badge");
    }
    return routeBadge;
  }
  return {visible,sourceBadges};
}
const xPollTiers=[["high","High"],["standard","Standard"],["low","Low"]];
function xPollTier(author){return author?.poll_tier??(author?.priority?"high":"standard");}
const pollTierInteraction=CSS.supports("selector(select:open)")?":open":":focus";
const pollTierEdits=new Map();
let pollTierQueue=Promise.resolve();
function pollTierKey(item,author){return authorDraftKey(item,author.author_url)+":"+author.monitoring_started_at;}
function desiredPollTier(item,author){
  const current=item?.authors.find(a=>sameWatchMember("twitter",a,author));
  const account=current&&current.monitoring_started_at===author.monitoring_started_at&&
    editableConnectorDefinition(item).settings.accounts.find(a=>sameWatchMember("twitter",a,author));
  return account?xPollTier(account):null;
}
function notifyPollTierFailure(key,edit){
  progressNotice("poll-tier:"+key,"Polling tier save failed for "+edit.handle,
    {detail:edit.error+" Use Retry on the author card.",state:"failed",scope:edit.scope});
}
function syncPollingTierControls(panel,items){
  const item=items.find(entry=>entry.definition.kind==="twitter"),group=panel.querySelector('[data-connector-kind="twitter"]');
  if(!item||group?.dataset.generation!==item.generation)return;
  const definition=editableConnectorDefinition(item),accounts=definition.settings.accounts;
  const desired=new Map(accounts.map(a=>[a.author_url.toLowerCase(),a]));
  const authors=new Map(item.authors.map(a=>[a.author_url.toLowerCase(),a]));
  const limit=twitterSetting(definition.settings,"priority_author_limit");
  const tierEdit=author=>author&&pollTierEdits.get(pollTierKey(item,author));
  for(const author of authors.values()){
    const key=pollTierKey(item,author),edit=pollTierEdits.get(key);
    const account=desired.get(author.author_url.toLowerCase());
    if(edit?.error&&account&&edit.target===xPollTier(account)){
      pollTierEdits.delete(key);removeProgressNotice("poll-tier:"+key);
    }
  }
  const atLimit=accounts.filter(a=>{
    const edit=tierEdit(authors.get(a.author_url.toLowerCase()));
    return (edit&&!edit.error?edit.target:xPollTier(a))==="high";
  }).length>=limit;
  for(const select of group.querySelectorAll(".connector-poll-tier")){
    const key=select.dataset.author,account=desired.get(key),author=authors.get(key);
    const edit=tierEdit(author);
    const value=edit?.target??xPollTier(account);
    if(!select.matches(pollTierInteraction)){
      if(select.value!==value)select.value=value;
      select.disabled=!account||!author||authorDrafts.has(authorDraftKey(item,key));
      select.options[0].disabled=atLimit&&xPollTier(account)!=="high"&&value!=="high";
      select.title=select.options[0].disabled?"High tier limit reached ("+limit+"). Change it in Connector settings.":"Polling tier";
    }
    const status=edit?.error?"Tier not saved":edit?"Saving tier…":account&&author&&value!==xPollTier(author)?"Tier change queued":"";
    const note=select.nextElementSibling;
    if(note.textContent!==status)note.textContent=status;
    note.hidden=!status;
    note.classList.toggle("warning-text",!!edit?.error);
    note.nextElementSibling.hidden=!edit?.error;
    const badge=select.closest(".watched-author").querySelector(".connector-poll-tier-badge");
    const label=xPollTiers.find(([tier])=>tier===xPollTier(author))[1]+" tier";
    if(badge&&badge.textContent!==label)badge.textContent=label;
  }
  const sources=[...authors.values(),...accounts.filter(a=>!authors.has(a.author_url.toLowerCase()))];
  for(const [tier] of xPollTiers){
    const button=field("connector-filter-"+item.generation+"-tier-"+tier);
    if(!button)continue;
    const count=sources.filter(a=>xPollTier(a)===tier).length;
    const counter=button.querySelector(".author-filter-count");
    const text=formatNumber(count);
    if(counter.textContent!==text)counter.textContent=text;
    button.title="Polling tier for this author · "+text+" matching "+(count===1?"author":"authors");
    button.setAttribute("aria-description",button.title);
  }
}
async function savePollingTier(item,author,target,retry=false){
  const key=pollTierKey(item,author),scope=undoScope(),installation=browserSession?.installation,session=csrf;
  const sameSession=()=>!sessionSuspended&&installation===browserSession?.installation&&session===csrf;
  const ongoing=pollTierEdits.get(key);
  if(ongoing&&!ongoing.error){
    if(ongoing.target!==target){ongoing.target=target;renderConnectors(connectorItems);}
    return;
  }
  const current=connectorItems.find(x=>x.generation===item.generation);
  const edit={target,scope,handle:connectorHandle(author)};
  pollTierEdits.set(key,edit);
  removeProgressNotice("poll-tier:"+key);
  const path=scopedPath("/api/v2/connectors/twitter/poll-tier");
  const statusPath=scopedPath("/api/v2/connectors/status");
  let expected=desiredPollTier(current,author);
  const latest=async()=>{
    const data=await call(statusPath);
    return data.items.find(x=>x.generation===item.generation);
  };
  const accept=saved=>{
    if(!saved||sessionSuspended||scope!==undoScope())return;
    ++connectorStatusLoad;
    connectorItems=connectorItems.map(x=>x.generation===saved.generation?newestConnectorSnapshot(x,saved):x);
    if(activePage==="connectors-page")renderConnectors(connectorItems);
  };
  renderConnectors(connectorItems);
  // Serial delivery keeps rapid edits below the writer's queue limit, while
  // every card stays editable and shows its latest selection immediately.
  const save=pollTierQueue.then(async()=>{
    if(sameSession()&&(sessionRenewal||sessionCheckDue()))await refreshBrowserSession();
    if(retry&&sameSession()){
      const saved=await latest();
      expected=desiredPollTier(saved,author);accept(saved);
    }
    if(!expected)throw Error("This author changed. Refresh before editing its tier.");
    while(edit.target!==expected){
      if(!sameSession())throw Error("The workspace session changed. Retry the tier edit after reconnecting.");
      const sent=edit.target;
      try{
        const saved=await call(path,{generation:item.generation,author_url:author.author_url,
          started_at:author.monitoring_started_at,expected_tier:expected,poll_tier:sent});
        if(desiredPollTier(saved,author)!==sent)throw Error("The server did not confirm the requested tier.");
        expected=sent;accept(saved);
      }catch(error){
        // A missing reply can follow a durable save. Verify before reporting
        // a failure or using the previous tier as the next edit's baseline.
        const saved=sameSession()?await latest().catch(()=>null):null;
        const actual=desiredPollTier(saved,author);
        accept(saved);
        if(actual!==sent&&actual!==edit.target)throw error;
        expected=actual;
      }
    }
  });
  pollTierQueue=save.catch(()=>{});
  try{
    await save;
    pollTierEdits.delete(key);
  }catch(error){
    edit.error=error.message||"Could not confirm the tier change. Retry to check the current settings.";
    notifyPollTierFailure(key,edit);
  }finally{
    if(scope===undoScope()&&activePage==="connectors-page"&&!sessionSuspended){
      syncPollingTierControls(field("connector-list"),connectorItems);
      renderConnectors(connectorItems);
    }
  }
}
function authorSignal(a,preferences=authorSignalSettings()){
  const c=a.acceptance||{},accepted=c.accepted||0;
  const resolved=accepted+(c.discarded||0)+(c.set_aside||0);
  return resolved>=preferences.minimum?accepted/resolved:NaN;
}
function watchListHeading(panel,item){
  const noun=watchMemberNoun(item.definition.kind);
  const {header}=panelHeading(panel,"Monitored "+noun+"s","h4");
  header.classList.add("monitored-authors-heading");
  const controls=append(header,"div","");controls.className="toolbar watch-list-controls";
  const label=append(controls,"label","Sort");label.className="watch-list-order";
  const order=append(label,"select","");
  order.id="watch-order-"+item.generation;
  order.setAttribute("aria-label","Sort monitored "+noun+"s");
  for(const [value,text] of [["configured","Configured order"],["overdue-desc","Live poll overdue ↓"],["added-asc","Added: oldest first"],["added-desc","Added: newest first"],["acceptance-desc","Acceptance rate ↓"],["acceptance-asc","Acceptance rate ↑"]]){
    append(order,"option",text).value=value;
  }
  order.value=connectorWatchOrder.get(item.generation)||"configured";
  order.title="Sort by time beyond the coverage target, when the "+noun+" was added, or acceptance rate. Entries without discoveries appear last when sorting by acceptance rate.";
  order.onchange=()=>{
    desk.providerState(item).sort=[];
    connectorWatchOrder.set(item.generation,order.value);renderConnectors(connectorItems,true);
    field(order.id)?.focus({preventScroll:true});
  };
  watchAddControl(item,panel,"top",controls,header);
  return order.value;
}
function orderWatchMembers(authors,order){
  if(order==="overdue-desc")return [...authors].sort((a,b)=>(b.overdue_seconds||0)-(a.overdue_seconds||0));
  if(order==="added-asc"||order==="added-desc"){
    // Membership creation is independent of the last successful poll.
    // Queued additions are newer than active memberships; ties preserve configured order.
    return [...authors].sort((a,b)=>{
      if(!!a.queued_addition!==!!b.queued_addition)
        return (a.queued_addition?1:-1)*(order==="added-asc"?1:-1);
      const x=Date.parse(a.monitoring_started_at),y=Date.parse(b.monitoring_started_at);
      if(!Number.isFinite(x)||!Number.isFinite(y))return Number.isFinite(y)-Number.isFinite(x);
      return order==="added-asc"?x-y:y-x;
    });
  }
  if(order!=="acceptance-desc"&&order!=="acceptance-asc")return authors;
  const rate=a=>a.acceptance?.discovered>0?a.acceptance.accepted/a.acceptance.discovered:null;
  return [...authors].sort((a,b)=>{
    const x=rate(a),y=rate(b);
    if(x===null||y===null)return x===y?0:x===null?1:-1;
    return order==="acceptance-desc"?y-x:x-y;
  });
}
let connectorActivityDays="lifetime",connectorActivityRendered=null;
function connectorActivityVisible(){
  return activePage==="connectors-page"&&activeConnectorTab==="overview"&&selectedCollection&&
    !sessionSuspended&&!field("connector-overview").hidden;
}
function selectConnectorActivityPeriod(days){
  if(days===connectorActivityDays&&connectorActivityRendered)return;
  connectorActivityDays=days;
  return refreshConnectorActivity(false,{selection:true});
}
function renderConnectorActivity(pulse){
  pulse=projectConnectorActivity(pulse);
  const panel=field("connector-collection-status"),health=field("connector-health-summary"),now=Date.parse(pulse.as_of);
  const active=document.activeElement;
  const focus=panel.contains(active)||health.contains(active)?active.dataset.overviewFocus:null;
  preserveViewport(()=>{
    panel.hidden=false;panel.replaceChildren();delete panel.dataset.stale;
    const {header}=panelHeading(panel,"Collection reliability");
    activityPeriods(header,pulse.days,selectConnectorActivityPeriod,true);
    quietText(panel,dateStamp(pulse.as_of,"Updated ")).classList.add("connector-activity-updated");
    renderCollectionReliability(panel,pulse,"connector-intake",{showPending:true});
    health.hidden=false;health.replaceChildren();
    const {identity}=panelHeading(health,"Source connectors");
    connectorHealthBadge(identity,pulse,now);
    renderConnectorHealthTable(health,pulse,now,kind=>()=>openConnectorProvider(kind));
    if(focus){
      const controls=panel.parentElement.querySelectorAll("[data-overview-focus]");
      const target=[...controls].find(el=>el.dataset.overviewFocus===focus);
      target?.focus({preventScroll:true});
    }
  });
}
async function refreshConnectorActivity(force=false,{preload=false,selection=false}={}){
  if(sessionSuspended||!selectedCollection||!preload&&!connectorActivityVisible())return;
  const panel=field("connector-collection-status"),snapshot=activitySnapshot("/api/v2/connectors/activity");
  const initial=!preload&&(panel.dataset.scope!==snapshot.scope||panel.hidden);
  if(!force&&!initial&&!preload&&!selection&&connectorViewportMoving())return;
  if(initial){
    connectorActivityRendered=null;
    panel.dataset.scope=snapshot.scope;delete panel.dataset.stale;panel.hidden=false;panel.replaceChildren();
    panelHeading(panel,"Collection reliability");quietText(panel,"Loading activity…");
    field("connector-health-summary").hidden=true;
  }
  function show(){
    const pulse=snapshot.data?.periods[connectorActivityDays];
    if(pulse&&pulse!==connectorActivityRendered){
      renderConnectorActivity(pulse);connectorActivityRendered=pulse;
    }
    if(snapshot.error){
      panel.dataset.stale="true";
      const updated=panel.querySelector(".connector-activity-updated");
      if(updated)updated.textContent="Activity unavailable · showing last confirmed information";
      else if(!panel.querySelector(".overview-periods"))preserveViewport(()=>{
        panel.replaceChildren();const {header}=panelHeading(panel,"Collection reliability");
        activityPeriods(header,connectorActivityDays,selectConnectorActivityPeriod,true);
        emptyState(panel,"Could not load connector activity.");
        button(panel,"Retry",()=>refreshConnectorActivity(true));
      });
    }
  }
  if(!preload)show();
  if(selection&&snapshot.data)return;
  const load=loadActivitySnapshot(snapshot,force||selection);
  if(!preload&&snapshot.loading)panel.setAttribute("aria-busy","true");
  if(!load)return;
  if(await load&&currentActivitySnapshot(snapshot)){
    panel.removeAttribute("aria-busy");
    if(connectorActivityVisible()&&(force||initial||!connectorViewportMoving()))show();
    else if(preload&&snapshot.error)snapshot.at=0;
  }
}

function renderConnectorsContent(items,force=false){
  renderConnectorNavigation();
  // Never destroy a live inline form during the 1.5-second status refresh.
  // The last fetched snapshot is rendered as soon as the draft closes.
  if(connectorEditPanel?.isConnected&&connectorEditPanel.querySelector("form")||authorDrafts.size&&!force)return;
  const signature=connectorDisplaySignature(items);
  if(!force&&signature===connectorSignature)return;
  connectorSignature=signature;
  const panel=field("connector-list");
  const focusedTier=panel.querySelector(".connector-poll-tier:focus")?.dataset.author;
  const focusedSummary=viewportKey(panel.querySelector(dashboardDisclosures+" > summary:focus")?.parentElement);
  const openDisclosures=new Set([...panel.querySelectorAll(dashboardDisclosures+"[open]")].map(el=>el.dataset.scrollKey));
  const focusedChart=document.activeElement?.matches(".connector-activity-column")?document.activeElement.dataset:null;
  // Keep the live card attached across changes to the rest of a connector.
  // Its timeline, open history, text selection and keyboard focus survive.
  const groups=new Map();
  // A refresh may beat the browser's queued scroll event.
  for(const list of panel.querySelectorAll(".connector-slot-errors[data-slot]"))
    if(list.clientHeight)rememberErrorScroll(list);
  for(const child of [...panel.children]){
    if(child.dataset.generation&&items.some(item=>item.generation===child.dataset.generation))
      groups.set(child.dataset.generation,child);
    else if(!child.dataset.generation||!undoPending("connector:"+child.dataset.generation))child.remove();
  }
  for(const item of items) {
    const row=groups.get(item.generation)||append(panel,"section","");
    const live=row.querySelector(":scope > .connector-live-polls");
    const offsets=new Map([...row.querySelectorAll(".connector-backends .table-scroll")].map(
      table=>[table.getAttribute("aria-label"),[table.scrollLeft,table.scrollTop]]));
    for(const child of [...row.children])if(child!==live&&!child.matches("dialog.source-inspector[open]"))child.remove();
    row.dataset.undoKey="connector:"+item.generation;row.dataset.generation=item.generation;
    row.classList.add("connector-group");row.dataset.connectorKind=item.definition.kind;
    row.hidden=activeConnectorTab!==item.definition.kind;
    const header=connectorPanel(row,item,"header-card",live);
    const {header:connectorHeader,identity:states}=panelHeading(header,connectorProviderName(item.definition.kind));
    states.prepend(connectorProviderIcon(item.definition.kind));
    const progress=item.progress||{},localBusy=connectorBusy.has(item.generation);
    const running=["discovering","admitting"].includes(progress.phase);
    const definition=item.definition,twitter=definition.kind==="twitter"&&Array.isArray(item.authors);
    const rss=isFeedKind(definition.kind),reddit=definition.kind==="reddit";
    const watchList=isWatchKind(definition.kind)&&Array.isArray(item.authors);
    const desired=editableConnectorDefinition(item);
    const focusedStamp=focusedChart?.generation===item.generation?focusedChart.stamp:null;
    badge(states,item.enabled?"enabled":"paused");
    if(running||localBusy)badge(states,"running","warn");
    else if(!watchList&&item.error_code)badge(states,...pollFailureBadge(item,item));
    else if(!watchList&&item.coverage)badge(states,item.coverage==="provider_window"?"Window finished (provider-limited)":item.coverage);
    const batches=watchList?item.authors.filter(a=>a.pending_batch):item.pending_batch?[item]:[];
    if(item.pending_batch&&!running)badge(states,batches.length>1?batches.length+" pending batches":"Pending batch","warn");
    const blockingAuthor=progress.account?" ("+connectorHandle({author_url:progress.account})+")":"";
    if(item.pending_configuration)quietText(header,"Configuration queued · "+(item.pending_batch?
      "Waiting for retained items to settle.":running?
      "Waiting for the current poll"+blockingAuthor+" to finish.":"Waiting for the scheduler to apply changes.")).classList.add("queued-change");
    const act=async(action,digest=null,authorUrl=null,verify=false)=>{
      const busy=action==="poll"?connectorBusy:connectorControlsBusy;
      if(busy.has(item.generation)||action==="poll"&&connectorControlsBusy.has(item.generation))return;
      const sweep=action==="poll"&&watchList&&!authorUrl;
      const collection=selectedCollection,load=connectorLoad,installation=browserSession?.installation;
      const sameWorkspace=()=>selectedCollection===collection&&!sessionSuspended&&browserSession?.installation===installation&&
        connectorItems.some(current=>current.generation===item.generation);
      const stillHere=()=>sameWorkspace()&&connectorLoad===load&&activePage==="connectors-page";
      const order=a=>twitter?xPollTiers.findIndex(([tier])=>tier===xPollTier(a)):Number(!a.priority);
      const targets=sweep?[...batches,...item.authors.filter(a=>a.enabled&&!a.pending_batch).sort((a,b)=>order(a)-order(b))].filter(a=>!a.protected):
        [item.authors?.find(a=>a.author_url===authorUrl)||{author_url:authorUrl,enabled:true}];
      if(!targets.length)return;
      const queues=new Map(),outcomes=new Map();
      for(const target of targets){
        const service=verify?"twexapi":target.effective_backend||(item.backend_telemetry?.length===1?item.backend_telemetry[0].id:"default");
        if(!queues.has(service))queues.set(service,[]);
        queues.get(service).push(target);
      }
      const operationId="poll:"+item.generation;
      const operationTitle=(verify?"Checking freshness for ":"Polling ")+(twitter&&authorUrl?connectorHandle({author_url:authorUrl}):connectorProviderName(definition.kind));
      const summary=()=>{
        const values=[...outcomes.values()];
        return "Watch-list poll: "+outcomes.size+"/"+targets.length+" "+watchMemberNoun(definition.kind)+"s attempted · "+
          values.filter(x=>x==="complete").length+" completed · "+
          values.filter(x=>x==="failed").length+" failed · "+
          (values.includes("protected")?values.filter(x=>x==="protected").length+" protected · ":"")+
          values.filter(x=>x==="continuation").length+" with more pages";
      };
      busy.add(item.generation);
      if(action==="poll"){
        removeProgressNotice(operationId);
        progressNotice(operationId,operationTitle,{total:sweep?targets.length:null,detail:"Starting poll…"});
        const operation=progressNotices.get(operationId);
        if(operation&&sweep){operation.targets=targets.length;operation.attempted=0;}
      }
      async function runQueue(queue,service){
        let result,stop=null,revision=item.revision,latest=item;
        const schedule=()=>result.backend_telemetry?.find(b=>b.id===(result.deferred_backend||service));
        while(queue.length&&sameWorkspace()){
          const target=queue.shift(),url=target.author_url;
          if(action==="poll"&&url&&latest!==item){
            const currentAuthor=latest.authors?.find(a=>a.author_url===url||twitter&&a.author_url.toLowerCase()===url.toLowerCase());
            if(!currentAuthor||sweep&&!currentAuthor.enabled&&!currentAuthor.pending_batch)continue;
          }
          if(url)connectorPollAuthor.set(item.generation,url);
          if(stillHere())renderConnectors(connectorItems);
          if(sweep){
            const detail=(verify?"Checking freshness for ":"Polling ")+connectorHandle({author_url:url});
            progressNotice(operationId,operationTitle,{value:outcomes.size,total:targets.length,detail});
          }
          let pacingRetries=0;
          while(sameWorkspace()){
            result=await call("/api/v2/connectors/"+item.id+"/actions",
              {revision,action,generation:item.generation,...(verify?{verify_freshness:true}:{}),...(digest?{digest}:{}),...(url?{author_url:url}:{})});
            if(!sameWorkspace())return;
            if(action==="poll"&&!result.deferred_reason){
              if(sweep){
                outcomes.set(url,result.error_code?"failed":result.coverage==="continuation"?"continuation":"complete");
                const operation=progressNotices.get(operationId);
                if(operation)operation.attempted=outcomes.size;
              }
              // The action returns the committed checkpoint. An in-flight
              // status response may still describe the previous page.
              ++connectorStatusLoad;
              connectorItems=connectorItems.map(current=>current.generation===result.generation&&
                (!current.status_at||current.status_at<=result.status_at)?newestConnectorSnapshot(current,result):current);
              if(activePage==="connectors-page")renderConnectors(connectorItems,authorDrafts.size>0);
            }else await refreshConnectors();
            if(!sameWorkspace())return;
            if(action!=="poll"||result.deferred_reason!=="provider_pacing")break;
            const delay=Date.parse(result.deferred_until)-Date.now()+150;
            const timing=schedule();
            const waitLimit=(timing?.rate?.page_gap_seconds??result.provider_schedule?.page_gap_seconds??15)*1000+1000;
            if(!(timing?timing.rate?.blocked_until||timing.pause_until||timing.backoff_until:result.provider_pause_until||result.provider_backoff_until)&&Number.isFinite(delay)&&delay<=waitLimit&&pacingRetries++<4){
              progressNotice(operationId,operationTitle,{state:"waiting",value:outcomes.size,total:sweep?targets.length:null,detail:"Waiting for provider pacing"});
              await new Promise(resolve=>setTimeout(resolve,Math.max(150,delay)));
              if(sameWorkspace())progressNotice(operationId,operationTitle,{value:outcomes.size,total:sweep?targets.length:null,detail:"Retrieving provider page…"});
              continue;
            }
            break;
          }
          if(!sameWorkspace())return;
          if(action!=="poll")break;
          if(result.generation!==item.generation||result.enabled!==item.enabled){
            stop="Connector monitoring state changed; refresh before continuing.";break;
          }
          // A queued edit can become active at this page boundary. Continue
          // the original pass against its returned revision, skipping removed
          // or newly paused members instead of aborting unrelated authors.
          revision=result.revision;latest=result;
          if(result.deferred_reason){
            stop=result.deferred_reason==="provider_pacing"?pollWaitLabel(result,result)+" · Retry after "+shortDate(result.deferred_until):
              "No active author eligible for polling.";
            break;
          }
          if(sweep){
            if(result.authors?.find(a=>a.author_url===url)?.protected){
              outcomes.set(url,"protected");continue;
            }
            // Only a provider-wide cooldown stops the remaining sources.
            const timing=schedule();
            const until=timing?timing.rate?.blocked_until||timing.pause_until||timing.backoff_until:result.provider_pause_until||result.provider_backoff_until;
            if(until&&queue.length&&Date.parse(until)>connectorNow(result)){
              stop=(timing?.label||"Provider")+" cooldown until "+shortDate(until)+".";break;
            }
            // On paused connectors continue open windows in rounds, so a
            // long backfill cannot monopolize the manual pass. Enabled
            // connectors already continue pages through their scheduler.
            if(!result.error_code&&!result.enabled&&target.enabled&&result.coverage==="continuation")
              queue.push(target);
          }else if(result.authors?.find(a=>a.author_url===url)?.protected){
            stop=result.protection_detail||"Protected account. Polling and archival paused.";break;
          }else if(!result.error_code&&result.coverage==="continuation"&&
                   (!result.enabled||url&&result.authors?.find(a=>a.author_url===url)?.enabled===false)){
            queue.push(target);
          }
        }
        return {result,stop};
      }
      try{
        const settled=await Promise.allSettled([...queues].map(([service,queue])=>runQueue(queue,service)));
        if(!sameWorkspace())return;
        const failed=settled.find(entry=>entry.status==="rejected");
        if(failed)throw failed.reason;
        const result=settled[0].value?.result,stop=settled.map(entry=>entry.value?.stop).filter(Boolean).join(" · ");
        const captionUploads=action==="poll"&&result?.definition?.kind==="youtube"?
          (sweep?result.authors:result.authors.filter(a=>a.author_url===authorUrl)).flatMap(a=>a.caption_queue||[]):[];
        const captionStatus=captionUploads.length?captionQueueSummary(captionUploads,result.definition.settings.caption_delay_seconds,connectorNow(result)):"";
        const verified=verify&&result?.authors?.find(a=>a.author_url===authorUrl)?.freshness;
        const pollStatus=verified?(verified.inconclusive?"TwexAPI returned no eligible posts. Freshness remains uncertain.":
          verified.catchup?freshnessInfo({freshness:verified}).reason:
          "TwexAPI checked one page · "+plural(verified.missed||0,"late post")+(verified.status==="behind"?" · Live polling will continue":"")):action==="poll"&&(result?.coverage==="continuation"?
          "Page processed. More pages remain in this window.":result?.last_completed_end?
          "Polling window finished through "+shortDate(result.last_completed_end)+".":"Collection page completed.");
        const message=sweep?summary()+(stop?" · "+stop:"")+(captionStatus?" · "+captionStatus:""):
          stop|| (result?.error_code?(result.error_detail||connectorError(result.error_code)):
          pollStatus?pollStatus+(captionStatus?" "+captionStatus+".":""):
            "Connector "+action+" completed.");
        if(stillHere()){
          if(action==="poll")field("status").textContent=message;
          else announce(message);
        }
        else if(action==="poll")progressNotice(operationId,operationTitle,{state:result?.error_code?"failed":stop?"paused":"completed",
          value:outcomes.size,total:sweep?targets.length:null,detail:message});
        return message;
      }catch(error){
        if(stillHere())throw Error(sweep?summary()+" · Stopped: "+error.message:error.message);
        if(action==="poll"&&sameWorkspace())progressNotice(operationId,operationTitle,{state:"failed",detail:error.message});
      }finally{
        busy.delete(item.generation);
        if(action==="poll")connectorPollAuthor.delete(item.generation);
        if(stillHere()){
          if(action==="poll")removeProgressNotice(operationId);
          renderConnectors(connectorItems);
          const refresh=refreshConnectors().catch(()=>{});
          if(!twitter||!authorUrl)await refresh;
        }
        void refreshNavigationCounts();
      }
    };
    const edit=button(connectorHeader,watchList?"Connector settings":"Edit",()=>connectorEditor(item,header,connectorHeader.nextSibling));
    const controls=panelActions(header);controls.classList.add("connector-controls");
    edit.dataset.scrollKey="connector-settings:"+item.generation;
    panelToggleState(edit,false,watchList?"Connector settings":"Edit","Close settings");
    const defaults=policyLine(connectorPolicy(definition),{routing:watchList});
    const policyText=quietText(header,Object.keys(definition.archive_by_priority||{}).length?
      "Default · "+defaults+" · Archive overrides by research priority":defaults);
    policyText.classList.add("connector-author-policy");
    header.insertBefore(policyText,controls);
    const changeAuthor=async(author,changes=null)=>{
      if(connectorEditPanel||authorSaveBusy)throw Error("Finish saving the current edit first.");
      const scope=undoScope();
      const key=watchMemberField(definition.kind),subject=humanLabel(watchMemberNoun(definition.kind));
      const matching=a=>sameWatchMember(definition.kind,a,author);
      const account=desired.settings[key].find(matching);
      if(!account)throw Error(subject+" removal is already queued.");
      const sources=desired.settings[key].map(a=>matching(a)?{...a,...(changes??{enabled:!account.enabled})}:a);
      const saved=await call("/api/v2/connectors/configure",{definition:{...desired,settings:{...desired.settings,[key]:sources}},
        revision:editableConnectorRevision(item)});
      if(scope!==undoScope()||sessionSuspended)return;
      ++connectorStatusLoad;
      connectorItems=connectorItems.map(x=>x.generation===saved.generation?newestConnectorSnapshot(x,saved):x);
      renderConnectors(connectorItems,true);
      const refresh=refreshConnectors().catch(()=>{});
      if(!twitter)await refresh;
      if(saved.pending_configuration)field("status").textContent=subject+" change queued.";
      else announce(changes?(changes.priority?"Priority monitoring enabled.":"Normal monitoring selected."):
        subject+(account.enabled?" paused.":" resumed."));
      return saved.pending_configuration?"Change queued":account.enabled?"Monitoring paused":"Monitoring resumed";
    };
    if(watchList){
      const capacity=item.provider_schedule;
      const noun=watchMemberNoun(definition.kind);
      const capacityText=quietText(header,item.authors.length+" watched "+noun+(item.authors.length===1?"":"s")+
        " · "+item.authors.filter(a=>a.enabled&&!a.protected).length+" enabled"+
        (item.authors.some(a=>a.protected)?" · "+item.authors.filter(a=>a.protected).length+" protected":"")+(capacity?
          " · "+capacity.target_polls_per_hour+" planned polls/h · "+
          (capacity.target_pages_per_hour==null?"":capacity.target_pages_per_hour+" estimated pages/h · ")+
          capacity.page_budget_per_hour+" page slots/h"+
          (capacity.target_requests_per_hour==null?"":" · "+capacity.target_requests_per_hour+" estimated requests/h including lookups"):""));
      header.insertBefore(capacityText,controls);
      if(capacity&&(capacity.capacity_shortfall||capacity.target_exceeds_budget))
        quietText(header,"Configured deadlines may exceed the local request budget.").classList.add("warning-text");
    }else{
      const initial=quietText(header,"Initial collection: "+(definition.initial_mode==="backfill"?
        "Backfill "+definition.backfill_days+" day"+(definition.backfill_days===1?"":"s"):humanLabel(definition.initial_mode)));
      header.insertBefore(initial,controls);
      if(running||localBusy||item.pending_batch)connectorProgress(header,item,null,progress,running||localBusy,item.pending_batch);
    }
    backendTelemetry(row,item,live);
    for(const table of row.querySelectorAll(".connector-backends .table-scroll")){
      const offset=offsets.get(table.getAttribute("aria-label"));
      if(offset)table.scrollTo(...offset);
    }
    connectorPollStatus(row,item,running||localBusy,focusedStamp,live);
    if(!live)createLivePollCard(row,item);
    const reliability=connectorCollectionMetrics(row,item,{flat:true});
    if(watchList&&Object.keys(item.removed_author_intake||{}).length){
      const removed=statSection(reliability,"Intake from previous "+watchMemberNoun(definition.kind)+" memberships",{secondary:true});
      countsRow(removed,item.removed_author_intake,connectorCountLabels);
    }
    if(!watchList)connectorWindowStats(reliability,item,item.generation,item);
    desk.providerState(item);
    const members=watchList?connectorPanel(row,item,"members-card"):null;
    const memberOrder=watchList?watchListHeading(members,item):null;
    const memberNoun=watchMemberNoun(definition.kind),memberField=watchMemberField(definition.kind);
    const queued=watchList?desired.settings[memberField]
      .filter(member=>!item.authors.some(a=>sameWatchMember(definition.kind,a,member)))
      .map(member=>({...member,author_url:rss?member.endpoint:definition.kind==="youtube"?youtubeEndpoint(member).locator:member.author_url,queued_addition:true})):[];
    const filtered=watchList?filterConnectorSources(members,item,[...item.authors,...queued],memberNoun):null;
    if(twitter){
      const {group,pausedSection,pausedTitle,pausedGroup}=watchListGroups(members,item,"authors");
      function renderQueuedAuthor(queued){
        const a=append(queued.enabled?group:pausedGroup,"section","");a.className="watched-author";
        a.dataset.author=queued.author_url;a.dataset.undoKey="author:"+item.generation+":"+queued.author_url;
        const {header:authorHeader,identity:heading}=panelHeading(a,sourceEndpointName(twitterEndpoint(queued)));
        badge(heading,"Addition queued","warn");
        filtered.sourceBadges(heading,queued);
        const tools=watchEditControl(item,queued,a,authorHeader).parentElement;
        button(tools,"Remove author",()=>removeWatchMember(item,queued.author_url,connectorHandle(queued),a.dataset.undoKey),"danger");
        reattachWatchEditor(item,queued,a,authorHeader);
      }
      // A modal refresh only needs this author's detailed controls. The
      // sources table still uses the full list and close rebuilds all cards.
      const inspected=row.querySelector("dialog.inspection-sheet[open]")?.locator;
      const needed=inspected&&row.dataset.view!=="details"?
        filtered.visible.filter(a=>a.author_url===inspected||authorDrafts.has(authorDraftKey(item,a.author_url))):filtered.visible;
      for(const author of orderWatchMembers(needed,memberOrder)){
        if(author.queued_addition){renderQueuedAuthor(author);continue;}
        const a=append(author.enabled?group:pausedGroup,"section","");a.className="watched-author";
        a.dataset.author=author.author_url;a.dataset.undoKey="author:"+item.generation+":"+author.author_url;
        const {header:authorHeader,identity:heading}=panelHeading(a,sourceEndpointName(twitterEndpoint(author)));
        const authorEdit=watchEditControl(item,author,a,authorHeader);
        const authorProgress=author.progress||(progress.account===author.author_url&&(running||item.pending_batch)?progress:null);
        const localAuthor=author.backend_active||connectorPollAuthor.get(item.generation)===author.author_url;
        const authorRunning=authorProgress&&["discovering","admitting"].includes(authorProgress.phase);
        const pending=!!author.pending_batch;
        const inProgress=!!authorRunning||localAuthor;
        const paused=!item.enabled||!author.enabled;
        const [status,tone]=inProgress?["Running","warn"]:author.protected?["Protected","warn"]:pending?["Pending batch","warn"]:
          author.error_code?pollFailureBadge(item,author):paused?["Paused","neutral"]:
          author.overdue_seconds?["Live poll overdue","warn"]:author.live_status==="initial_backfill"?["Initial backfill","neutral"]:
          author.window_begin?["Continuing","neutral"]:!author.last_attempt?["Awaiting first poll","neutral"]:["Monitoring","good"];
        if(author.protected){
          protectedLock(heading);
          const hold=quietText(a,"Protected account. Polling and archival are on hold. ");
          hold.classList.add("warning-text");
          if(author.privacy_due_at){
            hold.append(slotStamp(author.privacy_due_at,"Next FxTwitter privacy check "),
              ". Checked every 4 hours for free. Active work resumes automatically when the profile is public.");
          }else hold.append("Use Poll now to recheck the profile on FxTwitter.");
        }else if(author.privacy_unknown){
          quietText(a,"Account privacy unknown. FxTwitter could not confirm access. The account may be private, renamed or unavailable. Use Poll now to check again.").classList.add("warning-text");
        }
        badge(heading,status,tone);
        filtered.sourceBadges(heading,author,status);
        if(author.monitoring_reason)append(a,"p",author.monitoring_reason).className="monitoring-reason";
        const context=[
          "Every "+Math.round(author.interval_seconds/60*10)/10+" min"];
        const total=profilePostCount(twitterEndpoint(author),author.statuses_count);
        if(total)context.push(total);
        if(author.rate_per_day!=null)context.push(Math.round(author.rate_per_day*10)/10+" posts/day");
        if(author.batching){
          const b=author.batching;
          context.push("Batch target ≈"+formatNumber(Math.round(b.target_posts*10)/10)+" posts"+
            (b.learned?" ("+formatNumber(Math.round(b.capacity*10)/10)+" usable/page)":""));
        }
        const source=definition.settings.accounts.find(x=>x.author_url===author.author_url);
        if(source){
          renderAuthorOrigin(a,source.discovery_context,item.generation+":"+author.author_url);
          const policy=effectiveWatchPolicy(author,item);
          const replyMode=author.reply_mode||(source.include_replies===false?"disabled":source.reply_criteria||"selective");
          if(source.include_reposts)context.push("Reposts included");
          context.push("Replies: "+(policy.archive==="all"?(replyMode==="disabled"?"No":"Yes"):humanLabel(replyMode)),policyLine(policy,{routing:false}));
        }
        quietText(a,context.join(" · ")).classList.add("connector-author-policy");
        monitoringFacts(a,item,author,inProgress);
        const desiredAuthor=desired.settings.accounts.find(x=>x.author_url.toLowerCase()===author.author_url.toLowerCase());
        connectorMemberDetails(a,item,author,authorProgress,inProgress,pending,desiredAuthor);
        const tools=authorEdit.parentElement;
        authorDebugControl(tools,item,author);
        const tier=append(tools,"select","");
        tier.className="connector-poll-tier";
        tier.dataset.author=author.author_url.toLowerCase();
        tier.setAttribute("aria-label","Polling tier");
        tier.replaceChildren(...xPollTiers.map(([key,label])=>new Option(label+" tier",key)));
        tier.oninput=tier.onchange=()=>{void savePollingTier(item,author,tier.value);};
        append(tools,"small","").setAttribute("role","status");
        const retryTier=button(tools,"Retry",()=>savePollingTier(item,author,
          pollTierEdits.get(pollTierKey(item,author))?.target??tier.value,true),"quiet");
        retryTier.setAttribute("aria-label","Retry polling tier for "+connectorHandle(author));
        retryTier.hidden=true;
        const pause=button(tools,desiredAuthor?.enabled?"Pause author":"Resume author",()=>authorCommand(a,
          desiredAuthor?.enabled?"pause":"resume",()=>changeAuthor(author)));
        const poll=button(tools,"Poll now",()=>authorCommand(a,"poll",()=>act("poll",null,author.author_url)));
        const remove=button(tools,"Remove author",()=>removeWatchMember(item,author.author_url,connectorHandle(author),a.dataset.undoKey),"danger");
        authorEdit.dataset.unavailable=String(!desiredAuthor);pause.disabled=!desiredAuthor;
        const queuedMessages=[];
        if(!desiredAuthor)queuedMessages.push("Removal queued.");
        else{
          if(desiredAuthor.enabled!==author.enabled)queuedMessages.push(desiredAuthor.enabled?"Resume queued.":"Pause queued.");
        }
        if(queuedMessages.length){
          const queuedStatus=quietText(a,queuedMessages.join(" "));
          queuedStatus.classList.add("warning-text");authorHeader.after(queuedStatus);
        }
        const activeBackend=item.authors.some(a=>a.backend_active&&a.effective_backend===author.effective_backend);
        poll.disabled=localBusy||(author.effective_backend?activeBackend:running);
        if(poll.disabled)poll.title="A poll or connector action is already in progress.";
        remove.disabled=!desiredAuthor;
        reattachWatchEditor(item,author,a,authorHeader);
        a.inspectAuthor=panel=>inspectXAuthor(panel,a,item,author,{pause,poll,remove,tier,status,inProgress,
          verify:()=>act("poll",null,author.author_url,true)});
      }
      pausedTitle.textContent="Paused authors ("+pausedGroup.children.length+")";
      pausedSection.hidden=!pausedGroup.children.length;
      watchAddControl(item,members,"bottom");
    }else if(watchList){
      const {group,pausedSection,pausedTitle,pausedGroup}=watchListGroups(members,item,memberNoun+"s");
      for(const channel of orderWatchMembers(filtered.visible,memberOrder)){
        const section=append(channel.enabled?group:pausedGroup,"section","");section.className="watched-author";
        section.dataset.author=channel.author_url;section.dataset.undoKey="author:"+item.generation+":"+channel.author_url;
        const name=rss?rssFeedName(channel.endpoint,definition.kind):reddit?connectorHandle(channel):youtubeChannelName(channel);
        const {header,identity:heading}=panelHeading(section,name);
        const channelProgress=channel.progress||(progress.account===channel.author_url&&(running||item.pending_batch)?progress:null);
        const localChannel=connectorPollAuthor.get(item.generation)===channel.author_url;
        const inProgress=!!(channelProgress&&["discovering","admitting"].includes(channelProgress.phase))||localChannel;
        const pending=!!channel.pending_batch;
        const [status,tone]=channel.queued_addition?["Addition queued","warn"]:inProgress?["Running","warn"]:pending?["Pending batch","warn"]:
          channel.error_code?pollFailureBadge(item,channel):!item.enabled||!channel.enabled?["Paused","neutral"]:
          channel.overdue_seconds?["Live poll overdue","warn"]:channel.live_status==="initial_backfill"?["Initial backfill","neutral"]:
          !channel.last_attempt?["Awaiting first poll","neutral"]:["Monitoring","good"];
        badge(heading,status,tone);
        const routing=filtered.sourceBadges(heading,channel,status),mixedRouting=routing?.dataset.routing==="mixed";
        if(channel.gap_detected)badge(heading,"Possible missed uploads","warn");
        const desiredChannel=desired.settings[memberField].find(a=>sameWatchMember(definition.kind,a,channel));
        const edit=watchEditControl(item,channel,section,header,!!desiredChannel);
        if(channel.monitoring_reason)append(section,"p",channel.monitoring_reason).className="monitoring-reason";
        if(!channel.queued_addition){
          quietText(section,[(channel.initial_mode==="backfill"?"Backfill "+channel.backfill_days+" days":channel.initial_mode==="available"?(rss?"All available feed items":channel.backfill_uploads?"Backfill "+channel.backfill_uploads+" uploads":"Backfill all available uploads"):humanLabel(channel.initial_mode)),
            ...(reddit?[redditContentLabels[channel.content]]:[]),
            "Every "+Math.round(channel.interval_seconds/3600*100)/100+" h",
            (mixedRouting?"Feed default: ":"")+policyLine(effectiveWatchPolicy(channel,item),{routing:mixedRouting})].join(" · ")).classList.add("connector-author-policy");
          monitoringFacts(section,item,channel,inProgress);
          connectorMemberDetails(section,item,channel,channelProgress,inProgress,pending,desiredChannel);
        }
        if(!desiredChannel||desiredChannel.enabled!==channel.enabled){
          const note=quietText(section,!desiredChannel?"Removal queued.":desiredChannel.enabled?"Resume queued.":"Pause queued.");
          note.classList.add("warning-text");header.after(note);
        }
        const tools=edit.parentElement;
        if(!channel.queued_addition){
          if(!rss&&!reddit){const prioritize=button(tools,desiredChannel?.priority?"Remove priority":"Prioritize",()=>changeAuthor(channel,{priority:!desiredChannel?.priority}));
          prioritize.disabled=!desiredChannel;}
          const pause=button(tools,desiredChannel?.enabled?"Pause "+memberNoun:"Resume "+memberNoun,()=>changeAuthor(channel));
          pause.disabled=!desiredChannel;
          const poll=button(tools,"Poll now",()=>act("poll",null,channel.author_url));
          poll.disabled=running||localBusy;
        }
        const remove=button(tools,"Remove "+memberNoun,()=>removeWatchMember(item,channel.author_url,name,section.dataset.undoKey),"danger");
        remove.disabled=!desiredChannel;
        reattachWatchEditor(item,channel,section,header);
      }
      pausedTitle.textContent="Paused "+memberNoun+"s ("+pausedGroup.children.length+")";
      pausedSection.hidden=!pausedGroup.children.length;
      watchAddControl(item,members,"bottom");
    }else if(definition.kind==="pubmed"){
      const searches=connectorPanel(row,item,"members-card");
      panelHeading(searches,"Monitored search","h4");
      const source={...item,interval_seconds:definition.interval_seconds};
      const search=filterConnectorSources(searches,item,[source],"search");
      if(search.visible.length){
        const card=append(searches,"section","");card.className="watched-author";
        const {identity:heading}=panelHeading(card,"PubMed query","h4");
        search.sourceBadges(heading,source);
        quietText(card,definition.settings.query);
        monitoringFacts(card,item,source,running);
        button(panelActions(card),"Remove search",()=>queueConnectorRemoval(item),"danger");
      }
    }
    const control=button(controls,item.enabled?"Pause":"Resume",()=>act(item.enabled?"pause":"resume"));
    // A pause fences the old lease and retains frozen inputs, including
    // when the current poll was started from this tab.
    control.disabled=connectorControlsBusy.has(item.generation);
    control.title=item.enabled?"Stop recurring polling; retain frozen inputs and completed work.":
      control.disabled?"Wait for the current action to finish.":"Resume recurring polling.";
    const run=button(controls,"Run once",()=>act("poll"));
    if(watchList)run.title="Poll all enabled sources once; settle any pending batch first";
    run.disabled=running||localBusy||item.authors?.every(a=>a.protected||!a.enabled&&!a.pending_batch);
    if(run.disabled)run.title=running||localBusy?"A poll or connector action is already in progress.":"No enabled authors.";
    if(!item.enabled)for(const batch of batches){
      const name=watchList?(rss?batch.endpoint:connectorHandle(batch)):"";
      const label="Discard pending batch"+(name?" · "+name:"");
      const discard=button(controls,label,async()=>{
        const path=scopedPath("/api/v2/connectors/"+item.id+"/actions");
        queueRequest(label,["batch:"+item.generation],path,
          {revision:item.revision,action:"discard_pending",generation:item.generation,digest:batch.batch_digest},"connectors-page","Pending batch discarded.");
      });
      discard.disabled=running||localBusy;
      if(discard.disabled)discard.title="Wait for the current action to finish.";
    }
    button(controls,"Delete connector",()=>queueConnectorRemoval(item),"danger");
    // Restore source disclosures before the inspector measures and scrolls the rebuilt card.
    if(members&&openDisclosures.size)for(const details of members.querySelectorAll(dashboardDisclosures))
      details.open=openDisclosures.has(details.dataset.scrollKey);
    desk.provider(row,item,members,filtered?.visible);
    const sourceTools=twitter&&members.querySelector(".monitor-table > .desk-tools");
    if(sourceTools)bulkFreshnessButton(sourceTools,item,openDisclosures);
  }
  if(!items.length)emptyState(panel,"No connectors configured.");
  updateConnectorCreate();syncAuthorDraftControls();syncUndoRows();
  if(focusedSummary)panel.querySelector(focusedSummary+" > summary")?.focus({preventScroll:true});
  if(focusedTier&&document.activeElement===document.body)
    panel.querySelector(`.connector-poll-tier[data-author=${JSON.stringify(focusedTier)}]`)?.focus({preventScroll:true});
}
const connectorRefreshMs=1500;
let connectorRefreshStartedAt=null;
setInterval(async()=>{
  if(activePage==="connectors-page"&&!document.hidden&&!sessionSuspended&&connectorKinds.length&&
     !connectorViewportMoving()&&!connectorStatusStale&&connectorRefreshStartedAt!==null&&
     performance.now()-connectorRefreshStartedAt>3*connectorRefreshMs)
    renderConnectorScheduler(null,true);
  if(!selectedCollection||document.hidden||sessionSuspended||connectorRefreshStartedAt!==null)return;
  if(activePage==="connectors-page"? connectorViewScope!==undoScope()||!connectorKinds.length :
      !scheduledPollNotificationsEnabled()&&!progressIsActive("poll:")&&!progressIsActive("archive:")&&!progressIsActive("scheduled-poll"))return;
  connectorRefreshStartedAt=performance.now();
  try{await refreshConnectors({background:true});}catch{/* retain confirmed status; explicit reload shows service errors */}
  finally{connectorRefreshStartedAt=null;}
},connectorRefreshMs);
field("connector-new").onclick=report(()=>connectorEditor(null));
const connectorMiB=1024*1024;
function connectorEditor(item,host=null,before=null) {
  if(!connectorKinds.length||item&&!connectorKinds.some(model=>model.kind===item.definition.kind))
    throw Error("Connector provider catalogue is unavailable. Reopen Connectors and retry.");
  const returnTo=item?'[data-scroll-key='+JSON.stringify("connector-settings:"+item.generation)+']':"#connector-new";
  if(connectorEditPanel?.isConnected){
    if(connectorEditPanel.dataset.returnTo!==returnTo)throw Error("Close the open connector settings first.");
    if(connectorEditPanel===field("connector-editor")&&connectorEditPanel.hidden){
      // Resume the original tab, not an editor overlay on Overview.
      const origin=connectorEditPanel.dataset.connectorDraftTab;
      if(configuredConnectorTabs().includes(origin))selectConnectorTab(origin);
      else{
        connectorEditPanel.dataset.connectorDraftTab=activeConnectorTab;
        applyConnectorTab();updateConnectorCreate();
      }
      return;
    }
    if(!connectorEditPanel.querySelector('[aria-busy="true"]'))return closeConnectorEditor();
    return;
  }
  if(authorDrafts.size)throw Error("Close the open author editors first.");
  const launch=document.querySelector(returnTo),openLabel=item?(isWatchKind(item.definition.kind)?"Connector settings":"Edit"):"New connector";
  const panel=host?append(host,"div",""):field("connector-editor");
  if(host){panel.className="connector-inline-editor";if(before)host.insertBefore(panel,before);}
  panel.dataset.returnTo=returnTo;
  if(panel===field("connector-editor")){
    panel.dataset.connectorDraftTab=activeConnectorTab;panel.hidden=false;
  }
  beginConnectorEditor(panel,launch,openLabel,item?"Close settings":"Close new connector");
  append(panel,"h3",item?connectorProviderName(item.definition.kind)+" settings":"Create paused connector");
  const form=append(panel,"form","");
  function labeled(label,tag,value) {
    const l=append(form,"label",label+" ");const el=append(l,tag,"");
    el.setAttribute("aria-label",label);
    if(value!==undefined)el.value=value;
    return el;
  }
  const definition=item?editableConnectorDefinition(item):{};
  const kind=labeled("Kind","select");
  for(const entry of connectorKinds){
    if(!item&&connectorItems.some(x=>x.definition.kind===entry.kind))continue;
    kind.append(new Option(entry.label,entry.kind));
  }
  if(item)kind.value=definition.kind;
  kind.disabled=!!item;
  kind.parentElement.hidden=!!item;
  const destination=labeled("Destination collection","input",selectedCollection);
  destination.disabled=true;
  destination.title="To choose another destination, switch collections before creating a connector.";
  const interval=labeled("Interval (seconds)","input",definition.interval_seconds||3600);interval.type="number";interval.min="300";interval.max="604800";interval.required=true;
  const pollBytes=byteSlider(form,"Max poll size",definition.budget?.bytes??16*connectorMiB,{
    description:"Maximum total provider response bytes across all requests in one poll. Independent of per-response and storage limits."});
  const redditInterval=choiceSlider(form,"Poll interval",powersOfTwo(300,604800),definition.interval_seconds||900,pollDuration);
  const redditItems=choiceSlider(form,"Max items per poll",powersOfTwo(1,100),definition.budget?.items??100,formatNumber);
  const redditRequests=choiceSlider(form,"Max requests per poll",powersOfTwo(1,24),definition.budget?.requests??24,formatNumber);
  const mode=labeled("Initial collection","select");
  const days=labeled("Backfill days","input",definition.backfill_days||7);days.type="number";days.min="1";days.max="90";
  form.className="form-grid";
  const overrides=connectorOverrides(definition);
  const customizeRow=append(form,"div","");customizeRow.className="toolbar";
  const customize=button(customizeRow,"Customize connector policy",()=>{
    policyPanel.hidden=!policyPanel.hidden;
    panelToggleState(customize,!policyPanel.hidden,"Customize connector policy","Hide connector policy");
  });
  help(customize,"Optional. By default, authors use the collection policy. Customize only if this connector needs different defaults.");
  const readPolicy=classifierPolicyEditor(form,overrides,collectionPolicyForEditor,{prefix:"Default"});
  const archiveRules=append(form,"details","");archiveRules.className="classifier-wide priority-archive-rules";
  const rulesSummary=append(archiveRules,"summary","");
  quietText(archiveRules,"For automatic processing, choose what to save for each research priority. Individual source policies take precedence. Polling tiers and delivery stay unchanged.");
  const rulesFields=append(archiveRules,"div","");rulesFields.className="classifier-policy-fields";
  const priorityFields=Object.entries(sourcePriorities).map(([priority,label])=>{
    const select=classifierControl(rulesFields,label+" priority archive policy",definition.archive_by_priority?.[priority]||"",
      {choices:[["","Inherit"],...archiveChoices]});
    select.parentElement.classList.add("classifier-wide");
    return [priority,select];
  });
  const readRules=()=>Object.fromEntries(priorityFields.filter(([,input])=>input.value).map(([key,input])=>[key,input.value]));
  function refreshRules(){
    const inherited=readPolicy.operational().archive||collectionPolicyForEditor().archive;
    const label=archiveChoices.find(([key])=>key===inherited)[1];
    for(const [,select] of priorityFields)select.options[0].textContent="Inherit · "+label;
    const count=Object.keys(readRules()).length;
    rulesSummary.textContent="Archive by research priority · "+(count?count+" custom "+(count===1?"rule":"rules"):"Use connector default");
  }
  form.addEventListener("change",refreshRules);
  form.querySelector(".classifier-policy-editor").addEventListener("policyrefresh",refreshRules);
  refreshRules();
  const policyPanel=form.querySelector(".classifier-policy-editor");
  policyPanel.hidden=!hasConnectorOverrides(overrides);
  panelToggleState(customize,!policyPanel.hidden,"Customize connector policy","Hide connector policy");
  form.addEventListener("invalid",event=>{
    if(policyPanel.hidden&&policyPanel.contains(event.target)){
      policyPanel.hidden=false;panelToggleState(customize,true,"Customize connector policy","Hide connector policy");
    }
  },true);
  const settings=append(form,"fieldset","");settings.className="provider-fields";
  let readSettings;
  function updateMode(){
    const backfill=mode.value==="backfill";
    days.parentElement.hidden=!backfill;
    days.disabled=!!item||!backfill;
    days.required=backfill;
  }
  function updateKind(){
    const model=connectorKinds.find(x=>x.kind===kind.value);
    if(!model)throw Error("Connector provider unavailable.");
    mode.replaceChildren(...model.start_modes.map(v=>new Option(humanLabel(v),v)));
    mode.value=definition.initial_mode||"from_now";mode.disabled=!!item;
    updateMode();
    const rss=isFeedKind(kind.value),watchList=isWatchKind(kind.value);
    archiveRules.hidden=!watchList;
    for(const slider of [redditInterval,redditItems,redditRequests]){
      slider.input.parentElement.hidden=kind.value!=="reddit";slider.input.disabled=kind.value!=="reddit";
    }
    for(const input of [interval,mode,days]){
      if(watchList&&!(rss&&input===interval)){input.parentElement.hidden=true;input.disabled=true;input.required=false;}
      else if(input===interval){input.parentElement.hidden=false;input.disabled=false;input.required=true;}
      else if(input===mode){input.parentElement.hidden=false;input.disabled=!!item;}
    }
    if(!watchList)updateMode();
    readSettings=providerSettings(settings,kind.value,item?definition.settings:{},
      {editing:!!item,definition,authorStates:item?.authors||[],effectivePacing:item?.provider_schedule,
       policyParent:()=>resolveSourcePolicy(collectionPolicyForEditor(),readPolicy()),priorityRules:readRules,
       inheritanceScope:key=>authorInheritance(readPolicy.operational(),key),sharedOnly:!!item&&watchList});
  }
  kind.onchange=updateKind;mode.onchange=updateMode;updateKind();
  if(item)quietText(form,definition.kind==="twitter"?
    "These defaults apply to the watch list. Edit individual authors in their cards; author checkpoints are retained.":
    definition.kind==="youtube"?"These defaults apply to the watch list. Edit individual channels in their cards; channel checkpoints are retained.":
    definition.kind==="reddit"?"Edit individual Reddit accounts in their cards. Their checkpoints are retained.":
    isFeedKind(definition.kind)?"Edit individual feeds in their cards; feed checkpoints are retained.":
    "Locked fields define this connector's discovery scope. Delete the paused connector and recreate it to change them.");
  const actions=append(form,"div","");actions.className="toolbar";
  const save=append(actions,"button","Save connector");save.type="submit";save.className="primary";
  const cancel=button(actions,"Cancel",closeConnectorEditor);
  form.onsubmit=report(async()=>{
    if(save.disabled)return;
    const watchList=isWatchKind(kind.value),reddit=kind.value==="reddit";
    const updated={...definition,collection:selectedCollection,kind:kind.value,
      interval_seconds:reddit?redditInterval.read():watchList&&!isFeedKind(kind.value)?(definition.interval_seconds||3600):Number(interval.value),
      initial_mode:watchList?(definition.initial_mode||"from_now"):mode.value,
      backfill_days:watchList?(definition.backfill_days??null):mode.value==="backfill"?Number(days.value):null,
      admission_default:null,policy:readPolicy(),budget:{...definition.budget,bytes:pollBytes.read(),
        ...(reddit?{items:redditItems.read(),requests:redditRequests.read()}:{})},settings:readSettings()};
    if(watchList&&Object.keys(readRules()).length)updated.archive_by_priority=readRules();
    else delete updated.archive_by_priority;
    // Cancelling unsaved edits must never submit the form. Once a save
    // has begun, neither button may initiate a competing action.
    save.disabled=cancel.disabled=launch.disabled=true;form.setAttribute("aria-busy","true");
    try{
      const saved=await call("/api/v2/connectors/configure",{definition:updated,revision:item?editableConnectorRevision(item):null});
      ++connectorStatusLoad;
      connectorItems=[...connectorItems.filter(x=>x.id!==saved.id),saved];
      closeConnectorEditor();
      if(!item)selectConnectorTab(saved.definition.kind);
      try{await refreshConnectors();}catch{/* committed result already shown */}
      if(saved.pending_configuration)field("status").textContent="Connector configuration queued.";
      else announce("Connector configuration saved.");
    }finally{
      save.disabled=cancel.disabled=false;form.removeAttribute("aria-busy");
      if(connectorEditPanel===panel)launch.disabled=false;
    }
  });
}

function syncAuthorDraftControls(){
  // Configuration writes replace a connector definition. Keep other author
  // editors available, while unrelated mutations wait for the drafts to close.
  for(const control of document.querySelectorAll("#connector-list button")){
    if(control.classList.contains("author-edit-trigger")){
      const key=control.dataset.authorDraftKey,expanded=authorDrafts.has(key),adding=!!control.dataset.authorAdd;
      const noun=control.dataset.memberNoun||"author";
      panelToggleState(control,expanded,adding?"Add "+noun:"Edit",adding?"Close add "+noun:"Close editor");
      control.disabled=expanded?authorSaveBusy===key:control.dataset.unavailable==="true";
    }else if(authorDrafts.size&&!control.closest(".connector-inline-editor,.provider-tabs,.source-open,.dialog-close,.table-sort,.run-history,.connector-live-polls"))control.disabled=true;
  }
  syncPollingTierControls(field("connector-list"),connectorItems);
  updateConnectorCreate();
  renderConnectorClassifier(connectorClassifier);
}
function authorEditor(item,author,host,before=null,position="top"){
  if(connectorEditPanel)throw Error("Save or cancel the connector editor first.");
  const kind=item.definition.kind,memberField=watchMemberField(kind),noun=watchMemberNoun(kind);
  const subject=noun[0].toUpperCase()+noun.slice(1);
  const key=authorDraftKey(item,author?.author_url);
  const draft=authorDrafts.get(key);
  if(draft){if(authorSaveBusy!==key)return draft.close(position);return;}
  const definition=editableConnectorDefinition(item);
  const member=author?definition.settings[memberField].find(a=>sameWatchMember(kind,a,author)):null;
  if(author&&!member)throw Error("Watched "+noun+" changed. Refresh before editing.");
  const panel=append(host,"div","");panel.className="connector-inline-editor";
  if(before)host.insertBefore(panel,before);
  const inspector=host.closest("dialog.inspection-sheet");
  if(inspector)inspector.scrollTop=0;
  authorDrafts.set(key,{panel,position,close});
  syncAuthorDraftControls();
  append(panel,"h4",author?"Edit "+connectorHandle(author):"Add watched "+noun);
  const form=append(panel,"form","");form.className="form-grid";
  const settings=append(form,"div","");settings.className="provider-fields author-provider-fields";
  const currentDefinition=()=>{const current=connectorItems.find(x=>x.generation===item.generation);return current?editableConnectorDefinition(current):definition;};
  const read=providerSettings(settings,kind,definition.settings,{editing:true,definition,authorStates:item.authors,
    policyParent:()=>connectorPolicy(currentDefinition(),collectionPolicyForEditor()),
    priorityRules:()=>currentDefinition().archive_by_priority,
    inheritanceScope:key=>authorInheritance(connectorOverrides(currentDefinition()),key),settingsParent:()=>currentDefinition().settings,
    authorMode:author?(kind==="youtube"?member?.channel_id:isFeedKind(kind)?member?.endpoint:member?.author_url):null});
  const actions=append(form,"div","");actions.className="toolbar";
  const save=append(actions,"button",author?"Save changes":"Add "+noun);save.type="submit";save.className="primary";
  function close(triggerPosition=position){
    const returnTo='[data-scroll-key='+JSON.stringify(author?"author-edit:"+key:"author-add:"+item.generation+":"+triggerPosition)+']';
    return preserveViewport(()=>{
      authorDrafts.delete(key);panel.remove();connectorSignature="";renderConnectors(connectorItems,true);
    },{closing:panel,returnTo});
  }
  const cancel=button(actions,"Cancel",close);
  form.onsubmit=report(async()=>{
    if(save.disabled)return;
    if(authorSaveBusy)throw Error("Another watched source is being saved. Try again in a moment.");
    const edited=read(),original=definition.settings[memberField];
    const replacement=author?edited[memberField].find(a=>sameWatchMember(kind,a,author)):edited[memberField].at(-1);
    if(!replacement)throw Error("Could not identify edited "+noun+".");
    authorSaveBusy=key;save.disabled=cancel.disabled=true;form.setAttribute("aria-busy","true");syncAuthorDraftControls();
    try{
      // Rebase only this author's draft onto the latest full definition,
      // preserving other author saves and the server's revision fence.
      const status=await call("/api/v2/connectors/status");
      connectorItems=status.items;
      const current=status.items.find(x=>x.id===item.id&&x.generation===item.generation);
      if(!current)throw Error("Connector changed. Cancel and reopen the editor.");
      const desired=editableConnectorDefinition(current);
      const accounts=desired.settings[memberField];
      const sameAuthor=a=>sameWatchMember(kind,a,author);
      if(author&&JSON.stringify(accounts.find(sameAuthor))!==JSON.stringify(original.find(sameAuthor)))
        throw Error("This "+noun+" was changed elsewhere. Cancel and reopen the editor.");
      if(!author&&accounts.some(a=>sameWatchMember(kind,a,replacement)))
        throw Error("This "+noun+" is already configured.");
      const updated={...desired,settings:{...desired.settings,
        [memberField]:author?accounts.map(a=>sameAuthor(a)?replacement:a):[...accounts,replacement]}};
      const saved=await call("/api/v2/connectors/configure",{definition:updated,revision:editableConnectorRevision(current)});
      ++connectorStatusLoad;
      connectorItems=connectorItems.map(x=>x.id===saved.id?saved:x);
      authorSaveBusy=null;close();
      try{await refreshConnectors();}catch{/* committed result already shown */}
      if(saved.pending_configuration)field("status").textContent=subject+" configuration queued.";
      else announce(subject+(author?" configuration saved.":" added."));
    }finally{if(authorSaveBusy===key)authorSaveBusy=null;save.disabled=cancel.disabled=false;form.removeAttribute("aria-busy");syncAuthorDraftControls();}
  });
}

const openAuthorOrigins=new Set();
function renderAuthorOrigin(parent,value,key){
  if(!value||!(value.note||value.url||value.excerpt||value.post))return;
  const details=append(parent,"details","");details.className="author-origin";
  append(details,"summary","Followed because"+(value.post?.handle?" · @"+value.post.handle:""));
  details.open=openAuthorOrigins.has(key);
  details.ontoggle=()=>{if(details.isConnected){if(details.open)openAuthorOrigins.add(key);else openAuthorOrigins.delete(key);}};
  if(value.note)append(details,"p",value.note).className="staged-tweet-text reading-text";
  if(value.post)showTweetPost(details,value.post,{detail:true,author:true});
  else{
    if(value.excerpt)append(details,"p",value.excerpt).className="staged-tweet-text reading-text";
    if(value.url){
      try{const url=new URL(value.url);if(["http:","https:"].includes(url.protocol)&&!url.username&&!url.password)link(details,"Origin reference",url.href);}catch{}
    }
  }
}
function originEditor(parent,value,control){
  value=value||{};
  const details=append(parent,"details","");details.className="provider-wide author-origin-editor";
  append(details,"summary","Followed because");
  details.open=!!(value.note||value.url||value.post||value.excerpt);
  const note=control(details,"Discovery note",value.note,{area:true,maxLength:800});
  note.placeholder="What made you start following this author?";
  const url=control(details,"Origin link",value.url,{type:"url",maxLength:2048});
  url.placeholder="Optional post, endorsement or reference";
  const tools=panelActions(details);
  const preview=append(details,"div","");preview.className="author-origin-preview";
  const message=quietText(details,"");
  const excerpt=control(details,"Pasted excerpt",value.excerpt,{area:true,maxLength:1200});
  excerpt.placeholder="Paste the relevant text if a reference cannot be retrieved";
  const include=control(details,"Include excerpt in classifier context",value.include_excerpt??true,{type:"checkbox"});
  let post=value.post||null,busy=false,epoch=0;
  function isPost(){
    try{const u=new URL(url.value.trim());return ["http:","https:"].includes(u.protocol)&&
      ["x.com","twitter.com","www.x.com","www.twitter.com","mobile.twitter.com"].includes(u.host.toLowerCase())&&
      /^\/(?:[A-Za-z0-9_]{1,15}|i\/web)\/status\/\d{1,25}(?:\/[^?#]*)?$/.test(u.pathname);}catch{return false;}
  }
  function refresh(){
    fetch.disabled=busy||!isPost()||!!post;
    fetch.hidden=!isPost()&&!busy;
    fetch.textContent=busy?"Retrieving…":"Fetch post";
    preview.replaceChildren();preview.hidden=!post;
    if(post)showTweetPost(preview,post,{detail:true,author:true});
    excerpt.parentElement.hidden=!!post;excerpt.disabled=!!post;
    include.parentElement.hidden=!post&&!excerpt.value.trim();
  }
  async function retrieve(){
    if(busy||post||!isPost())return;
    const ticket=++epoch,locator=url.value.trim();
    busy=true;message.textContent="";refresh();
    try{
      const result=await call("/api/v2/connectors/author-origin-preview",{locator});
      if(ticket!==epoch||!details.isConnected)return;
      post=result;url.value=post.url;excerpt.value="";
    }catch{
      if(ticket===epoch&&details.isConnected)message.textContent="Post unavailable. Paste an excerpt instead.";
    }finally{if(ticket===epoch){busy=false;refresh();}}
  }
  const fetch=button(tools,"Fetch post",retrieve,"quiet");
  url.addEventListener("input",()=>{epoch++;busy=false;post=null;message.textContent="";refresh();});
  url.addEventListener("paste",()=>setTimeout(()=>{if(details.isConnected)void retrieve();},0));
  excerpt.addEventListener("input",refresh);
  refresh();
  return ()=>{
    if(busy)throw Error("Wait for the origin post retrieval to finish.");
    const result={url:url.value.trim(),note:note.value.trim(),excerpt:post?"":excerpt.value.trim(),
      post,include_excerpt:include.checked};
    return result.url||result.note||result.excerpt||result.post?result:null;
  };
}

let connectorSourceChoices=[];
function connectorSourceControl(parent,value,reason,existing,locator,platform,control){
  // Existing endpoint mappings are explicit; changing them requires a merge.
  const binding=value.source_identity||null;
  help(reason,"Shared by every platform connected to this source. Changes apply to future classification.");
  const priority=control(parent,"Research priority",value.research_priority||"standard",{choices:Object.entries(sourcePriorities)});
  help(priority,"Shared across this source’s connectors and included in new delivery events.");
  parent.insertBefore(priority.parentElement,reason.parentElement);
  let selection=binding;
  const read=()=>({monitoring_reason:reason.value,source_identity:selection,research_priority:priority.value});
  if(existing)return read;
  const choices=connectorSourceChoices;
  const choice=control(parent,"Source identity",binding?.id||"",{choices:[["","New source"],...choices.map(s=>{
    const endpoints=s.endpoints.map(locator=>({locator,platform:locator.startsWith("https://www.youtube.com/channel/")?"youtube":null}));
    return [s.id,sourceDisplayName({...s,endpoints})+(endpoints.length?" — "+sourceEndpointUrl(endpoints[0]):"")];
  })]});
  if(binding&&!choices.some(s=>s.id===binding.id))choice.append(new Option("Existing source",binding.id));
  choice.value=binding?.id||"";
  parent.insertBefore(choice.parentElement,priority.parentElement);
  choice.onchange=()=>{
    const source=choices.find(s=>s.id===choice.value);
    selection=source?{id:source.id,revision:source.revision}:null;
    reason.value=source?source.monitoring_reason:"";
    priority.value=source?.research_priority||"standard";
    reason.dispatchEvent(new Event("input",{bubbles:true}));
  };
  // A previously removed endpoint is still assigned to its source.
  locator.addEventListener("change",()=>{
    const entered=locator.value.trim();
    const key=value=>{
      if(platform==="twitter")return value.toLowerCase().replace(/^https?:\/\/(?:www\.)?twitter\.com\//,"https://x.com/").replace(/\/$/,"");
      if(platform==="reddit"){
        const input=value.trim(),username=input.replace(/^u\//i,"");
        if(/^[a-z0-9_-]{3,20}$/i.test(username))return username.toLowerCase();
        const profile=/^(?:(https?):\/\/)?(?:www\.|old\.|m\.)?reddit\.com\.?(?::(80|443))?(\/[^?#]*)(?:[?#]|$)/i.exec(input);
        if(profile&&(!profile[2]||profile[2]===(profile[1]?.toLowerCase()==="http"?"80":"443")))try{
          const [prefix,handle,tab,...extra]=profile[3].slice(1).replace(/\/$/,"").split("/").map(decodeURIComponent);
          if(/^u(?:ser)?$/i.test(prefix)&&/^[a-z0-9_-]{3,20}$/i.test(handle||"")&&!extra.length&&
            (tab===undefined||/^(overview|submitted|posts|comments|about)$/i.test(tab)))return handle.toLowerCase();
        }catch{}
        return value;
      }
      if(platform==="substack"){
        try{const url=new URL(value);if(url.protocol==="https:"&&!url.search&&!url.hash&&
          (["/","/feed","/feed/"].includes(url.pathname)))return url.origin+"/feed";}
        catch{}
      }
      return value;
    };
    const known=choices.find(s=>s.endpoints?.some(ep=>key(ep)===key(entered)
      ||platform==="youtube"&&ep.endsWith("/channel/"+entered)));
    if(known&&choice.value!==known.id){choice.value=known.id;choice.onchange();}
  });
  return read;
}
function addMemberDraftControls(panel,entries,noun,addSource){
  const add=button(panel,"Add "+noun,()=>{
    addSource();
    const entry=entries.at(-1);
    setup(entry);
    refresh();
    entry.address.focus();
  });
  const hasDraft=entry=>entry.address.value.trim()||entry.edited;
  function refresh(){
    const anyDraft=entries.some(hasDraft);
    entries.forEach((entry,index)=>{
      entry.cancel.hidden=entries.length===1;
      // Keep either a source address or an explicit cancellation required
      // for a row whose settings the operator has changed.
      entry.address.required=!!entry.edited||(!anyDraft&&index===0);
    });
  }
  function setup(entry){
    const legend=entry.row.firstElementChild;
    legend.classList.add("member-draft-heading");
    entry.cancel=button(legend,"Cancel adding "+noun,()=>{
      const index=entries.indexOf(entry);
      entries.splice(index,1);entry.row.remove();
      refresh();
      (entries[index]?.address||add).focus();
    },"quiet");
    function onEdit(event){
      if(event.target!==entry.address)entry.edited=true;
      refresh();
    }
    entry.row.addEventListener("input",onEdit);
    entry.row.addEventListener("change",onEdit);
  }
  entries.forEach(setup);
  refresh();
  return ()=>{
    const drafts=entries.filter(hasDraft);
    if(!drafts.length)throw Error("Add at least one "+noun+".");
    return drafts;
  };
}

const redditContentLabels={posts:"Posts",comments:"Comments",both:"Posts and comments"};
function pollDuration(seconds){
  if(seconds==null)return "Inherit";
  if(seconds%3600===0)return (seconds/3600)+" h";
  if(seconds%60===0)return (seconds/60)+" min";
  return seconds+" s";
}
function providerSettings(panel,kind,values,{editing=false,definition={},authorStates=[],authorMode=undefined,sharedOnly=false,effectivePacing=null,
  policyParent:defaultParent=()=>connectorPolicy(definition,collectionPolicyForEditor()),
  priorityRules=()=>definition.archive_by_priority,
  inheritanceScope:defaultScope=key=>authorInheritance(connectorOverrides(definition),key),settingsParent=()=>values}={}) {
  function sourceDefaults(source){
    const priority=()=>source().research_priority;
    return {policyParent:()=>priorityPolicy(defaultParent(),priorityRules(),priority()),
      inheritanceScope:key=>key==="archive"&&priorityRules()?.[priority()]?sourcePriorities[priority()]+" research priority":defaultScope(key)};
  }
  panel.replaceChildren();
  if(authorMode===undefined)append(panel,"legend","Provider settings");
  const control=connectorControl;
  if(kind==="pubmed"){
    const query=control(panel,"PubMed query",values.query,{area:true,required:true,maxLength:1024});
    query.disabled=editing;
    const reason=control(panel,"Monitoring reason",values.monitoring_reason??"",{area:true,maxLength:2048});
    const source=connectorSourceControl(panel,values,reason,editing,query,"pubmed",control);
    return ()=>({query:query.value,...source()});
  }
  if(isFeedKind(kind)){
    if(sharedOnly)return ()=>values;
    const focused=authorMode!==undefined;
    const substack=kind==="substack",noun=substack?"publication":"feed";
    if(!focused)quietText(panel,substack?"Monitor public Substack publication feeds. From now skips posts visible at the first successful poll. Subscriber retrieval is optional.":"Monitor public RSS or Atom feeds. From now skips the items visible at the first successful poll.");
    const entries=[],rows=append(panel,"div","");rows.className="provider-rows";
    function addFeed(value={},existing=false){
      if(entries.length>=100)throw Error("Maximum 100 feeds.");
      const row=append(rows,"fieldset","");if(focused)row.className="focused-author-fields";else append(row,"legend","Watched "+noun);
      const endpoint=control(row,substack?"Publication URL":"Feed URL",value.endpoint,{type:"url",required:true,maxLength:2048});
      endpoint.disabled=existing;endpoint.placeholder=substack?"https://publication.substack.com":"https://example.org/feed";endpoint.parentElement.classList.add("provider-wide");
      const history=substack&&!existing?historyFields(row,{optional:true}):null;
      const initial=substack?null:control(row,"Initial collection",value.initial_mode??definition.initial_mode??"from_now",
        {choices:[["from_now","From now"],["available","All available feed items"]]});if(initial)initial.disabled=existing;
      const interval=control(row,"Poll override (minutes)",value.poll_interval_seconds==null?"":value.poll_interval_seconds/60,
        {type:"number",min:5,max:10080});interval.step="any";interval.placeholder="Inherit default";
      const reason=control(row,"Monitoring reason",value.monitoring_reason??"",{area:true,maxLength:2048});
      const source=connectorSourceControl(row,value,reason,existing,endpoint,kind,control);
      const {policyParent,inheritanceScope}=sourceDefaults(source);
      const policy=classifierPolicyEditor(row,value.policy??legacySourcePolicy(value.admission),policyParent,{prefix:"Feed",inheritanceScope});
      const acquisition=control(row,"Acquisition",value.acquisition||"provider_record",{choices:[
        ["provider_record","Keep feed record"],["fetch_link","Retrieve linked source"],["bookmark_link","Save link only"],
        ...(substack?[["subscriber","Retrieve subscriber articles (experimental)"]]:[])]});
      const maxFeed=byteSlider(row,"Max feed size",value.max_feed_bytes,{optional:true,
        description:"Maximum XML feed response bytes, also constrained by the connector's total poll size. Default 8M unless configured on the server."});
      const maxItem=byteSlider(row,"Max feed item size",value.max_item_bytes,{optional:true,
        description:"Maximum serialized XML item size. Default 2M unless configured on the server."});
      let skipPreviews,maxArticle;
      if(substack){
        maxArticle=byteSlider(row,"Max article size",value.max_article_bytes,{optional:true,
          description:"Maximum article response bytes for subscriber retrieval and historical archival. Default 1M unless configured on the server."});
        skipPreviews=control(row,"Skip likely paid previews",value.skip_paid_previews??false,{type:"checkbox"});
        help(skipPreviews,"Exclude detected public paid previews. Missing preview markers do not establish full text.");
        const credentialHelp=collapsible(row,"Subscriber cookie setup");
        credentialHelp.classList.add("provider-wide");
        const steps=append(credentialHelp,"ol","");
        append(steps,"li","Open a subscriber-only article while signed in. In browser developer tools (Storage/Application → Cookies), find substack.sid or connect.sid. Copy the actual name and value; do not share them.");
        append(steps,"li","Open Settings → Credentials → Site cookies. Choose the shared Substack session only for a .substack.com cookie. For a publication or custom domain, choose Add publication cookie and enter its exact hostname.");
        append(steps,"li","Paste substack.sid=VALUE or connect.sid=VALUE. Separate both with a semicolon if needed. Existing substack.com.cookie and publication-specific files remain in cookies/substack.com/.");
        append(steps,"li","Save and poll again. No restart is needed.");
        quietText(credentialHelp,"Optional: DOCSRC_SUBSTACK_COOKIES_DIR overrides the directory with an absolute path. Restart Docsrc only when changing that environment variable. An empty override disables cookie lookup.");
        const updateHelp=()=>{
          const authenticated=acquisition.value==="subscriber";
          credentialHelp.hidden=!authenticated;
          skipPreviews.parentElement.hidden=authenticated;
          skipPreviews.disabled=authenticated;
        };
        acquisition.addEventListener("change",updateHelp);updateHelp();
      }
      const authorRows=append(row,"details","");append(authorRows,"summary","Author policies");
      quietText(authorRows,"Unmatched authors inherit this feed’s policy. Feed author examples are collection-wide by byline, including Substack.");
      const authors=[];
      function addPolicy(name="",override={}){
        const line=append(authorRows,"div","");line.className="provider-row";
        const author=control(line,"Author",name,{required:true,maxLength:256});
        const read=classifierPolicyEditor(line,override,()=>resolveSourcePolicy(policyParent(),policy()),
          {prefix:"Author",inheritanceScope:key=>policy.operational()?.[key]!=null?"feed default":inheritanceScope(key),exampleSource:()=>({kind:"rss",author:author.value})});
        const entry={line,author,read};authors.push(entry);
        button(line,"Remove author policy",()=>{authors.splice(authors.indexOf(entry),1);line.remove();},"quiet danger");
      }
      const overrides={...Object.fromEntries(Object.entries(value.author_policies||{}).map(([k,v])=>[k,legacySourcePolicy(v)])),...value.author_overrides};
      for(const [name,override] of Object.entries(overrides))addPolicy(name,override);
      button(authorRows,"Add author policy",()=>{if(authors.length>=100)throw Error("Maximum 100 author policies.");addPolicy();});
      const entry={row,address:endpoint,read:()=>{
        const names=new Set(),pairs=[];
        for(const a of authors){
          const name=a.author.value.trim(),key=name.toLowerCase();
          if(!name||names.has(key))throw Error("Enter unique author names for each policy.");
          names.add(key);pairs.push([name,a.read()]);
        }
        return {...value,endpoint:existing?value.endpoint:endpoint.value,
          enabled:value.enabled??true,initial_mode:existing?(value.initial_mode??null):initial?.value??"from_now",...history?.initial(),
          poll_interval_seconds:interval.value?Math.round(Number(interval.value)*60):null,
          acquisition:acquisition.value,max_feed_bytes:maxFeed.read()??undefined,
          max_item_bytes:maxItem.read()??undefined,
          ...(substack?{skip_paid_previews:skipPreviews.checked,max_article_bytes:maxArticle.input.disabled?value.max_article_bytes:maxArticle.read()??undefined}:{}),
          ...source(),
          admission:null,policy:policy(),author_policies:{},author_overrides:Object.fromEntries(pairs)};
      }};
      entries.push(entry);
    }
    if(focused){
      const value=authorMode===null?{}:values.feeds.find(f=>f.endpoint===authorMode);
      if(!value)throw Error("Watched feed changed. Refresh before editing.");
      addFeed(value,authorMode!==null);
    }else if(values.feeds?.length)for(const value of values.feeds)addFeed(value,editing);
    else addFeed();
    const readDrafts=focused?()=>entries:addMemberDraftControls(panel,entries,noun,addFeed);
    return ()=>{
      const feeds=readDrafts().map(e=>e.read());
      return {feeds:focused?(authorMode===null?[...values.feeds,...feeds]:
        values.feeds.map(f=>f.endpoint===authorMode?feeds[0]:f)):feeds};
    };
  }
  if(kind==="reddit"){
    const focused=authorMode!==undefined,entries=[];
    if(!focused)quietText(panel,"Experimental Arctic Shift archive. Public records can arrive late or be missing. Enable only for accounts you are authorized to monitor.");
    const overlap=choiceSlider(panel,"Discovery overlap",powersOfTwo(1,168),values.overlap_hours??48,v=>v+" h");
    const page=choiceSlider(panel,"Reddit page size",powersOfTwo(2,100),values.page_size??20,formatNumber);
    help(overlap.input,"Recheck this much recent activity each poll for delayed records and edits.");
    help(page.input,"Maximum records requested from one search page. Raise this and the poll item limit if a single timestamp fills a page.");
    if(focused)for(const slider of [overlap,page]){slider.input.parentElement.hidden=true;slider.input.disabled=true;}
    const rows=append(panel,"div","");rows.className="provider-rows";
    function addAccount(value={},existing=false){
      if(entries.length>=100)throw Error("Maximum 100 Reddit accounts.");
      const row=append(rows,"fieldset","");
      if(focused)row.className="focused-author-fields";else append(row,"legend","Watched account");
      const url=control(row,"Reddit username or profile URL",value.author_url,{required:true,maxLength:2048});
      url.disabled=existing;url.placeholder="u/username";
      const content=control(row,"Discover",value.content??"posts",{choices:Object.entries(redditContentLabels)});
      const mode=value.initial_mode||(existing?definition.initial_mode:"from_now")||"from_now";
      const initial=control(row,"Initial collection",mode,{choices:[["from_now","From now"],["backfill","Backfill"]]});
      initial.disabled=existing;
      const days=choiceSlider(row,"Backfill days",powersOfTwo(1,90),value.backfill_days??definition.backfill_days??7,formatNumber);
      function updateInitial(){
        days.input.parentElement.hidden=initial.value!=="backfill";
        days.input.disabled=existing||initial.value!=="backfill";
      }
      initial.onchange=updateInitial;updateInitial();
      const interval=choiceSlider(row,"Poll interval override",[null,...powersOfTwo(300,604800)],value.poll_interval_seconds??null,pollDuration);
      const reason=control(row,"Monitoring reason",value.monitoring_reason??"",{area:true,maxLength:2048});
      reason.parentElement.classList.add("monitoring-reason-field");
      const source=connectorSourceControl(row,value,reason,existing,url,"reddit",control);
      const {policyParent,inheritanceScope}=sourceDefaults(source);
      const policy=classifierPolicyEditor(row,value.policy??legacySourcePolicy(value.admission),policyParent,{prefix:"Account",inheritanceScope});
      entries.push({row,address:url,read:()=>({...value,author_url:url.value,content:content.value,
        initial_mode:existing?(value.initial_mode??null):initial.value,
        backfill_days:existing?(value.backfill_days??null):initial.value==="backfill"?days.read():null,
        poll_interval_seconds:interval.read(),...source(),
        admission:null,policy:policy()})});
    }
    if(sharedOnly)rows.hidden=true;
    else if(focused){
      const account=authorMode===null?{}:values.accounts.find(a=>a.author_url===authorMode);
      if(!account)throw Error("Watched Reddit account changed. Refresh before editing.");
      addAccount(account,authorMode!==null);
    }else if(values.accounts?.length)for(const account of values.accounts)addAccount(account,editing);
    else addAccount();
    const readDrafts=focused||sharedOnly?()=>entries:addMemberDraftControls(panel,entries,"account",addAccount);
    return ()=>{
      const accounts=sharedOnly?values.accounts:readDrafts().map(entry=>entry.read());
      if(focused)return {...values,accounts:authorMode===null?[...values.accounts,...accounts]:
        values.accounts.map(a=>a.author_url===authorMode?accounts[0]:a)};
      return {accounts,overlap_hours:overlap.read(),page_size:page.read()};
    };
  }
  if(kind==="youtube"){
    const focused=authorMode!==undefined;
    if(!focused)quietText(panel,"Monitor public uploads and finished livestreams. Only the recent provider window is available; no audio transcription.");
    const language=control(panel,"Default caption language",values.language||"en",{required:true,maxLength:32});
    const adaptive=control(panel,"Adaptive polling",values.adaptive_polling??true,{type:"checkbox"});
    function timing(label,value,required=true){
      const input=control(panel,label,value==null?"":value/3600,{type:"number",min:1/12,max:168,required});input.step="any";return input;
    }
    const delay=control(panel,"Caption delay (hours)",(values.caption_delay_seconds??108000)/3600,{type:"number",min:0,max:168,required:true});delay.step="any";
    help(delay,"Time after upload publication before the first retrieval. Later attempts use independent retry backoff.");
    const min=timing("Minimum poll interval (hours)",values.min_interval_seconds??3600);
    const max=timing("Maximum poll interval (hours)",values.max_interval_seconds??86400);
    const priorityInterval=timing("Priority poll interval (hours)",values.priority_interval_seconds??3600);
    if(focused)for(const input of [language,adaptive,delay,min,max,priorityInterval]){
      input.parentElement.hidden=true;input.disabled=true;
    }
    const rows=append(panel,"div","");rows.className="provider-rows";
    const entries=[];
    function addChannel(value={},existing=false){
      if(entries.length>=100)throw Error("Maximum 100 channels.");
      const row=append(rows,"fieldset","");
      if(focused)row.className="focused-author-fields";else append(row,"legend","Watched channel");
      const id=control(row,"Channel URL or ID",existing?sourceEndpointUrl(youtubeEndpoint(value)):value.channel_id,{required:true,maxLength:2048});
      id.disabled=existing;id.placeholder="https://www.youtube.com/@channel";id.parentElement.classList.add("provider-wide");
      const mode=value.initial_mode||(existing?definition.initial_mode:"from_now")||"from_now";
      // Keep prior day-based memberships readable and locked. New
      // memberships use an explicit upload count, never a calendar cap.
      const choices=[["from_now","From now"],["available","Backfill"]];
      if(existing&&mode==="backfill")choices.push(["backfill","Legacy backfill by days"]);
      const initial=control(row,"Initial collection",mode,{choices});initial.disabled=existing;
      const days=existing&&mode==="backfill"?control(row,"Legacy backfill days",value.backfill_days??definition.backfill_days,
        {type:"number",min:1,max:90}):null;
      const uploads=control(row,"Backfill uploads",value.backfill_uploads??15,{type:"number",min:1,max:15,required:true});
      uploads.step="1";
      if(existing&&mode==="available"&&value.backfill_uploads==null){uploads.value="";uploads.placeholder="All available";}
      help(uploads,"Collect up to this many of the latest uploads in YouTube’s feed (maximum 15), regardless of age.");
      function updateInitial(){
        if(days){days.parentElement.hidden=initial.value!=="backfill";days.disabled=true;}
        uploads.parentElement.hidden=initial.value!=="available";uploads.disabled=existing||initial.value!=="available";
        uploads.required=initial.value==="available";
      }
      initial.onchange=updateInitial;updateInitial();
      const interval=control(row,"Poll override (hours)",value.poll_interval_seconds==null?"":value.poll_interval_seconds/3600,{type:"number",min:1/12,max:168});interval.step="any";interval.placeholder="Automatic";
      const lang=control(row,"Caption language override",value.language??"",{maxLength:32});lang.placeholder="Inherit default";
      const priority=control(row,"Priority monitoring",value.priority??false,{type:"checkbox"});
      const reason=control(row,"Monitoring reason",value.monitoring_reason??"",{area:true,maxLength:2048});
      reason.parentElement.classList.add("monitoring-reason-field");
      const source=connectorSourceControl(row,value,reason,existing,id,"youtube",control);
      const {policyParent,inheritanceScope}=sourceDefaults(source);
      const policy=classifierPolicyEditor(row,value.policy??legacySourcePolicy(value.admission),policyParent,{prefix:"Channel",inheritanceScope});
      const entry={row,address:id,initial,uploads,interval,lang,existing,value,priority,source,policy};entries.push(entry);
    }
    if(sharedOnly)rows.hidden=true;
    else if(focused){
      const channel=authorMode===null?{}:values.channels.find(a=>a.channel_id===authorMode);
      if(!channel)throw Error("Watched channel changed. Refresh before editing.");
      addChannel(channel,authorMode!==null);
    }else if(values.channels?.length)for(const channel of values.channels)addChannel(channel,editing);
    else addChannel();
    const readDrafts=focused||sharedOnly?()=>entries:addMemberDraftControls(panel,entries,"channel",addChannel);
    const seconds=input=>Math.round(Number(input.value)*3600);
    return ()=>{
      const channels=sharedOnly?values.channels:readDrafts().map(e=>({
        channel_id:e.existing?e.value.channel_id:e.address.value,
        initial_mode:e.existing?(e.value.initial_mode??null):e.initial.value,
        backfill_days:e.existing?(e.value.backfill_days??null):null,
        backfill_uploads:e.existing?(e.value.backfill_uploads??null):e.initial.value==="available"?Number(e.uploads.value):null,
        poll_interval_seconds:e.interval.value?seconds(e.interval):null,
        language:e.lang.value.trim()||null,enabled:e.existing?(e.value.enabled??true):true,priority:e.priority.checked,
        ...e.source(),policy:e.policy()
      }));
      if(focused)return {...values,channels:authorMode===null?[...values.channels,...channels]:
        values.channels.map(a=>a.channel_id===authorMode?channels[0]:a)};
      if(seconds(min)>seconds(max))throw Error("Minimum interval must not exceed maximum.");
      return {language:language.value,adaptive_polling:adaptive.checked,min_interval_seconds:seconds(min),max_interval_seconds:seconds(max),
        priority_interval_seconds:seconds(priorityInterval),caption_delay_seconds:seconds(delay),page_gap_seconds:values.page_gap_seconds??15,channels};
    };
  }
  if(kind==="twitter"){
    const focused=authorMode!==undefined;
    const defaults=append(panel,"div","");defaults.className="x-defaults";defaults.hidden=focused;
    function section(title){
      const group=append(defaults,"section","");
      group.setAttribute("aria-label",title);
      append(group,"h4",title);
      return group;
    }
    function fields(group,columns=2){
      const row=append(group,"div","");row.className="x-fields";
      row.style.setProperty("--columns",columns);
      return row;
    }
    const numericFields=[];
    const routing=section("Backend and polling");
    const route=fields(routing);
    const mediaOptions=[["none","None"],["images","Images"],["videos","Videos"],["all","All"]];
    const backends=timelineChoices;
    const backendHelp="The first provider handles routine timeline polls. The fallback provider can retry failed requests. TwexAPI charges credits. Freshness checks and historical archives have separate settings.";
    const backend=control(route,"Timeline backend",values.backend||"fxtwitter",{choices:backends});
    for(const option of backend.querySelectorAll("option[value=twexapi],option[value=adaptive]"))option.disabled=!twexReady;
    const hybrid=control(route,"Post/thread lookup backend",String(values.hybrid_threads??false),{choices:lookupChoices});
    const wait=twitterSetting(values,"verification_hours");
    const delays=hours=>[...new Set([1,2,3,4,6,8,12,24,48,72,168,hours||24])].sort((a,b)=>a-b).map(h=>[h,"After "+h+" h"]);
    const maximumLabel="Maximum verification interval";
    const verificationLimits=hours=>delays(hours).map(([h])=>[h,h+" h"]);
    const limitHelp="Quiet checks double the wait up to this limit. Set both delays to 1 h for hourly checks while a gap persists. Each check costs credits. The first check sets the minimum.";
    function updateLimit(input,first){
      input.disabled=!first;
      for(const option of input.options)option.disabled=!!option.value&&Number(option.value)<first;
      if(input.value&&Number(input.value)<first){
        if(![...input.options].some(o=>o.value===String(first)))input.add(new Option(first+" h",String(first)));
        input.value=String(first);
      }
    }
    const paidChecks=fields(routing,3);
    const scope=control(paidChecks,"Automatic TwexAPI verification",wait?values.verification_scope||"adaptive":"off",
      {choices:[["off","Off"],["adaptive","Only FxTwitter with TwexAPI fallback"],["all","FxTwitter with or without fallback"]]});
    const delay=control(paidChecks,"First check",wait||24,{choices:delays(wait)});
    const maxWait=twitterSetting(values,"verification_max_hours");
    const maximum=control(paidChecks,maximumLabel,maxWait,{choices:verificationLimits(maxWait)});
    help(maximum,limitHelp);
    delay.disabled=scope.value==="off";
    updateLimit(maximum,wait);
    const verificationHelp="FxTwitter can retry for free while TwexAPI checks persistent gaps after this delay. TwexAPI fallback can also pay on the first failure. Requires a TwexAPI key and credits.";
    help(scope,verificationHelp);help(delay,verificationHelp);
    const catchupLabel="TwexAPI catch-up pages";
    const catchupHelp="Extra paid pages after a check finds missed posts. Entire gap (0) has no page limit and may use substantial credits. Off keeps checks to one page. At a limit, the cursor is saved for the next batch. Live polling continues independently.";
    const catchupText=v=>v===Infinity?"Custom…":v<0?"Off":v===0?"Entire gap (0)":plural(v,"extra page");
    function catchupControl(parent,value,inherit){
      const choices=[-1,0,1,2,3,4,5,6,7,8,9,10,...powersOfTwo(16,512),Infinity];
      const slider=choiceSlider(parent,catchupLabel,inherit?[null,...choices]:choices,value,
        v=>v==null?"Inherit · "+catchupText(inherit()):catchupText(v));
      help(slider.input,catchupHelp);
      const custom=control(parent,"Custom catch-up pages",value>0?value:"");
      custom.inputMode="numeric";
      custom.placeholder="Positive whole number";
      const field=custom.parentElement;
      const update=()=>{
        custom.disabled=slider.read()!==Infinity;
        if(custom.disabled)field.remove();
        else slider.input.parentElement.after(field);
      };
      slider.input.addEventListener("input",update);
      update();
      return {input:slider.input,current:()=>custom.disabled?slider.read():Number(custom.value)||Infinity,
        read:()=>{
          if(custom.disabled)return slider.read();
          const pages=Number(custom.value);
          if(!Number.isSafeInteger(pages)||pages<1)throw Error("Enter a positive whole number of catch-up pages or select Entire gap.");
          return pages;
        }};
    }
    const catchup=catchupControl(fields(routing,1),twitterSetting(values,"catchup_pages"));
    quietText(routing,catchupHelp);
    quietText(routing,"Author overrides take precedence. FxTwitter with TwexAPI fallback can spend credits on the first failure. Choose FxTwitter to reserve paid timeline checks for persistent gaps.");
    help(backend,backendHelp);
    const toggles=fields(routing,1);toggles.classList.add("x-toggles");
    const adaptive=control(toggles,"Adaptive polling",values.adaptive_polling??true,{type:"checkbox"});
    help(hybrid,"Applies to polling and historical archival. Try FxTwitter first for threads and individual posts, then TwexAPI on failure. Archival can buffer pages ahead.");
    append(adaptive.parentElement,"small","Adjust poll intervals to each author’s activity. The backend choice stays the same.");
    quietText(routing,"FxTwitter first tries free post and thread lookups, even on TwexAPI pages. Failed lookups can use TwexAPI credits.");
    const intervals=section("Polling intervals");
    quietText(intervals,"Standard and Low tiers batch new posts up to their page target. High priority and fixed intervals skip batching.");
    function timing(parent,key,label,scale,description){
      const spec=twitterSettingSpec(key);
      const input=control(parent,label,twitterSetting(values,key)/scale,
        {type:"number",min:spec.minimum/scale,max:spec.maximum/scale,required:true});
      input.step=scale===1?"1":"any";
      if(description)help(input,description);
      const read=()=>Math.round(Number(input.value)*scale);
      numericFields.push({key,input,read});
      return read;
    }
    function target(parent,key,label){
      const slider=choiceSlider(parent,label,[1,5,...Array.from({length:10},(_,i)=>(i+1)*10)],
        twitterSetting(values,key),v=>v+"%");
      help(slider.input,"Target this share of a typical usable page in new posts. Smaller batches give faster updates. The maximum interval still applies.");
      numericFields.push({key,...slider});
    }
    const standard=fields(intervals,3);
    const readMin = timing(standard,"min_interval_seconds","Minimum poll interval (minutes)",60,
      "Shortest adaptive interval for ordinary authors. Priority monitoring uses its configured interval or this minimum if shorter.");
    const readMax = timing(standard,"max_interval_seconds","Maximum poll interval (minutes)",60,
      "Longest adaptive interval for ordinary authors. Explicit author overrides still apply.");
    target(standard,"target_page_percent","Standard page target");
    const low=fields(intervals,3);
    function lowTiming(key,label){
      const spec=twitterSettingSpec(key);
      const choices=[spec.minimum,600,900,1800,3600,5400,7200,10800,14400,21600,43200,86400,172800,345600,spec.maximum];
      const slider=choiceSlider(low,label,choices,twitterSetting(values,key),v=>v%60?formatNumber(v)+" sec":overviewDuration(v),v=>formatNumber(v)+" seconds");
      numericFields.push({key,...slider});
      return slider.read;
    }
    const lowMinimum=lowTiming("low_min_interval_seconds","Low tier minimum poll interval");
    const lowMaximum=lowTiming("low_max_interval_seconds","Low tier maximum poll interval");
    target(low,"low_target_page_percent","Low page target");
    const high=fields(intervals);
    timing(high,"priority_interval_seconds","Priority poll interval (minutes)",60,
      "Target for High authors unless the ordinary minimum is shorter or an explicit author override is set.");
    const readLimit=timing(high,"priority_author_limit","Priority author limit",1,
      "Maximum High authors in this connector. Set to zero to disable the High tier.");
    const pacing=section("FxTwitter request spacing and backoff");
    const limits=fields(pacing,3);limits.classList.add("x-backoff");
    const shared="FxTwitter uses the most conservative settings across this installation. TwexAPI has separate rate limits. ";
    timing(limits,"page_gap_seconds","Minimum gap between polls (seconds)",1,shared+
      "Longer spacing reduces provider request pressure and available page slots.");
    const readInitialBackoff=timing(limits,"backoff_initial_seconds","Initial backoff (seconds)",1,shared+
      "Shared backoff starts after timeline failures on different authors. Further cross-author failures double the wait. HTTP 404 retries stay local.");
    const readMaxBackoff=timing(limits,"backoff_max_seconds","Maximum backoff (seconds)",1,shared+
      "Cap the shared exponential cooldown. A valid timeline page resets the streak. Rate-limit cooldowns may be longer.");
    if(!focused&&effectivePacing&&["page_gap_seconds","backoff_initial_seconds","backoff_max_seconds"]
      .some(key=>effectivePacing[key]>twitterSetting(values,key))){
      quietText(pacing,"Current shared limits · "+effectivePacing.page_gap_seconds+
        "s between polls, "+effectivePacing.backoff_initial_seconds+"–"+effectivePacing.backoff_max_seconds+"s backoff.");
    }
    const downloads=fields(section("Timeline and media"));
    const pageSize=choiceSlider(downloads,"Requested timeline page size",[1,5,10,20,30,40,50,75,100],
      twitterSetting(values,"page_size"),formatNumber);
    help(pageSize.input,"FxTwitter may return a different count. Until the first capacity sample, batching uses the requested size within the poll item budget. This hint also applies to archive pages.");
    numericFields.push({key:"page_size",...pageSize});
    const defaultMedia=control(downloads,"Default download media",values.default_media||"images",{choices:mediaOptions});
    const history=section("Historical archival");
    const archive=fields(history,3);
    numericFields.push({key:"archive_buffer_pages",...choiceSlider(archive,"Hybrid page buffer · including current page",
      [1,2,3,4,5,6,7,8,9,10],twitterSetting(values,"archive_buffer_pages"),v=>v===1?"1 · No lookahead":v+" pages")});
    numericFields.push({key:"recovery_history_limit",...choiceSlider(archive,"Range recoveries retained per author",
      [1,5,10,20,50,100],twitterSetting(values,"recovery_history_limit"),v=>formatNumber(v))});
    quietText(history,"With FxTwitter thread lookups enabled, archival can spend credits to fetch TwexAPI pages ahead. Choose 1 to disable lookahead. Saved changes apply after pending pages finish. No restart needed.");
    if(focused)for(const input of [adaptive,backend,hybrid,defaultMedia,...numericFields.map(x=>x.input)]){
      input.parentElement.hidden=true;input.disabled=true;
    }
    const rows=append(panel,"div","");rows.className="provider-rows";const entries=[];
    function addAccount(value={},existing=false){
      if(entries.length>=100)throw Error("Maximum 100 accounts.");
      const row=append(rows,"fieldset","");
      if(focused)row.className="focused-author-fields";else append(row,"legend","Watched account");
      const url=control(row,"Author profile URL",value.author_url,{type:"url",required:true,maxLength:2048});
      url.parentElement.classList.add("provider-wide");
      // Preserve both previously entered texts in the one editable field.
      // The operator explicitly saves the consolidated value; no background
      // rewrite, truncation or reclassification of previous decisions.
      const context=[...new Set([value.monitoring_reason,value.policy?.classifier?.research_interests]
        .map(text=>text?.trim()).filter(Boolean))].join("\n\n");
      const reason=control(row,monitoringReasonLabel,context,{area:true,maxLength:2048});
      reason.parentElement.classList.add("monitoring-reason-field");
      reason.placeholder="Why this author matters to this collection";
      help(reason,"Optional. The classifier uses this as author-specific research context alongside collection and connector criteria.");
      function validateReason(){reason.setCustomValidity(reason.value.length>2048?
        "Shorten the monitoring reason to 2,048 characters before saving.":"");}
      reason.addEventListener("input",validateReason);validateReason();
      const source=connectorSourceControl(row,value,reason,existing,url,"twitter",control);
      const {policyParent,inheritanceScope}=sourceDefaults(source);
      const readOrigin=originEditor(row,value.discovery_context,control);
      const interval=control(row,"Author poll override (minutes)",value.poll_interval_seconds==null?"":value.poll_interval_seconds/60,
        {type:"number",min:5,max:10080});interval.step="any";interval.placeholder="Automatic";
      const verify=control(row,"Automatic TwexAPI verification",value.verification_hours??"",
        {choices:[["","Inherit"],["0","Off"],...delays(value.verification_hours)]});
      help(verify,verificationHelp+" This overrides the connector default for this author.");
      const verifyMax=control(row,maximumLabel,value.verification_max_hours??"",
        {choices:[["","Inherit"],...verificationLimits(value.verification_max_hours)]});
      help(verifyMax,limitHelp);
      const extraPages=catchupControl(row,value.catchup_pages??null,
        ()=>focused?twitterSetting(settingsParent(),"catchup_pages"):catchup.current());
      const authorBackend=control(row,"Timeline backend",value.backend??"",{choices:[["","Inherit default"],...backends]});
      for(const option of authorBackend.querySelectorAll("option[value=twexapi],option[value=adaptive]"))option.disabled=!twexReady;
      const threadRoute=control(row,"Post/thread lookup backend",value.hybrid_threads==null?"":String(value.hybrid_threads),
        {choices:[["","Inherit default"],...lookupChoices]});
      help(threadRoute,"Applies to live polling and archival unless overridden in archive settings.");
      help(authorBackend,backendHelp);
      const media=control(row,"Download media",value.media??"",{choices:[["","Inherit default"],...mediaOptions]});
      const captionLanguage=control(row,"Video caption language",value.caption_language??"",{maxLength:32});
      captionLanguage.placeholder="Disabled";
      help(captionLanguage,"Optional. Enter a language such as en to retrieve existing captions from verified focal videos, independently of media downloads.");
      const mediaLimit={max:25*connectorMiB,description:"Maximum bytes per file."};
      const image=byteSlider(row,"Max image size",value.image_max_bytes??8*connectorMiB,mediaLimit);
      const video=byteSlider(row,"Max video size",value.video_max_bytes??25*connectorMiB,mediaLimit);
      function updateMedia(){
        const parentBackend=focused?(settingsParent().backend||"fxtwitter"):backend.value;
        authorBackend.options[0].textContent="Inherit · "+backends.find(([key])=>key===parentBackend)[1];
        const inheritedHybrid=focused?settingsParent().hybrid_threads:hybrid.value==="true";
        const timeline=authorBackend.value||parentBackend;
        const shared=focused?settingsParent():null;
        const hours=shared?twitterSetting(shared,"verification_hours"):scope.value==="off"?0:Number(delay.value);
        const all=shared?shared.verification_scope==="all":scope.value==="all";
        const inherits=hours&&(all||timeline==="adaptive");
        verify.options[0].textContent="Inherit · "+(inherits?"After "+hours+" h":"Off");
        verify.disabled=timeline==="twexapi";
        verify.parentElement.hidden=verifyMax.parentElement.hidden=verify.disabled;
        const first=verify.disabled?0:verify.value===""?(inherits?hours:0):Number(verify.value);
        const ceiling=shared?twitterSetting(shared,"verification_max_hours"):Number(maximum.value);
        verifyMax.options[0].textContent="Inherit · "+Math.max(first,ceiling)+" h";
        updateLimit(verifyMax,first);
        extraPages.input.dispatchEvent(new Event("input"));
        const follows={fxtwitter:"FxTwitter",twexapi:"TwexAPI first",adaptive:"FxTwitter with TwexAPI fallback"};
        threadRoute.options[0].textContent="Inherit · "+(inheritedHybrid?"FxTwitter first":follows[timeline]+" (follow timeline)");
        const parentMedia=focused?(settingsParent().default_media||"images"):defaultMedia.value;
        media.options[0].textContent="Inherit · "+mediaOptions.find(([key])=>key===parentMedia)[1];
        const effective=media.value||parentMedia;
        for(const [slider,visible] of [[image,["images","all"].includes(effective)],
          [video,["videos","all"].includes(effective)]]){
          // Hidden limits retain the exact selected byte budget.
          slider.input.disabled=!visible;
          slider.input.parentElement.hidden=!visible;
        }
      }
      verify.onchange=authorBackend.onchange=media.onchange=updateMedia;updateMedia();
      const checks=append(row,"div","");checks.className="provider-checks provider-wide";
      const tier=control(checks,"Polling tier",xPollTier(value),{choices:xPollTiers});
      help(tier,"High polls more often and goes first when due. Low polls less often. An explicit interval overrides the automatic cadence.");
      const thread=control(checks,"Include author thread",value.include_thread??true,{type:"checkbox"});
      const reposts=control(checks,"Include reposts",value.include_reposts??false,{type:"checkbox"});
      help(reposts,"Collect this author's reposts during polling and historical archival. Previously skipped posts require a new archive scan.");
      const replies=control(checks,"Replies",value.include_replies!==false,{type:"checkbox"});
      const criteria=control(row,"Reply criteria",value.reply_criteria||"selective",
        {choices:[["selective","Selective"],["normal","Normal"]]});
      replies.disabled=existing&&!!authorStates.find(a=>a.author_url===value.author_url)?.window_begin;
      help(replies,"Collect replies written by this author."+
        (replies.disabled?" Finish the current polling window before changing this setting.":""));
      help(criteria,"Selective applies stricter relevance criteria to the verified parent and reply together. Normal uses ordinary criteria for the conversation.");
      let archiveAll;
      function updateCriteria(){criteria.parentElement.hidden=archiveAll||!replies.checked;}
      function syncReplies(effectiveArchive){archiveAll=effectiveArchive==="all";updateCriteria();}
      replies.onchange=updateCriteria;
      const readCriteria=()=>criteria.value;
      const policy=classifierPolicyEditor(row,value.policy??legacySourcePolicy(value.admission),policyParent,
        {prefix:"Account",inheritanceScope,exampleSource:()=>({kind:"twitter",author:url.value}),onEffectiveArchive:syncReplies});
      const archive=existing?null:historyFields(row,{optional:true,route:()=>({
        backend:authorBackend.value||(focused?settingsParent().backend:backend.value)||"fxtwitter",
        hybrid:threadRoute.value?threadRoute.value==="true":focused?settingsParent().hybrid_threads:hybrid.value==="true"})});
      const entry={row,address:url,authorBackend,threadRoute,verify,verifyMax,extraPages,media,captionLanguage,image,video,thread,reposts,replies,readCriteria,policy,source,readOrigin,archive,interval,tier,updateMedia,existing,value};entries.push(entry);
      if(existing){
        // FxTwitter lookup can be case-sensitive. Permit spelling-case
        // corrections inline, without a separate unlock button or identity change.
        const validateHandle=()=>url.setCustomValidity(url.value.toLowerCase()===value.author_url.toLowerCase()?"":
          "Only capitalization can change. Remove and add a different author.");
        url.addEventListener("input",validateHandle);
        url.title="Only handle capitalization can change for an existing author.";
      }
    }
    if(sharedOnly)rows.hidden=true;
    else if(focused){
      const account=authorMode===null?{}:values.accounts.find(a=>a.author_url===authorMode);
      if(!account)throw Error("Watched author changed. Refresh before editing.");
      addAccount(account,authorMode!==null);
    }else if(values.accounts?.length)for(const account of values.accounts)addAccount(account,editing);
    else addAccount();
    hybrid.onchange=backend.onchange=defaultMedia.onchange=()=>entries.forEach(e=>{e.updateMedia();e.archive?.refresh();});
    scope.onchange=delay.onchange=maximum.onchange=catchup.input.oninput=()=>{
      delay.disabled=scope.value==="off";
      updateLimit(maximum,delay.disabled?0:Number(delay.value));
      entries.forEach(e=>e.updateMedia());
    };
    panel.addEventListener("change",()=>entries.forEach(e=>e.archive?.refresh()));
    panel.addEventListener("policyrefresh",()=>entries.forEach(e=>e.updateMedia()));
    const readDrafts=focused||sharedOnly?()=>entries:addMemberDraftControls(panel,entries,"account",addAccount);
    return ()=>{
      const low=readMin(),high=readMax();
      if(low>high)throw Error("Minimum polling interval must not exceed maximum.");
      if(lowMinimum()>lowMaximum())throw Error("Low tier minimum polling interval must not exceed its maximum.");
      if(readInitialBackoff()>readMaxBackoff())throw Error("Initial backoff must not exceed maximum backoff.");
      for(const e of entries)if(e.existing&&e.address.value.toLowerCase()!==e.value.author_url.toLowerCase())
        throw Error("Remove and add the author to change its handle.");
      const accounts=sharedOnly?values.accounts:readDrafts().map(e=>({
        // Monitoring state is controlled by the author card's Pause/Resume action.
        author_url:e.address.value,...e.source(),discovery_context:e.readOrigin(),poll_tier:e.tier.value,priority:e.tier.value==="high",enabled:e.existing?(e.value.enabled??true):true,
        initial_mode:e.existing?(e.value.initial_mode??null):"from_now",
        backfill_days:e.existing?(e.value.backfill_days??null):null,...e.archive?.initial(),
        poll_interval_seconds:e.interval.value?Math.round(Number(e.interval.value)*60):null,
        verification_max_hours:e.verifyMax.value===""?null:Number(e.verifyMax.value),
        verification_hours:e.verify.value===""?null:Number(e.verify.value),
        catchup_pages:e.extraPages.read(),
        backend:e.authorBackend.value||null,hybrid_threads:e.threadRoute.value===""?null:e.threadRoute.value==="true",media:e.media.value||null,caption_language:e.captionLanguage.value.trim()||null,image_max_bytes:e.image.read(),video_max_bytes:e.video.read(),
        include_thread:e.thread.checked,include_reposts:e.reposts.checked,include_replies:e.replies.checked,
        reply_criteria:e.readCriteria(),
        admission:null,policy:e.policy()}));
      if(focused)return {...values,accounts:authorMode===null?[...values.accounts,...accounts]:
        values.accounts.map(a=>a.author_url===authorMode?accounts[0]:a)};
      if(accounts.filter(a=>xPollTier(a)==="high").length>readLimit())throw Error("Move authors out of the High tier before saving a lower limit.");
      return {adaptive_polling:adaptive.checked,...Object.fromEntries(numericFields.map(x=>[x.key,x.read()])),
        verification_max_hours:Number(maximum.value),
        verification_scope:scope.value==="all"?"all":"adaptive",verification_hours:scope.value==="off"?0:Number(delay.value),
        catchup_pages:catchup.read(),
        backend:backend.value,hybrid_threads:hybrid.value==="true",default_media:defaultMedia.value,accounts};
    };
  }
  quietText(panel,"This provider has no dashboard editor.");
  return ()=>{throw Error("Unsupported provider settings editor.");};
}

// Infer only an entire web URL; links embedded in prose remain text.
function captureURL(value) {
  const trimmed=value.trim();
  if(!trimmed||/\s/.test(trimmed))return null;
  const candidate=/^www\./i.test(trimmed)?"https://"+trimmed:trimmed;
  if(!/^https?:\/\//i.test(candidate))return null;
  try{
    const url=new URL(candidate);
    if(url.hostname&&!url.username&&!url.password)return candidate;
  }catch{}
  return null;
}
function captureInput(){
  const value=field("content").value,mode=field("kind").value,file=field("image-file").files[0];
  if(file)return {kind:"image",file,value};
  if(mode==="snapshot")return {kind:"snapshot",value,locator:captureURL(field("snapshot-url").value)};
  const locator=mode==="auto"?captureURL(value):null;
  return locator?{kind:"url",locator,value}:{kind:"text",value};
}
let captureBusy=false,captureFeedback=null,captureHistoryPending=false,captureListBusy=false,captureRefreshQueued=false,captureOffset=0,captureSignature="";
function chooseInput(){
  const input=captureInput(),image=input.kind==="image";
  const handling=field("handling"),forward=handling.querySelector('option[value="forward"]');
  forward.disabled=image;
  if(image&&handling.value==="forward")handling.value="stage";
  field("snapshot-locator").hidden=input.kind!=="snapshot";
  field("capture-context-field").hidden=image;
  field("capture-note").disabled=image||captureBusy;
  field("capture-context-help").textContent=handling.value==="forward"?
    "Matching feeds in this collection receive this note, including Git consumers.":"Kept privately with this capture.";
  field("kind").disabled=image||captureBusy;
  field("snapshot-url").disabled=captureBusy||input.kind!=="snapshot";
  field("input-detection").textContent={
    image:input.value.trim()?"Remove the text or image to capture one input at a time.":"Image detected · extract text locally",
    url:"URL detected · retrieve and store available source content",
    text:input.value.trim()?"Text detected · store the supplied text without retrieval":"Paste a link or text, or select an image.",
    snapshot:"Pasted page text · store your supplied content with its original URL"
  }[input.kind];
  field("capture-submit").textContent=captureBusy?"Submitting…":
    handling.value==="stage"?"Send to staging":handling.value==="forward"?"Forward":"Save to library";
}
field("kind").onchange=chooseInput;
field("content").oninput=chooseInput;
field("snapshot-url").oninput=chooseInput;
field("handling").onchange=chooseInput;
field("image-file").onchange=()=>{if(field("image-file").files.length)field("handling").value="stage";chooseInput();};
function encodeImage(file) {
  if(!file||file.size>8*1024*1024||!["image/png","image/jpeg"].includes(file.type))throw Error("Select one JPEG or PNG up to 8 MiB.");
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(String(reader.result).split(",",2)[1]);
    reader.onerror=()=>reject(Error("Could not read selected image."));
    reader.readAsDataURL(file);
  });
}
function setCaptureBusy(busy){
  captureBusy=busy;
  for(const el of field("capture").querySelectorAll("input,select,textarea,button[type=submit]"))el.disabled=busy;
  field("capture").setAttribute("aria-busy",String(busy));chooseInput();
}
function receiptPresentation(receipt){
  const item=receipt.items[0],d=receipt.dashboard||{};
  if(item.handling_intent==="forward"&&item.processing_state==="registered"){
    const [title,tone]=libraryForwardingLabels({
      pending:"queued",acknowledged:"forwarded",waiting:"waiting"
    }[item.delivery_state]||"unavailable");
    return {title,detail:"See consumer delivery history.",tone,busy:false};
  }
  if(d.stage_state==="forwarded")return {title:"Approved for forwarding",detail:"Review is complete. Check Staging or Consumers for delivery receipts.",tone:"info",busy:false};
  if(item.reference_state==="saved"&&item.native_commit_verified)return {
    title:item.already_saved?"Already in library":"Saved to library",
    detail:[d.title,item.coverage?"Coverage: "+humanLabel(item.coverage):null].filter(Boolean).join(" · "),
    tone:"good",busy:false};
  if(item.reference_state==="staged"){
    if(d.stage_state==="filtered"||item.disposition==="filtered")return {title:"Set aside",detail:"Kept privately. Restore from Staging → Set aside.",tone:"neutral",busy:false};
    if(["failed","uncertain"].includes(d.stage_retrieval)||item.retrieval_state==="failed")return {
      title:d.stage_retrieval==="uncertain"?"Acquisition uncertain":"Acquisition failed",detail:"Open staging to inspect and retry explicitly.",tone:"danger",busy:false};
    if(d.stage_state==="promoting"||d.stage_state==="promoted_cleanup")return {title:"Approving…",detail:"Library registration is pending.",tone:"warn",busy:true};
    if(d.stage_retrieval==="acquiring"||item.retrieval_state==="requested")return {
      title:d.stage_retrieval==="acquiring"?"Acquiring content…":"Retrieval queued…",
      detail:"Content will be held in staging for approval.",tone:"warn",busy:true};
    if(item.retrieval_state==="complete"||d.stage_retrieval==="ready")return {
      title:"Ready for review",detail:"Acquired content is in staging, not yet saved to the library.",tone:"good",busy:false};
    return {title:"In staging",detail:"Open staging to acquire or review the input.",tone:"neutral",busy:false};
  }
  if(item.reference_state==="withdrawn")return {title:"Withdrawn",detail:"Normal library access was withdrawn.",tone:"neutral",busy:false};
  if(item.processing_state==="dismissed")return item.reason_code==="capacity_evicted"?
    {title:"Evicted from staging",detail:"This item was discarded because private staging reached its limit.",tone:"warn",busy:false}:
    {title:"Not saved",detail:humanLabel(item.reason_code||"unavailable"),tone:"neutral",busy:false};
  return {title:"Capture not confirmed",detail:item.reason_code?humanLabel(item.reason_code):"Inspect the receipt before retrying.",tone:"danger",busy:false};
}
function savedNotice(message,outputs,status=field("status")){
  status.replaceChildren();
  const destinations=[...new Map((outputs||[]).filter(o=>/^[a-f0-9]{32}$/.test(o.source_id||"")&&
    /^[a-f0-9]{32}$/.test(o.version_id||"")).map(o=>[o.source_id+":"+o.version_id,o])).values()];
  if(destinations.length===1){
    const target=destinations[0];
    button(status,message+" · Open in Library",()=>openCapturedDocument(target.source_id,target.version_id),"notice-link");
  }else if(destinations.length>1){
    button(status,message+" · Open Library",()=>showPage("library-page"),"notice-link");
  }else status.textContent=message;
}
function captureReceiptActions(parent,receipt){
  const item=receipt.items[0],d=receipt.dashboard||{};
  if(item.reference_state==="saved"&&item.native_commit_verified){
    if(d.source_id&&d.version_id){
      button(parent,"Open in Library",()=>openCapturedDocument(d.source_id,d.version_id),"primary");
    }else button(parent,"View library",()=>showPage("library-page"),"primary");
  }else if(item.handling_intent==="forward"&&item.processing_state==="registered"){
    const waiting=item.delivery_state==="waiting";
    button(parent,waiting?"Waiting for consumer":"Delivery audit",
      ()=>openConsumerDelivery(waiting?"consumer-waiting":"consumer-audit"),"quiet");
  }else if(item.reference_state==="staged"){
    const aside=d.stage_state==="filtered"||item.disposition==="filtered";
    button(parent,aside?"View set aside":"Open staging",()=>openCapturedCandidate(d.candidate_id,aside?"filtered":d.stage_state),"quiet");
  }
}
function renderCaptureFeedback(notify=false){
  const panel=field("capture-feedback");panel.replaceChildren();panel.hidden=!captureFeedback;
  if(!captureFeedback)return;
  const p=captureFeedback.receipt?receiptPresentation(captureFeedback.receipt):captureFeedback;
  const head=append(panel,"div","");head.className="capture-feedback-heading";
  append(head,"strong",p.title);
  if(captureFeedback.label)quietText(panel,captureFeedback.label).classList.add("capture-feedback-source");
  if(p.detail)quietText(panel,p.detail);
  panel.dataset.tone=p.tone;
  if(p.busy)meter(panel,p.title,0,null);
  if(captureFeedback.receipt){const actions=append(panel,"div","");actions.className="toolbar";captureReceiptActions(actions,captureFeedback.receipt);}
  if(p.busy)progressNotice("capture","Capture",{detail:p.title+(p.detail?" · "+p.detail:"")});
  else removeProgressNotice("capture");
  if(notify&&!p.busy){
    const notice=field("notice");
    notice.classList.toggle("error",p.tone==="danger");
    const message=p.title+(p.detail?" · "+p.detail:"");
    const receipt=captureFeedback.receipt;
    if(receipt?.items[0]?.reference_state==="saved"&&receipt.items[0].native_commit_verified){
      if(activePage==="capture-page")savedNotice(message,[receipt.dashboard||{}]);
      else desk.saved(message,[receipt.dashboard||{}]);
    }else if(receipt?.items[0]?.handling_intent==="forward"&&receipt.items[0].processing_state==="registered"){
      const waiting=receipt.items[0].delivery_state==="waiting",status=field("status");
      status.replaceChildren();
      button(status,waiting?"Waiting for consumer. See Consumers → Waiting for consumer.":message,
        ()=>openConsumerDelivery(waiting?"consumer-waiting":"consumer-audit"),"notice-link");
    }else if(p.tone==="danger"||p.tone==="warn")field("status").textContent=message;
    else announce(message);
  }
}
function setCaptureReceipt(receipt,notify=true){
  if(!captureFeedback)return;
  const previous=captureFeedback.receipt;
  const prior=previous?receiptPresentation(previous):null;
  const value=receiptPresentation(receipt);
  const destinationChanged=receipt.dashboard?.source_id!==previous?.dashboard?.source_id||
    receipt.dashboard?.version_id!==previous?.dashboard?.version_id;
  captureFeedback={...captureFeedback,receipt};
  renderCaptureFeedback(notify&&(!prior||prior.title!==value.title||prior.detail!==value.detail||
    (destinationChanged&&field("status").textContent.startsWith(value.title))));
}
field("capture").onsubmit=report(async()=>{
  if(captureBusy)return;
  const submittedAt=new Date().toISOString();
  const input=captureInput(),kind=input.kind,value=input.value,handling=field("handling").value;
  if(kind==="image"&&value.trim())throw Error("Capture either the image or the text, not both.");
  if(kind!=="image"&&!value.trim())throw Error("Enter a link or text, or select an image.");
  if(kind==="snapshot"&&!input.locator)throw Error("Enter one valid HTTP(S) URL.");
  // A malformed single web URL is not silently saved as text.
  if(kind==="text"&&field("kind").value==="auto"&&/^https?:\/\/\S+$/i.test(value.trim()))
    throw Error("Enter a valid HTTP(S) URL without credentials, or choose Keep as text.");
  const label=kind==="image"?input.file.name:kind==="url"?input.locator:
    kind==="snapshot"?input.locator:value.trim().slice(0,160);
  removeProgressNotice("capture");
  captureFeedback={label,title:kind==="url"?"Retrieving source…":kind==="image"?"Submitting image…":"Submitting capture…",
    detail:handling==="forward"?"Matching feeds in "+collectionLabel(selectedCollection):
      handling==="stage"?"Destination: staging in "+selectedCollection:"Destination: library in "+selectedCollection,
    tone:"warn",busy:true};
  setCaptureBusy(true);renderCaptureFeedback(true);
  let body,path="/api/v2/captures";
  try{
    if(kind==="image"){
      const data=await encodeImage(input.file);
      path="/api/v2/images";
      body={requested_destination:field("dest").value,sensitivity:field("sensitivity").value,
        filename:input.file.name,media_type:input.file.type,content_base64:data,handling_intent:handling,profile:"image"};
    }else{
      const item={item_id:"entry",kind:"web_capture",handling_intent:handling};
      if(kind==="text")Object.assign(item,{text:value,capture_intent:"content_only",acquisition_policy:"none"});
      else if(kind==="snapshot")Object.assign(item,{locator:input.locator,capture_intent:"page",acquisition_policy:"none",
        snapshot:{scope:"article_extract",format:"text",content:value,extractor:"dashboard",extractor_version:"1",truncated:false,warnings:[]}});
      else Object.assign(item,{locator:input.locator,capture_intent:"url_only",acquisition_policy:"server_if_allowed"});
      body={schema_version:2,requested_destination:field("dest").value,source_channel:"web",
        sensitivity:field("sensitivity").value,
        context:{[handling==="forward"?"user_context":"user_note"]:field("capture-note").value||null,tags:[]},items:[item]};
    }
    const binding=JSON.stringify(body);
    // Never duplicate an uncertain request when retrying the same input.
    if(pending&&(pending.binding!==binding||pending.path!==path)){
      if(!await confirmDashboardAction("Start a different capture?",
        "The previous capture was unconfirmed and may still complete.","Start new capture")){
        captureFeedback={label,title:"Previous capture not confirmed",detail:"Restore the original inputs to retry the same request.",tone:"danger",busy:false};
        renderCaptureFeedback(true);return;
      }
      pending=null;
    }
    if(!pending)pending={binding,path,id:requestId(),submittedAt};
    const reply=await call(path,{...body,capture_id:pending.id,submitted_at:pending.submittedAt});
    pending=null;
    setCaptureReceipt(reply);
    field("content").value="";field("capture-note").value="";field("image-file").value="";
    field("kind").value="auto";field("snapshot-url").value="";
  }catch(error){
    if(error.code==="capture_rejected"||error.code==="already_saved_for_staging")pending=null;
    captureFeedback={label,title:pending?"Capture not confirmed":"Capture could not be submitted",
      detail:error.message+(pending?" Retry the same input to check the outcome without duplicating it.":""),
      tone:"danger",busy:false};
    renderCaptureFeedback(true);
    return;
  }finally{setCaptureBusy(false);}
  // The verified submit response is already authoritative. A delayed
  // history refresh must not turn a successful save into a reported failure.
  try{await captures(0);}catch(error){quietText(field("capture-feedback"),"Receipt history could not refresh: "+error.message);}
});
async function captures(offset=0,refresh=false) {
  if(captureListBusy){
    if(!refresh)captureRefreshQueued=true;
    return;
  }
  captureListBusy=true;
  let data;
  try{data=await call("/api/v2/captures?"+new URLSearchParams({limit:"25",offset:String(offset)}));}
  finally{
    captureListBusy=false;
    // A submit can complete while a history read is already in flight.
    // Ensure that its new receipt is fetched instead of dropping the refresh.
    if(captureRefreshQueued){captureRefreshQueued=false;void captures(0).catch(()=>{});}
  }
  const last=captureFeedback?.receipt;
  if(last){
    const found=data.items.find(r=>r.capture_id===last.capture_id&&r.items[0].item_id===last.items[0].item_id);
    if(found)setCaptureReceipt(found);
  }
  captureHistoryPending=data.items.some(r=>receiptPresentation(r).busy);
  if(activePage!=="capture-page")return;
  const signature=JSON.stringify(data.items);
  if(offset===captureOffset&&signature===captureSignature)return;
  captureOffset=offset;
  captureSignature=signature;
  const panel=field("capture-results");panel.replaceChildren();
  for(const capture of data.items) {
    const item=capture.items[0],d=capture.dashboard||{},p=receiptPresentation(capture),row=append(panel,"section","");
    row.className="capture-receipt";
    row.dataset.scrollKey="capture:"+capture.capture_id;
    const head=append(row,"div","");head.className="status-title";
    append(head,"h3",d.title||dateStamp(capture.received_at,"Capture · "));badge(head,p.title,p.tone);
    quietText(row,dateStamp(capture.received_at,"",item.coverage?" · Coverage: "+humanLabel(item.coverage):""));
    if(p.detail&&item.reference_state!=="saved")quietText(row,p.detail);
    if(p.busy)meter(row,p.title,0,null);
    const actions=append(row,"div","");actions.className="toolbar receipt-actions";captureReceiptActions(actions,capture);
    if(item.reference_state==="saved"&&item.native_commit_verified&&d.source_id&&d.version_id){
      const version="/api/v2/library/"+d.source_id+"/versions/"+d.version_id;
      contentDisclosure(row,"Read saved content",version+"/preview");
    }
    const details=collapsible(row,"Receipt details");details.dataset.scrollKey="capture-details:"+capture.capture_id;
    detailList(details,[["Capture ID",capture.capture_id],["Received",dateStamp(capture.received_at)],
      ["Processing",humanLabel(item.processing_state)],["Retrieval",humanLabel(item.retrieval_state)],["Scope",humanLabel(item.accepted_scope)]]);
  }
  if(!data.items.length)emptyState(panel,"No capture receipts.");
  captureNext=data.next_offset;field("capture-next").hidden=captureNext===null;
}
field("capture-next").onclick=report(()=>captures(captureNext));
field("capture-refresh").onclick=report(()=>captures(0));
setInterval(async()=>{
  if(!selectedCollection||captureBusy||captureListBusy||document.hidden||sessionSuspended)return;
  const currentPending=captureFeedback?.receipt&&receiptPresentation(captureFeedback.receipt).busy;
  if(!currentPending&&!(activePage==="capture-page"&&captureHistoryPending))return;
  try{await captures(activePage==="capture-page"?captureOffset:0,true);}catch{/* retain last confirmed receipt */}
},1800);
async function openCapturedDocument(source,version){
  const data=await call("/api/v2/library/"+source+"/versions");
  const current=data.items.find(v=>v.is_current);
  if(!current)throw Error("This document is no longer available.");
  const chosen=version?data.items.find(v=>v.version_id===version):current;
  if(!chosen)throw Error("This saved version is no longer available.");
  activeLibraryTab="sources";
  await showPage("library-page");
  const results=field("library-results");
  let card=[...results.children].find(el=>el.dataset.sourceId===source&&el.dataset.versionId===chosen.version_id);
  if(!card){
    // A receipt can refer to an exact historical version or a source
    // outside the current page/filter. Use the same source-card renderer.
    const epoch=libraryLoadEpoch,collection=selectedCollection;
    const value=chosen.kind==="book"?null:await call("/api/v2/library/"+source+"/versions/"+chosen.version_id+"/preview");
    if(epoch!==libraryLoadEpoch||collection!==selectedCollection||activePage!=="library-page")return;
    const record={...chosen,source_id:source,notes:data.notes,bookmarked:data.bookmarked,forwarding_state:data.forwarding_state,
      research_priority:data.research_priority,
      preview:value?{nodes:value.nodes,truncated:value.body_truncated??value.truncated,images:value.images}:null};
    clearLibrarySelection();results.replaceChildren();
    libraryRows=chosen.is_current?[record]:[];resetLibraryPagination();
    card=renderLibraryCard(record,"all",!chosen.is_current);
    results.append(card);syncLibrarySelection();
  }
  desk.openItem("library",card);
}
async function openCapturedCandidate(id,state){
  setStageView(state==="filtered"?"filtered":"inbox");
  await showPage("staging-page");
  if(!id)return;
  let card=stageCards.get(id);
  if(!card){
    // A receipt may refer to an item beyond the current page. Resolve its
    // exact collection-scoped identity rather than opening a different card.
    const item=await call("/api/v2/staging/"+id);
    if(!["inbox","filtered"].includes(item.state))throw Error("This candidate has left the review queue. Refresh captures.");
    card=stageCard(item);stageCards.set(id,card);field("results").prepend(card.row);syncUndoRows();
    stagePending=stagePending||awaitingAcquisition(item);
  }
  void pumpStageCards();
  desk.openItem("stage",card.row);
}

let stageOffset=0,stagePending=false,stageGeneration=0,stageListBusy=false,stageSelecting=false,stageBatchCount=0;
const stageActions=new Set();
const stageBatchProgress=new Map();
let stageClassification=null;
let stageClassificationResult=null,stageClassificationRequest=0,stageClassificationChecking=false,stageClassificationSaving=false;
const stageItemBusy=id=>stageActions.has(id)||!!stageClassification?.active?.has(id);
let stageView="inbox",stageReadBusy=false;
let stageApplied={query:"",author:"",kind:"",tag:""},stageSort="newest";
let stageNext=null,stagePaginationFailed=false,stageLoaded=0,stageTotal=null,stageUnclassified=null,stageReclassifiable=0;
let stageSnapshot=null,stageMatchingSelection=null;
function resetStagePagination(){
  stageNext=null;stageLoaded=0;stageTotal=null;stageUnclassified=null;stageReclassifiable=0;stagePaginationFailed=false;
  stageSnapshot=null;
  field("stage-sentinel").hidden=true;field("stage-pagination-status").replaceChildren();
  field("stage-match-count").textContent="";
}
function matchCount(id,total){
  field(id).dataset.total=Number.isSafeInteger(total)?String(total):"";
  const label=Number.isSafeInteger(total)?formatNumber(total)+" matching "+(total===1?"result":"results"):"";
  if(field(id).textContent!==label)field(id).textContent=label;
}
function selectedOption(id,value=field(id).value){
  return [...field(id).options].find(option=>option.value===value)?.textContent||humanLabel(value.replace(/^file:/,""));
}
function mountQueueSearch(prefix,scope,placeholder){
  const panel=field(prefix+"-filter-options");
  const controls=DardaUI.mountQueueSearch(panel,{
    prefix,scope,label:"Search "+scope.toLowerCase(),placeholder,maxLength:4096,
    actions:panel.parentElement.querySelector(".queue-actions"),
  });
  clearableSearch(controls.input);
  return {controls,placeholder,choices:[],chips:[]};
}
const queueSearches={
  stage:mountQueueSearch("stage","Staging","Keyword, author, tag or type"),
  library:mountQueueSearch("library","Library","Keyword, author, tag, type or website"),
};
function closeQueueFilters(prefix){queueSearches[prefix].controls.setExpanded(false);}
function syncStagePagination(){
  const sentinel=field("stage-sentinel"),status=field("stage-pagination-status");
  sentinel.hidden=stageNext===null;
  status.replaceChildren();
  if(sentinel.hidden)return;
  if(stageListBusy)status.textContent="Loading more…";
  else if(stagePaginationFailed){
    status.append("Could not load more results. ");
    button(status,"Retry",()=>{stagePaginationFailed=false;void loadMoreStage();},"quiet");
  }
}
async function loadMoreStage(){
  if(activePage!=="staging-page"||stageListBusy||stageSelecting||stageNext===null||stagePaginationFailed||sessionSuspended)return;
  try{await list(stageNext);}
  catch{stagePaginationFailed=true;syncStagePagination();}
}
function maybeLoadMoreStage(){
  const sentinel=field("stage-sentinel");
  if(!sentinel.hidden&&sentinel.getClientRects().length&&sentinel.getBoundingClientRect().top<=window.innerHeight+200)void loadMoreStage();
}
const stageObserver=new IntersectionObserver(entries=>{
  if(entries.some(e=>e.isIntersecting))maybeLoadMoreStage();
},{rootMargin:"0px 0px 200px 0px"});
stageObserver.observe(field("stage-sentinel"));
function stageQuery(params={}){
  const {tag,...filters}=stageApplied;
  return new URLSearchParams({...filters,...(tag&&stageView!=="audit"?{tag}:{}),sort:stageSort,
    ...(stageSourceScope?{monitored_source:stageSourceScope.id}:{}),...params});
}
function selectableStage(item){
  const card=stageCards.get(item.candidate_id);
  return ["inbox","filtered"].includes(item.state)&&!awaitingAcquisition(item)&&!stageItemBusy(item.candidate_id)&&!undoPending("stage:"+item.candidate_id)
    &&!card?.row.querySelector(".stage-action-feedback[role=alert]");
}
// Feed cards and list rows share one range in the current display order.
function queueRange(panel,selector,apply){
  return DardaUI.createRangeSelection(
    ()=>[...field(panel).querySelectorAll(selector)].filter(box=>!box.closest("[data-undo-pending]")),
    (boxes,checked,event)=>report(()=>apply(boxes.map(box=>box.closest("section").documentItem),checked))(event),
  );
}
const queueRanges={
  stage:queueRange("results",".stage-select input",(items,checked)=>{
    for(const item of items){
      if(!selectableStage(item))continue;
      if(checked)selectedStage.set(item.candidate_id,item);
      else selectedStage.delete(item.candidate_id);
    }
    syncStageSelection();
  }),
  library:queueRange("library-results",".library-select input",setLibrarySelected),
};
function syncStageSelection(){
  desk.queueChanged();
  let selectable=false,unselected=false;
  for(const [id,card] of stageCards){
    const check=card.row.querySelector(".stage-select input");
    if(check){
      check.checked=selectedStage.has(id);check.disabled=!selectableStage(card.item);
      selectable||=!check.disabled;
      unselected||=!check.disabled&&!check.checked;
    }
    card.footer.inert=stageItemBusy(id);
  }
  const allLoaded=stageTotal!==null&&stageNext===null;
  const allMatching=stageMatchingSelection!==null&&stageMatchingSelection.snapshot===stageSnapshot&&
    stageMatchingSelection.ids.every(id=>selectedStage.has(id));
  const check=field("stage-select-all"),selection=field("stage-selection");
  check.checked=selectedStage.size>0&&!unselected&&(allLoaded||allMatching);
  check.indeterminate=selectedStage.size>0&&!check.checked;
  check.disabled=stageSelecting||stageListBusy||!selectedStage.size&&!selectable&&stageNext===null;
  selection.hidden=stageView==="audit"||allLoaded&&!selectable&&!selectedStage.size;
  selection.setAttribute("aria-busy",String(stageSelecting));
  field("stage-clear-selection").hidden=!selectedStage.size;
  field("stage-clear-selection").disabled=stageSelecting;
  syncStageClassification();
  updateBulk();
  if(!stageListBusy)requestAnimationFrame(maybeLoadMoreStage);
}
function clearStageSelection(){queueRanges.stage.reset();stageMatchingSelection=null;selectedStage.clear();syncStageSelection();}
async function allMatchingStage(){
  const scope=undoScope(),generation=stageGeneration;
  const data=await call("/api/v2/staging?"+stageQuery({state:stageView,selection:"1"}));
  if(scope!==undoScope()||generation!==stageGeneration||activePage!=="staging-page")
    throw Error("Staging filters changed; retry the selection.");
  return data.items.filter(selectableStage);
}
async function selectAllStage(){
  if(stageSelecting||stageListBusy)return;
  const control=field("stage-select-all"),focused=control===document.activeElement;
  stageSelecting=true;syncStageSelection();
  try{
    const items=await allMatchingStage();
    queueRanges.stage.reset();
    selectedStage.clear();
    for(const item of items)selectedStage.set(item.candidate_id,item);
    stageMatchingSelection={snapshot:stageSnapshot,ids:items.map(item=>item.candidate_id)};
  }finally{
    stageSelecting=false;syncStageSelection();
    if(focused&&document.activeElement===document.body&&activePage==="staging-page")control.focus({preventScroll:true});
  }
}
const stageCards=new Map();
const stageFooterResize=new ResizeObserver(entries=>{
  for(const {target} of entries)
    target.parentElement?.style.setProperty("--stage-footer-height",target.offsetHeight+"px");
});
function setStageView(view,{navigate=true}={}){
  if(!["inbox","filtered","all","audit"].includes(view))return;
  const changed=stageView!==view;
  stageView=view;
  for(const option of field("stage-sort").options){
    if(option.value.startsWith("captured-"))
      option.textContent=(option.value.endsWith("newest")?"Newest ":"Oldest ")+(view==="audit"?"action":"capture");
  }
  for(const tab of document.querySelectorAll("[data-stage-view]"))
    tab.setAttribute("aria-pressed",String(tab.dataset.stageView===view));
  field("stage-view-description").textContent={
    inbox:"",
    filtered:"Restore an item to review it again. Items you set aside stay here until you act on them. Automatic filters follow recovery and capacity settings.",
    all:"All staging candidates, including approved and discarded history.",
    audit:"Classifier decisions, review feedback and consumer delivery status."
  }[view];
  field("classifier-audit-window").hidden=view!=="audit";
  field("classifier-audit-outcome-field").hidden=view!=="audit";
  queueSearches.stage.controls.input.placeholder=view==="audit"?"Keyword, author or type":queueSearches.stage.placeholder;
  field("stage-selection").hidden=view==="audit";
  if(changed&&navigate){
    const state=queueSearches.stage;
    if(view==="audit"){
      stageApplied={query:state.text||"",author:chipValue("stage","author"),kind:chipValue("stage","kind"),tag:""};
    }
    restoreQueueSearch("stage",stageApplied);
  }
  if(navigate&&activePage==="staging-page")rememberNavigation();
  if(changed){
    stageGeneration++;stagePending=false;stageOffset=0;
    stageFooterResize.disconnect();stageCards.clear();clearStageSelection();
    field("results").replaceChildren();resetStagePagination();field("staging-capacity").textContent="";
  }
}
function awaitingAcquisition(item){
  return item.state==="inbox"&&(item.retrieval==="acquiring"||(item.retrieval==="unacquired"&&item.auto_acquire));
}
function stageStatus(panel,item,progressParent){
  const stateLabel=item.reason_code==="capacity_evicted"?"Evicted (capacity)":
    ({inbox:"",filtered:"Set aside",promoting:"Approving",promoted_cleanup:"Approving",promoted:"Saved",discarded:"Discarded",discarding:"Discarding"}[item.state]||"");
  if(stateLabel)badge(panel,stateLabel,item.state==="promoted"?"good":item.state==="filtered"?"neutral":item.state==="discarded"?"danger":"warn");
  const label=item.retrieval==="unacquired"?(awaitingAcquisition(item)?"Retrieval queued":item.tweet_preview?null:"Not acquired"):
    item.retrieval==="ready"?null:item.retrieval==="acquiring"?"Acquiring":
    item.retrieval==="failed"?"Acquisition failed":item.retrieval==="uncertain"?"Acquisition uncertain":null;
  if(label)badge(panel,label,awaitingAcquisition(item)?"warn":item.retrieval==="ready"?"good":
    ["failed","uncertain"].includes(item.retrieval)?"danger":"neutral");
  if(awaitingAcquisition(item)){
    meter(progressParent,label,0,null).classList.add("stage-progress");
  }
}
function stageKey(item){
  // JSON object key order is not part of the candidate's revision.
  return JSON.stringify([item.candidate_id,item.state,item.retrieval,item.revision,item.auto_acquire,
    !!item.tweet_preview,!!item.forwarding_approved,item.delivery??null,!!item.archival_review_requested,
    !!item.archival_review_resolved,item.classifications??[],item.preference_sources??[]],
    (_,value)=>value&&typeof value==="object"&&!Array.isArray(value)?
      Object.fromEntries(Object.keys(value).sort().map(key=>[key,value[key]])):value);
}
function showAdmissionAssessment(parent,item){
  const value=item.classifications?.[0];
  if(value)renderAdmissionAssessment(parent,value);
}
function renderAdmissionAssessment(parent,value,heading=""){
  const panel=append(parent,"div","");panel.className="stage-classification";
  if(heading)append(panel,"strong",heading);
  if(!value.proposed){
    // A missing inference is not three zero-confidence judgments.
    if(value.reason)quietText(panel,"Not classified · "+admissionReason(value.reason));
    return;
  }
  const dimensions=append(panel,"div","");dimensions.className="assessment-dimensions";
  for(const [key,label,positive,negative] of [["relevance","Relevance","relevant","irrelevant"],
    ["archival_value","Archival value","durable","ephemeral"],["time_sensitivity","Time sensitivity","time_sensitive","not_time_sensitive"]]){
    const d=value.effective[key];
    const part=append(dimensions,"span","");part.className="assessment-dimension";
    append(part,"span",label).className="assessment-label";
    if(!d){
      append(part,"strong","Disabled").className="assessment-value";
      part.dataset.tone="neutral";
      part.title=key==="archival_value"?"Archival was disabled by the source policy at assessment time.":
        "Forwarding was disabled by the source policy at assessment time.";
      continue;
    }
    const suffix=d.horizon&&d.horizon!=="unknown"?" · "+humanLabel(d.horizon):"";
    const score=d.label===positive?Math.round(100*d.confidence):d.label===negative?Math.round(100*(1-d.confidence)):null;
    append(part,"strong",score===null?"Uncertain":score+"%").className="assessment-value";
    if(suffix)append(part,"span",suffix.slice(3)).className="assessment-horizon";
    part.dataset.tone=score===null?"warn":key==="relevance"?(d.label===positive?"good":"danger"):"neutral";
    const raw=value.proposed[key];
    part.title=humanLabel(d.label)+" · "+Math.round(100*d.confidence)+"% confidence"+suffix+
      (score!==null?" · Directional display, not a calibrated probability.":
        raw?.label==="uncertain"?" · The model itself returned uncertain.":
        raw?.label?" · Model proposed "+humanLabel(raw.label)+"; its confidence was below the threshold at assessment time.":"");
  }
  if(value.rationale)quietText(panel,value.rationale);
}
function sourceTitle(parent,title,types=[]){
  const row=append(parent,"div","");row.className="source-title";
  append(row,"h3",title);
  for(const type of types)badge(row,type,"neutral");
  return row;
}
function showTweetPost(target,value,{detail=false,author=false}={}){
  if(author){const attribution=[value.author,value.handle?"@"+value.handle:null].filter(Boolean).join(" · ");if(attribution)append(target,"strong",attribution);}
  append(target,"p",value.text).className="staged-tweet-text reading-text";
  if(value.truncated&&detail)quietText(target,"Preview limited; see original post.");
  if(value.published_at||value.url){
    const date=append(target,"p","");date.className="tweet-timestamp";
    if(value.url)link(date,value.published_at?dateStamp(value.published_at):"Original post",value.url);
    else date.replaceChildren(dateStamp(value.published_at));
  }
}
function showReplyContext(context,post){return preserveViewport(()=>showReplyContextContent(context,post));}
function showReplyContextContent(context,post){
  context.replaceChildren();context.hidden=!post;
  if(!post)return;
  append(context,"strong","Replied-to post");
  expandableSource(context,target=>showTweetPost(target,post,{detail:true,author:true}));
}
function showTweetPreview(parent,preview,{detail=false}={}){
  const body=append(parent,"div","");body.className="staged-tweet-preview";
  if(preview.reply_to||preview.is_reply){
    const context=append(body,"blockquote","");context.className="staged-reply-context";
    showReplyContext(context,preview.reply_to?.post);
  }
  const focal=append(body,"div","");
  expandableSource(focal,target=>showTweetPost(target,preview,{detail,author:false}));
  if(preview.quote&&(!preview.quote.url||preview.quote.url!==preview.reply_to?.post?.url)){
    const quote=append(body,"blockquote","");quote.className="staged-quote-context";
    const attribution=[preview.quote.author,preview.quote.handle?"@"+preview.quote.handle:null].filter(Boolean).join(" · ");
    append(quote,"strong","Quoted post"+(attribution?" · "+attribution:""));
    expandableSource(quote,target=>showTweetPost(target,preview.quote,{detail}));
  }
  return body;
}
let replyPreviewBusy=false;
const replyPreviewCache=new Map(),replyPreviewCooldown=new Map();
function queueReplyContext(card,item){
  const preview=item.tweet_preview||item.reply_preview,reference=preview?.reply_to;
  if(!preview||!(reference||preview.is_reply)||reference?.post||!["inbox","filtered"].includes(item.state))return;
  const context=card.row.querySelector(".staged-reply-context");
  if(!context)return;
  const scope=browserSession?.installation+"|"+selectedCollection;
  card.replyContext={reference,preview,context,item,scope,state:"queued"};
  void pumpReplyContexts();
}
async function pumpReplyContexts(){
  if(replyPreviewBusy||activePage!=="staging-page"||document.hidden||sessionSuspended)return;
  replyPreviewBusy=true;
  try{
    while(activePage==="staging-page"&&!document.hidden&&!sessionSuspended){
      const card=[...stageCards.values()].find(c=>c.replyContext?.state==="queued"&&c.row.isConnected);
      if(!card)break;
      const pending=card.replyContext,{reference,preview,context,item,scope}=pending;
      const valid=()=>scope===browserSession?.installation+"|"+selectedCollection&&
        stageCards.get(item.candidate_id)===card&&context.isConnected;
      pending.state="loading";
      const key=scope+"|"+(reference?.url||preview.url);
      let response=replyPreviewCache.get(key);
      if(!response&&(replyPreviewCooldown.get(scope)||0)<=Date.now()){
        try{
          response=await call("/api/v2/staging/"+item.candidate_id+"/reply-context",{revision:item.revision});
          if(response?.rate_limited)replyPreviewCooldown.set(scope,Date.now()+300000);
          if(response?.post){
            replyPreviewCache.set(key,response);
            if(replyPreviewCache.size>128)replyPreviewCache.delete(replyPreviewCache.keys().next().value);
          }
        }catch{/* An unavailable parent is not a placeholder for content. */}
      }
      pending.state="done";
      if(valid()){
        showReplyContext(context,response?.post);
        if(response?.post&&preview.quote?.url===response.post.url)card.row.querySelector(".staged-quote-context")?.remove();
      }
    }
  }finally{replyPreviewBusy=false;}
}
function preparedXArticle(item){
  return item.outputs?.[0]?.provenance?.producer==="native-x-article";
}
function canAcquireXArticle(item){
  return !!item.tweet_preview?.article&&!preparedXArticle(item);
}
function canSaveTweet(item){
  return !item.tweet_preview?.article&&!preparedXArticle(item)&&(!!item.tweet_preview||item.retrieval==="ready"&&item.output_count===1&&item.outputs?.[0]?.provenance?.producer==="native-tweet-fetch")&&item.state==="inbox"&&!awaitingAcquisition(item)&&
    ["unacquired","ready","failed","uncertain"].includes(item.retrieval);
}
function canForwardStage(item){
  if(item.state!=="inbox"||awaitingAcquisition(item))return false;
  if(canAcquireXArticle(item))
    return item.tweet_preview.article.available&&["unacquired","ready","failed","uncertain"].includes(item.retrieval);
  return item.retrieval==="ready"||canSaveTweet(item);
}
function forwardingMessage(receipt){
  if(!["delivery_approved","saved_and_forwarded"].includes(receipt.status))throw Error("Forwarding approval not confirmed; inspect the current candidate.");
  const count=receipt.matched_subscriptions;
  if(receipt.waiting_for_consumer)return "Waiting for consumer. "+receipt.waiting_for_consumer+" retained for routing in Consumers."+
    (count?" Other items queued for "+count+" matching subscriptions.":"");
  return count===undefined?"Delivery status unavailable.":count===0?"No matching subscriptions.":
    "Queued for "+count+" matching "+(count===1?"subscription.":"subscriptions.");
}
function tweetHasMedia(item){
  return !!item.tweet_preview?.has_media||!!item.images?.length||
    !!item.outputs?.some(o=>o.has_media||o.artifacts?.some(a=>a.role==="media"));
}
// Shared badges report the same receipt facts in Staging and Classifier audit.
function deliveryStatuses(delivery,expected=false){
  if(!delivery)return expected?[["Delivery status unavailable","neutral"]]:[];
  const {delivered:acked,pending,expired,cancelled,waiting=0}=delivery,total=acked+pending+expired+cancelled;
  const detail=acked+" acknowledged · "+pending+" pending · "+expired+" expired · "+cancelled+" cancelled";
  const states=[];
  if(acked)states.push(["Delivered"+(total>acked?" ("+acked+"/"+total+")":""),"info",detail]);
  if(pending)states.push(["Delivery pending"+(total>1?" ("+pending+")":""),"warn",detail]);
  if(waiting)states.push(["Waiting for consumer","warn","Approved and retained for routing in Consumers."]);
  if(!acked&&!pending&&!waiting&&total)states.push([expired&&cancelled?"Expired / cancelled":expired?"Delivery expired":"Delivery cancelled","neutral",detail]);
  return states;
}
function deliveryBadges(parent,delivery,expected=false){
  for(const [label,tone,detail] of deliveryStatuses(delivery,expected)){
    const state=badge(parent,label,tone);
    if(detail)state.title=detail;
  }
}
function archivalReviewBadge(parent,resolved=false){
  badge(parent,"Archival review requested"+(resolved?" (resolved)":""),resolved?"neutral":"warn").title=
    "Only permanent archival was sent to review; delivery is independent.";
}
// Preference mutations are independent of review, classifier feedback and
// the candidate revision. Resolve only the receipt's connector generation.
let activeSourceMenu=null,sourcePreferenceBusy=false;
function sourcePreferenceState(status,target){
  const item=status.items.find(i=>i.generation===target.generation&&i.definition.kind===target.kind);
  if(!item)return null;
  const definition=editableConnectorDefinition(item),settings=definition.settings;
  const defaults=status.classifier?.config?.defaults;
  if(!defaults)throw Error("Collection policy is unavailable.");
  let parent=connectorPolicy(definition,defaults);
  let source=null,stats=null,override,label,scope;
  if(target.kind==="twitter"||target.kind==="reddit"){
    source=settings.accounts.find(a=>a.author_url.toLowerCase()===target.author_key?.toLowerCase());
    if(!source)return null;
    stats=item.authors?.find(a=>a.author_url.toLowerCase()===source.author_url.toLowerCase());
    parent=connectorPolicy(definition,defaults,source);
    override=source.policy??legacySourcePolicy(source.admission);
    label=connectorHandle(source);scope=target.kind==="reddit"?"Reddit account":"X author";
  }else if(isFeedKind(target.kind)){
    source=settings.feeds.find(f=>f.endpoint===target.source_key);
    if(!source)return null;
    stats=item.authors?.find(f=>f.endpoint===source.endpoint);
    parent=connectorPolicy(definition,defaults,source);
    const feedOverride=source.policy??legacySourcePolicy(source.admission);
    if(target.author_key){
      if(new TextEncoder().encode(target.author_key).length>256||/[\x00-\x1f]/.test(target.author_key))return null;
      parent=resolveSourcePolicy(parent,feedOverride);
      override=source.author_overrides?.[target.author_key]??legacySourcePolicy(source.author_policies?.[target.author_key]);
      label=target.author_key+" · "+source.endpoint;scope=connectorProviderName(target.kind)+" feed author";
    }else{
      override=feedOverride;label=source.endpoint;scope="Entire "+connectorProviderName(target.kind)+" feed";
    }
  }else if(target.kind==="pubmed"){
    override=connectorOverrides(definition);label=settings.query;scope="Entire PubMed connector";stats=item;
  }else return null;
  const wholeConnector=target.kind==="pubmed";
  const policy=wholeConnector?parent:resolveSourcePolicy(parent,override);
  const isPolicy=field=>["archive","delivery_enabled"].includes(field);
  function raw(field){
    if(isPolicy(field))return override[field]??null;
    if(field==="reply_criteria")return source.reply_criteria||"selective";
    return source[field]!==false;
  }
  const effective=field=>isPolicy(field)?policy[field]:raw(field);
  function updated(field,value){
    if(isPolicy(field)){
      const next={...override,[field]:value};
      if(wholeConnector)return {...definition,policy:hasConnectorOverrides(next)?next:null};
      if(isFeedKind(target.kind)){
        const replacement={...source};
        if(target.author_key){
          const overrides={...source.author_overrides};
          const legacy={...source.author_policies};delete legacy[target.author_key];
          if(!hasConnectorOverrides(next))delete overrides[target.author_key];else overrides[target.author_key]=next;
          replacement.author_overrides=overrides;replacement.author_policies=legacy;
        }else{replacement.policy=hasConnectorOverrides(next)?next:null;replacement.admission=null;}
        return {...definition,settings:{...settings,feeds:settings.feeds.map(f=>f===source?replacement:f)}};
      }
      return {...definition,settings:{...settings,accounts:settings.accounts.map(a=>a===source?
        {...a,policy:hasConnectorOverrides(next)?next:null}:a)}};
    }
    if(isFeedKind(target.kind)&&source&&field==="enabled")
      return {...definition,settings:{...settings,feeds:settings.feeds.map(f=>f===source?{...f,enabled:value}:f)}};
    if(!source||!["enabled","include_replies","reply_criteria"].includes(field))throw Error("Unsupported source preference.");
    return {...definition,settings:{...settings,accounts:settings.accounts.map(a=>a===source?{...a,[field]:value}:a)}};
  }
  return {item,target,definition,source,stats,policy,label,scope,raw,effective,updated,
    classifierEnabled:status.classifier.config.enabled};
}
function closeSourceMenu({focus=false}={}){
  const open=activeSourceMenu;if(!open)return;
  activeSourceMenu=null;open.observer?.disconnect();open.trigger.setAttribute("aria-expanded","false");
  if(open.menu.matches(":popover-open"))open.menu.hidePopover();
  open.menu.remove();
  if(focus&&open.trigger.isConnected)open.trigger.focus({preventScroll:true});
}
function positionSourceMenu(open){
  if(activeSourceMenu!==open)return;
  if(!open.trigger.isConnected||activePage!=="staging-page"){closeSourceMenu();return;}
  const rect=open.trigger.getBoundingClientRect(),menu=open.menu,gap=8;
  const below=window.innerHeight-rect.bottom-gap*2,above=rect.top-gap*2;
  const down=below>=Math.min(menu.scrollHeight+2,640)||below>=above;
  menu.style.maxHeight=Math.max(80,Math.min(640,down?below:above))+"px";
  menu.style.left=Math.max(gap,Math.min(rect.right-menu.offsetWidth,window.innerWidth-menu.offsetWidth-gap))+"px";
  menu.style.top=(down?Math.max(gap,rect.bottom+gap):Math.max(gap,rect.top-gap-menu.offsetHeight))+"px";
}
window.addEventListener("resize",()=>closeSourceMenu());
document.addEventListener("scroll",event=>{
  if(activeSourceMenu&&!(event.target instanceof Node&&activeSourceMenu.menu.contains(event.target)))closeSourceMenu();
},true);
function sourceRate(value){
  const lowerBound=value.unattributed?"≥":"";
  return lowerBound+formatNumber(value.accepted)+" / "+formatNumber(value.discovered)+
    (value.discovered?" ("+lowerBound+Math.round(100*value.accepted/value.discovered)+"%)":"");
}
async function visitSourcePreferences(target){
  closeSourceMenu();
  if(activePage!=="connectors-page")await showPage("connectors-page",{tab:target.kind});
  focusConnectorSource(target);
}
function focusConnectorSource(target,{openEditor=false}={}){
  const item=connectorItems.find(i=>i.generation===target.generation&&i.definition.kind===target.kind);
  if(!item)throw Error("The monitored source is no longer configured.");
  selectConnectorTab(target.kind,{scroll:false});
  const locator=isFeedKind(target.kind)?(target.source_key||target.author_key):target.author_key;
  const watchMember=isWatchKind(target.kind)&&locator;
  const connector=()=>[...field("connector-list").querySelectorAll("[data-generation]")].find(r=>r.dataset.generation===target.generation);
  const findRow=()=>watchMember?[...connector()?.querySelectorAll("[data-author]")||[]].find(r=>
    target.kind!=="twitter"?r.dataset.author===locator:r.dataset.author.toLowerCase()===locator.toLowerCase()):connector();
  let row=findRow();
  if(!row&&watchMember&&connectorSourceFilters.get(target.generation)!=="all"){
    connectorSourceFilters.set(target.generation,"all");renderConnectors(connectorItems,true);
    row=findRow();
  }
  if(!row||row.hasAttribute("data-undo-pending"))throw Error("The monitored source is no longer available; check its configuration or undo the pending removal.");
  if(watchMember)desk.showSource(connector(),row.dataset.author);
  const edit=row.querySelector(watchMember?".author-edit-trigger":".connector-header-card .panel-toggle");
  const feedAuthor=isFeedKind(target.kind)&&target.source_key&&target.author_key;
  if((openEditor||feedAuthor)&&edit&&edit.getAttribute("aria-expanded")!=="true"){
    if(edit.disabled)throw Error("Finish the open connector edit before opening these settings.");
    edit.click();
  }
  if(!watchMember)(row.querySelector(".connector-header-card")||row).scrollIntoView({block:"start",behavior:"auto"});
  if(feedAuthor&&edit){
    const author=[...row.querySelectorAll('.provider-row input[aria-label="Author"]')].find(
      input=>input.value.toLowerCase()===target.author_key.toLowerCase());
    if(author){author.closest("details").open=true;author.scrollIntoView({block:"center"});author.focus({preventScroll:true});return;}
  }
  edit?.focus({preventScroll:true});
}
async function mutateSourcePreference(target,field,expected,value,{effective,archive,replies,scope=undoScope()}={}){
  if(sourcePreferenceBusy||authorSaveBusy)throw Error("Another source preference is being saved. Try again.");
  sourcePreferenceBusy=true;
  try{
    const status=await call("/api/v2/connectors/status");
    if(scope!==undoScope()||sessionSuspended)throw Error("Collection changed.");
    const current=sourcePreferenceState(status,target);
    if(!current)throw Error("The monitored source is no longer configured.");
    if(current.raw(field)!==expected||(effective!==undefined&&current.effective(field)!==effective)||
      (archive!==undefined&&current.policy.archive!==archive)||(replies!==undefined&&current.raw("include_replies")!==replies))
      throw Error("Source preferences changed. Reopen the menu and check current settings.");
    if(field==="include_replies"&&current.stats?.window_begin)
      throw Error("Finish the author's open polling window before changing reply discovery.");
    const saved=await call("/api/v2/connectors/configure",{
      definition:current.updated(field,value),revision:editableConnectorRevision(current.item)});
    if(scope!==undoScope()||sessionSuspended)return null;
    ++connectorStatusLoad;
    connectorItems=connectorItems.map(i=>i.generation===saved.generation?saved:i);
    if(activePage==="connectors-page")try{await refreshConnectors();}catch{/* saved result is authoritative */}
    return {saved,label:current.label};
  }finally{sourcePreferenceBusy=false;}
}
async function changeSourcePreference(state,key,value,label){
  const scope=undoScope(),old=state.raw(key);
  closeSourceMenu({focus:true});
  const guards={scope,effective:state.effective(key)};
  if(key==="reply_criteria"){guards.archive=state.policy.archive;guards.replies=state.raw("include_replies");}
  const result=await mutateSourcePreference(state.target,key,old,value,guards);
  if(!result)return;
  const text=result.saved.pending_configuration?"Source preference queued":"Source preference updated";
  field("status").textContent=text+" · "+result.label+" · "+label;
}
function renderSourceMenu(open,states,selected=states.length===1?0:null){
  if(activeSourceMenu!==open||!open.trigger.isConnected){if(activeSourceMenu===open)closeSourceMenu();return;}
  const menu=open.menu;menu.replaceChildren();
  if(!states.length){quietText(menu,"This source is no longer configured.");positionSourceMenu(open);return;}
  if(states.length>1){
    // A shared candidate can have multiple original receipts. Never pick an
    // author implicitly; let the operator choose the exact source first.
    const label=append(menu,"label","Monitored source");
    const select=append(label,"select","");select.setAttribute("aria-label","Monitored source");
    const placeholder=new Option("Choose monitored source","");placeholder.disabled=true;select.append(placeholder);
    states.forEach((state,index)=>select.append(new Option(state.label+" · "+state.scope,String(index))));
    select.value=selected===null?"":String(selected);select.onchange=()=>renderSourceMenu(open,states,Number(select.value));
    if(selected===null){positionSourceMenu(open);return;}
  }
  const state=states[selected];
  const heading=append(menu,"div","");heading.className="source-preference-heading";
  append(heading,"strong",state.label);quietText(heading,state.scope+" · "+(state.policy.admission==="review"?"Manual approval":"Automatic"));
  if(state.item.pending_configuration)quietText(heading,"Configuration queued").classList.add("warning-text");
  if(state.stats?.acceptance){
    const stats=append(menu,"dl","");stats.className="source-preference-stats";
    for(const [label,value] of [["Accepted",state.stats.acceptance],["Posts",state.stats.acceptance.by_post_type?.post],
      [state.target.kind==="reddit"?"Comments":"Replies",state.stats.acceptance.by_post_type?.reply]])if(value){
      append(stats,"dt",label);append(stats,"dd",sourceRate(value));
    }
    stats.title="Accepted / discovered; includes items awaiting review in the denominator.";
  }
  const group=(label,current)=>{
    const area=append(menu,"div","");area.className="source-preference-group";
    append(area,"strong",label);if(current)quietText(area,current);return area;
  };
  const action=(area,label,field,value,disabled=false,title="")=>{
    const b=button(area,label,()=>changeSourcePreference(state,field,value,label),"quiet");
    b.disabled=disabled||sourcePreferenceBusy;if(title)b.title=title;return b;
  };
  const archive=group("Archival",archiveChoices.find(([key])=>key===state.policy.archive)?.[1]);
  if(state.classifierEnabled===false)quietText(archive,classifierDisabledNotice).classList.add("warning-text");
  if(state.policy.archive!=="relevant_and_durable")
    action(archive,archiveChoices.find(([key])=>key==="relevant_and_durable")[1],"archive","relevant_and_durable");
  if(state.policy.archive!=="none")action(archive,archiveChoices.find(([key])=>key==="none")[1],"archive","none");
  if(state.target.kind==="twitter"&&state.source){
    const enabled=state.raw("include_replies"),mode=state.raw("reply_criteria"),all=state.policy.archive==="all";
    const replies=group("Replies",enabled?(all?"Yes":humanLabel(mode)):(all?"No":"Disabled"));
    const locked=!!state.stats?.window_begin;
    action(replies,enabled?"Disable replies":"Enable replies","include_replies",!enabled,locked,
      locked?"Finish the author's open polling window before changing reply discovery.":"");
    if(locked)quietText(replies,"Reply collection is locked until the current polling window finishes.");
    if(enabled&&!all)action(replies,mode==="normal"?"Use selective replies":"Use normal replies","reply_criteria",mode==="normal"?"selective":"normal");
  }
  const delivery=group("Delivery",state.policy.delivery_enabled?"Delivery allowed":"No delivery");
  action(delivery,state.policy.delivery_enabled?"Disable automatic delivery":"Enable automatic delivery","delivery_enabled",!state.policy.delivery_enabled);
  if(state.source){
    const monitoring=group("Monitoring",state.source.enabled===false?"Paused":"Enabled");
    action(monitoring,(state.source.enabled===false?"Resume ":"Pause ")+(isFeedKind(state.target.kind)?"feed":watchMemberNoun(state.target.kind)),"enabled",state.source.enabled===false);
  }
  const settings=append(menu,"div","");settings.className="source-preference-group";
  button(settings,isFeedKind(state.target.kind)?(state.target.author_key?"Feed author settings":"Feed statistics & settings"):state.source?humanLabel(watchMemberNoun(state.target.kind))+" statistics & settings":"Connector statistics & settings",()=>visitSourcePreferences(state.target),"quiet");
  quietText(settings,"Changes future processing. Existing decisions are unchanged.").classList.add("source-preference-note");
  positionSourceMenu(open);
}
async function openSourceMenu(trigger,targets){
  if(activeSourceMenu?.trigger===trigger){closeSourceMenu({focus:true});return;}
  closeSourceMenu();
  const menu=append(document.body,"div","");menu.className="source-preference-popover";
  menu.setAttribute("popover","auto");menu.setAttribute("role","group");menu.setAttribute("aria-label","Source preferences");
  menu.tabIndex=-1;
  const open={trigger,menu};activeSourceMenu=open;trigger.setAttribute("aria-expanded","true");
  open.observer=new MutationObserver(()=>{if(activeSourceMenu===open&&!trigger.isConnected)closeSourceMenu();});
  open.observer.observe(field("results"),{childList:true,subtree:true});
  menu.addEventListener("toggle",event=>{if(event.newState==="closed"&&activeSourceMenu===open)closeSourceMenu();});
  quietText(menu,"Loading source preferences…");menu.showPopover();positionSourceMenu(open);
  try{
    const status=await call("/api/v2/connectors/status");
    if(activeSourceMenu!==open)return;
    const states=targets.map(target=>sourcePreferenceState(status,target)).filter(Boolean);
    renderSourceMenu(open,states);
    if(activeSourceMenu===open)menu.focus({preventScroll:true});
  }catch(error){
    if(activeSourceMenu!==open)return;
    menu.replaceChildren();quietText(menu,error.message);
    button(menu,"Retry",()=>{closeSourceMenu();return openSourceMenu(trigger,targets);});
    positionSourceMenu(open);
  }
}
function addSourcePreferences(head,item,controls=head){
  if(!item.preference_sources?.length)return;
  head.classList.add("has-source-preferences");
  const trigger=button(controls,"⋯",()=>openSourceMenu(trigger,item.preference_sources),"source-preference-trigger");
  trigger.setAttribute("aria-label","Source preferences");trigger.setAttribute("aria-expanded","false");
  trigger.title="Source preferences";
}

function stageCard(item){
  const row=document.createElement("section");row.className="stage-card";row.dataset.candidate=item.candidate_id;
  row.documentItem=item;
  const head=append(row,"div","");head.className="stage-card-header reader-task-header";
  if(["inbox","filtered"].includes(item.state)&&!awaitingAcquisition(item)){
    const selection=append(head,"label","");selection.className="stage-select";
    const check=append(selection,"input","");check.type="checkbox";check.className="reader-checkbox";check.checked=selectedStage.has(item.candidate_id);
    queueRanges.stage.bind(check);
  }else head.classList.add("no-selection");
  const main=append(head,"div","");main.className="stage-card-heading";
  const tweet=item.tweet_preview;
  const acquiredArticle=preparedXArticle(item);
  const title=(acquiredArticle?item.outputs[0].metadata.title:tweet?.article?.title)||
    (tweet&&!acquiredArticle?[tweet.author,"@"+tweet.handle].filter(Boolean).join(" · "):null)||
    item.outputs?.[0]?.metadata?.title||item.input?.locator||item.input?.file?.name||"Staged source";
  head.querySelector("input")?.setAttribute("aria-label","Select "+title);
  const titleRow=sourceTitle(main,title,tweet&&(tweet.reply_to||tweet.is_reply)?["Reply"]:[]);
  researchPriorityBadge(titleRow,item.research_priority);
  if(tweet?.article||preparedXArticle(item))badge(titleRow,"X Article","neutral");
  stageStatus(titleRow,item,main);
  if(item.waiting_capacity_blocked)badge(titleRow,"Waiting limit reached","warn").title=
    "Kept in staging. Retry Forward after making space in Consumers or adding a matching subscription.";
  if(item.input?.tags?.includes("substack/likely-paid-preview")||
     item.outputs?.some(output=>output.metadata?.tags?.includes("substack/likely-paid-preview")))
    badge(titleRow,"Likely paid preview","warn").title="Substack public RSS ended with a link to read the rest. Access is not verified.";
  else if(item.outputs?.some(output=>output.metadata?.tags?.includes("substack/subscriber-acquired")))
    badge(titleRow,"Subscriber article","neutral").title="Substack returned a subscriber body; full text coverage is not yet verified.";
  if(item.forwarding_approved&&!item.delivery)badge(titleRow,"Approved for forwarding","neutral");
  const delivery=append(titleRow,"span","");delivery.className="stage-delivery-badges";
  deliveryBadges(delivery,item.delivery,item.forwarding_approved||item.state==="forwarded");
  if(item.archival_review_requested||item.forwarding_approved)archivalReviewBadge(titleRow,item.archival_review_resolved);
  const count=item.output_count>1?item.output_count+" documents":null;
  if(count)quietText(main,count);
  if(item.output_count||tweet?.text||item.preference_sources?.length){
    head.classList.add("has-source-preferences");
    const controls=append(head,"div","");controls.className="document-quick-actions";
    if(item.output_count||tweet?.text)documentCopyControl(controls,title,async()=>{
      if(!item.output_count||canAcquireXArticle(item))return tweet.text;
      const base="/api/v2/staging/"+item.candidate_id+"/artifact?";
      const documents=Array.from({length:item.output_count},(_,i)=>
        call(base+new URLSearchParams({revision:String(item.revision),output:String(i+1),role:"markdown",name:"document.md"}),undefined,undefined,true));
      return (await Promise.all(documents)).join("\n\n");
    });
    addSourcePreferences(head,item,controls);
  }
  const body=append(row,"div","");body.className="stage-card-body";
  if(tweet&&!preparedXArticle(item))showTweetPreview(body,tweet);
  showAdmissionAssessment(row,item);
  const footer=append(row,"footer","");footer.className="source-card-footer stage-card-actions";
  stageFooterResize.observe(footer);
  const card={item,row,body,footer,titleRow,state:awaitingAcquisition(item)?"waiting":"queued"};
  if(card.state==="waiting")quietText(body,"Acquisition is pending. The acquired text will appear here when ready.");
  else if(!tweet)quietText(body,"Loading document…");
  return card;
}
async function pumpStageCards(){
  if(stageReadBusy||activePage!=="staging-page"||document.hidden||sessionSuspended)return;
  stageReadBusy=true;
  async function reader(){
    while(activePage==="staging-page"&&!document.hidden&&!sessionSuspended){
      const current=field("results").querySelector(".current-item");
      const selected=stageCards.get(current?.dataset.candidate);
      const card=selected?.state==="queued"?selected:[...stageCards.values()].find(c=>c.state==="queued"&&c.row.isConnected);
      if(!card)break;
      await loadStageCard(card);
    }
  }
  try{await Promise.all(Array.from({length:4},()=>reader()));}
  finally{
    stageReadBusy=false;
    if(activePage==="staging-page"&&!document.hidden&&!sessionSuspended&&
      [...stageCards.values()].some(c=>c.state==="queued"&&c.row.isConnected))void pumpStageCards();
  }
}
function assessmentTitle(item){
  const tweet=item.tweet_preview;
  return tweet?.handle?[tweet.author,"@"+tweet.handle].filter(Boolean).join(" · "):
    item.authors?.join(", ")||item.author_key||item.title||"Source";
}
function assessmentSource(row,item,title){
  const body=append(row,"div","");body.className="stage-card-body";
  if(item.tweet_preview){
    showTweetPreview(body,item.tweet_preview,{detail:true});
  }else{
    if(item.title&&item.title!==title&&!item.excerpt?.includes(item.title))append(body,"strong",item.title);
    if(item.excerpt)expandableSource(body,target=>{
      if(item.preview_nodes)renderSourceMarkdown(target,item.preview_nodes);
      else append(target,"p",item.excerpt).className="staged-tweet-text reading-text audit-excerpt";
    });
    else quietText(body,item.preview_error?admissionReason(item.preview_error):"Source preview unavailable.");
    if(item.source_url){
      try{
        const url=new URL(item.source_url);
        if(["http:","https:"].includes(url.protocol)&&!url.username&&!url.password){
          const a=append(body,"a","View original");a.href=url.href;a.target="_blank";a.rel="noopener noreferrer";
        }
      }catch{}
    }
  }
  if(item.truncated)quietText(body,"Excerpt limited to 4,096 characters.");
}
function auditKey(item){return "audit:"+item.actor+":"+item.request_id;}
function auditBadges(parent,item,showApproval=false){
  const actions={saved:item.correction?.action?.startsWith("withdraw_")?"Originally saved":"Saved",
    filtered:item.correction&&["save","forward","save_and_forward"].includes(item.correction.action)?"Originally set aside":"Set aside"};
  if(item.manual_review&&item.correction?.action==="discard")badge(parent,"Discarded","danger");
  else if(actions[item.action])badge(parent,actions[item.action],item.action==="filtered"?"neutral":"good");
  const approved=["forwarded","forwarded_review"].includes(item.action);
  if(approved&&(showApproval||!item.delivery))badge(parent,"Approved for forwarding","neutral");
  deliveryBadges(parent,item.delivery,approved||item.action==="saved"&&item.delivery_allowed);
  if(item.action==="forwarded_review")archivalReviewBadge(parent,
    item.archival_review_resolved||item.correction?.action==="save"||item.correction?.discarded_review);
}
function auditCard(item){
  const row=document.createElement("section");row.className="stage-card";
  row.dataset.scrollKey=auditKey(item);row.dataset.undoKey=row.dataset.scrollKey;
  const head=append(row,"div","");head.className="stage-card-header no-selection";
  const main=append(head,"div","");main.className="stage-card-heading";
  row.auditItem=item;
  const tweet=item.tweet_preview;
  const title=assessmentTitle(item);
  const titleRow=sourceTitle(main,title,tweet&&(tweet.reply_to||tweet.is_reply)?["Reply"]:[]);
  researchPriorityBadge(titleRow,item.research_priority);
  auditBadges(titleRow,item);
  const detail=[];
  if(item.same_post_decisions>1)detail.push(item.same_post_decisions+" decisions for this post");
  if(item.reused_from)detail.push("Assessment reused");
  quietText(main,dateStamp(item.acted_at,"Processed ",detail.length?" · "+detail.join(" · "):""));
  addSourcePreferences(head,item);
  assessmentSource(row,item,title);
  renderAdmissionAssessment(row,{proposed:item.proposed,effective:item.effective,rationale:item.rationale,reason:item.reason});
  auditControls(row,item,title);
  return row;
}
function auditControls(row,item,title){
  const correctionCopy={
    save:{label:"Save",done:"Saved to library",
      help:"Save permanently without initiating a new delivery."},
    forward:{label:"Forward",done:"Released for delivery",help:"Approve delivery without saving to the library."},
    save_and_forward:{label:"Save & forward",done:"Saved and released for delivery"},
    archive_transient:{label:"Save",done:"Saved to library",help:"Keep a permanent copy of the already forwarded post."},
    withdraw_irrelevant:{label:"Irrelevant",effect:"Remove from library only · Relevance feedback",done:"Irrelevant · Removed from library",
      help:"Record irrelevance and remove from normal library access. Queued deliveries can be cancelled; acknowledged deliveries cannot be recalled. In-progress deliveries are also left intact."},
    retract_irrelevant:{label:"Irrelevant",effect:"Cancel pending delivery",done:"Irrelevant · Correction recorded",
      help:"Record irrelevance and cancel queued delivery or archival review. In-progress and acknowledged deliveries are unaffected."},
    withdraw_ephemeral:{label:"Not worth archiving",effect:"Remove from library only · Archival feedback",done:"Not worth archiving · Removed from library; delivery unchanged",
      help:"Remove the document from normal library access and preserve existing consumer delivery. Recorded historical bytes remain until permanent deletion."},
    feedback_relevant:{label:"Relevant",effect:"Feedback only · Relevance",done:"Relevant · Feedback recorded only"},
    feedback_irrelevant:{label:"Irrelevant",effect:"Feedback only · Relevance",done:"Irrelevant · Feedback recorded only"},
    feedback_ephemeral:{label:"Not worth archiving",effect:"Feedback only · Archival value",
      done:"Not worth archiving · Feedback recorded only",help:"Record archival feedback for future classifications. Do not remove a saved copy or retract delivery."}
  };
  if(item.correction){
    const status=append(row,"footer","");status.className="stage-card-actions";
    const correction=item.correction;
    const manualCopy={discard:"Discarded · Negative utility",dont_archive:"Not saved · Archival feedback"};
    quietText(status,(correction.origin==="manual_review"?"Review feedback · ":"Corrected · ")+(manualCopy[correction.action]||correctionCopy[correction.action]?.done||humanLabel(correction.action))+
      (correction.cancelled_pending?" · Pending delivery cancelled":"")+
      (correction.discarded_review?" · Removed from staging":""));
  }else if(item.correction_options?.length){
    const controls=append(row,"footer","");controls.className="stage-card-actions audit-correction-actions";
    for(const option of item.correction_options){
      const destructive=["withdraw_irrelevant","retract_irrelevant","withdraw_ephemeral"].includes(option.action);
      const body={actor:item.actor,request_id:item.request_id,action:option.action,binding:option.binding};
      const copy=correctionCopy[option.action]||{label:humanLabel(option.action)};
      const label="Correcting classifier decision · "+copy.label,subject={title:item.title||title};
      const run=async()=>{
        for(const b of controls.querySelectorAll("button"))b.disabled=true;
        try{await applyAuditCorrection(body);}
        catch(error){throw Object.assign(Error(actionFailure(label,error,{subject,area:"Classifier audit"})),{actionNotice:true});}
        finally{for(const b of controls.querySelectorAll("button"))b.disabled=false;}
      };
      const effect=option.action==="withdraw_irrelevant"&&option.pending?"Remove from library & cancel pending delivery · Relevance feedback":
        option.action==="retract_irrelevant"&&option.discard_review?(option.pending?"Discard from staging & cancel pending delivery":"Discard from staging"):
        copy.effect;
      const control=button(controls,copy.label,()=>{
        if(destructive)queuePendingAction(label,[auditKey(item)],"audit",body,{subject});
        else return run();
      },destructive?"danger":"quiet");
      if(effect){
        control.classList.add("audit-correction");
        append(control,"span",effect).className="audit-correction-effect";
        control.setAttribute("aria-label",copy.label+" — "+effect);
      }
      if(copy.help)control.title=copy.help;
      else if(option.action.startsWith("feedback_"))
        control.title="The exact original disposition is no longer safely correctable. Record feedback for future classification only.";

    }
  }
}
async function refreshOpenStage(view,snapshot){
  if(activePage!=="staging-page"||stageView!==view||snapshot===stageSnapshot||
     stageListBusy||stageSelecting||stageBatchCount||stageActions.size||
     document.hidden||sessionSuspended||document.querySelector("dialog[open]"))return;
  try{await list(0,true,{background:true});}catch{/* The next count tick retries the current view. */}
}
async function list(offset=0,refresh=false,{background=false}={}){
  const audit=stageView==="audit",appendPage=offset>0&&!refresh;
  if(appendPage&&(stageListBusy||offset!==stageNext))return;
  const generation=++stageGeneration,collection=selectedCollection,view=stageView;
  const loadedRange=refresh?Math.max(25,stageLoaded):25;
  let target=loadedRange;
  if(!appendPage&&!refresh){desk.loading("stage");resetStagePagination();stagePending=false;void refreshSearchSuggestions("stage",collection);}
  stageListBusy=true;syncStagePagination();syncStageSelection();
  const current=()=>generation===stageGeneration&&collection===selectedCollection&&activePage==="staging-page"&&stageView===view;
  const params=stageQuery(audit?{}:{state:view});
  if(audit){
    const days=field("classifier-audit-days").value;if(days)params.set("days",days);
    params.set("outcome",field("classifier-audit-outcome").value);
  }
  let data,snapshot,items=[],cursor=refresh?0:offset;
  try{
    // Replace the already-loaded range on explicit/live refresh only.
    // Appending never destroys a card, source reader or selection.
    do{
      params.set("offset",String(cursor));
      params.set("limit",String(refresh?Math.min(100,target-items.length):25));
      data=await call((audit?"/api/v2/staging/classifier-audit?":"/api/v2/staging?")+params);
      if(!current())return;
      if(!items.length)snapshot=data.staging_snapshot;
      else if(data.staging_snapshot!==snapshot)return;
      items.push(...data.items);
      cursor=data.next_offset;
      // Keep a previously loaded item at the end of the range in view when
      // arrivals push it to the next page, even at the retention limit.
      if(background&&target===loadedRange&&items.length>=loadedRange&&cursor!==null)
        target+=Math.min(25,items.filter(item=>!stageCards.has(item.candidate_id)).length);
    }while(refresh&&cursor!==null&&items.length<target);
    // The queue may shrink while the operator scrolls (notably during
    // reclassification). Rebase offset pagination before appending a
    // changed snapshot so shifted rows cannot be skipped.
    const auditKey=item=>"audit:"+item.actor+":"+item.request_id;
    if(appendPage&&stageTotal!==null&&(data.total!==stageTotal||
      typeof snapshot==="string"&&snapshot!==stageSnapshot||
      !audit&&stageSort!=="newest"&&view==="inbox"&&data.unclassified_total!==stageUnclassified||
      !audit&&items.some(item=>stageCards.has(item.candidate_id)))){await list(0,true);return;}
    if(audit&&appendPage){
      const visible=new Set([...field("results").children].map(row=>row.dataset.scrollKey));
      // Even an unchanged total can hide shifted offsets (new and expired
      // actions). Rebase if the next page overlaps the already loaded range.
      if(items.some(item=>visible.has(auditKey(item)))){await list(0,true);return;}
    }
    preserveViewport(()=>{
      const panel=field("results");
      stageTotal=data.total;
      stageSnapshot=snapshot??null;
      stageUnclassified=!audit&&view==="inbox"&&Number.isSafeInteger(data.unclassified_total)?data.unclassified_total:null;
      stageReclassifiable=view==="inbox"?data.reclassifiable_total||0:0;
      matchCount("stage-match-count",data.total);
      if(audit){
        if(!appendPage)panel.replaceChildren();
        const existing=new Set([...panel.children].map(row=>row.dataset.scrollKey));
        for(const item of items){
          const key=auditKey(item);
          if(existing.has(key))continue;
          existing.add(key);
          panel.append(auditCard(item));
        }
        if(!panel.children.length)emptyState(panel,"No classifier actions match these filters.");
        field("staging-capacity").textContent="Retained for "+data.retention_days+" days";
      }else{
        field("queue-aside").hidden=!data.capacity.set_aside_items;
        field("queue-aside").textContent=formatNumber(data.capacity.set_aside_items||0);
        renderStagingCapacity(data.capacity);
        const previous=new Map(stageCards),rows=[];
        if(!appendPage)stageCards.clear();
        for(const item of items){
          if(appendPage&&stageCards.has(item.candidate_id))continue;
          const old=previous.get(item.candidate_id),same=old&&stageKey(old.item)===stageKey(item);
          const selected=selectedStage.get(item.candidate_id);
          if(selected&&(selected.revision!==item.revision||!selectableStage(item)))selectedStage.delete(item.candidate_id);
          const card=refresh&&same?old:stageCard(item);
          stageCards.set(item.candidate_id,card);rows.push(card.row);
        }
        if(!appendPage)for(const [id,card] of previous)
          if(stageCards.get(id)!==card)stageFooterResize.unobserve(card.footer);
        if(appendPage)panel.append(...rows);
        else if(refresh){
          const scroll=panel.scrollTop,keep=new Set(rows);
          for(const child of [...panel.children])if(!keep.has(child))child.remove();
          rows.forEach((row,index)=>{
            if(panel.children[index]!==row)panel.insertBefore(row,panel.children[index]||null);
          });
          panel.scrollTop=scroll;
        }else panel.replaceChildren(...rows);
        if(!panel.children.length)emptyState(panel,(stageSourceScope||Object.values(stageApplied).some(Boolean))?"No candidates match this search.":
          view==="filtered"?"No items set aside.":view==="inbox"?"Inbox is empty. Check Set aside for deferred items.":"No staging history.");
        stagePending=[...stageCards.values()].some(c=>awaitingAcquisition(c.item));
      }
      syncUndoRows();
      desk.loaded("stage");
      stageLoaded=(appendPage?offset:0)+items.length;
      stageOffset=Math.max(0,stageLoaded-25);
      stageNext=Number.isSafeInteger(cursor)&&cursor>(refresh?0:offset)?cursor:null;
      stagePaginationFailed=false;
      syncStagePagination();
    });
    if(!audit){void pumpStageCards();void pumpReplyContexts();}
  }catch(error){
    if(current()&&!appendPage&&!background)field("staging-capacity").textContent="Could not load results. Choose Search to try again.";
    throw error;
  }finally{
    if(current()){
      stageListBusy=false;syncStageSelection();syncStagePagination();requestAnimationFrame(maybeLoadMoreStage);
    }
  }
}
const stageContextDrafts=new Map();
function contextDraftKey(item,collection=selectedCollection){
  return JSON.stringify([collection,item.candidate_id]);
}
function stageUserContext(item){const text=stageContextDrafts.get(contextDraftKey(item))?.text||"";return text.trim()?text:"";}
function forwardingAction(action,item){
  return !item.forwarding_approved&&["deliver","save_and_forward"].includes(action);
}
function contextAllowsAction(action,items){
  if(items.some(item=>stageUserContext(item)&&!forwardingAction(action,item))){
    field("status").textContent="Clear the user context first, or use Forward / Save & forward.";
    return false;
  }
  return true;
}
function stageContextEditor(panel,item,eligible=true){
  const key=contextDraftKey(item);
  const draft=stageContextDrafts.get(key)||{open:false,text:""};
  const section=append(panel,"section","");section.className="stage-user-context";
  const editor=append(section,"div","");editor.className="stage-user-context-editor";
  const toggle=button(section,draft.open?"Hide user context":"Add user context",()=>{
    draft.open=!draft.open;sync();
    if(draft.open)input.focus();
  },"quiet");
  section.insertBefore(toggle,editor);
  const label=append(editor,"label","User context");
  const input=append(label,"textarea","");input.rows=4;input.maxLength=16000;
  input.placeholder="Notes, research, or links for downstream consumers…";
  input.value=draft.text;
  const captureNotes=[...new Set((item.capture_annotations||[]).map(note=>note.note).filter(text=>text?.trim()))];
  if(eligible&&captureNotes.length===1){
    const copy=button(editor,"Use capture note",()=>{
      input.value=captureNotes[0];input.dispatchEvent(new Event("input"));input.focus();
    },"quiet");
    copy.disabled=!!draft.text;
    input.addEventListener("input",()=>{copy.disabled=!!input.value;});
  }
  quietText(editor,eligible?"Forward and Save & forward include this note for matching feeds, including Git consumers.":
    "This item is no longer eligible for a new forwarding approval. Copy or clear your draft before closing the review.");
  const sync=()=>{
    editor.hidden=!draft.open;
    toggle.textContent=draft.open?"Hide user context":draft.text.trim()?"Edit user context":"Add user context";
    toggle.setAttribute("aria-expanded",String(draft.open));
    if(draft.open||draft.text)stageContextDrafts.set(key,draft);
    else stageContextDrafts.delete(key);
  };
  input.oninput=()=>{draft.text=input.value;sync();};
  sync();
}
async function reviewAction(item,action,approval=false,actionId=requestId(),media=null,labels=null,userContext=null){
  return call("/api/v2/staging/"+item.candidate_id+"/actions",
    {request_id:actionId,revision:item.revision,action,allow_hosted_vision:approval,...(media?{media}:{}),...(labels?{labels}:{}),...(userContext?{user_context:userContext}:{})});
}
// One tab-scoped queue for exact, fenced operations. Reload retains the
// original deadline; another tab must not independently replay an action.
const PENDING_ACTIONS_KEY="docsrc.pending-undo-actions";
function readPendingActions(){
  const current=JSON.parse(sessionStorage.getItem(PENDING_ACTIONS_KEY)||"[]");
  // Preserve discards already queued by the previous dashboard version.
  const previous=JSON.parse(sessionStorage.getItem("docsrc.pending-stage-discards")||"[]");
  if(previous.length){
    current.push(...previous.map(job=>({...job,kind:"discard",
      label:discardLabel(job.requests.length),keys:job.requests.map(r=>"stage:"+r.candidate_id)})));
    writePendingActions(current);sessionStorage.removeItem("docsrc.pending-stage-discards");
  }
  return current;
}
function writePendingActions(jobs){
  if(jobs.length)sessionStorage.setItem(PENDING_ACTIONS_KEY,JSON.stringify(jobs));
  else sessionStorage.removeItem(PENDING_ACTIONS_KEY);
}
function forgetPendingAction(id){writePendingActions(readPendingActions().filter(j=>j.id!==id));}
function restorePendingActions(){
  try{
    for(const job of readPendingActions()){
      if(job.kind==="source_preference_undo"){forgetPendingAction(job.id);continue;}
      if(job.scope===undoScope()&&!undoActions.has(job.id))schedulePendingAction(job);
    }
  }catch(error){field("notice").classList.add("error");field("status").textContent="Could not restore pending actions: "+error.message;}
}
window.addEventListener("pageshow",()=>{if(browserSession&&!sessionSuspended&&selectedCollection)restorePendingActions();});
function queuePendingAction(label,keys,kind,data,{undo=false,subject,order=++undoSequence}={}){
  if(keys.some(undoPending))throw Error("This item already has a pending action.");
  const deadline=Date.now()+desk.undoSeconds()*1000;
  const job={id:requestId(),scope:undoScope(),deadline,label,keys,kind,data,undo,subject,order};
  writePendingActions([...readPendingActions(),job]);schedulePendingAction(job);
}
function queueRequest(label,keys,path,body,page,success,options){
  queuePendingAction(label,keys,"request",{path:scopedPath(path),body,page,success},options);
}
async function refreshActionPage(page,{navigation=true}={}){
  if(page==="staging-page"&&activePage===page)await list(stageOffset,true);
  if(page==="library-page"&&activePage===page)await library(0,true);
  if(page==="settings-page"&&activePage===page)await settings();
  if(page==="consumers-page"&&activePage===page)await consumers();
  if(page==="connectors-page"&&activePage===page)await refreshConnectors();
  if(page==="sources-page"&&activePage===page)await loadSourceDirectory();
  if(navigation&&["staging-page","library-page"].includes(page))void refreshNavigationCounts();
}
async function applyAuditCorrection(body){
  const scope=undoScope(),key=auditKey(body);
  const results=()=>[...document.querySelectorAll("#classification-results [data-result-audit]")].filter(r=>r.dataset.resultAudit===key);
  let correction;
  try{correction=await call(scopedPath("/api/v2/staging/classifier-audit/correct"),body);}
  catch(error){
    if(scope===undoScope()&&!sessionSuspended)for(const row of results()){
      const alert=row.querySelector("[role=alert]")||append(row,"p","");
      alert.setAttribute("role","alert");alert.textContent=error.message;
    }
    throw error;
  }
  if(scope!==undoScope()||sessionSuspended)return;
  preserveViewport(()=>{
    const audit=[...field("results").querySelectorAll("[data-scroll-key]")].find(r=>r.dataset.scrollKey===key);
    for(const row of [...results(),...(audit?.auditItem?[audit]:[])]){
      const item=row.auditItem,delivery=item.delivery?{...item.delivery}:null;
      if(delivery&&["retract_irrelevant","withdraw_irrelevant"].includes(correction.action))delete delivery.waiting;
      if(delivery&&correction.cancelled_pending){
        delivery.pending=Math.max(0,delivery.pending-correction.cancelled_pending);
        delivery.cancelled+=correction.cancelled_pending;
      }
      const updated={...item,delivery,correction,correction_options:[]};
      if(row.updateReceipt)row.updateReceipt(updated);
      else row.replaceWith(auditCard(updated));
    }
    syncUndoRows();
  });
  void refreshNavigationCounts();
}
async function executePendingAction(job){
  const data=job.data;
  if(job.kind==="discard")return executeStageDiscard(job);
  if(job.kind==="audit")return applyAuditCorrection(data);
  if(job.kind==="tag_edit")return applyTagEdit(data.input,data.plan,data.route,job.scope);
  if(job.kind==="connector_remove"){
    const result=await call(data.path,data.body);
    if(!result.deleted)throw Error("Connector deletion did not complete.");
    showConnectorRemoval(data.body.generation,job.scope);
    if(job.scope===undoScope()&&!sessionSuspended)announce("Connector deleted. Saved and staged items retained.");
    return;
  }
  if(job.kind==="author_remove"){
    const current=(await call(scopedPath("/api/v2/connectors/status"))).items.find(i=>i.generation===data.generation);
    if(!current||editableConnectorRevision(current)!==data.revision)throw Error("Connector changed. Refresh before removing the monitored source.");
    const subject=humanLabel(watchMemberNoun(current.definition.kind));
    const saved=await call(scopedPath("/api/v2/connectors/"+current.id+"/actions"),{...data,action:"remove_source"});
    if(saved.deleted)showConnectorRemoval(current.generation,job.scope);
    if(job.scope===undoScope()&&!sessionSuspended)announce(saved.deleted?"Last source removed and connector deleted.":
      saved.pending_configuration?subject+" removal queued.":subject+" removed. Collected content retained.");
    return;
  }
  if(job.kind==="batch_delete"){
    const result=await call(data.path,data.body),completed=result.items.filter(i=>i.status==="completed").length;
    const summary="Deleted "+completed+" of "+data.body.items.length+" selected documents.";
    if(result.status!=="completed"){
      field("notice").classList.add("error");
      const status=field("status");
      status.textContent=summary+" Batch stopped. "+(result.error?result.error+" ":"");
      button(status,"Inspect Operations",()=>showPage("operations-page"),"notice-link");
    }else announce(summary);
    return;
  }
  if(job.kind!=="request")throw Error("Unknown pending action.");
  const result=await call(data.path,data.body);
  if(result?.deleted&&data.body.action==="delete"&&data.body.generation)
    showConnectorRemoval(data.body.generation,job.scope);
  if(job.scope===undoScope()&&!sessionSuspended)announce(data.success);
}
function schedulePendingAction(job){
  const {id,deadline,keys,label,kind}=job;
  const removesConnector=keys.some(key=>key.startsWith("connector:"));
  const page=({discard:"staging-page",author_remove:"connectors-page",connector_remove:"connectors-page",batch_delete:"library-page"})[kind]||job.data?.page;
  const area=kind==="audit"?"Classifier audit":({"staging-page":"Staging","library-page":"Library",
    "settings-page":"Settings","consumers-page":"Consumers","connectors-page":"Connectors","sources-page":"Sources"})[page];
  const options={id,deadline,order:job.order,subject:job.subject,area,persisted:true,onFinish:()=>{
    forgetPendingAction(id);if(kind==="discard")finishStageDiscardProjection(job);
    if(removesConnector)syncConnectorRemovalProjection();
  }};
  const refresh=()=>refreshActionPage(page,{navigation:kind!=="discard"});
  if(job.undo){
    if(deadline<=Date.now()){forgetPendingAction(id);return;}
    offerUndo(label,async()=>{
      const pending=desk.returnOnUndo(job.subject);
      await executePendingAction(job);
      if(job.scope!==undoScope()||sessionSuspended)return;
      if(pending)pending.confirmed=true;
      try{await refresh();}
      catch(error){
        if(job.scope===undoScope()&&!sessionSuspended){
          field("notice").classList.add("error");
          field("status").textContent="Undo completed for “"+label+"”. Could not refresh "+(area||"the current view")+". "+error.message;
        }
      }
    },options);
  }else deferDestructive(label,keys,()=>executePendingAction(job),refresh,{...options,onUndo:()=>{
    if(removesConnector&&job.data.returnTo&&activePage==="connectors-page"&&activeConnectorTab==="overview")
      queueMicrotask(()=>{
        if(job.scope===undoScope()&&!sessionSuspended&&activePage==="connectors-page"&&
           activeConnectorTab==="overview"&&configuredConnectorTabs().includes(job.data.returnTo))
          selectConnectorTab(job.data.returnTo,{scroll:false});
      });
    if(page!=="library-page")return;
    const pending=desk.returnOnUndo(job.subject,page);
    if(pending)pending.confirmed=true;
  }});
  if(removesConnector)syncConnectorRemovalProjection();
  if(kind==="discard"){
    projectStageDiscards(job);
    for(const {candidate_id:id} of job.data?.requests||job.requests){
      selectedStage.delete(id);
    }
    syncStageSelection();
  }
}
function removeDiscardedCard(id){
  if(activePage!=="staging-page"||stageView==="audit")return;
  // Fence any list response started before the discard committed. A failed
  // or superseded refresh must never make a confirmed discard reappear.
  stageGeneration++;stageListBusy=false;
  preserveViewport(()=>{
    selectedStage.delete(id);
    const card=stageCards.get(id);
    if(card){stageFooterResize.unobserve(card.footer);card.row.remove();}
    stageCards.delete(id);syncStageSelection();
  });
}
function discardLabel(count){return "Discarding "+count+" "+(count===1?"item":"items");}
async function executeStageDiscard(job){
  const requests=job.data?.requests||job.requests,count=requests.length;
    let completed=0,firstError="";
    for(const {candidate_id,revision,request_id} of requests){
      if(job.scope!==undoScope()||sessionSuspended)break;
      const path=scopedPath("/api/v2/staging/"+candidate_id+"/actions");
      try{
        const receipt=await call(path,{request_id,revision,action:"discard",allow_hosted_vision:false});
        if(!["discarded","forwarded"].includes(receipt.status))throw Error("Discard not confirmed.");
        completed++;confirmStageDiscard(job,candidate_id);removeDiscardedCard(candidate_id);
      }catch(error){
        // A lost HTTP response may follow a successful commit. Reconcile
        // against the exact candidate, rather than resurrecting a stale row.
        try{
          const current=await call(scopedPath("/api/v2/staging/"+candidate_id));
          if(["discarded","forwarded"].includes(current.state)){completed++;confirmStageDiscard(job,candidate_id);removeDiscardedCard(candidate_id);continue;}
          if(current.state&&current.state!=="inbox")confirmStageDiscard(job,candidate_id);
        }catch{}
        if(!firstError)firstError=error.message;
      }
    }
    field("notice").classList.toggle("error",completed!==count);
    const result="Discarded "+completed+" of "+count+".";
    if(completed===count)announce(result);
    else field("status").textContent=result+" Remaining items were not discarded. "+firstError;
}
function queueStageDiscard(items){
  queuePendingAction(discardLabel(items.length),items.map(i=>"stage:"+i.candidate_id),"discard",
    {requests:items.map(({candidate_id,revision,state})=>({candidate_id,revision,state,request_id:requestId()}))},
    {subject:items.length===1?desk.stageSubject(stageCards.get(items[0].candidate_id)?.row):undefined});
}
function reviewStatusText(item,action){
  if(item.state==="forwarded"||action==="deliver"&&item.forwarding_approved)
    return deliveryStatuses(item.delivery,true).map(x=>x[0]).join(" · ")+
      (item.state==="forwarded"?"; review is complete.":"; archival review remains open.");
  if(item.state==="promoted")return "The document is saved in the library.";
  if(item.state==="discarded")return "The item was discarded.";
  if(item.state==="filtered")return "The item is set aside.";
  if(item.state==="promoting"||item.state==="promoted_cleanup")return "Saving is incomplete. Inspect Operations.";
  return ({unacquired:"Content has not been acquired.",ready:"Content is acquired; review remains open.",
    acquiring:"Acquisition is pending or interrupted. Inspect Operations.",
    failed:"Acquisition failed. Refresh the item before retrying.",
    uncertain:"Acquisition was interrupted. Refresh the item before retrying."})[item.retrieval]||"Review remains open.";
}
async function showStageActionFailure(card,item,action,label,error,feedback,message,controls){
  feedback.setAttribute("role","alert");
  const rect=card.row.getBoundingClientRect();
  if(!rect.height||rect.bottom<=visibleViewportTop()||rect.top>=innerHeight){
    field("notice").classList.add("error");
    field("status").textContent=label+" not confirmed: "+error.message;
  }
  selectedStage.delete(item.candidate_id);
  syncStageSelection();
  message.textContent=label+" not confirmed: "+error.message;
  message.classList.add("error-text");
  const current=quietText(feedback,"Checking the current item…");
  try{
    const value=await call("/api/v2/staging/"+item.candidate_id);
    current.textContent=reviewStatusText(value,action);
  }catch{
    current.textContent="Could not read the current item. Inspect Operations or reconnect before retrying.";
  }
  const actions=append(feedback,"div","");actions.className="toolbar";
  button(actions,"Refresh item",async()=>{
    await list(stageOffset,true);
    feedback.remove();
    for(const c of controls)if(c.isConnected)c.disabled=false;
    syncStageSelection();
  },"quiet");
  button(actions,"Inspect operations",()=>showPage("operations-page"),"quiet");
}
async function runStageAction(card,item,action,label,key,media=null,labels=null){
  const id=item.candidate_id;
  if(stageItemBusy(id)||!contextAllowsAction(action,[item]))return;
  const forwarding=forwardingAction(action,item);
  const draftKey=contextDraftKey(item),userContext=forwarding?stageUserContext(item):null;
  if(action==="discard"){queueStageDiscard([item]);return;}
  const hosted=action==="acquire"&&!!item.input?.vision_model;
  if(hosted&&!await confirmDashboardAction("Authorize hosted vision?",
    "This may make one paid call per configured model, including fallbacks.","Authorize"))return;
  if(stageItemBusy(id))return;
  const scope=undoScope(),order=++undoSequence;
  const moving=action==="filter"||action==="restore";
  stageActions.add(id);
  const subject=moving||forwarding?desk.advanceStage(card.row,{forward:forwarding}):null;
  syncStageSelection();
  const controls=[...card.row.querySelectorAll("button,input,select,textarea")];
  for(const c of controls)c.disabled=true;
  card.row.querySelector(".stage-action-feedback")?.remove();
  const feedback=append(card.row,"div","");feedback.className="stage-action-feedback";feedback.setAttribute("role","status");
  const progress=moving||forwarding?null:meter(feedback,label+" in progress",0,null);
  const detail=forwarding?"Preparing delivery…":action==="promote"?"Saving to library…":action==="acquire"?"Acquiring content…":label+" in progress…";
  const message=quietText(feedback,detail);
  feedback.hidden=moving||forwarding;
  if(!moving)progressNotice("stage-action-"+id,label,{detail,stageForward:forwarding});
  let failed=false;
  try{
    const receipt=await reviewAction(item,action,hosted,key,media,labels,userContext);
    if(scope!==undoScope()||sessionSuspended)return;
    // A new revision for this item supersedes any inverse bound to the old revision.
    for(const prior of undoActions.values())if(prior.scope===scope&&prior.subject?.key===id)prior.forget?.();
    if(["save_tweet","promote","archive_only"].includes(action)){
      if(receipt.status!=="promoted")throw Error("Save not confirmed; inspect current candidate state.");
      desk.saved("Saved to library.",receipt.outputs);
    }else if(action==="deliver"){
      const confirmation=forwardingMessage(receipt);
      if(receipt.waiting_for_consumer){
        const status=field("status");status.replaceChildren();
        button(status,confirmation,()=>openConsumerDelivery("consumer-waiting"),"notice-link");
      }else if(!receipt.matched_subscriptions)field("status").textContent=confirmation;
      else announce(confirmation);
    }else if(action==="save_and_forward"){
      if(receipt.status!=="saved_and_forwarded")throw Error("Save and forward not confirmed.");
      const confirmation=forwardingMessage(receipt);
      if(receipt.waiting_for_consumer){
        const status=field("status");
        savedNotice("Saved to library.",receipt.outputs,status);
        button(status,confirmation,()=>openConsumerDelivery("consumer-waiting"),"notice-link");
      }else{
        const saved=receipt.matched_subscriptions?desk.saved:savedNotice;
        saved("Saved to library. "+confirmation,receipt.outputs);
      }
    }else if(moving){
      announce(action==="filter"?"Moved to Set aside.":"Restored to Inbox.");
      queueRequest(action==="filter"?"Moved to Set aside":"Restored to Inbox",[],
        "/api/v2/staging/"+item.candidate_id+"/actions",{revision:receipt.revision,request_id:requestId(),
          action:action==="filter"?"restore":"filter",allow_hosted_vision:false},"staging-page",
        action==="filter"?"Restored to Inbox.":"Moved to Set aside.",{undo:true,subject,order});
    }else announce(label+" completed.");
    stageContextDrafts.delete(draftKey);
    reconcileNavigationSoon();
    feedback.remove();
    if(forwarding)removeProgressNotice("stage-action-"+id);
    if(activePage==="staging-page")try{await list(stageOffset,true);}
    catch(error){
      if(scope===undoScope()&&!sessionSuspended){
        field("notice").classList.add("error");
        field("status").textContent=label+" completed. Could not refresh Staging: "+error.message;
      }
    }
  }catch(error){
    if(scope!==undoScope()||sessionSuspended)return;
    if(forwarding){desk.cancelStageAdvance(id);removeProgressNotice("stage-action-"+id);}
    failed=true;feedback.hidden=false;
    progress?.remove();
    await showStageActionFailure(card,item,action,label,error,feedback,message,controls);
  }finally{
    stageActions.delete(id);
    removeProgressNotice("stage-action-"+id);
    progress?.remove();
    if(!failed)for(const c of controls)c.disabled=false;
    syncStageSelection();
  }
}
function showSourceImage(previews,selected){
  const dialog=append(document.body,"dialog","");dialog.className="image-viewer";
  dialog.setAttribute("aria-label","Image viewer");
  let index=previews.indexOf(selected);
  const frame=append(dialog,"div","");frame.className="image-viewer-frame";
  const image=append(frame,"img",""),feedback=append(frame,"p","Image preview unavailable.");
  feedback.hidden=true;feedback.setAttribute("role","status");
  image.onerror=()=>{image.hidden=true;feedback.hidden=false;};
  const navigation=append(dialog,"div","");navigation.className="image-viewer-navigation";
  navigation.hidden=previews.length<2;
  button(navigation,"Previous image",()=>move(-1),"quiet");
  const position=append(navigation,"span","");position.setAttribute("role","status");
  button(navigation,"Next image",()=>move(1),"quiet");
  function move(offset){
    index=(index+offset+previews.length)%previews.length;
    const preview=previews[index];
    image.alt=preview.alt;image.src=preview.src;
    image.hidden=false;feedback.hidden=true;
    position.textContent=(index+1)+" / "+previews.length;
  }
  if(previews.length>1)dialog.onkeydown=event=>{
    if(event.key!=="ArrowLeft"&&event.key!=="ArrowRight")return;
    event.preventDefault();move(event.key==="ArrowLeft"?-1:1);
  };
  move(0);
  dialog.addEventListener("close",()=>dialog.remove(),{once:true});
  showDashboardDialog(dialog);
}
function renderSourceImages(parent,images,label,path,load){
  if(!images.length)return;
  const gallery=append(parent,"div","");gallery.className="source-images";
  const previews=[];
  for(const [index,image] of images.entries()){
    const slot=append(gallery,"div","");slot.className="source-image";
    const source=scopedPath(path(image));
    function show(){
      slot.replaceChildren();
      const name=label+" image "+(index+1);
      const open=button(slot,"",()=>showSourceImage(previews.filter(Boolean),previews[index]),"source-image-preview");
      open.setAttribute("aria-label","Open "+name.toLowerCase());
      open.setAttribute("aria-haspopup","dialog");
      const preview=append(open,"img","");
      preview.alt=name;
      preview.loading="lazy";
      preview.decoding="async";
      preview.onerror=()=>{
        previews[index]=null;
        if(preview.isConnected)slot.textContent="Image preview unavailable.";
      };
      preview.src=source;
      previews[index]=preview;
    }
    if(!load||image.ready){show();continue;}
    const control=button(slot,"Load image",async()=>{
      control.disabled=true;
      control.textContent="Loading image…";
      message.textContent="";
      try{
        await load(image);
        if(slot.isConnected)preserveViewport(show);
      }catch(error){
        message.textContent=actionFailure("Load attachment preview",error,{subject:{title:"Image "+(index+1)}});
        control.textContent="Retry image";
        control.setAttribute("aria-label","Retry image "+(index+1));
        control.disabled=false;
      }
    },"quiet");
    control.setAttribute("aria-label","Load image "+(index+1));
    const message=append(slot,"small","");message.setAttribute("role","status");
  }
}
function showStagedImages(parent,item,output){
  const endpoint="/api/v2/staging/"+item.candidate_id+"/image";
  renderSourceImages(parent,(item.images||[]).filter(image=>image.output===output),"Staged",
    image=>endpoint+"?"+new URLSearchParams({revision:String(item.revision),image:image.id}),
    image=>call(endpoint,{revision:item.revision,image:image.id}));
}
function showActionShortcut(control,action){
  const hint=append(control,"kbd","");
  hint.className="shortcut-hint";
  hint.dataset.key="";
  hint.setAttribute("aria-hidden","true");
  desk.shortcutControl(control,action);
}
async function loadStageCard(card){
  card.state="loading";
  const panel=card.body;
  preserveViewport(()=>{
    card.footer.replaceChildren();
    panel.setAttribute("aria-busy","true");if(!panel.childNodes.length)quietText(panel,"Loading document…");
  });
  const collection=selectedCollection;
  const valid=()=>collection===selectedCollection&&card.row.isConnected&&
    stageCards.get(card.item.candidate_id)===card;
  try{
    const item=await call("/api/v2/staging/"+card.item.candidate_id);
    if(!valid())return;
    if(stageKey(item)!==stageKey(card.item)){
      card.state="stale";
      preserveViewport(()=>{panel.replaceChildren();quietText(panel,"Candidate changed. Refreshing the current list…");});
      if(activePage==="staging-page")await list(stageOffset,true);
      // The list and detail can briefly disagree. A refresh may reuse this
      // exact card when its summary has not changed yet; never leave an
      // inert stale placeholder or spin through automatic retries.
      if(valid())preserveViewport(()=>{
        card.state="error";panel.replaceChildren();
        quietText(panel,"Candidate details still differ from the current list. Retry to load the latest version.");
        button(card.footer,"Retry document",()=>{card.state="queued";void pumpStageCards();},"quiet");
      });
      return;
    }
    const tweet=preparedXArticle(item)?null:item.tweet_preview||item.reply_preview;
    const retainedArticle=tweet?.article?.available;
    preserveViewport(()=>{
    panel.replaceChildren();
    if(tweet?.article&&!tweet.article.available)quietText(panel,"X Article body unavailable. Acquire the article to retry.");
    const preview=item.outputs?.[0]?.preview;
    if(!tweet&&card.titleRow.firstElementChild.textContent==="Supplied text"&&typeof preview==="string"){
      const line=preview.trim().split(/\r?\n/,1)[0].replace(/^#{1,6}\s+/,"").trim();
      if(line){
        const chars=Array.from(line);
        const title=chars.length>100?chars.slice(0,97).join("").trimEnd()+"…":line;
        card.titleRow.firstElementChild.textContent=title;
        badge(card.titleRow,"Supplied text","neutral");
        card.row.querySelector(".stage-select input")?.setAttribute("aria-label","Select "+title);
      }
    }
    if(tweet){
      if((tweet.reply_to||tweet.is_reply)&&![...card.titleRow.querySelectorAll(".state-pill")].some(label=>label.textContent==="Reply"))
        badge(card.titleRow,"Reply","neutral");
      // Prepared non-replies use their verified rendered Markdown.
      if(retainedArticle||tweet.reply_to||tweet.is_reply||!item.outputs?.some(output=>output.preview!==undefined))
        showTweetPreview(panel,tweet,{detail:true});
    }else if(item.retrieval==="unacquired")quietText(panel,"No acquired content. Acquire it before approval.");
    if(["failed","uncertain"].includes(item.retrieval))quietText(panel,"No verified prepared content. Retry acquisition explicitly if desired.");
    showStagedImages(panel,item,null);
    });
    const base="/api/v2/staging/"+item.candidate_id;
    const artifacts=[];
    for(const [i,output] of (item.outputs||[]).entries()){
      if(!valid())return;
      if(item.outputs.length>1)append(panel,"h4",output.metadata?.title||"Document "+(i+1));
      if(output.preview!==undefined){
        const selector={revision:String(item.revision),output:String(i+1)};
        const compactReply=!!(tweet?.reply_to||tweet?.is_reply)&&item.outputs.length===1;
        if(!compactReply&&!retainedArticle){
          const section=append(panel,"div","");section.className="stage-document";
          let nodes=output.preview_nodes,truncated=output.preview_truncated;
          // Keep one reader per output. Expand the bounded initial summary
          // automatically, with at most four 64 KiB previews per review.
          if(truncated&&i<4){
            quietText(section,"Loading acquired text…");
            try{const full=await call(base+"/preview?"+new URLSearchParams(selector));nodes=full.nodes;truncated=full.truncated;}
            catch(error){if(valid())quietText(section,"Could not load the longer preview: "+error.message);}
            if(!valid())return;
          }
          preserveViewport(()=>{
            section.replaceChildren();
            const title=item.outputs.length>1?output.metadata?.title:card.titleRow.firstElementChild.textContent;
            expandableSource(section,target=>{
              const images=(item.images||[]).filter(image=>image.output===i);
              renderSourceMarkdown(target,nodes,title,index=>images[index]&&base+"/image?"+
                new URLSearchParams({revision:String(item.revision),image:images[index].id}));
              if(truncated)quietText(target,"Preview limited; download the acquired Markdown for the rest.");
            });
          });
        }
        artifacts.push({label:item.outputs.length>1?"Document "+(i+1)+" Markdown":"Acquired Markdown",url:base+"/artifact?"+new URLSearchParams({...selector,role:"markdown",name:"document.md"})});
        for(const asset of output.artifacts||[])artifacts.push({label:asset.name,url:base+"/artifact?"+new URLSearchParams({...selector,role:asset.role,name:asset.name,output:String(i+1)})});
      }
      showStagedImages(panel,item,i);
    }
    if(!valid())return;
    preserveViewport(()=>{
    const metadata=collapsible(panel,"Source details & evidence");metadata.classList.add("stage-details");
    const markdown=artifacts.filter(a=>a.label==="Acquired Markdown"||/^Document \d+ Markdown$/.test(a.label));
    if(markdown.length){
      const downloads=append(metadata,"div","");downloads.className="stage-artifacts";
      for(const a of markdown)link(downloads,"Download "+a.label,a.url,true);
    }
    detailList(metadata,[["Candidate",item.candidate_id],["Revision",item.revision],["Captured",dateStamp(item.created_at)]]);
    if(item.input){
      const input=item.input;
      detailList(metadata,[["Source",input.locator],["Profile",input.profile],["Language",input.language],
        ["Vision model",Array.isArray(input.vision_model)?input.vision_model.join(", "):input.vision_model],
        ["File",input.file?.name],["File size",input.file?.size==null?null:formatBytes(input.file.size)]]);
      if(input.tags?.length)tagList(metadata,input.tags);
      if(input.evidence?.length){
        tableRows(metadata,"Capture evidence",["Evidence","Role","Size"],input.evidence.map(a=>[a.name,a.role,a.size==null?"—":sortCell(formatBytes(a.size),a.size)]));
        if(item.tweet_preview){
          const links=append(metadata,"div","");links.className="stage-artifacts";
          for(const asset of input.evidence)link(links,"Download "+asset.name,base+"/artifact?"+
            new URLSearchParams({revision:String(item.revision),role:asset.role,name:asset.name}),true);
        }
      }
    }
    for(const note of item.capture_annotations||[]){
      if(note.confidence&&note.confidence!=="unassessed")append(metadata,"p","Human confidence: "+note.confidence);
      if(note.note)renderSourceMarkdown(metadata,note.nodes);
      if(note.rationale)append(metadata,"pre",note.rationale);
    }
    const raw=artifacts.filter(a=>a.label!=="Acquired Markdown"&&!/^Document \d+ Markdown$/.test(a.label));
    if(raw.length){
      append(metadata,"h4","Original evidence & attachments");
      const links=append(metadata,"div","");links.className="stage-artifacts";
      for(const a of raw)link(links,a.label,a.url,true);
    }
    const actions=card.footer;
    actions.inert=stageItemBusy(item.candidate_id);
    const ready=canForwardStage(item);
    const contextEligible=ready&&!item.forwarding_approved&&
      (item.output_count===1||item.outputs?.length===1||canSaveTweet(item)||retainedArticle);
    if(contextEligible||stageUserContext(item))stageContextEditor(panel,item,contextEligible);
    if(ready){
      const primary=append(actions,"div","");primary.className="stage-action-group shortcut-actions";
      const save=button(primary,"Save",()=>runStageAction(card,item,"archive_only","Save",requestId(),canSaveTweet(item)?"none":null,null),"primary");
      showActionShortcut(save,"save");
      save.title="Save to the library without initiating delivery. Existing deliveries are unaffected.";
      if(canSaveTweet(item)&&tweetHasMedia(item)){
        const media=button(primary,"Save + media",()=>runStageAction(card,item,"archive_only","Save + media",requestId(),"all",null));
        media.title="Save to the library with attachments, without initiating delivery.";
      }
      if(!item.forwarding_approved){
        const forward=button(primary,"Forward",()=>runStageAction(card,item,"deliver","Forward",requestId()));
        showActionShortcut(forward,"forward");
        forward.title="Queue for matching consumers without archiving and complete the review. Subscription filters and expiry apply.";
        const both=button(primary,"Save & forward",()=>runStageAction(card,item,"save_and_forward","Save & forward",requestId(),null,null));
        both.title="Save to the library and queue for matching consumers using the source's configured acquisition settings.";
      }
      if(item.retrieval==="ready"){
        const recheck=button(metadata,"Recheck version",()=>runStageAction(card,item,"refresh","Recheck version",requestId()),"quiet");
        recheck.title="Recheck the accepted document baseline without downloading again.";
      }
    }else if(item.state==="inbox"&&canAcquireXArticle(item)&&!awaitingAcquisition(item)&&item.retrieval!=="acquiring"){
      const action=item.retrieval==="ready"?"acquire_article":"acquire";
      button(actions,"Acquire X Article",()=>runStageAction(card,item,action,"Acquire X Article",requestId()),"primary");
    }else if(item.state==="inbox"&&!awaitingAcquisition(item)&&["unacquired","failed","uncertain"].includes(item.retrieval)){
      const label=item.retrieval==="unacquired"?"Acquire content":"Retry acquisition";
      button(actions,label,()=>runStageAction(card,item,"acquire",label,requestId()),"primary");
    }else if(item.state==="filtered"){
      const primary=append(actions,"div","");primary.className="stage-action-group shortcut-actions";
      const restore=button(primary,"Restore to inbox",()=>runStageAction(card,item,"restore","Restore to inbox",requestId()),"primary");
      showActionShortcut(restore,"restoreInbox");
    }
    if(["inbox","filtered"].includes(item.state)&&!awaitingAcquisition(item)){
      const secondary=append(actions,"div","");secondary.className="stage-action-group stage-action-secondary shortcut-actions";
      if(item.state==="inbox"){
        const aside=button(secondary,"Set aside",()=>runStageAction(card,item,"filter","Set aside",requestId()));
        showActionShortcut(aside,"setAside");
        aside.title="Keep privately in Staging → Set aside. Restore to Inbox later.";
      }
      const discard=button(item.state==="filtered"?secondary:metadata,"Discard",()=>runStageAction(card,item,"discard","Discard",requestId()),"danger");
      if(item.state==="filtered")showActionShortcut(discard,"setAside");
    }
    card.state="loaded";desk.ready(card.row);
    });
    queueReplyContext(card,item);
  }catch(error){
    if(valid())preserveViewport(()=>{
      card.state="error";panel.replaceChildren();card.footer.replaceChildren();
      quietText(panel,error.message);
      button(card.footer,"Retry document",()=>{card.state="queued";void pumpStageCards();},"quiet");
    });
  }finally{panel.removeAttribute("aria-busy");}
}
function updateBulk(){return preserveViewport(()=>updateBulkContent());}
function updateBulkContent(){
  const box=field("bulk");box.replaceChildren(...stageBatchProgress.values());
  box.hidden=!selectedStage.size&&!stageBatchProgress.size;
  if(!selectedStage.size)return;
  append(box,"strong",selectedStage.size+" selected");
  const items=[...selectedStage.values()];
  const reassess=stageView==="inbox"?items.filter(i=>i.reclassifiable):[];
  for(const [label,action,eligible,media] of [
    ["Save selected","archive_only",items.every(canForwardStage)],
    ["Save selected + media","archive_only",items.every(canSaveTweet)&&items.some(tweetHasMedia),"all"],
    ["Forward selected","deliver",items.every(i=>canForwardStage(i)&&!i.forwarding_approved)],
    ["Save & forward selected","save_and_forward",items.every(canForwardStage)&&items.every(i=>!i.forwarding_approved)],
    ["Acquire selected","acquire",items.every(i=>i.state==="inbox"&&i.retrieval==="unacquired"&&!i.tweet_preview&&!i.input?.vision_model&&!awaitingAcquisition(i))],
    ["Reclassify selected","reclassify",reassess.length>0],
    ["Set aside selected","filter",items.every(i=>i.state==="inbox")],
    ["Restore selected","restore",items.every(i=>i.state==="filtered")],
    ["Discard selected","discard",true]]){
    if(!eligible)continue;
    if(action==="reclassify"){
      const retry=button(box,label,()=>{
        if(stageClassification||stageClassificationSaving||!contextAllowsAction(action,reassess))return;
        const selected=reassess.map(({candidate_id,revision})=>({candidate_id,revision}));
        return submitStageClassification(stageClassificationPath,{request_id:requestId(),reclassify:true,selected});
      },"quiet");
      retry.disabled=!!stageClassification||stageClassificationSaving||stageSelecting||stageListBusy||!reassess.every(selectableStage);
      retry.title="Run the classifier again on checked items using current settings and budgets. A confident rejection can set aside a previously reviewed item. Source rules still govern saves and forwarding.";
      if(reassess.length<items.length)append(retry,"span",formatNumber(reassess.length)).className="nav-count";
      continue;
    }
    button(box,label,async()=>{
      if(items.some(i=>stageItemBusy(i.candidate_id))||!contextAllowsAction(action,items))return;
      if(action==="discard"){queueStageDiscard(items);return;}
      const contextNotes=new Map(items.map(item=>[contextDraftKey(item),forwardingAction(action,item)?stageUserContext(item):null]));
      const contextControls=items.flatMap(item=>[...(stageCards.get(item.candidate_id)?.row.querySelectorAll(
        ".stage-user-context button,.stage-user-context textarea")||[])]);
      for(const control of contextControls)control.disabled=true;
      stageBatchCount++;
      for(const item of items){stageActions.add(item.candidate_id);selectedStage.delete(item.candidate_id);}
      const forwarding=action==="deliver"||action==="save_and_forward";
      const progress=forwarding?null:meter(box,label,0,items.length);
      const progressId="stage-batch-"+requestId();
      if(progress)stageBatchProgress.set(progressId,progress);
      syncStageSelection();
      progressNotice(progressId,label,{total:items.length,stageForward:forwarding});
      let errors=0,completed=0,firstError="";
      const saved=[];
      try{
        for(const item of items){
          try{
            const key=contextDraftKey(item);
            const receipt=await reviewAction(item,action,false,requestId(),media||(action==="archive_only"&&canSaveTweet(item)?"none":null),null,
              contextNotes.get(key));
            if(action==="archive_only"){
              if(receipt.status!=="promoted")throw Error("Save not confirmed");
              saved.push(...(receipt.outputs||[]));
            }else if(action==="deliver")forwardingMessage(receipt);
            else if(action==="save_and_forward"){
              forwardingMessage(receipt);saved.push(...(receipt.outputs||[]));
            }
            stageContextDrafts.delete(key);
            completed++;
          }catch(error){errors++;if(!firstError)firstError=error.message;}
          if(progress)updateMeter(progress,completed+errors,items.length);
          progressNotice(progressId,label,{value:completed+errors,total:items.length,
            detail:errors?formatNumber(errors)+" require review":"",stageForward:forwarding});
        }
        if(activePage==="staging-page")await list();
        const message=completed+(action==="filter"?" moved to Set aside. Restore from the Set aside tab.":action==="restore"?" restored to Inbox.":action==="deliver"?
          " approved for forwarding.":action==="archive_only"?" saved to library.":action==="save_and_forward"?" saved and approved for forwarding.":" completed")+(errors?" · "+errors+" require review":"");
        if(!errors){
          if(saved.length)desk.saved(message,saved);else announce(message);
        }else if(saved.length)savedNotice(message,saved);
        else field("status").textContent=message;
        if(errors){
          field("notice").classList.add("error");
          append(field("status"),"span"," · "+firstError+" ");
          button(field("status"),"Inspect operations",()=>showPage("operations-page"),"quiet");
        }
      }finally{
        stageBatchCount--;
        for(const item of items)stageActions.delete(item.candidate_id);
        stageBatchProgress.delete(progressId);
        progress?.remove();removeProgressNotice(progressId);
        for(const control of contextControls)control.disabled=false;
        syncStageSelection();
      }
    },action==="archive_only"?"primary":action==="discard"?"danger":action==="filter"?"":"quiet")
      .disabled=items.some(i=>stageItemBusy(i.candidate_id));
  }
}
field("filters").onsubmit=report(async()=>{
  const applied=commitQueue("stage");if(!applied)return;
  stageApplied=applied;
  clearStageSelection();rememberNavigation();await list();
});
function resetStageFilters(){
  stageApplied={query:"",author:"",kind:"",tag:""};stageSort="newest";
  for(const id of ["classifier-audit-days","classifier-audit-outcome"])field(id).selectedIndex=0;
  restoreQueueSearch("stage",stageApplied);
  field("stage-sort").value=stageSort;
  setMonitoredScope("stage",null);clearStageSelection();
}
field("stage-clear-filters").onclick=report(async()=>{
  field("stage-keyword").focus({preventScroll:true});
  resetStageFilters();desk.rememberOrder("stage");rememberNavigation();await list();
});
field("stage-sort").onchange=report(async()=>{
  const value=field("stage-sort").value;
  queueControl("stage","sort",value==="newest"?"":value);
});
field("stage-select-all").onchange=report(()=>{
  if(field("stage-select-all").checked)return selectAllStage();
  clearStageSelection();
});
field("stage-clear-selection").onclick=()=>{
  clearStageSelection();field("stage-select-all").focus({preventScroll:true});
};
field("stage-classify").onclick=report(()=>classifyInbox(false));
field("stage-reclassify").onclick=report(()=>classifyInbox(true));
field("stage-run-results").onclick=report(()=>showClassificationResults());
function stageClassificationFilters(){
  return {...stageApplied,sort:stageSort,monitored_source:stageSourceScope?.id||""};
}
function syncStageClassification(){
  const action=field("stage-classify"),run=stageClassification;
  const matching=!!run&&stageView==="inbox";
  const phase=matching?run.phase:null;
  const reclassify=field("stage-reclassify");
  const showReclassify=stageView==="inbox"&&!matching&&stageReclassifiable>0;
  if(reclassify.hidden===showReclassify)preserveViewport(()=>{reclassify.hidden=!showReclassify;});
  reclassify.disabled=!showReclassify||stageListBusy||stageClassificationSaving;
  reclassify.title="Run the classifier again on matching Inbox items using current settings and budgets. Automatic rules can save or forward items.";
  const available=Number.isSafeInteger(stageUnclassified)&&stageUnclassified>0;
  const hidden=stageView!=="inbox"||!matching&&!available;
  action.disabled=stageClassificationSaving||phase==="pausing"||(!phase||phase==="paused")&&stageListBusy||
    !matching&&!available;
  const label=phase==="paused"?"Resume reclassification":phase==="pausing"?"Pausing…":
    phase?"Pause reclassification":"Classify unclassified";
  const count=!phase&&available?formatNumber(stageUnclassified):"";
  if(action.hidden!==hidden||action.dataset.label!==label||action.dataset.count!==count)preserveViewport(()=>{
    action.hidden=hidden;
    action.dataset.label=label;action.dataset.count=count;action.replaceChildren(document.createTextNode(label));
    if(count){const badge=append(action,"span",count);badge.className="nav-count";}
  });
  action.title=phase==="paused"?"Resume the remaining snapshot of matching Inbox items.":phase?
    "Pause after the current batch finishes; a paid inference is not interrupted.":
    "Retry classification of matching unclassified Inbox items with current admission policy and budgets.";
  const host=field("stage-classification-progress");
  if(!matching){
    if(!host.hidden)preserveViewport(()=>{host.hidden=true;host.replaceChildren();});
    return;
  }
  if(host.hidden||!host.querySelector(".meter")){
    preserveViewport(()=>{
      host.hidden=false;host.replaceChildren();
      const row=meter(host,"Reclassification",0,null,"Finding matching Inbox items…");
      row.querySelector(".meter-heading strong").setAttribute("role","status");
      button(host,"End reclassification",()=>changeStageClassification("end"),"quiet").hidden=true;
    });
  }
  const row=host.querySelector(".meter");
  row.querySelector(".meter-heading span").textContent=run.selected?"Reclassification · selected items":
    Object.entries(stageClassificationFilters()).every(([key,value])=>run.filters?.[key]===value)?
    "Reclassification":"Reclassification · original filters";
  const text=formatNumber(run.processed)+" / "+formatNumber(run.total)+" processed · "+
    formatNumber(run.classified)+" classified"+(run.skipped?" · "+formatNumber(run.skipped)+" skipped":"")+
    (phase==="paused"?" · Paused":phase==="pausing"?" · Pausing after current batch":"");
  updateMeter(row,run.processed,run.total,text);
  const end=host.querySelector("button");
  if(end.hidden!==(phase!=="paused"))preserveViewport(()=>{end.hidden=phase!=="paused";});
  end.disabled=stageClassificationSaving;
}
const stageClassificationPath="/api/v2/staging/classification";
const classificationActions={promoted:"Saved",filtered:"Set aside",transient:"Approved for forwarding",
  forwarded_review:"Approved for forwarding · archival review in Inbox",staged:"Left in review",skipped:"Skipped"};
function classificationReason(item){
  if(item.reason)return admissionReason(item.reason);
  const {policy,effective}=item.current||{};
  if(!policy||!effective)return "";
  if(effective.relevance.label==="irrelevant")return "The item was classified as irrelevant.";
  if(effective.relevance.label==="uncertain")return "Relevance was uncertain.";
  if(item.action==="promoted")return policy.archive==="all_relevant"?
    "The source archives all relevant items.":"The item was relevant and had lasting archival value.";
  if(item.action==="forwarded_review")return "The item was relevant but archival value was uncertain.";
  if(item.action==="staged")return "Archival value was uncertain.";
  const archive=policy.archive==="none"?"Archiving was disabled":"The item had no lasting archival value";
  return archive+(item.action==="filtered"?" and forwarding was disabled.":". The item was relevant for forwarding.");
}
// Keep the historical card in place during the same undo window as the audit.
// The global undo toolbar is outside the modal and therefore inert.
function syncResultUndo(row){
  const controls=row.querySelector(".audit-correction-actions");
  if(!controls)return;
  const action=[...undoActions.values()].find(a=>a.scope===undoScope()&&a.keys.includes(row.dataset.resultAudit));
  controls.hidden=!!action;
  let pending=row.querySelector(".result-undo");
  if(!action){pending?.remove();return;}
  if(!pending){
    pending=append(row,"footer","");pending.className="stage-card-actions result-undo";
    quietText(pending,action.row.getAttribute("aria-label"));
    button(pending,"Undo",()=>action.row.querySelector("button").click(),"quiet");
  }
  pending.querySelector("button").disabled=action.submitted;
}
function classificationResultCard(parent,item){
  const row=append(parent,"section","");row.className="stage-card";
  const head=append(row,"div","");head.className="stage-card-header no-selection";
  const main=append(head,"div","");main.className="stage-card-heading";
  const title=assessmentTitle(item),tweet=item.tweet_preview;
  const group=sourceTitle(main,title,tweet&&(tweet.reply_to||tweet.is_reply)?["Reply"]:[]);
  if(!item.audit||item.action==="staged")
    badge(group,classificationActions[item.action],item.action==="promoted"?"good":"neutral");
  const reason=classificationReason(item);
  if(reason)quietText(main,reason);
  assessmentSource(row,item,title);
  if(item.previous)renderAdmissionAssessment(row,item.previous,"Previous assessment");
  if(item.current?.proposed)renderAdmissionAssessment(row,item.current,item.reused?"Reused assessment":"New assessment");
  else if(item.action!=="skipped"&&!item.current?.reason)quietText(row,"Assessment no longer available.");
  if(item.audit){
    row.dataset.resultAudit=auditKey(item.audit);
    const badges=append(group,"span","");badges.className="result-delivery";
    row.updateReceipt=audit=>{
      row.auditItem=audit;
      badges.replaceChildren();auditBadges(badges,audit,true);
      for(const control of row.querySelectorAll(":scope > footer, :scope > [role=alert]"))control.remove();
      auditControls(row,audit,title);
      syncResultUndo(row);
    };
    row.updateReceipt(item.audit);
  }
}
function showClassificationResults(preferredId){
  const scope=undoScope(),dialog=append(document.body,"dialog","");
  dialog.className="dashboard-dialog-wide";dialog.id="classification-results";
  dialog.setAttribute("aria-labelledby","classification-results-heading");
  const header=append(dialog,"div","");header.className="classification-heading";
  append(header,"h3","Reclassification results").id="classification-results-heading";
  const position=append(header,"span","");position.className="classification-position";
  const toolbar=append(dialog,"div","");toolbar.className="toolbar";toolbar.hidden=true;
  const picker=append(append(toolbar,"label","Run "),"select","");
  picker.setAttribute("aria-label","Run");
  const select=append(append(toolbar,"label","Outcome "),"select","");
  select.setAttribute("aria-label","Outcome");
  const list=append(dialog,"div","");list.className="classification-results-list";list.tabIndex=0;
  const info=quietText(list,""),settings=quietText(list,"");
  const rows=append(list,"div","");rows.className="rows staging-rows";
  const status=quietText(list,"");status.setAttribute("role","status");
  let epoch=0,next=0,runs=[],total=null;
  const retry=button(list,"Retry",()=>load(next),"quiet");retry.hidden=true;
  const observer=new IntersectionObserver(entries=>{
    if(entries.some(e=>e.isIntersecting)&&next!==null)void load(next);
  },{root:list,rootMargin:"240px"});
  function updatePosition(){
    if(total===null){position.textContent="";return;}
    // Find the first visible card without measuring every page on each scroll.
    const cards=rows.children,top=list.getBoundingClientRect().top;
    let low=0,high=cards.length;
    while(low<high){
      const mid=Math.floor((low+high)/2);
      if(cards[mid].getBoundingClientRect().bottom<=top)low=mid+1;
      else high=mid;
    }
    const atEnd=list.scrollTop>0&&list.scrollTop+list.clientHeight>=list.scrollHeight-1;
    const index=atEnd?cards.length:Math.min(cards.length,low+1);
    const count=formatNumber(index)+" / "+formatNumber(total);
    if(position.textContent!==count)position.textContent=count;
  }
  list.addEventListener("scroll",updatePosition);
  const resize=new ResizeObserver(updatePosition);
  resize.observe(list);resize.observe(rows);
  function chooseRun(){
    const index=picker.selectedIndex,run=runs[index],criteria=run.criteria;
    const previous=runs[index+1]?.criteria;
    const changes=[];
    if(previous&&previous.system!==criteria.system)changes.push("System prompt changed");
    if(previous&&previous.collection!==criteria.collection)changes.push("Collection criteria changed");
    const thresholds=criteria.thresholds;
    const percent=n=>n.toLocaleString(undefined,{style:"percent",maximumFractionDigits:4});
    settings.textContent=[criteria.model,"Settings revision "+criteria.revision,
      "Relevant ≥ "+percent(thresholds.relevance_positive),"Irrelevant ≥ "+percent(thresholds.relevance_negative),
      ...changes].join(" · ");
    const action=select.value;
    select.replaceChildren(new Option("All outcomes ("+formatNumber(run.processed)+")","all"));
    const outcomes=[];
    for(const [key,count] of Object.entries({...run.dispositions,skipped:run.skipped})){
      if(!count)continue;
      const label=classificationActions[key]+" ("+formatNumber(count)+")";
      select.append(new Option(label,key,false,key===action));
      outcomes.push(label);
    }
    info.textContent=[humanLabel(run.phase),formatNumber(run.processed)+" of "+formatNumber(run.total)+" processed",
      ...outcomes].join(" · ");
  }
  async function load(offset){
    const request=++epoch;
    observer.disconnect();next=null;retry.hidden=true;
    if(!offset){rows.replaceChildren();list.scrollTop=0;total=null;updatePosition();}
    status.textContent="Loading results…";
    try{
      if(!runs.length){
        const history=await call(stageClassificationPath+"/results");
        if(request!==epoch||!dialog.open||scope!==undoScope())return;
        runs=history.runs;
        if(preferredId&&!runs.some(run=>run.id===preferredId)){
          status.textContent="This run is no longer available. Open Reclassification results to see recent runs.";
          return;
        }
        if(!runs.length){
          status.textContent="No results yet. Completed batches will appear here after you classify or reclassify Inbox items.";
          return;
        }
        const timestamp=new Intl.DateTimeFormat(undefined,{dateStyle:"short",timeStyle:"medium",hourCycle:"h23"});
        for(const run of runs){
          const mode=run.selected?"Selected":run.reclassify?"Inbox":"Unclassified";
          const label=timestamp.format(new Date(run.started_at))+" · "+mode;
          picker.append(new Option(label,run.id,false,run.id===preferredId));
        }
        toolbar.hidden=false;
        chooseRun();
      }
      const params=new URLSearchParams({run_id:picker.value,offset,action:select.value});
      const page=await call(stageClassificationPath+"/results?"+params);
      if(request!==epoch||!dialog.open||scope!==undoScope())return;
      for(const item of page.items)classificationResultCard(rows,item);
      next=page.next_offset;total=page.total;
      status.textContent=next===null?"":formatNumber(rows.childElementCount)+" of "+formatNumber(page.total);
      updatePosition();
      if(next!==null)observer.observe(status);
    }catch(error){
      if(request!==epoch||!dialog.open||scope!==undoScope())return;
      status.textContent="Could not load classification results. "+error.message;
      next=offset;retry.hidden=false;
    }
  }
  picker.onchange=()=>{chooseRun();void load(0);};
  select.onchange=()=>load(0);
  dialog.addEventListener("close",()=>{epoch++;observer.disconnect();resize.disconnect();dialog.remove();},{once:true});
  showDashboardDialog(dialog);void load(0);
}
function stageClassificationSummary(run){
  if(!run.total)return run.reclassify?"No previously classified matching Inbox items are available for reclassification.":"No unclassified matching Inbox items.";
  const prefix=run.phase==="paused"?"Reclassification paused · "+run.processed+" / "+run.total+" processed. ":
    run.phase==="ended"?"Reclassification ended. ":run.phase==="failed"?"Inbox classification did not finish. ":"";
  return prefix+run.classified+" classified · "+run.skipped+" skipped."+(run.error?" "+run.error:"")+
    Object.entries(run.reasons).map(([reason,count])=>" · "+admissionReason(reason)+" ("+formatNumber(count)+")").join("")+
    Object.entries(run.dispositions).map(([state,count])=>" · "+(classificationActions[state]||humanLabel(state))+": "+count).join("");
}
async function receiveStageClassification(run){
  const scope=undoScope(),previous=stageClassificationResult;
  if((!run||progressNotices.has("reclassification"))&&
     previous?.id===run?.id&&previous?.phase===run?.phase&&previous?.processed===run?.processed&&
     previous?.active.join()===run?.active.join())return;
  stageClassificationResult=run;
  stageClassification=run&&["running","pausing","paused"].includes(run.phase)?{...run,active:new Set(run.active)}:null;
  if(previous?.id!==run?.id)removeProgressNotice("reclassification");
  syncStageSelection();
  if(!run)return;
  const settled=!stageClassification||run.phase==="paused";
  const changed=previous?.id!==run.id||previous.phase!==run.phase;
  const summary=settled?stageClassificationSummary(run):run.phase==="pausing"?"Pausing after this batch":
    formatNumber(run.classified)+" classified"+(run.skipped?" · "+formatNumber(run.skipped)+" skipped":"");
  const at=settled&&run.phase_at||run.started_at;
  const timeLabel=run.phase_at&&settled?humanLabel(run.phase):"Started";
  progressNotice("reclassification","Reclassification",{value:run.processed,total:run.total,scope,at,timeLabel,
    state:run.phase==="pausing"?"running":run.phase,detail:summary});
  let notice;
  if(settled&&changed&&activePage==="staging-page"){
    const status=field("status");
    status.replaceChildren();
    if(run.processed){
      notice=button(status,summary,()=>{
        if(scope===undoScope()&&!sessionSuspended)showClassificationResults(run.id);
      },"notice-link");
      notice.title="Open reclassification results";
    }else notice=append(status,"span",summary);
    if(at){notice.dataset.noticeAt=at;notice.dataset.noticeLabel=timeLabel;}
  }
  if(previous?.id!==run.id||previous.processed!==run.processed||settled&&changed){
    const counts=await refreshNavigationCounts(true);
    if(notice?.isConnected&&scope===undoScope()&&activePage==="staging-page"&&Number.isSafeInteger(counts?.staging))
      notice.textContent=summary+" · Inbox remaining (unfiltered): "+formatNumber(counts.staging);
  }
}
async function refreshStageClassification(){
  if(!selectedCollection||sessionSuspended||document.hidden||stageClassificationChecking||stageClassificationSaving)return;
  const scope=undoScope(),request=++stageClassificationRequest;
  stageClassificationChecking=true;
  try{
    const {run}=await call(stageClassificationPath);
    if(scope===undoScope()&&request===stageClassificationRequest&&!sessionSuspended)
      await receiveStageClassification(run);
  }catch{/* Keep the last confirmed progress and retry on the next status check. */}
  finally{stageClassificationChecking=false;}
}
async function submitStageClassification(path,body){
  if(stageClassificationSaving)return;
  const scope=undoScope();
  stageClassificationRequest++;stageClassificationSaving=true;syncStageSelection();
  try{
    const {run}=await call(path,body);
    if(scope===undoScope()&&!sessionSuspended){
      for(const {candidate_id,revision} of body.selected||[]){
        if(selectedStage.get(candidate_id)?.revision===revision)selectedStage.delete(candidate_id);
      }
      await receiveStageClassification(run);
    }
  }finally{stageClassificationSaving=false;syncStageSelection();}
}
function changeStageClassification(action){
  if(stageClassification)return submitStageClassification(stageClassificationPath+"/actions",{run_id:stageClassification.id,action});
}
function classifyInbox(reclassify){
  if(stageClassificationSaving||stageView!=="inbox")return;
  const phase=stageClassification?.phase;
  if(phase==="running")return changeStageClassification("pause");
  if(phase==="pausing"||stageListBusy)return;
  if(phase==="paused")return changeStageClassification("resume");
  if(!(reclassify?stageReclassifiable>0:stageUnclassified>0))return;
  const exclude=new Set(stageActions);
  for(const action of undoActions.values())if(action.scope===undoScope())
    for(const key of action.keys)if(key.startsWith("stage:"))exclude.add(key.slice(6));
  return submitStageClassification(stageClassificationPath,{request_id:requestId(),reclassify,
    filters:stageClassificationFilters(),exclude:[...exclude]});
}
for(const tab of document.querySelectorAll("[data-stage-view]"))tab.onclick=report(()=>visitDashboardView(async()=>{
  setStageView(tab.dataset.stageView);await list();
}));
field("classifier-audit-days").onchange=event=>{
  const days=event.target.value;
  queueControl("stage","period",days==="1"?"":days?days+"d":"all");
};
field("classifier-audit-outcome").onchange=event=>{
  const outcome=event.target.value;
  queueControl("stage","outcome",outcome==="all"?"":outcome);
};
setInterval(async()=>{
  if(activePage!=="staging-page"||!stagePending||stageListBusy||stageSelecting||document.hidden||sessionSuspended)return;
  try{await list(stageOffset,true);}catch{/* Keep the last committed view; Refresh remains available. */}
},1500);

// Lazy, inline source disclosure; never inject HTML or nest a scrolling reader.
function contentDisclosure(parent,label,path,initial=null){
  const block=append(parent,"div","");block.className="content-disclosure";
  const toggle=button(block,label,async()=>{
    const open=content.hidden;
    content.hidden=!open;toggle.setAttribute("aria-expanded",String(open));
    toggle.textContent=open?"Hide content":label;
    const generation=++revision;
    if(!open){content.replaceChildren();content.removeAttribute("aria-busy");return;}
    content.replaceChildren();quietText(content,"Loading document…");content.setAttribute("aria-busy","true");
    try{
      const value=await call(path);
      if(generation!==revision||!content.isConnected)return;
      content.replaceChildren();renderSourceMarkdown(content,value.nodes);
      if(value.body_truncated??value.truncated)quietText(content,"Preview limited to 64 KiB. Download the Markdown for the rest.");
    }catch(error){
      if(generation!==revision||!content.isConnected)return;
      content.replaceChildren();quietText(content,error.message+" Close and reopen to retry.");
    }finally{if(generation===revision)content.removeAttribute("aria-busy");}
  },"quiet");
  toggle.classList.add("disclosure-trigger");toggle.setAttribute("aria-expanded","false");
  const content=append(block,"div","");content.hidden=true;let revision=0;
  if(initial){
    content.hidden=false;toggle.textContent="Hide content";toggle.setAttribute("aria-expanded","true");
    try{
      renderSourceMarkdown(content,initial.nodes);
      if(initial.truncated)quietText(content,"Preview limited to 64 KiB. Download the Markdown for the rest.");
    }catch(error){
      content.replaceChildren();quietText(content,error.message+" Close and reopen to retry.");
    }
  }
  return block;
}
const MAX_LIBRARY_SELECTION=100;
const librarySelection=new Map();
const libraryForwarding=new Set();
let libraryForwardNotice="";
let libraryRows=[],libraryLoadEpoch=0,libraryLoading=false,libraryBatchBusy=false,libraryFilterSignature="";
let libraryApplied=null,libraryPaginationFailed=false,libraryRefreshInFlight=false;
let librarySearch={query:"",author:"",tag:"",kind:"",website:"",since:"",until:"",origin:"all"};
function closeLibraryAction(){
  const dialog=field("library-action-dialog");
  if(dialog?.open)dialog.close();
}
field("library-action-dialog").addEventListener("cancel",event=>{
  if(libraryBatchBusy)event.preventDefault();
});
function libraryAction(title,sourceTitle){
  const dialog=field("library-action-dialog");dialog.replaceChildren();
  append(dialog,"h3",title).id="library-action-title";
  quietText(dialog,sourceTitle);
  return dialog;
}
async function commitLibraryAction(path,body,message,undoMetadata){
  const dialog=field("library-action-dialog");
  if(!dialog.open||librarySelectionLocked())return;
  const controls=[...dialog.querySelectorAll("button,input,textarea")];
  const feedback=dialog.querySelector(".library-action-feedback");
  libraryBatchBusy=true;syncLibrarySelection();
  for(const control of controls)control.disabled=true;
  feedback.textContent="Applying…";
  let receipt;
  try{receipt=await call(path,body);}
  catch(error){
    feedback.textContent=actionFailure(dialog.querySelector("h2,h3")?.textContent||"Update selected documents",error,{area:"Library"});
    return;
  }finally{
    libraryBatchBusy=false;syncLibrarySelection();
    for(const control of controls)control.disabled=false;
  }
  dialog.close();await library();announce(message);
  if(undoMetadata&&receipt?.version_id&&receipt.version_id!==body.version_id){
    queueRequest(message,[],path,{...undoMetadata,version_id:receipt.version_id,request_id:requestId()},
      "library-page","Previous metadata restored.",{undo:true});
  }
}
function librarySelectionLocked(){
  return libraryLoading||libraryBatchBusy||libraryTagBranches.size>0;
}
function syncLibrarySelection(){return preserveViewport(()=>syncLibrarySelectionContent());}
function syncLibrarySelectionContent(){
  const locked=librarySelectionLocked(),n=librarySelection.size;
  syncUndoRows();
  const visible=libraryRows.filter(row=>!undoPending("library:"+row.source_id));
  const selectedHere=visible.filter(row=>librarySelection.has(row.source_id)).length;
  const all=visible.length>0&&selectedHere===visible.length;
  const canSelect=!libraryTagBranches.size&&activeLibraryTab!=="withdrawn";
  field("library-selection").hidden=!canSelect||!visible.length;
  field("library-bulk").hidden=!canSelect||!n;
  const master=field("library-select-page");
  master.checked=all;master.indeterminate=selectedHere>0&&!all;
  master.disabled=locked||!visible.length;
  field("library-selected-count").textContent=n+" selected"+(n>selectedHere?" ("+(n-selectedHere)+" on other pages)":"");
  field("library-clear-selection").disabled=locked||!n;
  field("library-delete-selected").disabled=locked||!n;
  field("library-reindex-selected").disabled=locked||!n;
  field("library-forward-selected").disabled=locked||!n;
  for(const box of field("library-results").querySelectorAll(".library-select input")){
    box.checked=librarySelection.has(box.dataset.source);
    box.disabled=locked;
    box.closest("section").classList.toggle("library-selected",box.checked);
  }
  for(const control of field("library-results").querySelectorAll(".library-card-action"))control.disabled=locked;
  syncLibraryForwarding();
  for(const el of field("library-filters").querySelectorAll("input,select,button"))el.disabled=libraryBatchBusy;
  const tagLocked=libraryBatchBusy;
  field("library-tag-controls").disabled=tagLocked;
  field("library-tag-tree-controls").disabled=tagLocked;
  for(const b of document.querySelectorAll("[data-library-tab]"))b.disabled=libraryBatchBusy;
  syncTagBranchSelection();
  if(!locked)requestAnimationFrame(maybeLoadMoreLibrary);
}
function clearLibrarySelection(){
  queueRanges.library.reset();
  librarySelection.clear();syncLibrarySelection();
}
function setLibrarySelected(rows,checked){
  if(librarySelectionLocked())return;
  const available=rows.filter(row=>!undoPending("library:"+row.source_id));
  if(checked&&librarySelection.size+available.filter(row=>!librarySelection.has(row.source_id)).length>MAX_LIBRARY_SELECTION){
    syncLibrarySelection();throw Error("Select at most "+MAX_LIBRARY_SELECTION+" documents per batch.");
  }
  for(const row of available){
    if(checked)librarySelection.set(row.source_id,{source_id:row.source_id,version_id:row.version_id,title:row.metadata.title});
    else librarySelection.delete(row.source_id);
  }
  syncLibrarySelection();
}
function libraryForwardingKey(scope,item){
  return scope+"|"+item.source_id;
}
function syncLibraryForwarding(){
  const scope=undoScope();
  const pending=item=>libraryForwarding.has(libraryForwardingKey(scope,item));
  const bulk=field("library-forward-selected");
  const bulkPending=[...librarySelection.values()].some(pending);
  const label=bulkPending?"Forwarding…":"Forward selected";
  if(bulk.textContent!==label)bulk.textContent=label;
  bulk.setAttribute("aria-busy",String(bulkPending));
  for(const card of field("library-results").querySelectorAll(".library-card")){
    const status=card.querySelector(".library-forward-status");
    if(!status)continue;
    const busy=pending(card.documentItem);
    card.querySelector('[data-desk-shortcut="forward"]').setAttribute("aria-busy",String(busy));
    showLibraryForwardStatus(status,busy?"forwarding":card.documentItem.forwarding_state);
  }
}
async function forwardLibrary(items){
  const scope=undoScope();
  const keys=items.map(item=>libraryForwardingKey(scope,item));
  if(librarySelectionLocked()||!items.length||keys.some(key=>libraryForwarding.has(key))||
      items.some(item=>undoPending("library:"+item.source_id)))return;
  const notice=field("status");
  if(libraryForwardNotice&&notice.textContent===libraryForwardNotice)notice.textContent="";
  libraryForwardNotice="";
  for(const key of keys)libraryForwarding.add(key);
  try{
    preserveViewport(syncLibraryForwarding);
    const receipt=await call("/api/v2/library/forward",{
      items:items.map(({source_id,version_id})=>({source_id,version_id}))});
    if(scope!==undoScope()||sessionSuspended)return;
    const pending=receipt.queued+(receipt.already_pending||0),waiting=receipt.waiting_for_consumer;
    const message=[receipt.queued?formatNumber(receipt.queued)+" queued for delivery":"",
      receipt.already_pending?formatNumber(receipt.already_pending)+" already pending":"",
      receipt.already_delivered?formatNumber(receipt.already_delivered)+" already delivered":"",
      receipt.expired+receipt.already_expired?formatNumber(receipt.expired+receipt.already_expired)+" past the feed’s delivery window":"",
      receipt.already_cancelled?formatNumber(receipt.already_cancelled)+" cancelled":""].filter(Boolean).join(" · ");
    if(activePage==="library-page"){
      const versions=new Map(items.map(item=>[item.source_id,item.version_id]));
      for(const card of field("library-results").querySelectorAll(".library-card")){
        const row=card.documentItem,state=receipt.forwarding_states?.[row.source_id];
        if(!state||versions.get(row.source_id)!==row.version_id)continue;
        row.forwarding_state=state;
      }
    }
    const waitingMessage=waiting?formatNumber(waiting)+" held in Consumers → Waiting for consumer.":"";
    const resultMessage=message?message+".":"";
    const auditMessage=pending?resultMessage+" Awaiting consumer acknowledgment. See Consumers → Delivery audit.":resultMessage;
    const summary=[auditMessage,waitingMessage].filter(Boolean).join(" ")||"No matching feeds for a new delivery.";
    if(activePage==="library-page"||pending||waiting){
      notice.replaceChildren();
      if(pending&&waiting){
        button(notice,auditMessage,()=>openConsumerDelivery("consumer-audit"),"notice-link");
        button(notice,waitingMessage,()=>openConsumerDelivery("consumer-waiting"),"notice-link");
      }else if(pending||waiting){
        button(notice,summary,()=>openConsumerDelivery(pending?"consumer-audit":"consumer-waiting"),"notice-link");
      }else notice.textContent=summary;
      libraryForwardNotice=notice.textContent;
    }else{
      announce(summary);
    }
  }catch(error){
    if(scope===undoScope()&&!sessionSuspended)throw error;
  }finally{
    for(const key of keys)libraryForwarding.delete(key);
    if(scope===undoScope()&&!sessionSuspended)preserveViewport(syncLibraryForwarding);
  }
}
field("library-forward-selected").onclick=report(()=>forwardLibrary([...librarySelection.values()]));
field("library-select-page").onchange=report(()=>{
  queueRanges.library.reset();
  setLibrarySelected(libraryRows,field("library-select-page").checked);
});
field("library-clear-selection").onclick=report(()=>{
  clearLibrarySelection();field("library-select-page").focus({preventScroll:true});
});
function libraryBatchInput(selection){
  return {items:selection.map(({source_id,version_id})=>({source_id,version_id}))};
}
async function previewLibraryBatch(){
  if(librarySelectionLocked()||!librarySelection.size)return;
  const selection=[...librarySelection.values()],collection=selectedCollection;
  const route=scopedPath("/api/v2/library/batch-delete");
  libraryBatchBusy=true;syncLibrarySelection();
  let plan;
  try{plan=await call("/api/v2/library/batch-delete-plan",libraryBatchInput(selection));}
  finally{libraryBatchBusy=false;syncLibrarySelection();}
  if(collection!==selectedCollection||activePage!=="library-page")return;
  if(!plan.can_delete)throw Error("Deletion blocked: "+[...plan.blockers,...plan.items.flatMap(i=>i.blockers||[])].join("; "));
  queuePendingAction("Deleting "+selection.length+" documents",selection.map(i=>"library:"+i.source_id),"batch_delete",
    {path:route,body:{...libraryBatchInput(selection),digest:plan.digest}});
  clearLibrarySelection();
}
field("library-delete-selected").onclick=report(previewLibraryBatch);

let reindexPlan=null,reviewReindexRun=null;
async function openReindex(items){
  if(!items.length||libraryBatchBusy||field("library-reindex-dialog").open)return;
  const page=activePage,tab=activeIndexTab;
  const fromReview=page==="index-page"&&tab==="index-review-view";
  if(!fromReview&&(page!=="library-page"||librarySelectionLocked()))return;
  if(fromReview&&!await canReloadReview())return;
  if(page!==activePage||tab!==activeIndexTab)return;
  const selection=libraryBatchInput(items),collection=selectedCollection,epoch=libraryLoadEpoch;
  libraryBatchBusy=true;syncLibrarySelection();
  let status;
  try{status=await call(indexEndpoint("status"));}
  finally{libraryBatchBusy=false;syncLibrarySelection();}
  if(collection!==selectedCollection||page!==activePage||tab!==activeIndexTab||
      (!fromReview&&epoch!==libraryLoadEpoch))return;
  const configured=status.manual_config||status.schedule||{};
  const options={max_input_tokens:configured.max_input_tokens??40000,
    max_output_tokens:configured.max_output_tokens??16384,max_documents:configured.max_documents??64};
  const blocked=status.schedule?.enabled?"Pause recurring indexing before starting a reindex run.":
    status.running_job||["running","stopping"].includes(status.manual_run?.state)?"An indexing job is already running.":"";
  reindexPlan={collection,selection,options,blocked,fromReview};
  field("library-reindex-title").textContent=items.length===1?"Reindex document":"Reindex selected documents";
  field("library-reindex-scope").textContent=items.length===1?(items[0].title||"Selected document"):
    formatNumber(items.length)+" selected current document versions";
  setModelSelection("reindex",configured.model||"codex");
  field("library-reindex-options").textContent="Review all changes before approval"+
    " · Input limit: "+formatNumber(options.max_input_tokens)+" tokens · Output limit: "+
    formatNumber(options.max_output_tokens)+" tokens · "+options.max_documents+" documents per batch";
  field("library-reindex-feedback").textContent=blocked;
  field("library-reindex-start").disabled=!!blocked;
  field("library-reindex-cancel").disabled=false;
  showDashboardDialog(field("library-reindex-dialog"));
  updateModelCatalogHints();void loadCodexCatalog();
}
field("library-reindex-selected").onclick=report(()=>openReindex([...librarySelection.values()]));
field("library-reindex-cancel").onclick=()=>field("library-reindex-dialog").close();
field("library-reindex-dialog").addEventListener("cancel",event=>{
  if(libraryBatchBusy)event.preventDefault();
});
field("library-reindex-dialog").addEventListener("close",()=>{
  closeModelPicker(modelPickers.reindex);reindexPlan=null;
});
field("library-reindex-form").onsubmit=report(async()=>{
  const plan=reindexPlan;
  if(libraryBatchBusy||!plan||plan.blocked||plan.collection!==selectedCollection)return;
  libraryBatchBusy=true;syncLibrarySelection();
  field("library-reindex-start").disabled=true;field("library-reindex-cancel").disabled=true;
  const feedback=field("library-reindex-feedback");
  feedback.textContent="Starting selected-version reindexing…";
  let result;
  try{
    result=await call(indexEndpoint("reindex"),{...plan.selection,...plan.options,
      model:modelSelection("reindex"),allow_hosted:true});
  }catch(error){
    feedback.textContent=actionFailure("Start reindexing selected Library versions",error,{area:"Indexing"});
    return;
  }finally{
    libraryBatchBusy=false;syncLibrarySelection();
    field("library-reindex-start").disabled=false;field("library-reindex-cancel").disabled=false;
  }
  field("library-reindex-dialog").close();
  if(plan.fromReview){
    const running=result.state==="running";
    field("status").textContent=running?"Reindexing selected documents. The existing review is retained until the replacement succeeds.":failureSummary(result);
    if(running){
      reviewReindexRun={collection:plan.collection,id:result.run_id};
      // The operator already confirmed discarding any unsaved editor
      // changes. Reload those editors, not the saved pending proposals.
      if(reviewDirty){reviewDirty=false;await reviewPanel(reviewOffset);}
    }
    await indexDashboard(false);
    await settleReviewReindex(indexState);
  }else{
    activeIndexTab="index-build-view";await showPage("index-page");
    field("status").textContent=result.state==="running"?"Reindexing selected documents. Track progress here.":failureSummary(result);
  }
});

async function settleReviewReindex(s){
  if(!reviewReindexRun||activePage!=="index-page"||activeIndexTab!=="index-review-view"||
      field("library-reindex-dialog").open||libraryBatchBusy)return;
  const run=s?.manual_run;
  if(reviewReindexRun.collection!==selectedCollection||run?.run_id!==reviewReindexRun.id){
    reviewReindexRun=null;return;
  }
  if(["running","stopping"].includes(run.state))return;
  reviewReindexRun=null;
  if(run.indexed){
    if(!reviewDirty)await reviewPanel(reviewOffset);
    field("status").textContent=formatNumber(run.indexed)+" reindex proposal"+(run.indexed===1?"":"s")+" prepared."+
      (reviewDirty?" Refresh before saving; the review changed.":" Review and approve the proposed changes.")+
      (run.state==="completed"?"":" "+failureSummary(run));
  }else{
    field("status").textContent="No replacement prepared. The previous review is unchanged. "+failureSummary(run);
  }
  if(run.state==="failed"||run.state==="blocked")field("notice").classList.add("error");
}

function buildLibraryTagTree(items) {
  const root={children:[]}, nodes=new Map([["",root]]);
  for(const {tag,sources} of items){
    let parent=root,path="";
    for(const label of tag.split("/")){
      if(!label)continue;
      path=path?path+"/"+label:label;
      let node=nodes.get(path);
      if(!node){node={path,label,children:[]};nodes.set(path,node);parent.children.push(node);}
      parent=node;
    }
    parent.sources=sources;
  }
  function sort(children){
    children.sort((a,b)=>a.label.localeCompare(b.label));
    for(const node of children)sort(node.children);
  }
  sort(root.children);
  return root.children;
}
function filterLibraryTagTree(nodes, query) {
  const needle=query.normalize("NFKC").trim().toLowerCase();
  if(!needle)return nodes;
  function match(node){
    const children=node.children.map(match).filter(Boolean);
    return node.path.toLowerCase().includes(needle)||children.length?{...node,children}:null;
  }
  return nodes.map(match).filter(Boolean);
}
let libraryTagTree=[],librarySelectedTag="",libraryTagsLoaded=false,libraryTagSourceCount=null;
const libraryTagOrigin=()=>field("library-tag-origin").value;
let libraryTagUpdateRoot="",libraryTagMatchingPaths=[];
let libraryTagBranches=new Set();
function syncLibraryTabs(){
  const tags=activeLibraryTab==="tags",searchable=["sources","bookmarks","notes"].includes(activeLibraryTab);
  field("library-layout").dataset.mode=activeLibraryTab;
  field("library-tag-browser").hidden=!tags;
  field("library-tag-context").hidden=!tags;
  field("library-filters").hidden=!searchable;
  for(const b of document.querySelectorAll("[data-library-tab]"))
    b.setAttribute("aria-pressed",String(b.dataset.libraryTab===activeLibraryTab));
}
function syncLibraryTagChoice(){
  for(const b of field("library-tag-browser").querySelectorAll("[data-library-tag]"))
    b.setAttribute("aria-pressed",String(b.dataset.libraryTag===librarySelectedTag));
}
function clearLibraryRowsForTagNavigation(){
  libraryRows=[];resetLibraryPagination();
  closeLibraryAction();field("library-results").replaceChildren();
}
async function selectLibraryTag(path){
  if(libraryBatchBusy||activeLibraryTab!=="tags")return;
  librarySelectedTag=path;syncLibraryTagChoice();clearLibraryRowsForTagNavigation();
  rememberNavigation();
  await library(0,false,false);
}
function tagBranchContains(root,path){return path===root||path.startsWith(root+"/");}
function tagBranchState(path){
  const selected=[...libraryTagBranches];
  return {checked:selected.some(root=>tagBranchContains(root,path)),
          inherited:selected.some(root=>root!==path&&tagBranchContains(root,path)),
          partial:!selected.some(root=>tagBranchContains(root,path))&&selected.some(root=>tagBranchContains(path,root))};
}
function setTagSelection(paths){
  if(libraryBatchBusy||undoPending("tag-edit")){syncTagBranchSelection();return;}
  if(paths.size>128){syncTagBranchSelection();throw Error("Select at most 128 separate branches.");}
  if(!libraryTagBranches.size&&paths.size){queueRanges.library.reset();librarySelection.clear();closeLibraryAction();}
  libraryTagBranches=paths;
  syncLibrarySelection();
}
const tagRange=DardaUI.createRangeSelection(
  ()=>field("library-tag-tree").querySelectorAll("[data-tag-branch]"),
  (boxes,checked,event)=>report(()=>{
    const paths=new Set(libraryTagBranches);
    for(const box of boxes){
      const path=box.dataset.tagBranch;
      if(!checked){paths.delete(path);continue;}
      if([...paths].some(root=>tagBranchContains(root,path)))continue;
      for(const root of paths)if(tagBranchContains(path,root))paths.delete(root);
      paths.add(path);
    }
    setTagSelection(paths);
  })(event),
);
function syncTagBranchSelection(){
  const n=libraryTagBranches.size,locked=libraryBatchBusy||undoPending("tag-edit");
  field("library-layout").dataset.selecting=String(n>0);
  field("library-tag-actions").hidden=!n;
  const master=field("library-select-tag-branches"),matches=libraryTagMatchingPaths.length;
  field("library-tag-selection").hidden=!matches;
  master.checked=matches>0&&libraryTagMatchingPaths.every(path=>tagBranchState(path).checked);
  master.indeterminate=!master.checked&&libraryTagMatchingPaths.some(path=>{
    const state=tagBranchState(path);return state.checked||state.partial;
  });
  master.disabled=locked||!matches;
  field("library-clear-tags").disabled=locked;
  const all=field("library-all-tags"),label={all:"All documents",manual:"All manually tagged documents",
    automated:"All automatically tagged documents",semantic:"All semantically tagged documents"}[libraryTagOrigin()];
  all.replaceChildren();
  append(all,"span",label).className="library-tag-label";
  all.setAttribute("aria-label",label);
  renderLibraryTagCount(all,libraryTagSourceCount,false);
  field("library-tag-selected-count").textContent=n+" branch"+(n===1?"":"es")+" selected (includes descendants)";
  field("library-delete-tags").disabled=locked||!n;
  field("library-tag-update-field").hidden=n!==1;
  const root=n===1?[...libraryTagBranches][0]:"";
  if(root!==libraryTagUpdateRoot){
    libraryTagUpdateRoot=root;field("library-tag-destination").value=root;
  }
  field("library-update-tags").disabled=locked||n!==1||!field("library-tag-destination").value.trim()
    ||field("library-tag-destination").value.trim()===root;
  for(const check of field("library-tag-tree").querySelectorAll("[data-tag-branch]")){
    const state=tagBranchState(check.dataset.tagBranch);
    check.checked=state.checked;check.indeterminate=state.partial;check.disabled=locked||state.inherited;
    check.title=state.inherited?"Included by its selected ancestor":"Select the complete subtree";
  }
}
function resetTagSelection(){
  libraryTagBranches.clear();
  const panel=field("library-tag-confirmation");panel.hidden=true;panel.replaceChildren();panel.removeAttribute("aria-busy");
  field("library-tag-tree-controls").hidden=false;
  renderLibraryTags();
}
function renderLibraryTagCount(choice,total,descendants){
  if(!Number.isSafeInteger(total)||total<0){choice.removeAttribute("aria-description");return;}
  const count=append(choice,"span",compactCount(total));
  count.className="nav-count library-count library-tag-count";
  count.title=formatNumber(total)+" documents"+(descendants?" including descendants":"");
  count.setAttribute("aria-hidden","true");
  choice.setAttribute("aria-description",count.title);
}
function renderLibraryTagNodes(parent,nodes){
  const list=append(parent,"ul","");list.className="library-tag-nodes";
  for(const node of nodes){
    const item=append(list,"li","");
    const row=append(item,"div","");row.className="library-tag-row";
    const check=append(row,"input","");check.type="checkbox";check.className="reader-checkbox";check.dataset.tagBranch=node.path;
    check.setAttribute("aria-label","Select branch "+node.path);
    tagRange.bind(check);
    const choice=button(row,"",()=>selectLibraryTag(node.path),"quiet library-tag-choice");
    append(choice,"span",node.label).className="library-tag-label";
    renderLibraryTagCount(choice,node.sources,true);
    choice.dataset.libraryTag=node.path;choice.title=node.path;
    choice.setAttribute("aria-label","Select tag "+node.path);
    choice.setAttribute("aria-pressed",String(node.path===librarySelectedTag));
    if(node.children.length)renderLibraryTagNodes(item,node.children);
  }
}
function renderLibraryTags(){return preserveViewport(()=>renderLibraryTagsContent());}
function renderLibraryTagsContent(){
  const query=field("library-tag-search").value.trim();
  const nodes=filterLibraryTagTree(libraryTagTree,query);
  const needle=query.normalize("NFKC").toLowerCase();
  // Filtered trees also retain ancestors for navigation. Select only the
  // highest matching paths, so a search never selects unrelated siblings.
  const matchingRoots=branches=>branches.flatMap(node=>node.path.toLowerCase().includes(needle)?[node.path]:matchingRoots(node.children));
  libraryTagMatchingPaths=matchingRoots(nodes);
  tagRange.reset();
  const panel=field("library-tag-tree");panel.replaceChildren();
  if(nodes.length)renderLibraryTagNodes(panel,nodes);
  field("library-tag-status").textContent=nodes.length?"":query?"No matching tags.":"No assigned tags yet.";
  syncLibraryTagChoice();syncTagBranchSelection();
}
async function showLibraryTab(tab){
  if(tab===activeLibraryTab)return;
  if(libraryBatchBusy)throw Error("Finish the library operation first.");
  resetTagSelection();activeLibraryTab=tab;setMonitoredScope("library",null);rememberNavigation();syncLibraryTabs();clearLibraryRowsForTagNavigation();
  field("library-match-count").textContent="";
  await library();
}
for(const b of document.querySelectorAll("[data-library-tab]"))b.onclick=report(()=>visitDashboardView(()=>showLibraryTab(b.dataset.libraryTab)));
field("library-tag-search").oninput=renderLibraryTags;
field("library-tag-origin").onchange=report(async()=>{
  librarySelectedTag="";libraryTagTree=[];libraryTagsLoaded=false;libraryTagSourceCount=null;
  resetTagSelection();clearLibraryRowsForTagNavigation();rememberNavigation();await library();
});
field("library-all-tags").onclick=report(()=>selectLibraryTag(""));
field("library-select-tag-branches").onchange=report(()=>{
  tagRange.reset();
  setTagSelection(new Set(field("library-select-tag-branches").checked?libraryTagMatchingPaths:[]));
});
field("library-clear-tags").onclick=report(()=>{
  tagRange.reset();setTagSelection(new Set());field("library-select-tag-branches").focus({preventScroll:true});
});
field("library-refresh-tags").onclick=report(async()=>{
  resetTagSelection();await library();
});
field("library-tag-destination").oninput=syncTagBranchSelection;
field("library-delete-tags").onclick=report(()=>previewTagEdit(null));
field("library-update-tags").onclick=report(()=>previewTagEdit(field("library-tag-destination").value.trim()));

function showTagFeedback(message,{busy=false,error=false}={}){
  preserveViewport(()=>{
    const panel=field("library-tag-confirmation");
    panel.hidden=false;panel.replaceChildren();panel.classList.toggle("tag-operation-error",error);
    panel.setAttribute("aria-busy",String(busy));
    panel.setAttribute("role","status");
    append(panel,"p",message);
    if(busy)meter(panel,"Tag update",0,null);
    else button(panel,"Dismiss",()=>preserveViewport(()=>{panel.hidden=true;panel.replaceChildren();}));
  });
  if(busy)progressNotice("library-tags","Tag update",{detail:message});
  else removeProgressNotice("library-tags");
}
async function previewTagEdit(destination){
  if(libraryBatchBusy||undoPending("tag-edit")||!libraryTagBranches.size)return;
  const input={paths:[...libraryTagBranches].sort(),destination,tag_origin:libraryTagOrigin()};
  libraryBatchBusy=true;syncLibrarySelection();
  field("library-tag-tree-controls").hidden=true;
  showTagFeedback("Checking tag branches and affected sources…",{busy:true});
  try{
    const plan=await call("/api/v2/library/tags/plan",input);
    if(!plan.can_apply)throw Error(plan.blockers.join("; ")||"Tag edit blocked.");
    const route=scopedPath("/api/v2/library/tags/apply");
    queuePendingAction(destination===null?"Deleting selected tag branches":"Updating selected tag branch",["tag-edit"],"tag_edit",
      {input,plan:{can_apply:plan.can_apply,digest:plan.digest,paths:plan.paths,destination:plan.destination,summary:plan.summary},route});
    resetTagSelection();
  }catch(error){
    field("library-tag-tree-controls").hidden=false;
    showTagFeedback("Could not prepare tag edit: "+error.message,{error:true});
  }finally{libraryBatchBusy=false;syncLibrarySelection();}
}
async function applyTagEdit(input,plan,route,scope){
  if(libraryBatchBusy||!plan.can_apply||scope!==undoScope())throw Error("Tag operation could not be submitted; retry after current work.");
  libraryBatchBusy=true;syncLibrarySelection();
  showTagFeedback("Applying confirmed tag changes and refreshing affected notes…",{busy:true});
  let result,error;
  try{result=await call(route,{...input,digest:plan.digest});}
  catch(e){error=e;}
  finally{libraryBatchBusy=false;}
  if(result?.status==="completed"&&plan.paths.some(root=>tagBranchContains(root,librarySelectedTag))){
    librarySelectedTag=plan.destination?plan.destination+librarySelectedTag.slice(plan.paths[0].length):"";
  }else if(error||result?.status!=="completed")librarySelectedTag="";
  field("library-tag-search").value="";
  resetTagSelection();libraryTagsLoaded=false;
  if(activePage==="library-page")try{await library();}catch(e){error=error||e;}
  let message,warning;
  if(error){
    message="Tag operation or refresh not confirmed. Inspect current tags and Operations before retrying. "+error.message;warning=true;
  }else if(result.status!=="completed"){
    message="Tag edit stopped after "+result.manual_completed+" document tag revisions. Semantic branch changes were not applied. "+
      (result.error||"Inspect Operations and preview again.")+" Refresh note publication and views after recovery.";warning=true;
  }else{
    const publication=result.publication||{};
    warning=!!(publication.failures?.length||publication.pending||publication.views?.error_code);
    message=(input.destination===null?"Deleted ":"Updated ")+plan.summary.tag_paths+
      " tag paths. No documents deleted."+(warning?" Some note or view publication needs attention.":"");
  }
  if(warning){field("notice").classList.add("error");field("status").textContent=message;}
  else announce(message);
  if(activePage==="library-page"&&activeLibraryTab==="tags")showTagFeedback(message,{error:warning});
}

function resetLibraryPagination(){
  libraryNext=null;libraryApplied=null;libraryPaginationFailed=false;
  field("library-sentinel").hidden=true;field("library-pagination-status").replaceChildren();
}
function syncLibraryPagination(){return preserveViewport(()=>syncLibraryPaginationContent());}
function syncLibraryPaginationContent(){
  const sentinel=field("library-sentinel"),status=field("library-pagination-status");
  sentinel.hidden=activePage!=="library-page"||libraryNext===null;
  if(sentinel.hidden)return;
  status.replaceChildren();
  if(libraryLoading)status.textContent="Loading more documents…";
  else if(libraryPaginationFailed){
    status.append("Could not load more documents. ");
    button(status,"Retry",()=>{libraryPaginationFailed=false;void loadMoreLibrary();},"quiet");
  }
}
async function loadMoreLibrary(){
  if(activePage!=="library-page"||librarySelectionLocked()||
      libraryNext===null||!libraryApplied||libraryPaginationFailed||sessionSuspended)return;
  try{await library(libraryNext,true,false);}
  catch{libraryPaginationFailed=true;syncLibraryPagination();}
}
function maybeLoadMoreLibrary(){
  const sentinel=field("library-sentinel");
  if(!sentinel.hidden&&sentinel.getClientRects().length&&sentinel.getBoundingClientRect().top<=window.innerHeight+200)void loadMoreLibrary();
}
const libraryObserver=new IntersectionObserver(entries=>{
  if(entries.some(e=>e.isIntersecting))maybeLoadMoreLibrary();
},{rootMargin:"0px 0px 200px 0px"});
libraryObserver.observe(field("library-sentinel"));
const searchTypeLabels={tweet:"Tweets",book:"Books",website:"Web pages",document:"Documents",clipping:"Clippings",image:"Images",
  transcript:"Transcripts",publication:"Publications",feed:"Feed items",bookmark:"Bookmarks",other:"Other"};
function searchTypeLabel(value){return value.startsWith("file:")?value.slice(6).toUpperCase():searchTypeLabels[value]||humanLabel(value);}
function renderTypeOptions(types,data,selected=types.value){
  if(!data.kinds||!data.file_types)return;
  types.replaceChildren(new Option("All types",""));
  const available=new Set([...(data.available_kinds||data.kinds),...(data.available_file_types||data.file_types).map(ext=>"file:"+ext)]);
  for(const [label,options] of [["Document categories",data.kinds],["Original file formats",data.file_types.map(ext=>"file:"+ext)]]){
    const group=append(types,"optgroup","");group.label=label;
    for(const value of options){
      const option=new Option(searchTypeLabel(value),value);option.disabled=!available.has(value);group.append(option);
    }
  }
  if(types.id==="index-kind"&&selected==="__saved__")types.append(new Option("Saved types: "+(indexInheritedScope?.kind||[]).join(", "),"__saved__"));
  if([...types.options].some(o=>o.value===selected))types.value=selected;
}
let suggestionEpoch=0;
const authorSearchChoices=new WeakMap();
const authorSearchKey=value=>value.normalize("NFKC").trim().toLowerCase().replace(/^@/,"");
function authorChoices(data){
  return [...new Set(data.authors||[])].map(value=>{
    const labels=[...new Set([data.author_labels?.[value],...(data.author_aliases?.[value]||[])])].filter(Boolean);
    return {value,label:labels.join(" · "),aliases:labels,search:data.author_values?.[value]||value};
  });
}
function renderAuthorSearchChoices(list,data,scope){
  const choices=authorChoices(data);
  list.replaceChildren(...choices.map(choice=>new Option(choice.label||choice.value,choice.value)));
  authorSearchChoices.set(list,{scope,choices});
}
function searchAuthor(id,value=field(id).value,{knownOnly=false}={}){
  const choices=authorSearchChoices.get(field(id).list);
  const term=value.trim();
  if(choices?.scope===undoScope()){
    const exact=choices.choices.find(choice=>choice.value===term||choice.search===term);
    if(exact)return exact.search;
    const key=authorSearchKey(term),matches=new Set();
    for(const choice of choices.choices)
      if([choice.value,choice.search,...choice.aliases].some(label=>authorSearchKey(label)===key))matches.add(choice.search);
    if(matches.size===1)return [...matches][0];
  }
  return knownOnly?"":term;
}

const queueFacetNames={author:"Author",tag:"Tag",kind:"Type",website:"Website"};
const queueSearchKey=value=>value.normalize("NFKC").trim().toLowerCase().replace(/^[@#]/,"");
function resolveQueueValue(prefix,facet,value){
  const state=queueSearches[prefix],match=state.aliases?.get(facet+":"+queueSearchKey(value));
  if(match!==null)return match??value;
  // A shared alias is ambiguous unless the user supplied an exact identity.
  return state.choices.some(c=>c.facet===facet&&c.value===value)?value:null;
}
function queueSearchMatches(prefix,term,facet=null,allowed=suggestionFilter(prefix)){
  const key=queueSearchKey(term);
  const choices=queueSearches[prefix].choices;
  const ranked=[];
  for(const choice of choices){
    if(facet&&choice.facet!==facet)continue;
    const position=Math.min(...[choice.label,choice.value,...choice.aliases].map(value=>{
      const i=queueSearchKey(value).indexOf(key);
      return i<0?Infinity:i;
    }));
    if(Number.isFinite(position)&&allowed(choice)){
      const alias=queueSearchKey(choice.label).includes(key)?null:choice.aliases.find(value=>queueSearchKey(value).includes(key));
      ranked.push({choice:alias?{...choice,label:choice.label+" · "+alias}:choice,position});
    }
  }
  return ranked.sort((a,b)=>a.position-b.position).slice(0,12).map(match=>match.choice);
}
const operatorNames={in:"in",author:"from",website:"site",kind:"type",tag:"tag",source:"source",
  period:"period",outcome:"outcome",indexed:"indexed",sort:"sort",since:"since",until:"until",origin:"origin",is:"is",has:"has",added:"added",platform:"platform"};
const operatorAliases={author:"from",website:"site",after:"since",before:"until",to:"until",kind:"type"};
function facetFor(name){
  return Object.keys(operatorNames).find(key=>operatorNames[key]===(operatorAliases[name]||name));
}
function operatorToken({facet,value,negative}){
  return (negative?"-":"")+operatorNames[facet]+":"+(/[\s"\\]/.test(value)?JSON.stringify(value):value);
}
function queueOptions(prefix){
  const options={in:["library","staging","bookmarks","notes","inbox","filtered"],sort:[...field(prefix+"-sort").options].map(o=>o.value).filter(Boolean)};
  if(prefix==="stage"&&stageView==="audit"){
    options.period=["1d","7d","14d","30d","all"];
    options.outcome=[...field("classifier-audit-outcome").options].map(o=>o.value);
  }
  if(prefix==="library")Object.assign(options,{origin:["manual","automated","semantic"],indexed:["true","false"],
    is:["repost","bookmarked"],has:["video","image","audio"],platform:Object.keys(queueSearches.library.platforms||{}),
    since:["7d","30d","1y"],until:["today","yesterday"],added:["today","yesterday","7d","30d"]});
  return options;
}
const singleQueueFacets=new Set(["in","period","outcome","sort","since","until","origin","added","indexed"]);
const stageFacets=["author","kind","tag","sort","source"];
function queueSupports(prefix,facet,audit=prefix==="stage"&&stageView==="audit"){
  if(facet==="in")return true;
  if(prefix==="library")return facet!=="period"&&facet!=="outcome";
  return (audit?["author","kind","sort","period","outcome"]:stageFacets).includes(facet);
}
function queryDay(value){
  const relative=value.match(/^(\d+)([dwmy])$/);
  const days=relative?Number(relative[1])*({d:1,w:7,m:30,y:365})[relative[2]]:
    value==="yesterday"?1:value==="today"?0:null;
  return days===null?value:new Date(Date.now()-days*86400000).toISOString().slice(0,10);
}
function suggestionFilter(prefix,query="",negative=false){
  const state=queueSearches[prefix],audit=prefix==="stage"&&stageView==="audit";
  let chips=state.editing==="all"?[]:state.chips.filter(c=>c!==state.editing);
  if(query){
    try{chips=splitQuery(prefix,query,chips).chips;}
    catch{return ()=>false;}
  }
  const destination=chips.find(c=>c.facet==="in")?.value;
  const current=prefix==="library"?(activeLibraryTab==="sources"?"library":activeLibraryTab):
    stageView==="all"?"staging":stageView;
  const key=(facet,value)=>{
    if(facet==="platform"||facet==="website"){
      const host=queueSearchKey(value).replace(/^www\./,"");
      return "website:"+(state.platforms?.[host]||host);
    }
    return facet+":"+queueSearchKey(value);
  };
  // The same value with the opposite sign would veto the selected value.
  const identity=chip=>key(chip.facet,resolveQueueValue(prefix,chip.facet,chip.value)??chip.value);
  const used=new Set(chips.map(identity));
  if(state.editing&&state.editing!=="all")used.add(identity(state.editing));
  const scope=prefix==="stage"?stageSourceScope:librarySourceScope;
  if(scope)used.add(key("source",scope.id));
  if((destination||current)==="bookmarks")used.add(key("is","bookmarked"));
  const fitsView=(view,filters)=>{
    const target=["library","bookmarks","notes"].includes(view)?"library":"stage";
    return filters.every(c=>queueSupports(target,c.facet,false)&&
      (c.facet!=="sort"||queueOptions(target).sort.includes(c.value))&&
      !(view==="bookmarks"&&c.facet==="is"&&c.value==="bookmarked"&&c.negative));
  };
  return ({facet,value})=>{
    if(!queueSupports(prefix,facet)||negative&&(audit||singleQueueFacets.has(facet)))return false;
    if((audit||singleQueueFacets.has(facet))&&chips.some(c=>c.facet===facet))return false;
    if(destination&&!fitsView(destination,[{facet,value,negative}]))return false;
    if(!value)return true;
    if(used.has(key(facet,value)))return false;
    if(prefix==="library"&&facet==="tag"&&chips.some(c=>c.facet==="tag"&&
      (negative&&!c.negative&&c.value.startsWith(value+"/")||!negative&&c.negative&&value.startsWith(c.value+"/"))))return false;
    if(facet==="in")return value!==current&&fitsView(value,chips);
    if(facet==="since")return !chips.some(c=>c.facet==="until"&&queryDay(c.value)<queryDay(value));
    if(facet==="until")return !chips.some(c=>c.facet==="since"&&queryDay(c.value)>queryDay(value));
    return true;
  };
}
function querySuggestions(prefix,term){
  const match=term.match(/(?:^|\s)(-?)([a-z]+):"?((?:(?!\s-?[a-z]+:)[^"])*)$/i);
  const options=queueOptions(prefix);
  if(!match){
    const choices=queueSearchMatches(prefix,term);
    const last=term.match(/(?:^|\s)(-?)([a-z]+)$/i);
    if(!last)return choices;
    const allowed=suggestionFilter(prefix,term.slice(0,last.index).trim(),!!last[1]);
    for(const facet of ["author","kind","tag","source","website",...Object.keys(options)]){
      const name=operatorNames[facet];
      if(!name.startsWith(last[2].toLowerCase())||!allowed({facet}))continue;
      if(options[facet]&&!options[facet].some(value=>allowed({facet,value})))continue;
      choices.push({label:last[1]+name+":",detail:"Filter",start:last.index});
    }
    return choices;
  }
  const facet=facetFor(match[2].toLowerCase()),query=term.slice(0,match.index).trim();
  if(!facet)return [];
  const negative=!!match[1]||facet==="author"&&match[3].startsWith("-");
  const key=negative&&facet==="author"?match[3].replace(/^-/,""):match[3];
  const allowed=suggestionFilter(prefix,query,negative),values=options[facet];
  const choices=values?values.filter(v=>v.startsWith(key.toLowerCase())&&allowed({facet,value:v}))
    .map(value=>({facet,value,label:value,detail:operatorNames[facet]})):
    queueSearchMatches(prefix,key,facet,allowed);
  return choices.map(choice=>({...choice,negative,query}));
}
function putChip(chips,chip){
  const {facet,value,negative=false}=chip;
  if(singleQueueFacets.has(facet))
    chips=chips.filter(c=>c.facet!==facet);
  if(value&&!chips.some(c=>c.facet===facet&&c.value===value&&c.negative===negative))
    chips.push({facet,value,negative});
  return chips;
}
function splitQuery(prefix,text,initial=[],restore=false){
  let chips=initial.slice(),words=[];
  const options=queueOptions(prefix),stage=prefix==="stage",audit=stage&&stageView==="audit";
  const tokens=/(?:^|\s)(-?)(?:([a-z]+):(?!\/\/))?("(?:\\.|[^"\\])*"|[^\s"]+)(?=\s|$)/gi;
  let end=0;
  for(const match of text.matchAll(tokens)){
    if(text.slice(end,match.index).trim())throw Error("Finish the quoted value.");
    end=match.index+match[0].length;
    if(!match[2]){
      if(/^-?[a-z]+:$/i.test(match[3]))throw Error("Supply a filter value.");
      words.push(match[0].trim());continue;
    }
    const facet=facetFor(match[2].toLowerCase());
    if(!facet||!queueSupports(prefix,facet))
      throw Error("Unknown filter in this view: "+match[2]);
    let value=match[3].startsWith('"')?JSON.parse(match[3]):match[3],negative=!!match[1];
    if(facet==="author"&&value.startsWith("-")){value=value.slice(1);negative=true;}
    if(!value.trim())throw Error("Supply a filter value.");
    if(negative&&(singleQueueFacets.has(facet)||audit))
      throw Error("Choose a positive value for "+match[2]+".");
    if(!restore){
      value=resolveQueueValue(prefix,facet,value);
      if(value===null)throw Error("Choose a specific "+match[2]+" from suggestions.");
    }
    if(["in","period","outcome","sort","indexed","origin","is","has"].includes(facet)&&!options[facet]?.includes(value))
      throw Error("Choose a valid "+match[2]+" value.");
    if(["since","until","added"].includes(facet)){
      const date=facet==="added"?value.replace(/^[<>]/,""):value;
      if(!/^(today|yesterday|\d{1,4}[dwmy])$/.test(date)&&
         (!/^\d{4}-\d\d-\d\d$/.test(date)||!Number.isFinite(Date.parse(date))||new Date(date).toISOString().slice(0,10)!==date))
        throw Error("Use YYYY-MM-DD, today, yesterday or a period such as 7d.");
    }
    if(audit)chips=chips.filter(c=>c.facet!==facet);
    chips=putChip(chips,{facet,value,negative});
  }
  if(text.slice(end).trim())throw Error("Finish the quoted value.");
  return {chips,text:words.join(" ")};
}
function chipValue(prefix,facet){
  return queueSearches[prefix].chips.findLast(c=>c.facet===facet&&!c.negative)?.value||"";
}
function syncQueueControls(prefix){
  const get=facet=>chipValue(prefix,facet);
  field(prefix+"-sort").value=get("sort")||(prefix==="stage"?"newest":"");
  if(prefix==="stage"){
    stageSort=field("stage-sort").value;
    if(stageView==="audit"){
      const period=get("period")||"1d";
      field("classifier-audit-days").value=period==="all"?"":period.slice(0,-1);
      field("classifier-audit-outcome").value=get("outcome")||"all";
    }
    return;
  }
  for(const facet of ["indexed","since","until"])field("library-"+facet).value=get(facet);
  field("library-reposts").value=queueSearches.library.chips.some(c=>c.facet==="is"&&!c.negative&&c.value==="repost")?"only":"";
  field("library-source-tag-origin").value=get("origin")||"all";
  syncLibraryWebsite();
}
function commitQueue(prefix){
  const input=field(prefix+"-keyword"),state=queueSearches[prefix];
  let chips=state.editing==="all"?[]:state.chips.filter(c=>c!==state.editing);
  if(prefix==="library"){
    const host=readLibraryWebsite();
    if(host!==chipValue(prefix,"website"))
      chips=putChip(chips.filter(c=>c.facet!=="website"||c.negative),{facet:"website",value:host});
    for(const facet of ["since","until"]){
      const value=field("library-"+facet).value.trim();
      if(value!==chipValue(prefix,facet)){
        chips=chips.filter(c=>c.facet!==facet);
        if(value)chips=splitQuery(prefix,facet+":"+value,chips).chips;
      }
    }
  }
  const targetView=input.value.match(/(?:^|\s)in:(library|bookmarks|notes|staging|inbox|filtered)(?=\s|$)/i)?.[1]?.toLowerCase();
  const parsePrefix=targetView?(["library","bookmarks","notes"].includes(targetView)?"library":"stage"):prefix;
  const parsed=splitQuery(parsePrefix,input.value,chips,parsePrefix!==prefix);
  const destination=parsed.chips.find(c=>c.facet==="in")?.value;
  parsed.chips=parsed.chips.filter(c=>c.facet!=="in");
  if(state.editing&&state.editing!=="all"){
    parsed.text=[state.draft,parsed.text].filter(Boolean).join(" ");
    if(parsed.chips.length===state.chips.length){
      const index=state.chips.indexOf(state.editing);
      if(index>=0)parsed.chips.splice(index,0,parsed.chips.pop());
    }
  }
  const query=[...parsed.chips.map(operatorToken),parsed.text].filter(Boolean).join(" ");
  if(new TextEncoder().encode(query).length>4096)throw Error("Search exceeds 4096 bytes.");
  if(destination){
    const libraryView=["library","bookmarks","notes"].includes(destination);
    const target=libraryView?"library":"stage";
    const route=new URLSearchParams({collection:selectedCollection,page:libraryView?"library-page":"staging-page"});
    route.set(target,({library:"sources",staging:"all"})[destination]||destination);
    route.set(target+"-query",query);
    route.set(target+"-sort",libraryView?"":"newest");
    const order=parsed.chips.find(c=>c.facet==="sort");
    if(order&&!queueOptions(target).sort.includes(order.value))throw Error("Remove the current sort before switching views.");
    if(!libraryView&&parsed.chips.some(c=>!queueSupports(target,c.facet,false)))
      throw Error("Staging supports from:, type:, tag:, source: and sort:.");
    input.value=state.text||"";state.editing=null;state.suggestions.close();
    location.hash=route.toString();
    return null;
  }
  state.chips=parsed.chips;state.editing=null;input.value=state.text=parsed.text;
  state.suggestions.close();syncQueueControls(prefix);renderQueueFacets(prefix);
  desk.rememberOrder(prefix);
  if(prefix==="stage"&&stageView==="audit")
    return {query:parsed.text,author:chipValue(prefix,"author"),kind:chipValue(prefix,"kind"),tag:""};
  return {query,author:"",kind:"",tag:""};
}
function queueControl(prefix,facet,value){
  const state=queueSearches[prefix];
  if(facet==="is")state.chips=state.chips.filter(c=>c.facet!=="is"||c.value!=="repost");
  state.chips=putChip(state.chips,{facet,value});
  field(prefix+"-keyword").form.requestSubmit();
}
function renderQueueFacets(prefix){
  const state=queueSearches[prefix],{facets:container,input,clear}=state.controls;
  container.replaceChildren();
  for(const chip of state.chips){
    const {facet,value}=chip,token=operatorToken(chip);
    const label=state.choices.find(c=>c.facet===facet&&c.value===value)?.label||
      (facet==="source"?"Monitored source":value);
    const group=append(container,"span","");group.className="desk-tools";
    const edit=button(group,(chip.negative?"−":"")+operatorNames[facet]+":"+label,()=>{
      if(!state.editing)state.draft=input.value;
      state.editing=chip;input.value=token;
      input.focus();input.setSelectionRange(token.indexOf(":")+1,token.length);state.suggestions.refresh();
    },"quiet");
    edit.title="Edit "+token;edit.setAttribute("aria-label","Edit "+token);
    const remove=button(group,"×",()=>{
      if(state.editing===chip){input.value=state.draft;state.editing=null;}
      state.chips=state.chips.filter(c=>c!==chip);
      syncQueueControls(prefix);input.focus({preventScroll:true});input.form.requestSubmit();
    },"quiet");
    remove.setAttribute("aria-label","Remove "+(chip.negative?"excluded ":"")+(queueFacetNames[facet]||facet).toLowerCase()+" filter: "+label);
  }
  container.hidden=!state.chips.length;
  clear.hidden=!state.text&&!state.chips.length;
}
for(const [prefix,state] of Object.entries(queueSearches)){
  const {input,suggestions,facets}=state.controls;
  state.suggestions=DardaUI.bindSearchSuggestions(input,suggestions,{
    tabComplete:true,
    suggest:term=>querySuggestions(prefix,term),
    choose:choice=>{
      if(choice.start!=null){
        input.value=(input.value.trim().slice(0,choice.start)+" "+choice.label).trim();
        state.suggestions.refresh();return;
      }
      const text=choice.query??(state.editing?"":state.text||"");
      input.value=(text+" "+operatorToken(choice)).trim();
      input.form.requestSubmit();
    },
  });
  input.addEventListener("input",event=>{
    if(!event.isComposing&&/\s$/.test(input.value)&&input.selectionStart===input.value.length&&
       /(?:^|\s)-?[a-z]+:(?:"(?:\\.|[^"\\])+"|[^\s"]+)\s+$/i.test(input.value))input.form.requestSubmit();
  });
  input.addEventListener("keydown",event=>{
    if(event.isComposing)return;
    if(event.key==="Escape"&&state.editing){
      event.preventDefault();input.value=state.draft;state.editing=null;state.suggestions.close();
    }else if(event.key==="Backspace"&&!input.value&&!state.editing&&state.chips.length){
      event.preventDefault();facets.lastElementChild.firstElementChild.click();
    }else if((event.metaKey||event.ctrlKey)&&event.key==="a"&&state.chips.length&&!state.editing){
      event.preventDefault();state.draft=input.value;state.editing="all";
      input.value=[...state.chips.map(operatorToken),input.value].join(" ").trim();input.select();
    }
  });
}
const libraryWebsiteInput=field("library-website");
const libraryWebsiteSuggestions=DardaUI.bindSearchSuggestions(libraryWebsiteInput,field("library-website-suggestions"),{
  tabComplete:true,
  suggest:term=>queueSearchMatches("library",term,"website"),
  choose:choice=>{
    libraryWebsiteInput.value=choice.value;
    libraryWebsiteInput.form.requestSubmit();
  },
});
function libraryWebsiteLabel(value=chipValue("library","website")){
  return queueSearches.library.choices.find(choice=>choice.facet==="website"&&choice.value===value)?.label||value;
}
function syncLibraryWebsite(){libraryWebsiteInput.value=libraryWebsiteLabel();}
function readLibraryWebsite(){
  const current=chipValue("library","website"),term=queueSearchKey(libraryWebsiteInput.value);
  if(field("library-filter-options").hidden||term===queueSearchKey(libraryWebsiteLabel(current)))return current;
  if(!term)return "";
  return resolveQueueValue("library","website",term)??term;
}
function restoreQueueSearch(prefix,filters){
  const state=queueSearches[prefix],input=field(prefix+"-keyword");
  const legacy=[];
  for(const facet of ["author","tag","kind","website","since","until","indexed","origin","sort"]){
    const value=filters[facet]||(prefix==="stage"&&facet==="sort"?stageSort:"");
    if(value&&!(facet==="origin"&&value==="all")&&!(prefix==="stage"&&facet==="sort"&&value==="newest"))legacy.push({facet,value,negative:false});
  }
  if(prefix==="stage"&&stageView==="audit"){
    const days=field("classifier-audit-days").value,outcome=field("classifier-audit-outcome").value;
    if(days!=="1")legacy.push({facet:"period",value:days?days+"d":"all",negative:false});
    if(outcome!=="all")legacy.push({facet:"outcome",value:outcome,negative:false});
  }
  if(filters.reposts)legacy.push({facet:"is",value:"repost",negative:false});
  let parsed;
  try{parsed=splitQuery(prefix,filters.query,legacy,true);}
  catch{parsed={chips:legacy,text:filters.query};}
  state.chips=parsed.chips;state.editing=null;input.value=state.text=parsed.text;
  state.suggestions.close();syncQueueControls(prefix);renderQueueFacets(prefix);
}
function updateQueueSuggestions(prefix,data){
  const state=queueSearches[prefix],choices=[];
  const syncWebsite=prefix==="library"&&libraryWebsiteInput.value===libraryWebsiteLabel();
  for(const {value,aliases,search} of authorChoices(data))
    choices.push({facet:"author",detail:"Author",value:search,label:data.author_labels?.[value]||value,aliases:[value,...aliases]});
  for(const tag of new Set(data.tags||[]))
    choices.push({facet:"tag",detail:"Tag",value:tag,label:tag,aliases:[]});
  const types=[...(data.available_kinds||data.kinds||[]),...(data.available_file_types||data.file_types||[]).map(ext=>"file:"+ext)];
  for(const type of new Set(types))
    choices.push({facet:"kind",detail:type.startsWith("file:")?"File format":"Document type",value:type,label:searchTypeLabel(type),aliases:[]});
  if(prefix==="library")for(const {value,label,aliases} of data.websites||[])
    choices.push({facet:"website",detail:"Website",value,label,aliases});
  for(const source of data.sources||[])choices.push({...source,facet:"source",detail:"Source"});
  state.choices=choices;
  state.aliases=new Map();
  for(const choice of choices){
    for(const alias of [choice.value,choice.label,...choice.aliases]){
      const name=choice.facet+":"+queueSearchKey(alias);
      if(state.aliases.has(name)&&state.aliases.get(name)!==choice.value)state.aliases.set(name,null);
      else state.aliases.set(name,choice.value);
    }
  }
  if(prefix==="library"){
    state.platforms=data.platforms;
    if(syncWebsite)syncLibraryWebsite();
    libraryWebsiteSuggestions.refresh();
  }
  renderQueueFacets(prefix);
  state.suggestions.refresh();
}
async function refreshSearchSuggestions(prefix,collection){
  const staging=prefix==="stage",index=prefix==="index",page=staging?"staging-page":index?"index-page":"library-page";
  const epoch=++suggestionEpoch,scope=undoScope(),authors=index?field("research-author-options"):null;
  if(authors&&authors.dataset.scope!==scope){authors.replaceChildren();authors.dataset.scope=scope;}
  const state=queueSearches[prefix];
  const key=staging?JSON.stringify([scope,stageView,field("classifier-audit-days").value,field("classifier-audit-outcome").value]):scope;
  if(state&&state.key!==key){
    state.key=key;state.choices=[];state.aliases=null;state.suggestions.close();
    if(prefix==="library"){libraryWebsiteSuggestions.close();syncLibraryWebsite();}
  }
  try{
    const params=staging?new URLSearchParams({state:stageView,...(stageView==="audit"?{
      days:field("classifier-audit-days").value,outcome:field("classifier-audit-outcome").value}:{})}):null;
    const data=await call(staging?"/api/v2/staging/suggestions?"+params:"/api/v2/library/suggestions");
    if(epoch!==suggestionEpoch||scope!==undoScope()||collection!==selectedCollection||activePage!==page)return;
    if(index){
      renderTypeOptions(field("index-kind"),data);
      renderAuthorSearchChoices(authors,data,scope);
    }else updateQueueSuggestions(prefix,data);
  }catch{/* Search remains usable if suggestions are unavailable. */}
}
const LIBRARY_PAGE_SIZE=25;
async function libraryPage(filters,offset){
  const data=await call("/api/v2/library/search",{...filters,limit:LIBRARY_PAGE_SIZE,offset,dashboard_previews:true});
  if(filters.monitored_source&&!Number.isSafeInteger(data.source_endpoint_count))
    throw Error("The server did not confirm the source filter. Check the server version and reload.");
  return data;
}
function showLibrarySource(filters,data){
  if(!filters.monitored_source)return;
  const count=data.source_endpoint_count,handles=data.source_x_handles||[];
  const label=field("library-source-label");
  label.textContent="Source: "+librarySourceScope.name+
    (count>1?" · All "+formatNumber(count)+" endpoints":"")+
    (handles.length>1?" · "+handles.slice(0,4).map(handle=>"@"+handle).join(", ")+(handles.length>4?"…":""):"");
  label.title=handles.map(handle=>"@"+handle).join(", ");
}
function libraryNextOffset(data,offset){
  return Number.isSafeInteger(data.next_offset)&&data.next_offset>offset?data.next_offset:null;
}

function libraryScopeMatches(filters){
  return (filters.monitored_source||null)===(activeLibraryTab==="sources"?librarySourceScope?.id||null:null);
}

async function refreshOpenLibrary(sequence){
  const applied=libraryApplied,epoch=libraryLoadEpoch,scope=undoScope(),mode=activeLibraryTab;
  const current=()=>activePage==="library-page"&&activeLibraryTab===mode&&
    scope===undoScope()&&libraryApplied===applied&&epoch===libraryLoadEpoch&&libraryScopeMatches(applied.filters)&&
    !document.hidden&&!sessionSuspended&&!librarySelectionLocked()&&!document.querySelector("dialog[open]");
  if(!["sources","bookmarks","notes"].includes(mode)||!applied||!Number.isSafeInteger(applied.sequence)||
      sequence===applied.sequence||libraryRefreshInFlight||!current())return;
  libraryRefreshInFlight=true;
  try{
    let data=await libraryPage(applied.filters,0);
    if(!current()||!Number.isSafeInteger(data.library_sequence)||data.library_sequence===applied.sequence)return;
    const first=data,items=[...data.items];
    const growth=Math.max(0,data.total-Number(field("library-match-count").dataset.total||0));
    const target=libraryRows.length+Math.min(LIBRARY_PAGE_SIZE,growth);
    let next=libraryNextOffset(data,0);
    while(next!==null&&items.length<target){
      const offset=next;
      data=await libraryPage(applied.filters,offset);
      if(!current()||data.library_sequence!==first.library_sequence)return;
      items.push(...data.items);
      next=libraryNextOffset(data,offset);
    }
    const panel=field("library-results");
    const previous=new Map([...panel.children].filter(card=>card.dataset.sourceId).map(card=>[card.dataset.sourceId,card]));
    // Keep existing cards and their controls mounted when only other
    // documents changed. Preserve the active reader and checkbox state.
    preserveViewport(()=>{
      const scroll=panel.scrollTop;
      const cards=items.map(row=>{
        if(librarySelection.has(row.source_id)&&librarySelection.get(row.source_id).version_id!==row.version_id)
          librarySelection.delete(row.source_id);
        const card=previous.get(row.source_id);
        return card&&JSON.stringify(card.documentItem)===JSON.stringify(row)?card:renderLibraryCard(row,applied.origin);
      });
      const keep=new Set(cards);
      for(const child of [...panel.children])if(!keep.has(child))child.remove();
      cards.forEach((card,index)=>{
        if(panel.children[index]!==card)panel.insertBefore(card,panel.children[index]||null);
      });
      if(!cards.length)emptyLibraryResults(panel,mode);
      if(first.unindexed)append(panel,"p",first.unindexed+" unindexed documents require reconciliation.");
      panel.scrollTop=scroll;
      libraryRows=items;
      matchCount("library-match-count",first.total);
      showLibrarySource(applied.filters,first);
      libraryNext=next;libraryPaginationFailed=false;applied.sequence=first.library_sequence;
      desk.loaded("library");syncLibrarySelection();syncLibraryPagination();
    });
    void refreshSearchSuggestions("library",applied.collection);
  }catch{/* Retry on the next count tick, keeping the current reader intact. */}
  finally{libraryRefreshInFlight=false;}
}

function emptyLibraryResults(panel,mode){
  const filtered=Object.entries(librarySearch).some(([key,value])=>key==="origin"?value!=="all":value);
  if(mode==="notes")return emptyState(panel,filtered?"No matching documents with notes.":"No saved documents with notes yet.");
  emptyState(panel,mode==="bookmarks"?(filtered?"No matching bookmarks.":"No bookmarks yet."):"No matching saved documents.");
}

async function library(offset=0,keepSelection=false,refreshTags=true) {
  if(libraryBatchBusy)throw Error("Finish the library operation first.");
  if(activeLibraryTab==="withdrawn"){
    if(!offset)await loadWithdrawnLibrary();
    return;
  }
  const appendPage=offset>0;
  if(appendPage&&(libraryLoading||offset!==libraryNext||!libraryApplied))return;
  const mode=activeLibraryTab,tagMode=mode==="tags",bookmarkMode=mode==="bookmarks",
    origin=appendPage?libraryApplied.origin:tagMode?libraryTagOrigin():librarySearch.origin;
  // Pagination uses the last submitted filter, not unfinished edits in the search form.
  const filters=appendPage?libraryApplied.filters:tagMode?{query:null,author:[],tags:librarySelectedTag?[librarySelectedTag]:[],since:null,until:null,tag_origin:origin}:
    {query:librarySearch.query||null,
    ...(bookmarkMode?{bookmarked:true}:mode==="notes"?{noted:true}:librarySourceScope?{monitored_source:librarySourceScope.id}:{}),
    author:librarySearch.author?[librarySearch.author]:[],
    kind:librarySearch.kind?[librarySearch.kind]:[],
    website:librarySearch.website,sort:librarySearch.sort||"default",
    ...(librarySearch.reposts?{reposts:true}:{}),
    indexed:librarySearch.indexed?librarySearch.indexed==="true":null,
    tags:librarySearch.tag?[librarySearch.tag]:[],
    since:librarySearch.since||null,until:librarySearch.until||null,tag_origin:origin};
  const collection=selectedCollection,signature=JSON.stringify([collection,mode,filters]);
  if(appendPage&&(signature!==libraryFilterSignature||!libraryScopeMatches(filters)))return;
  const epoch=++libraryLoadEpoch;
  const current=()=>epoch===libraryLoadEpoch&&collection===selectedCollection&&activePage==="library-page"&&
    mode===activeLibraryTab&&libraryScopeMatches(filters);
  const scope={all:"",manual:"Manual tags · ",automated:"Automated tags · ",semantic:"Semantic tags · "}[origin];
  field("library-tag-context").textContent=scope+(librarySelectedTag?librarySelectedTag+" · includes child tags":origin==="all"?"All saved documents":"All documents with these tags");
  if(!appendPage){
    const clear=signature!==libraryFilterSignature||!libraryApplied;
    desk.loading("library",clear);
    if(clear){
      closeLibraryAction();libraryRows=[];matchCount("library-match-count",null);
      const panel=field("library-results");
      panel.replaceChildren();emptyState(panel,"Loading documents…").setAttribute("role","status");
    }
    if(!keepSelection||signature!==libraryFilterSignature){queueRanges.library.reset();librarySelection.clear();}
    resetLibraryPagination();libraryFilterSignature=signature;
  }
  syncLibraryTabs();
  libraryLoading=true;syncLibrarySelection();syncLibraryPagination();
  try{
    if(tagMode&&(refreshTags||!libraryTagsLoaded)){
      const tags=await call("/api/v2/library/tags?"+new URLSearchParams({origin}));
      if(!current())return;
      libraryTagTree=buildLibraryTagTree(tags.items);libraryTagSourceCount=tags.source_count;
      libraryTagsLoaded=true;renderLibraryTags();
    }
    const data=await libraryPage(filters,offset);
    if(!current())return;
    const panel=field("library-results"),scrollPosition=appendPage?window.scrollY:null;
    preserveViewport(()=>{
    matchCount("library-match-count",data.total);
    showLibrarySource(filters,data);
    if(!appendPage){
      closeLibraryAction();panel.replaceChildren();libraryRows=[];
    }
    const existing=new Set(libraryRows.map(row=>row.source_id));
    for(const row of data.items){
      // An overlapping live page must not duplicate cards or silently select a changed revision.
      if(existing.has(row.source_id))continue;
      if(librarySelection.has(row.source_id)&&librarySelection.get(row.source_id).version_id!==row.version_id)
        librarySelection.delete(row.source_id);
      libraryRows.push(row);existing.add(row.source_id);panel.append(renderLibraryCard(row,origin));
    }
    if(!appendPage&&!libraryRows.length)emptyLibraryResults(panel,mode);
    if(!appendPage&&data.unindexed)append(panel,"p",data.unindexed+" unindexed documents require reconciliation.");
    // The sentinel moves as rows are inserted above it; never follow that movement.
    if(scrollPosition!==null&&window.scrollY!==scrollPosition)window.scrollTo({top:scrollPosition,behavior:"instant"});
    });
    desk.loaded("library");
    libraryApplied={origin,filters,collection,sequence:appendPage?libraryApplied.sequence:data.library_sequence};
    libraryNext=libraryNextOffset(data,offset);
    if(!appendPage&&!tagMode)void refreshSearchSuggestions("library",collection);
  }catch(error){
    if(!current())return;
    if(appendPage||libraryRows.length)throw error;
    const panel=field("library-results");
    panel.replaceChildren();
    emptyState(panel,"Could not load documents. "+error.message).setAttribute("role","alert");
    button(panel,"Retry",()=>library(),"quiet");
    desk.loaded("library");
  }finally{
    if(epoch===libraryLoadEpoch){
      libraryLoading=false;syncLibrarySelection();syncLibraryPagination();
      requestAnimationFrame(maybeLoadMoreLibrary);
    }
  }
}
function libraryForwardingLabels(state){
  return {
    forwarding:["Forwarding…","info"],forwarded:["Delivered","info"],queued:["Delivery pending","warn"],waiting:["Waiting for consumer","warn"],
    unavailable:["Delivery status unavailable","neutral"]
  }[state]||["","neutral"];
}
function showLibraryForwardStatus(status,state){
  const [label,tone]=libraryForwardingLabels(state);
  if(status.textContent!==label)status.textContent=label;
  status.hidden=!label;
  status.className="state-pill library-forward-status";
  status.dataset.tone=tone;
  if(state==="queued")status.title="Awaiting consumer acknowledgment. See Consumers → Delivery audit.";
  else status.removeAttribute("title");
}
function libraryBookmarkControl(heading,row){
  const title=row.metadata.title;
  const control=button(heading,"",async()=>{
    const scope=undoScope(),wanted=!row.bookmarked;
    control.disabled=true;showBookmark(wanted);
    try{
      const saved=await call("/api/v2/library/"+row.source_id+"/bookmark",{bookmarked:wanted});
      row.bookmarked=saved.bookmarked;
      if(scope!==undoScope())return;
      showBookmark(row.bookmarked);
      if(activePage==="library-page"&&activeLibraryTab==="bookmarks"&&!row.bookmarked)await library(0,true,false);
    }catch(error){
      showBookmark(row.bookmarked);
      throw error;
    }finally{control.disabled=false;}
  },"library-bookmark icon-button");
  desk.shortcutControl(control,"bookmark");
  const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
  svg.setAttribute("viewBox","0 0 20 20");svg.setAttribute("aria-hidden","true");
  const path=document.createElementNS(svg.namespaceURI,"path");
  path.setAttribute("d","M5 3h10v14l-5-3-5 3z");svg.append(path);control.append(svg);
  function showBookmark(marked){
    const action=marked?"Remove bookmark":"Bookmark";
    control.setAttribute("aria-pressed",String(!!marked));
    control.setAttribute("aria-label",action+" "+title);
    control.title=action;
  }
  showBookmark(row.bookmarked);
}
function renderLibraryCard(row,origin,historical=false){
  const section=document.createElement("section");section.className="library-card";
  section.documentItem=row;
  section.dataset.sourceId=row.source_id;section.dataset.versionId=row.version_id;
  const heading=append(section,"div","");heading.className="library-card-heading";
  if(!historical){
    const label=append(heading,"label","");label.className="library-select";
    const check=append(label,"input","");check.type="checkbox";check.className="reader-checkbox";check.dataset.source=row.source_id;
    check.setAttribute("aria-label","Select "+row.metadata.title);
    queueRanges.library.bind(check);
  }
  if(historical)heading.classList.add("no-selection");
  const title=sourceTitle(heading,row.metadata.title,[...(row.kind==="book"?["Book"]:[]),...(historical?["Historical capture"]:[])]);
  researchPriorityBadge(title,row.research_priority);
  if(!historical&&row.reindex_recommended){
    badge(title,"Reindex recommended","neutral").title="This document changed after indexing. Previous tags remain searchable. Use Reindex to review an updated classification.";
  }
  const base="/api/v2/library/"+row.source_id,version=base+"/versions/"+row.version_id;
  const controls=append(heading,"div","");controls.className="document-quick-actions";
  documentCopyControl(controls,row.metadata.title,()=>savedDocumentText(version));
  if(!historical){
    showLibraryForwardStatus(append(title,"span",""),row.forwarding_state);
    libraryBookmarkControl(controls,row);
  }
  if(row.kind!=="book")documentMetaLine(section,"library",row.metadata.authors,row.metadata.published_at||row.date_key,row.date_key||row.metadata.published_at);
  for(const note of row.notes||[]){
    if(historical&&note.version_id!==row.version_id)continue;
    const label=note.kind==="forward"?"User context for forwarding":"Capture note";
    const block=append(section,"div","");block.className="library-note";
    append(block,"strong",label+(note.version_id!==row.version_id?" · Earlier version":""));
    expandableSource(block,target=>renderSourceMarkdown(target,note.nodes));
  }
  if(row.semantic_summary&&row.kind!=="book")append(section,"p",row.semantic_summary).className="source-summary";
  const automated=new Set(row.metadata.automated_tags||[]);
  const assigned=(row.metadata.tags||[]).filter(tag=>origin==="all"||
    (origin==="automated"&&automated.has(tag))||(origin==="manual"&&!automated.has(tag)));
  const tags=[...new Set([...assigned,...(["all","semantic"].includes(origin)?row.semantic_tags||[]:[])])];
  if(tags.length&&row.kind!=="book")tagList(section,tags);
  if(row.kind!=="book"&&row.preview){
    const body=append(section,"div","");body.className="library-source-body";
    const images=row.preview.images||[];
    const imagePath=image=>version+"/image?"+new URLSearchParams({role:image.role,name:image.name});
    expandableSource(body,target=>{
      renderSourceMarkdown(target,row.preview.nodes,row.metadata.title,index=>images[index]&&imagePath(images[index]));
      if(row.preview.truncated)quietText(target,"Preview limited; download the full Markdown.");
    });
    renderSourceImages(body,images,"Saved",imagePath);
  }
  const footer=append(section,"footer","");footer.className="toolbar source-card-footer shortcut-actions";
  if(!historical){
    showActionShortcut(button(footer,"Forward",()=>forwardLibrary([row]),"library-card-action"),"forward");
    showActionShortcut(button(footer,"Delete",()=>deletionPlan(row),"danger library-card-action"),"setAside");
    button(footer,"Correct metadata",()=>metadataForm(row),"library-card-action");
    button(footer,"Reindex",()=>openReindex([{source_id:row.source_id,version_id:row.version_id,title:row.metadata.title}]),"library-card-action");
  }
  link(footer,"Download Markdown",version+"/markdown",true);
  for(const [i,name] of (row.temporary_videos||[]).entries()){
    const label=row.temporary_videos.length===1?"Download transcription video":"Download transcription video "+(i+1);
    link(footer,label,version+"/artifact?"+new URLSearchParams({role:"temporary_video",name}),true);
  }
  obsidianLink(footer,row);
  return section;
}
function submitLibrarySearch(){
  if(libraryBatchBusy)return;
  const applied=commitQueue("library");if(!applied)return;
  librarySearch={...applied,origin:"all",website:"",since:"",until:"",sort:field("library-sort").value};
  rememberNavigation();
  return library();
}
field("library-filters").onsubmit=report(submitLibrarySearch);
for(const [id,facet] of [["sort","sort"],["indexed","indexed"],["reposts","is"],["source-tag-origin","origin"]]){
  const select=field("library-"+id);
  select.onchange=()=>queueControl("library",facet,select.value==="all"?"":select.value==="only"?"repost":select.value);
}
field("library-clear-filters").onclick=report(()=>{
  if(libraryBatchBusy)return;
  field("library-keyword").focus({preventScroll:true});
  resetLibraryFilters();desk.rememberOrder("library");rememberNavigation();
  return library();
});
async function loadWithdrawnLibrary(){
  const epoch=++libraryLoadEpoch,collection=selectedCollection;
  syncLibraryTabs();
  libraryRows=[];librarySelection.clear();
  libraryLoading=true;resetLibraryPagination();syncLibrarySelection();
  try{
    const data=await call("/api/v2/library/withdrawn");
    if(epoch!==libraryLoadEpoch||collection!==selectedCollection||activePage!=="library-page")return;
    const panel=field("library-results");closeLibraryAction();panel.replaceChildren();matchCount("library-match-count",data.items.length);
    for(const item of data.items){
      const row=append(panel,"section",item.source_id+" · withdrawn");row.dataset.sourceId=item.source_id;
      const footer=append(row,"footer","");footer.className="toolbar source-card-footer";
      button(footer,"Delete",()=>deletionPlan(item),"danger library-card-action");
    }
    if(!data.items.length)emptyState(panel,"No withdrawn documents.");
    desk.loaded("library");
  }finally{
    if(epoch===libraryLoadEpoch){libraryLoading=false;syncLibrarySelection();syncLibraryPagination();}
  }
}
async function deletionPlan(record){
  if(librarySelectionLocked()||activePage!=="library-page")return;
  const base="/api/v2/library/"+record.source_id,collection=selectedCollection;
  const subject=desk.libraryDeleteSubject(record);
  libraryBatchBusy=true;syncLibrarySelection();
  let plan;
  try{plan=await call(base+"/delete-plan");}
  finally{libraryBatchBusy=false;syncLibrarySelection();}
  if(collection!==selectedCollection||activePage!=="library-page")return;
  if(plan.current_version_id!==record.version_id)throw Error("Document changed. Refresh Library before planning deletion.");
  if(!plan.can_delete)throw Error("Deletion blocked: "+plan.blockers.join("; "));
  const route=scopedPath(base+"/delete");
  queueRequest("Deleting "+(record.metadata?.title||"withdrawn document"),["library:"+record.source_id],
    route,{digest:plan.digest},"library-page","Managed document deleted.",{subject});
  librarySelection.delete(record.source_id);syncLibrarySelection();
}
function metadataForm(record){
  if(librarySelectionLocked()||activePage!=="library-page")return;
  const base="/api/v2/library/"+record.source_id,dialog=libraryAction("Correct metadata",record.metadata.title);
  const form=append(dialog,"form","");form.className="form-grid";
  function input(label,value,area=false){
    const l=append(form,"label",label+" ");
    const el=append(l,area?"textarea":"input","");
    el.value=value;return el;
  }
  const title=input("Title",record.metadata.title);
  const authors=input("Authors (one per line)",record.metadata.authors.join("\n"),true);
  const tags=input("Tags (one per line)",record.metadata.tags.join("\n"),true);
  const date=input("Published date",record.metadata.published_at||"");
  quietText(form,"").className="muted library-action-feedback";
  const footer=append(form,"div","");footer.className="toolbar";
  append(footer,"button","Save metadata").className="primary";
  button(footer,"Cancel",closeLibraryAction);
  let previous=null;
  form.onsubmit=report(async()=>{
    const list=el=>el.value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
    const body={version_id:record.version_id,title:title.value,authors:list(authors),tags:list(tags),
      published_at:date.value||null,clear_date:!date.value};
    const key=JSON.stringify(body);
    if(!previous||previous.key!==key)previous={key,id:requestId()};
    await commitLibraryAction(base+"/metadata",{...body,request_id:previous.id},"Metadata saved",{
      title:record.metadata.title,authors:record.metadata.authors,tags:record.metadata.tags,
      published_at:record.metadata.published_at||null,clear_date:!record.metadata.published_at});
  });
  showDashboardDialog(dialog);
}

// Owner-only semantic research dashboard. All model calls are prepared and
// executed by the server's existing bounded worker, never in the browser.
let indexState, indexFormRevision=0, indexTopics=[], indexSignature, indexPollBusy=false;
let indexTopicRevision=null,reviewRevision=null,reviewOffset=0,reviewNext=null,reviewLoaded=false,reviewDirty=false;
let reviewLoad=0;
let reviewPreviews=[],reviewPreviewBusy=false;
let reviewModeRevision=null,reviewSavedMode=null;
const reviewSelected=new Map();
let authorNext=null, dossierNext=null, researchNext=null, researchSelection=null;
const indexEndpoint=action=>"/api/v2/index/"+action;
const linesOf=id=>field(id).value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
const numberOf=id=>Number(field(id).value);
const pickerControls=DardaUI.createModelPickers({
  load:()=>call("/api/v2/models/codex"),
  scope:()=>sessionSuspended?null:browserSession?.installation,
  shortDate,
});
const {modelPickers,initModelPicker,setModelSelection,modelSelection,closeModelPicker,
  renderModelCatalog,updateModelCatalogHints,loadCodexCatalog,reasoningLabel}=pickerControls;
for(const prefix of ["index","dossier","reindex"])initModelPicker(prefix);
const countOf=n=>Number(n||0).toLocaleString();
function indexTable(panel,headers,rows,decorate) {
  panel.replaceChildren();
  if(!rows.length){append(panel,"p","No entries.");return;}
  dataTable(panel,panel.id||headers.join("|"),headers,rows,decorate);
}
let indexInheritedScope=null,indexConfigCollection=null;
const indexIntervalUnits=[86400,3600,60,1];
function syncIndexIntervalBounds(){
  const unit=Number(field("index-interval-unit").value),input=field("index-interval");
  input.min=String(Math.max(1,Math.ceil(10/unit)));
  input.max=String(86400/unit);
}
function loadIndexInterval(seconds){
  const unit=indexIntervalUnits.find(value=>seconds%value===0)||1;
  field("index-interval-unit").value=String(unit);
  syncIndexIntervalBounds();
  field("index-interval").value=String(seconds/unit);
}
field("index-interval-unit").onchange=syncIndexIntervalBounds;
function indexDesiredKind(){
  const kinds=indexInheritedScope?.kind||[];
  return kinds.length>1?"__saved__":kinds[0]||"";
}
function loadIndexConfig(scheduleOnly=false) {
  const schedule=indexState?.schedule;
  const manual=scheduleOnly?null:indexState?.manual_config;
  const s=manual||schedule;
  indexFormRevision=schedule?.revision||0;
  indexConfigCollection=browserSession?.installation+":"+selectedCollection;
  indexInheritedScope=s?.selector||null;
  const typePicker=field("index-kind"),desired=indexDesiredKind();
  if(![...typePicker.options].some(o=>o.value===desired))typePicker.append(new Option(desired==="__saved__"?"Saved types: "+s.selector.kind.join(", "):humanLabel(desired),desired));
  typePicker.value=desired;
  setModelSelection("index",s?.model||"codex");
  field("index-authors").value=(s?.selector.author||[]).join("\n");
  field("index-tags").value=(s?.selector.tags||[]).join("\n");
  field("index-all").checked=!!s&&!s.selector.author.length&&!s.selector.tags.length&&!s.selector.kind.length&&!s.selector.since&&!s.selector.until;
  for(const [id,value] of [["index-input",s?.max_input_tokens??40000],["index-output",s?.max_output_tokens??16384],
      ["index-documents",s?.max_documents??64],
      ["index-daily",schedule?.max_batches_per_day??10],
      ["index-total-documents",manual?(manual.max_sources??""):20],
      ["index-batches",manual?(manual.max_batches??""):""]]){
    if(scheduleOnly&&["index-total-documents","index-batches"].includes(id))continue;
    field(id).value=String(value);
  }
  loadIndexInterval(schedule?.interval_seconds??4*3600);
  if(!field("dossier-model").value)setModelSelection("dossier",modelSelection("index"));
  renderModelCatalog();
  markScopeUnchecked();
}
function modelOptions() {
  return {model:modelSelection("index"),max_input_tokens:numberOf("index-input"),
    max_output_tokens:numberOf("index-output")};
}
function scopeOptions() {
  // Manual preferences are independent of schedule revision changes.
  const prior=indexInheritedScope;
  return {author:linesOf("index-authors").map(name=>searchAuthor("index-author-pick",name)),tags:linesOf("index-tags"),
    kind:field("index-kind").value==="__saved__"?prior?.kind||[]:field("index-kind").value?[field("index-kind").value]:[],since:prior?.since||null,until:prior?.until||null,
    all_sources:field("index-all").checked};
}
function batchOptions() {
  return {...modelOptions(),...scopeOptions(),max_documents:numberOf("index-documents")};
}
function markScopeUnchecked(){
  const scope=scopeOptions(),extra=field("index-extra-scope");
  const parts=[scope.since?"Since "+scope.since:"",scope.until?"Until "+scope.until:""].filter(Boolean);
  extra.hidden=!parts.length;extra.textContent=parts.length?"Also using saved selection filters: "+parts.join(" · "):"";
  field("index-scope-result").textContent="Check matching documents before running.";
}
async function checkIndexScope(scope=scopeOptions()){
  const any=scope.author.length||scope.tags.length||scope.kind.length||scope.since||scope.until;
  if(scope.all_sources&&any)throw Error("Clear the document filters or uncheck all documents.");
  if(!scope.all_sources&&!any)throw Error("Choose a document filter, or explicitly select all documents.");
  const result=await call(indexEndpoint("scope"),scope);
  const el=field("index-scope-result");el.replaceChildren();
  if(result.catalog_missing)badge(el,result.catalog_missing+" catalog projections need reconciliation","warn");
  else if(!result.matched)badge(el,"No matching documents","warn");
  else if(!result.unindexed)badge(el,"All matching documents already indexed","good");
  else badge(el,formatNumber(result.unindexed)+" ready to index","good");
  append(el,"span"," "+formatNumber(result.matched)+" matched · "+formatNumber(result.indexed)+" already indexed"+
    (result.awaiting_reindex_review?" · "+formatNumber(result.awaiting_reindex_review)+" awaiting reindex review":""));
  return result;
}
for(const id of ["index-authors","index-tags","index-all","index-kind"])field(id).addEventListener("input",markScopeUnchecked);
field("index-kind").addEventListener("change",()=>{if(field("index-kind").value)field("index-all").checked=false;markScopeUnchecked();});
function addIndexAuthor(){
  const pick=field("index-author-pick");
  const author=searchAuthor(pick.id,pick.value,{knownOnly:true});
  if(!author)return;
  const authors=linesOf("index-authors");
  if(!authors.includes(author))field("index-authors").value=[...authors,author].join("\n");
  field("index-all").checked=false;pick.value="";markScopeUnchecked();
}
field("index-author-pick").onchange=addIndexAuthor;
field("index-author-pick").onkeydown=event=>{if(event.key==="Enter"){event.preventDefault();addIndexAuthor();}};
field("index-check-scope").onclick=report(()=>checkIndexScope());
function runReason(reason){
  return ({scope_exhausted:"All selected document versions classified.",snapshot_changed:"Some selected versions changed, were withdrawn or were indexed elsewhere.",batch_limit:"Model-call limit reached.",
    operator_stop:"Stopped at your request.",operator_cancelled:"Cancelled by operator. No further batches in this run will start.",
    source_changed:"A document changed during indexing.",blocked_sources:"Remaining documents need attention. Run doc index preflight to check local notes, or review section/input limits.",publication_pending:"Classifications are committed; publish the remaining notes without another model call.",
    provider_error:"Model request failed.",invalid_response:"Model response failed validation.",publication_failed:"Classification committed, but note publication needs attention.",
    prepare_failed:"Could not prepare the next batch. Check scope, credentials and taxonomy/input budget.",
    interrupted:"Job was interrupted."})[reason]||humanLabel(reason||"");
}
function failureSummary(value){
  return value.provider_hint||value.diagnostic_hint||runReason(value.error_code||value.reason);
}
function renderJobFailure(parent,value,{showId=true}={}){
  const code=value.provider_detail||value.diagnostic_code||value.error_code||value.reason;
  if(!code)return;
  const block=append(parent,"div","");block.className="job-failure-detail";
  append(block,"strong",humanLabel(code));
  append(block,"p",failureSummary(value));
  const meta=[
    value.provider_cli_issue&&humanLabel(value.provider_cli_issue),
    value.provider_cli_setting&&"Setting: "+value.provider_cli_setting,
    value.provider_response_issue&&"Response: "+humanLabel(value.provider_response_issue),
    value.provider_http_status!=null&&"HTTP "+value.provider_http_status,
    value.provider_exit_status!=null&&"Exit status "+value.provider_exit_status,
    value.provider_output_tokens!=null&&formatNumber(value.provider_output_tokens)+" output tokens",
    value.provider_output_budget!=null&&formatNumber(value.provider_output_budget)+" output budget",
    value.source_count!=null&&formatNumber(value.source_count)+" selected documents"
  ].filter(Boolean);
  if(meta.length)quietText(block,meta.join(" · "));
  if(!value.provider_hint&&!value.diagnostic_hint&&value.error_code==="provider_error")
    quietText(block,"No further diagnostic was retained. Use a synthetic provider check before retrying.");
  if(showId&&(value.id||value.job_id))quietText(block,"Job: "+(value.id||value.job_id)).classList.add("job-identifier");
}
function elapsedLabel(seconds){
  if(seconds==null||!Number.isFinite(seconds)||seconds<0)return "—";
  if(seconds<1)return seconds.toLocaleString(undefined,{maximumFractionDigits:2})+" s";
  const total=Math.floor(seconds),hours=Math.floor(total/3600),minutes=Math.floor(total%3600/60),secs=total%60;
  return (hours?hours+"h ":"")+(minutes||hours?minutes+"m ":"")+secs+"s";
}
function rateLabel(rate){
  return rate==null||!Number.isFinite(rate)?"—":rate.toLocaleString(undefined,{maximumFractionDigits:2});
}
function usageLabel(tokens,measured,total){
  return tokens==null?"Not reported":formatNumber(tokens)+(measured<total?" ("+measured+"/"+total+" batches)":"");
}
function runMetrics(parent,items){
  const box=append(parent,"div","");box.className="count-strip throughput-metrics";
  for(const [label,value,emphasis] of items){
    const metric=append(box,"div","");
    if(emphasis)metric.className="run-count-metric";
    append(metric,"span",label);append(append(metric,"div",""),"strong",value);
  }
}
let historyRequest=0;
function clearReindexHistory(){
  ++historyRequest;const panel=field("reindex-history-detail");panel.replaceChildren();panel.hidden=true;
}
async function openReindexHistory(jobId){
  if(!await canReloadReview())return;
  await showIndexTab("index-history-view");
  const sequence=++historyRequest,collection=selectedCollection;
  const data=await call(indexEndpoint("reindex-history/")+jobId);
  if(sequence!==historyRequest||collection!==selectedCollection||activeIndexTab!=="index-history-view"||activePage!=="index-page")return;
  const panel=field("reindex-history-detail");panel.replaceChildren();panel.hidden=false;
  const heading=append(panel,"div","");heading.className="section-heading";
  append(heading,"h3","Reindex comparison");button(heading,"Close",clearReindexHistory,"quiet");
  for(const item of data.items){
    const block=append(panel,"section","");block.className="review-document";
    const title=append(block,"div","");title.className="status-title";
    append(title,"h4",item.title);badge(title,humanLabel(item.state));
    renderReindexSummaries(block,item);
    quietText(block,"Original model proposal");
    renderSnapshotTags(block,item.before_tags,item.proposed_tags);
    if(item.approved_tags&&JSON.stringify(item.approved_tags)!==JSON.stringify(item.proposed_tags)){
      quietText(block,"Final approved changes");renderSnapshotTags(block,item.before_tags,item.approved_tags);
    }
  }
  if(!data.items.length)emptyState(panel,"No retained comparisons for active documents.");
  panel.scrollIntoView({block:"nearest"});
}
function renderJobTable(panel,jobs){
  const headers=["Kind","Model","State","Started","Elapsed","Indexed","Docs/min","Input / output","Error details"];
  const rows=jobs.map(j=>[j.reindex_count?"Reindex":j.section_mode==="section"?"Section":j.section_mode==="final"?"Final synthesis":humanLabel(j.kind),j.model,j.state,dateStamp(j.created_at),
    sortCell(elapsedLabel(j.elapsed_seconds),j.elapsed_seconds),j.kind==="classify"&&j.state==="succeeded"?tableCount(j.indexed_count):"—",
    sortCell(rateLabel(j.documents_per_minute),j.documents_per_minute),
    sortCell((j.input_tokens==null?"—":formatNumber(j.input_tokens))+" / "+(j.output_tokens==null?"—":formatNumber(j.output_tokens)),j.input_tokens),"—"]);
  indexTable(panel,headers,rows,(row,i)=>{
    const job=jobs[i],cell=row.lastElementChild;
    const stateCell=row.children[2];stateCell.replaceChildren();badge(stateCell,job.state);
    if(job.error_code){cell.replaceChildren();renderJobFailure(cell,job);}
    else if(job.reindex_count){cell.replaceChildren();button(cell,"View tag diff ("+job.reindex_count+")",()=>openReindexHistory(job.id),"quiet").dataset.indexFocus="job-"+job.id;}
  });
}
function renderRecentThroughput(s){
  const panel=field("index-throughput");panel.replaceChildren();
  const stats=s.recent_throughput||[],contract=s.recent_contract||[];
  panel.hidden=false;
  panelHeading(panel,"Model performance");
  const facts=connectorFacts(panel,[["Failed jobs (retained)",formatNumber(s.jobs.failed||0)],
    ["Reported input / output tokens",formatNumber(s.usage.input_tokens||0)+" / "+formatNumber(s.usage.output_tokens||0)],
    ["Reported provider cost",s.usage.priced_batches?s.usage.reported_cost.toLocaleString(undefined,{maximumFractionDigits:6})+" · "+s.usage.priced_batches+" priced jobs":"Not reported"]]);
  facts.lastElementChild.title="Reported provider cost only; not a complete bill.";
  if(stats.length){
    append(panel,"h4","Recent batch throughput");
    quietText(panel,"Successful classification batches among the 20 most recent jobs · section-only work contributes time, not documents.");
    const table=append(panel,"div","");table.className="table-scroll";
    indexTable(table,["Model","Batches","Indexed","Batch time","Mean batch","Docs/min"],
      stats.map(m=>[m.model,tableCount(m.batches),tableCount(m.indexed),sortCell(elapsedLabel(m.elapsed_seconds),m.elapsed_seconds),
        sortCell(elapsedLabel(m.average_batch_seconds),m.average_batch_seconds),sortCell(rateLabel(m.documents_per_minute),m.documents_per_minute)]));
  }
  if(contract.length){
    const section=append(panel,"section","");if(stats.length)section.className="index-flat-section";
    append(section,"h4","Recent response validation");
    quietText(section,"Protocol-valid vs invalid responses in the same job window. The rate excludes other failures and does not measure semantic quality.");
    const table=append(section,"div","");table.className="table-scroll";
    indexTable(table,["Model","Validated","Invalid response","Other failures","Valid %"],
      contract.map(m=>[m.model,tableCount(m.validated),tableCount(m.invalid),tableCount(m.other_failed),
        m.validation_percent==null?"—":sortCell(rateLabel(m.validation_percent)+"%",m.validation_percent)]));
  }
}
function withIndexFocus(change){
  const key=document.activeElement?.dataset.indexFocus;
  return preserveViewport(()=>{
    const result=change();
    if(key){
      const target=[...field("index-page").querySelectorAll("[data-index-focus]")].find(el=>el.dataset.indexFocus===key&&el.getClientRects().length&&!el.disabled);
      target?.focus({preventScroll:true});
    }
    return result;
  });
}
function renderManualRun(s){return withIndexFocus(()=>renderManualRunContent(s));}
function syncIndexProgressNotices(s){
  const run=s.manual_run,active=["running","stopping"].includes(run?.state);
  const previous=progressNotices.get("index:run");
  if(previous&&run?.run_id!==previous.runId)removeProgressNotice("index:run");
  if(run&&(active||run.run_id===previous?.runId)){
    const label=run.refresh?"Reindexing documents":"Indexing documents";
    const state=active?"running":run.state==="completed"?"completed":run.state==="stopped"?"paused":"failed";
    const detail=run.state==="stopping"?"Finishing the current batch":active?run.job_id?"Processing current batch":"Preparing next batch":
      humanLabel(run.state)+(run.reason?" · "+runReason(run.reason):"");
    progressNotice("index:run",label,{state,detail,value:run.indexed,total:run.selected,
      at:run.finished_at||run.started_at,timeLabel:run.finished_at?"Finished":"Started"});
    const notice=progressNotices.get("index:run");if(notice)notice.runId=run.run_id;
  }
  const job=s.running_job,tracked=progressNotices.get("index:job");
  if(active){removeProgressNotice("index:job");return;}
  if(job){
    if(tracked&&tracked.jobId!==job.id)removeProgressNotice("index:job");
    const label=job.kind==="dossier"?"Generating dossier":job.kind==="consolidate"?"Preparing taxonomy review":"Indexing documents";
    progressNotice("index:job",label,{detail:"Processing current job",at:job.started_at||job.created_at,timeLabel:job.started_at?"Started":"Queued"});
    const notice=progressNotices.get("index:job");if(notice)notice.jobId=job.id;
  }else if(tracked?.state==="running"&&s.recent_jobs){
    const finished=s.recent_jobs.find(j=>j.id===tracked.jobId);
    if(finished)progressNotice("index:job",tracked.heading.textContent,{
      state:finished.state==="succeeded"?"completed":"failed",detail:humanLabel(finished.state),
      at:finished.finished_at,timeLabel:"Finished"});
    else removeProgressNotice("index:job");
  }
}
function renderManualRunContent(s){
  const panel=field("index-run-status");panel.replaceChildren();
  const latest=s.manual_run,active=latest&&["running","stopping"].includes(latest.state);
  field("index-build").disabled=!!(runSubmitting||active||s.running_job||s.schedule?.enabled);
  field("index-build-all").disabled=field("index-build").disabled;
  const availability=field("index-run-availability");
  availability.textContent=s.schedule?.enabled?"Pause recurring indexing before starting a manual run.":
    active||s.running_job?"An indexing job is already in progress.":"";
  availability.hidden=!availability.textContent;
  const run=active||(!s.running_job&&activeIndexTab==="index-build-view")?latest:null;
  // Keep the completed run on the build tab, not above the review workspace.
  panel.hidden=!(run||s.running_job||s.publication_intents);
  if(panel.hidden)return;
  const {header:head,identity:title}=panelHeading(panel,run?.refresh?(active?"Reindexing activity":"Last reindexing run"):run&&!active?"Last indexing run":"Indexing activity");
  badge(title,active?run.state:s.running_job?"running":run?.state||"idle",active?"accent":run?.state==="failed"?"danger":run?.state==="blocked"?"warn":run?.state==="completed"?"good":"neutral");
  if(run){
    quietText(panel,run.model+" · "+formatNumber(run.selected)+" selected documents"+(run.max_batches===null?"":" · "+run.max_batches+" model-call limit"));
    meter(panel,run.refresh?"Reindex proposals prepared (total)":"Documents completed (total)",
      run.indexed,run.selected).classList.add("run-total-meter");
    const metrics=[
      ["Elapsed (whole run)",elapsedLabel(run.elapsed_seconds)],
      ["Documents / minute",rateLabel(run.documents_per_minute)],
      ["Input / output tokens (reported)",usageLabel(run.input_tokens,run.input_measured_batches,run.completed_batches)+" / "+
        usageLabel(run.output_tokens,run.output_measured_batches,run.completed_batches)]
    ];
    if(run.estimated_remaining_seconds!=null)metrics.push(["Estimated remaining",elapsedLabel(run.estimated_remaining_seconds)]);
    runMetrics(panel,metrics);
    quietText(panel,formatNumber(run.completed_batches)+" completed · "+formatNumber(run.attempted_batches)+" attempted batches"+
      (run.max_batches===null?"":" / "+run.max_batches)+
      (run.section_batches?" · "+formatNumber(run.section_batches)+" section-only batches":"")+
      (run.job_id?" · Processing current batch":run.state==="running"?" · Preparing next batch":""));
    quietText(panel,"Whole-run rate includes preparation, inference, writer settlement and publication. Token totals cover reported usage of successful batches only."+
      (run.estimated_remaining_seconds!=null?" Estimated remaining time assumes the current average rate.":""));
    if(!active&&run.finished_at)quietText(panel,dateStamp(run.finished_at,"Finished "));
    if(run.reason){
      const failedJob=run.last_job_id&&s.recent_jobs.find(j=>j.id===run.last_job_id&&j.state==="failed");
      if(run.state==="failed"||run.state==="blocked")
        renderJobFailure(panel,run.provider_hint||run.diagnostic_hint?{...failedJob,...run,id:run.last_job_id}:failedJob||run);
      else append(panel,"p",run.refresh&&run.reason==="scope_exhausted"?"All selected documents proposed for review. Active classifications are unchanged until approval.":runReason(run.reason));
    }
    if(run.refresh&&run.oversized?.length){
      quietText(panel,"Blocked documents retain their previous classification.");
      const details=collapsible(panel,"Blocked selected versions ("+run.oversized.length+")");
      tableRows(details,"Blocked selected versions",["Version","Reason","Estimated tokens"],run.oversized.map(item=>[
        item.version_id,humanLabel(item.reason),tableCount(item.estimated_tokens)]));
    }
  }else quietText(panel,s.running_job?"A semantic job is running.":"No manual run in progress.");
  const batchId=s.running_job?.id||run?.last_job_id;
  const job=batchId?s.recent_jobs.find(j=>j.id===batchId):null;
  if(job){
    const current=job.id===s.running_job?.id;
    const label=current?"Current batch":"Last batch";
    quietText(panel,dateStamp(job.created_at,label+" · "+(run?.refresh?"Reindex":humanLabel(job.kind))+" · "+job.model+" · "));
    const metrics=[];
    if(job.kind==="classify"){
      const count=job.source_count==null||job.indexed_count==null?"—":
        formatNumber(job.indexed_count)+" / "+formatNumber(job.source_count);
      metrics.push(["Documents completed ("+label.toLowerCase()+")",count,true]);
    }else metrics.push(["Documents in batch",job.source_count==null?"—":formatNumber(job.source_count)]);
    metrics.push([label+" elapsed",elapsedLabel(job.elapsed_seconds)]);
    runMetrics(panel,metrics);
    if(job.kind==="classify"&&job.state==="running")
      quietText(panel,"Document counts advance when the complete batch result is validated.");
    else if(job.section_mode==="section"&&job.state==="succeeded")
      quietText(panel,"Section completed; the document is not yet finalized.");
  }
  if(active){
    const action=button(head,run.stop_requested?
      (run.reason==="operator_cancelled"?"Cancellation requested":"Stopping…"):"Cancel run",async()=>{
      if(!await confirmInline("Cancel this run? Completed batches are kept, any in-flight result is discarded, and no more batches start. Requests already sent may still incur charges.","Cancel run"))return;
      await call(indexEndpoint("stop-run"),{run_id:run.run_id,cancel_current:true});await indexDashboard(false);
    },"danger");
    action.disabled=run.stop_requested;action.dataset.indexFocus="cancel-run";
  }else if(s.running_job){
    button(head,"Cancel current job",async()=>{
      if(!await confirmInline("Cancel this job's result? A request already sent may still incur charges.","Cancel job"))return;
      await call(indexEndpoint("cancel"),{job_id:s.running_job.id});await indexDashboard(false);
    },"danger").dataset.indexFocus="cancel-job";
  }
  if(s.publication_intents&&!s.running_job)badge(title,"Unfinished publication","warn");
}
// Only destructive/discard decisions need a second explicit action. Keep it
// inside the dashboard and cancel it if the operator navigates away.
let pendingIndexConfirmation=null;
function cancelIndexConfirmation(){
  if(pendingIndexConfirmation)pendingIndexConfirmation(false);
}
function confirmInline(message,label="Confirm"){
  cancelIndexConfirmation();
  const panel=field("index-confirmation"),collection=selectedCollection,page=activePage,tab=activeIndexTab;
  panel.replaceChildren();panel.hidden=false;
  append(panel,"p",message);
  const actions=append(panel,"div","");actions.className="toolbar";
  return new Promise(resolve=>{
    const finish=accepted=>{
      pendingIndexConfirmation=null;panel.hidden=true;panel.replaceChildren();
      resolve(accepted&&collection===selectedCollection&&page===activePage&&tab===activeIndexTab);
    };
    pendingIndexConfirmation=finish;
    button(actions,label,()=>finish(true),"primary");
    button(actions,"Cancel",()=>finish(false),"quiet");
    panel.scrollIntoView({block:"nearest"});
  });
}
function renderIndexCoverage(s){
  const panel=field("index-progress");panel.replaceChildren();
  const {header,identity}=panelHeading(panel,"Semantic indexing coverage");
  const active=!!s.running_job||["running","stopping"].includes(s.manual_run?.state);
  badge(identity,s.catalog_missing?"Reconciliation needed":active?"Running":s.unindexed?"Work remaining":s.active_sources?"Up to date":"No documents",
    s.catalog_missing?"danger":active?"info":s.unindexed||!s.active_sources?"neutral":"good");
  button(header,"Open review",()=>showIndexTab("index-review-view"),"quiet").dataset.indexFocus="open-review";
  const coverage=formatNumber(s.indexed)+" / "+formatNumber(s.active_sources)+(s.active_sources?" · "+Math.round(s.indexed/s.active_sources*100)+"%":"");
  meter(panel,"Indexed documents",s.indexed,s.active_sources,coverage);
  const counts=countsRow(panel,{unindexed:s.unindexed,partial_documents:s.partial_sources,approved_topics:s.topics,
    provisional_topics:s.provisional_topics,pending_reviews:s.pending_review_documents,reindex_proposals:s.pending_reindex_documents},
    {unindexed:"Awaiting classification",partial_documents:"Partial documents",pending_reviews:"Documents awaiting review"});
  counts.classList.add("index-coverage-strip");
  if(s.pending_review_documents)counts.querySelector('[data-metric="pending_reviews"]').classList.add("warning-text");
  if(s.pending_reindex_documents)counts.querySelector('[data-metric="reindex_proposals"]').classList.add("warning-text");
  if(s.catalog_missing){
    const row=append(panel,"div","");row.className="overview-alert";row.dataset.tone="danger";
    const marker=append(row,"span","!");marker.className="overview-alert-marker";marker.setAttribute("aria-hidden","true");
    append(row,"strong",formatNumber(s.catalog_missing)+" documents lack verified catalog projections.");
    button(row,"Inspect operations",()=>showPage("operations-page"),"quiet").dataset.indexFocus="index-reconcile";
  }
  if(s.schedule&&overviewIndexFailures.has(s.schedule.last_status)){
    const row=append(panel,"div","");row.className="overview-alert";row.dataset.tone="warn";
    const marker=append(row,"span","!");marker.className="overview-alert-marker";marker.setAttribute("aria-hidden","true");
    append(row,"strong","Recurring indexing · "+humanLabel(s.schedule.last_status));
    button(row,"Inspect schedule",()=>field("index-schedule-heading").scrollIntoView({block:"start"}),"quiet").dataset.indexFocus="inspect-schedule";
  }
  const publication=field("index-publication-status");publication.replaceChildren();
  const {identity:pubTitle}=panelHeading(publication,"Note publication & views","h4");
  badge(pubTitle,s.publication_intents&&!active?"Needs attention":s.pending_publication||s.stale_projections?"Pending":!s.published?"No published notes":s.views?.enabled&&!s.views.complete?"Refresh needed":"Current",
    s.publication_intents&&!active||s.stale_projections?"warn":s.pending_publication||!s.published||s.views?.enabled&&!s.views.complete?"neutral":"good");
  countsRow(publication,{pending_publication:s.pending_publication,published:s.published,stale_notes:s.stale_projections});
  quietText(publication,"Topic and author views: "+(!s.views?.enabled?"Not enabled":s.views.complete?"Complete":"Refresh needed"));
}
function renderIndexSchedule(s){
  const config=field("index-schedule"),actions=field("index-schedule-actions");
  config.replaceChildren();actions.replaceChildren();
  const scheduleTitle=field("index-schedule-heading");scheduleTitle.querySelector(".state-pill")?.remove();
  const q=s.schedule;
  const save=field("index-schedule-config").querySelector("button[type=submit]");
  save.disabled=!!q?.enabled;
  save.title=q?.enabled?"Pause recurring indexing before replacing its saved settings.":"";
  field("index-load-config").disabled=!q;
  if(!q){badge(scheduleTitle,"Not configured");quietText(config,"No automatic schedule configured.");return;}
  const failed=overviewIndexFailures.has(q.last_status);
  badge(scheduleTitle,failed?"Needs attention":q.enabled?"Active":"Paused",failed?"warn":q.enabled?"good":"neutral");
  const control=button(actions,q.enabled?"Pause indexing":"Resume indexing",async()=>{
    await call(indexEndpoint("control"),{revision:q.revision,action:q.enabled?"pause":"resume",allow_hosted:!q.enabled});
    await indexDashboard(false);
    if(indexFormRevision===q.revision)indexFormRevision=indexState.schedule.revision;
  });
  control.dataset.indexFocus="index-schedule-control";
  connectorFacts(config,[["Model",q.model],["Documents per batch",formatNumber(q.max_documents)],
    ["Input / output token limits",formatNumber(q.max_input_tokens)+" / "+formatNumber(q.max_output_tokens)],
    ["Last status",humanLabel(q.last_status)],
    ["Next check",q.enabled&&q.due_at?overviewDue(q.due_at,Date.now()):"Not scheduled"],
    ["Daily attempted batches",formatNumber(q.attempts_today)+" / "+formatNumber(q.max_batches_per_day)+(q.usage_day?" · "+q.usage_day:"")],
    ["Interval",elapsedLabel(q.interval_seconds)]]);
  quietText(config,"Scope: "+(q.selector.author.join(", ")||"all authors")+
    (q.selector.tags.length?" · tags "+q.selector.tags.join(", "):"")+
    (q.selector.kind.length?" · kinds "+q.selector.kind.join(", "):"")+
    (q.selector.since?" · since "+q.selector.since:"")+(q.selector.until?" · until "+q.selector.until:""));
  const failedJob=!q.enabled&&s.recent_jobs.find(j=>j.id===q.last_job_id&&j.state==="failed");
  if(failedJob)renderJobFailure(config,failedJob);
  if(!q.enabled)quietText(config,"Resuming authorizes recurring requests to "+q.model+"; provider charges may apply.");
}
let indexActivityDays=1,indexActivityRendered=null;
function indexActivityVisible(){
  return activePage==="index-page"&&activeIndexTab==="index-build-view"&&selectedCollection&&!sessionSuspended&&!document.hidden;
}
function renderIndexActivity(pulse){
  const panel=field("index-activity"),now=Date.parse(pulse.as_of);
  const focus=panel.contains(document.activeElement)?document.activeElement.dataset.overviewFocus:null;
  preserveViewport(()=>{
    panel.replaceChildren();delete panel.dataset.stale;
    const {header}=panelHeading(panel,"Indexing activity");
    activityPeriods(header,pulse.days,selectIndexActivityPeriod);
    quietText(panel,dateStamp(pulse.as_of,"Updated ")).classList.add("index-activity-updated");
    runMetrics(panel,[["Whole-document passes · "+overviewPeriod(pulse.days),formatNumber(overviewSum(pulse.buckets,"indexed")),true],
      ["Last successful classification job",overviewAge(pulse.last_indexed_batch,now)]]);
    renderOverviewChart(panel,pulse,"index-activity","Completed indexing",indexedActivitySeries,"Document passes");
  });
  if(focus)[...panel.querySelectorAll("[data-overview-focus]")].find(el=>el.dataset.overviewFocus===focus)?.focus({preventScroll:true});
}
function selectIndexActivityPeriod(days){
  if(days===indexActivityDays&&indexActivityRendered)return;
  indexActivityDays=days;
  return refreshIndexActivity(false,{selection:true});
}
async function refreshIndexActivity(force=false,{selection=false}={}){
  if(!indexActivityVisible())return;
  const panel=field("index-activity"),snapshot=activitySnapshot(indexEndpoint("activity"));
  if(panel.dataset.scope!==snapshot.scope){
    indexActivityRendered=null;
    panel.dataset.scope=snapshot.scope;delete panel.dataset.stale;panel.replaceChildren();
    panelHeading(panel,"Indexing activity");quietText(panel,"Loading activity…");
  }
  function show(){
    const pulse=snapshot.data?.periods[indexActivityDays];
    if(pulse&&pulse!==indexActivityRendered){
      renderIndexActivity(pulse);indexActivityRendered=pulse;
    }
    if(snapshot.error){
      panel.dataset.stale="true";
      const status=panel.querySelector(".index-activity-updated");
      if(status)status.textContent="Activity unavailable · showing last confirmed information";
      else if(!panel.querySelector(".overview-periods"))preserveViewport(()=>{
        panel.replaceChildren();const {header}=panelHeading(panel,"Indexing activity");
        activityPeriods(header,indexActivityDays,selectIndexActivityPeriod);
        emptyState(panel,"Could not load indexing activity.");
        button(panel,"Retry",()=>refreshIndexActivity(true));
      });
    }
  }
  show();
  if(selection&&snapshot.data)return;
  const load=loadActivitySnapshot(snapshot,force||selection);
  if(snapshot.loading)panel.setAttribute("aria-busy","true");
  if(!load)return;
  if(await load&&currentActivitySnapshot(snapshot)){
    panel.removeAttribute("aria-busy");
    if(indexActivityVisible())show();
  }
}

async function indexStatus() {
  const scope=undoScope();
  const updated=field("index-updated");
  let s;
  try{s=await call(indexEndpoint("status"));}
  catch(error){
    if(scope===undoScope()){
      updated.dataset.stale="true";
      updated.textContent="Status unavailable · showing last confirmed information";
    }
    throw error;
  }
  if(scope!==undoScope())return s;
  const prior=indexState?.manual_run,run=s.manual_run;
  indexState=s;
  syncIndexProgressNotices(s);
  if(activePage!=="index-page")return s;
  if(prior&&run&&prior.run_id===run.run_id&&["running","stopping"].includes(prior.state)&&
      ["completed","stopped"].includes(run.state)&&activePage==="index-page"&&activeIndexTab==="index-build-view")
    field("status").textContent=(run.refresh?"Reindexing ":"Indexing ")+run.state+" · "+formatNumber(run.indexed)+(run.refresh?" proposals prepared.":" documents indexed.");
  withIndexFocus(()=>{
    delete updated.dataset.stale;
    updated.textContent="Updated "+pollTime(new Date());
    renderIndexCoverage(s);
    const count=field("review-nav-count");const reviewCount=s.pending_review_documents+s.pending_reindex_documents;
    count.hidden=!reviewCount;count.textContent=formatNumber(reviewCount);
    renderManualRunContent(s);
    renderRecentThroughput(s);
    renderIndexSchedule(s);
    renderJobTable(field("index-history"),s.recent_jobs);
    renderJobTable(field("index-recent"),s.recent_jobs.slice(0,5));
    updateReviewStatus(s);
  });
  void refreshIndexActivity();
  return s;
}
async function authorCoverage(offset=0) {
  const data=await call(indexEndpoint("authors")+"?limit=50&offset="+offset);
  const panel=field("index-author-coverage");
  indexTable(panel,["Author","Indexed / total","Unindexed","Failed unindexed","Stale notes"],
    data.items.map(a=>[a.display,a.indexed+" / "+a.sources,a.unindexed,a.failed_unindexed,a.stale_projections]),(row,i)=>{
    const cell=row.firstElementChild,author=data.items[i];cell.replaceChildren();
    button(cell,author.display,()=>{
      const authors=linesOf("index-authors");
      if(!authors.includes(author.author_key))field("index-authors").value=[...authors,author.author_key].join("\n");
      field("index-all").checked=false;markScopeUnchecked();
      field("index-authors").focus();
    },"quiet");
  });
  authorNext=data.next_offset;field("index-authors-next").hidden=authorNext===null;
}
let authorReviewOffset=0,authorReviewNext=null,authorReviewGeneration=0,authorReviewBusy=false;
async function authorIdentityReview(offset=0){
  const generation=++authorReviewGeneration;
  const panel=field("author-review-results");
  panel.setAttribute("aria-busy","true");
  field("author-review-summary").textContent="Scanning registered author metadata…";
  try{
    const q=new URLSearchParams({limit:"25",offset:String(offset),view:field("author-review-view").value,
      query:searchAuthor("author-review-query")});
    const data=await call(indexEndpoint("author-review")+"?"+q);
    if(generation!==authorReviewGeneration)return;
    authorReviewOffset=offset;authorReviewNext=data.next_offset;
    field("author-review-summary").textContent=formatNumber(data.total)+" matching results · "+formatNumber(data.unresolved)+" unresolved name groups · "+
      formatNumber(data.mapped)+" approved mappings · "+formatNumber(data.known_accounts)+" evidenced accounts";
    panel.replaceChildren();
    for(const group of data.items){
      const card=append(panel,"section","");card.className="author-identity-card";
      const head=append(card,"div","");head.className="status-title";
      append(head,"h3",group.display);
      badge(head,group.mapping?"Mapped":group.candidate_count===1?"Suggested match":group.candidate_count?"Ambiguous name":"No exact match",
        group.mapping?"good":group.candidate_count>1?"warn":"neutral");
      quietText(card,formatNumber(group.sources)+" display-name-only screenshots");
      if(group.mapping)quietText(card,"Approved mapping → "+group.mapping.display);
      const evidence=append(card,"div","");evidence.className="toolbar";
      if(group.sample)button(evidence,"Inspect screenshot",()=>openCapturedDocument(group.sample.source_id,group.sample.version_id),"quiet");
      if(group.candidates.length){
        append(card,"h4","Matching account evidence");
        const matches=append(card,"div","");matches.className="author-match-list";
        for(const account of group.candidates){
          const line=append(matches,"div","");line.className="author-match";
          const left=append(line,"div","");append(left,"strong",account.display);
          quietText(left,formatNumber(account.sources)+" registered documents with @"+account.handle);
          const actions=append(line,"div","");actions.className="toolbar";
          button(actions,"Inspect document",()=>openCapturedDocument(account.sample.source_id,account.sample.version_id),"quiet");
          if(!group.mapping)button(actions,"Select @"+account.handle,()=>{target.value="@"+account.handle;target.focus();},"quiet");
        }
        if(group.candidate_count>group.candidates.length)quietText(card,"More exact-name matches exist. Enter the correct evidenced handle manually.");
      }else if(!group.mapping)quietText(card,"No matching display name is recorded with a handle. Enter an existing handle if you recognize this account.");
      const form=append(card,"form","");form.className="toolbar author-merge-controls";
      const targetLabel=append(form,"label","Twitter account");
      const target=append(targetLabel,"input","");target.placeholder="@known_handle";target.maxLength=16;
      target.value=group.mapping?"@"+group.mapping.handle:group.candidate_count===1?"@"+group.candidates[0].handle:"";
      target.required=true;target.autocomplete="off";
      const commit=append(form,"button",group.mapping?"Update mapping":"Approve merge");commit.className="primary";commit.type="submit";
      form.onsubmit=report(async()=>{
        if(authorReviewBusy)return;
        const handle=target.value.trim().replace(/^@/,"").toLowerCase();
        if(!/^[a-z0-9_]{1,15}$/.test(handle))throw Error("Enter a valid Twitter handle.");
        if(!await confirmInline("Group "+group.display+" under @"+handle+" for these and future display-name-only screenshots in this collection? Accepted documents remain unchanged.","Approve mapping"))return;
        await changeAuthorMapping(group,handle);
      });
      if(group.mapping)button(form,"Undo mapping",async()=>{
        if(authorReviewBusy)return;
        if(!await confirmInline("Remove this author mapping and restore original author grouping for its screenshots?","Undo mapping"))return;
        await changeAuthorMapping(group,null);
      },"quiet");
    }
    if(!data.items.length)emptyState(panel,"No author groups in this view.");
    field("author-review-prev").hidden=offset===0;
    field("author-review-next").hidden=authorReviewNext===null;
  }catch(error){
    if(generation===authorReviewGeneration)field("author-review-summary").textContent="Author scan failed. Scan again to retry.";
    throw error;
  }finally{if(generation===authorReviewGeneration)panel.removeAttribute("aria-busy");}
}
async function changeAuthorMapping(group,handle){
  if(authorReviewBusy)return;
  authorReviewBusy=true;
  const controls=[...field("author-review-results").querySelectorAll("button,input")];
  for(const c of controls)c.disabled=true;
  try{
    const result=await call(indexEndpoint("author-merge"),{alias:group.alias,digest:group.digest,handle});
    field("status").textContent=(handle?"Author mapping approved. ":"Author mapping removed. ")+formatNumber(result.updated)+" screenshot projections updated."+
      (result.catalog_missing?" "+formatNumber(result.catalog_missing)+" missing projections require library reconcile.":"");
    markScopeUnchecked();field("dossier-detail").replaceChildren();
    await Promise.all([authorIdentityReview(0),authorCoverage(),dossierPanel()]);
  }finally{authorReviewBusy=false;for(const c of controls)c.disabled=false;}
}
field("author-review-filter").onsubmit=report(()=>authorIdentityReview(0));
field("author-review-view").onchange=report(()=>authorIdentityReview(0));
field("author-review-prev").onclick=report(()=>authorIdentityReview(Math.max(0,authorReviewOffset-25)));
field("author-review-next").onclick=report(()=>authorIdentityReview(authorReviewNext));
field("open-author-review").onclick=report(()=>showIndexTab("index-author-view"));
function topicDescription(topic){
  const description=topic.description.trim();
  const prefix="Operator-defined topic: ";
  if(!description.startsWith(prefix))return description;
  const value=description.slice(prefix.length).trim().toLowerCase();
  const leaf=topic.path.split("/").pop();
  return [topic.path,leaf,topic.label.toLowerCase()].includes(value)?"":description;
}
function renderIndexTopics() {
  const panel=field("index-topics");panel.replaceChildren();
  const q=field("index-topic-filter").value.trim().toLowerCase(),scope=field("taxonomy-filter").value;
  const matches=new Set(indexTopics.filter(t=>(scope==="all"||t.provisional===(scope==="provisional"))&&
    (!q||[t.path,t.label,topicDescription(t),...t.aliases].some(x=>x.toLowerCase().includes(q)))));
  field("taxonomy-count").textContent=(q||scope!=="all"?formatNumber(matches.size)+" of ":"")+plural(indexTopics.length,"topic");
  if(!matches.size){emptyState(panel,"No matching topics.");return;}
  const table=append(panel,"table",""),head=append(append(table,"thead",""),"tr","");
  table.className="tree-table";
  for(const name of ["Topic","Status","Assigned","Pending","Actions"])append(head,"th",name).scope="col";
  const body=append(table,"tbody","");
  const keys={Topic:t=>t.path,Status:t=>t.provisional?"proposed":"approved",Assigned:t=>t.direct_sources,
    Pending:t=>t.pending_sources,Actions:t=>t.provisional?"Approve":"Research"};
  desk.sortTable(table,panel.id,{rows:indexTopics,value:(topic,name)=>keys[name](topic),
    render:ordered=>DardaUI.renderTableTree(body,ordered,{path:topic=>topic.path,matches,render:renderTopic})});
  function renderTopic(row,label,topic,leaf){
    row.dataset.topicId=topic.id;
    button(label,leaf,()=>openTaxonomyEditor(topic),"tag-edit-link").setAttribute("aria-label","Edit topic "+topic.path);
    const description=topicDescription(topic);
    if(description)quietText(label,description);
    const statusCell=append(row,"td","");badge(statusCell,topic.provisional?"proposed":"approved",topic.provisional?"warn":"good");
    append(row,"td",String(topic.direct_sources));
    append(row,"td",String(topic.pending_sources));
    const actions=append(row,"td","");
    if(topic.provisional)button(actions,"Approve",async()=>{
      await topicMutation(indexTopicRevision,{topic_id:topic.id,action:"approve"});
    },"quiet");
    else button(actions,"Research",async()=>{
      field("research-topic").value=topic.path;field("dossier-topic").value=topic.path;
      field("research-author").value=linesOf("index-authors").length===1?linesOf("index-authors")[0]:"";
      field("dossier-author").value=field("research-author").value;
      if(!field("dossier-model").value)setModelSelection("dossier",modelSelection("index"));
      await showIndexTab("index-search-view");
    },"quiet");
  }
}
async function taxonomyPanel() {
  const scope=undoScope(),data=await call(indexEndpoint("topics"));
  if(scope!==undoScope())return;
  indexTopics=data.items;indexTopicRevision=data.revision;
  if(activeIndexTab==="index-taxonomy-view")renderIndexTopics();
  else field("index-topics").replaceChildren();
  field("research-topic-options").replaceChildren(...indexTopics.map(t=>new Option(
    [t.label,...(t.aliases||[])].filter(Boolean).join(" · "),t.path)));
  const proposals=await call(indexEndpoint("proposals"));
  if(scope!==undoScope())return;
  const panel=field("index-proposals");panel.replaceChildren();
  const names=new Map(indexTopics.map(t=>[t.id,t.path]));
  for(const item of proposals.items) {
    const row=append(panel,"section","");append(row,"h3",item.stale?"Stale merge proposal":"Review merge proposal");
    for(const merge of item.merges)append(row,"p",(names.get(merge.source_id)||merge.source_id)+" → "+
      (names.get(merge.target_id)||merge.target_id)+": "+merge.reason);
    const act=async action=>{
      if(action==="discard"&&!await confirmInline("Discard this merge proposal?","Discard proposal"))return;
      await call(indexEndpoint("proposal"),{proposal_id:item.proposal_id,digest:item.digest,action});
      await indexDashboard(false);
    };
    if(!item.stale)button(row,"Apply reviewed merges",()=>act("apply"));
    button(row,"Discard proposal",()=>act("discard"));
  }
}
async function dossierPanel(offset=0) {
  const data=await call(indexEndpoint("dossiers")+"?limit=50&offset="+offset);
  const panel=field("index-dossiers");panel.replaceChildren();
  for(const item of data.items) {
    const row=append(panel,"section","");
    append(row,"h3",item.topic+(item.author?" · "+item.author:" · all authors"));
    append(row,"p",item.state+(item.usable?"":" · evidence changed; synthesis hidden")+" · "+item.model+
      " · "+item.source_count+" input documents"+(item.current_source_count!==undefined?" / "+item.current_source_count+" current":""));
    if(item.usable)button(row,"Read cached synthesis",()=>dossierDetail(item.job_id));
    button(row,"Select for regeneration",()=>{
      field("dossier-topic").value=item.topic;field("dossier-author").value=item.author||"";
      setModelSelection("dossier",item.model);updateModelCatalogHints();
    });
  }
  if(!data.items.length)emptyState(panel,"No cached syntheses yet.");
  dossierNext=data.next_offset;field("index-dossiers-next").hidden=dossierNext===null;
}
async function dossierDetail(job) {
  const value=await call(indexEndpoint("dossiers/"+job)),panel=field("dossier-detail");
  panel.replaceChildren();
  append(panel,"h3","Cached synthesis");append(panel,"p",value.cache.state+" · "+value.cache.model);
  if(!value.synthesis){append(panel,"p","Evidence changed. Regenerate this dossier.");return;}
  const sources=new Map(value.sources.map(s=>[s.version_id,s]));
  const headings={overview:"Overview",arguments:"Principal arguments and mechanisms",
    development:"Developments over time",contradictions:"Contradictions and qualifications"};
  for(const [key,label] of Object.entries(headings)){
    if(!value.synthesis[key].length)continue;
    append(panel,"h3",label);
    for(const claim of value.synthesis[key]){
      const p=append(panel,"p",claim.text+" ");
      for(const vid of claim.versions){const s=sources.get(vid);if(s)link(p,s.title,
        "/api/v2/library/"+s.source_id+"/versions/"+s.version_id+"/markdown",true);}
    }
  }
}

// Taxonomy entries are cached in indexTopics; the model input budget
// rather than a fixed topic count bounds classification.
// Search, dropdown selection and tag editing make no requests per keystroke.
function updateReviewStatus(s) {
  const approveAll=field("semantic-review-approve-reindex");
  approveAll.hidden=!s.pending_reindex_documents;
  field("semantic-review-status").textContent=plural(s.pending_review_documents,"document")+" awaiting review"+
    (s.pending_reindex_documents?" · "+plural(s.pending_reindex_documents,"reindex proposal"):"")+" · "+
    plural(s.provisional_topics,"provisional topic")+(reviewRevision!==null&&reviewRevision!==s.taxonomy_revision?
      " · Review queue changed. Refresh before saving.":"");
  // Preserve an unsaved mode choice during polling, but never use a stale revision.
  const mode=field("semantic-review-mode");
  if(reviewSavedMode===null||mode.value===reviewSavedMode){
    mode.value=s.review_mode;reviewSavedMode=s.review_mode;reviewModeRevision=s.taxonomy_revision;
  }
}
let topicPickerSequence=0;
const validTopicPath=/^[a-z0-9]+(?:-[a-z0-9]+)*(?:\/[a-z0-9]+(?:-[a-z0-9]+)*)*$/;
function topicSearchRank(t,query){
  const q=query.toLowerCase(),words=q.replace(/[-/]+/g," ").split(/\s+/).filter(Boolean);
  const names=[t.path,t.label,...t.aliases].map(x=>x.toLowerCase());
  const leaf=t.path.split("/").pop();
  if(t.path===q)return 0;
  if(names.some(n=>n===q))return 1;
  if(leaf===q||t.path.startsWith(q)||leaf.startsWith(q))return 2;
  if(names.some(n=>n.includes(q)))return 3;
  if(words.every(word=>names.some(n=>n.includes(word))))return 4;
  return Infinity;
}
function topicPicker(parent,{allowNew=false,filter=()=>true,placeholder="Find a tag…",label="Select tag"}={},onPick) {
  const bar=append(parent,"div","");bar.className="topic-combobox";
  const wrap=append(bar,"div","");wrap.className="topic-combobox-input";
  const input=append(wrap,"input","");input.type="text";input.placeholder=placeholder;input.maxLength=240;
  input.autocomplete="off";input.spellcheck=false;
  input.setAttribute("aria-label",placeholder);input.setAttribute("role","combobox");
  input.setAttribute("aria-autocomplete","list");input.setAttribute("aria-expanded","false");
  const list=append(wrap,"div","");list.className="topic-suggestions";list.hidden=true;
  const listId="topic-suggestions-"+(++topicPickerSequence);
  list.id=listId;list.setAttribute("role","listbox");list.setAttribute("aria-label","Matching tags");
  input.setAttribute("aria-controls",listId);
  let options=[],active=-1,busy=false;
  const value=()=>input.value.trim().replace(/^#/,"").toLowerCase();
  function close(){
    list.hidden=true;input.setAttribute("aria-expanded","false");input.removeAttribute("aria-activedescendant");active=-1;
  }
  function highlight(n){
    active=n;
    list.querySelectorAll('[role="option"]').forEach((el,i)=>el.setAttribute("aria-selected",String(i===active)));
    const el=list.querySelectorAll('[role="option"]')[active];
    if(el){input.setAttribute("aria-activedescendant",el.id);el.scrollIntoView({block:"nearest"});}
    else input.removeAttribute("aria-activedescendant");
  }
  function choose(tag){
    return async()=>{
      if(busy)return;
      busy=true;add.disabled=true;input.disabled=true;
      try{await onPick(tag);input.value="";close();}
      finally{busy=false;input.disabled=false;add.disabled=false;}
      input.focus();close();
    };
  }
  function suggestions(){
    const q=value();list.replaceChildren();options=[];active=-1;
    if(!q){close();return;}
    const matches=indexTopics.filter(filter).map(t=>({t,rank:topicSearchRank(t,q)}))
      .filter(x=>Number.isFinite(x.rank)).sort((a,b)=>a.rank-b.rank||a.t.path.localeCompare(b.t.path));
    options=matches.slice(0,16).map(({t})=>({path:t.path,topic:t}));
    const exact=matches.filter(({t})=>[t.path,t.label,...t.aliases].some(n=>n.toLowerCase()===q));
    if(allowNew&&validTopicPath.test(q)&&!indexTopics.some(t=>t.path===q)&&!exact.length)
      options.push({path:q,create:true});
    options.forEach((o,i)=>{
      const el=append(list,"div","");el.className="topic-suggestion";el.id=listId+"-"+i;
      el.setAttribute("role","option");el.setAttribute("aria-selected","false");
      append(el,"span",o.create?'Create "'+o.path+'"':o.path).className="topic-suggestion-path";
      if(o.create)append(el,"small","New topic");
      else if(o.topic.provisional)append(el,"small","Proposed");
      // Pointer selection retains focus; the actual choice is explicit.
      el.addEventListener("mousedown",event=>event.preventDefault());
      el.addEventListener("click",report(choose(o.path)));
    });
    if(!options.length)quietText(list,"No matching tags.");
    else if(matches.length>16)quietText(list,formatNumber(matches.length)+" matches · type to narrow");
    list.hidden=false;input.setAttribute("aria-expanded","true");
    input.removeAttribute("aria-activedescendant");
  }
  const pick=async()=>{
    const q=value();
    if(active>=0&&options[active])return choose(options[active].path)();
    const exact=indexTopics.filter(filter).filter(t=>t.path===q);
    if(exact.length===1)return choose(exact[0].path)();
    const aliases=indexTopics.filter(filter).filter(t=>[t.label,...t.aliases].some(n=>n.toLowerCase()===q));
    if(aliases.length===1)return choose(aliases[0].path)();
    if(aliases.length>1)throw Error("Choose the exact topic from the suggestions.");
    if(options.length===1)return choose(options[0].path)();
    if(allowNew&&validTopicPath.test(q)&&!options.some(o=>!o.create))return choose(q)();
    suggestions();throw Error("Choose a matching tag or the explicit Create option.");
  };
  const add=button(bar,allowNew?"Add tag":label,pick);
  add.addEventListener("mousedown",event=>event.preventDefault());
  input.addEventListener("focus",suggestions);
  input.addEventListener("input",suggestions);
  input.addEventListener("blur",()=>close());
  input.addEventListener("keydown",event=>{
    if(event.key==="Escape"){event.preventDefault();close();return;}
    if(event.key==="ArrowDown"||event.key==="ArrowUp"){
      event.preventDefault();
      if(list.hidden)suggestions();
      if(options.length)highlight(active<0?(event.key==="ArrowDown"?0:options.length-1):
        (active+(event.key==="ArrowDown"?1:-1)+options.length)%options.length);
    }else if(event.key==="Enter"){event.preventDefault();report(pick)(event);}
  });
  return {input};
}
function reviewInput(parent,label,value,limit) {
  const wrap=append(parent,"label",label+" "),input=append(wrap,"input","");
  input.value=value;input.maxLength=limit;
  return input;
}
async function reviewMutation(action,body) {
  const result=await call(indexEndpoint(action),{revision:reviewRevision,...body});
  await indexDashboard(false);await reviewPanel(0);
  const pub=result.publication;
  field("status").textContent="Review saved"+(pub?
    " · "+(pub.published??0)+" published · "+(pub.pending??0)+" awaiting publication"+
    ((pub.error_code||pub.failures?.length)?" · publication needs attention":""):"");
}
function clearTopicEditor(panel){
  panel.replaceChildren();panel.hidden=true;
}
async function topicMutation(revision,body,action="review-topic"){
  if(!await canReloadReview())return false;
  const result=await call(indexEndpoint(action),{revision,...body});
  const editor=field("taxonomy-editor");clearTopicEditor(editor);
  await indexDashboard(false);
  await reviewPanel(reviewOffset);
  const pub=result.publication;
  field("status").textContent=action==="seed-topics"?
    (result.created+" topics created. No documents assigned."):
    "Taxonomy updated"+(result.changed_sources?" · "+result.changed_sources+" documents updated":"")+
    ((pub?.error_code||pub?.failures?.length||pub?.pending)?" · publication needs attention":"");
  return true;
}
function titleFromPath(path){
  return path.split("/").pop().split("-").map(s=>s.charAt(0).toUpperCase()+s.slice(1)).join(" ");
}
let topicEditorSequence=0;
function showTopicEditor(panel,topic,revision,{localSave=null}={}){
  panel.replaceChildren();panel.hidden=false;
  const heading=append(panel,"div","");heading.className="row-heading";
  append(heading,"h4",localSave?"Edit tag":"Edit topic");
  button(heading,"Cancel",()=>clearTopicEditor(panel),"quiet");
  if(!localSave)quietText(panel,"Changes apply to every use of this topic.");
  const form=append(panel,"form","");form.className="topic-edit-form";
  const path=reviewInput(form,"Tag path",topic.path,240);path.required=true;
  path.spellcheck=false;
  const suggestions=append(form,"datalist","");suggestions.id="topic-path-options-"+(++topicEditorSequence);
  for(const t of indexTopics)if(t.id!==topic.id)append(suggestions,"option",t.path).value=t.path;
  path.setAttribute("list",suggestions.id);
  let label,description,aliases;
  if(!localSave){
    const more=collapsible(form,"Label, description and aliases");
    more.classList.add("topic-definition-fields");
    label=reviewInput(more,"Label",topic.label,160);
    description=reviewInput(more,"Description",topic.description,1024);
    const l=append(more,"label","Aliases (one per line) "),area=append(l,"textarea","");
    area.rows=2;area.value=topic.aliases.join("\n");DardaUI.fitTextarea(area);aliases=area;
  }
  const actions=append(form,"div","");actions.className="toolbar";
  const save=append(actions,"button","Save changes");save.className="primary";save.type="submit";
  const replacement=()=>indexTopics.find(t=>t.path===path.value.trim()&&t.id!==topic.id);
  const hasChildren=!localSave&&indexTopics.some(t=>t.path.startsWith(topic.path+"/"));
  const update=()=>{
    save.textContent=!localSave&&topic.provisional&&replacement()?"Merge into existing topic":"Save changes";
  };
  path.addEventListener("input",update);
  const saveTopic=async(approve=false)=>{
    if(!form.reportValidity())return;
    const newPath=path.value.trim();
    if(localSave){localSave(newPath);clearTopicEditor(panel);return;}
    const target=replacement();
    if(target){
      if(!topic.provisional||hasChildren)throw Error("That path already exists. Choose another path or resolve the child topics first.");
      await topicMutation(revision,{topic_id:topic.id,action:"merge",target_id:target.id});
      return;
    }
    const newLabel=label.value.trim()===topic.label&&newPath.split("/").pop()!==topic.path.split("/").pop()?
      titleFromPath(newPath):label.value.trim();
    await topicMutation(revision,{topic_id:topic.id,action:approve?"approve":"edit",path:newPath,label:newLabel,
      description:description.value.trim(),aliases:aliases.value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean)});
  };
  form.onsubmit=report(()=>saveTopic());
  if(!localSave&&topic.provisional){
    button(actions,"Save and approve",()=>saveTopic(true));
    if(!hasChildren)button(actions,"Reject globally",async()=>{
      if(!await confirmInline("Remove "+topic.path+" from every document and section?","Reject topic"))return;
      await topicMutation(revision,{topic_id:topic.id,action:"reject"});
    },"quiet danger");
  }
  path.focus();path.select();
}
function openTaxonomyEditor(topic){
  const panel=field("taxonomy-editor");
  showTopicEditor(panel,topic,indexTopicRevision);
  panel.scrollIntoView({block:"nearest"});
}
field("taxonomy-add").onclick=report(()=>{
  const panel=field("taxonomy-editor"),revision=indexTopicRevision;
  panel.replaceChildren();panel.hidden=false;
  const head=append(panel,"div","");head.className="row-heading";
  append(head,"h4","Seed taxonomy");button(head,"Cancel",()=>clearTopicEditor(panel),"quiet");
  quietText(panel,"Add top-level or nested tags to guide future indexing. No documents are assigned.");
  const form=append(panel,"form","");form.className="topic-edit-form";
  const label=append(form,"label","Topic paths (one per line)"),input=append(label,"textarea","");
  input.placeholder="topic\ntopic/subtopic";input.rows=10;input.required=true;
  DardaUI.fitTextarea(input);
  const count=quietText(form,"0 unique paths");count.className="muted";
  const submit=append(form,"button","Create topics");submit.className="primary";submit.disabled=true;
  function updateCount(){
    const unique=new Set(input.value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean));
    count.textContent=formatNumber(unique.size)+" unique paths · missing parents created automatically";
    submit.disabled=!unique.size;
  }
  input.addEventListener("input",updateCount);
  form.onsubmit=report(async()=>{
    const paths=input.value.split(/\r?\n/);
    if(!paths.some(path=>path.trim()))throw Error("Enter at least one topic path.");
    submit.disabled=true;
    try{await topicMutation(revision,{paths},"seed-topics");}
    finally{updateCount();}
  });
  input.focus();
});
field("taxonomy-filter").onchange=renderIndexTopics;
function documentEdit(item,tags,draft=null) {
  const edit={source_id:item.source_id,version_id:item.version_id,job_id:item.job_id,tags:[...tags].sort()};
  if(draft){
    const summary=draft[draft.selected].trim();
    if(!summary||new TextEncoder().encode(summary).length>1024||/[\p{Cc}\p{Cs}\p{Zl}\p{Zp}]/u.test(summary))
      throw Error("The selected summary must be a nonempty single line of at most 1024 UTF-8 bytes.");
    edit.summary=summary;
  }
  return edit;
}
function reviewModelLabel(model){
  if(!model)return "Model not recorded";
  const match=/^(codex(?::[^@]+)?)@(none|minimal|low|medium|high|xhigh)$/.exec(model);
  if(match)return match[1]+" · "+reasoningLabel(match[2])+" reasoning";
  if(model==="codex"||model.startsWith("codex:"))return model+" · Default reasoning (level not recorded)";
  return model;
}
function renderReindexSummaries(parent,snapshot,draft=null,sourceId=null){
  // History remains a read-only comparison. Review shares its source/tag grid.
  const grid=draft?parent:append(parent,"div","");
  if(!draft)grid.className="reindex-summaries";
  const singleProposal=!!draft&&!snapshot.before_summary;
  for(const [key,label,model,summary] of [["before","Previous summary",snapshot.before_model,snapshot.before_summary],
      ["proposed","Proposed summary",snapshot.model,snapshot.proposed_summary]]){
    if(singleProposal&&key==="before")continue;
    const box=append(grid,"section","");box.className="review-ai-summary";
    if(singleProposal)box.classList.add("review-summary-full");
    append(box,"span",label).className="summary-label";
    if(model)quietText(box,reviewModelLabel(model)).classList.add("review-model");
    if(!draft||summary==null){
      append(box,"p",summary||"No previous classification.").className="source-summary";
      continue;
    }
    box.classList.add("review-summary-option");
    const choice=append(box,"input","");choice.type="radio";choice.className="review-summary-choice";
    choice.name="review-summary-"+sourceId;choice.setAttribute("aria-label",label);
    choice.checked=draft.selected===key;
    function choose(){
      if(draft.selected!==key){draft.selected=key;reviewDirty=true;}
      choice.checked=true;
    }
    box.onclick=choose;choice.onchange=choose;
    const input=append(box,"textarea","");input.className="source-summary";
    input.setAttribute("aria-label",label);input.rows=5;input.maxLength=1024;input.value=draft[key];
    input.oninput=()=>{draft[key]=input.value;reviewDirty=true;};
  }
}
function renderSnapshotTags(parent,before,after){
  const a=new Set(before),b=new Set(after);
  const added=after.filter(t=>!a.has(t)),removed=before.filter(t=>!b.has(t)),unchanged=after.filter(t=>a.has(t));
  const groups=append(parent,"div","");groups.className="review-tag-groups";
  for(const [label,items,kind] of [["+ Added",added,"added"],["− Removed",removed,"removed"],["Unchanged",unchanged,"assigned"]]){
    const block=append(groups,"section","");
    block.className="review-tag-group";block.dataset.kind=kind;
    const head=append(block,"div","");head.className="review-tag-heading";
    append(head,"h5",label);append(head,"span",String(items.length)).className="review-tag-count";
    const chips=append(block,"div","");chips.className="toolbar review-tag-chips";
    for(const tag of items){const chip=append(chips,"span",tag);chip.className="semantic-tag-chip semantic-tag-path";}
    if(!items.length)quietText(chips,"None");
  }
}
field("semantic-review-approve-reindex").onclick=report(async()=>{
  if(reviewDirty)throw Error("Save or discard unsaved document edits before bulk approval.");
  const collection=selectedCollection;
  const data=await call(indexEndpoint("reviews")+"?pending=1&reindex=1&limit=128&offset=0");
  if(!data.items.length){await reviewPanel(0);return;}
  const count=data.items.length;
  if(!await confirmInline("Approve "+count+(data.next_offset!==null?" of "+data.pending_reindex_documents:"")+
    " pending reindex proposals with their current proposed tags and summaries? Manual tags and document content remain unchanged.",
    "Approve "+count+" proposals"))return;
  if(collection!==selectedCollection||reviewDirty)throw Error("Review changed; reload before approving.");
  await reviewMutation("review-documents",{revision:data.revision,edits:data.items.map(item=>documentEdit(item,new Set(item.pending)))});
});
function updateReviewBulk(){
  const panel=field("semantic-review-bulk");panel.replaceChildren();
  panel.hidden=!reviewSelected.size;
  if(reviewSelected.size)append(panel,"span",reviewSelected.size+" selected");
  if(reviewSelected.size){
    button(panel,"Save / approve selected documents",async()=>{
      await reviewMutation("review-documents",{edits:[...reviewSelected.values()].map(x=>documentEdit(x.item,x.tags,x.summaryDraft))});
    });
    button(panel,"Reindex selected",()=>openReindex([...reviewSelected.values()].map(x=>x.item)),"quiet");
  }
}

// The server supplies a small CommonMark DOM tree, never executable HTML.
// Recheck the allowlist here so no future renderer can introduce unsafe
// elements/attributes, image requests, or same-tab navigation.
const markdownTags=new Set(["p","h1","h2","h3","h4","h5","h6","blockquote","ul","ol","li",
  "em","strong","s","a","span","code","pre","br","hr","table","thead","tbody","tr","th","td"]);
const SOURCE_PREVIEW_CHARS=1800;
const expandedSourceReaders=new Set();
function expandableSource(parent,render){
  const full=document.createElement("div");full.className="source-reading-text";
  render(full);
  const text=full.textContent||"";
  const long=text.length>SOURCE_PREVIEW_CHARS||
    full.querySelectorAll("p,li,blockquote,pre,tr,h1,h2,h3,h4,h5,h6").length>24||
    (text.match(/\n/g)||[]).length>24;
  if(!long){parent.append(full);return;}
  const reader=append(parent,"div","");reader.className="source-reading";
  const card=parent.closest(".library-card,.stage-card");
  const readerKey=card&&JSON.stringify([undoScope(),viewportKey(card),card.dataset.versionId,parent.className,text.length,text.slice(0,32)]);
  const clip=document.createElement("div");clip.className="source-reading-text source-reading-clipped";
  const range=document.createRange();range.setStart(full,0);
  let remaining=SOURCE_PREVIEW_CHARS;
  const walker=document.createTreeWalker(full,NodeFilter.SHOW_TEXT);
  let node;
  while((node=walker.nextNode())){
    if(node.length>=remaining){range.setEnd(node,remaining);break;}
    remaining-=node.length;
  }
  if(!node)range.setEnd(full,full.childNodes.length);
  clip.append(range.cloneContents());
  const expanded=expandedSourceReaders.has(readerKey);
  reader.classList.toggle("expanded",expanded);reader.append(expanded?full:clip);
  const toolbar=append(reader,"div","");toolbar.className="source-reading-toggle";
  const toggle=button(toolbar,expanded?"Collapse":"Expand",()=>{
    const expanded=toggle.getAttribute("aria-expanded")==="true";
    // Keep the reading position when collapsing from a deeply scrolled body.
    if(expanded){
      full.replaceWith(clip);reader.classList.remove("expanded");
      if(reader.getBoundingClientRect().bottom<100)reader.scrollIntoView({block:"start",behavior:"auto"});
      if(readerKey)expandedSourceReaders.delete(readerKey);
    }else {
      clip.replaceWith(full);reader.classList.add("expanded");
      if(readerKey){
        expandedSourceReaders.add(readerKey);
        if(expandedSourceReaders.size>80)expandedSourceReaders.delete(expandedSourceReaders.values().next().value);
      }
    }
    toggle.textContent=expanded?"Expand":"Collapse";toggle.setAttribute("aria-expanded",String(!expanded));
  },"quiet");
  toggle.setAttribute("aria-expanded",String(expanded));
  reader.fullText=full;reader.clip=clip;
}
function renderSourceMarkdown(parent,nodes,cardTitle,inlineImagePath){
  const body=document.createElement("div");body.className="rendered-markdown";
  function addChildren(target,children,depth=0){
    if(!Array.isArray(children)||depth>48)throw Error("Invalid document preview.");
    for(const node of children){
      if(typeof node==="string"){target.append(document.createTextNode(node));continue;}
      if(Array.isArray(node)&&node[0]==="img"){
        const {image,alt}=node[2]||{};
        const path=Number.isSafeInteger(image)&&image>=0&&inlineImagePath?.(image);
        if(path){
          const img=append(target,"img","");img.className="article-inline-image";
          img.alt=typeof alt==="string"?alt:"Article image";
          img.loading="lazy";img.decoding="async";img.src=scopedPath(path);
        }
        continue;
      }
      if(!Array.isArray(node)||!markdownTags.has(node[0])||!Array.isArray(node[1]))
        throw Error("Invalid document preview.");
      const el=document.createElement(node[0]),attrs=node[2]||{};
      if(node[0]==="a"&&typeof attrs.href==="string"){
        try{
          const url=new URL(attrs.href);
          if(["http:","https:"].includes(url.protocol)&&!url.username&&!url.password){
            el.href=url.href;el.target="_blank";el.rel="noopener noreferrer";
          }
        }catch{}
      }
      if(node[0]==="ol"&&Number.isInteger(attrs.start)&&attrs.start>=0&&attrs.start<=999999999)el.start=attrs.start;
      if(node[0]==="span"&&attrs.class==="markdown-media")el.className="markdown-media";
      addChildren(el,node[1],depth+1);target.append(el);
    }
  }
  addChildren(body,nodes);
  const first=body.firstElementChild;
  const normalized=text=>text.trim().replace(/\s+/g," ");
  if(cardTitle&&first?.matches("h1,h2,h3,h4,h5,h6")&&!first.querySelector("a[href]")&&
     normalized(first.textContent)===normalized(cardTitle))first.remove();
  parent.append(body);
}
function reviewPreviewsVisible(){
  return activePage==="index-page"&&activeIndexTab==="index-review-view"&&
    !field("index-review-view").hidden&&!document.hidden&&!sessionSuspended;
}
function queueReviewPreview(p){
  p.state="queued";p.preview.replaceChildren();quietText(p.preview,"Loading document…");
}
async function pumpReviewPreviews(){
  if(reviewPreviewBusy||!reviewPreviewsVisible())return;
  reviewPreviewBusy=true;
  async function reader(){
    while(reviewPreviewsVisible()){
      const p=reviewPreviews.find(x=>x.state==="queued"&&x.preview.isConnected);
      if(!p)break;
      p.state="loading";
      try{
        const value=await call(p.version+"/body-preview");
        if(!p.preview.isConnected)continue;
        preserveViewport(()=>{
          p.preview.replaceChildren();renderSourceMarkdown(p.preview,value.nodes);
          if(value.truncated)quietText(p.preview,"Preview limited to 64 KiB. Download the original note for the rest.");
          p.state="loaded";
        });
      }catch(error){
        if(!p.preview.isConnected)continue;
        p.preview.replaceChildren();quietText(p.preview,actionFailure("Load document preview",error,
          {subject:{title:p.preview.closest("article,section")?.querySelector("h3,h4")?.textContent?.trim()},area:"Indexing"}));
        p.state="error";
        button(p.preview,"Retry document",()=>{queueReviewPreview(p);void pumpReviewPreviews();},"quiet");
      }
    }
  }
  try{await Promise.all(Array.from({length:4},()=>reader()));}
  finally{
    reviewPreviewBusy=false;
    if(reviewPreviewsVisible()&&reviewPreviews.some(p=>p.state==="queued"&&p.preview.isConnected))
      void pumpReviewPreviews();
  }
}
document.addEventListener("visibilitychange",()=>{
  if(!document.hidden){void pumpReviewPreviews();void pumpStageCards();}
});

async function reviewPanel(offset=0) {
  const panel=field("semantic-review-documents"),load=++reviewLoad;
  const scope=field("semantic-review-scope").value;
  const params=new URLSearchParams({limit:"20",offset:String(offset),pending:scope==="0"?"0":"1",
    reindex:scope==="reindex"?"1":"0",query:field("semantic-review-query").value.trim()});
  // Keep the current previews visible, but prevent edits to rows an active
  // refresh is about to replace.
  panel.inert=true;panel.setAttribute("aria-busy","true");
  let data;
  try{
    data=await call(indexEndpoint("reviews")+"?"+params);
    if(load!==reviewLoad)return;
    // Keep the taxonomy and review list on the same revision.
    if(indexTopicRevision!==data.revision||indexState?.taxonomy_revision!==data.revision){
      await indexStatus();await taxonomyPanel();
      data=await call(indexEndpoint("reviews")+"?"+params);
      if(indexTopicRevision!==data.revision||indexState?.taxonomy_revision!==data.revision)throw Error("Index changed during review load; refresh again.");
    }
  }catch(error){
    if(load===reviewLoad)throw error;
    return;
  }finally{
    if(load===reviewLoad){panel.inert=false;panel.removeAttribute("aria-busy");}
  }
  if(load!==reviewLoad)return;
  reviewRevision=data.revision;reviewOffset=offset;reviewNext=data.next_offset;reviewLoaded=true;reviewDirty=false;
  updateReviewStatus({...indexState,...data,taxonomy_revision:data.revision});
  matchCount("semantic-review-match-count",data.total);
  reviewSelected.clear();updateReviewBulk();
  panel.replaceChildren();reviewPreviews=[];
  const documents=new Map();
  const selection=DardaUI.createRangeSelection(()=>documents.keys(),(range,checked)=>{
    for(const box of range){
      const draft=documents.get(box);
      box.checked=checked;
      if(checked)reviewSelected.set(draft.item.source_id,draft);
      else reviewSelected.delete(draft.item.source_id);
    }
    updateReviewBulk();
  });
  for(const item of data.items){
    const row=append(panel,"section",""),tags=new Set(item.reindex?item.pending:[...item.approved,...item.pending]);row.className="review-document";
    const summaryDraft=item.reindex?{selected:"proposed",before:item.reindex.before_summary,proposed:item.reindex.proposed_summary}:null;
    const heading=append(row,"div","");heading.className="row-heading";
    const title=append(heading,"div","");title.className="status-title";
    append(title,"h4",item.title);
    researchPriorityBadge(title,item.research_priority);
    const version="/api/v2/library/"+item.source_id+"/versions/"+item.version_id;
    const controls=append(heading,"div","");controls.className="document-quick-actions";
    documentCopyControl(controls,item.title,()=>savedDocumentText(version));
    const selectLabel=append(controls,"label","Select document "),check=append(selectLabel,"input","");check.type="checkbox";
    documents.set(check,{item,tags,summaryDraft});
    selection.bind(check);
    if(!item.reindex&&item.mode==="review-all")badge(title,"Review all assignments","warn");
    documentMetaLine(row,"review",item.authors,item.date_key);
    if(!item.reindex)quietText(row,"Indexed with "+reviewModelLabel(item.model)).classList.add("review-model");
    if(!item.reindex){
      const summary=append(row,"div","");summary.className="review-ai-summary";
      append(summary,"span","AI summary").className="summary-label";
      append(summary,"p",item.summary).className="source-summary";
    }
    const split=append(row,"div","");split.className="review-split";
    if(item.reindex)renderReindexSummaries(split,item.reindex,summaryDraft,item.source_id);
    const reading=append(split,"div","");reading.className="review-reading-pane";
    const editing=append(split,"div","");editing.className="review-tags-pane";
    const preview=append(reading,"div","");preview.className="review-source-preview";
    const p={version,preview,state:"queued"};reviewPreviews.push(p);queueReviewPreview(p);
    const chosen=append(editing,"div","");chosen.className="review-tag-groups";
    const editor=append(editing,"div","");editor.className="topic-inline-editor";editor.hidden=true;
    function render(){
      chosen.replaceChildren();
      const approved=[...tags].filter(tag=>item.approved.includes(tag)).sort();
      const proposed=[...tags].filter(tag=>!item.approved.includes(tag)).sort();
      const removed=item.approved.filter(tag=>!tags.has(tag)).sort();
      function group(title,items,kind){
        const block=append(chosen,"section","");block.className="review-tag-group";block.dataset.kind=kind;
        const head=append(block,"div","");head.className="review-tag-heading";
        append(head,"h5",title);append(head,"span",String(items.length)).className="review-tag-count";
        const chips=append(block,"div","");chips.className="toolbar review-tag-chips";
        return {block,chips};
      }
      const assigned=item.reindex?null:group("Assigned tags",approved,"assigned");
      const pending=group(item.reindex?"+ Added tags":"Proposed tags",proposed,item.reindex?"added":"proposed");
      function chip(parent,tag){
        const el=append(parent,"span","");el.className="semantic-tag-chip";
        const edit=button(el,tag,()=>{
          const topic=indexTopics.find(t=>t.path===tag);
          if(topic){
            if(indexTopicRevision!==reviewRevision)throw Error("Taxonomy changed. Refresh the review queue before editing.");
            showTopicEditor(editor,topic,reviewRevision);
          }else{
            showTopicEditor(editor,{path:tag},reviewRevision,{localSave:newPath=>{
              if(!/^[a-z0-9]+(?:-[a-z0-9]+)*(?:\/[a-z0-9]+(?:-[a-z0-9]+)*)*$/.test(newPath))throw Error("Enter a lowercase hierarchical path.");
              tags.delete(tag);tags.add(newPath);reviewDirty=true;render();
            }});
          }
        },"tag-edit-link");
        edit.setAttribute("aria-label","Edit tag "+tag);edit.title="Edit tag";
        const pencil=append(edit,"span","✎");pencil.className="tag-pencil";pencil.setAttribute("aria-hidden","true");
        const remove=button(el,"×",()=>{reviewDirty=true;tags.delete(tag);clearTopicEditor(editor);render();},"quiet tag-chip-action");
        remove.setAttribute("aria-label","Remove "+tag);remove.title="Remove "+tag;
      }
      if(assigned){
        for(const tag of approved)chip(assigned.chips,tag);
        if(!approved.length)quietText(assigned.chips,"None");
      }
      for(const tag of proposed)chip(pending.chips,tag);
      if(!proposed.length)quietText(pending.chips,"None");
      if(removed.length||item.reindex){
        const deletion=group(item.reindex?"− Removed tags":"Removed on save",removed,"removed");
        if(!removed.length)quietText(deletion.chips,"None");
        for(const tag of removed){
          const el=append(deletion.chips,"span","");el.className="semantic-tag-chip";
          append(el,"span",tag).className="semantic-tag-path";
          const restore=button(el,"↶",()=>{tags.add(tag);reviewDirty=true;render();},"quiet tag-chip-action");
          restore.setAttribute("aria-label","Restore "+tag);restore.title="Restore "+tag;
        }
      }
      if(item.reindex){
        const unchanged=group("Unchanged tags",approved,"assigned");
        for(const tag of approved)chip(unchanged.chips,tag);
        if(!approved.length)quietText(unchanged.chips,"None");
      }
    }
    render();
    topicPicker(editing,{allowNew:true,placeholder:"Search existing tags or type a new path…"},tag=>{reviewDirty=true;tags.add(tag);render();});
    const actions=append(row,"footer","");actions.className="toolbar source-card-footer";
    button(actions,item.reindex?"Approve replacement":"Save / approve document tags",async()=>{
      await reviewMutation("review-documents",{edits:[documentEdit(item,tags,summaryDraft)]});
    },"primary");
    button(actions,"Reindex",()=>openReindex([item]),"quiet");
    if(item.reindex)button(actions,"Discard proposal",async()=>{
      if(!await confirmInline("Discard this reindex proposal? The active classification will remain unchanged.","Discard proposal"))return;
      await reviewMutation("review-documents",{edits:[{...documentEdit(item,new Set()),action:"discard"}]});
    },"quiet");
    link(actions,"Download original note",version+"/markdown",true);
  }
  if(!data.items.length)emptyState(panel,"No documents in this review view.");
  field("semantic-review-prev").hidden=offset===0;
  field("semantic-review-next").hidden=reviewNext===null;
  void pumpReviewPreviews();
}
async function canReloadReview() {
  return !reviewDirty||await confirmInline("This action reloads the review queue. Unsaved document tag and summary edits will be discarded.","Discard edits and continue");
}
field("semantic-review-mode-form").onsubmit=report(async()=>{
  const mode=field("semantic-review-mode").value;
  await call(indexEndpoint("review-mode"),{revision:reviewModeRevision,mode});
  reviewSavedMode=null;await settings();
  if(!reviewDirty)reviewLoaded=false;
  field("status").textContent="Review mode saved. Existing proposals are unchanged.";
});
field("semantic-review-filter").onsubmit=report(async()=>{if(await canReloadReview())await reviewPanel(0);});
field("semantic-review-prev").onclick=report(async()=>{if(await canReloadReview())await reviewPanel(Math.max(0,reviewOffset-20));});
field("semantic-review-next").onclick=report(async()=>{if(await canReloadReview())await reviewPanel(reviewNext);});

const revealIndexTab=DardaUI.bindTabVisibility(field("index-navigation").querySelector('[role="tablist"]'));
async function showIndexTab(id) {
  const changed=id!==activeIndexTab;
  cancelIndexConfirmation();activeIndexTab=id;rememberNavigation();
  if(indexState)renderManualRun(indexState);
  for(const p of document.querySelectorAll("[data-index-view]"))p.hidden=p.id!==id;
  for(const b of document.querySelectorAll("[data-index-tab]")){
    const selected=b.dataset.indexTab===id;b.setAttribute("aria-selected",String(selected));b.tabIndex=selected?0:-1;
  }
  revealIndexTab();
  if(changed&&activePage==="index-page")window.scrollTo({top:0,behavior:"auto"});
  if(id==="index-build-view")void refreshIndexActivity(changed);
  if(id==="index-build-view"||id==="index-dossiers-view")void loadCodexCatalog();
  if(id==="index-taxonomy-view"&&!field("index-topics").childElementCount)renderIndexTopics();
  if(id==="index-review-view"){
    if(!reviewDirty)await reviewPanel(reviewLoaded?reviewOffset:0);
    void pumpReviewPreviews();
  }
}
for(const b of document.querySelectorAll("[data-index-tab]"))b.onclick=report(()=>visitDashboardView(()=>showIndexTab(b.dataset.indexTab)));
field("index-navigation").onkeydown=event=>{
  const tabs=[...field("index-navigation").querySelectorAll("[data-index-tab]")],i=tabs.indexOf(document.activeElement);
  if(i<0)return;
  const next={ArrowLeft:(i+tabs.length-1)%tabs.length,ArrowRight:(i+1)%tabs.length,Home:0,End:tabs.length-1}[event.key];
  if(next===undefined)return;
  event.preventDefault();tabs[next].focus();
  void visitDashboardView(()=>showIndexTab(tabs[next].dataset.indexTab)).catch(error=>{field("status").textContent=actionFailure("Open indexing tab",error,{subject:{title:tabs[next].textContent.trim()},area:"Indexing"});});
};
function signature(s) {
  return JSON.stringify([s.taxonomy_revision,s.active_sources,s.indexed,s.published,s.pending_taxonomy_proposals,
    s.pending_review_documents,s.pending_reindex_documents,s.provisional_topics,s.review_mode,
    s.running_job?.id,s.jobs,s.recent_jobs[0]?.id,s.recent_jobs[0]?.state]);
}
async function indexDashboard(load=false) {
  const s=await indexStatus(),nextSignature=signature(s);
  if(indexSignature!==nextSignature){field("dossier-detail").replaceChildren();clearReindexHistory();}
  indexSignature=nextSignature;
  if(load&&indexConfigCollection!==browserSession?.installation+":"+selectedCollection)loadIndexConfig();
  void refreshSearchSuggestions("index",selectedCollection);
  await Promise.all([authorCoverage(),taxonomyPanel(),dossierPanel()]);
}
field("index-refresh").onclick=report(async()=>{if(!await canReloadReview())return;await indexDashboard(false);void refreshIndexActivity(true);if(activeIndexTab==="index-review-view")await reviewPanel();if(activeIndexTab==="index-author-view")await authorIdentityReview(0);});
field("index-load-config").onclick=report(async()=>{await indexStatus();if(!indexState?.schedule)throw Error("No saved recurring schedule.");loadIndexConfig(true);field("index-run-card").scrollIntoView({block:"start"});field("index-authors").focus({preventScroll:true});});
field("index-authors-next").onclick=report(()=>authorCoverage(authorNext));
field("index-dossiers-next").onclick=report(()=>dossierPanel(dossierNext));
field("index-topic-filter").oninput=renderIndexTopics;
field("index-config").onsubmit=report(()=>runIndex(false));
field("index-schedule-config").onsubmit=report(async()=>{
  const shared=field("index-config").querySelectorAll(":is(.index-scope-fields,.index-model-fields) :is(input,textarea,select)");
  if(![...shared].every(control=>control.reportValidity()))return;
  await call(indexEndpoint("schedule"),{...batchOptions(),revision:indexFormRevision,
    interval_seconds:numberOf("index-interval")*numberOf("index-interval-unit"),
    max_batches_per_day:numberOf("index-daily"),allow_hosted:false});
  await indexDashboard(false);indexFormRevision=indexState.schedule?.revision||0;
  field("status").textContent="Schedule saved and paused. Resume it to start recurring indexing.";
});
let runSubmitting=false;
async function runIndex(all){
  if(runSubmitting||!field("index-config").reportValidity())return;
  const max_sources=all||!field("index-total-documents").value?null:numberOf("index-total-documents");
  const max_batches=field("index-batches").value?numberOf("index-batches"):null;
  if(!all&&max_sources===null&&max_batches===null)
    throw Error("Enter a total document limit or maximum model calls, or choose Run all.");
  runSubmitting=true;
  field("index-build").disabled=true;field("index-build-all").disabled=true;
  progressNotice("index:submit","Indexing documents",{detail:"Checking scope and preparing the run…"});
  try{
    const body=batchOptions(),scope=await checkIndexScope();
    if(scope.catalog_missing){
      field("status").textContent="Reconcile missing catalog projections first.";
      return;
    }
    const result=await call(indexEndpoint("build"),{...body,max_sources,max_batches,allow_hosted:true});
    await indexDashboard(false);
    field("status").textContent=result.state==="idle"?
      (result.reason==="no_matching_sources"?"No matching documents.":"All matching documents already indexed."):
      result.state==="running"?"Indexing run started. You may reload or close this page.":failureSummary(result);
    if(result.state==="failed")field("notice").classList.add("error");
  }finally{
    runSubmitting=false;
    removeProgressNotice("index:submit");
    if(indexState)renderManualRun(indexState);
  }
}
field("index-build").onclick=report(()=>runIndex(false));
field("index-build-all").onclick=report(()=>runIndex(true));
field("index-open-history").onclick=report(()=>showIndexTab("index-history-view"));
field("index-publish").onclick=report(async()=>{
  const result=await call(indexEndpoint("publish"),{limit:128});await indexDashboard(false);
  field("status").textContent=result.published+" published · "+result.pending+" pending · "+result.failures.length+" failures";
});
field("index-views").onclick=report(async()=>{await call(indexEndpoint("views"),{});await indexDashboard(false);
  announce("Generated author and topic views refreshed.");});
field("index-consolidate").onclick=report(async()=>{
  const body=modelOptions();if(!body.model)throw Error("Specify an indexing model first.");
  const result=await call(indexEndpoint("consolidate"),{...body,allow_hosted:true});await indexDashboard(false);
  field("status").textContent=result.state==="idle"?"Fewer than two topics.":"Taxonomy review job started.";
});
field("dossier-form").onsubmit=report(async()=>{
  const body={topic:field("dossier-topic").value.trim(),author:searchAuthor("dossier-author")||null,
    model:modelSelection("dossier"),max_input_tokens:numberOf("dossier-input"),max_output_tokens:numberOf("dossier-output")};
  const result=await call(indexEndpoint("dossier"),{...body,allow_hosted:true});
  await indexDashboard(false);
  if(result.state==="cached"){await dossierDetail(result.cache.job_id);field("status").textContent="Dossier reused without inference.";}
  else if(result.state==="failed"){
    field("status").textContent=failureSummary(result);field("notice").classList.add("error");
  }else field("status").textContent="Dossier synthesis started.";
});
function researchFilters() {
  const author=searchAuthor("research-author");
  return {query:field("research-query").value.trim()||null,
    author:author?[author]:[],
    topics:field("research-topic").value.trim()?[field("research-topic").value.trim()]:[],
    since:field("research-since").value.trim()||null,until:field("research-until").value.trim()||null};
}
function showResearchCoverage(value,total=null,{exported=false}={}) {
  const panel=field("research-coverage");panel.replaceChildren();panel.hidden=!value;
  if(!value)return;
  const {identity}=panelHeading(panel,exported?"Export corpus coverage":"Research coverage");
  if(Number.isSafeInteger(total))badge(identity,formatNumber(total)+" matching results");
  meter(panel,"Scoped documents indexed",value.indexed,value.sources,
    formatNumber(value.indexed)+" / "+formatNumber(value.sources)+(value.sources?" · "+Math.round(100*value.indexed/value.sources)+"%":""));
  countsRow(panel,{unindexed:value.unindexed,partial_documents:value.partial},{unindexed:"Unindexed",partial_documents:"Partial documents"});
}
let researchRequest=0;
async function researchSearch(offset=0) {
  if(offset===0)researchSelection=researchFilters();
  const scope=undoScope(),request=++researchRequest;
  const response=await call("/api/v2/research/search",{...researchSelection,limit:25,offset});
  if(request!==researchRequest||scope!==undoScope())return;
  const data=response.result,panel=field("research-results");panel.replaceChildren();
  showResearchCoverage(data.semantic_coverage,data.total);
  for(const item of data.items){
    const row=append(panel,"section","");row.className="research-result-card";row.dataset.sourceId=item.source_id;
    const heading=sourceTitle(row,item.metadata.title);
    researchPriorityBadge(heading,item.research_priority);
    if(item.coverage)badge(heading,humanLabel(item.coverage),"neutral");
    documentMetaLine(row,"research",item.metadata.authors,item.metadata.published_at||item.date_key,item.date_key);
    if(item.semantic_summary)append(row,"p",item.semantic_summary).className="source-summary";
    if(item.semantic_tags.length)tagList(row,item.semantic_tags);
    const actions=append(row,"footer","");actions.className="toolbar source-card-footer";
    link(actions,"Download original Markdown","/api/v2/library/"+item.source_id+"/versions/"+item.version_id+"/markdown",true);
  }
  if(!data.items.length)emptyState(panel,"No matching saved documents.");
  researchNext=data.next_offset;field("research-next").hidden=researchNext===null;
}
field("research-form").onsubmit=report(()=>researchSearch());
field("research-next").onclick=report(()=>researchSearch(researchNext));
field("research-export").onclick=report(async()=>{
  if(!field("research-form").reportValidity())return;
  const data=(await call("/api/v2/research/export",{...researchFilters(),tokens:numberOf("research-tokens")})).result;
  showResearchCoverage(data.semantic_coverage,null,{exported:true});
  const url=URL.createObjectURL(new Blob([data.markdown],{type:"text/markdown;charset=utf-8"}));
  try{
    const a=document.createElement("a");a.href=url;a.download="docsrc-"+selectedCollection+"-corpus.md";
    document.body.append(a);a.click();a.remove();
  }finally{setTimeout(()=>URL.revokeObjectURL(url),1000);}
  field("status").textContent=data.sources+" documents · "+data.estimated_tokens+" estimated tokens · "+
    (data.omitted_sources===null?data.omitted+" omitted entries":data.omitted_sources+" omitted sources");
});
setInterval(async()=>{
  if(activePage!=="index-page"&&!progressIsActive("index:")||!selectedCollection||indexPollBusy||document.hidden||sessionSuspended)return;
  indexPollBusy=true;
  try{
    const s=await indexStatus();
    if(activePage!=="index-page")return;
    const nextSignature=signature(s);
    if(nextSignature!==indexSignature){
      indexSignature=nextSignature;await Promise.all([authorCoverage(),taxonomyPanel(),dossierPanel()]);
      // Never keep displaying a cached text panel after its source set may
      // have changed. Reopen from the current cache list.
      field("dossier-detail").replaceChildren();clearReindexHistory();
    }
    await settleReviewReindex(s);
  }catch(error){if(activePage==="index-page")field("status").textContent=actionFailure("Load indexing operations",error,{area:"Indexing"});}
  finally{indexPollBusy=false;}
},3000);

chooseInput();
async function startDashboard() {
  if(dashboardStarting)return;
  dashboardStarting=true;
  let session;
  try {
    let response=await request("/api/v2/session");
    if(response.status===401){
      const access=await sessionResponse(await request("/api/v2/access"));
      if(access.authentication==="required"){
        requireSignIn("Enter your owner access token to connect.");
        return;
      }
      if(access.authentication!=="trusted")throw Error("Could not verify listener access policy.");
      response=await request("/api/v2/session",{});
    }
    session=await sessionResponse(response);
  } catch(error) {
    if(field("reconnect").textContent!=="Reload workspace")requireReconnect(actionFailure("Connect to workspace",error));
    return;
  } finally{dashboardStarting=false;}
  // A page-rendering or data-read failure after successful login is not
  // an authentication failure. Keep the established dashboard session.
  try{await connected(session);}
  catch(error){field("status").textContent=actionFailure("Open workspace",error);}
}
setInterval(()=>{void checkBrowserSession();},SESSION_CHECK_MS);
document.addEventListener("visibilitychange",()=>{
  if(document.hidden)return;
  if(["library-page","staging-page"].includes(activePage))void refreshNavigationCounts();
  void refreshStageClassification();
  if(!browserSession||Date.now()-browserSession.checkedAt>15000)void checkBrowserSession(true);
});
window.addEventListener("focus",()=>{
  if(browserSession&&Date.now()-browserSession.checkedAt>15000)void checkBrowserSession(true);
});
window.addEventListener("online",()=>{void checkBrowserSession(true);});
// Search clears submit the existing search form or reapply the live filter.
for(const id of ["library-website","library-since","library-until",
  "research-query","research-author","research-topic","research-since","research-until","author-review-query","semantic-review-query"])
  clearableSearch(field(id));
for(const id of ["library-tag-search","index-topic-filter"])clearableSearch(field(id),()=>{});
for(const id of ["index-authors","index-tags"])clearableSearch(field(id),markScopeUnchecked);
desk.mount();
void startDashboard();

// Source identities belong to the collection; connector settings are shown
// from committed definitions, and never edited by these directory commands.
let sourceDirectoryItems=[],sourceCategoryRevisions={},sourceDirectoryEditor=null,sourceDirectoryRename=null,sourceDirectoryBusy=false,sourceDirectoryEpoch=0;
let sourceDirectoryRefreshPending=false;
const sourcePlatforms={twitter:"X / Twitter",youtube:"YouTube",rss:"RSS / Atom",substack:"Substack",pubmed:"PubMed",reddit:"Reddit"};
let sourceProfileTimer=null;
const sourceProfileCaches=new Map();
const SOURCE_PROFILE_SUCCESS_MS=24*60*60*1000,SOURCE_PROFILE_FAILURE_MS=15*60*1000;
const SOURCE_PROFILE_SCOPE_LIMIT=4,SOURCE_PROFILE_CACHE_LIMIT=1024;
const sourceProfileKey=endpoint=>JSON.stringify([endpoint.platform,endpoint.platform==="twitter"?endpoint.locator.toLowerCase():endpoint.locator]);
// Saved names belong to the directory snapshot, outside the bounded icon/bio cache.
const savedSourceProfiles=new WeakMap();
function sourceProfile(endpoint){
  const cache=sourceProfileCaches.get(undoScope()),key=sourceProfileKey(endpoint);
  const saved=savedSourceProfiles.get(cache)?.get(key),live=cache?.get(key)?.profile;
  if(!saved)return live||{};
  if(!live)return saved;
  return {...live,...saved};
}
function sourceProfileCache(scope){
  const cache=sourceProfileCaches.get(scope)||new Map();
  sourceProfileCaches.delete(scope);sourceProfileCaches.set(scope,cache);
  while(sourceProfileCaches.size>SOURCE_PROFILE_SCOPE_LIMIT)
    sourceProfileCaches.delete(sourceProfileCaches.keys().next().value);
  return cache;
}
function seedSourceProfiles(profiles){
  if(!profiles)return;
  savedSourceProfiles.set(sourceProfileCache(undoScope()),new Map(profiles.map(item=>[sourceProfileKey(item),item])));
}
function sourceProfileKeys(endpoints){
  const saved=savedSourceProfiles.get(sourceProfileCaches.get(undoScope()));
  return new Set(endpoints.filter(ep=>ep.status!=="removed"&&(
    ep.platform==="twitter"||ep.platform==="youtube"&&!saved?.has(sourceProfileKey(ep))||
    ep.platform==="rss"&&sourceEndpointBrand(ep)==="rss"
  )).map(sourceProfileKey));
}
function sourceProfilesFresh(cache,keys,now=Date.now()){
  return [...keys].every(key=>(cache.get(key)?.expiresAt||0)>now);
}
function cacheSourceProfiles(cache,keys,data,now=Date.now()){
  // Keep the last usable profile across a partial response, transient
  // provider failure, or service restart. Only a settled response marks
  // the requested keys fresh (including negative results).
  const received=new Map((data.items||[]).map(profile=>[sourceProfileKey(profile),profile]));
  let changed=false;
  for(const [key,profile] of received){
    const previous=cache.get(key);
    if(profile.platform==="twitter"&&previous?.profile){
      for(const field of ["joined_at","statuses_count"]){
        if(profile[field]==null&&previous.profile[field]!=null)profile[field]=previous.profile[field];
      }
    }
    if(JSON.stringify(previous?.profile)!==JSON.stringify(profile))changed=true;
    cache.delete(key);cache.set(key,{profile,expiresAt:previous?.expiresAt||0});
  }
  if(!data.pending){
    for(const key of keys){
      const profile=cache.get(key)?.profile;
      cache.delete(key);cache.set(key,{profile,expiresAt:now+(received.has(key)?SOURCE_PROFILE_SUCCESS_MS:SOURCE_PROFILE_FAILURE_MS)});
    }
  }
  while(cache.size>SOURCE_PROFILE_CACHE_LIMIT){
    cache.delete(cache.keys().next().value);changed=true;
  }
  return changed;
}
function youtubeEndpoint(channel){
  const id=channel.channel_id||channel.author_url?.split("/").pop();
  return {platform:"youtube",locator:"https://www.youtube.com/channel/"+id,label:id};
}
function youtubeChannelName(channel){return sourceEndpointName(youtubeEndpoint(channel));}
function sourceEndpointUrl(endpoint){return endpoint.platform==="substack"?new URL(endpoint.locator).origin:sourceProfile(endpoint).profile_url||endpoint.locator;}
function sourceDisplayName(item){
  const endpoint=item.endpoints.find(ep=>ep.platform==="youtube"&&item.name===ep.locator.split("/").pop());
  return endpoint?sourceEndpointName(endpoint):item.name;
}
function sourceEndpointBrand(endpoint){
  if(endpoint.platform==="rss"){
    const host=new URL(endpoint.locator).hostname;
    if(host==="substack.com"||host.endsWith(".substack.com"))return "substack";
  }
  return endpoint.platform;
}
function sourcePlatformIcon(brand){
  const platform=brand==="substack"?"Substack":sourcePlatforms[brand]||brand;
  const el=document.createElementNS("http://www.w3.org/2000/svg","svg");
  el.setAttribute("viewBox","0 0 24 24");el.setAttribute("role","img");el.setAttribute("aria-label",platform);
  el.classList.add("source-platform-icon","dashboard-inline-icon");
  const path=document.createElementNS(el.namespaceURI,"path");
  const marks={
    twitter:["M18.901 1.153h3.68l-8.04 9.19L24 22.846h-7.406l-5.8-7.584-6.64 7.584H.47l8.6-9.835L0 1.154h7.594l5.243 6.932ZM17.61 20.644h2.039L6.488 3.24H4.3Z","currentColor"],
    youtube:["M23.5 6.2a3 3 0 0 0-2.1-2.1C19.5 3.6 12 3.6 12 3.6S4.5 3.6 2.6 4.1A3 3 0 0 0 .5 6.2C0 8.1 0 12 0 12s0 3.9.5 5.8a3 3 0 0 0 2.1 2.1c1.9.5 9.4.5 9.4.5s7.5 0 9.4-.5a3 3 0 0 0 2.1-2.1c.5-1.9.5-5.8.5-5.8s0-3.9-.5-5.8ZM9.6 15.6V8.4L15.8 12Z","#ff0033"],
    substack:["M1.46 0h21.08v2.84H1.46zM1.46 5.41h21.08v2.83H1.46zM1.46 10.81h21.08V24L12 18.11 1.46 24z","#ff6719"],
    reddit:["M12 1a11 11 0 1 0 0 22 11 11 0 0 0 0-22Zm1.1 5.2 4.1.9a1.5 1.5 0 1 1-.2 1l-3.2-.7-.6 2.7c1.3.1 2.4.5 3.4 1.1a1.7 1.7 0 1 1 1.5 2.8v.4c0 2.3-2.7 4.2-6.1 4.2s-6.1-1.9-6.1-4.2v-.4a1.7 1.7 0 1 1 1.5-2.8 8.4 8.4 0 0 1 4.7-1.1l.7-3.5.3-.4Zm-3.5 6.7a1 1 0 1 0 0 2 1 1 0 0 0 0-2Zm4.8 0a1 1 0 1 0 0 2 1 1 0 0 0 0-2ZM9.8 16a.4.4 0 0 0 0 .6c1 .9 3.4.9 4.4 0a.4.4 0 0 0-.5-.6c-.7.6-2.7.6-3.4 0a.4.4 0 0 0-.5 0Z","#ff4500"],
    rss:["M3 2v3c8.84 0 16 7.16 16 16h3C22 10.51 13.49 2 3 2Zm0 6v3c5.52 0 10 4.48 10 10h3C16 13.82 10.18 8 3 8Zm2.5 8a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5Z","currentColor"],
    pubmed:["M10 2a8 8 0 1 0 4.9 14.32L21 22l2-2-6.1-5.68A8 8 0 0 0 10 2Zm0 3a5 5 0 1 1 0 10 5 5 0 0 1 0-10Z","currentColor"]
  };
  const mark=marks[brand]||marks.rss;
  path.setAttribute("d",mark[0]);path.setAttribute("fill",mark[1]);path.setAttribute("fill-rule","evenodd");el.append(path);
  return el;
}
function connectorProviderIcon(kind){
  const icon=sourcePlatformIcon(kind);icon.setAttribute("aria-hidden","true");
  icon.removeAttribute("role");icon.removeAttribute("aria-label");
  return icon;
}
function sourceEndpointIcon(endpoint,metadata){
  const brand=sourceEndpointBrand(endpoint);
  if(brand==="rss"&&/^data:image\/(?:png|jpeg|gif|webp|x-icon);base64,[A-Za-z0-9+/=]+$/.test(metadata.icon||"")){
    const img=document.createElement("img");img.className="source-platform-icon dashboard-inline-icon";img.alt="Website favicon";
    img.onerror=()=>img.replaceWith(sourcePlatformIcon(brand));img.src=metadata.icon;
    return img;
  }
  return sourcePlatformIcon(brand);
}
function rssFeedName(locator,platform){
  const title=platform&&sourceProfile({platform,locator}).display_name;
  if(title)return title;
  const source=connectorSourceChoices.find(s=>s.endpoints.includes(locator));
  if(source?.name)return source.name;
  try{
    const url=new URL(locator);
    return url.host+ (["/","/feed","/feed/"].includes(url.pathname)?"":url.pathname);
  }catch{return locator;}
}
function sourceEndpointName(endpoint){
  const metadata=sourceProfile(endpoint);
  if(metadata.display_name)return metadata.display_name;
  if(endpoint.platform==="youtube")return endpoint.locator.split("/").pop();
  if(endpoint.platform==="twitter")return endpoint.label.startsWith("@")?endpoint.label:"@"+endpoint.locator.split("/").pop();
  return endpoint.platform==="pubmed"?"PubMed":endpoint.label||sourcePlatforms[endpoint.platform]||endpoint.platform;
}

// Ranked, collection-scoped finder. Each completion identifies one endpoint,
// not an ambiguous publisher name shared across multiple platforms.
let connectorFinderOptions=[],connectorFinderActive=-1,connectorFinderSignature="";
function connectorFinderEntries({items=connectorItems,choices=connectorSourceChoices,local=true}={}){
  const entries=[],seen=new Set(),byId=new Map(choices.map(s=>[s.id,s]));
  const byLocator=new Map();
  for(const source of choices)for(const locator of source.endpoints){
    const key=locator.startsWith("https://x.com/")?locator.toLowerCase():locator;
    if(byLocator.has(key)&&byLocator.get(key)!==source)byLocator.set(key,null);
    else byLocator.set(key,source);
  }
  for(const item of items){
    const kind=item.definition.kind,provider=connectorProviderName(kind);
    if(local&&undoPending("connector:"+item.generation))continue;
    for(const definition of [item.definition,editableConnectorDefinition(item)]){
      const settings=definition.settings,watch=isWatchKind(kind);
      const members=watch?settings[watchMemberField(kind)]:[settings];
      for(const member of members){
        const locator=kind==="twitter"||kind==="reddit"?member.author_url:kind==="youtube"?youtubeEndpoint(member).locator:
          isFeedKind(kind)?member.endpoint:member.query;
        if(!locator)continue;
        const key=kind==="twitter"?locator.toLowerCase():locator;
        const identity=item.generation+":"+key;
        if(seen.has(identity)||local&&watch&&undoPending("author:"+item.generation+":"+locator))continue;
        seen.add(identity);
        const source=byId.get(member.source_identity?.id)||byLocator.get(key);
        const endpoint={platform:kind,locator:kind==="twitter"?key:locator,label:kind==="twitter"?"@"+locator.split("/").pop():kind==="reddit"?"u/"+locator.split("/").pop():locator};
        const endpointName=local?sourceEndpointName(endpoint):kind==="youtube"?locator.split("/").pop():endpoint.label;
        const name=kind==="pubmed"?(source?.name||locator):isFeedKind(kind)?(local&&sourceProfile(endpoint).display_name||source?.name||endpointName):endpointName;
        const profileUrl=local?sourceEndpointUrl(endpoint):locator;
        const secondary=[provider,...(source?.name&&source.name!==name?[source.name]:[]),profileUrl].filter((x,i,a)=>x&&x!==name&&a.indexOf(x)===i).join(" · ");
        entries.push({key:identity,name,secondary,kind,generation:item.generation,author_key:watch?locator:null,
          handle:kind==="twitter"?endpoint.label:kind==="youtube"?profileUrl.split("/").pop():null,
          terms:[name,provider,locator,profileUrl,endpoint.label,source?.name,...(source?.aliases||[]),...(source?.search_terms||[])].filter(Boolean)});
      }
    }
  }
  return entries;
}
function connectorQuery(query){
  const filters={};
  const text=query.replace(/(^|\s)(connector|status):([a-z_-]+)(?=\s|$)/gi,(part,gap,key,value)=>{
    filters[key.toLowerCase()]=value.toLowerCase();return gap;
  }).trim();
  if(filters.connector==="x")filters.connector="twitter";
  return {...filters,text};
}
function rankedConnectorSources(query){
  const normalize=value=>sourceLabelKey(value).replace(/^@/,"");
  const {text,connector,status}=connectorQuery(query),q=normalize(text);
  if(!q&&!connector&&!status)return [];
  const providers=new Map(connectorItems.map(item=>[item.generation,item]));
  return connectorFinderEntries().filter(entry=>{
    if(connector&&connector!==entry.kind)return false;
    if(!status)return true;
    const item=providers.get(entry.generation);
    const member=entry.author_key?item.authors?.find(a=>a.author_url===entry.author_key):item;
    return member&&({failed:member.error_code,paused:!item.enabled||!member.enabled,pending:member.pending_batch})[status];
  }).map(entry=>{
    // A sibling's handle can find this source, but the exact endpoint should open first.
    const rank=entry.handle&&normalize(entry.handle)===q?-1:Math.min(...entry.terms.map(term=>{
      const value=normalize(term);
      return value===q?0:value.startsWith(q)?1:value.includes(q)?2:Infinity;
    }));
    return {entry,rank};
  }).filter(x=>Number.isFinite(x.rank)).sort((a,b)=>a.rank-b.rank||
    a.entry.name.localeCompare(b.entry.name)||a.entry.secondary.localeCompare(b.entry.secondary)).map(x=>x.entry);
}
function closeConnectorFinder(){
  field("connector-source-options").hidden=true;
  const input=field("connector-source-finder");
  input.setAttribute("aria-expanded","false");input.removeAttribute("aria-activedescendant");
  connectorFinderActive=-1;connectorFinderSignature="";
}
function highlightConnectorSource(index){
  connectorFinderActive=index;
  const list=field("connector-source-options"),input=field("connector-source-finder");
  const options=list.querySelectorAll('[role="option"]');
  options.forEach((option,i)=>option.setAttribute("aria-selected",String(i===index)));
  const active=options[index];
  if(active){
    input.setAttribute("aria-activedescendant",active.id);
    // Scroll the options list, never the page underneath the sticky finder.
    const top=active.offsetTop,bottom=top+active.offsetHeight;
    if(top<list.scrollTop)list.scrollTop=top;
    else if(bottom>list.scrollTop+list.clientHeight)list.scrollTop=bottom-list.clientHeight;
  }else input.removeAttribute("aria-activedescendant");
}
function chooseConnectorSource(entry){
  const current=connectorFinderEntries().find(item=>item.key===entry.key);
  if(!current){renderConnectorFinder();throw Error("The monitored source is no longer configured.");}
  focusConnectorSource(current);
  field("connector-source-finder").value="";closeConnectorFinder();
}
function renderConnectorFinder(){
  const input=field("connector-source-finder"),list=field("connector-source-options");
  if(!input.value.trim()||input.disabled){closeConnectorFinder();return;}
  const matches=rankedConnectorSources(input.value);
  const next=matches.slice(0,16),signature=JSON.stringify([next,matches.length]);
  if(signature===connectorFinderSignature&&!list.hidden)return;
  const previous=connectorFinderOptions[connectorFinderActive]?.key;
  connectorFinderOptions=next;connectorFinderSignature=signature;
  list.replaceChildren();
  next.forEach((entry,i)=>{
    const option=append(list,"div","");option.className="model-option";option.id=list.id+"-"+i;
    option.setAttribute("role","option");option.setAttribute("aria-selected","false");
    option.append(connectorProviderIcon(entry.kind));
    const labels=append(option,"div","");
    append(labels,"strong",entry.name);append(labels,"span",entry.secondary).className="muted";
    option.addEventListener("mousedown",event=>event.preventDefault());
    option.onclick=report(()=>chooseConnectorSource(entry));
  });
  if(!next.length)quietText(list,"No matching monitored sources.");
  else if(matches.length>next.length)quietText(list,formatNumber(matches.length)+" matches · type to narrow");
  list.hidden=false;input.setAttribute("aria-expanded","true");
  highlightConnectorSource(next.findIndex(entry=>entry.key===previous));
}
const connectorFinder=field("connector-source-finder");
connectorFinder.addEventListener("focus",renderConnectorFinder);
connectorFinder.addEventListener("input",renderConnectorFinder);
connectorFinder.addEventListener("blur",closeConnectorFinder);
clearableSearch(connectorFinder,()=>{});
connectorFinder.onkeydown=event=>{
  if(event.key==="Escape"){event.preventDefault();closeConnectorFinder();return;}
  if(event.key==="ArrowDown"||event.key==="ArrowUp"){
    event.preventDefault();if(field("connector-source-options").hidden)renderConnectorFinder();
    const n=connectorFinderOptions.length;
    if(n&&!field("connector-source-options").hidden)highlightConnectorSource(connectorFinderActive<0?(event.key==="ArrowDown"?0:n-1):
      (connectorFinderActive+(event.key==="ArrowDown"?1:-1)+n)%n);
  }else if(event.key==="Enter"){
    event.preventDefault();void report(()=>{
      const {text,connector,status}=connectorQuery(connectorFinder.value);
      const provider=connector||activeConnectorTab;
      if(connectorFinderActive<0&&!text&&(status||connector)&&provider!=="overview"&&
          (!status||["failed","paused","pending"].includes(status))&&configuredConnectorTabs().includes(provider)){
        selectConnectorTab(provider,{navigate:false});
        for(const item of connectorItems.filter(i=>i.definition.kind===provider)){
          connectorSourceFilters.set(item.generation,status||"all");
          desk.providerState(item).mode="sources";
        }
        connectorFinder.value="";closeConnectorFinder();
        renderConnectors(connectorItems,true);rememberNavigation();return;
      }
      const match=connectorFinderOptions[connectorFinderActive]|| (connectorFinderOptions.length===1?connectorFinderOptions[0]:null);
      if(match&&!field("connector-source-options").hidden)chooseConnectorSource(match);
      else renderConnectorFinder();
    })(event);
  }
};
const sourceKinds={unknown:"Unspecified",person:"Person",publication:"Publication",organization:"Organization",search:"Saved search"};
const sourcePriorities={high:"High",standard:"Standard",experimental:"Experimental"};
let sourceGroupingScope=null;
function sourceGroupingKey(){return "docsrc-source-grouping:"+browserSession?.installation;}
function defaultSourceGrouping(){
  try{if(localStorage.getItem(sourceGroupingKey())==="category")return "category";}catch{}
  return "priority";
}
field("settings-source-grouping").onchange=report(()=>{
  const value=field("settings-source-grouping").value;
  localStorage.setItem(sourceGroupingKey(),value);
  field("source-directory-grouping").value=value;
});
function researchPriorityBadge(parent,priority,onClick=null){
  if(!Object.hasOwn(sourcePriorities,priority))return;
  const label=sourcePriorities[priority]+" research priority";
  if(onClick){
    const control=button(parent,label,onClick,"quiet source-priority-badge");
    control.title="Show "+sourcePriorities[priority].toLowerCase()+"-priority sources";
  }else badge(parent,label,priority==="high"?"info":"neutral");
}
const sourceEndpointStatus={monitoring:"Monitoring enabled",paused:"Paused",pending:"Pending configuration",removed:"No longer monitored"};
const sourceLabelKey=value=>value.normalize("NFKC").trim().toLowerCase();
function sourceCategoryOptions(){
  const unique=new Map();
  for(const item of sourceDirectoryItems)for(const [i,category] of item.categories.entries()){
    const key=item.category_keys[i];
    if(!unique.has(key))unique.set(key,category);
  }
  return [...unique].sort((a,b)=>a[1].localeCompare(b[1]));
}
function visibleSourceEndpoints(item,platform=field("source-directory-platform").value,status=field("source-directory-status").value){
  return item.endpoints.filter(ep=>(!platform||ep.platform===platform)&&
    (status==="all"||(status==="tracked"?["monitoring","paused"].includes(ep.status):ep.status===status)));
}
function sourceVisible(item,endpoints,platform,status){
  return endpoints.length>0||!item.endpoints.length&&!platform&&status==="all";
}
function updateSourceFinderOptions(){
  const options=new Map();
  for(const item of sourceDirectoryItems){
    const endpoints=visibleSourceEndpoints(item);
    if(!sourceVisible(item,endpoints,field("source-directory-platform").value,field("source-directory-status").value))continue;
    for(const label of [sourceDisplayName(item),item.name,sourcePriorities[item.research_priority],...item.aliases,...item.categories,...(item.search_terms||[]),
      ...endpoints.flatMap(ep=>[sourceEndpointName(ep),ep.label,ep.locator,sourceEndpointUrl(ep)])]){
      if(label&&label.length<=256&&!options.has(sourceLabelKey(label)))options.set(sourceLabelKey(label),label);
    }
  }
  field("source-directory-options").replaceChildren(...[...options.values()].sort((a,b)=>a.localeCompare(b)).map(label=>new Option(label,label)));
}
function updateSourceCategoryFilter(){
  const select=field("source-directory-category"),value=select.value;
  select.replaceChildren(new Option("All categories",""),new Option("Uncategorized","uncategorized"),
    ...sourceCategoryOptions().map(([key,name])=>new Option(name,"tag:"+key)));
  if([...select.options].some(option=>option.value===value))select.value=value;
  updateSourceFinderOptions();
}
// Profile lookups never delay the initial directory render or destroy an
// open inline editor. Long-running requests are fenced by the directory epoch.
async function refreshSourceProfiles(epoch,collection,{force=false,renderPending=false}={}){
  const scope=undoScope();
  const current=()=>scope===undoScope()&&epoch===sourceDirectoryEpoch&&collection===selectedCollection&&activePage==="sources-page"&&!sessionSuspended;
  const schedule=options=>{if(current())sourceProfileTimer=setTimeout(()=>void refreshSourceProfiles(epoch,collection,options),2000);};
  const editing=()=>sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryBusy||sourceDirectoryInspector();
  const render=()=>preserveViewport(()=>{updateSourceCategoryFilter();renderSourceDirectory();});
  if(!current())return;
  if(editing()){schedule({force,renderPending});return;}
  if(renderPending)render();
  const cache=sourceProfileCache(scope),keys=sourceProfileKeys(sourceDirectoryItems.flatMap(item=>item.endpoints));
  if(!keys.size||(!force&&sourceProfilesFresh(cache,keys)))return;
  try{
    const data=await call("/api/v2/sources/profiles");
    if(!current())return;
    const changed=cacheSourceProfiles(cache,keys,data),defer=changed&&editing();
    // A committed name changes the source's edit revision and search terms.
    if(!data.pending&&data.items.some(p=>p.display_name&&!savedSourceProfiles.get(cache)?.has(sourceProfileKey(p)))){
      await loadSourceDirectory();
      return;
    }
    if(changed&&!defer)render();
    if(data.pending||defer)schedule({force:!!data.pending,renderPending:!!defer});
  }catch{/* Cosmetic provider data must not block source management. */}
}
async function loadSourceDirectory(){
  if(sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryBusy||sourceDirectoryInspector()){
    sourceDirectoryRefreshPending=true;
    return;
  }
  sourceDirectoryRefreshPending=false;
  clearTimeout(sourceProfileTimer);
  const epoch=++sourceDirectoryEpoch,collection=selectedCollection,scope=undoScope();
  if(sourceGroupingScope!==scope){
    sourceGroupingScope=scope;
    field("source-directory-grouping").value=defaultSourceGrouping();
    field("source-directory-priority").value="";
    field("source-directory-category").value="";
    field("source-directory-list").replaceChildren();
    field("source-directory-count").textContent="";
    field("source-library-query").value="";
    sourceDirectoryItems=[];
    sourceCategoryRevisions={};
    updateSourceCategoryFilter();
  }
  const data=await call("/api/v2/sources");
  if(scope!==undoScope()||epoch!==sourceDirectoryEpoch||collection!==selectedCollection||activePage!=="sources-page")return;
  if(sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryInspector()){
    sourceDirectoryRefreshPending=true;
    return;
  }
  seedSourceProfiles(data.profiles);
  sourceDirectoryItems=data.items;sourceCategoryRevisions=data.category_revisions;
  preserveViewport(()=>{updateSourceCategoryFilter();renderSourceDirectory();});
  void refreshSourceProfiles(epoch,collection);
}
function refreshSourceDirectoryAfterEdit(){
  if(sourceDirectoryRefreshPending&&activePage==="sources-page"&&!sourceDirectoryEditor&&!sourceDirectoryRename&&!sourceDirectoryInspector())
    void report(loadSourceDirectory)();
}
function filterSourceDirectory(){
  if(sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryBusy)return;
  preserveViewport(()=>renderSourceDirectory());
}
function visitSourceCategory(key){
  if(sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryBusy)
    throw Error("Save or cancel the current edit before opening a category.");
  sourceDirectoryInspector()?.close();
  const value="tag:"+key;
  desk.setDirectory("details");
  field("source-directory-grouping").value="category";
  field("source-directory-priority").value="";
  field("source-directory-category").value=value;
  field("source-directory-platform").value="";
  const query=field("source-directory-query");query.value="";query.dispatchEvent(new Event("input"));
  const group=field("source-directory-list").querySelector(".source-directory-group");
  group?.scrollIntoView({block:"start"});
  group?.querySelector(".source-category-name")?.focus({preventScroll:true});
}
async function visitResearchPriority(priority){
  const fromDirectory=activePage==="sources-page";
  if(!fromDirectory)await showPage("sources-page");
  if(activePage!=="sources-page"||sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryBusy)return;
  sourceDirectoryInspector()?.close();
  if(!field("source-library-view").hidden)desk.setDirectory("table");
  field("source-directory-grouping").value="priority";
  field("source-directory-category").value="";
  field("source-directory-priority").value=priority;
  field("source-directory-platform").value="";
  if(!fromDirectory)field("source-directory-status").value="all";
  const query=field("source-directory-query");query.value="";query.dispatchEvent(new Event("input"));
  field("source-directory-priority").focus({preventScroll:true});
}
// A source shortcut uses the durable directory ID, not one of its display
// names. Additional author/keyword filters still narrow the selected source.
function readMonitoredScope(route){
  const id=route.get("monitored-source");
  return id&&/^[0-9a-f]{32}$/.test(id)?{id,name:(route.get("monitored-source-name")||"Selected source").slice(0,256)}:null;
}
function setMonitoredScope(prefix,scope){
  if(prefix==="stage")stageSourceScope=scope;else librarySourceScope=scope;
  field(prefix+"-source-scope").hidden=!scope;
  field(prefix+"-source-label").title="";
  field(prefix+"-source-label").textContent=scope?"Source: "+scope.name:"";
}
function restoreLibrarySearch(){
  restoreQueueSearch("library",librarySearch);
}
function resetLibraryFilters(){
  librarySearch={query:"",author:"",tag:"",kind:"",website:"",since:"",until:"",origin:"all"};
  restoreLibrarySearch();
  setMonitoredScope("library",null);
}
field("library-source-clear").onclick=report(()=>{
  if(libraryBatchBusy)return;
  setMonitoredScope("library",null);rememberNavigation();return library();
});
field("stage-source-clear").onclick=report(()=>{
  setMonitoredScope("stage",null);clearStageSelection();rememberNavigation();return list();
});
async function visitSourceDocuments(item,page){
  if(page==="library-page"){
    activeLibraryTab="sources";
    resetLibraryFilters();
    setMonitoredScope("library",{id:item.id,name:sourceDisplayName(item)});
  }else{
    resetStageFilters();
    setMonitoredScope("stage",{id:item.id,name:sourceDisplayName(item)});
    setStageView("inbox");
  }
  await showPage(page);
}
function sourceCategoryButtons(parent,item){
  for(const [i,label] of item.categories.entries()){
    const tag=button(parent,label,()=>visitSourceCategory(item.category_keys[i]),"quiet source-category-badge");
    tag.title="View the "+label+" category";
  }
}
function sourceCard(parent,item,groupKey,visibleEndpoints){
  const card=append(parent,"section","");card.className="source-directory-card";
  card.dataset.scrollKey="directory:"+item.id+":"+groupKey;
  card.dataset.undoKey="directory:"+item.id;
  card.toggleAttribute("data-undo-pending",undoPending(card.dataset.undoKey));
  const heading=append(card,"div","");heading.className="panel-heading";
  const title=append(heading,"div","");title.className="status-title";
  append(title,"h3",sourceDisplayName(item));
  if(item.kind!=="unknown")badge(title,sourceKinds[item.kind],"neutral");
  const priority=item.research_priority||"standard";
  researchPriorityBadge(title,priority,()=>visitResearchPriority(priority));
  sourceCategoryButtons(title,item);
  const controls=append(heading,"div","");controls.className="toolbar source-directory-actions";
  const edit=button(controls,"Edit",()=>openSourceDirectoryEditor(card,item,"edit",edit));
  edit.setAttribute("aria-expanded","false");edit.dataset.scrollKey=card.dataset.scrollKey+":edit";
  if(sourceDirectoryItems.length>1){
    const merge=button(controls,"Merge",()=>openSourceDirectoryEditor(card,item,"merge",merge),"quiet");
    merge.setAttribute("aria-expanded","false");merge.dataset.scrollKey=card.dataset.scrollKey+":merge";
  }
  if(item.endpoints.every(ep=>ep.status==="removed")){
    const remove=button(controls,"Delete source",async()=>{
      const scope=undoScope(), key=card.dataset.undoKey, path="/api/v2/sources/delete";
      const selection={id:item.id,revision:item.revision};
      await call(path,{...selection,check_only:true});
      if(scope!==undoScope()||activePage!=="sources-page")return;
      card.closest("dialog")?.close();
      queueRequest("Deleting "+sourceDisplayName(item),[key],path,selection,
        "sources-page","Source removed from the directory.");
    },"danger");
    remove.title="Available when there are no saved or withdrawn documents for this source";
  }
  if(item.aliases.length){
    const aliases=append(card,"p","Aliases: "+item.aliases.join(" · "));aliases.className="muted source-directory-aliases";
  }
  if(item.monitoring_reason)append(card,"p",item.monitoring_reason).className="monitoring-reason source-directory-reason";
  const accounts=append(card,"div","");accounts.className="source-directory-endpoints";
  if(!item.endpoints.length)append(accounts,"p","No monitoring endpoints").className="muted";
  for(const endpoint of visibleEndpoints){
    const row=append(accounts,"div","");row.className="source-directory-endpoint";
    const account=append(row,"div","");account.className="source-directory-endpoint-info";
    const top=append(account,"div","");top.className="status-title";
    const profile=sourceProfile(endpoint);
    top.append(sourceEndpointIcon(endpoint,profile));
    append(top,"strong",sourceEndpointName(endpoint));
    if(endpoint.protected){
      protectedLock(top);
      badge(top,"Protected","warn");
    }else badge(top,sourceEndpointStatus[endpoint.status],endpoint.status==="monitoring"?"good":endpoint.status==="paused"?"warn":"neutral");
    routingBadge(top,endpoint.effective_policy,endpoint.routing_mixed);
    if(endpoint.platform!=="pubmed"&&endpoint.locator.startsWith("https://"))
      link(account,sourceEndpointUrl(endpoint),sourceEndpointUrl(endpoint));
    else append(account,"p",endpoint.locator);
    const total=endpoint.platform==="twitter"&&profilePostCount(endpoint);
    if(total)quietText(account,total);
    if(profile.description)append(account,"p",profile.description).className="muted source-profile-description";
    const actions=append(row,"div","");actions.className="toolbar source-endpoint-actions";
    if(endpoint.generation){
      button(actions,"Connector settings",()=>visitSourcePreferences({
        kind:endpoint.platform,generation:endpoint.generation,author_key:isWatchKind(endpoint.platform)?endpoint.locator:null
      }),"quiet");
    }
    if(item.endpoints.length>1){
      const separate=button(actions,"Separate",()=>openSourceDirectoryEditor(card,item,"separate",separate,endpoint),"quiet");
      separate.setAttribute("aria-expanded","false");separate.dataset.scrollKey=card.dataset.scrollKey+":separate:"+endpoint.platform+":"+endpoint.locator;
    }
  }
  const quick=append(card,"footer","");quick.className="toolbar source-directory-quick-actions";
  button(quick,"Library",()=>visitSourceDocuments(item,"library-page"),"quiet");
  button(quick,"Staging",()=>visitSourceDocuments(item,"staging-page"),"quiet");
}
function renderSourceDirectory(){
  const list=field("source-directory-list"),query=sourceLabelKey(field("source-directory-query").value),
    category=field("source-directory-category").value,platform=field("source-directory-platform").value,
    status=field("source-directory-status").value,grouping=field("source-directory-grouping").value,
    priority=field("source-directory-priority").value;
  const groups=new Map(),categoryNames=new Map(sourceCategoryOptions());
  // The status filter applies to the endpoint rows as well as the identities.
  const visibleEndpoints=item=>visibleSourceEndpoints(item,platform,status);
  const items=sourceDirectoryItems.filter(item=>{
    if(!sourceVisible(item,visibleEndpoints(item),platform,status))return false;
    if(priority&&(item.research_priority||"standard")!==priority)return false;
    if(category==="uncategorized"&&item.categories.length)return false;
    if(category.startsWith("tag:")&&!item.category_keys.some(key=>"tag:"+key===category))return false;
    return !query||sourceLabelKey([item.name,item.monitoring_reason,sourcePriorities[item.research_priority],...item.aliases,...item.categories,...(item.search_terms||[]),
      ...visibleEndpoints(item).flatMap(ep=>[sourcePlatforms[ep.platform],sourceEndpointName(ep),sourceProfile(ep).description,ep.label,ep.locator,sourceEndpointUrl(ep)])].join("\n")).includes(query);
  });
  for(const item of items){
    const keys=grouping==="priority"?[item.research_priority||"standard"]:
      item.categories.length?item.category_keys.map(key=>"tag:"+key):["uncategorized"];
    for(const key of new Set(keys)){
      if(grouping==="category"&&category&&key!==category)continue;
      if(!groups.has(key))groups.set(key,[]);
      groups.get(key).push(item);
    }
  }
  list.replaceChildren();
  field("source-directory-count").textContent=items.length+" "+(items.length===1?"source":"sources")+" · "+
    items.reduce((count,item)=>count+visibleEndpoints(item).filter(ep=>["monitoring","paused"].includes(ep.status)).length,0)+" configured endpoints";
  if(!items.length){
    append(list,"p",sourceDirectoryItems.length?"No sources match these filters.":"No sources yet.").className="muted";
    if(!sourceDirectoryItems.length){
      button(list,"Add from library",()=>{desk.setDirectory("library");return loadSourceLibrary();},"quiet");
      button(list,"Configure connectors",()=>showPage("connectors-page"),"quiet");
    }
    return;
  }
  desk.directory(list,items,visibleEndpoints);
  const order=Object.keys(sourcePriorities);
  const label=key=>grouping==="priority"?sourcePriorities[key]:key==="uncategorized"?"Uncategorized":categoryNames.get(key.slice(4));
  for(const [key,members] of [...groups].sort((a,b)=>
    grouping==="priority"?order.indexOf(a[0])-order.indexOf(b[0]):
    a[0]==="uncategorized"?1:b[0]==="uncategorized"?-1:label(a[0]).localeCompare(label(b[0])))){
    const group=append(list,"section","");group.className="source-directory-group";
    group.dataset.scrollKey="source-"+grouping+":"+key;
    const summary=append(group,"h3","");
    const name=append(summary,"span",label(key));
    if(grouping==="category"&&key!=="uncategorized"){
      name.className="source-category-name";categoryRenameTrigger(name,key.slice(4));
    }
    append(summary,"span",String(members.length)).className="muted";
    const rows=append(group,"div","");rows.className="rows source-directory-rows";
    for(const item of members)sourceCard(rows,item,key,visibleEndpoints(item));
  }
}
function categoryRenameTrigger(label,key){
  label.tabIndex=0;label.title="Double-click or press F2 to rename category";
  label.setAttribute("aria-label",label.textContent+": double-click or press F2 to rename");
  label.ondblclick=event=>{event.preventDefault();event.stopPropagation();renameSourceCategory(label,key);};
  label.onkeydown=event=>{if(event.key==="F2"){event.preventDefault();event.stopPropagation();renameSourceCategory(label,key);}};
}
function renameSourceCategory(label,key){
  if(sourceDirectoryEditor||sourceDirectoryRename||sourceDirectoryBusy)return;
  const input=document.createElement("input");input.type="text";input.maxLength=256;input.value=label.textContent;
  input.setAttribute("aria-label","Rename category");input.className="source-category-rename";
  const previous=label.textContent,revision=sourceCategoryRevisions[key];
  sourceDirectoryRename={input,key};label.replaceWith(input);setSourceDirectoryEditing(true,input);
  input.onclick=event=>event.stopPropagation();
  function close(){
    if(sourceDirectoryBusy)return;
    sourceDirectoryRename=null;input.replaceWith(label);setSourceDirectoryEditing(false);label.focus({preventScroll:true});
    refreshSourceDirectoryAfterEdit();
  }
  input.onkeydown=async event=>{
    if(!["Enter","Escape"].includes(event.key))return;
    event.preventDefault();event.stopPropagation();
    if(event.key==="Escape"||input.value.trim()===previous){close();return;}
    if(!input.value.trim()){input.setCustomValidity("Enter a category name.");input.reportValidity();return;}
    const requested=input.value.trim(),collection=selectedCollection;
    sourceDirectoryBusy=true;input.disabled=true;
    try{
      const data=await call("/api/v2/sources/rename-category",{key,name:requested,revision});
      if(collection!==selectedCollection)return;
      const selected=field("source-directory-category").value==="tag:"+key;
      seedSourceProfiles(data.profiles);
      sourceDirectoryItems=data.items;sourceCategoryRevisions=data.category_revisions;sourceDirectoryRename=null;
      preserveViewport(()=>{
        setSourceDirectoryEditing(false);updateSourceCategoryFilter();
        if(selected){
          const next=sourceCategoryOptions().find(([,name])=>name.normalize("NFC")===requested.normalize("NFC"));
          if(next)field("source-directory-category").value="tag:"+next[0];
        }
        renderSourceDirectory();
      });
      announce("Category renamed.");
    }catch(error){field("notice").classList.add("error");field("status").textContent=actionFailure("Rename source category",error,{subject:{title:previous},area:"Sources"});input.disabled=false;input.focus();}
    finally{sourceDirectoryBusy=false;refreshSourceDirectoryAfterEdit();}
  };
  input.oninput=()=>input.setCustomValidity("");
  input.onblur=()=>{if(!sourceDirectoryBusy&&sourceDirectoryRename?.input===input)close();};
  input.focus({preventScroll:true});input.select();
}
function sourceDirectoryInspector(){
  return field("sources-page").querySelector("dialog.source-inspector[open]");
}
let sourceLibraryEpoch=0;
async function loadSourceLibrary(offset=0,query=field("source-library-query").value){
  const scope=undoScope(),epoch=++sourceLibraryEpoch;
  const current=()=>scope===undoScope()&&epoch===sourceLibraryEpoch&&activePage==="sources-page"&&!field("source-library-view").hidden;
  const status=field("source-library-status"),list=field("source-library-list");
  const previous=field("source-library-previous"),next=field("source-library-next");
  status.textContent="Loading authors…";
  list.replaceChildren();previous.hidden=next.hidden=true;
  let result;
  try{
    result=await call("/api/v2/sources/library-authors?"+new URLSearchParams({query,offset}));
  }catch(error){
    if(current())status.textContent=actionFailure("Load authors from the Library",error,{area:"Sources"});
    return;
  }
  if(!current())return;
  if(!result.items.length){
    if(offset)return loadSourceLibrary(0,query);
    status.textContent=query?"No bylines match your search.":"No indexed bylines in this collection.";
    return;
  }
  status.textContent="";
  const scroller=append(list,"div","");scroller.className="table-scroll source-library-table";
  scroller.tabIndex=0;scroller.setAttribute("role","region");scroller.setAttribute("aria-label","Library authors");
  const table=append(scroller,"table",""),head=append(append(table,"thead",""),"tr","");
  for(const label of ["Byline","Documents","Source"]){append(head,"th",label).scope="col";}
  const body=append(table,"tbody","");
  for(const entry of result.items){
    const row=append(body,"tr",""),byline=append(row,"td","");
    const suffix=entry.handle?" (@"+entry.handle+")":"";
    const name=suffix&&entry.display.toLowerCase().endsWith(suffix)?entry.display.slice(0,-suffix.length):entry.display;
    if(!entry.handle||name.toLowerCase()!=="@"+entry.handle)append(byline,"strong",name);
    const evidence=append(byline,"div","");evidence.className="muted";
    if(entry.handle)link(evidence,"@"+entry.handle,"https://x.com/"+entry.handle);
    else evidence.textContent="Byline only";
    append(row,"td",formatNumber(entry.source_count));
    const open=append(append(row,"td",""),"button","");
    open.type="button";open.className="quiet";
    const update=()=>{
      open.textContent=entry.source_id?"View source":"Add to Sources";
      open.setAttribute("aria-label",open.textContent+" · "+entry.display+(entry.handle?"":" · Byline only"));
      if(entry.source_id)open.setAttribute("aria-haspopup","dialog");
    };
    open.onclick=report(async()=>{
      open.disabled=true;
      try{
        if(!entry.source_id){
          const added=await call("/api/v2/sources/add-library-author",{author_key:entry.author_key,verified_handle:!!entry.handle});
          if(scope!==undoScope())return;
          entry.source_id=added.source_id;
          await loadSourceDirectory();
          if(current()){update();announce("Author added to Sources.");}
          return;
        }
        let item=sourceDirectoryItems.find(source=>source.id===entry.source_id);
        if(!item){
          await loadSourceDirectory();
          item=sourceDirectoryItems.find(source=>source.id===entry.source_id);
        }
        if(!current())return;
        if(!item){await loadSourceLibrary(offset,query);return;}
        openSourceDirectoryInspector(item,open);
      }finally{open.disabled=false;}
    });
    update();
  }
  for(const [control,target] of [[previous,result.previous_offset],[next,result.next_offset]]){
    control.hidden=target===null;
    control.onclick=report(async()=>{
      await loadSourceLibrary(target,query);
      if(scope===undoScope())field("source-library-list").querySelector(".table-scroll")?.focus();
    });
  }
}
field("source-library-search").onsubmit=report(()=>loadSourceLibrary());
clearableSearch(field("source-library-query"),()=>void loadSourceLibrary());
function openSourceDirectoryInspector(item,trigger){
  const panel=append(field("sources-page"),"dialog","");
  panel.className="source-inspector";
  panel.setAttribute("aria-label",sourceDisplayName(item)+" source details");
  append(panel,"p","Source details").className="desk-label";
  const alert=append(panel,"p","");alert.className="inspector-error";alert.setAttribute("role","alert");
  sourceCard(panel,item,"inspector",item.endpoints);
  panel.oncancel=event=>{if(sourceDirectoryBusy)event.preventDefault();};
  panel.onclose=()=>{
    if(sourceDirectoryEditor&&panel.contains(sourceDirectoryEditor.panel)){
      sourceDirectoryEditor=null;
      setSourceDirectoryEditing(false);
    }
    panel.remove();
    if(activePage!=="sources-page")return;
    const restore=trigger.isConnected?trigger:field("source-directory-list").querySelector(
      `.directory-table [data-undo-key="directory:${item.id}"] .source-open`);
    restore?.focus({preventScroll:true});
    refreshSourceDirectoryAfterEdit();
  };
  DardaUI.openDialog(panel);
  panel.querySelector(".source-directory-actions button")?.focus({preventScroll:true});
}
function setSourceDirectoryEditing(editing,trigger){
  for(const control of field("sources-page").querySelectorAll("button,input,select")){
    if(!control.closest(".source-directory-editor,.dialog-close")&&control!==trigger)control.disabled=editing;
  }
}
function sourceEditorField(form,label,control){
  const wrapper=append(form,"label",label);
  control.setAttribute("aria-label",label);wrapper.append(control);return control;
}
function closeSourceDirectoryEditor(){
  const editor=sourceDirectoryEditor;
  if(!editor||sourceDirectoryBusy)return;
  sourceDirectoryEditor=null;
  preserveViewport(()=>{
    panelToggleState(editor.trigger,false,editor.label,"Close editor");
    editor.panel.remove();setSourceDirectoryEditing(false);
  },{closing:editor.panel,returnTo:viewportKey(editor.trigger)});
  refreshSourceDirectoryAfterEdit();
}
async function saveSourceDirectory(action,body){
  if(sourceDirectoryBusy||!sourceDirectoryEditor)return;
  const editor=sourceDirectoryEditor,collection=selectedCollection;
  sourceDirectoryBusy=true;
  const controls=[...editor.panel.querySelectorAll("input,select,textarea,button"),editor.trigger];
  const before=controls.map(control=>control.disabled);
  controls.forEach(control=>control.disabled=true);
  try{
    const result=await call("/api/v2/sources/"+action,body);
    if(collection!==selectedCollection||sourceDirectoryEditor!==editor)return;
    sourceDirectoryItems=result.items;sourceCategoryRevisions=result.category_revisions;sourceDirectoryEditor=null;
    preserveViewport(()=>{
      editor.panel.closest("dialog")?.close();
      setSourceDirectoryEditing(false);updateSourceCategoryFilter();renderSourceDirectory();
    },{closing:editor.panel,returnTo:viewportKey(editor.trigger)});
    announce(action==="edit"?"Source details saved.":action==="merge"?"Sources merged.":"Endpoint separated.");
  }finally{
    sourceDirectoryBusy=false;
    if(sourceDirectoryEditor===editor)controls.forEach((control,i)=>control.disabled=before[i]);
    refreshSourceDirectoryAfterEdit();
  }
}
function openSourceDirectoryEditor(card,item,mode,trigger,endpoint=null){
  if(sourceDirectoryBusy||sourceDirectoryRename)return;
  if(sourceDirectoryEditor?.trigger===trigger){closeSourceDirectoryEditor();return;}
  if(sourceDirectoryEditor)return;
  const panel=append(card,"div","");panel.className="source-directory-editor connector-inline-editor";
  const label=trigger.textContent;
  sourceDirectoryEditor={panel,trigger,label};setSourceDirectoryEditing(true,trigger);
  panelToggleState(trigger,true,label,"Close editor");
  const form=append(panel,"form","");form.className="form-grid";
  const title=append(form,"h4",mode==="edit"?"Source details":mode==="merge"?"Merge another source into "+sourceDisplayName(item):"Separate endpoint");title.className="form-wide";
  const actions=()=>{const row=append(form,"div","");row.className="toolbar";return row;};
  let submit;
  if(mode==="edit"){
    const name=document.createElement("input");name.required=true;name.maxLength=256;name.value=item.name;
    sourceEditorField(form,"Name",name);
    const kind=document.createElement("select");
    kind.replaceChildren(...Object.entries(sourceKinds).map(([value,name])=>new Option(name,value)));kind.value=item.kind;
    sourceEditorField(form,"Type",kind);
    const priority=document.createElement("select");
    priority.replaceChildren(...Object.entries(sourcePriorities).map(([value,name])=>new Option(name,value)));
    priority.value=item.research_priority||"standard";
    sourceEditorField(form,"Research priority",priority);
    help(priority,"Included in new delivery events for this source. Polling and classification have separate settings.");
    const reason=document.createElement("textarea");reason.rows=4;reason.maxLength=2048;reason.value=item.monitoring_reason||"";
    sourceEditorField(form,"Monitoring reason (shared by all platforms)",reason).parentElement.classList.add("form-wide");
    const aliases=document.createElement("textarea");aliases.rows=4;aliases.value=item.aliases.join("\n");
    sourceEditorField(form,"Aliases (one per line)",aliases);
    for(const area of [reason,aliases])DardaUI.fitTextarea(area);
    const categories=DardaUI.mountChoiceChips(append(form,"fieldset",""),{
      label:"Categories",addLabel:"New category",options:sourceCategoryOptions().map(([,label])=>label),
      selected:item.categories,key:sourceLabelKey,maxLength:256
    });
    const lines=value=>value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
    submit=()=>{
      categories.addPending();
      return saveSourceDirectory("edit",{id:item.id,revision:item.revision,name:name.value,kind:kind.value,
        aliases:lines(aliases.value),categories:categories.values(),monitoring_reason:reason.value,research_priority:priority.value});
    };
  }else if(mode==="merge"){
    const select=document.createElement("select");select.required=true;
    select.replaceChildren(new Option("Choose a source…",""),...sourceDirectoryItems.filter(s=>s.id!==item.id)
      .map(s=>new Option(sourceDisplayName(s)+" — "+s.endpoints.map(sourceEndpointName).join(", "),s.id)));
    sourceEditorField(form,"Source to merge",select).parentElement.classList.add("form-wide");
    const preview=append(form,"p","The selected source's endpoints, name, aliases, categories and monitoring reason will be combined with this source. Its separate directory entry will be removed. No connector or document changes.");preview.className="muted form-wide";
    select.onchange=()=>{
      const other=sourceDirectoryItems.find(s=>s.id===select.value);
      preview.textContent=other?"Keep "+sourceDisplayName(item)+"; combine with "+sourceDisplayName(other)+" ("+other.endpoints.length+" endpoints). Categories: "+[...new Set([...item.categories,...other.categories])].join(", ")+". Distinct monitoring reasons will be combined. Scheduling and documents are unchanged.":
        "Choose a source to combine.";
    };
    submit=()=>{
      const other=sourceDirectoryItems.find(s=>s.id===select.value);
      if(!other)throw Error("Choose a source to merge.");
      return saveSourceDirectory("merge",{target_id:item.id,target_revision:item.revision,other_id:other.id,other_revision:other.revision});
    };
  }else{
    const description=append(form,"p","Move "+endpoint.locator+" into a new source with the same categories and monitoring reason. The current source keeps its name and aliases; you can edit the new source. Monitoring settings are unchanged.");description.className="muted form-wide";
    submit=()=>saveSourceDirectory("separate",{id:item.id,revision:item.revision,platform:endpoint.platform,locator:endpoint.locator});
  }
  const row=actions(),save=append(row,"button",mode==="edit"?"Save":mode==="merge"?"Merge sources":"Separate endpoint");
  save.className="primary";save.type="submit";
  button(row,"Cancel",closeSourceDirectoryEditor,"quiet");
  form.onsubmit=report(submit);
  form.querySelector("input,select")?.focus({preventScroll:true});
}
field("source-directory-query").oninput=filterSourceDirectory;
clearableSearch(field("source-directory-query"),filterSourceDirectory);
for(const id of ["source-directory-grouping","source-directory-priority","source-directory-category","source-directory-platform","source-directory-status"])
  field(id).onchange=()=>{updateSourceFinderOptions();filterSourceDirectory();};

let splitAuthorChoices=[], splitAuthors=new Set(), splitPreview=null, splitPreviewError="", splitTimer, splitEpoch=0;
let splitCollection=null;

function splitAuthorOptions(){
  const choices=splitAuthorChoices.filter(({key})=>!splitAuthors.has(key));
  renderAuthorSearchChoices(field("collection-split-author-options"),{
    authors:choices.map(({key})=>key),
    author_labels:Object.fromEntries(choices.map(({key,label})=>[key,label])),
    author_aliases:Object.fromEntries(choices.map(({key,aliases})=>[key,aliases||[]])),
  },undoScope());
  const selected=field("collection-split-authors");
  selected.replaceChildren();
  for(const key of splitAuthors){
    const label=splitAuthorChoices.find(author=>author.key===key)?.label||key;
    const remove=button(selected,label+" ×",()=>{
      splitAuthors.delete(key);splitAuthorOptions();queueSplitPreview();
    },"quiet");
    remove.setAttribute("aria-label","Remove "+label+" from split");
  }
}

function quoteSplitArgument(value){return "'"+String(value).replaceAll("'","'\\''")+"'";}

function updateSplitSshCommand(plan){
  const command=field("collection-split-send"),copy=field("collection-split-copy-send");
  const status=field("collection-split-ssh-status");
  field("collection-split-send-output").hidden=!plan;
  command.value="";
  copy.disabled=true;
  status.hidden=true;
  status.textContent="";
  if(!plan)return;

  const host=field("collection-split-ssh-host").value.trim();
  const target=field("collection-split-ssh-root").value;
  const remoteDoc=field("collection-split-ssh-executable").value;
  const absolutePath=value=>value.startsWith("/")&&!/[\x00-\x1f\x7f]/.test(value);
  let problem="";
  if(host||target||remoteDoc){
    if(!host||!/^[\x21-\x7e]+$/.test(host)||host.startsWith("-"))
      problem="Enter an SSH host, alias, or user@host.";
    else if(!absolutePath(target))problem="Enter an absolute path for the server installation.";
    else if(remoteDoc&&!absolutePath(remoteDoc))problem="Enter an absolute path to the remote Docsrc executable.";
  }
  if(problem){status.textContent=problem;status.hidden=false;return;}

  const quote=quoteSplitArgument;
  const args=["doc","--installation",quote(plan.state_directory),"transfer","send-split",quote(plan.workspace),
    host?quote(host):"USER@HOST",target?quote(target):"/absolute/server-root"];
  if(remoteDoc)args.push("--remote-doc",quote(remoteDoc));
  command.value=args.join(" ");
  copy.disabled=false;
}

function updateSplitCommand(){
  const serverTransfer=field("collection-split-mode").value==="server";
  field("collection-split-folder").hidden=serverTransfer;
  field("collection-split-vault-folder").hidden=!serverTransfer;
  field("collection-split-server-help").hidden=!serverTransfer;
  const target=field("collection-split-output").value.trim();
  const vaultFolder=field("collection-split-vault-name").value.trim();
  const plan=splitPreview;
  field("collection-split-vault-name").placeholder=plan?.new_name?plan.vault_folder||"":"";
  const command=field("collection-split-command"),copy=field("collection-split-copy");
  let reason="";
  if(!field("collection-split-name").value.trim())reason="Enter a new collection name.";
  else if(!plan)reason=splitPreviewError||"Calculating selection…";
  else if(plan.blockers.length)reason=plan.blockers.join(" · ");
  else if(!plan.documents)reason="Select at least one document.";
  else if(!serverTransfer&&!target)reason="Enter a new folder for the split.";
  else if(!serverTransfer&&!/^(?:\/|~\/)[^\r\n]*[^/\r\n]\/*$/.test(target))
    reason="Use a full path or a path starting with ~/ and include a new folder name.";
  field("collection-split-status").textContent=reason;
  copy.disabled=Boolean(reason);
  copy.textContent=serverTransfer?"Copy prepare command":"Copy offline split command";
  field("collection-split-offline").hidden=copy.disabled;
  updateSplitSshCommand(!copy.disabled&&serverTransfer?plan:null);
  if(copy.disabled){command.value="";return;}
  const quote=quoteSplitArgument;
  const args=["doc","--installation",quote(plan.state_directory),"--collection",quote(plan.collection),
    "collections","split",serverTransfer?"--server-transfer":quote(target)];
  if(serverTransfer&&vaultFolder)args.push("--vault-folder",quote(plan.vault_folder));
  if(!plan.include_native)args.push("--no-native");
  if(plan.include_legacy)args.push("--include-legacy");
  args.push("--new-name",quote(plan.new_name));
  for(const key of plan.authors)args.push("--include-legacy-author",quote(key));
  args.push("--confirm",quote(plan.digest));
  if(serverTransfer)args.push("--workspace",quote(plan.workspace));
  command.value=args.join(" ");
}

function queueSplitPreview(){
  clearTimeout(splitTimer);
  const epoch=++splitEpoch;
  splitPreview=null;splitPreviewError="";updateSplitCommand();
  const preview=field("collection-split-preview");
  preview.setAttribute("aria-busy","true");
  splitTimer=setTimeout(async()=>{
    try{
      const plan=await call("/api/v2/collections/"+encodeURIComponent(splitCollection)+"/collection-split/preview",{
        include_native:field("collection-split-native").checked,
        include_legacy:field("collection-split-legacy").checked,
        authors:[...splitAuthors],
        new_name:field("collection-split-name").value.trim()||null,
        server_transfer:field("collection-split-mode").value==="server",
        vault_folder:field("collection-split-mode").value==="server"
          ? field("collection-split-vault-name").value.trim()||null : null,
      });
      if(epoch!==splitEpoch)return;
      splitPreview=plan;
      splitAuthorChoices=plan.legacy_authors;splitAuthorOptions();
      preview.replaceChildren();
      detailList(preview,[...(plan.new_name?[["Collection name",plan.display_name]]:[]),
        ...(plan.new_name&&plan.vault_folder?[["Server vault folder","library/"+plan.vault_folder+"/"]]:[]),
        ["Documents in split",formatNumber(plan.documents)],
        ["Legacy documents included",formatNumber(plan.legacy_documents)],
        ["Documents only in archive",formatNumber(plan.archive_only_documents)],
        ["Semantically indexed",formatNumber(plan.indexed)],
        ["Semantic tag definitions",formatNumber(plan.semantic_tags)],["Manual tag paths",formatNumber(plan.manual_tags)],
        ["Staging inbox",formatNumber(plan.staging_inbox)],["Staging set aside",formatNumber(plan.staging_set_aside)],
        [plan.server_transfer?"Pending consumer deliveries in archive":"Pending consumer deliveries",
          formatNumber(plan.server_transfer?plan.archive_pending_deliveries:plan.pending_deliveries)],
        ["Admission audit records",formatNumber(plan.audit_records)],
        ["Configured sources",formatNumber(plan.sources)],["Registered library files",formatBytes(plan.library_bytes)]]);
      updateSplitCommand();
    }catch(error){
      if(epoch!==splitEpoch)return;
      preview.replaceChildren();splitPreview=null;splitPreviewError=actionFailure("Preview collection split",error,
        {subject:{title:collectionLabel(splitCollection)},area:"Settings"});updateSplitCommand();
    }finally{
      if(epoch===splitEpoch)preview.setAttribute("aria-busy","false");
    }
  },200);
}

function openCollectionSplit(id){
  if(id!==splitCollection){
    splitAuthors.clear();
    splitAuthorChoices=[];
    field("collection-split-author").value="";
    splitAuthorOptions();
  }
  splitCollection=id;
  field("collection-split-source").textContent="Source collection · "+collectionLabel(id);
  showDashboardDialog(field("collection-split-dialog"));
  queueSplitPreview();
}
field("collection-split-dialog").addEventListener("close",()=>{
  splitEpoch++;clearTimeout(splitTimer);splitPreview=null;
  field("collection-split-preview").replaceChildren();updateSplitCommand();
});
async function copySplitCommand(input){
  try{
    if(navigator.clipboard?.writeText){
      await navigator.clipboard.writeText(input.value);
      field("collection-split-status").textContent="Command copied.";
      return;
    }
  }catch{}
  input.focus();input.select();
  field("collection-split-status").textContent="Command selected. Copy it using your keyboard or browser menu.";
}
field("collection-split-copy").onclick=()=>copySplitCommand(field("collection-split-command"));
field("collection-split-copy-send").onclick=()=>copySplitCommand(field("collection-split-send"));
for(const id of ["collection-split-ssh-host","collection-split-ssh-root","collection-split-ssh-executable"])
  field(id).oninput=updateSplitCommand;
field("collection-split-output").oninput=updateSplitCommand;
field("collection-split-vault-name").oninput=queueSplitPreview;
field("collection-split-mode").onchange=queueSplitPreview;
field("collection-split-name").oninput=queueSplitPreview;
function addSplitAuthor(showError=false){
  const input=field("collection-split-author"),author=searchAuthor(input.id,input.value,{knownOnly:true});
  if(!author){
    if(showError&&input.value.trim())field("collection-split-status").textContent="Choose a legacy author from the suggestions.";
    return;
  }
  if(splitAuthors.size>=32){
    field("collection-split-status").textContent="Up to 32 legacy authors can be selected.";
    return;
  }
  splitAuthors.add(author);
  input.value="";
  splitAuthorOptions();queueSplitPreview();
}
field("collection-split-author").onchange=()=>addSplitAuthor();
field("collection-split-author").onkeydown=event=>{
  if(event.key==="Enter"){event.preventDefault();addSplitAuthor(true);}
};
field("collection-split-native").onchange=field("collection-split-legacy").onchange=queueSplitPreview;
