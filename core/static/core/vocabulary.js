// Podpowiedzi tagów i gatunków ze słownika (core:vocabulary_suggestions):
// – pola z data-vocabulary podpowiadają ostatni element listy wpisywanej po przecinku,
// – wyszukiwarka [data-vocabulary-picker] przy „Informacjach do pracy” podpowiada istniejące hasła, a przycisk „+”
//   (albo Enter) dopisuje wybrane hasła do pola z data-vocabulary-target po przecinku i spacji (bez powtórzeń).
(() => {
    const endpoint = document.querySelector('[data-vocabulary-endpoint]')?.dataset.vocabularyEndpoint;
    if (!endpoint) return;

    // Lista przycisków pod polem; `query()` mówi, czego szukać, `choose(name)` – co zrobić z wybraną podpowiedzią.
    function suggestions(input, kind, query, choose) {
        const box = document.createElement('div');
        box.className = 'vocabulary-suggestions';
        box.setAttribute('aria-label', 'Podpowiedzi słownika');
        input.after(box);
        let timer, serial = 0;
        const clear = () => { ++serial; box.replaceChildren(); };
        input.addEventListener('input', () => {
            clearTimeout(timer);
            const version = ++serial;
            timer = setTimeout(async () => {
                const text = query();
                if (!text) { box.replaceChildren(); return; }
                const url = new URL(endpoint, window.location.origin);
                url.searchParams.set('kind', kind);
                url.searchParams.set('q', text);
                try {
                    const response = await fetch(url, {credentials: 'same-origin'});
                    // A failed or outdated lookup must not leave (or clear) suggestions for another query.
                    if (!response.ok) { if (version === serial) box.replaceChildren(); return; }
                    const data = await response.json();
                    if (version !== serial) return;
                    box.replaceChildren();
                    data.results.forEach(name => {
                        const button = document.createElement('button');
                        button.type = 'button'; button.className = 'secondary-button small-button'; button.textContent = name;
                        button.addEventListener('click', () => { clear(); choose(name); });
                        box.append(button);
                    });
                } catch (_) { if (version === serial) box.replaceChildren(); }
            }, 200);
        });
        return clear;
    }

    document.querySelectorAll('[data-vocabulary]').forEach(input => {
        suggestions(input, input.dataset.vocabulary, () => input.value.split(/[,\r\n]+/).at(-1).trim(), name => {
            const values = input.value.split(/[,\r\n]+/); values[values.length - 1] = name;
            input.value = values.map(value => value.trim()).filter(Boolean).join(', ');
            input.dispatchEvent(new Event('change', {bubbles: true})); input.focus();
        });
    });

    const names = value => value.split(/[,\r\n]+/).map(item => item.trim()).filter(Boolean);
    document.querySelectorAll('[data-vocabulary-picker]').forEach(picker => {
        const search = picker.querySelector('[data-vocabulary-search]');
        const add = picker.querySelector('[data-vocabulary-add]');
        const target = document.getElementById(picker.dataset.vocabularyTarget);
        if (!search || !add || !target) return;
        const clear = suggestions(search, picker.dataset.vocabularyPicker, () => search.value.trim(), name => {
            search.value = name; search.focus();
        });
        const append = () => {
            const current = names(target.value);
            const known = new Set(current.map(item => item.toLocaleLowerCase('pl')));
            const added = names(search.value).filter(item => {
                const key = item.toLocaleLowerCase('pl');
                if (known.has(key)) return false;
                known.add(key); return true;
            });
            clear(); search.value = '';
            if (!added.length) { search.focus(); return; }
            target.value = [...current, ...added].join(', ');
            target.dispatchEvent(new Event('input', {bubbles: true}));
            target.dispatchEvent(new Event('change', {bubbles: true}));
            search.focus();
        };
        add.addEventListener('click', append);
        // Enter w wyszukiwarce dodaje hasło zamiast wysyłać formularz tagów.
        search.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); append(); } });
    });
})();
