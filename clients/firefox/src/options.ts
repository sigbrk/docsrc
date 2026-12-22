import { baseUrl, permissionPattern, validateOptions, validateToken, type Options } from './contracts.js';
import { $, val, checked, notice, action, call, choiceValue, setChoices, hide, text, type ViewState } from './ui.js';
let state: ViewState = {connected:false};
const servers=$<HTMLFieldSetElement>('profiles');
function show(s: ViewState) {
    state=s;
    const profiles=s.profiles??[], current=profiles.find(p=>p.id===s.activeProfile);
    setChoices(servers,[['','New server'],...profiles.map(p=>[p.id,p.label+' · '+p.base] as const)],current?.id??'');
    $('removeProfile').hidden=!current;
    $<HTMLInputElement>('profile-name').value=current?.label??'';
    $<HTMLInputElement>('base').value=s.options?.base??'http://127.0.0.1:8765';
    $<HTMLInputElement>('dev').checked=s.options?.development??false;
    $<HTMLInputElement>('dashboard').value=s.options?.dashboardPath??'/';
    text('collections',s.capabilities?.destinations.map(d=>d.label).join(', ')||'No currently authorized collections.');
    $<HTMLInputElement>('token').value='';
    notice(s.connected?'Connected · '+s.options?.base:s.connectionError??'Disconnected / locked');
}
servers.addEventListener('change',async()=>{
    const id=choiceValue(servers);
    servers.disabled=true;
    try {
        if(id) show(await call<ViewState>('switchProfile',{id}));
        else {
            // Draft setup only. Existing destination stays active until a
            // newly verified profile has been successfully connected.
            for(const id of ['profile-name','token']) $<HTMLInputElement>(id).value='';
            $<HTMLInputElement>('base').value='http://127.0.0.1:8765';
            $<HTMLInputElement>('dev').checked=false;
            $<HTMLInputElement>('dashboard').value='/';
            hide('removeProfile',true);
            text('collections','Connect to load the server’s collections.');
        }
    } catch(e) { show(state); notice((e as Error).message,true); }
    finally {servers.disabled=false;}
});
function form(): Options {
    return validateOptions({base:baseUrl(val('base'),checked('dev')),development:checked('dev'),
        dashboardPath:val('dashboard'),destination:'',publicDefault:true});
}
async function connect(replace=false) {
    const o=form(), profile=val('profile-name').trim();
    if(!profile) throw Error('Enter a name for this server.');
    const token=val('token') ? validateToken(val('token')) : '';
    const pattern=permissionPattern(o.base);
    // Request only the selected host grant in this user gesture.
    const granted=await browser.permissions.request({origins:[pattern]});
    if(!granted) throw Error('Host permission denied.');
    try {
        show(await call<ViewState>('connect',{options:o,token,profile,replace}));
    } catch(e) {
        if(!(state.profiles??[]).some(p=>permissionPattern(p.base)===pattern))
            await browser.permissions.remove({origins:[pattern]}).catch(()=>false);
        throw e;
    }
}
action('connect',()=>connect());
action('replaceProfile',async()=>{
    if(!confirm('Replace this server and all its collection grants after reconciling pending captures? Old receipt history will not follow the new endpoint.'))
        return;
    await connect(true);
});
action('removeProfile',async()=>{
    const id=choiceValue(servers);
    if(id&&confirm('Remove this server and its local grants? Server records are retained.'))
        show(await call<ViewState>('removeProfile',{id}));
});
action('logout',async()=>show(await call<ViewState>('logout')));
for(const id of ['disconnect','clear']) action(id,async()=>{
    if(!confirm('Disconnect all servers and discard all pending submissions on this device? Any request Docsrc received stays on its server.'))
        return;
    show(await call<ViewState>('disconnect',{discard:true,clear:id==='clear'}));
});
void call<ViewState>('state').then(show).catch(e=>notice(e.message,true));
