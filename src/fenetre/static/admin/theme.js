// Day/night theme for the admin pages. Loaded right after <body> so the saved
// theme applies before the page paints. Shares the 'theme' key with the
// public pages when they're served from the same origin.
(function () {
    const body = document.body;
    let stored = null;
    try {
        stored = localStorage.getItem('theme');
    } catch (e) {
        stored = null;
    }
    const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    if (stored === 'dark' || (stored === null && prefersDark)) {
        body.classList.add('dark-mode');
    }

    const SUN = '<svg class="icon-sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M12 3v3M12 18v3M4.22 4.22l2.12 2.12M17.66 17.66l2.12 2.12M3 12h3M18 12h3M4.22 19.78l2.12-2.12M17.66 6.34l2.12-2.12" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>';
    const MOON = '<svg class="icon-moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M15.5 3.5A8.5 8.5 0 1 0 20.5 17a6.5 6.5 0 0 1-5-13.5z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>';

    function label() {
        return body.classList.contains('dark-mode') ? 'Switch to day mode' : 'Switch to night mode';
    }

    function addButton() {
        if (document.getElementById('admin-theme-toggle')) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.id = 'admin-theme-toggle';
        button.className = 'admin-theme-toggle';
        button.innerHTML = MOON + SUN;
        button.title = label();
        button.setAttribute('aria-label', label());
        button.addEventListener('click', () => {
            body.classList.toggle('dark-mode');
            try {
                localStorage.setItem('theme', body.classList.contains('dark-mode') ? 'dark' : 'light');
            } catch (e) {
                // Private mode: the choice just won't be remembered.
            }
            button.title = label();
            button.setAttribute('aria-label', label());
        });
        const controls = document.querySelector('.controls');
        if (controls) {
            controls.appendChild(button);
        } else {
            const heading = document.querySelector('h1');
            (heading ? heading.parentNode : body).insertBefore(button, heading ? heading.nextSibling : body.firstChild);
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', addButton);
    } else {
        addButton();
    }
})();
