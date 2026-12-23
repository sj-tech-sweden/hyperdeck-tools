/*
 * The viewer's own choices for this browser. Loaded in <head> by the app and the login page, so that
 * the page is never drawn in the wrong theme first.
 */
function readPreference(name) {
    try { return localStorage.getItem(name); } catch (_) { return null; }
}

function savePreference(name, value) {
    try { localStorage.setItem(name, value); } catch (_) { /* The choice lasts until the page is closed. */ }
}

document.documentElement.dataset.theme = readPreference('theme') === 'light' ? 'light' : 'dark';

function toggleTheme() {
    const theme = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    document.documentElement.dataset.theme = theme;
    savePreference('theme', theme);
}
