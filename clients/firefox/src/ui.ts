import type { Capabilities, Options, Receipt } from './contracts.js';
import type { Outcome } from './receipt-status.js';
export type RecentReceipt = {
    id: string;
    destination: string;
    checkedAt?: number;
    stale: boolean;
    outcome: Outcome;
    items: Array<Omit<Receipt['items'][number], 'user_assessment'> & { confidence?: string }>;
};
export type PendingCapture = {
    id: string;
    label: string;
    destination: string;
    base: string;
    attempts: number;
    nextAt: number;
    blocked: boolean;
    working: boolean;
    message: string;
};
export type ViewState = {
    profiles?: {id:string;label:string;base:string;destination:string}[];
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
export function setOptions(id: string, options: {
    value: string;
    label: string;
}[], selected?: string) {
    const e=$<HTMLSelectElement>(id);
    if(e.options.length!==options.length||options.some((o,i)=>e.options[i]?.value!==o.value||e.options[i]?.text!==o.label))
        e.replaceChildren(...options.map(o=>new Option(o.label,o.value)));
    if(selected!==undefined&&e.value!==selected&&options.some(o=>o.value===selected))e.value=selected;
}
