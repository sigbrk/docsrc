import { baseUrl, permissionPattern, validateOptions, validateToken, type Options } from './contracts.js';
import { $, val, checked, notice, action, call, choiceValue, setChoices, hide, text, failure, renderCompatibility, type ViewState } from './ui.js';
let state: ViewState = {connected:false};
const servers=$<HTMLFieldSetElement>('profiles');
const formElement=$<HTMLFormElement>('server-settings');
const save=$<HTMLButtonElement>('saveServer');
const profileLabel=(id=choiceValue(servers))=>state.profiles?.find(profile=>profile.id===id)?.label||val('profile-name').trim()||'New server';
function tokenField(access?: 'trusted'|'token') {
    hide('token-field',access==='trusted');
    text('token-label',access==='token'?'Capture token (optional)':'Capture token (leave blank for trusted access)');
    $<HTMLInputElement>('token').placeholder=access==='token'?'Add or refresh a collection token':'Session only';
}
function show(s: ViewState) {
    state=s;
    const profiles=s.profiles??[], current=profiles.find(p=>p.id===s.activeProfile);
    const list=$('containerDefaults');
    list.textContent=s.mappings?.length?'':'No container defaults saved.';
    for(const mapping of s.mappings??[]) {
        const row=document.createElement('p'),remove=document.createElement('button');
        const server=profiles.find(p=>p.id===mapping.profileId);
        row.textContent=mapping.store+' · '+(server?.label??'Missing server')+' / '+mapping.destination+' ';
        remove.type='button';
        remove.textContent='Remove';
        remove.onclick=async()=>{
            try {show(await call<ViewState>('removeMapping',{revision:mapping.revision}));}
            catch(e){notice(failure('Remove container default',e),true);}
        };
        row.append(remove);
        list.append(row);
    }
    setChoices(servers,[['','New server'],...profiles.map(p=>[p.id,p.label+' · '+p.base] as const)],current?.id??'');
    $('removeProfile').hidden=!current;
    $<HTMLInputElement>('profile-name').value=current?.label??'';
    $<HTMLInputElement>('base').value=s.options?.base??'http://127.0.0.1:8765';
    $<HTMLInputElement>('dev').checked=s.options?.development??false;
    $<HTMLInputElement>('dashboard').value=s.options?.dashboardPath??'/';
    text('collections',s.capabilities?.destinations.map(d=>d.label).join(', ')||'No currently authorized collections.');
    $<HTMLInputElement>('token').value='';
    tokenField(current?.access);
    renderCompatibility(s);
    const connection=s.connected?'Connected · '+s.options?.base:s.connectionError?
        failure('Connect to server',s.connectionError,current?.label,'Check the server address and capture token above.'):'Disconnected';
    notice(s.statusMessage?s.statusMessage+' '+connection:connection,!!s.connectionError&&!s.connected);
}
servers.addEventListener('change',async()=>{
    const id=choiceValue(servers),label=profileLabel(id);
    save.disabled=servers.disabled=true;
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
            tokenField();
            text('collections','Save to load the server’s collections.');
            hide('captureCompatibility',true);
            notice('');
        }
    } catch(e) { show(state); notice(failure('Switch server',e,label,'Check the saved address and token.'),true); }
    finally {save.disabled=servers.disabled=false;}
});
function form(): Options {
    return validateOptions({base:baseUrl(val('base'),checked('dev')),development:checked('dev'),
        dashboardPath:val('dashboard'),destination:'',
        publicDefault:(choiceValue(servers)?state.options?.publicDefault:undefined)??true});
}
async function saveChanges(profileId:string) {
    const o=form(), profile=val('profile-name').trim();
    if(!profile) throw Error('Enter a name for this server.');
    const token=val('token') ? validateToken(val('token')) : '';
    const pattern=permissionPattern(o.base);
    // Request only the selected host grant in this user gesture.
    const granted=await browser.permissions.request({origins:[pattern]});
    if(!granted) throw Error('Firefox host permission was declined. Allow access to this server when prompted.');
    try {
        show(await call<ViewState>('saveServer',{options:o,token,profile,profileId}));
    } catch(e) {
        if(!(state.profiles??[]).some(p=>permissionPattern(p.base)===pattern))
            await browser.permissions.remove({origins:[pattern]}).catch(()=>false);
        throw e;
    }
}
formElement.onsubmit=async event=>{
    event.preventDefault();
    if(save.disabled)return;
    const id=choiceValue(servers);
    save.disabled=servers.disabled=true;
    try {await saveChanges(id);}
    catch(e) {notice(failure(id?'Save server changes':'Add server',e,profileLabel(id),'Review the server fields and try again.'),true);}
    finally {save.disabled=servers.disabled=false;}
};
action('removeProfile',async()=>{
    const id=choiceValue(servers);
    if(id&&confirm('Remove this server and its local grants? Server records are retained.'))
        show(await call<ViewState>('removeProfile',{id}));
},undefined,()=>({item:profileLabel()}));
action('logout',async()=>show(await call<ViewState>('logout')),undefined,()=>({item:profileLabel()}));
for(const id of ['disconnect','clear']) action(id,async()=>{
    if(!confirm('Disconnect all servers and discard all pending submissions on this device? Any request Docsrc received stays on its server.'))
        return;
    show(await call<ViewState>('disconnect',{discard:true,clear:id==='clear'}));
});
void call<ViewState>('state').then(show).catch(e=>notice(failure('Load server settings',e,undefined,'Reopen Docsrc Settings.'),true));
void browser.commands?.getAll().then(commands=>{
    for(const id of ['save-article','forward-article'])
        text(id+'-shortcut',commands.find(command=>command.name===id)?.shortcut||'Unassigned');
}).catch(()=>{});
