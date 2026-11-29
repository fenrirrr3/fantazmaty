// Motyw strony: odczyt zapisanego wyboru przed renderowaniem i przyciski w stopce.
// Motywy sezonowe z widocznym przyciskiem podaje <meta name="fantazmaty-themes"> (core/themes.py) – musi stać
// przed tym skryptem. Zapisany motyw, którego przycisk wyłączono, daje motyw jasny; zapis zostaje, więc wybór
// wraca po ponownym włączeniu motywu. Kolory odznak ról i etapów ustala serwer (core/palettes.py).
(() => {
    const key = "fantazmaty-theme";
    const list = document.querySelector('meta[name="fantazmaty-themes"]');
    const allowed = ["dark", ...(list ? list.content.split(" ").filter(Boolean) : [])];
    try {
        const saved = localStorage.getItem(key) || localStorage.getItem("theme");
        document.documentElement.dataset.theme = allowed.includes(saved) ? saved : "light";
    }
    catch (_) { document.documentElement.dataset.theme = "light"; }
    document.addEventListener("DOMContentLoaded", () => {
        const button = document.querySelector("[data-theme-toggle]");
        const options = [...document.querySelectorAll("[data-theme-option]")];
        const update = () => {
            const current = document.documentElement.dataset.theme;
            // Napis mówi, na jaki motyw przełącza przycisk (bez aria-pressed – zmienia się sam napis).
            if (button) button.textContent = current === "dark" ? "Jasny motyw" : "Ciemny motyw";
            let color = "#172434";
            for (const option of options) {
                const pressed = option.dataset.themeOption === current;
                option.setAttribute("aria-pressed", String(pressed));
                if (pressed && option.dataset.themeColor) color = option.dataset.themeColor;
            }
            const meta = document.querySelector('meta[name="theme-color"]');
            if (meta) meta.content = color;
        };
        const setTheme = theme => {
            document.documentElement.dataset.theme = theme;
            try { localStorage.setItem(key, theme); } catch (_) {}
            update();
        };
        button?.addEventListener("click", () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"));
        // Ponowne kliknięcie wybranego motywu sezonowego wraca do jasnego.
        for (const option of options) {
            option.addEventListener("click", () => {
                const theme = option.dataset.themeOption;
                setTheme(document.documentElement.dataset.theme === theme ? "light" : theme);
            });
        }
        update();
    });
})();
