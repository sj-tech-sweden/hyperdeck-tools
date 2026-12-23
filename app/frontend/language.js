/*
 * Shows the page in Swedish when that is the chosen language. The page and app.js are written in
 * English. This script swaps each text for the one in swedish.js as it appears on the page, so new
 * texts only need a line there. Elements with translate="no" hold names that people have typed, such
 * as the names of decks and events, and are left alone.
 */
const TRANSLATED_ATTRIBUTES = ['title', 'placeholder', 'aria-label', 'label'];

const pageLanguage = readPreference('language') || (navigator.language.startsWith('sv') ? 'sv' : 'en');

const swedishPatterns = Object.entries(SWEDISH)
    .filter(([english]) => /\{\d\}/.test(english))
    .map(([english, swedish]) => {
        const source = english.replace(/[.*+?^$()|[\]\\]/g, '\\$&').replace(/\{\d\}/g, '([^]+?)');
        return [new RegExp(`^${source}$`), swedish];
    });

/** The text in the chosen language, or the same text if there is no translation. */
function translateText(text) {
    if (pageLanguage !== 'sv') return text;
    const key = text.replace(/\s+/g, ' ').trim();
    if (!key) return text;
    let translated = Object.hasOwn(SWEDISH, key) ? SWEDISH[key] : null;
    if (translated === null) {
        for (const [pattern, swedish] of swedishPatterns) {
            const parts = key.match(pattern);
            if (!parts) continue;
            translated = swedish.replace(/\{(t?)(\d)\}/g, (_, nested, index) => {
                const part = parts[Number(index) + 1];
                return nested ? translateText(part) : part;
            });
            break;
        }
    }
    if (translated === null) return text;
    return text.match(/^\s*/)[0] + translated + text.match(/\s*$/)[0];
}

function translateNode(node) {
    if (node.nodeType === Node.TEXT_NODE) {
        const parent = node.parentElement;
        if (!parent || !parent.translate || parent.closest('script, style')) return;
        const translated = translateText(node.data);
        if (translated !== node.data) node.data = translated;
        return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE || !node.translate) return;
    for (const name of TRANSLATED_ATTRIBUTES) {
        const value = node.getAttribute(name);
        if (value === null) continue;
        const translated = translateText(value);
        if (translated !== value) node.setAttribute(name, translated);
    }
    node.childNodes.forEach(translateNode);
}

function switchLanguage() {
    savePreference('language', pageLanguage === 'sv' ? 'en' : 'sv');
    window.location.reload();
}

if (pageLanguage === 'sv') {
    document.documentElement.lang = 'sv';
    translateNode(document.documentElement);
    new MutationObserver((changes) => {
        for (const change of changes) {
            if (change.type === 'childList') change.addedNodes.forEach(translateNode);
            else if (change.type === 'characterData') translateNode(change.target);
            else if (change.target.translate) {
                const value = change.target.getAttribute(change.attributeName);
                const translated = value === null ? null : translateText(value);
                if (translated !== value) change.target.setAttribute(change.attributeName, translated);
            }
        }
    }).observe(document.documentElement, {
        childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: TRANSLATED_ATTRIBUTES,
    });
}

document.addEventListener('DOMContentLoaded', () => {
    const button = document.getElementById('btn-language');
    button.textContent = pageLanguage === 'sv' ? 'English' : 'Svenska';
    button.lang = pageLanguage === 'sv' ? 'en' : 'sv';
    button.addEventListener('click', switchLanguage);
});
