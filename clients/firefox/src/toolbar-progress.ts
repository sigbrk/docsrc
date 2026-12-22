let active = false;
let painting = false;
let timer: ReturnType<typeof setTimeout> | undefined;
let icon: Promise<HTMLImageElement> | undefined;

function loadIcon(): Promise<HTMLImageElement> {
    const image = new Image();
    image.src = browser.runtime.getURL('icon.svg');
    return image.decode().then(() => image);
}

function frame(image: HTMLImageElement, size: number, angle: number): ImageData {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = size;
    const ctx = canvas.getContext('2d')!;
    ctx.scale(size / 32, size / 32);
    ctx.drawImage(image, 4, 4, 24, 24);
    ctx.lineWidth = 3;
    ctx.strokeStyle = '#573583';
    ctx.beginPath();
    ctx.arc(16, 16, 14, 0, 2 * Math.PI);
    ctx.stroke();
    ctx.strokeStyle = '#e7d7ff';
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.arc(16, 16, 14, angle, angle + Math.PI * 0.7);
    ctx.stroke();
    return ctx.getImageData(0, 0, size, size);
}

async function paint() {
    const action = browser.action;
    if (!action) return;
    const working = active;
    const reduced = working && matchMedia('(prefers-reduced-motion: reduce)').matches;
    painting = true;
    let animate = false;
    try {
        if (working) {
            const image = await (icon ??= loadIcon());
            if (!active) return;
            const angle = reduced ? -Math.PI / 2 : (performance.now() % 1400) / 1400 * 2 * Math.PI;
            await action.setIcon({imageData:{16:frame(image,16,angle),32:frame(image,32,angle)}});
            animate = !reduced;
        } else {
            await action.setIcon({path:'icon.svg'});
        }
    } catch {
        // Toolbar rendering is optional. It must never interrupt a capture.
        icon = undefined;
    } finally {
        painting = false;
        if (active !== working) void paint();
        else if (animate) timer = setTimeout(() => { timer = undefined; void paint(); }, 175);
    }
}

export function setToolbarProgress(working: boolean) {
    if (active === working) return;
    active = working;
    clearTimeout(timer);
    timer = undefined;
    if (!painting) void paint();
}
