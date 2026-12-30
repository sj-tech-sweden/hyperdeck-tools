let localConfigCache = {};
let activeDestinationInput = null; // References the active row input element being modified
let globallyActiveEventId = 'default';
let availablePlugins = [];
let discoveredStages = [];
let scheduleFilterMode = 'all';
let scheduleDataCache = [];
let currentPluginSelection = '';
const PLUGIN_SELECTION_STORAGE_KEY = 'hyperdeck.schedulePluginSelection';
let scheduleSaveDebounceTimer = null;
let scheduleSaveQueue = Promise.resolve();
let scheduleDataLoaded = false;
let scheduleHasUnsavedChanges = false;
// The schedule as the server last gave it. Sent along when saving, so that changes by others are kept.
let scheduleOnServer = [];

// --- Service Detection & API Bases ---
// /service.js tells which service sent this page, and on which ports both listen.
const SERVICE_INFO = window.HYPERDECK_TOOLS || {
    service: window.location.port === '8009' ? 'webpresenter' : 'hyperdeck',
    hyperdeckPort: '8008',
    webPresenterPort: '8009',
};
const IS_WP = SERVICE_INFO.service === 'webpresenter';
const IS_HD = !IS_WP;

if (SERVICE_INFO.version) document.getElementById('app-version').textContent = `Version ${SERVICE_INFO.version}`;

/** Tell which data files are damaged, because what they held is missing on this page. */
function warnAboutDamagedFiles() {
    const files = SERVICE_INFO.damagedFiles || [];
    if (files.length === 0) return;
    showToast(`Damaged files cannot be read, so what they hold is missing here: ${files.join(', ')}. When you save something new, the damaged file is kept with "unreadable" in its name.`, 'error', 0);
}

let HD_API_BASE = '';
let WP_API_BASE = '';

/** Find the address of the other service. Nothing may call it before this has finished. */
async function locateOtherService() {
    const ownPort = IS_WP ? SERVICE_INFO.webPresenterPort : SERVICE_INFO.hyperdeckPort;
    const otherPort = IS_WP ? SERVICE_INFO.hyperdeckPort : SERVICE_INFO.webPresenterPort;
    let base = `${window.location.protocol}//${window.location.hostname}:${otherPort}`;

    if (window.location.port !== ownPort) {
        // Opened through a proxy or a mapped port. The proxy may serve both services on this address.
        try {
            const res = await fetch(IS_WP ? '/api/state' : '/api/wp/state', { signal: AbortSignal.timeout(3000) });
            if (res.ok && (res.headers.get('content-type') || '').includes('json')) base = '';
        } catch (_) {}
    }

    if (IS_WP) HD_API_BASE = base;
    else WP_API_BASE = base;
}

function hdApiUrl(path) { return HD_API_BASE + path; }
function wpApiUrl(path) { return WP_API_BASE + path; }
function hdFetch(path, opts) { return fetch(hdApiUrl(path), opts); }
function wpFetch(path, opts) { return fetch(wpApiUrl(path), opts); }

// Send the login cookie to both services, and show the login page once it is no longer valid.
const nativeFetch = window.fetch.bind(window);
window.fetch = async (url, opts = {}) => {
    const res = await nativeFetch(url, { credentials: 'include', ...opts });
    if (res.status === 401) handleLoggedOut();
    return res;
};

let loggedOutCheck = null;
function handleLoggedOut() {
    if (loggedOutCheck) return;
    loggedOutCheck = (async () => {
        const res = await nativeFetch('/api/auth/status');
        const status = await res.json();
        if (!status.authenticated) {
            window.location.replace('/');
            return;
        }
        // Reloading would not help: this service accepts the login, but the other one does not.
        showToast('The other service did not accept your login. Both services must use the same data folder and password.', 'error', 0);
    })().catch(() => { loggedOutCheck = null; });
}

let servicesAvailable = { hyperdeck: IS_HD, webpresenter: IS_WP };
let activeTab = localStorage.getItem('activeTab') || (IS_WP ? 'webpresenter' : 'hyperdeck');

// --- Web Presenter State ---
let wpStateCache = {};
let wpSseSource = null;
let wpPresentersConfig = {};
let wpKeyPlugins = [];
let wpPollInterval = null;

function showToast(message, type = 'info', durationMs = 4000) {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = `ec-toast ec-toast--${type === 'error' ? 'danger' : type}`;
    toast.innerHTML = `<span class="flex-1">${escHtml(message)}</span><button onclick="this.parentElement.remove()" aria-label="Close" class="text-current opacity-50 hover:opacity-100 cursor-pointer">&times;</button>`;
    container.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add('ec-toast--shown'));
    if (durationMs > 0) setTimeout(() => { toast.classList.remove('ec-toast--shown'); setTimeout(() => toast.remove(), 300); }, durationMs);
}

/**
 * Ask a question in the app's own dialog. Returns true or false, or the text when `input` is given
 * (empty when cancelled).
 */
function askUser(message, { confirmLabel = 'Continue', danger = false, input = null } = {}) {
    const dialog = document.getElementById('ask-dialog');
    const inputEl = document.getElementById('ask-input');
    const confirmEl = document.getElementById('ask-confirm');
    const asksForText = input !== null;
    document.getElementById('ask-message').textContent = message;
    confirmEl.textContent = confirmLabel;
    confirmEl.className = `ec-btn ec-btn--${danger ? 'danger' : 'primary'}`;
    inputEl.classList.toggle('hidden', !asksForText);
    inputEl.value = input || '';
    document.getElementById('ask-cancel').onclick = () => dialog.close('');
    dialog.onclick = event => { if (event.target === dialog) dialog.close(''); };

    return new Promise(resolve => {
        dialog.onclose = () => {
            const confirmed = dialog.returnValue === 'yes';
            resolve(asksForText ? (confirmed ? inputEl.value.trim() : '') : confirmed);
        };
        dialog.returnValue = '';
        dialog.showModal();
        if (asksForText) inputEl.focus();
        else if (danger) document.getElementById('ask-cancel').focus();
        else confirmEl.focus();
    });
}

let scheduleTempRowCounter = 0;
let deckSettingsLastFocusedElement = null;
let settingsGroupsOptionSuggestionsCache = {};

const SLATE_FIELD_CONFIG = [
    { key: 'reel', label: 'Reel', type: 'number', min: '1', max: '999', placeholder: '1-999' },
    { key: 'scene id', label: 'Scene ID', type: 'text', placeholder: 'e.g. 12A' },
    { key: 'shot type', label: 'Shot type', type: 'select', options: ['', 'WS', 'MS', 'CU', 'BCU', 'MCU', 'ECU', 'none'] },
    { key: 'take', label: 'Take', type: 'number', min: '1', max: '99', placeholder: '1-99' },
    { key: 'take scenario', label: 'Take scenario', type: 'select', options: ['', 'PU', 'VFX', 'SER', 'none'] },
    { key: 'take auto inc', label: 'Take auto increment', type: 'select', options: ['', 'true', 'false'] },
    { key: 'good take', label: 'Good take', type: 'select', options: ['', 'true', 'false'] },
    { key: 'environment', label: 'Environment', type: 'select', options: ['', 'interior', 'exterior'] },
    { key: 'day night', label: 'Day/Night', type: 'select', options: ['', 'day', 'night'] },
    { key: 'project name', label: 'Project name', type: 'text', placeholder: 'Project name' },
    { key: 'camera', label: 'Camera', type: 'text', placeholder: 'A' },
    { key: 'director', label: 'Director', type: 'text', placeholder: 'Director name' },
    { key: 'camera operator', label: 'Camera operator', type: 'text', placeholder: 'Operator name' },
];

function slateFieldClassName(prefix, key) {
    return `${prefix}-slate-${String(key || '').trim().toLowerCase().replace(/[^a-z0-9]+/g, '-')}`;
}

function buildSlateMetadataFromContainer(root, prefix) {
    const metadata = {};
    if (!root) return metadata;

    SLATE_FIELD_CONFIG.forEach((field) => {
        const el = root.querySelector(`.${slateFieldClassName(prefix, field.key)}`);
        if (!el) return;
        const value = String(el.value || '').trim();
        if (value) metadata[field.key] = value;
    });

    return metadata;
}

function setSlateMetadataInContainer(root, prefix, metadata = {}) {
    if (!root) return;
    SLATE_FIELD_CONFIG.forEach((field) => {
        const el = root.querySelector(`.${slateFieldClassName(prefix, field.key)}`);
        if (!el) return;
        el.value = String((metadata && metadata[field.key]) || '');
    });
}

function renderSlateFieldInputs(containerId, prefix, metadata = {}, compact = false) {
    const container = document.getElementById(containerId);
    if (!container) return;

    const colClass = compact ? 'col-span-2' : 'col-span-1';
    const html = SLATE_FIELD_CONFIG.map((field, idx) => {
        const klass = slateFieldClassName(prefix, field.key);
        const current = escHtml(String((metadata && metadata[field.key]) || ''));
        const hiddenClass = idx >= 4 ? 'slate-extra hidden' : '';

        if (field.type === 'select') {
            const options = (field.options || []).map((option) => {
                const selected = String(option) === String((metadata && metadata[field.key]) || '') ? 'selected' : '';
                const label = option || '— unchanged —';
                return `<option value="${escHtml(option)}" ${selected}>${escHtml(label)}</option>`;
            }).join('');

            return `
                <label class="${colClass} ${hiddenClass} text-xs text-slate-400 space-y-1">
                    <span class="block">${escHtml(field.label)}</span>
                    <select class="ec-input ${klass}">
                        ${options}
                    </select>
                </label>
            `;
        }

        const attrs = [
            field.min ? `min="${field.min}"` : '',
            field.max ? `max="${field.max}"` : '',
            field.placeholder ? `placeholder="${escHtml(field.placeholder)}"` : '',
        ].filter(Boolean).join(' ');

        return `
            <label class="${colClass} ${hiddenClass} text-xs text-slate-400 space-y-1">
                <span class="block">${escHtml(field.label)}</span>
                <input type="${field.type}" value="${current}" ${attrs} class="ec-input ${klass}">
            </label>
        `;
    }).join('');

    container.innerHTML = `
        <div class="grid grid-cols-2 gap-3">${html}</div>
        <div class="mt-1 flex justify-end">
            <button type="button" onclick="toggleSlateFields(this)" class="text-xs text-brand-400 hover:text-brand-300 font-medium cursor-pointer">Show all fields</button>
        </div>
    `;
}

function toggleSlateFields(buttonEl) {
    const root = buttonEl.closest('div');
    if (!root) return;
    const extras = root.querySelectorAll('.slate-extra');
    if (!extras.length) return;
    const shouldShow = Array.from(extras).some((el) => el.classList.contains('hidden'));
    extras.forEach((el) => el.classList.toggle('hidden', !shouldShow));
    buttonEl.innerText = shouldShow ? 'Show fewer fields' : 'Show all fields';
}

const expandedSlateRows = new Set();

function toggleEventSlateFields(buttonEl) {
    const row = buttonEl.closest('.schedule-row-item');
    const key = row.dataset.rowKey;
    if (!expandedSlateRows.delete(key)) expandedSlateRows.add(key);
    showEventSlateFields(row);
}

function showEventSlateFields(row) {
    const expanded = expandedSlateRows.has(row.dataset.rowKey);
    row.querySelector('.sch-slate-fields').classList.toggle('hidden', !expanded);
    row.querySelector('.sch-slate-button').setAttribute('aria-expanded', String(expanded));
}

let expandedStreamRows = new Set();

function toggleEventStreamFields(buttonEl) {
    const row = buttonEl.closest('.schedule-row-item');
    if (!row) return;
    const fields = row.querySelector('.sch-stream-fields');
    if (!fields) return;
    const key = row.dataset.rowKey;
    const shouldShow = fields.style.display === 'none' || fields.classList.contains('hidden');
    fields.style.display = shouldShow ? '' : 'none';
    fields.classList.remove('hidden');
    buttonEl.setAttribute('aria-expanded', String(shouldShow));
    if (shouldShow) {
        expandedStreamRows.add(key);
        const select = fields.querySelector('.sch-stream-profile');
        if (select) {
            const current = select.value || '';
            loadWpProfilesIntoSelect(select, current);
            if (current) {
                fields.querySelectorAll('input, select').forEach(f => {
                    if (f.classList.contains('sch-stream-profile')) return;
                    f.disabled = true;
                    f.classList.add('opacity-60');
                });
            }
        }
    } else {
        expandedStreamRows.delete(key);
    }
}

function loadWpProfilesIntoSelect(select, currentValue) {
    const url = wpApiUrl(`/api/wp/profiles`);
    fetch(url).then(r => r.json()).then(profiles => {
        select.innerHTML = `<option value="">${escHtml(select.dataset.emptyLabel || 'None')}</option>`;
        (Array.isArray(profiles) ? profiles : []).forEach(p => {
            const opt = document.createElement('option');
            opt.value = p.name;
            opt.textContent = p.name;
            opt.translate = false;
            if (p.name === currentValue) opt.selected = true;
            select.appendChild(opt);
        });
    }).catch(() => {});
}

function wpRefreshAllProfileSelects() {
    wpLoadApplyProfileSelect();
}

function toggleDeckSlateSection(section) {
    const className = section === 'project' ? '.ds-slate-project-extra' : '.ds-slate-clip-extra';
    const buttonId = section === 'project' ? 'btn-ds-toggle-project-slate' : 'btn-ds-toggle-clip-slate';
    const button = document.getElementById(buttonId);
    const extras = document.querySelectorAll(className);
    if (!button || !extras.length) return;
    const shouldShow = Array.from(extras).some((el) => el.classList.contains('hidden'));
    extras.forEach((el) => el.classList.toggle('hidden', !shouldShow));
    button.innerText = shouldShow ? 'Show fewer fields' : 'Show all fields';
}

function applySettingsGroupsScopePreset(preset) {
    const presets = {
        timecode: ['timecode input', 'timecode output', 'timecode preset'],
        audio: ['audio input', 'audio codec', 'audio input channels', 'audio meters'],
        slate: ['reel', 'scene id', 'shot type', 'take', 'take scenario', 'take auto inc', 'good take', 'environment', 'day night', 'project name', 'camera', 'director', 'camera operator'],
        video: ['file format', 'video input', 'default standard'],
    };

    const selected = new Set((presets[preset] || []).map((k) => String(k).toLowerCase()));
    document.querySelectorAll('.sg-scope-field-checkbox').forEach((el) => {
        const key = String(el.value || '').trim().toLowerCase();
        el.checked = selected.has(key);
    });
}
let settingsGroupsLastFocusedElement = null;

/** Name and address of every saved deck. A deck with its own port is saved as { ip, port }. */
function configuredDecks() {
    return Object.entries(localConfigCache.hyperdecks || {})
        .map(([name, value]) => [name, String(value?.ip ?? value ?? '').trim()])
        .filter(([, host]) => host);
}

function currentSettingsGroupsFieldValues() {
    return document.getElementById('sg-settings-fields') ? collectSettingsGroupsFieldSettings() : {};
}

function getSettingsGroupsSuggestionHost() {
    const selectedTargets = selectedSettingsGroupsTargets();
    if (selectedTargets.length > 0) return selectedTargets[0];

    return configuredDecks()[0]?.[1] || '';
}

function settingsGroupsSuggestionSourceLabel(host) {
    if (!host) return '';
    const match = configuredDecks().find(([, address]) => address === String(host));
    return match ? `${match[0]} (${host})` : host;
}

async function loadSettingsGroupsOptionSuggestions(host) {
    const normalizedHost = String(host || '').trim();
    if (!normalizedHost) return { host: '', options: {}, sourceLabel: '' };
    if (settingsGroupsOptionSuggestionsCache[normalizedHost]) return settingsGroupsOptionSuggestionsCache[normalizedHost];

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(normalizedHost)}/configuration`);
        if (!res.ok) throw new Error('fetch failed');
        const data = await res.json();
        const payload = {
            host: normalizedHost,
            options: (data && typeof data.options === 'object' && data.options) ? data.options : {},
            sourceLabel: settingsGroupsSuggestionSourceLabel(normalizedHost, String(data?.options_source || '')),
        };
        // A deck that records is not asked for its choices, so ask again next time.
        if (data.options_source !== 'recording') settingsGroupsOptionSuggestionsCache[normalizedHost] = payload;
        return payload;
    } catch (_) {
        return { host: normalizedHost, options: {}, sourceLabel: '' };
    }
}

async function refreshSettingsGroupsOptionSuggestions(settingsOverride = null) {
    const host = getSettingsGroupsSuggestionHost();
    const currentSettings = settingsOverride || currentSettingsGroupsFieldValues();
    if (!host) {
        renderSettingsGroupsFieldEditor(currentSettings, {}, '');
        return;
    }

    const { options, sourceLabel } = await loadSettingsGroupsOptionSuggestions(host);
    renderSettingsGroupsFieldEditor(currentSettings, options, sourceLabel);
}

function onSettingsGroupsTargetSelectionChanged() {
    void refreshSettingsGroupsOptionSuggestions();
}

const DECK_SETTINGS_SCOPE_OPTIONS = [
    { key: 'file format', label: 'File format' },
    { key: 'video input', label: 'Video input' },
    { key: 'audio input', label: 'Audio input' },
    { key: 'audio codec', label: 'Audio codec' },
    { key: 'default standard', label: 'Default standard' },
    { key: 'audio input channels', label: 'Audio channels' },
    { key: 'timecode input', label: 'Timecode input' },
    { key: 'timecode output', label: 'Timecode output' },
    { key: 'timecode preset', label: 'Timecode preset' },
    { key: 'audio meters', label: 'Audio meters' },
    { key: 'reel', label: 'Reel' },
    { key: 'scene id', label: 'Scene ID' },
    { key: 'shot type', label: 'Shot type' },
    { key: 'take', label: 'Take' },
    { key: 'take scenario', label: 'Take scenario' },
    { key: 'take auto inc', label: 'Take auto inc' },
    { key: 'good take', label: 'Good take' },
    { key: 'environment', label: 'Environment' },
    { key: 'day night', label: 'Day/Night' },
    { key: 'project name', label: 'Project name' },
    { key: 'camera', label: 'Camera' },
    { key: 'director', label: 'Director' },
    { key: 'camera operator', label: 'Camera operator' },
];

function createTempRowKey() {
    scheduleTempRowCounter += 1;
    return `tmp:${Date.now()}:${scheduleTempRowCounter}`;
}

function splitStartTimeParts(startTime) {
    const raw = (startTime || '').trim();
    if (!raw) return { datePart: '', timePart: '' };

    const normalized = raw.includes('T') ? raw.replace('T', ' ') : raw;
    if (normalized.includes(' ')) {
        const [firstPart = '', rawTime = ''] = normalized.split(' ', 2);
        const datePart = normalizeTypedDate(firstPart) || '';
        const timePart = normalizeTypedTime(rawTime) || '';
        return { datePart, timePart };
    }

    const dateOnly = normalizeTypedDate(normalized);
    if (dateOnly) return { datePart: dateOnly, timePart: '' };

    const timeOnly = normalizeTypedTime(normalized);
    if (timeOnly) return { datePart: '', timePart: timeOnly };

    return { datePart: '', timePart: '' };
}

function normalizeTypedDate(value) {
    const raw = (value || '').trim();
    if (!raw) return '';

    let match = raw.match(/^(\d{4})[-\/.](\d{1,2})[-\/.](\d{1,2})$/);
    if (match) {
        const y = match[1];
        const m = match[2].padStart(2, '0');
        const d = match[3].padStart(2, '0');
        return `${y}-${m}-${d}`;
    }

    match = raw.match(/^(\d{1,2})[-\/.](\d{1,2})[-\/.](\d{4})$/);
    if (match) {
        const d = match[1].padStart(2, '0');
        const m = match[2].padStart(2, '0');
        const y = match[3];
        return `${y}-${m}-${d}`;
    }

    return '';
}

function normalizeTypedTime(value) {
    const raw = (value || '').trim();
    if (!raw) return '';

    const match = raw.match(/^(\d{1,2})[:.](\d{1,2})(?::\d{1,2})?$/);
    if (!match) return '';

    const hour = Number.parseInt(match[1], 10);
    const minute = Number.parseInt(match[2], 10);
    if (!Number.isFinite(hour) || !Number.isFinite(minute)) return '';
    if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return '';
    return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
}

function formatBitrate(bitsPerSecond) {
    const value = Number(bitsPerSecond) || 0;
    if (value >= 1e6) return `${(value / 1e6).toFixed(1)} Mbit/s`;
    return `${Math.round(value / 1000)} kbit/s`;
}

function hintBadge(message) {
    return `<span class="ml-1 inline-flex flex-col align-top group cursor-help" tabindex="0" aria-label="Hint"><span class="inline-flex h-3.5 w-3.5 items-center justify-center rounded-full border border-slate-700 text-xs text-slate-500">?</span><span class="hidden group-hover:block group-focus:block mt-1 rounded border border-slate-700 bg-slate-950 px-1.5 py-0.5 text-xs normal-case leading-snug text-slate-300 break-words max-w-44">${message}</span></span>`;
}

/** Escape a string for safe insertion into HTML to prevent XSS. */
function escHtml(str) {
    return String(str ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

/** Escape a string for safe use in HTML attribute values. */
function escAttr(str) {
    return String(str ?? '')
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

/** Quote a value for use as a JavaScript argument in an inline event handler. */
function jsArg(value) {
    return escHtml(JSON.stringify(String(value ?? '')));
}

function insertEventSlateTemplate(buttonEl) {
    const row = buttonEl.closest('.schedule-row-item');
    if (!row) return;

    const existing = buildSlateMetadataFromContainer(row, 'sch');

    // Fill only missing keys so user-entered values are preserved.
    const template = {
        'scene id': '',
        'shot type': 'none',
        'take': '1',
        'take scenario': 'none',
        'take auto inc': 'false',
        'good take': 'false',
        'environment': 'interior',
        'day night': 'day',
    };

    const merged = { ...template, ...existing };
    setSlateMetadataInContainer(row, 'sch', merged);
    mergeVisibleRowsIntoCache();
    requestScheduleSaveDebounced();
}

function updateAutoModeBadge() {
    const isAuto = document.getElementById('cfg-auto-mode').value === 'true';
    ['hud-mode-badge', 'wp-hud-mode-badge'].forEach(id => {
        const badge = document.getElementById(id);
        badge.innerText = isAuto ? 'Automatic' : 'Manual';
        badge.title = isAuto ? 'Events become active by their start time.' : 'You choose the active event.';
        badge.className = `text-xs font-semibold px-1.5 py-0.5 rounded border ${isAuto
            ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30'
            : 'bg-amber-500/20 text-amber-300 border-amber-500/30'}`;
    });
}

function normalizeStageName(stage) {
    return (stage || '').toString().trim();
}

function scheduleItemKey(item) {
    const id = (item.id || '').toString().trim().toLowerCase();
    if (id) return `id:${id}`;

    const startTime = (item.start_time || '').toString().trim().toLowerCase();
    const title = (item.planned_title || '').toString().trim().toLowerCase();
    const stage = normalizeStageName(item.stage).toLowerCase();
    if (!startTime && !title && !stage) return '';
    return `ts:${startTime}|${title}|${stage}`;
}

function scheduleApiRequests(tab = activeTab) {
    const hyperdeck = options => hdFetch('/api/schedule', options);
    const webPresenter = options => wpFetch('/api/wp/schedule', options);
    return tab === 'webpresenter' ? [webPresenter, hyperdeck] : [hyperdeck, webPresenter];
}

async function requestScheduleApi(options = {}) {
    let lastError = new Error('No schedule service is available.');
    for (const request of scheduleApiRequests()) {
        try {
            const response = await request(options);
            if (!response.ok) throw new Error(`Schedule API returned ${response.status}.`);
            return response;
        } catch (error) {
            lastError = error;
        }
    }
    throw lastError;
}

async function loadScheduleFromApi() {
    const response = await requestScheduleApi();
    const schedule = await response.json();
    if (!Array.isArray(schedule)) throw new Error('Schedule API returned an invalid response.');
    scheduleOnServer = schedule;
    return schedule;
}

function isScheduleItemInScope(item) {
    const stage = normalizeStageName(item.stage).toLowerCase();
    const stageSet = configuredStageSet();
    if (stageSet.size === 0) return true;
    return !!stage && stageSet.has(stage);
}

function scheduleRowKey(item) {
    return item._row_key || scheduleItemKey(item);
}

/** Give every schedule item its own key, also when two items share an ID. */
function ensureScheduleRowKeys(schedule) {
    const used = new Set(schedule.map(item => item._row_key).filter(Boolean));
    return schedule.map(item => {
        if (item._row_key) return item;
        const base = scheduleItemKey(item) || createTempRowKey();
        let key = base;
        for (let n = 2; used.has(key); n++) key = `${base}#${n}`;
        used.add(key);
        return { ...item, _row_key: key };
    });
}

/** The options of a select in the stream settings form, for the same setting of an event. */
function streamFormOptions(formSelectId, current, fallback) {
    const options = Array.from(document.getElementById(formSelectId).options).map(option => [option.value, option.value]);
    return selectOptions(options, current || fallback);
}

/** The option elements for [value, text] pairs. A value that is not among them is added, so that it is not lost. */
function selectOptions(options, current) {
    const all = options.some(([value]) => value === current) ? options : [...options, [current, current]];
    return all.map(([value, text]) =>
        `<option value="${escAttr(value)}" ${value === current ? 'selected' : ''}>${escHtml(text)}</option>`).join('');
}

const SCHEDULE_ROW_ACTIVE_CLASSES = ['border-brand-500/60', 'bg-brand-500/10'];
const SCHEDULE_ROW_IDLE_CLASSES = ['border-slate-800', 'bg-slate-900'];
const SCHEDULE_ROW_FIELDS = {
    '.sch-id': 'id',
    '.sch-title': 'planned_title',
    '.sch-stage': 'stage',
    '.sch-protocol': 'protocol',
    '.sch-platform': 'platform',
    '.sch-quality': 'quality',
    '.sch-video-mode': 'video_mode',
    '.sch-primary-url': 'primary_url',
    '.sch-primary-key': 'primary_key',
    '.sch-backup-url': 'backup_url',
    '.sch-backup-key': 'backup_key',
    // SRT addresses and passphrases share the RTMP fields.
    '.sch-srt-primary': 'primary_url',
    '.sch-srt-passphrase': 'primary_key',
    '.sch-srt-backup': 'backup_url',
    '.sch-srt-backup-passphrase': 'backup_key',
    '.sch-stream-profile': 'stream_profile',
};

/** Remember the shown values, so that only fields the user changes are written back. */
function markScheduleRowSynced(rowEl) {
    rowEl.querySelectorAll('input, select').forEach(field => { field.dataset.synced = field.value; });
}

/** Return the fields that changed in a row since the last call. */
function takeScheduleRowEdits(rowEl) {
    const changed = field => {
        if (!field || field.value === field.dataset.synced) return false;
        field.dataset.synced = field.value;
        return true;
    };

    const edits = {};
    Object.entries(SCHEDULE_ROW_FIELDS).forEach(([selector, name]) => {
        const field = rowEl.querySelector(selector);
        if (changed(field)) edits[name] = field.value.trim();
    });
    // The RTMP and SRT inputs for the same field must not drift apart.
    Object.entries(SCHEDULE_ROW_FIELDS).forEach(([selector, name]) => {
        const field = rowEl.querySelector(selector);
        if (!field || !(name in edits) || field.value.trim() === edits[name]) return;
        field.value = edits[name];
        field.dataset.synced = field.value;
    });

    const dateEl = rowEl.querySelector('.sch-date');
    const timeEl = rowEl.querySelector('.sch-time');
    if ([dateEl, timeEl].filter(changed).length > 0) {
        edits.start_time = [dateEl.value, timeEl.value].filter(Boolean).join(' ');
    }

    const slateFields = SLATE_FIELD_CONFIG.map(field => rowEl.querySelector(`.${slateFieldClassName('sch', field.key)}`));
    if (slateFields.filter(changed).length > 0) edits.slate_metadata = buildSlateMetadataFromContainer(rowEl, 'sch');
    return edits;
}

function mergeVisibleRowsIntoCache() {
    const matrixId = activeTab === 'webpresenter' ? 'wp-schedule-matrix' : 'schedule-matrix-container';
    document.querySelectorAll(`#${matrixId} .schedule-row-item`).forEach(rowEl => {
        const rowKey = decodeURIComponent(rowEl.dataset.rowKey || '');
        const index = scheduleDataCache.findIndex(item => scheduleRowKey(item) === rowKey);
        if (index < 0) return;
        const edits = takeScheduleRowEdits(rowEl);
        if (Object.keys(edits).length === 0) return;
        scheduleDataCache[index] = { ...scheduleDataCache[index], ...edits };
        scheduleHasUnsavedChanges = true;
    });
}

/** Mark the active event in the rows, without redrawing fields someone may be typing in. */
function updateActiveScheduleRows() {
    document.querySelectorAll('.schedule-row-item').forEach(rowEl => {
        const id = rowEl.querySelector('.sch-id').value.trim();
        const isActive = !!id && id === globallyActiveEventId;
        SCHEDULE_ROW_ACTIVE_CLASSES.forEach(name => rowEl.classList.toggle(name, isActive));
        SCHEDULE_ROW_IDLE_CLASSES.forEach(name => rowEl.classList.toggle(name, !isActive));
        rowEl.querySelector('.sch-live').classList.toggle('hidden', !isActive);
    });
}

/** Show what a save changed in the rows, without redrawing them. */
function updateScheduleRowsAfterSave() {
    document.querySelectorAll('.schedule-row-item').forEach(rowEl => {
        const rowKey = decodeURIComponent(rowEl.dataset.rowKey || '');
        const item = scheduleDataCache.find(candidate => scheduleRowKey(candidate) === rowKey);
        if (!item) return;
        const idEl = rowEl.querySelector('.sch-id');
        if (idEl.value !== (item.id || '') && idEl !== document.activeElement) {
            idEl.value = item.id || '';
            idEl.dataset.synced = idEl.value;
        }
        const inScope = isScheduleItemInScope(item);
        const scopeEl = rowEl.querySelector('.sch-scope');
        scopeEl.innerText = inScope ? '' : 'Another stage';
    });
    updateStageSuggestionUI(scheduleDataCache);
    updateActiveScheduleRows();
}

/** Redraw the rows on the tab that is showing. */
function renderActiveScheduleMatrix() {
    if (activeTab === 'webpresenter') wpFilterSchedule();
    else renderScheduleMatrix(scheduleDataCache, true);
}

function applyScheduleScopeFilter(schedule) {
    if (scheduleFilterMode === 'in_scope') {
        return schedule.filter(item => isScheduleItemInScope(item));
    }
    return schedule;
}

function configuredStageSet() {
    const modeEl = document.getElementById('cfg-stage-mode');
    const globalStageEl = document.getElementById('cfg-global-stage');
    const mode = modeEl ? modeEl.value : (localConfigCache.stage_mode || 'global');

    if (mode === 'per_deck') {
        const set = new Set();
        const stageInputs = document.querySelectorAll('.d-stage');
        if (stageInputs.length > 0) {
            stageInputs.forEach(input => {
                const value = normalizeStageName(input.value);
                if (value) set.add(value.toLowerCase());
            });
            return set;
        }

        Object.values(localConfigCache.deck_stages || {}).forEach(stage => {
            const value = normalizeStageName(stage);
            if (value) set.add(value.toLowerCase());
        });
        return set;
    }

    const globalStage = normalizeStageName(globalStageEl ? globalStageEl.value : localConfigCache.global_stage);
    return globalStage ? new Set([globalStage.toLowerCase()]) : new Set();
}

function updateStageSuggestionUI(schedule = []) {
    const stageValues = new Set(discoveredStages.map(s => s.toLowerCase()));
    schedule.forEach(item => {
        const stage = normalizeStageName(item.stage);
        if (stage) stageValues.add(stage.toLowerCase());
    });

    const normalizedUnique = [];
    stageValues.forEach(stageLower => {
        const original = [...discoveredStages, ...schedule.map(s => normalizeStageName(s.stage))]
            .find(candidate => normalizeStageName(candidate).toLowerCase() === stageLower);
        if (original) normalizedUnique.push(original);
    });

    discoveredStages = normalizedUnique.sort((a, b) => a.localeCompare(b));

    const datalist = document.getElementById('cfg-stage-options');
    const sourceLabel = document.getElementById('cfg-stage-source');
    if (!datalist || !sourceLabel) return;

    datalist.innerHTML = '';
    discoveredStages.forEach(stage => {
        const option = document.createElement('option');
        option.value = stage;
        datalist.appendChild(option);
    });

    if (discoveredStages.length === 0) {
        sourceLabel.innerText = 'Stages from the schedule are suggested here.';
    } else {
        sourceLabel.innerText = `Stages in the schedule: ${discoveredStages.join(', ')}`;
    }
}

function ensureConfigShape(config) {
    const safe = config || {};
    if (!safe.destinations || !Array.isArray(safe.destinations)) safe.destinations = [];
    if (!safe.hyperdecks || typeof safe.hyperdecks !== 'object') safe.hyperdecks = {};
    if (!safe.deck_stages || typeof safe.deck_stages !== 'object') safe.deck_stages = {};
    if (!safe.slate_metadata || typeof safe.slate_metadata !== 'object') safe.slate_metadata = {};
    if (!safe.slate_metadata.global || typeof safe.slate_metadata.global !== 'object') safe.slate_metadata.global = {};
    if (!safe.slate_metadata.per_deck || typeof safe.slate_metadata.per_deck !== 'object') safe.slate_metadata.per_deck = {};
    if (!safe.slate_metadata.per_event || typeof safe.slate_metadata.per_event !== 'object') safe.slate_metadata.per_event = {};
    if (!safe.stage_mode || !['global', 'per_deck'].includes(safe.stage_mode)) safe.stage_mode = 'global';
    if (typeof safe.global_stage !== 'string') safe.global_stage = '';
    if (typeof safe.schedule_auto_mode !== 'boolean') safe.schedule_auto_mode = true;
    if (typeof safe.schedule_max_drift_minutes !== 'number') safe.schedule_max_drift_minutes = 45;
    if (typeof safe.filename_template !== 'string') safe.filename_template = '{year}{month}{day}_{planned_title}{ext}';
    return safe;
}

function updateStageModeUI() {
    const modeEl = document.getElementById('cfg-stage-mode');
    const globalStageEl = document.getElementById('cfg-global-stage');
    const isPerDeck = modeEl.value === 'per_deck';

    globalStageEl.disabled = isPerDeck;
    globalStageEl.classList.toggle('opacity-50', isPerDeck);
    document.querySelectorAll('.d-stage').forEach(input => {
        input.disabled = !isPerDeck;
        input.classList.toggle('hidden', !isPerDeck);
    });

    mergeVisibleRowsIntoCache();
    if (scheduleDataCache.length) renderScheduleMatrix(scheduleDataCache, true);
}

// --- Connection status ---
const serviceConnected = { hyperdeck: true, webpresenter: true };

function setServiceConnected(service, connected) {
    serviceConnected[service] = connected;
    updateConnectionBanner();
}

function updateConnectionBanner() {
    const lost = !serviceConnected[activeTab];
    document.getElementById('connection-banner').classList.toggle('hidden', !lost);
    ['decks-container', 'wp-presenters-container'].forEach(id => {
        document.getElementById(id).classList.toggle('opacity-50', lost);
    });
}

let dashboardRefresh = null;
let dashboardRefreshAgain = false;

/** Refresh the deck cards. Calls during a refresh lead to one more, so the last state always shows. */
function updateDashboardMetrics() {
    if (dashboardRefresh) {
        dashboardRefreshAgain = true;
        return dashboardRefresh;
    }
    dashboardRefresh = (async () => {
        do {
            dashboardRefreshAgain = false;
            await refreshDashboard();
        } while (dashboardRefreshAgain);
    })().finally(() => { dashboardRefresh = null; });
    return dashboardRefresh;
}

/** Replace only the cards that changed, and never a card while one of its buttons is pressed. */
function renderDeckCards(container, cards) {
    if (container.children.length !== cards.length || !container.querySelector('[data-deck-card]')) {
        container.innerHTML = cards.map(() => '<div data-deck-card></div>').join('');
    }
    cards.forEach((html, idx) => {
        const slot = container.children[idx];
        if (slot.renderedHtml === html || slot.matches(':active')) return;
        const focused = Array.from(slot.querySelectorAll('button')).indexOf(document.activeElement);
        slot.innerHTML = html;
        slot.renderedHtml = html;
        if (focused >= 0) slot.querySelectorAll('button')[focused]?.focus({ preventScroll: true });
    });
}

async function refreshDashboard() {
    let state;
    try {
        const res = await hdFetch('/api/state', { signal: AbortSignal.timeout(8000) });
        if (!res.ok) throw new Error(`State request returned ${res.status}.`);
        state = await res.json();
    } catch (_) {
        setServiceConnected('hyperdeck', false);
        return;
    }
    setServiceConnected('hyperdeck', true);

    try {
        const container = document.getElementById('decks-container');

        // Keep the staging HUD aligned with backend auto-selected active context.
        try {
            const activeContextRes = await hdFetch('/api/schedule/active');
            if (activeContextRes.ok) {
                const activeContext = await activeContextRes.json();
                const nextId = (activeContext?.id || 'default').toString();
                const nextTitle = (activeContext?.planned_title || '').toString();
                if (nextId !== globallyActiveEventId) {
                    globallyActiveEventId = nextId;
                    updateLiveStagingHUD(nextId, nextTitle);
                    updateActiveScheduleRows();
                } else {
                    updateLiveStagingHUD(nextId, nextTitle);
                }
            }
        } catch (_) {
            // HUD sync failures should not block deck status updates.
        }
        
        if (Object.keys(state).length === 0) {
            container.innerHTML = `<div class="col-span-2 text-center p-8 border border-dashed border-slate-800 text-slate-500 text-sm rounded-lg">No decks yet. Add one under Settings, or press Scan network.</div>`;
            return;
        }

        const cards = [];
        let allRecording = true;
        let anyRecording = false;
        for (const [ip, item] of Object.entries(state)) {
            const transportStatus = String(item.transport_status || item.status || '').toLowerCase();
            const isRecording = transportStatus === 'recording' || transportStatus === 'record' || transportStatus.startsWith('record');
            const isPlaying = transportStatus === 'playing' || transportStatus === 'play' || transportStatus === 'forward';
            if (!isRecording) allRecording = false;
            if (isRecording) anyRecording = true;
            const pulseClass = isRecording
                ? 'bg-red-500 animate-pulse'
                : (isPlaying ? 'bg-sky-500 animate-pulse' : (item.connected ? 'bg-emerald-500' : 'bg-rose-500'));
            const badgeClass = isRecording
                ? 'bg-red-500/20 text-red-300 border-red-500/30'
                : (isPlaying ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30' : 'bg-slate-800 text-slate-300 border-slate-700');
            const statusLabel = item.connected ? item.status : 'Offline';
            // JSON literals are HTML-escaped before inserting into inline attributes.
            const jsIpAttr = jsArg(ip);
            const jsNameAttr = jsArg(item.name);
            const parsedProgress = parseInt(item.progress, 10);
            const progressPct = Number.isFinite(parsedProgress) ? Math.max(0, Math.min(100, parsedProgress)) : 0;
            const transferEta = progressPct < 100 ? formatEtaSeconds(item.transfer_eta_seconds) : '';
            const playbackSchedule = item.playback_schedule || {};
            const playbackScheduleState = String(playbackSchedule.state || 'idle');
            const playbackScheduleAt = playbackSchedule.play_at ? new Date(playbackSchedule.play_at).toLocaleString() : '';
            
            cards.push(`
            <div class="rounded-lg border border-slate-800 bg-slate-900 p-5 shadow-sm">
                <div class="flex items-center justify-between mb-4">
                    <div>
                        <h3 class="font-semibold text-slate-100 text-base" translate="no">${escHtml(item.name)}</h3>
                        <p class="text-xs text-slate-400 font-mono">${escHtml(ip)}</p>
                    </div>
                    <span class="inline-flex items-center gap-x-1.5 rounded-full px-2 py-1 text-xs font-medium border ${badgeClass}">
                        <span class="h-1.5 w-1.5 rounded-full ${pulseClass}" aria-hidden="true"></span>
                        ${escHtml(statusLabel)}
                    </span>
                </div>
                ${item.stage ? `<div class="text-xs text-slate-400 mb-2">Stage: ${escHtml(item.stage)}</div>` : ''}
                ${(item.connected && item.transport_status && String(item.transport_status) !== String(statusLabel)) ? `<div class="text-xs text-slate-300 mb-1">Deck: <span class="text-slate-100">${escHtml(item.transport_status)}</span></div>` : ''}
                ${(item.connected && Number.isFinite(item.remaining_recording_seconds)) ? `<div class="text-xs mb-1 ${isRecording && item.remaining_recording_seconds < LOW_RECORDING_SECONDS ? 'font-semibold text-amber-300' : 'text-slate-300'}">Room to record: ${escHtml(formatHoursMinutes(item.remaining_recording_seconds))}</div>` : ''}
                ${item.next_event ? `<div class="text-xs text-slate-300 mb-1">Next event: <span class="text-slate-100" translate="no">${escHtml(item.next_event.planned_title || '–')}</span> (${escHtml(item.next_event.start_time || 'No time')})</div>` : '<div class="text-xs text-slate-500 mb-1">Next event: none</div>'}
                ${item.matched_event ? `<div class="text-xs mb-2 ${item.auto_selected ? 'text-emerald-300' : 'text-slate-400'}">Event now: ${escHtml(item.matched_event.planned_title)}</div>` : '<div class="text-xs text-slate-500 mb-2">Event now: none</div>'}
                
                ${item.progress > 0 || item.file ? `
                    <div class="space-y-1">
                        <div class="flex justify-between text-xs font-mono text-slate-400 truncate">
                            <span class="truncate pr-4" translate="no">${escHtml(item.file)}</span>
                            <span>${progressPct}%</span>
                        </div>
                        <div class="w-full bg-slate-950 rounded-full h-1.5 overflow-hidden">
                            <div class="bg-brand-500 h-1.5 rounded-full transition-all duration-300" style="width: ${progressPct}%"></div>
                        </div>
                        ${transferEta ? `<div class="text-xs text-slate-500">Time left: ${escHtml(transferEta)}</div>` : ''}
                    </div>
                ` : `<div class="text-xs text-slate-500 italic">No file is being copied</div>`}

                ${item.transfer_error ? `<div class="mt-2 text-xs text-red-300" role="alert">${escHtml(item.transfer_error)}</div>` : ''}
                ${(playbackScheduleState !== 'idle' && playbackScheduleState !== 'cancelled') ? `<div class="mt-2 text-xs text-slate-300">Planned playback: <span class="text-slate-100">${escHtml(playbackScheduleState)}</span>${playbackScheduleAt ? ` at ${escHtml(playbackScheduleAt)}` : ''}${playbackSchedule.error ? `<div class="text-red-300">${escHtml(playbackSchedule.error)}</div>` : ''}</div>` : ''}

                <!-- Per-deck transport controls -->
                <div class="mt-4 grid grid-cols-3 items-center gap-2 sm:flex border-t border-slate-800 pt-3">
                    <button onclick="sendDeckCommand(${jsIpAttr}, 'record')"
                        ${isRecording ? 'disabled' : ''}
                        class="ec-btn ec-btn--danger ec-btn--sm sm:flex-1 whitespace-nowrap">
                        <span class="icon icon-record" aria-hidden="true"></span> ${isRecording ? 'Recording' : 'Record'}
                    </button>
                    <button onclick="playDeckNowFromCard(${jsIpAttr})"
                        class="ec-btn ec-btn--primary ec-btn--sm sm:flex-1">
                        <span class="icon icon-play" aria-hidden="true"></span> Play
                    </button>
                    <button onclick="sendDeckCommand(${jsIpAttr}, 'stop')"
                        class="ec-btn ec-btn--sm sm:flex-1">
                        <span class="icon icon-stop" aria-hidden="true"></span> Stop
                    </button>
                </div>
                <div class="mt-2 grid grid-cols-2 gap-2">
                    <button type="button" onclick="openDeckRecordings(${jsIpAttr}, ${jsNameAttr})"
                        class="ec-btn ec-btn--sm" title="Recordings on the deck">
                        <span class="icon icon-recordings" aria-hidden="true"></span> Recordings
                    </button>
                    <button type="button" onclick="openDeckSettings(${jsIpAttr}, ${jsNameAttr})"
                        class="ec-btn ec-btn--sm" title="Deck settings">
                        <span class="icon icon-settings" aria-hidden="true"></span> Settings
                    </button>
                </div>
            </div>`);
        }
        renderDeckCards(container, cards);

        const recordAllBtn = document.getElementById('btn-record-all');
        if (recordAllBtn) {
            if (allRecording && Object.keys(state).length > 0) {
                recordAllBtn.disabled = true;
                recordAllBtn.innerHTML = '<span class="icon icon-record" aria-hidden="true"></span> All recording';
            } else {
                recordAllBtn.disabled = false;
                recordAllBtn.innerHTML = '<span class="icon icon-record" aria-hidden="true"></span> Record all';
            }
        }
    } catch (e) { console.error("Error updates tracking dropped out: ", e); }
}

async function pullConfigurationMatrix() {
    try {
        const res = await hdFetch('/api/config');
        if (!res.ok) return;
        localConfigCache = ensureConfigShape(await res.json());
        
        document.getElementById('cfg-template').value = localConfigCache.filename_template;
        document.getElementById('cfg-stage-mode').value = localConfigCache.stage_mode;
        document.getElementById('cfg-global-stage').value = localConfigCache.global_stage;
        document.getElementById('cfg-auto-mode').value = localConfigCache.schedule_auto_mode ? 'true' : 'false';
        document.getElementById('cfg-drift-minutes').value = localConfigCache.schedule_max_drift_minutes;
        renderSlateFieldInputs('cfg-slate-global-fields', 'cfg-global', localConfigCache.slate_metadata.global || {}, false);
        const slateStatus = document.getElementById('cfg-slate-status');
        if (slateStatus) slateStatus.innerText = 'Everything here is optional.';

        const stageModeSelect = document.getElementById('cfg-stage-mode');
        if (!stageModeSelect.dataset.bound) {
            stageModeSelect.addEventListener('change', updateStageModeUI);
            stageModeSelect.dataset.bound = 'true';
        }

        const autoModeSelect = document.getElementById('cfg-auto-mode');
        if (!autoModeSelect.dataset.bound) {
            autoModeSelect.addEventListener('change', updateAutoModeBadge);
            autoModeSelect.dataset.bound = 'true';
        }
        
        renderConfigDestinationsList();
        loadStorageDestinations();
        renderConfigDecksList();
        updateStageModeUI();
        updateAutoModeBadge();
        savedConfigForm = configFormState();
        updateConfigSaveState();
    } catch (e) { console.error("Failed pulling core platform config profile settings: ", e); }
}

// --- Dynamic Destination Rows Management ---
function renderConfigDestinationsList() {
    const list = document.getElementById('cfg-destinations-list');
    list.innerHTML = '';
    
    if (localConfigCache.destinations && localConfigCache.destinations.length > 0) {
        localConfigCache.destinations.forEach(path => {
            list.appendChild(createDestinationRowElement(path));
        });
    } else {
        addDestinationRow();
    }
}

function createDestinationRowElement(path = '') {
    const div = document.createElement('div');
    div.className = 'flex gap-2 items-center row-destination-item';
    div.innerHTML = `
        <input type="text" placeholder="/mnt/storage/ingest" aria-label="Destination path" value="${escHtml(path)}" class="ec-input dest-path font-mono">
        <button onclick="openFolderBrowser(this.previousElementSibling)" class="text-xs text-brand-400 hover:text-brand-300 font-medium cursor-pointer px-2 py-1" title="Browse folders" aria-label="Browse folders"><span class="icon icon-folder" aria-hidden="true"></span></button>
        <button onclick="this.parentElement.remove()" aria-label="Remove folder" title="Remove folder" class="text-rose-500 text-xs px-2 hover:text-rose-400 cursor-pointer"><span class="icon icon-close" aria-hidden="true"></span></button>
    `;
    return div;
}

function addDestinationRow(path = '') {
    document.getElementById('cfg-destinations-list').appendChild(createDestinationRowElement(path));
}

// --- Storage Plugin Destinations Management ---
let availableStoragePlugins = [];
let currentStorageDestConfig = {};
let previousStoragePluginType = '';

async function loadStorageDestinations() {
    const list = document.getElementById('cfg-storage-destinations-list');
    if (!list) return;

    try {
        const [pluginsRes, destsRes] = await Promise.all([
            hdFetch('/api/storage-plugins'),
            hdFetch('/api/storage-destinations'),
        ]);
        const plugins = await pluginsRes.json();
        const destsData = await destsRes.json();
        availableStoragePlugins = Array.isArray(plugins) ? plugins : [];
        const destinations = destsData.storage_destinations || [];

        if (destinations.length === 0) {
            list.innerHTML = '<div class="text-xs text-slate-500 px-2 py-2">No storage added.</div>';
            return;
        }

        list.innerHTML = '';
        destinations.forEach(dest => {
            const row = document.createElement('div');
            row.className = 'flex gap-2 items-center px-2 py-2 border border-slate-800 rounded bg-slate-950 text-xs';
            const pluginLabel = availableStoragePlugins.find(p => p.storage_type === dest.plugin_type)?.label || dest.plugin_type;
            const dotId = `sd-conn-dot-${escAttr(dest.id)}`;
            const initialDot = dest.enabled
                ? `<span id="${dotId}" class="w-1.5 h-1.5 bg-slate-500 rounded-full animate-pulse" title="Testing connection…"></span>`
                : `<span id="${dotId}" class="w-1.5 h-1.5 bg-slate-600 rounded-full" title="Disabled"></span>`;

            row.innerHTML = `
                <div class="flex-1 min-w-0">
                    <div class="flex items-center gap-2">
                        <span class="text-slate-200 font-medium truncate" translate="no">${escHtml(dest.label)}</span>
                        <span class="text-xs px-1.5 py-0.5 rounded bg-slate-800 text-slate-400">${escHtml(pluginLabel)}</span>
                        ${initialDot}
                        <span id="sd-conn-text-${escAttr(dest.id)}" class="text-slate-400"></span>
                    </div>
                    <div class="text-xs text-slate-500 mt-0.5">Queue: <span data-storage-queue="${escAttr(dest.id)}"></span></div>
                </div>
                <div class="flex items-center gap-1">
                    <button onclick="editStorageDestination(${jsArg(dest.id)})" class="ec-btn ec-btn--sm">Edit</button>
                    <button onclick="deleteStorageDestination(${jsArg(dest.id)}, ${jsArg(dest.label)})" class="ec-btn ec-btn--soft ec-btn--danger ec-btn--sm">Remove</button>
                </div>
            `;
            list.appendChild(row);
            row.querySelector(`#${CSS.escape(`sd-conn-text-${dest.id}`)}`).textContent = dest.enabled ? 'Testing...' : 'Disabled';
            updateDestinationStatus(dest);
        });
        showStorageQueues(destinations);
    } catch (e) {
        console.error('Failed to load storage destinations:', e);
        list.innerHTML = '<div class="text-xs text-rose-400 px-2 py-2">The storage list could not be loaded.</div>';
    }
}

let failedUploadsShown = 0;
// How many failed files are listed for each storage.
const FAILURES_SHOWN = 5;

/** Show how the uploads to each storage are going. */
function showStorageQueues(destinations) {
    let failed = 0;
    destinations.forEach(dest => {
        const queue = dest.queue_status || {};
        const failures = queue.failures || [];
        failed += queue.failed || 0;
        const el = document.querySelector(`[data-storage-queue="${CSS.escape(dest.id)}"]`);
        if (!el) return;
        const parts = [];
        if (queue.active > 0) parts.push(`${queue.active} active`);
        if (queue.pending > 0) parts.push(`${queue.pending} queued`);
        if (queue.completed > 0) parts.push(`${queue.completed} done`);
        const text = parts.length > 0 ? parts.map(translateText).join(', ') : (queue.failed > 0 ? '' : 'Idle');
        if (el.dataset.shown === JSON.stringify(queue)) return;
        el.dataset.shown = JSON.stringify(queue);
        el.innerHTML = escHtml(text) + (queue.failed > 0 ? `
            <span class="text-rose-400">${queue.failed} failed</span>
            <button type="button" onclick="retryStorageUploads(${jsArg(dest.id)})" class="ec-btn ec-btn--sm ml-1">Try again</button>
            <button type="button" onclick="forgetFailedUploads(${jsArg(dest.id)})" class="ec-btn ec-btn--sm ml-1">Give up</button>
            ${failures.slice(0, FAILURES_SHOWN).map(({ file, reason }) => `
            <div class="mt-1 text-slate-300 wrap-anywhere"><span translate="no">${escHtml(file)}</span> <span class="block text-rose-300">${escHtml(reason)}</span></div>`).join('')}
            ${failures.length > FAILURES_SHOWN ? `<div class="mt-1">and ${failures.length - FAILURES_SHOWN} more</div>` : ''}` : '');
    });
    if (failed > failedUploadsShown) {
        showToast('A recording could not be uploaded to the storage. See Storage under Settings.', 'error', 10000);
    }
    failedUploadsShown = failed;
}

async function refreshStorageQueues() {
    if (!document.querySelector('[data-storage-queue]')) return;
    try {
        const res = await hdFetch('/api/storage-destinations');
        if (res.ok) showStorageQueues((await res.json()).storage_destinations || []);
    } catch (_) { /* The banner tells that the server is away. */ }
}

async function retryStorageUploads(destId) {
    try {
        const res = await hdFetch(`/api/storage-destinations/${encodeURIComponent(destId)}/retry`, { method: 'POST' });
        if (!res.ok) throw new Error();
        await refreshStorageQueues();
    } catch (_) {
        showToast('The server cannot be reached.', 'error');
    }
}

async function forgetFailedUploads(destId) {
    if (!await askUser('Stop trying to upload the failed files? The copies in your folders are kept.', { confirmLabel: 'Give up', danger: true })) return;
    try {
        const res = await hdFetch(`/api/storage-destinations/${encodeURIComponent(destId)}/failed`, { method: 'DELETE' });
        if (!res.ok) throw new Error();
        await refreshStorageQueues();
    } catch (_) {
        showToast('The server cannot be reached.', 'error');
    }
}

async function updateDestinationStatus(dest) {
    const dot = document.getElementById(`sd-conn-dot-${dest.id}`);
    const text = document.getElementById(`sd-conn-text-${dest.id}`);
    if (!dot || !text) return;
    if (!dest.enabled) {
        dot.className = 'w-1.5 h-1.5 bg-slate-600 rounded-full';
        dot.title = 'Disabled';
        return;
    }
    const endpoint = hdApiUrl(`/api/storage-plugins/${encodeURIComponent(dest.plugin_type)}/test`);
    try {
        const res = await fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: dest.id, config: dest.config || {} }),
        });
        const data = await res.json();
        if (data.ok) {
            dot.className = 'w-1.5 h-1.5 bg-emerald-400 rounded-full';
            text.textContent = 'Online';
            dot.title = 'Online' + (data.message ? ': ' + data.message : '');
        } else {
            dot.className = 'w-1.5 h-1.5 bg-rose-500 rounded-full';
            text.textContent = 'Offline';
            dot.title = 'Offline' + (data.message ? ': ' + data.message : '');
        }
    } catch (e) {
        dot.className = 'w-1.5 h-1.5 bg-slate-600 rounded-full';
        text.textContent = 'Status unknown';
        dot.title = 'Status unknown';
    }
}

function openStorageDestModal(editDest = null) {
    const modal = document.getElementById('storage-dest-modal');
    const subtitle = document.getElementById('storage-dest-modal-subtitle');
    const typeSelect = document.getElementById('sd-plugin-type');
    const editId = document.getElementById('sd-edit-id');
    const label = document.getElementById('sd-label');
    const enabled = document.getElementById('sd-enabled');
    const maxConcurrent = document.getElementById('sd-max-concurrent');
    const testStatus = document.getElementById('sd-test-status');

    // Populate plugin type dropdown
    typeSelect.innerHTML = '<option value="">Select a type of storage...</option>';
    availableStoragePlugins.filter(p => p.enabled).forEach(p => {
        const opt = document.createElement('option');
        opt.value = p.storage_type;
        opt.textContent = `${translateText(p.label)}: ${translateText(p.description)}`;
        typeSelect.appendChild(opt);
    });

    if (editDest) {
        subtitle.textContent = 'Edit storage';
        editId.value = editDest.id;
        typeSelect.value = editDest.plugin_type;
        label.value = editDest.label || '';
        enabled.checked = editDest.enabled !== false;
        maxConcurrent.value = editDest.max_concurrent || 1;
        currentStorageDestConfig = editDest.config || {};
        previousStoragePluginType = editDest.plugin_type || '';
        onStoragePluginTypeChanged();
        // Restore field values
        setTimeout(() => {
            Object.entries(currentStorageDestConfig).forEach(([key, val]) => {
                const input = document.getElementById(`sd-field-${key}`);
                if (input) input.value = val;
            });
        }, 50);
    } else {
        subtitle.textContent = 'Add storage';
        editId.value = '';
        typeSelect.value = '';
        label.value = '';
        enabled.checked = true;
        maxConcurrent.value = 1;
        currentStorageDestConfig = {};
        previousStoragePluginType = '';
        document.getElementById('sd-config-fields').innerHTML = '';
    }
    testStatus.textContent = '';
    modal.classList.remove('hidden');
}

function closeStorageDestModal() {
    document.getElementById('storage-dest-modal').classList.add('hidden');
}

function onStoragePluginTypeChanged() {
    const typeSelect = document.getElementById('sd-plugin-type');
    const fieldsContainer = document.getElementById('sd-config-fields');
    const labelInput = document.getElementById('sd-label');
    const storageType = typeSelect.value;
    const plugin = availableStoragePlugins.find(p => p.storage_type === storageType);

    if (!plugin) {
        fieldsContainer.innerHTML = '';
        previousStoragePluginType = storageType;
        return;
    }

    const prevPlugin = availableStoragePlugins.find(p => p.storage_type === previousStoragePluginType);
    const prevLabel = prevPlugin ? prevPlugin.label : '';
    if (!labelInput.value || labelInput.value === prevLabel) {
        labelInput.value = plugin.label;
    }
    previousStoragePluginType = storageType;

    fieldsContainer.innerHTML = '';
    (plugin.config_fields || []).forEach(field => {
        const wrapper = document.createElement('div');
        const fieldType = field.type === 'password' ? 'password' : 'text';
        wrapper.innerHTML = `
            <label class="block text-xs text-slate-400 mb-1">${escHtml(field.label)}${field.required ? ' *' : ''}</label>
            <input id="sd-field-${escAttr(field.key)}" type="${fieldType}" ${fieldType === 'password' ? 'onfocus="this.select()" autocomplete="new-password"' : ''} placeholder="${escAttr(field.default || '')}" value="${escAttr(currentStorageDestConfig[field.key] || field.default || '')}" class="ec-input font-mono">
        `;
        fieldsContainer.appendChild(wrapper);
    });

    if (storageType === 'sharepoint') {
        const helper = document.createElement('div');
        helper.innerHTML = `
            <button type="button" onclick="listSharepointSites()" class="ec-btn ec-btn--sm mt-2">List available sites</button>
            <div id="sd-sharepoint-sites" class="mt-2 space-y-1"></div>
        `;
        fieldsContainer.appendChild(helper);
    }
}

async function listSharepointSites() {
    const container = document.getElementById('sd-sharepoint-sites');
    if (!container) return;
    const config = collectStorageConfigFields();
    container.innerHTML = '<div class="text-xs text-slate-500">Loading sites…</div>';
    try {
        const res = await hdFetch('/api/storage/sharepoint/sites', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: document.getElementById('sd-edit-id').value, config }),
        });
        const data = await res.json();
        if (!data.ok) {
            container.innerHTML = `<div class="text-xs text-rose-400">${escHtml(data.error || 'Failed to list sites')}</div>`;
            return;
        }
        if (!data.sites || data.sites.length === 0) {
            container.innerHTML = '<div class="text-xs text-slate-500">No sites returned for this tenancy.</div>';
            return;
        }
        container.innerHTML = data.sites.map(s => `
                <button type="button" onclick="selectSharepointSite(${jsArg(s.site_url)}, ${jsArg(s.display || s.site_url)})" class="block w-full text-left text-xs text-slate-300 hover:text-slate-100 bg-slate-900 border border-slate-800 rounded px-2 py-1">
                <span class="font-medium" translate="no">${escHtml(s.displayName || s.hostname || 'Site')}</span>
                <span class="text-slate-500"> — ${escHtml(s.display || s.site_url)}</span>
            </button>
        `).join('');
    } catch (e) {
        container.innerHTML = '<div class="text-xs text-rose-400">Request failed.</div>';
    }
}

function selectSharepointSite(siteUrl, display) {
    const input = document.getElementById('sd-field-site_url');
    if (input) input.value = siteUrl;
    const label = display || siteUrl;
    const container = document.getElementById('sd-sharepoint-sites');
    if (container) container.innerHTML = `<div class="text-xs text-emerald-400">Selected: ${escHtml(label)}</div>`;
}

async function testStorageConnection() {
    const typeSelect = document.getElementById('sd-plugin-type');
    const testStatus = document.getElementById('sd-test-status');
    const storageType = typeSelect.value;
    if (!storageType) {
        testStatus.textContent = 'Choose a type first.';
        testStatus.className = 'text-xs text-amber-400';
        return;
    }

    const config = collectStorageConfigFields();
    testStatus.textContent = 'Testing...';
    testStatus.className = 'text-xs text-slate-400';

    try {
        const res = await hdFetch(`/api/storage-plugins/${encodeURIComponent(storageType)}/test`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: document.getElementById('sd-edit-id').value, config }),
        });
        const data = await res.json();
        if (data.ok) {
            testStatus.textContent = data.message || 'Connection OK';
            testStatus.className = 'text-xs text-emerald-400';
        } else {
            testStatus.textContent = data.message || 'Connection failed';
            testStatus.className = 'text-xs text-rose-400';
        }
    } catch (e) {
        testStatus.textContent = 'Test failed: The server cannot be reached.';
        testStatus.className = 'text-xs text-rose-400';
    }
}

function collectStorageConfigFields() {
    const config = {};
    const plugin = availableStoragePlugins.find(p => p.storage_type === document.getElementById('sd-plugin-type').value);
    if (!plugin) return config;
    (plugin.config_fields || []).forEach(field => {
        const input = document.getElementById(`sd-field-${field.key}`);
        if (input) config[field.key] = input.value.trim();
    });
    return config;
}

async function saveStorageDestination() {
    const editId = document.getElementById('sd-edit-id').value;
    const storageType = document.getElementById('sd-plugin-type').value;
    const label = document.getElementById('sd-label').value.trim();
    const enabled = document.getElementById('sd-enabled').checked;
    const maxConcurrent = parseInt(document.getElementById('sd-max-concurrent').value || '1', 10);
    const config = collectStorageConfigFields();

    if (!storageType) {
        showToast('Choose a type.', 'warning');
        return;
    }
    if (!label) {
        showToast('Enter a name.', 'warning');
        return;
    }

    try {
        const res = await hdFetch('/api/storage-destinations', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                id: editId || undefined,
                plugin_type: storageType,
                label,
                enabled,
                max_concurrent: maxConcurrent,
                config,
            }),
        });
        const data = await res.json();
        if (!res.ok) {
            showToast(`Save failed: ${data.detail || 'Unknown error'}`, 'error');
            return;
        }
        closeStorageDestModal();
        loadStorageDestinations();
        showToast('Storage saved.', 'success');
    } catch (e) {
        showToast('Save failed: The server cannot be reached.', 'error');
    }
}

async function editStorageDestination(destId) {
    try {
        const res = await hdFetch('/api/storage-destinations');
        const data = await res.json();
        const dest = (data.storage_destinations || []).find(d => d.id === destId);
        if (dest) openStorageDestModal(dest);
    } catch (e) {
        showToast('The storage could not be loaded.', 'error');
    }
}

async function deleteStorageDestination(destId, label) {
    if (!await askUser(`Remove the storage "${label}"?`, { confirmLabel: 'Remove', danger: true })) return;
    try {
        const res = await hdFetch(`/api/storage-destinations/${encodeURIComponent(destId)}`, { method: 'DELETE' });
        if (res.ok) {
            loadStorageDestinations();
            showToast('Storage removed.', 'success');
        } else {
            showToast('The storage was not removed.', 'error');
        }
    } catch (e) {
        showToast('The storage was not removed. The server cannot be reached.', 'error');
    }
}

// --- Dynamic Device Mapping Rows Management ---
function renderConfigDecksList() {
    const list = document.getElementById('cfg-decks-list');
    list.innerHTML = '';
    const deckStages = localConfigCache.deck_stages || {};
    for (const [name, value] of Object.entries(localConfigCache.hyperdecks)) {
        let ip = '', port = '9993';
        if (typeof value === 'object' && value !== null) {
            ip = value.ip || '';
            port = String(value.port || '9993');
        } else {
            ip = String(value || '');
        }
        list.appendChild(createDeckRowElement(name, ip, deckStages[name] || '', port));
    }
}

function createDeckRowElement(name='', ip='', stage='', port='9993') {
    const perDeck = document.getElementById('cfg-stage-mode').value === 'per_deck';
    const div = document.createElement('div');
    div.className = 'flex flex-wrap gap-2 items-center row-deck-item';
    div.innerHTML = `
        <input type="text" placeholder="Deck name" aria-label="Device name" value="${escHtml(name)}" class="ec-input d-name w-1/4 min-w-0 flex-1">
        <input type="text" placeholder="IP address" aria-label="IP address or hostname" value="${escHtml(ip)}" class="ec-input d-ip w-1/3 min-w-0 flex-1">
        <input type="number" placeholder="Port" aria-label="TCP port" value="${escHtml(port)}" class="ec-input d-port w-16 shrink-0">
        <button onclick="this.parentElement.remove()" aria-label="Remove deck" title="Remove deck" class="text-rose-500 text-xs px-2 hover:text-rose-400 cursor-pointer"><span class="icon icon-close" aria-hidden="true"></span></button>
        <input type="text" list="cfg-stage-options" placeholder="Stage" aria-label="Stage name" value="${escHtml(stage)}" ${perDeck ? '' : 'disabled'} class="ec-input d-stage ${perDeck ? '' : 'hidden'}">
    `;
    return div;
}

function addDeckToConfigRow(name='', ip='') {
    document.getElementById('cfg-decks-list').appendChild(createDeckRowElement(name, ip));
    updateStageModeUI();
}

/** The decks in the settings form, including rows that are not saved yet. */
function deckFormRows() {
    return Array.from(document.querySelectorAll('.row-deck-item'), el => ({
        name: el.querySelector('.d-name').value.trim(),
        ip: el.querySelector('.d-ip').value.trim(),
        port: el.querySelector('.d-port').value.trim(),
    }));
}

/** Decks are stored by name and followed by address, so both must be unique. */
function deckRowProblems() {
    const rows = deckFormRows().filter(row => row.name || row.ip);
    const repeated = key => {
        const values = rows.map(row => row[key]).filter(Boolean);
        return [...new Set(values.filter((value, index) => values.indexOf(value) !== index))];
    };

    const problems = [];
    rows.filter(row => !row.ip).forEach(row => problems.push(`${row.name} has no IP address.`));
    rows.filter(row => !row.name).forEach(row => problems.push(`The deck at ${row.ip} has no name.`));
    rows.filter(row => row.port && !(Number(row.port) >= 1 && Number(row.port) <= 65535))
        .forEach(row => problems.push(`${row.name || row.ip} has an invalid port.`));
    repeated('name').forEach(name => problems.push(`More than one deck is named ${name}.`));
    repeated('ip').forEach(ip => problems.push(`More than one deck has the address ${ip}.`));
    return problems;
}

/** List the devices that a scan found, each with a button to add it. */
function renderDiscoveryList(list, devices, onAdd) {
    list.innerHTML = '';
    if (devices.length === 0) {
        list.innerHTML = '<li class="text-sm p-4 text-slate-400 text-center">No devices were found.</li>';
        return;
    }
    devices.forEach(device => {
        const li = document.createElement('li');
        li.className = 'py-2.5 flex justify-between items-center gap-3 text-sm text-slate-200';
        li.innerHTML = `
            <div class="min-w-0">
                <span class="font-mono font-medium">${escHtml(device.ip)}</span>
                ${device.label ? `<span class="ml-2" translate="no">${escHtml(device.label)}</span>` : ''}
                ${device.existing ? `<div class="text-xs text-emerald-300 mt-0.5">Already added as ${escHtml(device.existing)}</div>` : ''}
            </div>
            <button class="ec-btn ec-btn--soft ec-btn--sm"></button>
        `;
        const button = li.querySelector('button');
        button.innerText = device.existing ? 'Added' : 'Add';
        button.disabled = !!device.existing;
        button.addEventListener('click', async () => {
            button.disabled = true;
            if (await onAdd(device)) button.innerText = 'Added';
            else button.disabled = false;
        });
        list.appendChild(li);
    });
}

/** Return the name, with a number after it when it is taken. */
function uniqueName(base, taken) {
    let name = base;
    for (let number = 2; taken.has(name); number += 1) name = `${base}_${number}`;
    return name;
}

function addDiscoveredDeck({ ip }) {
    const name = uniqueName('New_HyperDeck', new Set(deckFormRows().map(row => row.name)));
    addDeckToConfigRow(name, ip);
    showToast(`${name} was added to the settings. Rename it if you like, then save.`, 'info', 6000);
    return true;
}

function collectConfigForm() {
    const valueOf = id => document.getElementById(id).value;
    const drift = Number.parseInt(valueOf('cfg-drift-minutes') || '45', 10);
    const hyperdecks = {};
    const deck_stages = {};
    document.querySelectorAll('.row-deck-item').forEach(el => {
        const name = el.querySelector('.d-name').value.trim();
        const ip = el.querySelector('.d-ip').value.trim();
        const port = Number.parseInt(el.querySelector('.d-port').value || '9993', 10);
        const stage = el.querySelector('.d-stage').value.trim();
        if (!name || !ip) return;
        hyperdecks[name] = port === 9993 ? ip : { ip, port };
        if (stage) deck_stages[name] = stage;
    });

    return {
        destinations: Array.from(document.querySelectorAll('.dest-path'), el => el.value.trim()).filter(Boolean),
        filename_template: valueOf('cfg-template'),
        hyperdecks,
        stage_mode: valueOf('cfg-stage-mode'),
        global_stage: valueOf('cfg-global-stage').trim(),
        deck_stages,
        schedule_auto_mode: valueOf('cfg-auto-mode') === 'true',
        schedule_max_drift_minutes: Number.isFinite(drift) ? Math.max(0, drift) : 45,
        slate_metadata: {
            global: buildSlateMetadataFromContainer(document.getElementById('cfg-slate-global-fields'), 'cfg-global'),
        },
    };
}

let savedConfigForm = ''; // The form as it was when it was loaded.

function configFormState() {
    return JSON.stringify([collectConfigForm(), deckFormRows().filter(row => row.name || row.ip)]);
}

function hasUnsavedConfig() {
    return savedConfigForm !== '' && configFormState() !== savedConfigForm;
}

function updateConfigSaveState() {
    const unsaved = hasUnsavedConfig();
    const status = document.getElementById('cfg-save-status');
    status.textContent = unsaved ? 'You have changes that are not saved.' : 'All settings are saved.';
    status.classList.toggle('text-amber-300', unsaved);
    status.classList.toggle('text-slate-400', !unsaved);
}

['input', 'change', 'click'].forEach(type => {
    // Buttons change the form in their own handlers, so look again when those have run.
    document.addEventListener(type, () => { if (savedConfigForm) setTimeout(updateConfigSaveState); });
});
window.addEventListener('beforeunload', event => { if (hasUnsavedConfig()) event.preventDefault(); });

async function saveConfigToServer() {
    if (!localConfigCache.hyperdecks) {
        // The form is still empty, and saving it would remove every deck.
        showToast('The settings have not loaded, so nothing was saved. Reload the page.', 'error');
        return;
    }
    const problems = deckRowProblems();
    if (problems.length > 0) {
        showToast(`Settings were not saved. ${problems.join(' ')}`, 'error', 8000);
        return;
    }
    const slateStatus = document.getElementById('cfg-slate-status');
    const payload = collectConfigForm();
    try {
        const res = await hdFetch('/api/config', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });
        if(res.ok) {
            const data = await res.json().catch(() => ({}));
            const warnings = data.warnings || [];
            if (warnings.length > 0) {
                showToast(`Saved with warnings: ${warnings.join('; ')}`, 'warning', 6000);
            } else {
                showToast('Settings saved.', 'success');
            }
            if (slateStatus) slateStatus.innerText = 'Everything here is optional.';
            pullConfigurationMatrix();
        } else {
            const data = await res.json().catch(() => ({}));
            showToast(`Settings were not saved. ${data.detail || `The server answered ${res.status}.`}`, 'error', 8000);
        }
    } catch (e) { showToast('Settings were not saved. The server cannot be reached.', 'error'); }
}

function showSearchedNetwork(elementId, network, complete) {
    document.getElementById(elementId).innerText = complete
        ? `Searched network: ${network}`
        : `Searched ${network}, because the whole network is too large. Add other devices by their IP address.`;
}

async function triggerDiscovery() {
    const btn = document.getElementById('btn-discover');
    const panel = document.getElementById('discovery-panel');
    const list = document.getElementById('discovery-list');
    
    btn.disabled = true;
    btn.innerText = "Scanning…";
    panel.classList.remove('hidden');
    list.innerHTML = '<li class="text-sm p-4 text-slate-500 italic text-center animate-pulse">Looking for HyperDecks on the network…</li>';
    
    try {
        const res = await hdFetch('/api/discover');
        const data = await res.json();
        showSearchedNetwork('discovery-subnet', data.subnet_scanned, data.complete);

        const existing = new Map(deckFormRows().map(row => [row.ip, row.name || row.ip]));
        renderDiscoveryList(list, data.found.map(ip => ({ ip, existing: existing.get(ip) })), addDiscoveredDeck);
    } catch(e) { 
        list.innerHTML = '<li class="text-sm p-4 text-rose-500 text-center">The scan failed. Check the network connection and try again.</li>';
    }
    btn.disabled = false;
    btn.innerText = "Scan network";
}

function insertToken(token) {
    const input = document.getElementById('cfg-template');
    const start = input.selectionStart;
    const end = input.selectionEnd;
    const currentText = input.value;
    
    input.value = currentText.substring(0, start) + token + currentText.substring(end);
    input.focus();
    input.selectionStart = input.selectionEnd = start + token.length;
}

// --- Host Filesystem Explorer Controller Logic ---
async function navigateFolder(targetPath = "") {
    const url = hdApiUrl(`/api/browse?path=${encodeURIComponent(targetPath)}`);
    const list = document.getElementById('modal-folder-list');
    list.innerHTML = '<li class="text-slate-500 text-center p-4 italic">Loading folders…</li>';
    
    try {
        const res = await fetch(url);
        if(!res.ok) {
            // Fallback to default user workspace roots if an assigned directory string fails validation checks
            if (targetPath !== "") {
                navigateFolder("");
                return;
            }
            throw new Error("Could not parse directories.");
        }
        const data = await res.json();
        
        document.getElementById('modal-current-path').value = data.current_path;
        document.getElementById('modal-parent-path').value = data.parent_path;
        
        const upBtn = document.getElementById('btn-folder-up');
        upBtn.disabled = data.current_path === data.parent_path;
        upBtn.style.opacity = upBtn.disabled ? "0.4" : "1";

        if(data.directories.length === 0) {
            list.innerHTML = '<li class="text-slate-500 text-center p-4 italic">This folder has no subfolders.</li>';
            return;
        }

        list.innerHTML = '';
        data.directories.forEach(dirName => {
            const li = document.createElement('li');
            const nestedFullPath = `${data.current_path.endsWith('/') || data.current_path.endsWith('\\') ? data.current_path : data.current_path + '/'}${dirName}`;
            li.className = "flex justify-between items-center py-2 px-3 hover:bg-slate-900 text-slate-300 transition group rounded";
            li.innerHTML = `
                <button onclick="navigateFolder(${jsArg(nestedFullPath)})" class="text-left w-full flex items-center gap-2 font-medium hover:text-slate-100 cursor-pointer truncate">
                    <span><span class="icon icon-folder" aria-hidden="true"></span></span> <span class="truncate" translate="no">${escHtml(dirName)}</span>
                </button>
            `;
            list.appendChild(li);
        });
    } catch (e) {
        list.innerHTML = `<li class="text-rose-500 text-center p-4">The folder cannot be read. Check that the app has access to it.</li>`;
    }
}

function openFolderBrowser(inputEl) {
    activeDestinationInput = inputEl;
    document.getElementById('folder-modal').classList.remove('hidden');
    renderQuickAccessSidebar();
    navigateFolder(inputEl && inputEl.value ? inputEl.value : "");
}

function renderQuickAccessSidebar() {
    const list = document.getElementById('modal-quick-access');
    if (!list) return;
    list.innerHTML = '<li class="text-slate-500 text-xs px-2 py-1">Loading...</li>';
    hdFetch('/api/browse/roots').then(r => r.json()).then(data => {
        list.innerHTML = '';
        const roots = data.roots || [];
        roots.forEach(root => {
            const label = root === '' ? '~ Home' : root;
            const li = document.createElement('li');
            li.innerHTML = `<button onclick="navigateFolder(${jsArg(root)})" class="w-full text-left px-2 py-1.5 rounded hover:bg-slate-800 text-slate-400 hover:text-slate-100 cursor-pointer truncate" title="${escHtml(root)}">${escHtml(label)}</button>`;
            list.appendChild(li);
        });
    }).catch(() => {
        list.innerHTML = '<li class="text-slate-500 text-xs px-2 py-1">Failed to load</li>';
    });
}

function closeFolderBrowser() {
    document.getElementById('folder-modal').classList.add('hidden');
    activeDestinationInput = null;
}

function selectCurrentFolder() {
    const selected = document.getElementById('modal-current-path').value;
    if (activeDestinationInput) {
        activeDestinationInput.value = selected;
    }
    closeFolderBrowser();
}

// Updates the high-visibility staging HUD display values
function activeEventHint() {
    const { stage_mode: stageMode, schedule_auto_mode: automatic } = localConfigCache;
    return stageMode === 'per_deck' && automatic !== false
        ? 'Each deck names its recordings by the event on its own stage.'
        : 'Recordings get this title.';
}

function updateLiveStagingHUD(id, title) {
    const hudTitle = document.getElementById('hud-active-title');
    const hudId = document.getElementById('hud-active-id');
    const clearBtn = document.getElementById('btn-clear-context');

    wpUpdateStagedEventHud(id, title);

    if (!id || id === 'default') {
        hudTitle.innerText = "None";
        hudTitle.className = "text-sm font-medium text-slate-400 italic";
        hudTitle.translate = true;
        hudId.innerText = "Recordings are named by date, time and deck.";
        clearBtn.classList.add('hidden');
    } else {
        hudTitle.innerText = title;
        hudTitle.translate = false;
        hudTitle.className = "text-sm font-semibold text-slate-100 truncate";
        hudId.innerText = activeEventHint();
        clearBtn.classList.remove('hidden');
    }
}

async function selectActiveEventContext(id, plannedTitle) {
    try {
        const response = await hdFetch('/api/schedule/active', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ id: id, planned_title: plannedTitle })
        });
        
        if (response.ok) {
            globallyActiveEventId = id;
            updateLiveStagingHUD(id, plannedTitle);
            
            updateActiveScheduleRows();
            const { automatic } = await response.json();
            if (automatic) {
                showToast(plannedTitle
                    ? `"${plannedTitle}" stays active until the next event is due.`
                    : 'The active event is chosen automatically again.', 'info');
            }
            return;
        }
    } catch (_) {}
    showToast('The active event was not changed. Check the connection and try again.', 'error');
}

async function clearActiveEventContext() {
    await selectActiveEventContext('default', '');
}

function createScheduleRowElement(item = { id: '', planned_title: '' }) {
    const startTime = (item.start_time || '').trim();
    const { datePart, timePart } = splitStartTimeParts(startTime);
    const stage = normalizeStageName(item.stage);
    const slateMetadata = item.slate_metadata || {};
    const inScope = isScheduleItemInScope(item);
    const stableRowKey = scheduleRowKey(item) || createTempRowKey();
    const rowKey = encodeURIComponent(stableRowKey);

    const div = document.createElement('div');
    const isActive = item.id && item.id === globallyActiveEventId;
    div.className = `schedule-row-item rounded border px-2.5 py-2.5 ${(isActive ? SCHEDULE_ROW_ACTIVE_CLASSES : SCHEDULE_ROW_IDLE_CLASSES).join(' ')}`;
    div.dataset.rowKey = rowKey;
    div.draggable = true;
    div.innerHTML = `
        <div class="flex items-end gap-2">
            <div class="self-center cursor-grab active:cursor-grabbing text-slate-600 hover:text-slate-400 drag-handle" title="Drag to reorder">⠿</div>
            <div class="grid flex-1 grid-cols-2 gap-2 sm:grid-cols-[minmax(0,2fr)_8.5rem_6.5rem_minmax(0,1fr)]">
                <label class="col-span-2 sm:col-span-1 text-xs text-slate-400 space-y-1">
                    <span class="block">Title</span>
                    <input type="text" placeholder="Evening Service" value="${escAttr(item.planned_title)}" class="ec-input sch-title">
                </label>
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Date</span>
                    <input type="date" value="${datePart}" class="ec-input sch-date">
                </label>
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Time</span>
                    <input type="time" step="60" value="${timePart}" class="ec-input sch-time">
                </label>
                <label class="col-span-2 sm:col-span-1 text-xs text-slate-400 space-y-1">
                    <span class="block">Stage</span>
                    <input type="text" list="cfg-stage-options" title="Leave empty if the event is for every stage." placeholder="All stages" value="${escAttr(stage)}" class="ec-input sch-stage">
                </label>
            </div>
            <button onclick="deleteScheduleRow(this)" class="text-rose-400/90 hover:text-rose-300 text-xs px-2 cursor-pointer" title="Delete event" aria-label="Delete event"><span class="icon icon-close" aria-hidden="true"></span></button>
        </div>
        <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
            <button onclick="selectActiveFromRow(this)" class="text-brand-400 hover:text-brand-300 font-medium cursor-pointer">Set active</button>
            <button onclick="wpPushEventToDevices(this)" class="wp-stream-toggle text-brand-400 hover:text-brand-300 font-medium cursor-pointer" style="display:none">Send to devices</button>
            <button type="button" onclick="toggleEventStreamFields(this)" class="sch-stream-button wp-stream-toggle text-slate-400 hover:text-slate-200 font-medium cursor-pointer" style="display:none" aria-expanded="false">Stream settings</button>
            <button type="button" onclick="toggleEventSlateFields(this)" class="sch-slate-button text-slate-400 hover:text-slate-200 font-medium cursor-pointer" aria-expanded="false">ID and slate</button>
            <span class="sch-scope ml-auto text-slate-500">${inScope ? '' : 'Another stage'}</span>
            <span class="sch-live rounded bg-brand-600/30 px-1.5 py-0.5 text-brand-300 ${isActive ? '' : 'hidden'}">Active</span>
        </div>
        <div class="sch-slate-fields mt-2 space-y-2 hidden">
            <label class="block text-xs text-slate-400 space-y-1">
                <span class="block">Event ID ${hintBadge('Optional. Created when the event is saved.')}</span>
                <input type="text" placeholder="event_001" value="${escAttr(item.id)}" class="ec-input sch-id">
            </label>
            <div class="text-xs text-slate-400 space-y-1">
                <span class="block">Slate for this event ${hintBadge('Used for recordings of this event.')}</span>
                <div class="grid grid-cols-2 gap-2">
                    ${SLATE_FIELD_CONFIG.map(field => {
                        const klass = slateFieldClassName('sch', field.key);
                        const current = escHtml(String(slateMetadata[field.key] || ''));
                        if (field.type === 'select') {
                            const options = (field.options || []).map((option) => {
                                const selected = String(option) === String(slateMetadata[field.key] || '') ? 'selected' : '';
                                const label = option || '—';
                                return `<option value="${escHtml(option)}" ${selected}>${escHtml(label)}</option>`;
                            }).join('');
                            return `
                                <label class="text-xs text-slate-400 space-y-1">
                                    <span class="block">${escHtml(field.label)}</span>
                                    <select class="ec-input ${klass}">
                                        ${options}
                                    </select>
                                </label>
                            `;
                        }
                        const attrs = [
                            field.min ? `min="${field.min}"` : '',
                            field.max ? `max="${field.max}"` : '',
                            field.placeholder ? `placeholder="${escHtml(field.placeholder)}"` : '',
                        ].filter(Boolean).join(' ');
                        return `
                            <label class="text-xs text-slate-400 space-y-1">
                                <span class="block">${escHtml(field.label)}</span>
                                <input type="${field.type}" value="${current}" ${attrs} class="ec-input ${klass}">
                            </label>
                        `;
                    }).join('')}
                </div>
            </div>
            <div class="mt-1 flex justify-end gap-2">
                <button type="button" onclick="insertEventSlateTemplate(this)" class="text-xs text-brand-400 hover:text-brand-300 font-medium cursor-pointer">Fill in standard values</button>
            </div>
        </div>
        <div class="sch-stream-fields hidden mt-2 grid grid-cols-2 gap-2 sm:grid-cols-3">
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Protocol</span>
                    <select onchange="wpOnRowProtocolChanged(this)" class="ec-input sch-protocol">
                        <option value="rtmp" ${item.protocol === 'rtmp' || !item.protocol ? 'selected' : ''}>RTMP</option>
                        <option value="srt" ${item.protocol === 'srt' ? 'selected' : ''}>SRT</option>
                    </select>
                </label>
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Platform</span>
                    <select class="ec-input sch-platform">
                        ${selectOptions([['', '— unchanged —']], '')}
                        ${streamFormOptions('wp-cfg-platform', item.platform, null)}
                    </select>
                </label>
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Quality</span>
                    <select class="ec-input sch-quality">
                        ${streamFormOptions('wp-cfg-quality', item.quality, 'Streaming Medium')}
                    </select>
                </label>
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Video mode</span>
                    <select class="ec-input sch-video-mode">
                        ${streamFormOptions('wp-cfg-video-mode', item.video_mode, 'Auto')}
                    </select>
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'srt' ? 'hidden' : ''}">
                    <span class="block">Primary address</span>
                    <input type="text" value="${escAttr(item.primary_url || '')}" placeholder="rtmp://..." class="ec-input sch-primary-url font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'srt' ? 'hidden' : ''}">
                    <span class="block">Primary stream key</span>
                    <input type="password" value="${escAttr(item.primary_key || '')}" placeholder="stream-key" class="ec-input sch-primary-key font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'srt' ? 'hidden' : ''}">
                    <span class="block">Backup address</span>
                    <input type="text" value="${escAttr(item.backup_url || '')}" placeholder="rtmp://..." class="ec-input sch-backup-url font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'srt' ? 'hidden' : ''}">
                    <span class="block">Backup stream key</span>
                    <input type="password" value="${escAttr(item.backup_key || '')}" placeholder="stream-key" class="ec-input sch-backup-key font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'rtmp' ? 'hidden' : ''}">
                    <span class="block">Primary SRT address</span>
                    <input type="text" value="${escAttr(item.primary_url || '')}" placeholder="srt://host:port?streamid=..." class="ec-input sch-srt-primary font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'rtmp' ? 'hidden' : ''}">
                    <span class="block">Primary passphrase</span>
                    <input type="password" value="${escAttr(item.primary_key || '')}" placeholder="optional" class="ec-input sch-srt-passphrase font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'rtmp' ? 'hidden' : ''}">
                    <span class="block">Backup SRT address</span>
                    <input type="text" value="${escAttr(item.backup_url || '')}" placeholder="srt://host:port?streamid=..." class="ec-input sch-srt-backup font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1 ${(item.protocol || 'rtmp') === 'rtmp' ? 'hidden' : ''}">
                    <span class="block">Backup passphrase</span>
                    <input type="password" value="${escAttr(item.backup_key || '')}" placeholder="optional" class="ec-input sch-srt-backup-passphrase font-mono">
                </label>
                <label class="text-xs text-slate-400 space-y-1">
                    <span class="block">Stream profile</span>
                    <select onchange="wpOnRowProfileChanged(this)" class="ec-input sch-stream-profile">
                        <option value="">None</option>
                        ${item.stream_profile ? `<option value="${escAttr(item.stream_profile)}" selected translate="no">${escHtml(item.stream_profile)}</option>` : ''}
                    </select>
                </label>
            </div>
    `;
    showEventSlateFields(div);
    markScheduleRowSynced(div);
    return div;
}

async function deleteScheduleRow(buttonEl) {
    const row = buttonEl.closest('.schedule-row-item');
    if (!row) return;

    const title = row.querySelector('.sch-title').value.trim();
    if (title && !await askUser(`Delete the event "${title}"?`, { confirmLabel: 'Delete', danger: true })) return;

    const rowKey = decodeURIComponent(row.dataset.rowKey || '');
    mergeVisibleRowsIntoCache();
    scheduleDataCache = scheduleDataCache.filter(item => scheduleRowKey(item) !== rowKey);
    scheduleHasUnsavedChanges = true;
    renderActiveScheduleMatrix();
    await saveScheduleNow();
}

function renderScheduleMatrix(schedule = [], preserveCache = false) {
    const container = document.getElementById('schedule-matrix-container');
    container.innerHTML = '';

    if (!preserveCache) {
        scheduleDataLoaded = Array.isArray(schedule);
        scheduleDataCache = scheduleDataLoaded ? schedule.map(item => ({ ...item })) : [];
        scheduleHasUnsavedChanges = false;
    }
    scheduleDataCache = ensureScheduleRowKeys(scheduleDataCache);

    const fullSchedule = scheduleDataCache;
    const filteredSchedule = applyScheduleScopeFilter(fullSchedule);

    if (!Array.isArray(fullSchedule) || fullSchedule.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'text-xs text-slate-500 italic px-1 py-1';
        empty.innerText = currentPluginSelection ? 'No events yet. Add one below, or fetch a schedule.' : 'No events yet. Add one below.';
        container.appendChild(empty);
        document.getElementById('sync-counter').innerText = '0 events';
        return;
    }

    updateStageSuggestionUI(fullSchedule);

    if (filteredSchedule.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'text-xs text-slate-500 italic px-1 py-1';
        empty.innerText = 'No events on your stages.';
        container.appendChild(empty);
    } else {
        filteredSchedule.forEach(item => container.appendChild(createScheduleRowElement(item)));
    }

    if (scheduleFilterMode === 'in_scope') {
        document.getElementById('sync-counter').innerText = `${filteredSchedule.length}/${fullSchedule.length} events`;
    } else {
        document.getElementById('sync-counter').innerText = `${fullSchedule.length} events`;
    }
}

/** Tell on both tabs whether the schedule is saved. */
function setScheduleStatus(message, tone = 'text-slate-400') {
    document.querySelectorAll('.schedule-save-status').forEach(el => {
        el.textContent = message;
        el.className = `schedule-save-status text-xs ${tone}`;
    });
}

/** Take over the saved schedule, which also has what others changed. Rows that changed here since the save was sent keep that. */
function showChangesByOthers(sent, saved) {
    mergeVisibleRowsIntoCache();
    const sentById = new Map(sent.map(row => [row.id, row]));
    const nowByKey = new Map(scheduleDataCache.map(row => [row._row_key, row]));
    const rows = [];
    saved.forEach(event => {
        const before = sentById.get(event.id);
        if (!before) { rows.push({ ...event }); return; }
        const now = nowByKey.get(before._row_key);
        if (!now) return; // Deleted in the meantime.
        const later = Object.entries(now).filter(([name, value]) => value !== before[name]);
        rows.push({ ...event, ...Object.fromEntries(later), _row_key: before._row_key });
    });
    // Rows that are blank or new were not sent yet.
    const known = new Set(sent.filter(row => row.id).map(row => row._row_key));
    scheduleDataCache = ensureScheduleRowKeys([...rows, ...scheduleDataCache.filter(row => !known.has(row._row_key))]);

    const field = document.activeElement?.closest('.schedule-row-item') ? document.activeElement : null;
    const row = field?.closest('.schedule-row-item');
    const position = row ? [...row.querySelectorAll('input, select, button')].indexOf(field) : -1;
    renderActiveScheduleMatrix();
    if (!row) return;
    const sameRow = [...document.querySelectorAll('.schedule-row-item')].find(el => el.dataset.rowKey === row.dataset.rowKey);
    sameRow?.querySelectorAll('input, select, button')[position]?.focus();
}

/** Save the schedule. Saves run one at a time, so that an older one never lands last. */
function saveScheduleFromMatrix() {
    const save = scheduleSaveQueue.then(writeSchedule);
    scheduleSaveQueue = save.catch(() => {});
    return save;
}

async function writeSchedule() {
    // Saving before the schedule is here would replace it with an empty one.
    if (!scheduleDataLoaded) throw new Error('The schedule has not loaded.');
    mergeVisibleRowsIntoCache();

    const usedIds = new Set();
    scheduleDataCache = ensureScheduleRowKeys(scheduleDataCache).map((row, idx) => {
        const planned_title = (row.planned_title || '').trim();
        const start_time = (row.start_time || '').trim();
        let id = (row.id || '').trim();
        if (!id && start_time) {
            const safeTitle = (planned_title || `event_${idx + 1}`).replace(/\s+/g, '_').replace(/[^\w\-]/g, '').toLowerCase();
            id = `${start_time}_${safeTitle}`;
        } else if (!id && planned_title) {
            id = `event_${String(idx + 1).padStart(3, '0')}`;
        }
        // The active event is found by its ID, so two events must not share one.
        const base = id;
        for (let n = 2; id && usedIds.has(id); n++) id = `${base}_${n}`;
        usedIds.add(id);
        return { ...row, id, planned_title, start_time, stage: normalizeStageName(row.stage) };
    });

    // Rows that are still blank stay on the page, but are not saved.
    const sent = scheduleDataCache;
    const events = sent
        .filter(row => row.id || row.planned_title || row.start_time)
        .map(({ _row_key, ...row }) => row);

    scheduleHasUnsavedChanges = false;
    setScheduleStatus('Saving…');
    let saved;
    try {
        const response = await requestScheduleApi({
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ events, base: scheduleOnServer })
        });
        saved = await response.json();
    } catch (error) {
        scheduleHasUnsavedChanges = true;
        throw error;
    }

    scheduleOnServer = saved.events;
    if (saved.changed_by_others) {
        showChangesByOthers(sent, saved.events);
        showToast('Someone else changed the schedule too. Both changes are kept.', 'info');
    }
    updateScheduleRowsAfterSave();
    const time = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    setScheduleStatus(`Saved ${time}`, 'text-emerald-400');
}

/** Save at once, and tell the user if it fails. Returns whether it was saved. */
async function saveScheduleNow() {
    try {
        await saveScheduleFromMatrix();
        return true;
    } catch (_) {
        const message = scheduleDataLoaded
            ? 'The schedule was not saved. Check the connection and try again.'
            : 'The schedule has not loaded, so nothing was saved. Reload the page.';
        setScheduleStatus(message, 'text-rose-400');
        showToast(message, 'error');
        return false;
    }
}

function requestScheduleSaveDebounced() {
    if (scheduleSaveDebounceTimer) {
        clearTimeout(scheduleSaveDebounceTimer);
    }

    setScheduleStatus('Saving…');
    scheduleSaveDebounceTimer = setTimeout(() => {
        scheduleSaveDebounceTimer = null;
        saveScheduleFromMatrix().catch(() => setScheduleStatus('Not saved. Check the connection, then press Save now.', 'text-rose-400'));
    }, 700);
}

/** Save what is not saved yet. Returns whether the server now has everything. */
async function flushScheduleBeforeTabSwitch() {
    if (scheduleSaveDebounceTimer) clearTimeout(scheduleSaveDebounceTimer);
    scheduleSaveDebounceTimer = null;
    await scheduleSaveQueue;
    mergeVisibleRowsIntoCache();
    while (scheduleHasUnsavedChanges) {
        if (!await saveScheduleNow()) return false;
        mergeVisibleRowsIntoCache();
    }
    return true;
}

function addManualScheduleRow() {
    mergeVisibleRowsIntoCache();
    scheduleDataCache.push({
        _row_key: createTempRowKey(),
        id: '',
        planned_title: '',
        start_time: '',
        stage: '',
        slate_metadata: {},
    });
    renderScheduleMatrix(scheduleDataCache, true);
}

async function selectActiveFromRow(buttonEl) {
    const row = buttonEl.closest('.schedule-row-item');
    if (!row) return;

    const id = row.querySelector('.sch-id').value.trim();
    const plannedTitle = row.querySelector('.sch-title').value.trim();
    const date = row.querySelector('.sch-date')?.value || '';
    const time = row.querySelector('.sch-time')?.value || '';
    const startTime = date && time ? `${date} ${time}` : '';
    if (!id && !startTime) {
        showToast('Give the event a date and time first.', 'warning');
        return;
    }

    if (!await saveScheduleNow()) return;
    const rowKey = decodeURIComponent(row.dataset.rowKey || '');
    const saved = scheduleDataCache.find(item => scheduleRowKey(item) === rowKey);
    await selectActiveEventContext(saved?.id || id || startTime, plannedTitle);
}

// Render plugin-declared inputs (PLUGIN_INPUTS) into a container so each
// plugin can ask for exactly the parameters it needs (e.g. a year, a venue).
function renderPluginInputs(containerId, prefix, inputs) {
    const container = document.getElementById(containerId);
    if (!container) return;
    container.innerHTML = '';
    (inputs || []).forEach(inp => {
        const wrap = document.createElement('div');
        wrap.className = 'flex items-center gap-2';
        const label = document.createElement('label');
        label.textContent = inp.label || inp.name;
        label.className = 'text-xs text-slate-400 whitespace-nowrap';
        label.setAttribute('for', `${prefix}-input-${inp.name}`);
        const input = document.createElement('input');
        input.type = inp.type || 'text';
        input.id = `${prefix}-input-${inp.name}`;
        input.name = inp.name;
        input.className = 'ec-input w-24';
        if (inp.placeholder) input.placeholder = inp.placeholder;
        if (inp.default === 'current_year') {
            input.value = new Date().getFullYear();
        } else if (inp.default != null) {
            input.value = inp.default;
        }
        if (inp.min != null) input.min = inp.min;
        if (inp.max != null) input.max = inp.max;
        wrap.appendChild(label);
        wrap.appendChild(input);
        if (inp.help) {
            const help = document.createElement('span');
            help.className = 'text-xs text-slate-500';
            help.textContent = inp.help;
            wrap.appendChild(help);
        }
        container.appendChild(wrap);
    });
}

// Read the rendered plugin inputs back into a payload object, coercing numbers.
function readPluginInputs(prefix, inputs) {
    const payload = {};
    (inputs || []).forEach(inp => {
        const el = document.getElementById(`${prefix}-input-${inp.name}`);
        if (!el) return;
        let val = el.value.trim();
        if (val === '') return;
        if (inp.type === 'number') val = parseInt(val, 10);
        payload[inp.name] = val;
    });
    return payload;
}

// The schedule source has the same controls on both tabs. Their ids differ only in the prefix.
const PLUGIN_PANEL_PREFIXES = ['plugin', 'wp-plugin'];

function pluginPanel(prefix = activeTab === 'webpresenter' ? 'wp-plugin' : 'plugin') {
    const find = name => document.getElementById(`${prefix}-${name}`);
    return {
        prefix,
        selector: find('selector'),
        description: find('description'),
        syncButton: find('sync-button'),
        syncStatus: find('sync-status'),
        uploadPanel: find('upload-panel'),
        uploadButton: find('upload-button'),
        uploadStatus: find('upload-status'),
        fileInput: find('file-input'),
    };
}

/** Run an import, then show its rows. Returns the message to show. */
async function importSchedule(path, options) {
    let res;
    try {
        res = await hdFetch(path, { method: 'POST', ...options });
    } catch (_) {
        throw new Error('The server cannot be reached.');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `The server answered ${res.status}.`);
    if (data.status !== 'success') return data.message || 'No events were found. The schedule was not changed.';

    await reloadSchedule();
    renderActiveScheduleMatrix();
    return `${data.items_synced ?? scheduleDataCache.length} events were imported.`;
}

async function triggerPluginSync() {
    const panel = pluginPanel();
    const plugin = availablePlugins.find(p => p.name === panel.selector.value);
    if (!plugin) return;
    panel.syncButton.disabled = true;
    panel.syncStatus.innerText = 'Fetching the schedule…';
    try {
        panel.syncStatus.innerText = await importSchedule(`/api/plugins/run/${encodeURIComponent(plugin.name)}`, {
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(readPluginInputs(panel.prefix, plugin.inputs || [])),
        });
    } catch (error) {
        panel.syncStatus.innerText = `The schedule was not fetched. ${error.message}`;
        showToast(panel.syncStatus.innerText, 'error');
    } finally {
        panel.syncButton.disabled = false;
    }
}

async function uploadScheduleFile() {
    const panel = pluginPanel();
    const file = panel.fileInput.files[0];
    if (!file) {
        showToast('Choose a file first.', 'warning');
        return;
    }
    const body = new FormData();
    body.append('file', file);
    panel.uploadButton.disabled = true;
    panel.uploadStatus.innerText = `Uploading ${file.name}…`;
    try {
        const path = `/api/plugins/upload/${encodeURIComponent(panel.selector.value)}`;
        panel.uploadStatus.innerText = await importSchedule(path, { body });
    } catch (error) {
        panel.uploadStatus.innerText = `The file was not imported. ${error.message}`;
        showToast(panel.uploadStatus.innerText, 'error');
    } finally {
        panel.uploadButton.disabled = false;
    }
}

/** Show the controls of the chosen schedule source on both tabs. */
function updatePluginDetails() {
    const plugin = availablePlugins.find(p => p.name === currentPluginSelection);
    const uploads = !!plugin?.supports_upload;
    PLUGIN_PANEL_PREFIXES.forEach(prefix => {
        const panel = pluginPanel(prefix);
        panel.selector.value = plugin ? plugin.name : '';
        panel.description.innerText = plugin
            ? plugin.description || 'This source has no description.'
            : 'Add and edit the events below. Changes are saved automatically.';
        renderPluginInputs(`${prefix}-inputs`, prefix, plugin?.inputs || []);
        panel.syncButton.classList.toggle('hidden', !plugin || uploads);
        panel.syncStatus.classList.toggle('hidden', !plugin || uploads);
        panel.syncStatus.innerText = '';
        panel.uploadPanel.classList.toggle('hidden', !uploads);
        panel.fileInput.value = '';
        panel.uploadStatus.innerText = '';
    });
}

// --- HyperDeck Transport Controls ---

/** Send a record or stop command to a single deck and surface feedback to the user. */
async function sendDeckCommand(host, command) {
    const label = command === 'record' ? 'Recording' : 'Stopped';
    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(host)}/${command}`, { method: 'POST' });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            showToast(`Command failed on ${configuredDecks().find(([, address]) => address === host)?.[0] || host}: ${data.detail || 'Unknown error'}`, 'error');
        } else {
            console.info(`${label} on ${host}:`, data.response);
            updateDashboardMetrics();
        }
    } catch (e) {
        showToast(`The server cannot be reached.`, 'error');
    }
}

/**
 * Send a record or stop command to ALL configured decks and surface a summary.
 * @param {'record'|'stop'} command
 */
async function sendCommandToAll(command) {
    const label = command === 'record' ? 'Record all' : 'Stop all';
    const confirmed = command === 'record'
        ? await askUser('Start recording on all decks?', { confirmLabel: 'Record all' })
        : await askUser('Stop all decks? Recordings in progress end.', { confirmLabel: 'Stop all', danger: true });
    if (!confirmed) return;
    const btnId = command === 'record' ? 'btn-record-all' : 'btn-stop-all';
    const btn = document.getElementById(btnId);
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = command === 'record' ? '<span class="icon icon-record" aria-hidden="true"></span> Recording…' : '<span class="icon icon-stop" aria-hidden="true"></span> Stopping…';
    }
    try {
        const res = await hdFetch(`/api/control/all/${command}`, { method: 'POST' });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            showToast(`${label} failed: ${data.detail || 'Unknown error'}`, 'error');
            return;
        }
        const results = data.results || [];
        const failed = results.filter(r => !r.success);
        if (failed.length > 0) {
            const names = failed.map(r => r.name || r.host).join(', ');
            showToast(`${label}: command failed on ${failed.length} decks: ${names}`, 'error');
        }
        updateDashboardMetrics();
    } catch (e) {
        showToast(`${label}: the server cannot be reached.`, 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = command === 'record' ? '<span class="icon icon-record" aria-hidden="true"></span> Record all' : '<span class="icon icon-stop" aria-hidden="true"></span> Stop all';
        }
    }
}

// --- Deck Settings Modal ---

let activeDeckSettingsHost = '';
let activeDeckRecordingsHost = '';
let deckRecordingsLastFocusedElement = null;
let pendingDeckFormatRequest = null;
let deckFormatProgressInterval = null;
let currentDeckClipMap = [];

function setDeckFormatControlsDisabled(disabled) {
    const ids = ['ds-format-slot', 'ds-format-filesystem', 'ds-format-name', 'btn-deck-format-card'];
    ids.forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.disabled = !!disabled;
    });
}

function startDeckFormatProgress(statusEl) {
    if (!statusEl) return () => {};

    if (deckFormatProgressInterval) {
        clearInterval(deckFormatProgressInterval);
        deckFormatProgressInterval = null;
    }

    const startedAt = Date.now();
    const render = () => {
        const elapsed = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        statusEl.innerText = `Formatting card on deck... ${elapsed}s elapsed (this can take up to ~60s).`;
    };

    render();
    deckFormatProgressInterval = setInterval(render, 1000);

    return () => {
        if (deckFormatProgressInterval) {
            clearInterval(deckFormatProgressInterval);
            deckFormatProgressInterval = null;
        }
    };
}

function setDeckSettingSelectOptions(selectId, values = []) {
    const select = document.getElementById(selectId);
    if (!select) return;

    const normalized = [];
    const normalizedLower = new Set();
    values.forEach(value => {
        const clean = String(value || '').trim();
        const key = clean.toLowerCase();
        if (clean && !normalizedLower.has(key)) {
            normalized.push(clean);
            normalizedLower.add(key);
        }
    });

    select.innerHTML = '<option value="">— unchanged —</option>';
    normalized.forEach(value => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = value;
        option.translate = false;
        select.appendChild(option);
    });
}

function applyDeckSettingOptions(options = {}) {
    const fieldMap = {
        'file format': 'ds-file-format',
        'video input': 'ds-video-input',
        'audio input': 'ds-audio-input',
        'audio codec': 'ds-audio-codec',
        'default standard': 'ds-default-standard',
        'audio input channels': 'ds-audio-input-channels',
        'timecode input': 'ds-timecode-input',
        'timecode output': 'ds-timecode-output',
        'audio meters': 'ds-audio-meters',
    };
    Object.entries(fieldMap).forEach(([key, selectId]) => {
        setDeckSettingSelectOptions(selectId, Array.isArray(options[key]) ? options[key] : []);
    });
}

/** The values that the deck reported. Only what differs from them is sent. */
let deckSettingsShown = {};

function collectDeckSettingsValues() {
    const settings = {};
    const fieldMap = {
        'ds-file-format': 'file format',
        'ds-video-input': 'video input',
        'ds-audio-input': 'audio input',
        'ds-audio-codec': 'audio codec',
        'ds-default-standard': 'default standard',
        'ds-audio-input-channels': 'audio input channels',
        'ds-timecode-input': 'timecode input',
        'ds-timecode-output': 'timecode output',
        'ds-timecode-preset': 'timecode preset',
        'ds-audio-meters': 'audio meters',
        'ds-slate-reel': 'reel',
        'ds-scene-id': 'scene id',
        'ds-shot-type': 'shot type',
        'ds-take': 'take',
        'ds-take-scenario': 'take scenario',
        'ds-take-auto-inc': 'take auto inc',
        'ds-good-take': 'good take',
        'ds-environment': 'environment',
        'ds-day-night': 'day night',
        'ds-project-name': 'project name',
        'ds-camera': 'camera',
        'ds-director': 'director',
        'ds-camera-operator': 'camera operator',
    };

    Object.entries(fieldMap).forEach(([elId, key]) => {
        const el = document.getElementById(elId);
        if (!el) return;
        const value = String(el.value || '').trim();
        if (value && value !== (deckSettingsShown[key] || '')) settings[key] = value;
    });
    return settings;
}

// --- Shared Settings Groups API helpers ---
async function _fetchSettingsGroups() {
    const res = await hdFetch('/api/control/settings-groups');
    if (!res.ok) return {};
    const data = await res.json();
    return (data && typeof data.groups === 'object' && data.groups) ? data.groups : {};
}

async function _saveSettingsGroup(name, targets, settings, field_keys) {
    const res = await hdFetch('/api/control/settings-groups', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, targets, settings, field_keys }),
    });
    let data;
    try { data = await res.json(); } catch (_) { data = {}; }
    return { ok: res.ok, data };
}

/**
 * Send settings to decks. The server refuses while one of them records. Then ask, and send again if the answer is yes.
 * `send` gets whether to send anyway. Returns { ok, data }, or null if the answer is no.
 */
async function sendDeckSettings(send) {
    let res = await send(false);
    let data = await res.json().catch(() => ({}));
    if (res.status === 409) {
        if (!await askUser(data.detail, { confirmLabel: 'Send anyway', danger: true })) return null;
        res = await send(true);
        data = await res.json().catch(() => ({}));
    }
    return { ok: res.ok, data };
}

async function _deleteSettingsGroup(name) {
    const res = await hdFetch(`/api/control/settings-groups/${encodeURIComponent(name)}`, { method: 'DELETE' });
    let data;
    try { data = await res.json(); } catch (_) { data = {}; }
    return { ok: res.ok, data };
}

function renderSettingsGroupsTargetHosts(selectedHosts = []) {
    const hostListEl = document.getElementById('sg-target-hosts');
    if (!hostListEl) return;
    hostListEl.innerHTML = '';

    const selected = new Set((selectedHosts || []).map((h) => String(h || '').trim()));
    const entries = configuredDecks();
    if (entries.length === 0) {
        hostListEl.innerHTML = '<span class="text-slate-500 italic">No configured decks.</span>';
        return;
    }

    entries.forEach(([name, host]) => {
        const id = `sg-target-${String(host).replace(/[^a-zA-Z0-9_-]/g, '_')}`;
        const checked = selected.has(String(host)) ? 'checked' : '';
        const row = document.createElement('label');
        row.className = 'inline-flex items-center gap-2';
        row.innerHTML = `
            <input id="${id}" type="checkbox" class="sg-target-host-checkbox h-3.5 w-3.5 rounded border-slate-700 bg-slate-900" value="${escHtml(String(host))}" ${checked} onchange="onSettingsGroupsTargetSelectionChanged()">
            <span class="truncate" translate="no">${escHtml(String(name))} <span class="text-slate-500">(${escHtml(String(host))})</span></span>
        `;
        hostListEl.appendChild(row);
    });
}

function selectedSettingsGroupsTargets() {
    return Array.from(document.querySelectorAll('.sg-target-host-checkbox:checked')).map((el) => String(el.value || '').trim()).filter(Boolean);
}

function setSettingsGroupsTargetsAll(selectAll) {
    document.querySelectorAll('.sg-target-host-checkbox').forEach((el) => {
        el.checked = !!selectAll;
    });
}

function renderSettingsGroupsScopeFields(selectedKeys = []) {
    const root = document.getElementById('sg-scope-fields');
    if (!root) return;
    const selected = new Set((selectedKeys.length ? selectedKeys : DECK_SETTINGS_SCOPE_OPTIONS.map((i) => i.key)).map((k) => String(k || '').trim().toLowerCase()));
    root.innerHTML = '';

    DECK_SETTINGS_SCOPE_OPTIONS.forEach((item) => {
        const checkboxId = `sg-scope-${item.key.replace(/[^a-zA-Z0-9_-]/g, '_')}`;
        const checked = selected.has(item.key.toLowerCase()) ? 'checked' : '';
        const row = document.createElement('label');
        row.className = 'inline-flex items-center gap-2';
        row.innerHTML = `
            <input id="${checkboxId}" type="checkbox" class="sg-scope-field-checkbox h-3.5 w-3.5 rounded border-slate-700 bg-slate-900" value="${escHtml(item.key)}" ${checked}>
            <span>${escHtml(item.label)}</span>
        `;
        root.appendChild(row);
    });
}

function selectedSettingsGroupsScopeKeys() {
    return Array.from(document.querySelectorAll('.sg-scope-field-checkbox:checked')).map((el) => String(el.value || '').trim().toLowerCase()).filter(Boolean);
}

function setSettingsGroupsScopeAll(selectAll) {
    document.querySelectorAll('.sg-scope-field-checkbox').forEach((el) => {
        el.checked = !!selectAll;
    });
}

function renderSettingsGroupsFieldEditor(settings = {}, optionSuggestions = {}, sourceLabel = '') {
    const container = document.getElementById('sg-settings-fields');
    if (!container) return;

    const fieldDefs = [
        { id: 'sg-file-format', key: 'file format', label: 'File format', type: 'text', placeholder: 'H.264High' },
        { id: 'sg-video-input', key: 'video input', label: 'Video input', type: 'text', placeholder: 'SDI' },
        { id: 'sg-audio-input', key: 'audio input', label: 'Audio input', type: 'text', placeholder: 'embedded' },
        { id: 'sg-audio-codec', key: 'audio codec', label: 'Audio codec', type: 'text', placeholder: 'AAC' },
        { id: 'sg-default-standard', key: 'default standard', label: 'Default standard', type: 'text', placeholder: '1080p50' },
        { id: 'sg-audio-input-channels', key: 'audio input channels', label: 'Audio channels', type: 'text', placeholder: '2' },
        { id: 'sg-timecode-input', key: 'timecode input', label: 'Timecode input', type: 'text', placeholder: 'preset' },
        { id: 'sg-timecode-output', key: 'timecode output', label: 'Timecode output', type: 'text', placeholder: 'embedded' },
        { id: 'sg-timecode-preset', key: 'timecode preset', label: 'Timecode preset', type: 'text', placeholder: '00:00:00:00' },
        {
            id: 'sg-audio-meters',
            key: 'audio meters',
            label: 'Audio meters',
            type: 'text',
            placeholder: 'VU (-18dBFS)',
            suggestions: ['VU (-18dBFS)', 'VU (-20dBFS)', 'PPM (-18dBFS)', 'PPM (-20dBFS)'],
        },
        { id: 'sg-reel', key: 'reel', label: 'Reel', type: 'text', placeholder: '1' },
        { id: 'sg-scene-id', key: 'scene id', label: 'Scene ID', type: 'text', placeholder: '12A' },
        { id: 'sg-shot-type', key: 'shot type', label: 'Shot type', type: 'text', placeholder: 'WS' },
        { id: 'sg-take', key: 'take', label: 'Take', type: 'text', placeholder: '1' },
        { id: 'sg-take-scenario', key: 'take scenario', label: 'Take scenario', type: 'text', placeholder: 'PU' },
        { id: 'sg-take-auto-inc', key: 'take auto inc', label: 'Take auto inc', type: 'text', placeholder: 'true' },
        { id: 'sg-good-take', key: 'good take', label: 'Good take', type: 'text', placeholder: 'false' },
        { id: 'sg-environment', key: 'environment', label: 'Environment', type: 'text', placeholder: 'interior' },
        { id: 'sg-day-night', key: 'day night', label: 'Day/Night', type: 'text', placeholder: 'day' },
        { id: 'sg-project-name', key: 'project name', label: 'Project name', type: 'text', placeholder: 'Production name' },
        { id: 'sg-camera', key: 'camera', label: 'Camera', type: 'text', placeholder: 'A' },
        { id: 'sg-director', key: 'director', label: 'Director', type: 'text', placeholder: 'Director name' },
        { id: 'sg-camera-operator', key: 'camera operator', label: 'Camera operator', type: 'text', placeholder: 'Operator name' },
    ];

    container.innerHTML = `
        ${sourceLabel ? `<div class="mb-2 text-xs text-slate-500">Suggestions from ${escHtml(sourceLabel)}</div>` : ''}
        <div class="grid grid-cols-2 gap-2">${fieldDefs.map((field) => {
        const dynamicSuggestions = Array.isArray(optionSuggestions[field.key]) ? optionSuggestions[field.key] : [];
        const mergedSuggestions = [...new Set([...(field.suggestions || []), ...dynamicSuggestions].map((value) => String(value || '').trim()).filter(Boolean))];
        const datalistId = mergedSuggestions.length ? `${field.id}-options` : '';
        const listAttr = datalistId ? ` list="${datalistId}"` : '';
        const datalistHtml = datalistId
            ? `<datalist id="${datalistId}">${mergedSuggestions.map((option) => `<option value="${escHtml(option)}"></option>`).join('')}</datalist>`
            : '';
        return `
        <label class="text-xs text-slate-400 space-y-1">
            <span class="block">${escHtml(field.label)}</span>
            <input id="${field.id}" type="${field.type}"${listAttr} value="${escHtml(String(settings[field.key] || ''))}" placeholder="${escHtml(field.placeholder)}" class="ec-input">
            ${datalistHtml}
        </label>
    `;
    }).join('')}</div>`;
}

function collectSettingsGroupsFieldSettings() {
    const fieldMap = {
        'sg-file-format': 'file format',
        'sg-video-input': 'video input',
        'sg-audio-input': 'audio input',
        'sg-audio-codec': 'audio codec',
        'sg-default-standard': 'default standard',
        'sg-audio-input-channels': 'audio input channels',
        'sg-timecode-input': 'timecode input',
        'sg-timecode-output': 'timecode output',
        'sg-timecode-preset': 'timecode preset',
        'sg-audio-meters': 'audio meters',
        'sg-reel': 'reel',
        'sg-scene-id': 'scene id',
        'sg-shot-type': 'shot type',
        'sg-take': 'take',
        'sg-take-scenario': 'take scenario',
        'sg-take-auto-inc': 'take auto inc',
        'sg-good-take': 'good take',
        'sg-environment': 'environment',
        'sg-day-night': 'day night',
        'sg-project-name': 'project name',
        'sg-camera': 'camera',
        'sg-director': 'director',
        'sg-camera-operator': 'camera operator',
    };

    const settings = {};
    Object.entries(fieldMap).forEach(([id, key]) => {
        const el = document.getElementById(id);
        if (!el) return;
        const value = String(el.value || '').trim();
        if (value) settings[key] = value;
    });
    return settings;
}

function filterSettingsGroupsDraftByScope(settings) {
    const scope = new Set(selectedSettingsGroupsScopeKeys());
    if (scope.size === 0) return {};
    const filtered = {};
    Object.entries(settings || {}).forEach(([key, value]) => {
        if (scope.has(String(key || '').trim().toLowerCase())) filtered[key] = value;
    });
    return filtered;
}

function renderSettingsGroupsSelect() {
    const select = document.getElementById('sg-group-select');
    if (!select) return;
    const current = select.value;
    select.innerHTML = '<option value="">Select group...</option>';
    Object.keys(deckSettingsGroupsCache).sort((a, b) => a.localeCompare(b)).forEach((name) => {
        const option = document.createElement('option');
        option.value = name;
        option.textContent = name;
        option.translate = false;
        select.appendChild(option);
    });
    if (current && deckSettingsGroupsCache[current]) select.value = current;
}

async function loadSettingsGroupsModalGroups() {
    try {
        deckSettingsGroupsCache = await _fetchSettingsGroups();
    } catch (_) {
        deckSettingsGroupsCache = {};
    }
    renderSettingsGroupsSelect();
}

function onSettingsGroupsGroupSelected() {
    const select = document.getElementById('sg-group-select');
    const name = String(select?.value || '').trim();
    const statusEl = document.getElementById('settings-groups-status');
    if (!name || !deckSettingsGroupsCache[name]) return;

    const group = deckSettingsGroupsCache[name] || {};
    const nameEl = document.getElementById('sg-group-name');
    if (nameEl) nameEl.value = name;
    renderSettingsGroupsFieldEditor(group.settings || {});

    renderSettingsGroupsTargetHosts(Array.isArray(group.targets) ? group.targets : []);
    renderSettingsGroupsScopeFields(Array.isArray(group.field_keys) ? group.field_keys : []);
    void refreshSettingsGroupsOptionSuggestions(group.settings || {});

    if (statusEl) statusEl.innerText = `Loaded group '${name}' with ${Array.isArray(group.targets) ? group.targets.length : 0} decks.`;
}

async function openSettingsGroupsModal() {
    settingsGroupsLastFocusedElement = document.activeElement;
    const modal = document.getElementById('settings-groups-modal');
    const closeBtn = modal ? modal.querySelector('button[aria-label="Close settings groups"]') : null;
    const statusEl = document.getElementById('settings-groups-status');
    const nameEl = document.getElementById('sg-group-name');

    if (!modal) return;
    modal.classList.remove('hidden');
    document.body.classList.add('overflow-hidden');
    if (closeBtn) closeBtn.focus();

    if (statusEl) statusEl.innerText = '';
    if (nameEl) nameEl.value = '';
    renderSettingsGroupsFieldEditor({});

    renderSettingsGroupsTargetHosts();
    renderSettingsGroupsScopeFields();
    await refreshSettingsGroupsOptionSuggestions({});
    await loadSettingsGroupsModalGroups();
}

function closeSettingsGroupsModal() {
    const modal = document.getElementById('settings-groups-modal');
    if (modal) modal.classList.add('hidden');
    document.body.classList.remove('overflow-hidden');
    if (settingsGroupsLastFocusedElement && typeof settingsGroupsLastFocusedElement.focus === 'function') {
        settingsGroupsLastFocusedElement.focus();
    }
    settingsGroupsLastFocusedElement = null;
}

async function saveSettingsGroupsGroup() {
    const statusEl = document.getElementById('settings-groups-status');
    const name = String(document.getElementById('sg-group-name')?.value || '').trim();
    const targets = selectedSettingsGroupsTargets();
    const scopeKeys = selectedSettingsGroupsScopeKeys();

    if (!name) {
        if (statusEl) statusEl.innerText = 'Enter a group name first.';
        return;
    }
    if (targets.length === 0) {
        if (statusEl) statusEl.innerText = 'Select at least one deck.';
        return;
    }
    if (scopeKeys.length === 0) {
        if (statusEl) statusEl.innerText = 'Choose at least one setting to include.';
        return;
    }

    const settingsDraft = collectSettingsGroupsFieldSettings();
    const scopedSettings = filterSettingsGroupsDraftByScope(settingsDraft);
    if (Object.keys(scopedSettings).length === 0) {
        if (statusEl) statusEl.innerText = 'Enter a value for at least one of the chosen settings.';
        return;
    }

    try {
        const { ok, data } = await _saveSettingsGroup(name, targets, scopedSettings, scopeKeys);
        if (!ok) {
            if (statusEl) statusEl.innerText = `Save failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        await loadSettingsGroupsModalGroups();
        const select = document.getElementById('sg-group-select');
        if (select) select.value = name;
        onSettingsGroupsGroupSelected();
        if (statusEl) statusEl.innerText = `Saved group '${name}'.`;
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Save failed: The server cannot be reached.';
    }
}

async function applySettingsGroupsGroup() {
    const statusEl = document.getElementById('settings-groups-status');
    const name = String(document.getElementById('sg-group-select')?.value || '').trim();
    if (!name) {
        if (statusEl) statusEl.innerText = 'Select a group to apply.';
        return;
    }
    try {
        const answer = await sendDeckSettings(force =>
            hdFetch(`/api/control/settings-groups/${encodeURIComponent(name)}/apply?force=${force}`, { method: 'POST' }));
        if (!answer) return;
        const { ok, data } = answer;
        if (!ok) {
            if (statusEl) statusEl.innerText = `Apply failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        const results = Array.isArray(data.results) ? data.results : [];
        const successCount = results.filter((r) => r && r.success).length;
        if (statusEl) statusEl.innerText = describeAppliedSettings(`Applied '${name}' to ${successCount}/${results.length} decks.`, results);
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Apply failed: The server cannot be reached.';
    }
}

async function deleteSettingsGroupsGroup() {
    const statusEl = document.getElementById('settings-groups-status');
    const select = document.getElementById('sg-group-select');
    const name = String(select?.value || '').trim();
    if (!name) {
        if (statusEl) statusEl.innerText = 'Select a group to delete.';
        return;
    }
    if (!await askUser(`Delete the settings group "${name}"?`, { confirmLabel: 'Delete', danger: true })) return;

    try {
        const { ok, data } = await _deleteSettingsGroup(name);
        if (!ok) {
            if (statusEl) statusEl.innerText = `Delete failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        await loadSettingsGroupsModalGroups();
        renderSettingsGroupsTargetHosts();
        renderSettingsGroupsScopeFields();
        const nameEl = document.getElementById('sg-group-name');
        if (nameEl) nameEl.value = '';
        renderSettingsGroupsFieldEditor({});
        if (statusEl) statusEl.innerText = `Deleted group '${name}'.`;
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Delete failed: The server cannot be reached.';
    }
}

async function applySettingsGroupsDraftToSelected() {
    const statusEl = document.getElementById('settings-groups-status');
    const targets = selectedSettingsGroupsTargets();
    if (targets.length === 0) {
        if (statusEl) statusEl.innerText = 'Select at least one deck.';
        return;
    }

    const settingsDraft = collectSettingsGroupsFieldSettings();
    const scopedSettings = filterSettingsGroupsDraftByScope(settingsDraft);
    if (Object.keys(scopedSettings).length === 0) {
        if (statusEl) statusEl.innerText = 'Enter a value for at least one of the chosen settings.';
        return;
    }

    try {
        const answer = await sendDeckSettings(force => hdFetch('/api/control/apply-settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ targets, settings: scopedSettings, force }),
        }));
        if (!answer) return;
        const { ok, data } = answer;
        if (!ok) {
            if (statusEl) statusEl.innerText = `Apply failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        const successCount = Number(data.success_count || 0);
        if (statusEl) statusEl.innerText = describeAppliedSettings(`Sent to ${successCount}/${targets.length} decks.`, data.results || []);
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Apply failed: The server cannot be reached.';
    }
}

function setDeckSettingsInputValue(inputId, value) {
    const el = document.getElementById(inputId);
    if (!el) return;
    el.value = (value ?? '').toString();
}

async function loadDeckFormatSlotOptions(host) {
    const slotSelect = document.getElementById('ds-format-slot');
    if (!slotSelect) return;

    const previous = slotSelect.value || '1';
    slotSelect.innerHTML = '';
    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(host)}/slots`);
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        const slots = Array.isArray(data.slots) && data.slots.length > 0 ? data.slots : ['1'];
        slots.forEach((slot) => {
            const option = document.createElement('option');
            option.value = String(slot);
            option.textContent = String(slot);
            slotSelect.appendChild(option);
        });
        slotSelect.value = slots.includes(previous) ? previous : String(slots[0]);
    } catch (_) {
        ['1', '2'].forEach((slot) => {
            const option = document.createElement('option');
            option.value = slot;
            option.textContent = slot;
            slotSelect.appendChild(option);
        });
        slotSelect.value = previous || '1';
    }
}

function formatDeckCard() {
    if (!activeDeckSettingsHost) return;
    const slotEl = document.getElementById('ds-format-slot');
    const fsEl = document.getElementById('ds-format-filesystem');
    const nameEl = document.getElementById('ds-format-name');
    const statusEl = document.getElementById('deck-format-status');
    if (!slotEl || !fsEl || !statusEl) return;

    const slotId = (slotEl.value || '1').trim() || '1';
    const filesystem = (fsEl.value || 'exFAT').trim() || 'exFAT';
    const volumeName = (nameEl?.value || '').trim();

    pendingDeckFormatRequest = {
        host: activeDeckSettingsHost,
        slotId,
        filesystem,
        volumeName,
    };

    const summaryEl = document.getElementById('deck-format-confirm-summary');
    if (summaryEl) {
        const namePart = volumeName ? `, volume name '${volumeName}'` : '';
        summaryEl.innerText = `Format slot ${slotId} as ${filesystem}${namePart}.`;
    }

    const checkbox = document.getElementById('deck-format-confirm-checkbox');
    const confirmBtn = document.getElementById('btn-confirm-deck-format');
    if (checkbox) checkbox.checked = false;
    if (confirmBtn) {
        confirmBtn.disabled = true;
    }

    if (checkbox && !checkbox.dataset.bound) {
        checkbox.addEventListener('change', () => {
            const btn = document.getElementById('btn-confirm-deck-format');
            if (!btn) return;
            btn.disabled = !checkbox.checked;
        });
        checkbox.dataset.bound = 'true';
    }

    const modal = document.getElementById('deck-format-confirm-modal');
    modal?.classList.remove('hidden');
    showUncopiedRecordings(pendingDeckFormatRequest);
}

/** Warn before a format when the card holds recordings that have not been copied. */
async function showUncopiedRecordings(request) {
    const el = document.getElementById('deck-format-confirm-copied');
    el.innerText = 'Checking if the recordings have been copied…';
    let message = 'Could not check if the recordings on this card have been copied.';
    try {
        const path = `/api/control/${encodeURIComponent(request.host)}/recordings?slot_id=${encodeURIComponent(request.slotId)}`;
        const res = await hdFetch(path);
        if (res.ok) {
            const missing = (await res.json()).recordings.filter(item => item.transfer_status !== 'completed');
            message = missing.length > 0 ? `Not copied from this card yet: ${missing.map(item => item.name).join(', ')}` : '';
        }
    } catch (_) { /* The message says that it could not be checked. */ }
    if (pendingDeckFormatRequest === request) el.innerText = message;
}

function closeDeckFormatConfirmDialog() {
    const modal = document.getElementById('deck-format-confirm-modal');
    if (modal) modal.classList.add('hidden');
}

async function confirmDeckFormatAction() {
    if (!pendingDeckFormatRequest) return;

    const statusEl = document.getElementById('deck-format-status');
    const btn = document.getElementById('btn-deck-format-card');
    const confirmBtn = document.getElementById('btn-confirm-deck-format');
    const { host, slotId, filesystem, volumeName } = pendingDeckFormatRequest;

    closeDeckFormatConfirmDialog();

    const stopProgress = startDeckFormatProgress(statusEl);
    setDeckFormatControlsDisabled(true);
    if (btn) {
        btn.disabled = true;
        btn.innerText = 'Formatting…';
    }
    if (confirmBtn) confirmBtn.disabled = true;

    pendingDeckFormatRequest = null;

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(host)}/format-card`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                slot_id: slotId,
                filesystem,
                volume_name: volumeName,
                confirm_text: 'FORMAT',
            }),
        });

        let data;
        try { data = await res.json(); } catch (_) { data = {}; }

        if (!res.ok) {
            const detail = typeof data.detail === 'string'
                ? data.detail
                : (data.detail?.message || 'Unknown error');
            let suffix = '';
            if (data.detail && typeof data.detail === 'object') {
                const [first] = data.detail.confirm_attempts || data.detail.prepare_attempts || [];
                if (first) {
                    suffix = ` First response: ${String(first.response || '').slice(0, 120)}`;
                }
            }
            if (statusEl) statusEl.innerText = `Format failed: ${detail}${suffix}`;
            return;
        }

        if (statusEl) {
            const confirmResponse = String(data.response || '').trim();
            const responseSuffix = confirmResponse ? ` Response: ${confirmResponse}` : '';
            statusEl.innerText = `Format completed for slot ${slotId} (${filesystem}).${responseSuffix}`;
        }
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Format failed: The server cannot be reached.';
    } finally {
        stopProgress();
        setDeckFormatControlsDisabled(false);
        if (btn) {
            btn.disabled = false;
            btn.innerText = 'Format card';
        }
        if (confirmBtn) confirmBtn.disabled = false;
    }
}

function formatBytes(bytes) {
    const size = Number(bytes || 0);
    if (!Number.isFinite(size) || size <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let idx = 0;
    let value = size;
    while (value >= 1024 && idx < units.length - 1) {
        value /= 1024;
        idx += 1;
    }
    return `${value.toFixed(value >= 100 || idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function formatDeckModified(value) {
    const raw = String(value || '').trim();
    if (!raw || !/^\d{14}$/.test(raw)) return raw;
    return `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)} ${raw.slice(8, 10)}:${raw.slice(10, 12)}:${raw.slice(12, 14)}`;
}

// A card with less room than this is about to run full.
const LOW_RECORDING_SECONDS = 15 * 60;

function formatHoursMinutes(seconds) {
    const minutes = Math.floor(seconds / 60);
    return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function formatEtaSeconds(value) {
    const seconds = Number.parseInt(value, 10);
    if (!Number.isFinite(seconds) || seconds < 0) return '';
    if (seconds < 60) return `${seconds}s`;
    const minutes = Math.floor(seconds / 60);
    const rem = seconds % 60;
    return `${minutes}m ${rem}s`;
}

async function loadDeckRecordingsList() {
    if (!activeDeckRecordingsHost) return;
    const listEl = document.getElementById('deck-recordings-list');
    const statusEl = document.getElementById('deck-recordings-status');
    const slotEl = document.getElementById('drm-slot');
    const loadBtn = document.getElementById('btn-drm-refresh');
    if (!listEl || !statusEl || !slotEl || !loadBtn) return;

    const slotId = (slotEl.value || '1').trim() || '1';
    loadBtn.disabled = true;
    loadBtn.innerText = 'Loading…';
    listEl.innerHTML = '<div class="text-xs text-slate-500 px-2 py-2">Loading recordings…</div>';
    statusEl.innerText = '';

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/recordings?slot_id=${encodeURIComponent(slotId)}`);
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }

        if (!res.ok) {
            statusEl.innerText = `Could not load recordings: ${data.detail || 'Unknown error'}`;
            listEl.innerHTML = '<div class="text-xs text-rose-400 px-2 py-2">Failed to load recordings.</div>';
            return;
        }

        const recordings = Array.isArray(data.recordings) ? data.recordings : [];
        if (recordings.length === 0) {
            listEl.innerHTML = '<div class="text-xs text-slate-500 px-2 py-2">No recordings found in this slot.</div>';
            statusEl.innerText = 'No recordings to copy.';
            return;
        }

        listEl.innerHTML = '';
        recordings.forEach((item) => {
            const row = document.createElement('div');
            row.className = 'grid grid-cols-2 sm:grid-cols-14 gap-2 items-center px-2 py-2 border-b border-slate-800 last:border-b-0 text-xs';

            const name = String(item.name || '');
            const size = formatBytes(item.size || 0);
            const modified = formatDeckModified(item.modified || '');
            const transferStatus = String(item.transfer_status || 'not_transferred');

            const nameEl = document.createElement('div');
            nameEl.className = 'sm:col-span-5 text-slate-200 truncate';
            nameEl.title = name;
            nameEl.textContent = name;
            nameEl.translate = false;

            const metaEl = document.createElement('div');
            metaEl.className = 'text-right sm:col-span-2 sm:text-left text-slate-500 truncate';
            metaEl.title = modified ? `${size} · ${modified}` : size;
            metaEl.textContent = modified ? `${size} · ${modified}` : size;

            const statusEl = document.createElement('div');
            statusEl.className = 'sm:col-span-3 flex items-center gap-1.5';
            if (transferStatus === 'completed') {
                statusEl.innerHTML = '<span class="inline-flex items-center gap-1 text-xs text-emerald-400"><svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"></path></svg>Copied</span>';
            } else if (transferStatus === 'in_progress') {
                statusEl.innerHTML = '<span class="inline-flex items-center gap-1 text-xs text-amber-400"><span class="w-1.5 h-1.5 bg-amber-400 rounded-full animate-pulse"></span>Copying</span>';
            } else if (transferStatus === 'failed') {
                statusEl.innerHTML = '<span class="inline-flex items-center gap-1 text-xs text-rose-400"><svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path></svg>Failed</span>';
            }

            const btnWrap = document.createElement('div');
            btnWrap.className = 'sm:col-span-4 flex justify-end whitespace-nowrap';

            const clipId = findDeckClipIdByName(name);

            const pickBtn = document.createElement('button');
            pickBtn.type = 'button';
            pickBtn.className = 'ec-btn ec-btn--sm mr-1';
            pickBtn.textContent = 'Use';
            pickBtn.addEventListener('click', () => selectClipForPlayback(name, clipId));

            const btn = document.createElement('button');
            btn.type = 'button';
            if (transferStatus === 'completed') {
                btn.className = 'ec-btn ec-btn--sm';
                btn.textContent = 'Copy again';
                btn.addEventListener('click', () => transferDeckRecording(name));
            } else if (transferStatus === 'in_progress') {
                btn.className = 'ec-btn ec-btn--sm text-amber-300';
                btn.textContent = 'Active';
                btn.disabled = true;
            } else {
                btn.className = 'ec-btn ec-btn--soft ec-btn--sm';
                btn.textContent = 'Copy';
                btn.addEventListener('click', () => transferDeckRecording(name));
            }
            btnWrap.appendChild(pickBtn);
            btnWrap.appendChild(btn);

            row.appendChild(nameEl);
            row.appendChild(metaEl);
            row.appendChild(statusEl);
            row.appendChild(btnWrap);
            listEl.appendChild(row);
        });

        const transferredCount = recordings.filter(r => r.transfer_status === 'completed').length;
        const inProgressCount = recordings.filter(r => r.transfer_status === 'in_progress').length;
        let statusParts = [`${recordings.length} recordings in slot ${slotId}`];
        if (transferredCount > 0) statusParts.push(`${transferredCount} copied`);
        if (inProgressCount > 0) statusParts.push(`${inProgressCount} active`);
        statusEl.innerText = statusParts.map(translateText).join(' · ');
    } catch (_) {
        listEl.innerHTML = '<div class="text-xs text-rose-400 px-2 py-2">The server cannot be reached.</div>';
        statusEl.innerText = 'Failed to load recordings.';
    } finally {
        loadBtn.disabled = false;
        loadBtn.innerText = 'Refresh';
    }
}

async function transferDeckRecording(remoteFilename) {
    if (!activeDeckRecordingsHost) return;
    const statusEl = document.getElementById('deck-recordings-status');
    const slotEl = document.getElementById('drm-slot');
    const slotId = (slotEl?.value || '1').trim() || '1';

    let resolvedLocalFilename = remoteFilename;
    try {
        const previewRes = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/transfer-preview`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ slot_id: slotId, remote_filename: remoteFilename }),
        });
        if (previewRes.ok) {
            const previewData = await previewRes.json();
            resolvedLocalFilename = String(previewData.resolved_local_filename || remoteFilename);
        }
    } catch (_) {
        // Non-fatal: transfer endpoint will still resolve safely server-side.
    }

    if (statusEl) statusEl.innerText = `Copying ${remoteFilename} as ${resolvedLocalFilename}...`;
    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/transfer-recording`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ slot_id: slotId, remote_filename: remoteFilename, local_filename: resolvedLocalFilename }),
        });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }

        if (!res.ok) {
            if (statusEl) statusEl.innerText = `Copy failed: ${data.detail || 'Unknown error'}`;
            return;
        }

        await loadDeckRecordingsList();
        if (statusEl) statusEl.innerText = `Copied as ${data.local_filename || remoteFilename}.`;
        updateDashboardMetrics();
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Copy failed: The server cannot be reached.';
    }
}

function findDeckClipIdByName(filename) {
    const target = String(filename || '').trim().toLowerCase();
    if (!target) return '';
    const match = currentDeckClipMap.find((clip) => String(clip.name || '').trim().toLowerCase() === target);
    return match ? String(match.id || '') : '';
}

function onDeckClipSelectionChanged() {
    const selectEl = document.getElementById('drm-clip-select');
    const clipIdEl = document.getElementById('drm-clip-id');
    if (!selectEl || !clipIdEl) return;
    clipIdEl.value = String(selectEl.value || '').trim();
}

function selectClipForPlayback(filename, clipId = '') {
    const resolvedClipId = String(clipId || findDeckClipIdByName(filename) || '').trim();
    const clipIdEl = document.getElementById('drm-clip-id');
    const clipSelectEl = document.getElementById('drm-clip-select');
    const statusEl = document.getElementById('drm-playback-status');

    if (clipIdEl) clipIdEl.value = resolvedClipId;
    if (clipSelectEl && resolvedClipId) clipSelectEl.value = resolvedClipId;

    if (statusEl) {
        if (resolvedClipId) statusEl.innerText = `Selected clip ${resolvedClipId} (${filename}).`;
        else statusEl.innerText = `Could not map ${filename} to a clip id. Enter the clip ID yourself.`;
    }
}

async function loadDeckClipOptions() {
    if (!activeDeckRecordingsHost) return;
    const slotEl = document.getElementById('drm-slot');
    const clipSelectEl = document.getElementById('drm-clip-select');
    const playbackStatusEl = document.getElementById('drm-playback-status');
    const clipIdEl = document.getElementById('drm-clip-id');
    if (!clipSelectEl) return;

    const slotId = (slotEl?.value || '1').trim() || '1';
    const previous = String(clipSelectEl.value || clipIdEl?.value || '').trim();

    clipSelectEl.innerHTML = '<option value="">Select a clip from list...</option>';
    currentDeckClipMap = [];

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/clips?slot_id=${encodeURIComponent(slotId)}`);
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }

        if (!res.ok) {
            if (playbackStatusEl) playbackStatusEl.innerText = `Could not load clips: ${data.detail || 'Unknown error'}`;
            return;
        }

        const clips = Array.isArray(data.clips) ? data.clips : [];
        currentDeckClipMap = clips.map((clip) => ({
            id: String(clip.id || ''),
            name: String(clip.name || ''),
            label: String(clip.label || clip.name || clip.id || ''),
        })).filter((clip) => clip.id);

        currentDeckClipMap.forEach((clip) => {
            const option = document.createElement('option');
            option.value = clip.id;
            option.textContent = `${clip.id}: ${clip.label || clip.name || `clip ${clip.id}`}`;
            clipSelectEl.appendChild(option);
        });

        if (previous && currentDeckClipMap.some((clip) => clip.id === previous)) {
            clipSelectEl.value = previous;
        }

        if (playbackStatusEl) {
            playbackStatusEl.innerText = `${currentDeckClipMap.length} clips on the deck.`;
        }
    } catch (_) {
        if (playbackStatusEl) playbackStatusEl.innerText = 'The server cannot be reached.';
    }
}

async function uploadDeckPlaybackFile() {
    if (!activeDeckRecordingsHost) return;
    const fileInput = document.getElementById('drm-upload-file');
    const statusEl = document.getElementById('drm-upload-status');
    const progressWrap = document.getElementById('drm-upload-progress-wrap');
    const progressBar = document.getElementById('drm-upload-progress-bar');
    const progressText = document.getElementById('drm-upload-progress-text');
    const slotEl = document.getElementById('drm-slot');
    const btn = document.getElementById('btn-drm-upload');
    const file = fileInput?.files && fileInput.files[0];
    if (!file) {
        if (statusEl) statusEl.innerText = 'Select a media file first.';
        return;
    }

    const slotId = (slotEl?.value || '1').trim() || '1';
    const form = new FormData();
    form.append('file', file);

    if (btn) {
        btn.disabled = true;
        btn.innerText = 'Uploading…';
    }
    if (progressWrap) progressWrap.classList.remove('hidden');
    if (progressBar) progressBar.style.width = '0%';
    if (progressText) progressText.innerText = '0%';
    if (statusEl) statusEl.innerText = `Uploading ${file.name} to slot ${slotId}...`;

    try {
        const data = await new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            xhr.withCredentials = true;
            xhr.open('POST', hdApiUrl(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/upload-playback?slot_id=${encodeURIComponent(slotId)}`));

            xhr.upload.onprogress = (event) => {
                if (!event.lengthComputable) return;
                const pct = Math.max(0, Math.min(100, Math.round((event.loaded / Math.max(event.total, 1)) * 100)));
                if (progressBar) progressBar.style.width = `${pct}%`;
                if (progressText) progressText.innerText = `${pct}%`;
            };

            xhr.onerror = () => reject(new Error('network'));
            xhr.onload = () => {
                let parsed = {};
                try {
                    parsed = xhr.responseText ? JSON.parse(xhr.responseText) : {};
                } catch (_) {
                    parsed = {};
                }
                if (xhr.status < 200 || xhr.status >= 300) {
                    reject(new Error(parsed.detail || 'Unknown error'));
                    return;
                }
                resolve(parsed);
            };

            xhr.send(form);
        });

        if (progressBar) progressBar.style.width = '100%';
        if (progressText) progressText.innerText = '100%';
        if (statusEl) statusEl.innerText = `Uploaded ${data.filename || file.name} (${formatBytes(data.size || file.size)}).`;
        await loadDeckRecordingsList();
    } catch (err) {
        const message = (err && err.message) ? err.message : 'The server cannot be reached.';
        if (statusEl) statusEl.innerText = `Upload failed: ${message}`;
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerText = 'Upload';
        }
    }
}

async function cueDeckPlayback() {
    if (!activeDeckRecordingsHost) return;
    const clipEl = document.getElementById('drm-clip-id');
    const statusEl = document.getElementById('drm-playback-status');
    const clipId = String(clipEl?.value || '').trim();
    if (!clipId) {
        if (statusEl) statusEl.innerText = 'Clip ID is required to cue playback.';
        return;
    }

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/cue`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ clip_id: clipId }),
        });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            if (statusEl) statusEl.innerText = `Cue failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        if (statusEl) statusEl.innerText = `Cued clip ${clipId}.`;
        updateDashboardMetrics();
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Cue failed: The server cannot be reached.';
    }
}

async function playDeckNow() {
    if (!activeDeckRecordingsHost) return;
    const statusEl = document.getElementById('drm-playback-status');
    const clipIdEl = document.getElementById('drm-clip-id');
    const clipId = String(clipIdEl?.value || '').trim();
    try {
        const body = clipId ? JSON.stringify({ clip_id: clipId }) : undefined;
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/play`, {
            method: 'POST',
            headers: body ? { 'Content-Type': 'application/json' } : undefined,
            body,
        });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            if (statusEl) statusEl.innerText = `Play failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        if (statusEl) statusEl.innerText = 'Playback started.';
        updateDashboardMetrics();
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Play failed: The server cannot be reached.';
    }
}

async function playDeckNowFromCard(host) {
    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(host)}/play`, { method: 'POST' });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            showToast(`Play failed on ${host}: ${data.detail || 'Unknown error'}`, 'error');
            return;
        }
        updateDashboardMetrics();
    } catch (_) {
        showToast(`Play failed on ${host}: The server cannot be reached.`, 'error');
    }
}

async function scheduleDeckPlayback() {
    if (!activeDeckRecordingsHost) return;
    const clipEl = document.getElementById('drm-clip-id');
    const playAtEl = document.getElementById('drm-play-at');
    const statusEl = document.getElementById('drm-playback-status');

    const playAtLocal = String(playAtEl?.value || '').trim();
    if (!playAtLocal) {
        if (statusEl) statusEl.innerText = 'Choose a start time first.';
        return;
    }
    const playAtIso = new Date(playAtLocal).toISOString();
    const clipId = String(clipEl?.value || '').trim();

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/play-schedule`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ play_at: playAtIso, clip_id: clipId }),
        });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            if (statusEl) statusEl.innerText = `Schedule failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        if (statusEl) statusEl.innerText = `Scheduled playback at ${new Date(playAtIso).toLocaleString()}.`;
        updateDashboardMetrics();
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Schedule failed: The server cannot be reached.';
    }
}

async function cancelDeckPlaybackSchedule() {
    if (!activeDeckRecordingsHost) return;
    const statusEl = document.getElementById('drm-playback-status');
    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/play-schedule`, { method: 'DELETE' });
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        if (!res.ok) {
            if (statusEl) statusEl.innerText = `Cancel failed: ${data.detail || 'Unknown error'}`;
            return;
        }
        if (statusEl) statusEl.innerText = 'Scheduled playback cancelled.';
        updateDashboardMetrics();
    } catch (_) {
        if (statusEl) statusEl.innerText = 'Cancel failed: The server cannot be reached.';
    }
}

async function loadDeckSlotOptions() {
    if (!activeDeckRecordingsHost) return;
    const slotSelect = document.getElementById('drm-slot');
    const statusEl = document.getElementById('deck-recordings-status');
    if (!slotSelect) return;

    const previous = slotSelect.value || '1';
    slotSelect.innerHTML = '';
    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckRecordingsHost)}/slots`);
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }
        const slots = Array.isArray(data.slots) && data.slots.length > 0 ? data.slots : ['1'];
        slots.forEach((slot) => {
            const option = document.createElement('option');
            option.value = String(slot);
            option.textContent = String(slot);
            slotSelect.appendChild(option);
        });
        slotSelect.value = slots.includes(previous) ? previous : String(slots[0]);
    } catch (_) {
        ['1', '2'].forEach((slot) => {
            const option = document.createElement('option');
            option.value = slot;
            option.textContent = slot;
            slotSelect.appendChild(option);
        });
        slotSelect.value = previous || '1';
        if (statusEl) statusEl.innerText = 'Could not query slot list from deck. Using fallback slots.';
    }
}

async function openDeckRecordings(host, name) {
    activeDeckRecordingsHost = host;
    deckRecordingsLastFocusedElement = document.activeElement;

    const modal = document.getElementById('deck-recordings-modal');
    const hostLabel = document.getElementById('deck-recordings-host');
    const listEl = document.getElementById('deck-recordings-list');
    const statusEl = document.getElementById('deck-recordings-status');
    const uploadStatusEl = document.getElementById('drm-upload-status');
    const playbackStatusEl = document.getElementById('drm-playback-status');
    const clipSelectEl = document.getElementById('drm-clip-select');
    const clipIdEl = document.getElementById('drm-clip-id');
    const closeBtn = modal ? modal.querySelector('button[aria-label="Close deck recordings"]') : null;
    if (!modal || !hostLabel || !listEl || !statusEl) return;

    hostLabel.innerText = `${name} — ${host}`;
    listEl.innerHTML = '<div class="text-xs text-slate-500 px-2 py-2">Loading recordings…</div>';
    statusEl.innerText = '';
    if (uploadStatusEl) uploadStatusEl.innerText = '';
    if (playbackStatusEl) playbackStatusEl.innerText = '';
    if (clipSelectEl) clipSelectEl.innerHTML = '<option value="">Select a clip from list...</option>';
    if (clipIdEl) clipIdEl.value = '';
    currentDeckClipMap = [];

    modal.classList.remove('hidden');
    document.body.classList.add('overflow-hidden');
    if (closeBtn) closeBtn.focus();

    await loadDeckSlotOptions();
    await loadDeckClipOptions();
    await loadDeckRecordingsList();
}

function closeDeckRecordings() {
    const modal = document.getElementById('deck-recordings-modal');
    if (modal) modal.classList.add('hidden');
    document.body.classList.remove('overflow-hidden');
    activeDeckRecordingsHost = '';
    if (deckRecordingsLastFocusedElement && typeof deckRecordingsLastFocusedElement.focus === 'function') {
        deckRecordingsLastFocusedElement.focus();
    }
    deckRecordingsLastFocusedElement = null;
}

function isDeckRecordingsOpen() {
    const modal = document.getElementById('deck-recordings-modal');
    return !!modal && !modal.classList.contains('hidden');
}

async function openDeckSettings(host, name) {
    activeDeckSettingsHost = host;
    deckSettingsLastFocusedElement = document.activeElement;
    const modal = document.getElementById('deck-settings-modal');
    const closeBtn = modal ? modal.querySelector('button[aria-label="Close deck settings"]') : null;
    const hostLabel = document.getElementById('deck-settings-host');
    const loadingEl = document.getElementById('deck-settings-loading');
    const formEl = document.getElementById('deck-settings-form');
    const errorEl = document.getElementById('deck-settings-error');
    const saveBtn = document.getElementById('btn-save-deck-settings');
    const statusEl = document.getElementById('deck-settings-status');
    const sourceEl = document.getElementById('deck-settings-options-source');
    const debugEl = document.getElementById('deck-settings-debug');
    const debugBtn = document.getElementById('btn-deck-settings-debug');

    hostLabel.innerText = `${name} — ${host}`;
    loadingEl.classList.remove('hidden');
    formEl.classList.add('hidden');
    errorEl.classList.add('hidden');
    saveBtn.classList.add('hidden');
    if (statusEl) statusEl.innerText = '';
    if (sourceEl) sourceEl.innerText = '';
    if (debugEl) debugEl.innerText = 'Shows the raw answers from the deck.';
    if (debugBtn) {
        debugBtn.disabled = false;
        debugBtn.innerText = 'Show device answers';
    }
    const formatStatusEl = document.getElementById('deck-format-status');
    if (formatStatusEl) formatStatusEl.innerText = '';
    const formatNameEl = document.getElementById('ds-format-name');
    if (formatNameEl) formatNameEl.value = '';
    modal.classList.remove('hidden');
    document.body.classList.add('overflow-hidden');
    if (closeBtn) closeBtn.focus();

    // Reset selects to "unchanged"
    [
        'ds-file-format',
        'ds-video-input',
        'ds-audio-input',
        'ds-audio-codec',
        'ds-default-standard',
        'ds-audio-input-channels',
        'ds-timecode-input',
        'ds-timecode-output',
        'ds-timecode-preset',
        'ds-audio-meters',
        'ds-slate-reel',
        'ds-scene-id',
        'ds-shot-type',
        'ds-take',
        'ds-take-scenario',
        'ds-take-auto-inc',
        'ds-good-take',
        'ds-environment',
        'ds-day-night',
        'ds-project-name',
        'ds-camera',
        'ds-director',
        'ds-camera-operator',
    ].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = '';
    });

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(host)}/configuration`);
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }

        loadingEl.classList.add('hidden');

        if (!res.ok) {
            errorEl.innerText = data.detail || 'The current settings could not be loaded.';
            errorEl.classList.remove('hidden');
            return;
        }

        const settings = data.settings || {};
        applyDeckSettingOptions(data.options || {});
        if (sourceEl) {
            const reportedByDeck = ['device', 'device_partial'].includes(data.options_source);
            sourceEl.innerText = reportedByDeck
                ? 'The deck reported which choices it has.'
                : data.options_source === 'recording'
                ? 'The deck is recording, so only the current values can be chosen. Open this again when it has stopped.'
                : 'The deck did not list all its choices, so some of these may not work on this model.';
        }
        _renderCurrentSettingsPanel(settings);
        deckSettingsShown = settings;

        // Pre-fill selects with current values if they match an option
        const fieldMap = {
            'file format': 'ds-file-format',
            'video input': 'ds-video-input',
            'audio input': 'ds-audio-input',
            'audio codec': 'ds-audio-codec',
            'default standard': 'ds-default-standard',
            'audio input channels': 'ds-audio-input-channels',
            'timecode input': 'ds-timecode-input',
            'timecode output': 'ds-timecode-output',
            'audio meters': 'ds-audio-meters',
        };
        Object.entries(fieldMap).forEach(([settingKey, elId]) => {
            const val = settings[settingKey];
            if (!val) return;
            const select = document.getElementById(elId);
            if (!select) return;
            const optionExists = Array.from(select.options).some(o => o.value === val);
            select.value = optionExists ? val : '';
        });

        const extraFieldMap = {
            'reel': 'ds-slate-reel',
            'scene id': 'ds-scene-id',
            'shot type': 'ds-shot-type',
            'take': 'ds-take',
            'take scenario': 'ds-take-scenario',
            'take auto inc': 'ds-take-auto-inc',
            'good take': 'ds-good-take',
            'environment': 'ds-environment',
            'day night': 'ds-day-night',
            'project name': 'ds-project-name',
            'camera': 'ds-camera',
            'director': 'ds-director',
            'camera operator': 'ds-camera-operator',
            'timecode preset': 'ds-timecode-preset',
        };
        Object.entries(extraFieldMap).forEach(([settingKey, inputId]) => {
            setDeckSettingsInputValue(inputId, settings[settingKey] || '');
        });

        formEl.classList.remove('hidden');
        saveBtn.classList.remove('hidden');
        await loadDeckFormatSlotOptions(host);
    } catch (e) {
        loadingEl.classList.add('hidden');
        errorEl.innerText = `The server cannot be reached.`;
        errorEl.classList.remove('hidden');
    }
}

async function loadDeckSettingsDebug() {
    if (!activeDeckSettingsHost) return;
    const debugEl = document.getElementById('deck-settings-debug');
    const debugBtn = document.getElementById('btn-deck-settings-debug');
    if (!debugEl || !debugBtn) return;

    debugBtn.disabled = true;
    debugBtn.innerText = 'Loading…';
    debugEl.innerText = 'Asking the deck…';

    try {
        const res = await hdFetch(`/api/control/${encodeURIComponent(activeDeckSettingsHost)}/configuration?debug=true`);
        let data;
        try { data = await res.json(); } catch (_) { data = {}; }

        if (!res.ok) {
            debugEl.innerText = `The deck did not answer. ${data.detail || 'Unknown error'}`;
            return;
        }

        const probes = Array.isArray(data.probes) ? data.probes : [];
        if (probes.length === 0) {
            debugEl.innerText = 'The deck gave no answers.';
            return;
        }

        const blocks = probes.map((probe) => {
            const cmd = String(probe.command || '');
            const code = String(probe.code ?? '');
            const ok = probe.success ? 'OK' : 'FAIL';
            const status = String(probe.status || '');
            const response = String(probe.response || '');
            return `> ${cmd}\n[${ok}] code=${code} status=${status}\n${response}`;
        });
        debugEl.innerText = blocks.join('\n\n');
    } catch (e) {
        debugEl.innerText = 'The deck did not answer. The server cannot be reached.';
    } finally {
        debugBtn.disabled = false;
        debugBtn.innerText = 'Show device answers';
    }
}

function closeDeckSettings() {
    document.getElementById('deck-settings-modal').classList.add('hidden');
    document.body.classList.remove('overflow-hidden');
    activeDeckSettingsHost = '';
    if (deckSettingsLastFocusedElement && typeof deckSettingsLastFocusedElement.focus === 'function') {
        deckSettingsLastFocusedElement.focus();
    }
    deckSettingsLastFocusedElement = null;
}

function isDeckSettingsOpen() {
    const modal = document.getElementById('deck-settings-modal');
    return !!modal && !modal.classList.contains('hidden');
}

/** The dialogs in index.html and how each one closes. One that can open on top of another comes first. */
const DIALOG_CLOSERS = {
    'deck-format-confirm-modal': closeDeckFormatConfirmDialog,
    'folder-modal': closeFolderBrowser,
    'storage-dest-modal': closeStorageDestModal,
    'wp-settings-modal': closeWpSettings,
    'wp-presenter-modal': closeWpPresenterModal,
    'wp-ap-modal': wpCloseApModal,
    'password-modal': closePasswordModal,
    'stagewire-modal': closeStagewireModal,
    'guide-modal': closeGuideModal,
    'settings-groups-modal': closeSettingsGroupsModal,
    'deck-recordings-modal': closeDeckRecordings,
    'deck-settings-modal': closeDeckSettings,
};

function openDialogId() {
    return Object.keys(DIALOG_CLOSERS).find(id => !document.getElementById(id).classList.contains('hidden'));
}

/** Keep the keyboard inside the open dialog. */
function trapDialogFocus(event, modal) {
    const selector = 'a[href], button, input:not([type="hidden"]), select, textarea, [tabindex]:not([tabindex="-1"])';
    const focusable = Array.from(modal.querySelectorAll(selector)).filter(el => !el.disabled && el.offsetParent !== null);
    if (focusable.length === 0) return;
    const index = focusable.indexOf(document.activeElement);
    const leaves = event.shiftKey ? index <= 0 : index < 0 || index === focusable.length - 1;
    if (!leaves) return;
    event.preventDefault();
    focusable[event.shiftKey ? focusable.length - 1 : 0].focus();
}

document.addEventListener('keydown', event => {
    if (document.getElementById('ask-dialog').open) return; // The browser handles this one.
    const id = openDialogId();
    if (!id) return;
    if (event.key === 'Escape') DIALOG_CLOSERS[id]();
    else if (event.key === 'Tab') trapDialogFocus(event, document.getElementById(id));
});

// Close on a click beside the dialog, but not when a text selection merely ends there.
let dialogPressedOn = null;
document.addEventListener('mousedown', event => { dialogPressedOn = event.target; });
document.addEventListener('click', event => {
    if (event.target === dialogPressedOn && event.target.id in DIALOG_CLOSERS) DIALOG_CLOSERS[event.target.id]();
});

async function saveDeckSettings() {
    if (!activeDeckSettingsHost) return;
    const requestHost = activeDeckSettingsHost;
    const statusEl = document.getElementById('deck-settings-status');
    const saveBtn = document.getElementById('btn-save-deck-settings');

    const settings = collectDeckSettingsValues();

    if (Object.keys(settings).length === 0) {
        if (statusEl) statusEl.innerText = 'No changes selected.';
        return;
    }

    saveBtn.disabled = true;
    saveBtn.innerText = 'Applying…';
    if (statusEl) statusEl.innerText = '';

    try {
        const answer = await sendDeckSettings(force =>
            hdFetch(`/api/control/${encodeURIComponent(requestHost)}/configuration?force=${force}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(settings),
            }));
        if (!answer) return;
        const { ok, data } = answer;

        if (!ok) {
            if (statusEl) statusEl.innerText = `Error: ${data.detail || 'Unknown error'}`;
            return;
        }

        const failed = (data.results || []).filter(r => !r.success);
        if (failed.length > 0) {
            if (statusEl) statusEl.innerText = `Not accepted by the device: ${refusedSettings(failed)}.`;
        } else {
            if (statusEl) statusEl.innerText = 'Settings applied successfully.';
            // Refresh only the current-values panel by re-fetching configuration.
            // This avoids resetting the selects and reopening the whole modal.
            try {
                const cfgRes = await hdFetch(`/api/control/${encodeURIComponent(requestHost)}/configuration`);
                if (cfgRes.ok) {
                    const cfgData = await cfgRes.json();
                    if (activeDeckSettingsHost === requestHost) {
                        deckSettingsShown = cfgData.settings || {};
                        _renderCurrentSettingsPanel(deckSettingsShown);
                    }
                }
            } catch (_) { /* non-critical — stale values are acceptable */ }
        }
    } catch (e) {
        if (statusEl) statusEl.innerText = 'The server cannot be reached.';
    } finally {
        saveBtn.disabled = false;
        saveBtn.innerText = 'Apply settings';
    }
}

const DECK_SETTING_LABELS = {
    'file format': 'File format',
    'video input': 'Video input',
    'audio input': 'Audio input',
    'audio codec': 'Audio codec',
    'default standard': 'Default standard',
    'audio input channels': 'Audio input channels',
    'timecode input': 'Timecode input',
    'timecode output': 'Timecode output',
    'timecode preset': 'Timecode preset',
    'audio meters': 'Audio meters',
    'reel': 'Reel',
    'scene id': 'Scene ID',
    'shot type': 'Shot type',
    'take': 'Take',
    'take scenario': 'Take scenario',
    'take auto inc': 'Take auto increment',
    'good take': 'Good take',
    'environment': 'Environment',
    'day night': 'Day/Night',
    'project name': 'Project name',
    'camera': 'Camera',
    'director': 'Director',
    'camera operator': 'Camera operator',
};

/** The names of the settings that a deck refused, from the answer to a change of its configuration. */
function refusedSettings(results) {
    return (results || []).filter(result => !result.success).map(result => {
        const key = String(result.command || '').split(':')[1]?.trim() || '';
        return translateText(DECK_SETTING_LABELS[key] || key);
    }).join(', ');
}

/** Tell how many decks took over the settings, and which did not and why. */
function describeAppliedSettings(message, results) {
    const failed = results.filter(result => !result.success).map(result => {
        const name = configuredDecks().find(([, host]) => host === result.host)?.[0] || result.host;
        const reason = refusedSettings(result.results) || translateText('no contact');
        return `${name} (${reason})`;
    });
    return [message, failed.length > 0 ? `Failed: ${failed.join(', ')}.` : ''].filter(Boolean).map(translateText).join(' ');
}

function _renderCurrentSettingsPanel(settings) {
    const currentEl = document.getElementById('deck-settings-current');
    if (!currentEl) return;
    let html = '<span class="block font-semibold text-slate-500 tracking-wide uppercase text-xs mb-1.5">Current values on the deck</span>';
    const knownKeys = Object.keys(DECK_SETTING_LABELS);
    knownKeys.forEach(key => {
        if (settings[key] !== undefined) {
            // DECK_SETTING_LABELS[key] is a static string — escHtml applied to the device value only
            html += `<div class="flex justify-between"><span class="text-slate-500">${DECK_SETTING_LABELS[key]}</span><span class="text-slate-300">${escHtml(settings[key])}</span></div>`;
        }
    });
    Object.keys(settings).filter(k => !knownKeys.includes(k)).forEach(key => {
        // Both key and value come from the device — escape both
        html += `<div class="flex justify-between"><span class="text-slate-500">${escHtml(key)}</span><span class="text-slate-300">${escHtml(settings[key])}</span></div>`;
    });
    if (Object.keys(settings).length === 0) {
        html += '<div class="text-slate-500 italic">The deck did not send its settings.</div>';
    }
    currentEl.innerHTML = html;
}

// Expose handlers for inline onclick attributes in index.html.
Object.assign(window, {
    triggerDiscovery,
    addDestinationRow,
    insertToken,
    addDeckToConfigRow,
    saveConfigToServer,
    openFolderBrowser,
    closeFolderBrowser,
    navigateFolder,
    selectCurrentFolder,
    clearActiveEventContext,
    triggerPluginSync,
    addManualScheduleRow,
    selectActiveFromRow,
    saveScheduleNow,
    uploadScheduleFile,
    toggleSlateFields,
    toggleEventSlateFields,
    toggleDeckSlateSection,
    insertEventSlateTemplate,
    formatDeckCard,
    closeDeckFormatConfirmDialog,
    confirmDeckFormatAction,
    openDeckRecordings,
    closeDeckRecordings,
    openSettingsGroupsModal,
    closeSettingsGroupsModal,
    onSettingsGroupsGroupSelected,
    onSettingsGroupsTargetSelectionChanged,
    setSettingsGroupsTargetsAll,
    setSettingsGroupsScopeAll,
    applySettingsGroupsScopePreset,
    saveSettingsGroupsGroup,
    applySettingsGroupsGroup,
    deleteSettingsGroupsGroup,
    applySettingsGroupsDraftToSelected,
    loadDeckRecordingsList,
    transferDeckRecording,
    onDeckClipSelectionChanged,
    selectClipForPlayback,
    loadDeckClipOptions,
    uploadDeckPlaybackFile,
    cueDeckPlayback,
    playDeckNow,
    scheduleDeckPlayback,
    cancelDeckPlaybackSchedule,
    playDeckNowFromCard,
    sendDeckCommand,
    sendCommandToAll,
    openDeckSettings,
    closeDeckSettings,
    saveDeckSettings,
    loadDeckSettingsDebug,
    switchAppTab,
    wpStartAll,
    wpStopAll,
    wpStreamStart,
    wpStreamStop,
    openWpPresenterModal,
    wpRemovePresenter,
    wpDiscover,
    wpOpenSettings,
    wpFetchKeys,
    wpStageEvent,
    wpAddEvent,
    wpSaveSchedule,
    wpFilterSchedule,
    wpLoadActiveToForm,
    wpSaveStreamConfig,
    wpPushToTarget,
    wpApplyConfigToAllEvents,
    wpApplyProfileToAllEvents,
    wpOnPushTargetChanged,
    wpOnProtocolChanged,
    wpSaveAsProfile,
    wpEditProfile,
    wpOpenApplyProfilePopup,
    wpConfigureApTarget,
    wpApplyProfileWithTarget,
    wpCloseApModal,
    wpDeleteProfile,
    wpClearActiveEvent,
    closeWpPresenterModal,
    saveWpPresenter,
    closeWpSettings,
    closeGuideModal,
});

// Update your primary load sequence to populate the HUD card on application bootup
async function loadPluginManagerSystem() {
    try {
        const pluginRes = await hdFetch('/api/plugins');
        const plugins = await pluginRes.json();
        availablePlugins = Array.isArray(plugins) ? plugins : [];
        PLUGIN_PANEL_PREFIXES.forEach(prefix => {
            const { selector } = pluginPanel(prefix);
            availablePlugins.forEach(p => {
                const opt = document.createElement('option');
                opt.value = p.name;
                opt.innerText = p.enabled === false ? `${p.label} (not available)` : p.label;
                opt.disabled = p.enabled === false;
                selector.appendChild(opt);
            });
            selector.addEventListener('change', () => applyPluginSelection(selector.value));
        });
        const savedSelection = localStorage.getItem(PLUGIN_SELECTION_STORAGE_KEY) || '';
        applyPluginSelection(availablePlugins.some(p => p.name === savedSelection) ? savedSelection : '');

        const scopeFilter = document.getElementById('schedule-scope-filter');
        if (!scopeFilter.dataset.bound) {
            scopeFilter.addEventListener('change', () => {
                scheduleFilterMode = scopeFilter.value;
                mergeVisibleRowsIntoCache();
                renderScheduleMatrix(scheduleDataCache, true);
            });
            scopeFilter.dataset.bound = 'true';
        }
        scheduleFilterMode = scopeFilter.value;

        const scheduleContainer = document.getElementById('schedule-matrix-container');
        if (scheduleContainer && !scheduleContainer.dataset.bound) {
            scheduleContainer.addEventListener('input', (event) => {
                const target = event.target;
                if (!(target instanceof HTMLElement)) return;
                if (target.closest('.schedule-row-item')) {
                    if (target.classList.contains('sch-date') || target.classList.contains('sch-time')) {
                        return;
                    }
                    mergeVisibleRowsIntoCache();
                    requestScheduleSaveDebounced();
                }
            });
            scheduleContainer.addEventListener('change', (event) => {
                const target = event.target;
                if (!(target instanceof HTMLElement)) return;
                if (target.closest('.schedule-row-item')) {
                    mergeVisibleRowsIntoCache();
                    requestScheduleSaveDebounced();
                }
            });
            scheduleContainer.dataset.bound = 'true';
        }

        // Also bind auto-save to WP schedule matrix
        const wpScheduleContainer = document.getElementById('wp-schedule-matrix');
        if (wpScheduleContainer && !wpScheduleContainer.dataset.bound) {
            wpScheduleContainer.addEventListener('input', (event) => {
                const target = event.target;
                if (!(target instanceof HTMLElement)) return;
                if (target.closest('.schedule-row-item')) {
                    if (target.classList.contains('sch-date') || target.classList.contains('sch-time')) {
                        return;
                    }
                    mergeVisibleRowsIntoCache();
                    requestScheduleSaveDebounced();
                }
            });
            wpScheduleContainer.addEventListener('change', (event) => {
                const target = event.target;
                if (!(target instanceof HTMLElement)) return;
                if (target.closest('.schedule-row-item')) {
                    mergeVisibleRowsIntoCache();
                    requestScheduleSaveDebounced();
                }
            });
            wpScheduleContainer.dataset.bound = 'true';
        }

        // Pull active server token state and force updates to HUD card
        const activeContextRes = await hdFetch('/api/schedule/active');
        const activeContext = await activeContextRes.json();
        globallyActiveEventId = activeContext.id;
        updateLiveStagingHUD(activeContext.id, activeContext.planned_title);

        renderScheduleMatrix(await loadScheduleFromApi());
    } catch(e) { console.error("Could not synchronize core schedule interface modules: ", e); }
}

// --- Shared password ---
async function setUpPasswordButton() {
    const status = await (await fetch('/api/auth/status')).json();
    // The server refuses changes when the password comes from HYPERDECK_PASSWORD.
    document.getElementById('btn-change-password').classList.toggle('hidden', !status.can_change_password);
}

async function logOut() {
    await fetch('/api/auth/logout', { method: 'POST' });
    window.location.replace('/');
}

// --- Stagewire ---
let stagewireStatus = {};
let stagewireTimer = null;
let stagewireSearch = 0;

async function stagewireCall(path = '', payload = undefined) {
    let res;
    try {
        res = await hdFetch(`/api/stagewire${path}`, payload === undefined ? {} : {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
    } catch (_) {
        throw new Error('The server cannot be reached.');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `The server answered ${res.status}.`);
    return data;
}

function openStagewireModal() {
    document.getElementById('stagewire-modal').classList.remove('hidden');
    stagewireStatus = {};
    document.getElementById('stagewire-search').value = '';
    refreshStagewire();
    stagewireTimer = setInterval(refreshStagewire, 2000);
}

function closeStagewireModal() {
    clearInterval(stagewireTimer);
    document.getElementById('stagewire-modal').classList.add('hidden');
}

async function refreshStagewire() {
    try {
        renderStagewire(await stagewireCall());
    } catch (e) {
        showStagewireProblem(e.message);
    }
}

function showStagewireProblem(text) {
    const el = document.getElementById('stagewire-problem');
    el.textContent = text;
    el.classList.toggle('hidden', !text);
}

function renderStagewire(status) {
    const before = stagewireStatus;
    stagewireStatus = status;
    for (const step of ['off', 'waiting', 'on']) {
        document.getElementById(`stagewire-${step}`).classList.toggle('hidden', step !== status.step);
    }
    // A mistake in the address stays on screen until the next try.
    if (status.problem || status.step !== 'off' || before.step !== 'off') showStagewireProblem(status.problem);

    if (status.step === 'off' && before.step !== 'off') {
        const address = document.getElementById('stagewire-address');
        address.value ||= status.address;
        address.focus();
    }
    document.getElementById('stagewire-code').textContent = status.code;
    if (status.link) document.getElementById('stagewire-link').href = status.link;

    if (status.step !== 'on') return;
    const job = status.job;
    const lines = [
        `<div class="flex items-center gap-2"><span class="h-2 w-2 rounded-full ${status.connected ? 'bg-emerald-500' : 'bg-amber-500'}" aria-hidden="true"></span><span>${status.connected ? 'Connected to Stagewire' : 'Connecting to Stagewire'}</span><span class="text-xs text-slate-500" translate="no">${escHtml(status.address)}</span></div>`,
        job
            ? `<div>Job: <span class="font-semibold text-slate-100" translate="no">${escHtml(job.title)}</span></div>`
            : '<div>Choose the job that you work on.</div>',
    ];
    if (job && status.plan_at) {
        lines.push(status.destinations
            ? `<div class="text-xs text-slate-400">Stream destinations from Stagewire: ${status.destinations}. They are among the stream profiles on the Web Presenter tab.</div>`
            : '<div class="text-xs text-slate-400">This job has no stream destinations in Stagewire yet.</div>');
    }
    if (!status.signed_in) lines.push('<div class="text-xs text-slate-400">Sign in again to choose another job.</div>');
    const html = lines.join('');
    const el = document.getElementById('stagewire-status');
    if (el.dataset.html !== html) {
        el.innerHTML = html;
        el.dataset.html = html;
    }
    document.getElementById('stagewire-choose').classList.toggle('hidden', !status.signed_in);
    document.getElementById('btn-stagewire-again').classList.toggle('hidden', status.signed_in);
    if (status.signed_in && !(before.step === 'on' && before.signed_in)) loadStagewireJobs();
    if (before.step && (before.destinations !== status.destinations || before.job?.id !== job?.id)) loadWpProfiles();
}

async function connectStagewire(event) {
    event?.preventDefault();
    const button = document.getElementById('btn-stagewire-connect');
    button.disabled = true;
    try {
        const address = event ? document.getElementById('stagewire-address').value : stagewireStatus.address;
        renderStagewire(await stagewireCall('/connect', { address }));
    } catch (e) {
        showStagewireProblem(e.message);
    } finally {
        button.disabled = false;
    }
}

async function cancelStagewire() {
    try {
        renderStagewire(await stagewireCall('/cancel', {}));
    } catch (e) {
        showStagewireProblem(e.message);
    }
}

function searchStagewireJobs() {
    clearTimeout(stagewireSearch);
    stagewireSearch = setTimeout(loadStagewireJobs, 300);
}

async function loadStagewireJobs() {
    const list = document.getElementById('stagewire-jobs');
    const search = document.getElementById('stagewire-search').value;
    let jobs;
    try {
        jobs = await stagewireCall(`/jobs?search=${encodeURIComponent(search)}`);
    } catch (e) {
        showStagewireProblem(e.message);
        return;
    }
    // A slower answer to an earlier search.
    if (search !== document.getElementById('stagewire-search').value) return;
    list.innerHTML = jobs.length ? jobs.map(job => `
        <button type="button" onclick="chooseStagewireJob(${jsArg(job.id)}, ${jsArg(job.title)})" class="block w-full rounded px-2 py-1.5 text-left hover:bg-slate-800 cursor-pointer" translate="no">
            <span class="text-slate-100">${escHtml(job.title)}</span>
            <span class="ml-2 text-xs text-slate-500">${escHtml([job.date, job.venue].filter(Boolean).join(' · '))}</span>
        </button>`).join('') : '<div class="px-2 text-slate-500">No jobs found.</div>';
}

async function chooseStagewireJob(id, title) {
    if (id === stagewireStatus.job?.id) return;
    if (stagewireStatus.job && stagewireStatus.destinations && !await askUser(
        `Change to ${title}? The stream profiles from ${stagewireStatus.job.title} are removed. A running stream goes on.`,
        { confirmLabel: 'Change job' },
    )) return;
    try {
        renderStagewire(await stagewireCall('/job', { id }));
    } catch (e) {
        showStagewireProblem(e.message);
    }
}

async function disconnectStagewire() {
    if (!await askUser(
        'Disconnect from Stagewire? The stream profiles that came from it are removed. A running stream goes on.',
        { confirmLabel: 'Disconnect', danger: true },
    )) return;
    try {
        const status = await stagewireCall('/disconnect', {});
        renderStagewire(status);
        loadWpProfiles();
        if (!status.removed_there) {
            showToast('Disconnected. Also remove HyperDeck Tools under Link utilities in Stagewire.', 'warning', 10000);
        }
    } catch (e) {
        showStagewireProblem(e.message);
    }
}

function openPasswordModal() {
    document.getElementById('password-modal').classList.remove('hidden');
    document.getElementById('pw-current').focus();
}

function closePasswordModal() {
    ['pw-current', 'pw-new', 'pw-repeat'].forEach(id => { document.getElementById(id).value = ''; });
    document.getElementById('password-modal').classList.add('hidden');
}

async function changePassword(event) {
    event.preventDefault();
    const newPassword = document.getElementById('pw-new').value;
    if (newPassword !== document.getElementById('pw-repeat').value) {
        showToast('The new passwords are different.', 'warning');
        return;
    }
    try {
        const res = await fetch('/api/auth/password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                current_password: document.getElementById('pw-current').value,
                new_password: newPassword,
            }),
        });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            showToast(typeof data.detail === 'string' ? data.detail : 'Could not change the password.', 'error');
            return;
        }
        closePasswordModal();
        showToast('Password changed.', 'success');
    } catch (_) {
        showToast('Could not reach HyperDeck Tools.', 'error');
    }
}
setUpPasswordButton().catch(() => {});

let _refreshInterval = null;
let _eventSource = null;

/** The server reports each deck change here. The cards need more than it sends, so fetch the full state. */
function _startSSE() {
    if (_eventSource) return;
    const source = new EventSource(HD_API_BASE + '/api/events', { withCredentials: true });
    _eventSource = source;
    source.onmessage = () => updateDashboardMetrics();
    source.onerror = () => {
        source.close();
        if (_eventSource === source) _eventSource = null;
        updateDashboardMetrics();
    };
}

/** Catches what no event reports: a lost connection, and events that become due. */
async function _refreshAll() {
    // The Web Presenter cards have their own events. This only notices a lost connection.
    if (servicesAvailable.webpresenter && activeTab === 'webpresenter') fetchWpState();
    if (!servicesAvailable.hyperdeck) return;
    await updateDashboardMetrics();
    refreshStorageQueues();
    if (serviceConnected.hyperdeck && !document.hidden) _startSSE();
}

function _startRefreshing() {
    if (!_refreshInterval) _refreshInterval = setInterval(_refreshAll, 5000);
    _refreshAll();
}

function _stopRefreshing() {
    clearInterval(_refreshInterval);
    _refreshInterval = null;
    if (_eventSource) { _eventSource.close(); _eventSource = null; }
}
document.addEventListener('visibilitychange', () => {
    if (document.hidden) _stopRefreshing();
    else _startRefreshing();
});
window.addEventListener('offline', _refreshAll);
window.addEventListener('online', _refreshAll);

async function _startPage() {
    warnAboutDamagedFiles();
    await locateOtherService();
    pullConfigurationMatrix();
    _startRefreshing();
    loadPluginManagerSystem();
    await _detectServices();
}

// --- Keyboard Shortcuts ---
document.addEventListener('keydown', (e) => {
    if (openDialogId() || document.getElementById('ask-dialog').open) return;
    if (!e.ctrlKey && !e.metaKey) return;
    if (e.key === '.') { e.preventDefault(); sendCommandToAll('stop'); }
    else if (e.key.toLowerCase() === 's') { e.preventDefault(); if (e.shiftKey) saveConfigToServer(); else saveScheduleNow(); }
});

// --- Schedule Drag and Drop ---
let _draggedRow = null;
let _draggedRowKey = null;

document.addEventListener('dragstart', (e) => {
    // Dragging selected text in a field also ends up here.
    const row = e.target instanceof Element && e.target.matches('.schedule-row-item') ? e.target : null;
    if (!row) return;
    _draggedRow = row;
    _draggedRowKey = row.dataset.rowKey;
    row.style.opacity = '0.4';
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', row.dataset.rowKey);
});

document.addEventListener('dragend', (e) => {
    const row = e.target.closest('.schedule-row-item');
    if (row) row.style.opacity = '';
    document.querySelectorAll('.schedule-row-item.drag-over').forEach(el => el.classList.remove('drag-over'));
    _draggedRow = null;
    _draggedRowKey = null;
});

document.addEventListener('dragover', (e) => {
    if (!_draggedRow) return; // Files and text can still be dropped in fields.
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
    const row = e.target.closest('.schedule-row-item');
    if (row && row !== _draggedRow) {
        document.querySelectorAll('.schedule-row-item.drag-over').forEach(el => el.classList.remove('drag-over'));
        row.classList.add('drag-over');
    }
});

document.addEventListener('dragleave', (e) => {
    const row = e.target.closest('.schedule-row-item');
    if (row) row.classList.remove('drag-over');
});

document.addEventListener('drop', (e) => {
    if (!_draggedRow) return;
    e.preventDefault();
    const targetRow = e.target.closest('.schedule-row-item');
    if (!targetRow || !_draggedRow || targetRow === _draggedRow) return;
    targetRow.classList.remove('drag-over');

    const sourceKey = _draggedRowKey;
    const targetKey = targetRow.dataset.rowKey;
    const sourceIdx = scheduleDataCache.findIndex(item => scheduleRowKey(item) === decodeURIComponent(sourceKey));
    const targetIdx = scheduleDataCache.findIndex(item => scheduleRowKey(item) === decodeURIComponent(targetKey));
    if (sourceIdx === -1 || targetIdx === -1) return;

    mergeVisibleRowsIntoCache();
    const [moved] = scheduleDataCache.splice(sourceIdx, 1);
    scheduleDataCache.splice(targetIdx, 0, moved);
    scheduleHasUnsavedChanges = true;
    renderActiveScheduleMatrix();
    saveScheduleNow();
});

// ==================== WEB PRESENTER FUNCTIONS ====================

async function switchAppTab(tab) {
    const tabChanged = tab !== activeTab;
    let scheduleSaved = true;
    if (tabChanged) scheduleSaved = await flushScheduleBeforeTabSwitch();

    activeTab = tab;
    localStorage.setItem('activeTab', tab);
    document.querySelectorAll('.ec-tab').forEach(btn => btn.classList.remove('ec-tab--active'));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
    document.getElementById(`tab-${tab}`).classList.add('ec-tab--active');
    document.getElementById(`panel-${tab}`).classList.add('active');
    updateConnectionBanner();

    const title = document.getElementById('app-title');
    const subtitle = document.getElementById('app-subtitle');
    const hdControls = document.getElementById('hd-header-controls');
    const wpControls = document.getElementById('wp-header-controls');

    // Toggle stream settings visibility in schedule rows
    document.querySelectorAll('.schedule-row-item .wp-stream-toggle').forEach(el => {
        el.style.display = tab === 'hyperdeck' ? 'none' : '';
    });

    if (tab === 'webpresenter') {
        if (title) title.textContent = 'Web Presenters';
        if (subtitle) subtitle.textContent = 'Start, stop and set up your streams.';
        if (hdControls) hdControls.classList.add('hidden');
        if (wpControls) { wpControls.classList.remove('hidden'); wpControls.classList.add('flex'); }
        loadWpPresenters();
        wpLoadActiveToForm();
        loadWpKeyPlugins();
        if (scheduleSaved && (tabChanged || !scheduleDataLoaded)) await loadWpSchedule();
        else wpFilterSchedule();
        loadWpProfiles();
        wpLoadApplyProfileSelect();
        wpPopulatePushProfileSelect();
        wpOnPushTargetChanged();
        wpLoadAutoApplyEvent();
        startWpSse();
        // Setup push target change handler
        const pushTarget = document.getElementById('wp-push-target');
        if (pushTarget && !pushTarget.dataset.bound) {
            pushTarget.addEventListener('change', wpOnPushTargetChanged);
            pushTarget.dataset.bound = 'true';
        }
    } else {
        if (title) title.textContent = 'HyperDecks';
        if (subtitle) subtitle.textContent = 'Record, copy and name recordings from all your decks.';
        if (hdControls) { hdControls.classList.remove('hidden'); hdControls.classList.add('flex'); }
        if (wpControls) wpControls.classList.add('hidden');
        stopWpSse();
        if (scheduleSaved && (tabChanged || !scheduleDataLoaded)) await loadHyperDeckSchedule();
        else renderScheduleMatrix(scheduleDataCache, true);
    }
}

// --- WP SSE ---
function startWpSse() {
    if (wpSseSource) return;
    if (wpPollInterval) { clearInterval(wpPollInterval); wpPollInterval = null; }
    const url = wpApiUrl(`/api/wp/events`);
    try {
        wpSseSource = new EventSource(url, { withCredentials: true });
        wpSseSource.onmessage = (event) => {
            wpStateCache = JSON.parse(event.data);
            renderWpPresenterCards();
            updateWpGlobalStatus();
        };
        wpSseSource.onerror = () => {
            wpSseSource.close();
            wpSseSource = null;
            loadWpState();
            // Fall back to polling and periodically retry SSE
            wpPollInterval = setInterval(() => {
                if (!document.getElementById('panel-webpresenter')?.classList.contains('active')) return;
                loadWpState();
                // Try to reconnect SSE every 10 seconds
                if (!wpSseSource) startWpSse();
            }, 3000);
        };
    } catch (_) {}
}

function stopWpSse() {
    if (wpSseSource) { wpSseSource.close(); wpSseSource = null; }
    if (wpPollInterval) { clearInterval(wpPollInterval); wpPollInterval = null; }
}

async function fetchWpState() {
    try {
        const res = await wpFetch('/api/wp/state', { signal: AbortSignal.timeout(8000) });
        if (!res.ok) throw new Error(`State request returned ${res.status}.`);
        const state = await res.json();
        setServiceConnected('webpresenter', true);
        return state;
    } catch (_) {
        setServiceConnected('webpresenter', false);
        return null;
    }
}

async function loadWpState() {
    const state = await fetchWpState();
    if (!state) return;
    wpStateCache = state;
    renderWpPresenterCards();
    updateWpGlobalStatus();
}


// --- WP Presenter Management ---
async function loadWpPresenters() {
    try {
        const url = wpApiUrl(`/api/wp/presenters`);
        const res = await fetch(url);
        const data = await res.json();
        wpPresentersConfig = {};
        (data.presenters || []).forEach(p => { wpPresentersConfig[p.name] = p; });
        renderWpPresenterCards();
    } catch (_) {}
}

function renderWpPresenterCards() {
    const container = document.getElementById('wp-presenters-container');
    if (!container) return;
    const names = Object.keys(wpPresentersConfig);
    if (names.length === 0) {
        container.innerHTML = '<div class="text-xs text-slate-500 px-2 py-4">No Web Presenters configured. Press Add or Scan network.</div>';
        return;
    }

    // Get staged event info
    const activeEvent = typeof globallyActiveEventId !== 'undefined' && globallyActiveEventId && globallyActiveEventId !== 'default'
        ? scheduleDataCache.find(e => e.id === globallyActiveEventId) : null;
    const eventTitle = activeEvent ? (activeEvent.planned_title || activeEvent.id || '') : '';

    container.innerHTML = '';
    names.forEach(name => {
        const wp = wpPresentersConfig[name];
        const host = wp.host || '';
        const role = wp.role || '';
        const stage = wp.stage || '';
        const state = wpStateCache[host] || {};
        const connected = state.connected !== false;
        const streaming = state.streaming === true;
        const live = state.live === true; // Also while it connects, or the network is down.
        const onThisStage = !activeEvent?.stage || !stage || activeEvent.stage.toLowerCase() === stage.toLowerCase();
        const status = state.status || 'Unknown';
        const duration = state.duration || '';
        const bitrate = state.bitrate || '0';
        const cacheUsed = state.cache_used || 0;
        const devicePlatform = state.platform || '';

        const statusColor = streaming ? 'bg-emerald-500' : live ? 'bg-amber-500' : (connected ? 'bg-slate-500' : 'bg-rose-500');
        const cacheColor = cacheUsed > 80 ? 'bg-rose-500' : (cacheUsed > 30 ? 'bg-amber-500' : 'bg-emerald-500');

        const roleBadge = role === 'primary' ? '<span class="text-xs px-1.5 py-0.5 rounded bg-emerald-600/20 text-emerald-300 border border-emerald-500/30">Primary</span>'
            : role === 'backup' ? '<span class="text-xs px-1.5 py-0.5 rounded bg-amber-600/20 text-amber-300 border border-amber-500/30">Backup</span>'
            : '';
        const stageBadge = stage ? `<span class="text-xs px-1.5 py-0.5 rounded bg-slate-800 text-slate-400" translate="no">${escHtml(stage)}</span>` : '';

        // Event info line
        let eventInfoHtml = '';
        if (streaming && devicePlatform) {
            eventInfoHtml = `<div class="text-xs text-emerald-400 mb-2">Live: ${escHtml(devicePlatform)}</div>`;
        } else if (eventTitle && onThisStage) {
            eventInfoHtml = `<div class="text-xs mb-2 text-slate-500">Active event: <span class="text-slate-100" translate="no">${escHtml(eventTitle)}</span></div>`;
        }
        if (state.pending_change) {
            eventInfoHtml += `<div class="flex flex-wrap items-center gap-2 text-xs text-amber-300 mb-2"><span>New settings are sent when the stream ends.</span><button onclick="wpCancelPendingChange(${jsArg(host)})" class="ec-btn ec-btn--sm">Do not send</button></div>`;
        } else if (state.change_rejected) {
            eventInfoHtml += '<div class="text-xs text-rose-400 mb-2">The device refused the new settings. Check them and send them again.</div>';
        }

        const card = document.createElement('div');
        card.className = 'rounded-lg border border-slate-800 bg-slate-900 p-4';
        card.innerHTML = `
            <div class="flex items-center justify-between mb-3">
                <div class="flex items-center gap-2 flex-wrap">
                    <span class="flex h-2.5 w-2.5 rounded-full ${statusColor}"></span>
                    <span class="text-sm font-medium text-slate-100" translate="no">${escHtml(name)}</span>
                    ${roleBadge}
                    ${stageBadge}
                    <span class="text-xs px-1.5 py-0.5 rounded bg-slate-800 text-slate-400">${escHtml(status)}</span>
                </div>
                <div class="flex shrink-0 gap-1 whitespace-nowrap">
                    <button onclick="openWpPresenterModal(${jsArg(name)})" class="ec-btn ec-btn--sm">Edit</button>
                    <button onclick="wpOpenSettings(${jsArg(host)})" class="ec-btn ec-btn--sm"><span class="icon icon-settings" aria-hidden="true"></span> Settings</button>
                    <button onclick="wpRemovePresenter(${jsArg(name)})" class="ec-btn ec-btn--soft ec-btn--danger ec-btn--sm">Remove</button>
                </div>
            </div>
            ${eventInfoHtml}
            <div class="grid grid-cols-2 gap-2 text-xs mb-3">
                <div><span class="text-slate-500">Duration:</span> <span class="text-slate-100">${escHtml(duration)}</span></div>
                <div><span class="text-slate-500">Bitrate:</span> <span class="text-slate-100">${formatBitrate(bitrate)}</span></div>
                <div class="col-span-2">
                    <span class="text-slate-500">Cache:</span>
                    <div class="wp-cache-bar mt-1 inline-block w-24 align-middle ml-1">
                        <div class="wp-cache-fill ${cacheColor}" style="width:${cacheUsed}%"></div>
                    </div>
                    <span class="text-slate-100 ml-1">${cacheUsed}%</span>
                </div>
            </div>
            <div class="flex gap-2">
                <button onclick="wpStreamStart(${jsArg(host)})" ${live ? 'disabled' : ''} class="ec-btn ec-btn--danger ec-btn--sm flex-1"><span class="icon icon-play" aria-hidden="true"></span> Start stream</button>
                <button onclick="wpStreamStop(${jsArg(host)})" ${!live ? 'disabled' : ''} class="ec-btn ec-btn--sm flex-1"><span class="icon icon-stop" aria-hidden="true"></span> End stream</button>
            </div>
        `;
        container.appendChild(card);
    });
}

function updateWpGlobalStatus() {
    const el = document.getElementById('wp-global-status');
    if (!el) return;
    const states = Object.values(wpStateCache);
    if (states.length === 0) {
        el.innerHTML = '<span class="flex h-2.5 w-2.5 rounded-full bg-slate-500"></span><span class="text-slate-400">No devices</span>';
        return;
    }
    const allConnected = states.every(s => s.connected !== false);
    const anyStreaming = states.some(s => s.streaming === true);
    const anyHighCache = states.some(s => (s.cache_used || 0) > 30);

    if (!allConnected) {
        el.innerHTML = '<span class="flex h-2.5 w-2.5 rounded-full bg-rose-500"></span><span class="text-rose-400">Some devices offline</span>';
    } else if (anyHighCache) {
        el.innerHTML = '<span class="flex h-2.5 w-2.5 rounded-full bg-amber-500 animate-pulse"></span><span class="text-amber-400">Connection too slow</span>';
    } else if (anyStreaming) {
        el.innerHTML = '<span class="flex h-2.5 w-2.5 rounded-full bg-emerald-500"></span><span class="text-emerald-400">Streaming</span>';
    } else {
        el.innerHTML = '<span class="flex h-2.5 w-2.5 rounded-full bg-emerald-500"></span><span class="text-emerald-400">All connected</span>';
    }
}

/** Send JSON to the Web Presenter service. Throws an error with the reason when it is refused. */
async function wpSend(path, payload, method = 'POST') {
    let res;
    try {
        res = await wpFetch(path, {
            method,
            headers: { 'Content-Type': 'application/json' },
            body: payload === undefined ? undefined : JSON.stringify(payload),
        });
    } catch (_) {
        throw new Error('The Web Presenter service cannot be reached.');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : `The server answered ${res.status}.`);
    }
    return data;
}

function wpDeviceName(host) {
    return Object.values(wpPresentersConfig).find(wp => wp.host === host)?.name || host;
}

/** Tell which devices did what was asked and which did not. Returns the message. */
function wpReportResults(done, results = []) {
    const groups = { done: [], incomplete: [], queued: [], skipped: [], failed: [] };
    results.forEach(result => {
        const name = result.name || wpDeviceName(result.host);
        if (result.success || result.status === 'applied') groups.done.push(name);
        else if (result.status === 'incomplete') groups.incomplete.push(`${name} (${result.ignored.map(translateText).join(', ')})`);
        else if (result.status === 'queued') groups.queued.push(name);
        else if (result.status === 'skipped') groups.skipped.push(`${name} (${translateText(result.reason)})`);
        else groups.failed.push(name);
    });

    const parts = [];
    if (groups.done.length > 0) parts.push(`${translateText(done)}: ${groups.done.join(', ')}.`);
    if (groups.failed.length > 0) parts.push(`Failed: ${groups.failed.join(', ')}.`);
    if (groups.incomplete.length > 0) parts.push(`Not accepted by the device: ${groups.incomplete.join(', ')}.`);
    if (groups.queued.length > 0) parts.push(`Waiting until the stream ends: ${groups.queued.join(', ')}.`);
    if (groups.skipped.length > 0) parts.push(`Skipped: ${groups.skipped.join(', ')}.`);
    const message = parts.map(translateText).join(' ') || 'No Web Presenter matches this choice.';

    if (groups.failed.length + groups.incomplete.length > 0) showToast(message, 'error', 10000);
    else showToast(message, groups.done.length === results.length && results.length > 0 ? 'success' : 'warning', 6000);
    return message;
}

// --- WP Stream Control ---
async function wpControlStreams(action, done, payload) {
    try {
        const data = await wpSend(`/api/wp/stream/${action}`, payload);
        wpReportResults(done, data.results);
    } catch (error) {
        showToast(error.message, 'error');
    }
    setTimeout(loadWpState, 500);
}

function wpStreamStart(host) {
    return wpControlStreams('start', 'Stream started', { hosts: [host] });
}

async function wpStreamStop(host) {
    if (!await askUser(`End the stream on ${wpDeviceName(host)}?`, { confirmLabel: 'End stream', danger: true })) return;
    await wpControlStreams('stop', 'Stream ended', { hosts: [host] });
}

async function wpCancelPendingChange(host) {
    try {
        await wpSend(`/api/wp/${encodeURIComponent(host)}/pending-change`, undefined, 'DELETE');
        showToast('The new settings will not be sent.', 'success');
    } catch (error) {
        showToast(error.message, 'error');
    }
    setTimeout(loadWpState, 500);
}

async function wpStartAll() {
    if (!await askUser('Start streaming on all Web Presenters?', { confirmLabel: 'Start all' })) return;
    await wpControlStreams('start-all', 'Stream started');
}

async function wpStopAll() {
    if (!await askUser('End the stream on all Web Presenters?', { confirmLabel: 'End all', danger: true })) return;
    await wpControlStreams('stop-all', 'Stream ended');
}

// --- WP Presenter Config ---
function openWpPresenterModal(editName) {
    const modal = document.getElementById('wp-presenter-modal');
    const title = document.getElementById('wp-presenter-modal-title');
    const editNameInput = document.getElementById('wp-presenter-edit-name');
    const nameInput = document.getElementById('wp-presenter-name');
    const hostInput = document.getElementById('wp-presenter-host');
    const portInput = document.getElementById('wp-presenter-port');
    const roleInput = document.getElementById('wp-presenter-role');
    const stageInput = document.getElementById('wp-presenter-stage');

    if (editName) {
        title.textContent = 'Edit Web Presenter';
        editNameInput.value = editName;
        nameInput.value = editName;
        const wp = wpPresentersConfig[editName] || {};
        hostInput.value = wp.host || '';
        portInput.value = wp.port || 9977;
        roleInput.value = wp.role || '';
        stageInput.value = wp.stage || '';
    } else {
        title.textContent = 'Add Web Presenter';
        editNameInput.value = '';
        nameInput.value = '';
        hostInput.value = '';
        portInput.value = 9977;
        roleInput.value = '';
        stageInput.value = '';
    }

    // Populate stage datalist from schedule + presenters
    const stages = new Set();
    scheduleDataCache.forEach(e => { if (e.stage) stages.add(e.stage); });
    Object.values(wpPresentersConfig).forEach(p => { if (p.stage) stages.add(p.stage); });
    const datalist = document.getElementById('wp-stage-options');
    datalist.innerHTML = '';
    stages.forEach(s => { const opt = document.createElement('option'); opt.value = s; opt.translate = false; datalist.appendChild(opt); });

    modal.classList.remove('hidden');
}

function closeWpPresenterModal() {
    document.getElementById('wp-presenter-modal').classList.add('hidden');
}

async function saveWpPresenter() {
    const editName = document.getElementById('wp-presenter-edit-name').value;
    const name = document.getElementById('wp-presenter-name').value.trim();
    const host = document.getElementById('wp-presenter-host').value.trim();
    const port = parseInt(document.getElementById('wp-presenter-port').value || '9977', 10);
    const role = document.getElementById('wp-presenter-role').value;
    const stage = document.getElementById('wp-presenter-stage').value.trim();

    if (!name) { showToast('Enter a device name', 'warning'); return; }
    if (!host) { showToast('Enter an IP address', 'warning'); return; }

    try {
        await wpSend('/api/wp/presenters', { name, host, port, role, stage, previous_name: editName });
        closeWpPresenterModal();
        loadWpPresenters();
        showToast(editName ? 'Web Presenter saved' : 'Web Presenter added', 'success');
    } catch (error) { showToast(`The device was not saved. ${error.message}`, 'error'); }
}

async function wpRemovePresenter(name) {
    if (!await askUser(`Remove the Web Presenter "${name}" from this app?`, { confirmLabel: 'Remove', danger: true })) return;
    try {
        await wpSend(`/api/wp/presenters/${encodeURIComponent(name)}`, undefined, 'DELETE');
        loadWpPresenters();
        showToast('Web Presenter removed', 'success');
    } catch (error) { showToast(`The device was not removed. ${error.message}`, 'error'); }
}

async function wpDiscover() {
    const button = document.getElementById('btn-wp-discover');
    const list = document.getElementById('wp-discovery-list');
    const subnetEl = document.getElementById('wp-discovery-subnet');
    button.disabled = true;
    button.innerText = 'Scanning…';
    subnetEl.innerText = '';
    list.innerHTML = '<li class="text-sm p-4 text-slate-400 text-center">Looking for Web Presenters on the network…</li>';
    document.getElementById('wp-discovery-panel').classList.remove('hidden');
    try {
        const res = await wpFetch('/api/wp/discover');
        if (!res.ok) throw new Error();
        const data = await res.json();
        showSearchedNetwork('wp-discovery-subnet', data.subnet, data.complete);
        const existing = new Map(Object.values(wpPresentersConfig).map(wp => [wp.host, wp.name]));
        const devices = (data.found || []).map(d => ({ ip: d.ip, label: d.label || d.model, existing: existing.get(d.ip) }));
        renderDiscoveryList(list, devices, addDiscoveredPresenter);
    } catch (_) {
        list.innerHTML = '<li class="text-sm p-4 text-rose-400 text-center">The scan failed. Check the network connection and try again.</li>';
    } finally {
        button.disabled = false;
        button.innerText = 'Scan network';
    }
}

async function addDiscoveredPresenter({ ip, label }) {
    const name = uniqueName(label || 'New_Web_Presenter', new Set(Object.keys(wpPresentersConfig)));
    try {
        await wpSend('/api/wp/presenters', { name, host: ip, previous_name: '' });
        await loadWpPresenters();
        showToast(`${name} was added.`, 'success');
        return true;
    } catch (error) {
        showToast(`${name} was not added. ${error.message}`, 'error');
        return false;
    }
}

function wpDsSelectOptions(csv, current) {
    const items = (csv || '').split(',').map(s => s.trim()).filter(Boolean);
    if (current && current !== '' && !items.includes(current)) items.unshift(current);
    return items.map(v => `<option translate="no" value="${escAttr(v)}"${v === current ? ' selected' : ''}>${escHtml(v)}</option>`).join('');
}

function wpDsRow(label, value) {
    if (value === undefined || value === null || value === '') return '';
    return `<div class="flex justify-between"><span class="text-slate-500">${escHtml(label)}</span><span class="text-slate-100 text-right">${escHtml(String(value))}</span></div>`;
}

async function wpOpenSettings(host) {
    const modal = document.getElementById('wp-settings-modal');
    const hostLabel = document.getElementById('wp-settings-host');
    const content = document.getElementById('wp-settings-content');
    hostLabel.textContent = host;
    content.innerHTML = '<div class="text-slate-500">Loading settings...</div>';
    modal.classList.remove('hidden');

    const url = wpApiUrl(`/api/wp/${encodeURIComponent(host)}/settings`);
    try {
        const res = await fetch(url);
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            content.innerHTML = `<div class="text-rose-400">${escHtml(data.detail || 'Failed to load settings')}</div>`;
            return;
        }
        const data = await res.json();
        const s = data.settings || {};
        const idn = data.identity || {};
        const ver = data.version || {};
        const state = data.state || {};
        const net = data.network || {};
        const audio = data.audio || {};
        const ui = data.ui || {};
        // Stash the streaming state so the save handler can guard live devices.
        window.wpDsState = state;
        window.wpDsSettings = s;

        let html = '';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Device</div>';
        html += wpDsRow('Model', idn.Model);
        html += wpDsRow('Name', idn.Label);
        html += wpDsRow('Unique ID', idn['Unique ID']);
        html += wpDsRow('Software release', ver['Software Release']);
        html += wpDsRow('Software version', ver['Software Version']);
        html += wpDsRow('Hardware version', ver['Hardware Version']);

        html += '<div class="border-t border-slate-800 my-3"></div>';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Stream state</div>';
        html += wpDsRow('Status', state.status);
        html += wpDsRow('Bitrate', state.bitrate ? formatBitrate(state.bitrate) : '');
        html += wpDsRow('Duration', state.duration);
        html += wpDsRow('Cache used', state.cache_used);

        html += '<div class="border-t border-slate-800 my-3"></div>';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Network</div>';
        html += wpDsRow('Number of interfaces', net['Interface Count']);
        html += wpDsRow('Default interface', net['Default Interface']);

        html += '<div class="border-t border-slate-800 my-3"></div>';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Name</div>';
        html += `<div class="mt-2"><input id="wpds-label" value="${escAttr(idn.Label || '')}" class="ec-input"></div>`;
        html += `<button onclick="wpSaveDeviceLabel(${jsArg(host)})" class="ec-btn ec-btn--soft ec-btn--sm mt-2">Save name</button>`;

        (data.network_interfaces || []).forEach((ifc, idx) => {
            html += '<div class="border-t border-slate-800 my-3"></div>';
            html += `<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Network interface ${idx}: ${escHtml(ifc.Name || '')}</div>`;
            html += wpDsRow('MAC address', ifc['MAC Address']);
            html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Address</label><select id="wpds-net-dhcp-${idx}" class="ec-input"><option value="true"${ifc['Dynamic IP'] === 'true' ? ' selected' : ''}>Automatic (DHCP)</option><option value="false"${ifc['Dynamic IP'] === 'false' ? ' selected' : ''}>Fixed address</option></select></div>`;
            html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Fixed address (IP/mask)</label><input id="wpds-net-addr-${idx}" value="${escAttr(ifc['Static Addresses'] || '')}" class="ec-input font-mono"></div>`;
            html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Gateway</label><input id="wpds-net-gw-${idx}" value="${escAttr(ifc['Static Gateway'] || '')}" class="ec-input font-mono"></div>`;
            html += `<div class="mt-2"><label class="text-slate-500 block mb-1">DNS servers</label><input id="wpds-net-dns-${idx}" value="${escAttr(ifc['Static DNS Servers'] || '')}" class="ec-input font-mono"></div>`;
            html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Priority</label><input id="wpds-net-prio-${idx}" value="${escAttr(ifc['Priority'] || '')}" class="ec-input"></div>`;
            html += `<button onclick="wpSaveDeviceNetwork(${jsArg(host)}, ${idx})" class="ec-btn ec-btn--soft ec-btn--sm mt-2">Save interface ${idx}</button>`;
        });

        html += '<div class="border-t border-slate-800 my-3"></div>';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Audio</div>';
        html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Audio on the monitor output</label><select id="wpds-audio-source" class="ec-input">${wpDsSelectOptions(audio['Available Monitor Out Audio Sources'], audio['Current Monitor Out Audio Source'])}</select></div>`;
        html += `<button onclick="wpSaveDeviceAudio(${jsArg(host)})" class="ec-btn ec-btn--soft ec-btn--sm mt-2">Save audio</button>`;

        html += '<div class="border-t border-slate-800 my-3"></div>';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Display</div>';
        html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Language</label><select id="wpds-ui-locale" class="ec-input">${wpDsSelectOptions(ui['Available Locales'], ui['Current Locale'])}</select></div>`;
        html += `<div class="mt-2"><label class="text-slate-500 block mb-1">Audio meters</label><select id="wpds-ui-meter" class="ec-input">${wpDsSelectOptions(ui['Available Audio Meters'], ui['Current Audio Meter'])}</select></div>`;
        html += `<button onclick="wpSaveDeviceUi(${jsArg(host)})" class="ec-btn ec-btn--soft ec-btn--sm mt-2">Save display</button>`;

        html += '<div class="border-t border-slate-800 my-3"></div>';
        html += '<div class="text-xs uppercase tracking-wide text-slate-400 font-semibold">Stream settings</div>';
        html += `
            <div class="grid grid-cols-2 gap-2 mt-2">
                <div><label class="text-slate-500 block mb-1">Video mode</label><select id="wpds-videomode" class="ec-input">${wpDsSelectOptions(s['Available Video Modes'], s['Video Mode'])}</select></div>
                <div><label class="text-slate-500 block mb-1">Quality</label><select id="wpds-quality" class="ec-input">${wpDsSelectOptions(s['Available Quality Levels'], s['Current Quality Level'])}</select></div>
                <div><label class="text-slate-500 block mb-1">Platform</label><select id="wpds-platform" class="ec-input">${wpDsSelectOptions([...(s['Available Default Platforms'] || '').split(','), ...(s['Available Custom Platforms'] || '').split(',')].join(','), s['Current Platform'])}</select></div>
                <div><label class="text-slate-500 block mb-1">Server</label><select id="wpds-server" class="ec-input">${wpDsSelectOptions(s['Available Servers'], s['Current Server'])}</select></div>
            </div>
            <div class="mt-2"><label class="text-slate-500 block mb-1">Address</label><input id="wpds-url" value="${escAttr(s['Current URL'] || '')}" class="ec-input font-mono"></div>
            <div class="mt-2"><label class="text-slate-500 block mb-1">Stream key</label><input id="wpds-key" type="password" autocomplete="off" value="${escAttr(s['Stream Key'] || '')}" class="ec-input font-mono"></div>
            <div class="mt-2"><label class="text-slate-500 block mb-1">Password</label><input id="wpds-password" type="password" value="${escAttr(s['Password'] || '')}" class="ec-input font-mono"></div>
        `;

        html += '<div class="flex gap-2 mt-4">';
        html += `<button onclick="wpSaveDeviceSettings(${jsArg(host)})" class="ec-btn ec-btn--soft ec-btn--sm flex-1">Save stream settings</button>`;
        html += `<button onclick="wpOpenSettings(${jsArg(host)})" class="ec-btn ec-btn--sm">Refresh</button>`;
        html += '</div>';
        html += '<p id="wpds-result" class="text-xs text-slate-400 mt-2 whitespace-pre-wrap"></p>';

        content.innerHTML = html;
    } catch (_) {
        content.innerHTML = '<div class="text-rose-400">Could not reach device.</div>';
    }
}

async function wpSaveDeviceSettings(host) {
    const resultEl = document.getElementById('wpds-result');
    const getVal = id => { const el = document.getElementById(id); return el ? el.value.trim() : ''; };
    const payload = {
        'Video Mode': getVal('wpds-videomode'),
        'Current Platform': getVal('wpds-platform'),
        'Current Server': getVal('wpds-server'),
        'Current Quality Level': getVal('wpds-quality'),
        'Current URL': getVal('wpds-url'),
        'Stream Key': getVal('wpds-key'),
        'Password': getVal('wpds-password'),
    };
    // Only send what was changed. The device may show a password as stars, which must not replace it.
    const cleaned = Object.fromEntries(Object.entries(payload)
        .filter(([name, value]) => value !== '' && value !== String(window.wpDsSettings?.[name] || '')));
    if (Object.keys(cleaned).length === 0) {
        if (resultEl) resultEl.textContent = 'Nothing was changed.';
        return;
    }
    // Guard against disrupting a live broadcast: if the device is currently
    // streaming, require an explicit confirmation before we override it.
    const streaming = ['connecting', 'streaming', 'flushing', 'interrupted']
        .includes(String((window.wpDsState || {}).status || '').trim().toLowerCase());
    if (streaming) {
        const ok = await askUser(
            'This device is live. Changing the stream settings may interrupt the broadcast.',
            { confirmLabel: 'Change anyway', danger: true }
        );
        if (!ok) {
            if (resultEl) resultEl.textContent = 'Cancelled: device is live.';
            return;
        }
        cleaned.force = true;
    }
    const url = wpApiUrl(`/api/wp/${encodeURIComponent(host)}/settings`);
    if (resultEl) resultEl.textContent = 'Saving...';
    try {
        const res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(cleaned) });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            if (resultEl) resultEl.textContent = `Save failed: ${data.detail || 'device rejected settings'}`;
            showToast('Save failed', 'error');
            return;
        }
        if (resultEl) resultEl.textContent = 'Saved. Reloading current values...';
        if (data.ignored?.length > 0) {
            showToast(`Not accepted by the device: ${data.ignored.map(translateText).join(', ')}.`, 'error', 10000);
        } else {
            showToast(`Settings saved to ${wpDeviceName(host)}`, 'success');
        }
        // Reload to reflect applied values (note: device may mask password).
        setTimeout(() => wpOpenSettings(host), 600);
    } catch (e) {
        if (resultEl) resultEl.textContent = 'Save request failed.';
        showToast('Save request failed', 'error');
    }
}

async function wpPostDeviceSection(host, section, payload) {
    const url = wpApiUrl(`/api/wp/${encodeURIComponent(host)}/${section}`);
    const resultEl = document.getElementById('wpds-result');
    if (resultEl) resultEl.textContent = 'Saving...';
    try {
        const res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            if (resultEl) resultEl.textContent = `Save failed: ${data.detail || 'device rejected settings'}`;
            showToast('Save failed', 'error');
            return;
        }
        if (resultEl) resultEl.textContent = 'Saved. Reloading current values...';
        showToast(`Saved to ${wpDeviceName(host)}`, 'success');
        setTimeout(() => wpOpenSettings(host), 600);
    } catch (e) {
        if (resultEl) resultEl.textContent = 'Save request failed.';
        showToast('Save request failed', 'error');
    }
}

async function wpSaveDeviceLabel(host) {
    const el = document.getElementById('wpds-label');
    if (!el) return;
    const label = el.value.trim();
    if (!label) { showToast('Label is empty', 'warning'); return; }
    await wpPostDeviceSection(host, 'label', { label });
}

async function wpSaveDeviceNetwork(host, idx) {
    if (!await askUser(
        `Change the network settings of ${wpDeviceName(host)}? A stream in progress may be cut off, and the device can get another address.`,
        { confirmLabel: 'Change', danger: true }
    )) return;
    const getVal = id => { const el = document.getElementById(id); return el ? el.value.trim() : ''; };
    const payload = {
        index: idx,
        force: true, // The question above has warned about a stream in progress.
        'Dynamic IP': getVal(`wpds-net-dhcp-${idx}`),
        'Static Addresses': getVal(`wpds-net-addr-${idx}`),
        'Static Gateway': getVal(`wpds-net-gw-${idx}`),
        'Static DNS Servers': getVal(`wpds-net-dns-${idx}`),
        'Priority': getVal(`wpds-net-prio-${idx}`),
    };
    await wpPostDeviceSection(host, 'network', payload);
}

async function wpSaveDeviceAudio(host) {
    const el = document.getElementById('wpds-audio-source');
    if (!el) return;
    await wpPostDeviceSection(host, 'audio', { 'Current Monitor Out Audio Source': el.value });
}

async function wpSaveDeviceUi(host) {
    const locale = document.getElementById('wpds-ui-locale');
    const meter = document.getElementById('wpds-ui-meter');
    if (!locale || !meter) return;
    await wpPostDeviceSection(host, 'ui', { 'Current Locale': locale.value, 'Current Audio Meter': meter.value });
}

function closeWpSettings() {
    document.getElementById('wp-settings-modal').classList.add('hidden');
}

// --- Stream Platform URL Presets ---
const STREAM_PLATFORM_PRESETS = {
    'YouTube': {
        primary: 'rtmp://a.rtmp.youtube.com/live2',
        backup: 'rtmp://b.rtmp.youtube.com/live2',
    },
    'Twitch': {
        primary: 'rtmp://live.twitch.tv/app',
        backup: 'rtmp://live-backup.twitch.tv/app',
    },
    'Facebook': {
        primary: 'rtmps://live-api-s.facebook.com:443/rtmp',
        backup: '',
    },
    'Restream.IO': {
        primary: 'rtmp://live.restream.io/live',
        backup: 'rtmp://live-2.restream.io/live',
    },
};

function wpApplyPlatformPreset() {
    const platform = document.getElementById('wp-cfg-platform').value;
    const preset = STREAM_PLATFORM_PRESETS[platform];
    if (!preset) {
        showToast('There are no standard addresses for this platform. Enter them by hand.', 'info');
        return;
    }
    const primaryUrl = document.getElementById('wp-cfg-primary-url');
    const backupUrl = document.getElementById('wp-cfg-backup-url');
    if (primaryUrl && preset.primary) primaryUrl.value = preset.primary;
    if (backupUrl && preset.backup) backupUrl.value = preset.backup;
    const s = document.getElementById('wp-cfg-status');
    if (s) { s.textContent = `Addresses for ${platform} filled in`; s.className = 'text-xs text-emerald-400 mt-2'; }
}

// --- Profile Selection & Field Locking ---
let activeProfileName = '';
let editingProfileName = ''; // Save updates this profile. Empty: Save stores the active stream settings.

async function wpFetchProfile(name) {
    try {
        const res = await wpFetch('/api/wp/profiles');
        if (!res.ok) throw new Error();
        const profile = (await res.json()).find(p => p.name === name);
        if (profile?.settings) return profile;
        showToast('Profile not found', 'error');
    } catch (_) {
        showToast('Failed to load profile', 'error');
    }
    return null;
}

function setStreamFormStatus(message, tone = 'text-slate-400') {
    const status = document.getElementById('wp-cfg-status');
    if (!status) return;
    status.textContent = message;
    status.className = `text-xs ${tone} mt-2`;
}

/** Put settings from a profile, an event or the active stream into the form. */
function wpFillStreamForm(settings) {
    const setVal = (id, value) => { document.getElementById(id).value = value; };
    const stream = streamSettingsForEvent(settings);
    const srt = stream.protocol === 'srt';
    setVal('wp-cfg-title', settings.title || settings.event_id || '');
    setVal('wp-cfg-platform', settings.platform || 'Custom');
    setVal('wp-cfg-quality', settings.quality || 'Streaming Medium');
    setVal('wp-cfg-video-mode', settings.video_mode || 'Auto');
    setVal('wp-cfg-protocol', stream.protocol);
    setVal('wp-cfg-primary-url', srt ? '' : stream.primary_url);
    setVal('wp-cfg-primary-key', srt ? '' : stream.primary_key);
    setVal('wp-cfg-backup-url', srt ? '' : stream.backup_url);
    setVal('wp-cfg-backup-key', srt ? '' : stream.backup_key);
    setVal('wp-cfg-srt-primary', srt ? stream.primary_url : '');
    setVal('wp-cfg-srt-passphrase', srt ? stream.primary_key : '');
    setVal('wp-cfg-srt-backup', srt ? stream.backup_url : '');
    setVal('wp-cfg-srt-backup-passphrase', srt ? stream.backup_key : '');
    wpOnProtocolChanged();
}

/** Show which profile the form holds, and whether Save changes that profile. */
function wpSetFormProfile(name, editing = false) {
    activeProfileName = name;
    editingProfileName = editing ? name : '';
    document.getElementById('wp-cfg-profile').value = name;
    document.getElementById('btn-wp-edit-profile').disabled = !name || editing;
    document.getElementById('btn-wp-detach-profile').disabled = !name;
    document.getElementById('btn-wp-save-stream').textContent = editing ? 'Save profile' : 'Save';
    if (name && !editing) wpLockFormFields();
    else wpUnlockFormFields();
}

async function wpOnProfileSelected() {
    const name = document.getElementById('wp-cfg-profile').value;
    if (!name) {
        wpSetFormProfile('');
        setStreamFormStatus('');
        return;
    }
    const profile = await wpFetchProfile(name);
    if (!profile) {
        wpSetFormProfile(activeProfileName, !!editingProfileName);
        return;
    }
    wpFillStreamForm(profile.settings);
    wpSetFormProfile(name);
    setStreamFormStatus(`Loaded profile: ${name}`, 'text-brand-400');
}

function wpLockFormFields() {
    const fields = document.querySelectorAll('#wp-cfg-protocol, #wp-cfg-platform, #wp-cfg-quality, #wp-cfg-video-mode, #wp-cfg-primary-url, #wp-cfg-primary-key, #wp-cfg-backup-url, #wp-cfg-backup-key, #wp-cfg-srt-primary, #wp-cfg-srt-passphrase, #wp-cfg-srt-backup, #wp-cfg-srt-backup-passphrase');
    fields.forEach(f => { f.disabled = true; f.classList.add('opacity-60'); });
}

function wpUnlockFormFields() {
    const fields = document.querySelectorAll('#wp-cfg-protocol, #wp-cfg-platform, #wp-cfg-quality, #wp-cfg-video-mode, #wp-cfg-primary-url, #wp-cfg-primary-key, #wp-cfg-backup-url, #wp-cfg-backup-key, #wp-cfg-srt-primary, #wp-cfg-srt-passphrase, #wp-cfg-srt-backup, #wp-cfg-srt-backup-passphrase');
    fields.forEach(f => { f.disabled = false; f.classList.remove('opacity-60'); });
}

function wpDetachProfile() {
    wpSetFormProfile('');
    setStreamFormStatus('Fields unlocked. Changes no longer follow the profile.');
}

function wpOnProtocolChanged() {
    const protocol = document.getElementById('wp-cfg-protocol').value;
    const rtmpFields = document.getElementById('wp-cfg-rtmp-fields');
    const srtFields = document.getElementById('wp-cfg-srt-fields');
    if (protocol === 'srt') {
        rtmpFields.classList.add('hidden');
        srtFields.classList.remove('hidden');
    } else {
        rtmpFields.classList.remove('hidden');
        srtFields.classList.add('hidden');
    }
}

async function wpLoadActiveToForm() {
    try {
        const res = await wpFetch('/api/wp/active');
        if (!res.ok) throw new Error();
        const active = await res.json();
        wpFillStreamForm(active);
        wpSetFormProfile('');
        setStreamFormStatus('Loaded the current settings', 'text-emerald-400');
        if (active.stream_profile) {
            document.getElementById('wp-cfg-profile').value = active.stream_profile;
            await wpOnProfileSelected();
        }
    } catch (_) {
        setStreamFormStatus('The current settings could not be loaded', 'text-rose-400');
    }
}

function wpCollectStreamConfig() {
    const protocol = document.getElementById('wp-cfg-protocol').value;
    const config = {
        title: document.getElementById('wp-cfg-title').value.trim(),
        platform: document.getElementById('wp-cfg-platform').value,
        quality: document.getElementById('wp-cfg-quality').value,
        video_mode: document.getElementById('wp-cfg-video-mode').value,
        protocol: protocol,
    };

    if (protocol === 'srt') {
        config.srt_primary = document.getElementById('wp-cfg-srt-primary').value.trim();
        config.srt_passphrase = document.getElementById('wp-cfg-srt-passphrase').value.trim();
        config.srt_backup = document.getElementById('wp-cfg-srt-backup').value.trim();
        config.srt_backup_passphrase = document.getElementById('wp-cfg-srt-backup-passphrase').value.trim();
    } else {
        config.primary_url = document.getElementById('wp-cfg-primary-url').value.trim();
        config.primary_key = document.getElementById('wp-cfg-primary-key').value.trim();
        config.backup_url = document.getElementById('wp-cfg-backup-url').value.trim();
        config.backup_key = document.getElementById('wp-cfg-backup-key').value.trim();
    }
    return config;
}

async function wpSaveStreamConfig() {
    const settings = wpCollectStreamConfig();
    try {
        if (editingProfileName) {
            const name = editingProfileName;
            await wpSend('/api/wp/profiles', { name, settings });
            loadWpProfiles();
            wpRefreshAllProfileSelects();
            wpSetFormProfile(name);
            setStreamFormStatus(`Profile "${name}" updated`, 'text-emerald-400');
            showToast(`Profile "${name}" updated`, 'success');
            return;
        }
        // Keep the quality and the other choices in the form, and only take over the address and key.
        const platform = pluginName === 'youtube' ? { platform: 'YouTube', protocol: 'rtmp' } : {};
        await wpSend('/api/wp/active', { ...wpCollectStreamConfig(), ...platform, ...settings });
        setStreamFormStatus('Saved', 'text-emerald-400');
        showToast('Stream settings saved', 'success');
    } catch (error) {
        setStreamFormStatus('Save failed', 'text-rose-400');
        showToast(`Nothing was saved. ${error.message}`, 'error');
    }
}

function setTextIfExists(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

// --- Stream Profiles ---
async function loadWpProfiles() {
    const url = wpApiUrl(`/api/wp/profiles`);
    try {
        const res = await fetch(url);
        const profiles = await res.json();

        // Update profiles container
        const container = document.getElementById('wp-profiles-container');
        if (container) {
            if (!Array.isArray(profiles) || profiles.length === 0) {
                container.innerHTML = '<div class="text-slate-500">No profiles saved.</div>';
            } else {
                container.innerHTML = '';
                profiles.forEach(p => {
                    const row = document.createElement('div');
                    row.className = 'flex items-center justify-between px-2 py-1.5 rounded hover:bg-slate-800 transition';
                    const s = p.settings || {};
                    const desc = [s.platform, s.quality, s.video_mode, s.protocol || 'rtmp'].filter(Boolean).join(' · ');
                    row.innerHTML = `
                        <div class="flex-1 min-w-0">
                            <span class="text-slate-100" translate="no">${escHtml(p.name)}</span>
                            <span class="text-xs text-slate-500 ml-2">${escHtml(desc)}</span>
                            ${p.stagewire ? '<span class="ml-2 text-xs text-brand-400">From Stagewire</span>' : ''}
                        </div>
                        <div class="flex gap-1 ml-2 shrink-0">
                            <button onclick="wpOpenApplyProfilePopup(${jsArg(p.name)})" class="ec-btn ec-btn--soft ec-btn--sm">Apply ▸</button>
                            <button onclick="wpEditProfile(${jsArg(p.name)})" class="ec-btn ec-btn--sm">Edit</button>
                            <button onclick="wpDeleteProfile(${jsArg(p.name)})" class="ec-btn ec-btn--soft ec-btn--danger ec-btn--sm">Delete</button>
                        </div>
                    `;
                    container.appendChild(row);
                });
            }
        }

        // Update config profile selector
        const configSelect = document.getElementById('wp-cfg-profile');
        if (configSelect) {
            const currentVal = configSelect.value;
            configSelect.innerHTML = '<option value="">None</option>';
            (Array.isArray(profiles) ? profiles : []).forEach(p => {
                const opt = document.createElement('option');
                opt.value = p.name;
                opt.textContent = p.name;
                opt.translate = false;
                configSelect.appendChild(opt);
            });
            configSelect.value = currentVal;
        }
    } catch (_) {}
}

async function wpSaveAsProfile() {
    const name = await askUser('Name of the new profile:', { confirmLabel: 'Save', input: '' });
    if (!name) return;
    try {
        await wpSend('/api/wp/profiles', { name, settings: wpCollectStreamConfig() });
        loadWpProfiles();
        wpRefreshAllProfileSelects();
        showToast(`Profile "${name}" saved`, 'success');
    } catch (error) { showToast(`The profile was not saved. ${error.message}`, 'error'); }
}

async function wpEditProfile(name) {
    const profile = await wpFetchProfile(name);
    if (!profile) return;
    wpFillStreamForm(profile.settings);
    wpSetFormProfile(name, true);
    setStreamFormStatus(`Editing profile "${name}". Save profile stores your changes.`, 'text-amber-400');
}

function wpEditCurrentProfile() {
    if (activeProfileName) wpEditProfile(activeProfileName);
}

// --- Apply Profile to a Chosen Target (popup) ---
let wpApProfileName = '';

function wpOpenApplyProfilePopup(name) {
    wpApProfileName = name;
    const label = document.getElementById('wp-ap-profile-name');
    if (label) label.textContent = name;
    const targetSel = document.getElementById('wp-ap-target');
    if (targetSel) targetSel.value = 'all';
    wpConfigureApTarget();
    const modal = document.getElementById('wp-ap-modal');
    if (modal) modal.classList.remove('hidden');
}

function wpConfigureApTarget() {
    const scope = document.getElementById('wp-ap-target').value;
    const showRole = (scope === 'primary' || scope === 'backup' || scope === 'rolestage');
    const showStage = (scope === 'stage' || scope === 'rolestage');
    const showDevice = (scope === 'device');
    document.getElementById('wp-ap-role-row').classList.toggle('hidden', !showRole);
    document.getElementById('wp-ap-stage-row').classList.toggle('hidden', !showStage);
    document.getElementById('wp-ap-device-row').classList.toggle('hidden', !showDevice);

    if (showStage) {
        const stages = new Set(Object.values(wpPresentersConfig).map(p => p.stage).filter(Boolean));
        const stageSelect = document.getElementById('wp-ap-stage');
        const current = stageSelect.value;
        stageSelect.innerHTML = '<option value="">Select stage...</option>';
        stages.forEach(s => { const opt = document.createElement('option'); opt.value = s; opt.translate = false; opt.textContent = s; stageSelect.appendChild(opt); });
        stageSelect.value = current;
    }
    if (showDevice) {
        const deviceSelect = document.getElementById('wp-ap-devices');
        deviceSelect.innerHTML = '';
        Object.keys(wpPresentersConfig).forEach(name => {
            const opt = document.createElement('option');
            opt.value = wpPresentersConfig[name].host;
            opt.textContent = name;
            opt.translate = false;
            deviceSelect.appendChild(opt);
        });
    }
}

async function wpApplyProfileWithTarget() {
    const scope = document.getElementById('wp-ap-target').value;
    const role = document.getElementById('wp-ap-role').value;
    const stage = document.getElementById('wp-ap-stage').value;
    const deviceSelect = document.getElementById('wp-ap-devices');
    const hosts = Array.from(deviceSelect.selectedOptions).map(o => o.value).filter(Boolean);
    const built = wpBuildTargetFromControls(scope, role, stage, hosts);
    if (!built) return;
    const target = built.target;

    if (scope !== 'device' && !await askUser(`Send the profile "${wpApProfileName}" to all matching devices?`, { confirmLabel: 'Send' })) return;

    try {
        const data = await wpSend('/api/wp/profiles/apply', { profile: wpApProfileName, target });
        const results = data.results || [];
        setTextIfExists('wp-ap-result', wpReportResults(`Profile "${wpApProfileName}" sent`, results));
        if (results.length > 0 && results.every(result => result.status === 'applied')) setTimeout(wpCloseApModal, 600);
    } catch (error) {
        setTextIfExists('wp-ap-result', error.message);
        showToast(error.message, 'error');
    }
}

function wpCloseApModal() {
    const modal = document.getElementById('wp-ap-modal');
    if (modal) modal.classList.add('hidden');
    const resultEl = document.getElementById('wp-ap-result');
    if (resultEl) resultEl.textContent = '';
}

async function wpDeleteProfile(name) {
    if (!await askUser(`Delete the profile "${name}"?`, { confirmLabel: 'Delete', danger: true })) return;
    try {
        await wpSend(`/api/wp/profiles/${encodeURIComponent(name)}`, undefined, 'DELETE');
        if (activeProfileName === name) wpDetachProfile();
        loadWpProfiles();
        wpRefreshAllProfileSelects();
        showToast(`Profile "${name}" deleted`, 'success');
    } catch (error) { showToast(`The profile was not deleted. ${error.message}`, 'error'); }
}

// --- WP Key Plugins ---
async function loadWpKeyPlugins() {
    const url = wpApiUrl(`/api/wp/plugins/keys`);
    try {
        const res = await fetch(url);
        wpKeyPlugins = await res.json();
        const select = document.getElementById('wp-key-plugin-select');
        if (!select) return;
        select.innerHTML = '<option value="">Choose where to fetch from...</option>';
        wpKeyPlugins.forEach(p => {
            const opt = document.createElement('option');
            opt.value = p.name;
            opt.textContent = p.label;
            select.appendChild(opt);
        });
        if (!select.dataset.bound) {
            select.addEventListener('change', () => {
                const ytConfig = document.getElementById('wp-youtube-config');
                if (ytConfig) ytConfig.classList.toggle('hidden', select.value !== 'youtube');
                if (select.value === 'youtube') loadYoutubeConfig();
            });
            select.dataset.bound = 'true';
        }
    } catch (_) {}
}

// --- Apply Settings to All Events ---
function wpLoadApplyProfileSelect() {
    const select = document.getElementById('wp-apply-profile-select');
    if (!select) return;
    const url = wpApiUrl(`/api/wp/profiles`);
    fetch(url).then(r => r.json()).then(profiles => {
        select.innerHTML = '<option value="">Choose a profile...</option>';
        (Array.isArray(profiles) ? profiles : []).forEach(p => {
            const opt = document.createElement('option');
            opt.value = p.name;
            opt.textContent = p.name;
            opt.translate = false;
            select.appendChild(opt);
        });
    }).catch(() => {});
}

/** Turn stream settings into the fields that a schedule event stores. */
function streamSettingsForEvent(settings) {
    const srt = settings.protocol === 'srt';
    const pick = (srtKey, key) => (srt && settings[srtKey]) || settings[key] || '';
    return {
        protocol: settings.protocol || 'rtmp',
        platform: settings.platform || '',
        quality: settings.quality || '',
        video_mode: settings.video_mode || '',
        primary_url: pick('srt_primary', 'primary_url'),
        primary_key: pick('srt_passphrase', 'primary_key'),
        backup_url: pick('srt_backup', 'backup_url'),
        backup_key: pick('srt_backup_passphrase', 'backup_key'),
    };
}

async function applyStreamToAllEvents(settings, profileName) {
    mergeVisibleRowsIntoCache();
    const fields = { ...streamSettingsForEvent(settings), stream_profile: profileName };
    scheduleDataCache = scheduleDataCache.map(item => ({ ...item, ...fields }));
    scheduleHasUnsavedChanges = true;
    renderActiveScheduleMatrix();
    if (await saveScheduleNow()) {
        const count = scheduleDataCache.length;
        showToast(profileName ? `Profile "${profileName}" now applies to ${count} events.` : `The stream settings now apply to ${count} events.`, 'success');
    }
}

async function wpApplyConfigToAllEvents() {
    if (!await askUser(`Use these stream settings for all ${scheduleDataCache.length} events? Their own stream settings are replaced.`, { confirmLabel: 'Use for all' })) return;
    await applyStreamToAllEvents(wpCollectStreamConfig(), '');
}

async function wpApplyProfileToAllEvents() {
    const name = document.getElementById('wp-apply-profile-select')?.value;
    if (!name) { showToast('Select a profile first', 'warning'); return; }
    const profile = await wpFetchProfile(name);
    if (!profile) return;
    if (!await askUser(`Use the profile "${name}" for all ${scheduleDataCache.length} events? Their own stream settings are replaced.`, { confirmLabel: 'Use for all' })) return;
    await applyStreamToAllEvents(profile.settings, name);
}

// --- Schedule Row Stream Fields Toggle ---
function wpOnRowProtocolChanged(selectEl) {
    const row = selectEl.closest('.schedule-row-item');
    if (!row) return;
    const protocol = selectEl.value;
    const fields = row.querySelector('.sch-stream-fields');
    if (!fields) return;

    fields.querySelectorAll('label').forEach(label => {
        const input = label.querySelector('input, select');
        if (!input) return;
        const isRtmp = input.classList.contains('sch-primary-url') || input.classList.contains('sch-primary-key') ||
                        input.classList.contains('sch-backup-url') || input.classList.contains('sch-backup-key');
        const isSrt = input.classList.contains('sch-srt-primary') || input.classList.contains('sch-srt-passphrase') ||
                      input.classList.contains('sch-srt-backup') || input.classList.contains('sch-srt-backup-passphrase');
        if (isRtmp) {
            label.style.display = protocol === 'srt' ? 'none' : '';
            label.classList.toggle('hidden', protocol === 'srt');
        }
        if (isSrt) {
            label.style.display = protocol === 'rtmp' ? 'none' : '';
            label.classList.toggle('hidden', protocol === 'rtmp');
        }
    });
}

function wpOnRowProfileChanged(selectEl) {
    const row = selectEl.closest('.schedule-row-item');
    if (!row) return;
    const profileName = selectEl.value;
    const fields = row.querySelector('.sch-stream-fields');

    if (!profileName) {
        if (fields) {
            fields.querySelectorAll('input:not(.sch-stream-profile), select:not(.sch-stream-profile)').forEach(f => {
                f.disabled = false;
                f.classList.remove('opacity-60');
            });
        }
        return;
    }

    const url = wpApiUrl(`/api/wp/profiles`);
    fetch(url).then(r => r.json()).then(profiles => {
        const profile = profiles.find(p => p.name === profileName);
        if (!profile || !profile.settings) return;
        const s = profile.settings;

        const setVal = (cls, val) => { const el = row.querySelector(cls); if (el) el.value = val || ''; };

        setVal('.sch-protocol', s.protocol || 'rtmp');
        setVal('.sch-platform', s.platform || '');
        setVal('.sch-quality', s.quality || '');
        setVal('.sch-video-mode', s.video_mode || '');
        const stream = streamSettingsForEvent(s);
        setVal('.sch-primary-url', stream.primary_url);
        setVal('.sch-primary-key', stream.primary_key);
        setVal('.sch-backup-url', stream.backup_url);
        setVal('.sch-backup-key', stream.backup_key);
        setVal('.sch-srt-primary', stream.primary_url);
        setVal('.sch-srt-passphrase', stream.primary_key);
        setVal('.sch-srt-backup', stream.backup_url);
        setVal('.sch-srt-backup-passphrase', stream.backup_key);

        // Toggle field visibility based on protocol
        const protocolSelect = row.querySelector('.sch-protocol');
        if (protocolSelect) wpOnRowProtocolChanged(protocolSelect);

        // Disable stream fields (not the profile dropdown itself)
        if (fields) {
            fields.querySelectorAll('input, select').forEach(f => {
                if (f.classList.contains('sch-stream-profile')) return;
                f.disabled = true;
                f.classList.add('opacity-60');
            });
        }
        mergeVisibleRowsIntoCache();
        requestScheduleSaveDebounced();
    }).catch(() => showToast('The profile could not be loaded. Choose it again.', 'error'));
}

// --- Bulk Stream Assignment ---
function wpOnPushTargetChanged() {
    const target = document.getElementById('wp-push-target').value;
    const showRole = (target === 'primary' || target === 'backup' || target === 'rolestage');
    const showStage = (target === 'stage' || target === 'rolestage');
    const showDevice = (target === 'device');
    document.getElementById('wp-push-role-row').classList.toggle('hidden', !showRole);
    document.getElementById('wp-push-stage-row').classList.toggle('hidden', !showStage);
    document.getElementById('wp-push-device-row').classList.toggle('hidden', !showDevice);

    if (showStage) {
        const stages = new Set(Object.values(wpPresentersConfig).map(p => p.stage).filter(Boolean));
        const stageSelect = document.getElementById('wp-push-stage');
        const current = stageSelect.value;
        stageSelect.innerHTML = '<option value="">Select stage...</option>';
        stages.forEach(s => { const opt = document.createElement('option'); opt.value = s; opt.translate = false; opt.textContent = s; stageSelect.appendChild(opt); });
        stageSelect.value = current;
    }
    if (showDevice) {
        const deviceSelect = document.getElementById('wp-push-devices');
        deviceSelect.innerHTML = '';
        Object.keys(wpPresentersConfig).forEach(name => {
            const opt = document.createElement('option');
            opt.value = wpPresentersConfig[name].host;
            opt.textContent = name;
            opt.translate = false;
            deviceSelect.appendChild(opt);
        });
    }
}

// Build the `target` filter dict expected by POST /api/wp/profiles/apply from
// the chosen scope + role/stage/host controls. Returns null (with a toast) if
// the selection is incomplete.
function wpBuildTargetFromControls(scope, role, stage, hosts) {
    const target = {};
    if (scope === 'all') {
        // no filters
    } else if (scope === 'primary') {
        target.role = 'primary';
    } else if (scope === 'backup') {
        target.role = 'backup';
    } else if (scope === 'stage') {
        if (!stage) { showToast('Select a stage', 'warning'); return null; }
        target.stage = stage;
    } else if (scope === 'rolestage') {
        if (!stage) { showToast('Select a stage', 'warning'); return null; }
        target.role = role;
        target.stage = stage;
    } else if (scope === 'device') {
        if (!hosts || hosts.length === 0) { showToast('Select at least one device', 'warning'); return null; }
        target.hosts = hosts;
    }
    return { target, scope };
}

async function wpPushToTarget() {
    const scope = document.getElementById('wp-push-target').value;
    const profileName = document.getElementById('wp-push-profile').value;
    const stage = document.getElementById('wp-push-stage').value;
    const role = document.getElementById('wp-push-role').value;
    const deviceSelect = document.getElementById('wp-push-devices');
    const hosts = Array.from(deviceSelect.selectedOptions).map(o => o.value).filter(Boolean);
    const built = wpBuildTargetFromControls(scope, role, stage, hosts);
    if (!built) return;
    const target = built.target;

    let payload;
    if (profileName) {
        payload = { profile: profileName, target };
    } else {
        const config = wpCollectStreamConfig();
        if (Object.keys(config).length === 0) { showToast('Configure stream settings first, or pick a profile', 'warning'); return; }
        payload = { settings: config, target };
    }

    // Safety confirmation for broad targets (backend queues live devices).
    if (scope !== 'device' && !await askUser('Send these settings to all matching devices?', { confirmLabel: 'Send' })) return;

    try {
        const data = await wpSend('/api/wp/profiles/apply', payload);
        setTextIfExists('wp-push-result', wpReportResults('Settings sent', data.results));
    } catch (error) {
        setTextIfExists('wp-push-result', error.message);
        showToast(error.message, 'error');
    }
}

function wpPopulatePushProfileSelect() {
    const select = document.getElementById('wp-push-profile');
    if (!select) return;
    loadWpProfilesIntoSelect(select, select.value);
}

async function wpPushEventToDevices(buttonEl) {
    const row = buttonEl.closest('.schedule-row-item');
    if (!row) return;
    const id = (row.querySelector('.sch-id')?.value || '').trim();
    if (!id) { showToast('Give the event a date and time first.', 'warning'); return; }
    const title = row.querySelector('.sch-title').value.trim() || id;
    if (!await askUser(`Send the stream settings of "${title}" to the devices on its stage?`, { confirmLabel: 'Send' })) return;
    if (scheduleSaveDebounceTimer || scheduleHasUnsavedChanges) {
        if (!(await saveScheduleNow())) return;
    }
    try {
        const data = await wpSend(`/api/wp/schedule/${encodeURIComponent(id)}/apply`);
        wpReportResults('Event sent', data.results);
    } catch (error) {
        showToast(error.message, 'error');
    }
}

async function wpSaveAutoApplyEvent(checked) {
    try {
        await wpSend('/api/wp/config', { wp_auto_apply_event: checked });
    } catch (error) {
        document.getElementById('wp-auto-apply-event').checked = !checked;
        showToast(`The setting was not saved. ${error.message}`, 'error');
    }
}

async function wpLoadAutoApplyEvent() {
    const checkbox = document.getElementById('wp-auto-apply-event');
    if (!checkbox) return;
    const url = wpApiUrl(`/api/wp/config`);
    try {
        const res = await fetch(url);
        const data = await res.json();
        checkbox.checked = !!data.wp_auto_apply_event;
    } catch (_) {}
}

function wpDescribeBroadcast(broadcast) {
    if (!broadcast) return '';
    const start = new Date(broadcast.start_time);
    const when = broadcast.is_live ? 'live now' : (Number.isNaN(start.getTime()) ? 'upcoming' : `planned for ${start.toLocaleString()}`);
    return `"${broadcast.title}" (${when})`;
}

async function wpFetchKeys() {
    const select = document.getElementById('wp-key-plugin-select');
    const status = document.getElementById('wp-key-plugin-status');
    const pluginName = select?.value;
    if (!pluginName) { showToast('Choose where to fetch from first', 'warning'); return; }

    if (status) status.textContent = 'Fetching keys...';
    const url = wpApiUrl(`/api/wp/plugins/keys/fetch/${pluginName}`);
    try {
        const res = await fetch(url, { method: 'POST' });
        const data = await res.json();
        if (data.error) {
            if (status) status.textContent = data.error;
            return;
        }
        const { broadcast, ...settings } = data;
        await wpSend('/api/wp/active', settings);
        wpLoadActiveToForm();
        if (status) status.textContent = `Keys loaded for ${wpDescribeBroadcast(broadcast) || `"${data.primary_url || 'custom'}"`}`;
        showToast('Stream keys fetched and applied', 'success');
    } catch (_) {
        if (status) status.textContent = 'Failed to fetch keys.';
    }
}

/** Use the same schedule source on both tabs. */
function applyPluginSelection(name) {
    currentPluginSelection = name;
    localStorage.setItem(PLUGIN_SELECTION_STORAGE_KEY, name);
    updatePluginDetails();
}

function wpUpdateStagedEventHud(id, title) {
    const titleEl = document.getElementById('wp-hud-active-title');
    const active = !!id && id !== 'default';
    titleEl.textContent = active ? title : 'None';
    titleEl.translate = !active;
    document.getElementById('wp-hud-active-id').textContent = active
        ? activeEventHint()
        : 'Recordings are named by date, time and deck.';
    document.getElementById('wp-btn-clear-context').classList.toggle('hidden', !active);
}

function wpClearActiveEvent() {
    return clearActiveEventContext();
}

// --- WP Schedule (uses shared scheduleDataCache) ---

async function reloadSchedule() {
    scheduleDataCache = ensureScheduleRowKeys(await loadScheduleFromApi());
    scheduleDataLoaded = true;
    scheduleHasUnsavedChanges = false;
}

async function loadWpSchedule() {
    try {
        await reloadSchedule();
        wpFilterSchedule();
        wpUpdateStageSelectors();
    } catch (_) {
        wpFilterSchedule();
    }
}

async function loadHyperDeckSchedule() {
    try {
        await reloadSchedule();
    } catch (_) {}
    renderScheduleMatrix(scheduleDataCache, true);
}

function wpUpdateStageSelectors() {
    const stages = new Set(scheduleDataCache.map(e => e.stage).filter(Boolean));
    Object.values(wpPresentersConfig).forEach(p => { if (p.stage) stages.add(p.stage); });

    const datalist = document.getElementById('wp-stage-options');
    if (datalist) {
        datalist.innerHTML = '';
        stages.forEach(s => { const opt = document.createElement('option'); opt.value = s; opt.translate = false; datalist.appendChild(opt); });
    }
    const pushStage = document.getElementById('wp-push-stage');
    const pushScope = document.getElementById('wp-push-target')?.value;
    if (pushStage && (pushScope === 'stage' || pushScope === 'rolestage')) {
        const current = pushStage.value;
        pushStage.innerHTML = '<option value="">Select stage...</option>';
        stages.forEach(s => { const opt = document.createElement('option'); opt.value = s; opt.translate = false; opt.textContent = s; pushStage.appendChild(opt); });
        pushStage.value = current;
    }
}
function wpFilterSchedule() {
    const filter = document.getElementById('wp-schedule-filter')?.value || 'all';
    const container = document.getElementById('wp-schedule-matrix');
    const counter = document.getElementById('wp-schedule-counter');
    if (!container) return;

    scheduleDataCache = ensureScheduleRowKeys(scheduleDataCache);
    let filtered = Array.isArray(scheduleDataCache) ? [...scheduleDataCache] : [];

    if (filter === 'in_scope') {
        filtered = filtered.filter(item => isScheduleItemInScope(item));
    }

    container.innerHTML = '';
    if (filtered.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'text-xs text-slate-500 italic px-1 py-1';
        empty.innerText = filter === 'in_scope' ? 'No events on your stages.' : 'No events yet. Add one below, or fetch a schedule.';
        container.appendChild(empty);
        if (counter) counter.textContent = '0 events';
        return;
    }

    if (counter) {
        if (filter === 'in_scope') {
            counter.textContent = `${filtered.length}/${scheduleDataCache.length} events`;
        } else {
            counter.textContent = `${scheduleDataCache.length} events`;
        }
    }

    const showStreamSettings = activeTab === 'webpresenter';

    filtered.forEach(item => {
        const row = createScheduleRowElement(item);
        container.appendChild(row);

        // Show/hide stream settings based on active tab
        row.querySelectorAll('.wp-stream-toggle').forEach(el => { el.style.display = showStreamSettings ? '' : 'none'; });

        // Re-expand stream settings if they were open before re-render
        const key = row.dataset.rowKey;
        if (showStreamSettings && expandedStreamRows.has(key)) {
            const fields = row.querySelector('.sch-stream-fields');
            const btn = row.querySelector('.sch-stream-button');
            if (fields && btn) {
                fields.style.display = '';
                fields.classList.remove('hidden');
                btn.setAttribute('aria-expanded', 'true');
                const select = fields.querySelector('.sch-stream-profile');
                if (select && select.value) {
                    loadWpProfilesIntoSelect(select, select.value);
                    fields.querySelectorAll('input, select').forEach(f => {
                        if (f.classList.contains('sch-stream-profile')) return;
                        f.disabled = true;
                        f.classList.add('opacity-60');
                    });
                }
                const protocolSelect = fields.querySelector('.sch-protocol');
                if (protocolSelect) wpOnRowProtocolChanged(protocolSelect);
            }
        }
    });
}

function wpStageEvent(idx) {
    const item = scheduleDataCache[idx];
    if (!item) return;

    // Merge any inline edits first
    mergeVisibleRowsIntoCache();
    const merged = scheduleDataCache[idx];

    const config = {
        event_id: merged.id || '',
        title: merged.planned_title || merged.id || '',
        primary_url: merged.primary_url || '',
        primary_key: merged.primary_key || '',
        backup_url: merged.backup_url || '',
        backup_key: merged.backup_key || '',
        quality: merged.quality || '',
        video_mode: merged.video_mode || '',
        platform: merged.platform || '',
        protocol: merged.protocol || 'rtmp',
        stream_profile: merged.stream_profile || '',
    };

    wpSend('/api/wp/active', config).then(() => {
        wpLoadActiveToForm();
        showToast(`Staged: ${merged.planned_title || merged.id || 'event'}`, 'success');
    }).catch(error => showToast(`The event was not loaded. ${error.message}`, 'error'));
}

function wpAddEvent() {
    mergeVisibleRowsIntoCache();
    scheduleDataCache.push({
        id: `evt_${Date.now()}`,
        planned_title: '',
        start_time: '',
        stage: '',
        primary_key: '',
        primary_url: '',
    });
    wpFilterSchedule();
    // Scroll to the new row and focus the title field
    const container = document.getElementById('wp-schedule-matrix');
    if (container) {
        const lastRow = container.lastElementChild;
        if (lastRow) {
            lastRow.scrollIntoView({behavior: 'smooth', block: 'end'});
            const titleInput = lastRow.querySelector('.sch-title');
            if (titleInput) titleInput.focus();
        }
    }
}

async function wpSaveSchedule() {
    mergeVisibleRowsIntoCache();
    scheduleHasUnsavedChanges = true;
    renderActiveScheduleMatrix();
    if (await saveScheduleNow()) showToast('Schedule saved', 'success');
}

// --- YouTube Config ---
let youtubeSavedClientId = ''; // Set once a client secret is stored for it.

function youtubeSecretHint() {
    const clientId = document.getElementById('yt-client-id').value.trim();
    const saved = !!youtubeSavedClientId && clientId === youtubeSavedClientId;
    document.getElementById('yt-client-secret').placeholder = saved
        ? 'Client Secret (saved, leave empty to keep it)'
        : 'Client Secret';
    return saved;
}

async function loadYoutubeConfig() {
    const url = wpApiUrl(`/api/wp/plugins/keys/youtube/config`);
    try {
        const res = await fetch(url);
        const data = await res.json();
        document.getElementById('yt-client-id').value = data.client_id || '';
        document.getElementById('yt-client-secret').value = '';
        youtubeSavedClientId = data.configured ? data.client_id : '';
        youtubeSecretHint();
        const status = document.getElementById('yt-config-status');
        if (data.configured) {
            status.textContent = 'Saved. You can sign in now.';
            status.className = 'text-xs text-emerald-400';
        } else {
            status.textContent = 'Enter Client ID and Secret first';
            status.className = 'text-xs text-slate-500';
        }
    } catch (_) {}
}

async function saveYoutubeConfig() {
    const clientId = document.getElementById('yt-client-id').value.trim();
    const clientSecret = document.getElementById('yt-client-secret').value.trim();
    const status = document.getElementById('yt-config-status');

    if (!clientId || (!clientSecret && !youtubeSecretHint())) {
        showToast('Client ID and Client Secret are required', 'warning');
        return false;
    }

    try {
        await wpSend('/api/wp/plugins/keys/youtube/config', { client_id: clientId, client_secret: clientSecret });
    } catch (error) {
        showToast(`The YouTube credentials were not saved. ${error.message}`, 'error');
        return false;
    }
    youtubeSavedClientId = clientId;
    document.getElementById('yt-client-secret').value = '';
    youtubeSecretHint();
    status.textContent = 'Saved. You can sign in now.';
    status.className = 'text-xs text-emerald-400';
    showToast('YouTube settings saved', 'success');
    return true;
}

async function youtubeSignIn() {
    const status = document.getElementById('yt-config-status');
    if (!(await saveYoutubeConfig())) return;

    const url = wpApiUrl(`/api/wp/plugins/keys/youtube/authorize`);
    try {
        const res = await fetch(url);
        const data = await res.json();
        if (data.auth_url) {
            status.textContent = 'Opening Google sign-in...';
            status.className = 'text-xs text-brand-400';
            window.open(data.auth_url, 'youtube_auth', 'width=500,height=600,left=200,top=200');
        } else {
            status.textContent = 'The sign-in page could not be opened';
            status.className = 'text-xs text-rose-400';
        }
    } catch (_) {
        status.textContent = 'Failed to connect to server';
        status.className = 'text-xs text-rose-400';
    }
}

// Listen for OAuth2 callback messages from popup
window.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'youtube_auth') {
        const status = document.getElementById('yt-config-status');
        if (event.data.success) {
            if (status) {
                status.textContent = 'YouTube account connected!';
                status.className = 'text-xs text-emerald-400';
            }
            showToast('YouTube account connected successfully', 'success');
            loadYoutubeConfig();
        } else {
            if (status) {
                status.textContent = 'Sign-in failed. Try again.';
                status.className = 'text-xs text-rose-400';
            }
            showToast('YouTube sign-in failed', 'error');
        }
    }
});

function showYoutubeSetupGuide() {
    const title = document.getElementById('guide-modal-title');
    const content = document.getElementById('guide-modal-content');
    title.textContent = 'YouTube Live Setup Guide';
    content.innerHTML = `
        <div class="space-y-4">
            <h4 class="font-semibold text-slate-100">Step 1: Create a Google Cloud Project</h4>
            <ol class="list-decimal list-inside space-y-1 text-slate-400">
                <li>Go to <a href="https://console.cloud.google.com/" target="_blank" class="text-brand-400 hover:underline">Google Cloud Console</a></li>
                <li>Create a new project (e.g. "HyperDeck YouTube Integration")</li>
                <li>Select the project from the top dropdown</li>
            </ol>

            <h4 class="font-semibold text-slate-100">Step 2: Enable the YouTube Data API</h4>
            <ol class="list-decimal list-inside space-y-1 text-slate-400">
                <li>Go to <strong>APIs & Services > Library</strong></li>
                <li>Search for "YouTube Data API v3"</li>
                <li>Click <strong>Enable</strong></li>
            </ol>

            <h4 class="font-semibold text-slate-100">Step 3: Create OAuth2 Credentials</h4>
            <ol class="list-decimal list-inside space-y-1 text-slate-400">
                <li>Go to <strong>APIs & Services > Credentials</strong></li>
                <li>Click <strong>Create Credentials > OAuth client ID</strong></li>
                <li>If prompted, configure the OAuth consent screen first:
                    <ul class="list-disc list-inside ml-4 mt-1 text-slate-500">
                        <li>User Type: <strong>External</strong></li>
                        <li>App name: "HyperDeck Tools" (or your choice)</li>
                        <li>Add your email as test user</li>
                    </ul>
                </li>
                <li>For Application type, select <strong>Web application</strong></li>
                <li>Name it (e.g. "HyperDeck Web")</li>
                <li>Under <strong>Authorized redirect URIs</strong>, add:
                    <div class="bg-slate-950 border border-slate-800 rounded p-2 mt-1 font-mono text-xs text-slate-300" id="yt-redirect-uri">Loading...</div>
                </li>
                <li class="text-amber-400/90">⚠ Google only allows <code class="font-mono">http://</code> redirect URIs for <strong>localhost</strong>. If you reach this UI over a LAN IP (e.g. <code class="font-mono">http://192.168.x.x:8009</code>), sign-in fails with <em>redirect_uri_mismatch</em> — use an SSH tunnel to localhost (<code class="font-mono">ssh -L 8009:localhost:8009 user@host</code>) or put the UI behind HTTPS.</li>
                <li>Click <strong>Create</strong></li>
                <li>Copy the <strong>Client ID</strong> and <strong>Client Secret</strong></li>
            </ol>

            <h4 class="font-semibold text-slate-100">Step 4: Configure in This App</h4>
            <ol class="list-decimal list-inside space-y-1 text-slate-400">
                <li>Paste your <strong>Client ID</strong> and <strong>Client Secret</strong> above</li>
                <li>Click <strong>Save</strong></li>
                <li>Click <strong>Sign in with Google</strong></li>
                <li>Authorize the app in the Google popup</li>
                <li>The refresh token is saved automatically</li>
            </ol>

            <div class="bg-slate-800/50 border border-slate-700 rounded p-3 text-xs text-slate-400">
                <strong class="text-slate-300">Note:</strong> Keys come from the broadcast that is live, or else from the upcoming one that starts closest to now. Check the name shown after fetching.
                Create one in YouTube Studio before clicking Fetch.
            </div>
        </div>
    `;
    document.getElementById('guide-modal').classList.remove('hidden');

    // Set the redirect URI dynamically
    const redirectEl = document.getElementById('yt-redirect-uri');
    if (redirectEl) {
        const base = WP_API_BASE || window.location.origin;
        redirectEl.textContent = `${base}/api/wp/plugins/keys/youtube/callback`;
    }
}

function closeGuideModal() {
    document.getElementById('guide-modal').classList.add('hidden');
}

// --- Init & Service Detection ---
async function _detectServices() {
    const hdTab = document.getElementById('tab-hyperdeck');
    const wpTab = document.getElementById('tab-webpresenter');

    // Always show current service's tab
    if (IS_HD) {
        hdTab.style.display = '';
        wpTab.style.display = 'none';
    } else if (IS_WP) {
        hdTab.style.display = 'none';
        wpTab.style.display = '';
    }

    // Probe the other service
    if (IS_HD) {
        // We're on HyperDeck, probe WP
        try {
            const res = await wpFetch(`/api/wp/state`, {signal: AbortSignal.timeout(2000)});
            if (res.ok) {
                servicesAvailable.webpresenter = true;
                wpTab.style.display = '';
            }
        } catch (_) {}
    } else if (IS_WP) {
        // We're on WP, probe HyperDeck
        try {
            const res = await hdFetch(`/api/state`, {signal: AbortSignal.timeout(2000)});
            if (res.ok) {
                servicesAvailable.hyperdeck = true;
                hdTab.style.display = '';
            }
        } catch (_) {}
    }

    if (activeTab === 'hyperdeck' && !servicesAvailable.hyperdeck) activeTab = 'webpresenter';
    if (activeTab === 'webpresenter' && !servicesAvailable.webpresenter) activeTab = 'hyperdeck';
    localStorage.setItem('activeTab', activeTab);

    // Set default tab and load its data
    switchAppTab(activeTab);
    _refreshAll();

    // If the other service was detected, preload its data
    if (IS_HD && servicesAvailable.webpresenter) {
        loadWpPresenters();
    }
}

_startPage();
