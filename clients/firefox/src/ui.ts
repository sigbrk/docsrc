import type { Capabilities, Options, Receipt } from './contracts.js';
import type { CapturePhase } from './api.js';
import type { Outcome } from './receipt-status.js';
export type RecentReceipt = {
    id: string;
    destination: string;
    checkedAt?: number;
    stale: boolean;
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
export type ViewState = {
    profiles?: {id:string;label:string;base:string;destination:string;access:'trusted'|'token'}[];
    activeProfile?: string;
    viewBinding?: string;
    options?: Options;
    connected: boolean;
    connectionError?: string;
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
export async function call<T>(type: string, args: Record<string, unknown> = {}): Promise<T> { const r = await browser.runtime.sendMessage({ type, ...args }) as {
    ok: boolean;
    value: T;
    error?: string;
}; if (!r?.ok)
    throw Error(r?.error || 'Extension background unavailable.'); return r.value; }
export function notice(s: string, error = false) { text('notice', s); $('notice').classList.toggle('error', error); }
export function action(id: string, fn: () => Promise<void> | void, settled?: () => void) { const b = $<HTMLButtonElement>(id); b.addEventListener('click', async (e) => { e.preventDefault(); if (b.disabled)
    return; b.disabled = true; try {
    await fn();
}
catch (e) {
    notice((e as Error).message, true);
}
finally {
    b.disabled = false;
    settled?.();
} }); }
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
