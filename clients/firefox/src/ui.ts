import type { Capabilities, Options, Receipt } from './contracts.js';
import type { CapturePhase } from './api.js';
import type { Outcome } from './receipt-status.js';
import { compatibilityNotice, compatibilityVersions, type CaptureCompatibility } from './compatibility.js';
export type RecentReceipt = {
    id: string;
    destination: string;
    checkedAt?: number;
    stale: boolean;
    rejected?: boolean;
    outcome: Outcome;
    items: Array<Omit<Receipt['items'][number], 'user_assessment'> & { confidence?: string }>;
};
export type CaptureProgress = { startedAt: number; phase?: CapturePhase; phases?: CapturePhase[] };
export type PendingCapture = {
    id: string;
    label: string;
    destination: string;
    base: string;
    attempts: number;
    nextAt: number;
    blocked: boolean;
    working: boolean;
    operation: string;
    progress?: CaptureProgress;
    message: string;
};
export type ContainerDefault = { store:string; profileId:string; destination:string; revision:string };
export type PopupRoute = { store?:string; tabId?:number; mapping?:ContainerDefault; profileId?:string; destination?:string };
let popupRoute:PopupRoute|undefined;
export function useRoute(route?:PopupRoute) { popupRoute=route; }
export type ViewState = {
    route?:PopupRoute;
    mappings?:ContainerDefault[];
    profiles?: {id:string;label:string;base:string;destination:string;access:'trusted'|'token'}[];
    activeProfile?: string;
    viewBinding?: string;
    options?: Options;
    connected: boolean;
    connectionError?: string;
    compatibility?: CaptureCompatibility;
    submissionError?: string;
    statusMessage?: string;
    completedCapture?: string;
    capabilities?: Capabilities;
    pendingCaptures?: PendingCapture[];
    last?: RecentReceipt;
    recent?: RecentReceipt[];
    dashboard?: string;
};
export function $<T extends HTMLElement = HTMLElement>(id: string): T { const e = document.getElementById(id); if (!e)
    throw Error('Missing UI field'); return e as T; }
export const val = (id: string) => $<HTMLInputElement>(id).value;
export const checked = (id: string) => $<HTMLInputElement>(id).checked;
export function text(id: string, value: string) { $(id).textContent = value; }
export function hide(id: string, hidden: boolean) { $(id).hidden = hidden; }
export function renderCompatibility(state: ViewState) {
    const info = state.compatibility;
    const supportsContext = state.capabilities?.captureUserContext ||
        !state.capabilities?.destinations.some(d => d.handling.includes('forward') && d.id === state.options?.destination);
    const advice = info ? compatibilityNotice(info,supportsContext) : '';
    text('captureVersions',info ? compatibilityVersions(info) : '');
    text('compatibilityNotice',advice);
    hide('compatibilityNotice',!advice);
    hide('captureCompatibility',!info||document.body.classList.contains('popup')&&!advice);
}
export async function call<T>(type: string, args: Record<string, unknown> = {}): Promise<T> {
    let response: {ok:boolean;value:T;error?:string};
    try { response=await browser.runtime.sendMessage({type,...args,route:popupRoute}) as typeof response; }
    catch { throw Error('Firefox could not reach the Docsrc add-on. Reopen the add-on before trying again.'); }
    if(!response?.ok)throw Error(response?.error||'Firefox did not get a result from the Docsrc add-on. Reopen it and check the latest status.');
    return response.value;
}
export function notice(s: string, error = false) { text('notice', s); $('notice').classList.toggle('error', error); }
export function failure(action:string,error:unknown,item?:string,next?:string):string {
    const detail=error instanceof Error?error.message:typeof error==='string'?error:'';
    const heading=[action,item].filter(Boolean).join(' · ');
    return heading+' · Not confirmed. '+(detail||'Firefox did not receive a reason.')+(next?' '+next:'');
}
export function action(id:string,fn:()=>Promise<void>|void,settled?:()=>void,
                       context?:()=>{label?:string;item?:string;next?:string}) {
    const button=$<HTMLButtonElement>(id);
    button.addEventListener('click',async event=>{
        event.preventDefault();
        if(button.disabled)return;
        const {label,item,next}=context?.()??{};
        const name=label||button.getAttribute('aria-label')||button.textContent?.trim()||'Use Docsrc';
        button.disabled=true;
        try { await fn(); }
        catch(error) { notice(failure(name,error,item,next||'Check the current state in Docsrc before retrying.'),true); }
        finally { button.disabled=false;settled?.(); }
    });
}
export type Choice = readonly [value:string,label:string,disabled?:boolean];
export const choiceValue = (group:HTMLFieldSetElement) => group.querySelector<HTMLInputElement>('input:checked')?.value??'';
export function choose(group:HTMLFieldSetElement,value:string) {
    for(const input of group.querySelectorAll('input')) input.checked=input.value===value;
}
export function setChoices(group:HTMLFieldSetElement,choices:Choice[],selected:string) {
    let list=group.querySelector<HTMLDivElement>('.choice-list');
    if(!list){
        list=document.createElement('div');
        list.className='choice-list';
        group.append(list);
    }
    const inputs=list.querySelectorAll('input');
    if(inputs.length!==choices.length||choices.some(([value,label],i)=>inputs[i]?.value!==value||inputs[i]?.parentElement?.textContent!==label)){
        list.replaceChildren(...choices.map(([value,label])=>{
            const option=document.createElement('label');
            option.className='choice';
            const input=document.createElement('input');
            input.type='radio';
            input.name=group.id;
            input.value=value;
            const caption=document.createElement('span');
            caption.textContent=label;
            option.append(input,caption);
            return option;
        }));
    }
    for(const [i,input] of Array.from(list.querySelectorAll('input')).entries()) input.disabled=!!choices[i]?.[2];
    choose(group,selected);
}
