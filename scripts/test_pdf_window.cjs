// Exercise the actual student template handlers with synthetic WebView events.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const source = readFileSync(join(__dirname, '../templates/activities/take_test.html'), 'utf8');
const section = (start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
const init = new Function('window', 'document', 'filePreviewDialog', 'filePreviewModal',
    'filePreviewDragHandle', 'filePreviewResizeHandle', 'previewResetButton',
    'previewMinimizeButton', 'previewMinimizeIcon', `
    let modalInteractionGraceUntil = 0, previewPointerAction = null, youtubePreviewUrl = '', previewRestoreHeight = null;
    ${section('function getPreviewViewport()', 'function previewFile(')}
    ${section('function bringToFront()', 'function positionBesideOtherPreview')}
    resetPreviewDialog();
`);

function element() {
    const classes = new Set();
    return {
        style: {}, listeners: {},
        classList: {
            add: name => classes.add(name), remove: name => classes.delete(name),
            contains: name => classes.has(name), toggle: (name, on) => on ? classes.add(name) : classes.delete(name)
        },
        addEventListener(name, listener) { this.listeners[name] = listener; },
        setAttribute() {},
        setPointerCapture() { throw new Error('capture unavailable'); },
        getBoundingClientRect() {
            return Object.fromEntries(['left','top','width','height'].map(k => [k, parseFloat(this.style[k])]));
        }
    };
}

for (const [width, height] of [[320,640],[360,800],[390,844],[800,1280],[1280,800],[1024,600]]) {
    for (const pointer of [true, false]) {
        const viewport = Object.assign(element(), {width,height});
        const win = Object.assign(element(), {PointerEvent:pointer, visualViewport:viewport});
        const doc = {querySelector:()=>null, querySelectorAll:()=>[]};
        const dialog = element(), modal = element(), header = element(), grip = element();
        init(win, doc, dialog, modal, header, grip, element(), element(), element());
        const rect = () => dialog.getBoundingClientRect();
        const initial = rect();
        function gesture(handle, x, y, cancel=false) {
            const event = (clientX, clientY) => ({
                target:{closest:()=>null}, currentTarget:handle, button:0, pointerId:1,
                clientX, clientY, changedTouches:[{clientX, clientY}],
                preventDefault(){}, stopPropagation(){}
            });
            if (pointer) {
                handle.listeners.pointerdown(event(0,0));
                win.listeners.pointermove(event(x,y));
                if (cancel) handle.listeners.lostpointercapture({...event(x,y),target:handle});
                else win.listeners.pointerup(event(x,y));
            } else {
                handle.listeners.touchstart(event(0,0));
                handle.listeners.touchmove(event(x,y));
                handle.listeners[cancel?'touchcancel':'touchend'](event(x,y));
            }
            assert(!modal.classList.contains('is-adjusting'));
        }
        gesture(header, 100, 100, true);
        assert.equal(rect().left, initial.left+100);
        assert.equal(rect().top, initial.top+100);
        gesture(header, -100, -100);
        assert.deepEqual(rect(),initial);
        gesture(grip, -1000, -1000);
        assert.equal(rect().width,240);
        assert.equal(rect().height,200);
        gesture(grip, 40, 40);
        assert.equal(rect().width,280);
        assert.equal(rect().height,240);
        gesture(header, width, height);
        assert(rect().left <= width-170 && rect().top <= height-90);
        Object.assign(viewport, {height:180,offsetTop:30});
        viewport.listeners.resize();
        assert(rect().top >= 30 && rect().top+rect().height <= 210);
        assert(rect().left >= 0 && rect().left + rect().width <= width);
        console.log(width,height,pointer?'pointer':'touch','OK');
    }
}
