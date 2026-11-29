// Formularz filtrów bez przycisku wysyłania dostaje „Filtruj”; przycisk bez atrybutu type (domyślnie submit)
// też się liczy – wcześniej Audiodeskrypcje i Rekrutacja miały dwa przyciski „Filtruj”.
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const script = fs.readFileSync(path.join(__dirname, '../static/core/ui.js'), 'utf8');

function control(tag, type) {
    return {tagName: tag, getAttribute: name => (name === 'type' ? type : null)};
}
function run(controls) {
    const appended = [], callbacks = [];
    const form = {
        elements: {namedItem: () => null}, append: node => appended.push(node), addEventListener() {},
        querySelectorAll: selector => (selector === 'button, input[type="submit"]' ? controls : []),
        querySelector: () => null,
    };
    const document = {
        readyState: 'loading', addEventListener: (event, fn) => callbacks.push(fn), querySelector: () => null,
        querySelectorAll: selector => (selector.includes('.filters-form') ? [form] : []),
        createElement: tag => ({tagName: tag.toUpperCase()}),
    };
    vm.runInNewContext(script, {document, window: {__fantazmatyUIInitialized: true}, location: {href: 'https://cms.test/x'},
        URL, URLSearchParams, setTimeout, clearTimeout});
    callbacks[1]();
    return appended.filter(node => node.textContent === 'Filtruj').length;
}
const cases = {
    'no buttons': [[], 1],
    'button without type attribute': [[control('BUTTON', null)], 0],
    'explicit submit button': [[control('BUTTON', 'submit')], 0],
    'submit input': [[control('INPUT', 'submit')], 0],
    'only a type="button" helper': [[control('BUTTON', 'button')], 1],
};
for (const [name, [controls, expected]] of Object.entries(cases)) assert.equal(run(controls), expected, name);

// Automatyczna wysyłka 1,2 s po wpisaniu w pole tekstowe: opuszczenie pola (zdarzenie change na polu tekstowym, np. Tab)
// jej nie odwołuje; zmiana listy albo pola wyboru – tak.
function autoSubmit(changeTarget) {
    const listeners = {}, timers = [], callbacks = [];
    let submitted = 0;
    const text = {matches: selector => selector.includes('input[type="search"]')};
    const form = {
        elements: {namedItem: () => null}, append() {}, addEventListener: (event, fn) => { listeners[event] = fn; },
        querySelectorAll: () => [], querySelector: () => null, checkValidity: () => true, requestSubmit: () => { submitted++; },
    };
    const document = {
        readyState: 'loading', addEventListener: (event, fn) => callbacks.push(fn), querySelector: () => null,
        querySelectorAll: selector => (selector.includes('.filters-form') ? [form] : []),
        createElement: tag => ({tagName: tag.toUpperCase()}),
    };
    vm.runInNewContext(script, {document, window: {__fantazmatyUIInitialized: true}, location: {href: 'https://cms.test/x'},
        URL, URLSearchParams, setTimeout: (fn, delay) => { timers.push({fn, delay}); return timers.length; },
        clearTimeout: id => { if (id) timers[id - 1] = null; }});
    callbacks[1]();
    listeners.input({target: text, isComposing: false});
    assert.equal(timers.filter(Boolean).length, 1); assert.equal(timers[0].delay, 1200);
    listeners.change({target: changeTarget === 'text' ? text : {matches: () => false}});
    timers.filter(Boolean).forEach(timer => timer.fn());
    return submitted;
}
assert.equal(autoSubmit('text'), 1, 'opuszczenie pola tekstowego nie odwołuje wysyłki');
assert.equal(autoSubmit('select'), 0, 'zmiana listy odwołuje wysyłkę');
console.log('OK: filter forms get exactly one submit button; auto-submit survives leaving the text field.');
