interface Tab {
    windowId?: number;
    discarded?: boolean;
    status?: string;
    cookieStoreId?: string;
    id?: number;
    url?: string;
    title?: string;
    incognito?: boolean;
}
interface Sender {
    id?: string;
    url?: string;
    tab?: Tab;
    frameId?: number;
}
interface MenuInfo {
    menuItemId: string | number;
    frameId?: number;
    pageUrl?: string;
    frameUrl?: string;
    linkUrl?: string;
}
interface StorageArea {
    get(key: string | string[] | null): Promise<Record<string, unknown>>;
    set(items: Record<string, unknown>): Promise<void>;
    remove(key: string | string[]): Promise<void>;
    clear(): Promise<void>;
}
interface ExtensionPermissions {
    origins?: string[];
    data_collection?: string[];
}
declare const browser: {
    action?: {
        setIcon(details: {path: string} | {imageData: Record<number, ImageData>}): Promise<void>;
        setBadgeText(details: {tabId: number; text: string}): Promise<void>;
        setTitle(details: {tabId: number; title: string}): Promise<void>;
    };
    commands: {
        getAll(): Promise<Array<{name: string; shortcut: string}>>;
        onCommand: { addListener(fn: (command: string, tab?: Tab) => void | Promise<void>): void };
    };
    runtime: {
        id: string;
        getManifest(): {version: string};
        getURL(path: string): string;
        sendMessage(message: unknown): Promise<unknown>;
        sendMessage(extensionId: string, message: unknown): Promise<unknown>;
        openOptionsPage(): Promise<void>;
        onMessage: {
            addListener(fn: (message: unknown, sender: Sender) => Promise<unknown> | undefined): void;
        };
        onInstalled: {
            addListener(fn: () => void): void;
        };
    };
    storage: {
        local: StorageArea;
        session: StorageArea & {
            setAccessLevel?(x: {
                accessLevel: 'TRUSTED_CONTEXTS';
            }): Promise<void>;
        };
    };
    permissions: {
        request(p: ExtensionPermissions): Promise<boolean>;
        contains(p: ExtensionPermissions): Promise<boolean>;
        remove(p: ExtensionPermissions): Promise<boolean>;
        getAll(): Promise<ExtensionPermissions>;
        onRemoved: {
            addListener(fn: (p: ExtensionPermissions) => void): void;
        };
    };
    tabs: {
        query(q: {
            active?: boolean;
            currentWindow?: boolean;
            highlighted?: boolean;
            windowId?: number;
        }): Promise<Tab[]>;
        get(id: number): Promise<Tab>;
        remove(id: number): Promise<void>;
        create(p: {
            url: string;
        }): Promise<Tab>;
        onRemoved?: {
            addListener(fn: (id: number) => void): void;
        };
    };
    scripting: {
        executeScript<T, A extends unknown[]>(p: {
            target: {
                tabId: number;
                frameIds: number[];
            };
            func: (...args: A) => T;
            args: A;
            world?: 'ISOLATED';
        }): Promise<Array<{
            frameId: number;
            result?: T;
            error?: unknown;
        }>>;
    };
    menus: {
        removeAll(): Promise<void>;
        create(p: {
            id: string;
            title: string;
            contexts: string[];
        }): string | number;
        onClicked: {
            addListener(fn: (info: MenuInfo, tab?: Tab) => void): void;
        };
    };
};
