// FeedEcho — client-side interactions

// Store original row HTML for cancelEdit; avoids XSS from inline HTML serialization
const editState = new Map();

// Shared screen-reader live announcer backed by persistent regions in base.html
// (WCAG 2.2 SC 4.1.3, Technique ARIA22 & ARIA19). Clearing non-empty text
// briefly before writing ensures NVDA, JAWS, and VoiceOver announce repeat
// messages reliably without shifting focus.
const _announceTimers = { polite: null, assertive: null };

function announceStatus(message, priority = 'polite') {
    const text = String(message == null ? '' : message).trim();
    if (!text) return;
    const level = priority === 'assertive' ? 'assertive' : 'polite';
    const el = document.getElementById(level === 'assertive' ? 'fe-live-assertive' : 'fe-live-polite');
    if (!el) return;
    if (_announceTimers[level] !== null) {
        clearTimeout(_announceTimers[level]);
        _announceTimers[level] = null;
    }
    if (el.textContent) {
        el.textContent = '';
        _announceTimers[level] = setTimeout(() => {
            _announceTimers[level] = null;
            el.textContent = text;
        }, 50);
    } else {
        el.textContent = text;
    }
}

// Inline status feedback (replaces blocking alert() dialogs): renders the
// outcome next to the triggering button in a polite live region so screen
// readers announce it, and the text stays re-readable and styleable.
// kind: 'success' | 'error' | 'info'
function showStatus(btn, text, kind) {
    if (!btn) return;
    const host = btn.parentElement;
    if (!host) return;
    let box = host.querySelector('.action-status');
    if (!box) {
        box = document.createElement('div');
        box.className = 'action-status';
        box.setAttribute('role', 'status');
        box.setAttribute('aria-live', 'polite');
        host.appendChild(box);
    }
    box.className = 'action-status action-status-' + (kind || 'info');
    box.textContent = text; // textContent, never innerHTML: server strings are untrusted
}

// Shared busy-state helpers for async action buttons. Using aria-disabled and
// aria-busy instead of native `disabled` keeps keyboard focus anchored on the
// button during and after async requests (WCAG 2.2 SC 2.4.3 / SC 4.1.2).
function isButtonBusy(btn) {
    if (!btn) return true;
    if (btn.disabled) return true;
    if (typeof btn.getAttribute === 'function') {
        return btn.getAttribute('aria-disabled') === 'true'
            || btn.getAttribute('aria-busy') === 'true';
    }
    return false;
}

function setButtonBusy(btn, busy) {
    if (!btn) return;
    if (busy) {
        if (typeof btn.setAttribute === 'function') {
            btn.setAttribute('aria-disabled', 'true');
            btn.setAttribute('aria-busy', 'true');
        }
    } else if (typeof btn.removeAttribute === 'function') {
        btn.removeAttribute('aria-disabled');
        btn.removeAttribute('aria-busy');
    }
}

// Busy-state wrapper: marks the clicked button aria-disabled/aria-busy and
// optionally swaps its label for the duration of the async action so
// double-clicks cannot fire duplicate requests while preserving keyboard focus.
// Passes `btn` to `fn` (e.g. `onclick="withBusy(this, (btn) => testDestinationAccount('mastodon', 3, btn))"`).
// `options` may be a string busy label or `{ label, preserveLabel }`.
async function withBusy(btn, fn, options) {
    if (isButtonBusy(btn)) return;
    const opts = typeof options === 'string' ? { label: options } : (options || {});
    const hasCustomLabel = Object.prototype.hasOwnProperty.call(opts, 'label');
    const preserveLabel = Boolean(opts.preserveLabel) || (hasCustomLabel && opts.label === null);
    const busyLabel = hasCustomLabel ? opts.label : 'Working...';
    const swapLabel = !preserveLabel && typeof busyLabel === 'string';
    const originalText = btn.textContent;
    const savedNodes = (
        swapLabel
        && btn.childNodes
        && typeof btn.replaceChildren === 'function'
        && Array.from(btn.childNodes).some((n) => n && n.nodeType === 1)
    ) ? Array.from(btn.childNodes) : null;
    setButtonBusy(btn, true);
    if (swapLabel) btn.textContent = busyLabel;
    try {
        await fn(btn);
    } finally {
        setButtonBusy(btn, false);
        if (swapLabel) {
            if (savedNodes) btn.replaceChildren(...savedNodes);
            else btn.textContent = originalText;
        }
    }
}

// Shared modal <dialog> opener: tracks each dialog's triggering element in a
// WeakMap, binds a single `close` listener per dialog, and restores focus only
// when the opener is still connected to the DOM (WCAG 2.2 SC 2.4.3).
const _dialogOpeners = new WeakMap();
const _dialogCloseBound = new WeakSet();

function openModalDialog(dlg, opener = null) {
    if (!dlg) return;
    let trigger = opener || null;
    if (!trigger && typeof document !== 'undefined') {
        const active = document.activeElement;
        const insideDialog = active && typeof dlg.contains === 'function' && dlg.contains(active);
        if (active && active !== document.body && !insideDialog) {
            trigger = active;
        }
    }
    if (trigger) {
        _dialogOpeners.set(dlg, trigger);
    } else if (!dlg.open) {
        _dialogOpeners.delete(dlg);
    }
    if (!_dialogCloseBound.has(dlg) && typeof dlg.addEventListener === 'function') {
        _dialogCloseBound.add(dlg);
        dlg.addEventListener('close', () => {
            const savedOpener = _dialogOpeners.get(dlg);
            _dialogOpeners.delete(dlg);
            if (savedOpener && savedOpener.isConnected && typeof savedOpener.focus === 'function') {
                savedOpener.focus();
            }
        });
    }
    if (!dlg.open && typeof dlg.showModal === 'function') {
        dlg.showModal();
    }
}

// Shared DOM-removal helper: if `el` currently holds keyboard focus (or
// contains `document.activeElement`), moves focus to `nextFocusTarget` (an
// Element or callback returning an Element) after removing `el` so focus does
// not fall back to `<body>` (WCAG 2.2 SC 2.4.3).
function removeElementRestoringFocus(el, nextFocusTarget) {
    if (!el) return;
    const active = typeof document !== 'undefined' ? document.activeElement : null;
    const hadFocus = Boolean(
        active && (
            active === el
            || (typeof el.contains === 'function' && el.contains(active))
        )
    );
    if (typeof el.remove === 'function') {
        el.remove();
    }
    if (!hadFocus) return;
    const target = typeof nextFocusTarget === 'function' ? nextFocusTarget() : nextFocusTarget;
    if (target && target.isConnected && typeof target.focus === 'function') {
        if (
            typeof target.tabIndex === 'number'
            && target.tabIndex < 0
            && typeof target.hasAttribute === 'function'
            && !target.hasAttribute('tabindex')
            && typeof target.setAttribute === 'function'
        ) {
            target.setAttribute('tabindex', '-1');
        }
        target.focus();
    }
}

// Safely parse a JSON response from an action endpoint without throwing on
// non-JSON bodies (e.g. HTML 500/502/403 proxy error pages) or empty bodies.
async function parseActionResponse(resp) {
    const contentType = (resp.headers && typeof resp.headers.get === 'function'
        ? resp.headers.get('content-type')
        : '') || '';
    if (!/\bjson\b/i.test(contentType)) {
        return null;
    }
    try {
        const data = await resp.json();
        return data && typeof data === 'object' ? data : null;
    } catch (_) {
        return null;
    }
}

function getActionErrorMessage(resp, data, fallback) {
    if (data) {
        const raw = data.detail || data.error || data.message;
        if (typeof raw === 'string' && raw.trim()) return raw;
    }
    if (!resp.ok) {
        return `HTTP ${resp.status}${resp.statusText ? ' ' + resp.statusText : ''}`;
    }
    return fallback || 'Unexpected server response';
}

async function testDestinationAccount(kind, accountId, btn) {
    const path = kind === 'mastodon' ? 'accounts' : `${kind}-accounts`;
    try {
        const resp = await fetch(`/api/${path}/${accountId}/test`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, 'Test failed: ' + getActionErrorMessage(resp, data, 'Unexpected server response'), 'error');
            return;
        }
        showStatus(btn, data.message || (data.success ? 'OK' : getActionErrorMessage(resp, data, 'Failed')), data.success ? 'success' : 'error');
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

async function testFeed(feedId, btn) {
    try {
        const resp = await fetch(`/api/feeds/${feedId}/test`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, 'Feed test failed: ' + getActionErrorMessage(resp, data, 'Unexpected server response'), 'error');
            return;
        }
        if (data.success && data.preview) {
            const p = data.preview;
            showStatus(btn, `Feed: ${p.title} · Type: ${p.type} · Items: ${p.item_count} · Latest: ${p.items?.[0]?.title || 'none'}`, 'success');
        } else {
            showStatus(btn, 'Feed test failed: ' + getActionErrorMessage(resp, data, 'Unexpected server response'), 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

async function fetchNow(feedId, btn) {
    try {
        const resp = await fetch(`/api/feeds/${feedId}/fetch`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed'), 'error');
            return;
        }
        showStatus(btn, data.message || (data.success ? 'OK' : getActionErrorMessage(resp, data, 'Failed')), data.success ? 'success' : 'error');
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

function toggleFeedErrorRow(feedId, btn) {
    const detailRow = document.getElementById(`feed-error-row-${feedId}`);
    if (!detailRow) return;
    const isNowHidden = !detailRow.hidden;
    detailRow.hidden = isNowHidden;
    if (btn) {
        btn.setAttribute('aria-expanded', isNowHidden ? 'false' : 'true');
    }
}

async function retryFeedNow(feedId, btn) {
    try {
        const resp = await fetch(`/api/feeds/${feedId}/fetch`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Retry failed'), 'error');
            return;
        }
        if (data.success) {
            reloadPreservingScroll();
        } else {
            showStatus(btn, getActionErrorMessage(resp, data, 'Retry failed'), 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

async function writeClipboardText(text) {
    if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (_) {
            // Fall through to execCommand fallback
        }
    }
    if (typeof document === 'undefined' || !document.body || typeof document.createElement !== 'function') {
        return false;
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    try {
        ta.focus();
        ta.select();
        return typeof document.execCommand === 'function' ? !!document.execCommand('copy') : false;
    } catch (_) {
        return false;
    } finally {
        if (ta.parentNode) ta.parentNode.removeChild(ta);
    }
}

async function copyToClipboard(text, btn, label) {
    if (!text) return false;
    const copied = await writeClipboardText(text);
    const what = label || 'Value';
    if (!copied) {
        showStatus(btn, `Could not copy ${what.toLowerCase()} automatically — select and copy manually`, 'error');
        return false;
    }
    if (btn && typeof btn.querySelector === 'function' && typeof document.createElement === 'function') {
        let badge = btn.querySelector('.copy-feedback-badge');
        if (!badge) {
            badge = document.createElement('span');
            badge.className = 'copy-feedback-badge';
            badge.setAttribute('aria-hidden', 'true');
            badge.textContent = '\u2713 Copied';
            btn.appendChild(badge);
        }
        badge.hidden = false;
        if (btn.classList) btn.classList.add('is-copied');
        if (btn._copyTimer) clearTimeout(btn._copyTimer);
        btn._copyTimer = setTimeout(() => {
            if (badge) badge.hidden = true;
            if (btn.classList) btn.classList.remove('is-copied');
            btn._copyTimer = null;
        }, 2200);
    }
    showStatus(btn, `${what} copied to clipboard`, 'success');
    return true;
}

async function copySecretInput(inputId, btn, label) {
    const input = document.getElementById(inputId);
    if (!input || !input.value) return false;
    return copyToClipboard(input.value, btn, label);
}

async function copyElementText(elementId, btn, label) {
    const el = document.getElementById(elementId);
    const text = el ? (el.textContent || '').trim() : '';
    if (!text) return false;
    return copyToClipboard(text, btn, label);
}

async function generatePokeUrl(feedId, btn, options) {
    const opts = options || {};
    const isRegen = !!opts.regenerate;
    const input = document.getElementById(`poke-url-${feedId}`);
    const toggleBtn = document.getElementById(`poke-toggle-${feedId}`) || (!isRegen ? btn : null);
    const copyBtn = document.getElementById(`poke-copy-${feedId}`);
    const regenBtn = document.getElementById(`poke-regen-${feedId}`) || (isRegen ? btn : null);
    const footer = document.getElementById(`poke-footer-${feedId}`);
    const row = document.getElementById(`feed-row-${feedId}`);
    if ((btn && btn.disabled) || (toggleBtn && toggleBtn.disabled) || (regenBtn && regenBtn.disabled)) {
        return;
    }

    // Safe Hide toggle when already revealed and not explicitly regenerating
    if (!isRegen && input && input.value !== '') {
        input.value = '';
        input.placeholder = 'URL active (click Reveal)';
        if (copyBtn) copyBtn.disabled = true;
        if (toggleBtn) {
            toggleBtn.textContent = 'Reveal';
            if (typeof toggleBtn.setAttribute === 'function') toggleBtn.setAttribute('aria-label', 'Reveal instant refresh URL');
        }
        return;
    }

    if (isRegen) {
        const confirmed = await feConfirm({
            title: 'Regenerate instant refresh URL?',
            message: 'This immediately replaces the active webhook URL. Any publisher or automation using the current URL will stop working until updated.',
            confirmLabel: 'Regenerate URL',
            danger: true,
        });
        if (!confirmed) return;
    }

    const origText = btn ? btn.textContent : '';
    const statusTarget = toggleBtn || btn;
    let succeeded = false;
    if (toggleBtn) toggleBtn.disabled = true;
    if (regenBtn) regenBtn.disabled = true;
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'Working...';
    }
    try {
        const body = new URLSearchParams();
        if (isRegen) body.set('regenerate', '1');
        const resp = await fetch(`/api/feeds/${feedId}/poke-token`, { method: 'POST', body });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(statusTarget, getActionErrorMessage(resp, data, 'Failed to generate instant refresh URL'), 'error');
            return;
        }
        if (data.success) {
            if (input) {
                input.value = data.poke_url || '';
                if (typeof input.select === 'function') input.select();
            }
            if (copyBtn) copyBtn.disabled = !(data.poke_url);
            if (footer) footer.hidden = false;
            if (row) row.dataset.hasPokeToken = '1';
            succeeded = true;
            showStatus(statusTarget, isRegen ? 'Instant refresh URL regenerated' : 'Instant refresh URL ready', 'success');
        } else {
            showStatus(statusTarget, getActionErrorMessage(resp, data, 'Failed to generate instant refresh URL'), 'error');
        }
    } catch (e) {
        showStatus(statusTarget, 'Request failed: ' + e.message, 'error');
    } finally {
        if (toggleBtn) toggleBtn.disabled = false;
        if (regenBtn) regenBtn.disabled = false;
        if (btn) {
            btn.disabled = false;
            if (isRegen) {
                btn.textContent = origText;
            } else {
                btn.textContent = succeeded ? 'Hide' : origText;
            }
        }
        if (succeeded && toggleBtn) {
            toggleBtn.textContent = 'Hide';
            if (typeof toggleBtn.setAttribute === 'function') toggleBtn.setAttribute('aria-label', 'Hide instant refresh URL');
        }
    }
}

async function regeneratePokeUrl(feedId, btn) {
    return generatePokeUrl(feedId, btn, { regenerate: true });
}

async function manageEchoFeedUrl(feedId, action, btn) {
    const jsonInput = document.getElementById(`echo-feed-json-${feedId}`);
    const rssInput = document.getElementById(`echo-feed-rss-${feedId}`);
    const jsonCopyBtn = document.getElementById(`echo-feed-copy-json-${feedId}`);
    const rssCopyBtn = document.getElementById(`echo-feed-copy-rss-${feedId}`);
    const mainBtn = document.getElementById(`echo-feed-btn-${feedId}`);
    const regenBtn = document.getElementById(`echo-feed-regen-${feedId}`);
    const revokeBtn = document.getElementById(`echo-feed-revoke-${feedId}`);
    const dangerGroup = document.getElementById(`echo-feed-danger-${feedId}`);
    const row = document.getElementById(`feed-row-${feedId}`);
    if ((btn && btn.disabled) || (mainBtn && mainBtn.disabled) || (regenBtn && regenBtn.disabled) || (revokeBtn && revokeBtn.disabled)) {
        return;
    }

    const isRevoke = action === 'revoke';
    const isRegen = action === 'regenerate';

    // Safe Hide toggle when already revealed and neither regenerate nor revoke
    if (!isRevoke && !isRegen && ((jsonInput && jsonInput.value !== '') || (rssInput && rssInput.value !== ''))) {
        if (jsonInput) {
            jsonInput.value = '';
            jsonInput.placeholder = 'Feed active (click Reveal URLs)';
        }
        if (rssInput) {
            rssInput.value = '';
            rssInput.placeholder = 'Feed active (click Reveal URLs)';
        }
        if (jsonCopyBtn) jsonCopyBtn.disabled = true;
        if (rssCopyBtn) rssCopyBtn.disabled = true;
        if (mainBtn) {
            mainBtn.textContent = 'Reveal URLs';
            if (typeof mainBtn.setAttribute === 'function') mainBtn.setAttribute('aria-label', 'Reveal crosspost feed URLs');
        }
        return;
    }

    if (isRegen) {
        const confirmed = await feConfirm({
            title: 'Regenerate crosspost feed URLs?',
            message: 'This immediately replaces both the JSON and RSS crosspost feed URLs. Existing readers or embeds using the old URLs will stop working until updated.',
            confirmLabel: 'Regenerate URLs',
            danger: true,
        });
        if (!confirmed) return;
    } else if (isRevoke) {
        const confirmed = await feConfirm({
            title: 'Disable crosspost feed?',
            message: 'This revokes both the JSON and RSS crosspost feed URLs immediately. Readers or embeds using these URLs will receive 404 errors until you generate new URLs.',
            confirmLabel: 'Disable feed',
            danger: true,
        });
        if (!confirmed) return;
    }

    const origText = btn ? btn.textContent : '';
    const statusTarget = mainBtn || btn;
    let succeeded = false;
    if (mainBtn) mainBtn.disabled = true;
    if (regenBtn) regenBtn.disabled = true;
    if (revokeBtn) revokeBtn.disabled = true;
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'Working...';
    }
    try {
        const body = new URLSearchParams();
        if (isRevoke) {
            body.set('revoke', '1');
        } else if (isRegen) {
            body.set('regenerate', '1');
        }
        const resp = await fetch(`/api/feeds/${feedId}/echo-feed-token`, { method: 'POST', body });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(statusTarget, getActionErrorMessage(resp, data, 'Failed to update crosspost feed URL'), 'error');
            return;
        }
        if (data.success) {
            succeeded = true;
            if (isRevoke) {
                if (jsonInput) {
                    jsonInput.value = '';
                    jsonInput.placeholder = 'Not generated';
                }
                if (rssInput) {
                    rssInput.value = '';
                    rssInput.placeholder = 'Not generated';
                }
                if (jsonCopyBtn) jsonCopyBtn.disabled = true;
                if (rssCopyBtn) rssCopyBtn.disabled = true;
                if (mainBtn) {
                    mainBtn.textContent = 'Generate URLs';
                    if (typeof mainBtn.setAttribute === 'function') mainBtn.setAttribute('aria-label', 'Generate crosspost feed URLs');
                }
                if (regenBtn) regenBtn.hidden = true;
                if (revokeBtn) revokeBtn.hidden = true;
                if (dangerGroup) dangerGroup.hidden = true;
                if (row) row.dataset.hasEchoFeedToken = '0';
                showStatus(statusTarget, 'Crosspost feed disabled', 'success');
            } else {
                if (jsonInput) {
                    jsonInput.value = data.json_url || '';
                    if (typeof jsonInput.select === 'function') jsonInput.select();
                }
                if (rssInput) rssInput.value = data.rss_url || '';
                if (jsonCopyBtn) jsonCopyBtn.disabled = !(data.json_url);
                if (rssCopyBtn) rssCopyBtn.disabled = !(data.rss_url);
                if (regenBtn) regenBtn.hidden = false;
                if (revokeBtn) revokeBtn.hidden = false;
                if (dangerGroup) dangerGroup.hidden = false;
                if (row) row.dataset.hasEchoFeedToken = '1';
                showStatus(statusTarget, isRegen ? 'Crosspost feed URLs regenerated' : 'Crosspost feed URLs ready', 'success');
            }
        } else {
            showStatus(statusTarget, getActionErrorMessage(resp, data, 'Failed to update crosspost feed URL'), 'error');
        }
    } catch (e) {
        showStatus(statusTarget, 'Request failed: ' + e.message, 'error');
    } finally {
        if (mainBtn) mainBtn.disabled = false;
        if (regenBtn) regenBtn.disabled = false;
        if (revokeBtn) revokeBtn.disabled = false;
        if (btn) {
            btn.disabled = false;
            if (isRevoke || isRegen) {
                btn.textContent = origText;
            } else {
                btn.textContent = succeeded ? 'Hide URLs' : origText;
            }
        }
        if (succeeded && !isRevoke && mainBtn) {
            mainBtn.textContent = 'Hide URLs';
            if (typeof mainBtn.setAttribute === 'function') mainBtn.setAttribute('aria-label', 'Hide crosspost feed URLs');
        }
    }
}

// Restore scroll position across the full reloads that table-row actions
// trigger (pause/retry/give-up/toggle). Dumping the user back to the top of
// a long history list after every action is exactly the friction this avoids.
function reloadPreservingScroll() {
    try {
        sessionStorage.setItem('feedecho-scroll-y', String(window.scrollY));
    } catch (e) {}
    location.reload();
}
(function () {
    let y = null;
    try { y = Number(sessionStorage.getItem('feedecho-scroll-y')); } catch (e) {}
    if (y) {
        try { sessionStorage.removeItem('feedecho-scroll-y'); } catch (e) {}
        window.addEventListener('load', () => window.scrollTo(0, y), { once: true });
    }
})();

async function pauseFeed(feedId, btn) {
    try {
        const resp = await fetch(`/api/feeds/${feedId}/pause`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to toggle pause'), 'error');
            return;
        }
        if (data.success) {
            reloadPreservingScroll();
        } else {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to toggle pause'), 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

function editFeed(feedId, focusField) {
    const row = document.getElementById(`feed-row-${feedId}`);
    if (!row) return;

    // Namespaced key: editState is shared with the echo editor, whose keys
    // are bare echo ids. 'feed-N' can never collide with a bare number.
    const key = 'feed-' + feedId;
    editState.set(key, row.innerHTML);

    const name = row.dataset.name;
    const url = row.dataset.url;
    const pollInterval = row.dataset.pollInterval || '15';
    const muteKeywords = row.dataset.muteKeywords || '';
    const currentFolderId = row.dataset.folderId || '';
    const hasPokeToken = row.dataset.hasPokeToken === '1';
    const hasEchoFeedToken = row.dataset.hasEchoFeedToken === '1';
    const aiAltOverride = row.dataset.aiAltOverride === '1';

    // Collect folder options from the page's feed-folder select if present
    let folderOptions = '<option value="">(No folder)</option>';
    const pageFolderSelect = document.getElementById('feed-folder');
    if (pageFolderSelect) {
        Array.from(pageFolderSelect.options).forEach((opt) => {
            if (!opt.value) return;
            const sel = opt.value === currentFolderId ? ' selected' : '';
            folderOptions += `<option value="${escapeHTML(opt.value)}"${sel}>${escapeHTML(opt.text)}</option>`;
        });
    }

    const feedsTable = document.getElementById('feeds-table');
    const altTextStatus = feedsTable?.dataset.altTextStatus || 'Not configured';

    // Build chips for muted keywords
    const kwList = muteKeywords.split(',').map(s => s.trim()).filter(Boolean);
    let chipsHtml = '';
    if (kwList.length) {
        chipsHtml = `<div class="mute-chips">` +
            kwList.map((kw) => `<span class="badge badge-muted mute-chip">` +
                `${escapeHTML(kw)} <button type="button" class="btn-chip-remove" data-mute-kw="${escapeHTML(kw)}" onclick="removeFeedMuteChip(${feedId}, this.dataset.muteKw, this)" aria-label="Remove ${escapeHTML(kw)}">&times;</button>` +
            `</span>`).join('') +
            `</div>`;
    }

    row.innerHTML = `<td colspan="6">
        <form method="post" action="/api/feeds/${feedId}/edit" class="echo-edit-form feed-edit-form" aria-label="Edit feed" onsubmit="return submitEditFeedForm(this, event)">
            <div class="form-row">
                <label>Name
                    <input type="text" name="name" value="${escapeHTML(name)}" required>
                </label>
                <label class="feed-url-field">Feed URL
                    <input type="url" name="url" value="${escapeHTML(url)}" required>
                </label>
                <label class="feed-poll-field">Poll interval (min)
                    <input type="number" name="poll_interval" min="1" max="1440" value="${escapeHTML(pollInterval)}">
                </label>
                <div class="form-field">
                    <div class="feed-edit-label-head">
                        <label for="edit-feed-folder-${feedId}">Folder</label>
                        <a href="/reader?manage=1" class="inline-action-link">Manage folders in Reader</a>
                    </div>
                    <select id="edit-feed-folder-${feedId}" name="folder_id">
                        ${folderOptions}
                    </select>
                </div>
                <label class="form-full">Mute keywords (comma-separated)
                    <input type="text" id="feed-mute-input-${feedId}" name="mute_keywords" value="${escapeHTML(muteKeywords)}" placeholder="e.g. sponsored, press release">
                    ${chipsHtml}
                </label>
                <div class="form-full check-row">
                    <label>
                        <input type="checkbox" name="ai_alt_override" value="1" ${aiAltOverride ? 'checked' : ''}>
                        Prefer AI alt text over the feed&rsquo;s own
                    </label>
                    <span class="hint">When on, AI-generated alt text replaces the alt text this feed provides for its images. Vision API: <strong>${escapeHTML(altTextStatus)}</strong> &mdash; <a href="/settings#ai-alt-text" class="inline-action-link">Configure in Settings</a>.</span>
                </div>
                <div class="form-full form-field secret-url-section">
                    <label for="poke-url-${feedId}">Instant refresh URL</label>
                    <div class="poke-row">
                        <input type="text" id="poke-url-${feedId}" class="secret-url-input" readonly value="" aria-describedby="poke-url-hint-${feedId}" placeholder="${hasPokeToken ? 'URL active (click Reveal)' : 'Not generated'}">
                        <button type="button" class="btn-sm btn-copy" id="poke-copy-${feedId}" onclick="copySecretInput('poke-url-${feedId}', this, 'Instant refresh URL')" aria-label="Copy instant refresh URL" disabled><span>Copy</span></button>
                        <button type="button" class="btn-sm" id="poke-toggle-${feedId}" onclick="generatePokeUrl(${feedId}, this)" aria-label="${hasPokeToken ? 'Reveal instant refresh URL' : 'Generate instant refresh URL'}">${hasPokeToken ? 'Reveal' : 'Generate'}</button>
                    </div>
                    <span class="hint" id="poke-url-hint-${feedId}">Share this secret URL with a publisher or automation to trigger an immediate fetch the moment new content goes live. Regenerating revokes the old URL.</span>
                    <div class="secret-url-footer" id="poke-footer-${feedId}"${hasPokeToken ? '' : ' hidden'}>
                        <span class="secret-url-footer-note">Replaces the active webhook URL (requires confirmation)</span>
                        <button type="button" class="btn-sm btn-danger-outline" id="poke-regen-${feedId}" onclick="regeneratePokeUrl(${feedId}, this)">Regenerate URL</button>
                    </div>
                </div>
                <div class="form-full form-field secret-url-section">
                    <label for="echo-feed-json-${feedId}">Crosspost feed URLs (JSON &amp; RSS)</label>
                    <div class="poke-row">
                        <span class="badge badge-muted echo-feed-fmt">JSON</span>
                        <input type="text" id="echo-feed-json-${feedId}" class="secret-url-input" readonly value="" aria-label="Crosspost JSON feed URL" placeholder="${hasEchoFeedToken ? 'Feed active (click Reveal URLs)' : 'Not generated'}">
                        <button type="button" class="btn-sm btn-copy" id="echo-feed-copy-json-${feedId}" onclick="copySecretInput('echo-feed-json-${feedId}', this, 'Crosspost JSON URL')" aria-label="Copy crosspost JSON feed URL" disabled><span>Copy</span></button>
                    </div>
                    <div class="poke-row">
                        <span class="badge badge-muted echo-feed-fmt">RSS</span>
                        <input type="text" id="echo-feed-rss-${feedId}" class="secret-url-input" readonly value="" aria-label="Crosspost RSS feed URL" placeholder="${hasEchoFeedToken ? 'Feed active (click Reveal URLs)' : 'Not generated'}">
                        <button type="button" class="btn-sm btn-copy" id="echo-feed-copy-rss-${feedId}" onclick="copySecretInput('echo-feed-rss-${feedId}', this, 'Crosspost RSS URL')" aria-label="Copy crosspost RSS feed URL" disabled><span>Copy</span></button>
                    </div>
                    <span class="hint">Public read-only feeds of successful crosspost links for this feed (for linking blog posts to social copies). Supports optional <code>?url=</code>, <code>?destination=</code>, and <code>?limit=</code> query params. Regenerating or disabling revokes old URLs.</span>
                    <div class="secret-url-footer secret-url-footer--split">
                        <button type="button" class="btn-sm" id="echo-feed-btn-${feedId}" onclick="manageEchoFeedUrl(${feedId}, 'toggle', this)" aria-label="${hasEchoFeedToken ? 'Reveal crosspost feed URLs' : 'Generate crosspost feed URLs'}">${hasEchoFeedToken ? 'Reveal URLs' : 'Generate URLs'}</button>
                        <div class="secret-url-danger-actions" id="echo-feed-danger-${feedId}"${hasEchoFeedToken ? '' : ' hidden'}>
                            <button type="button" class="btn-sm btn-danger-outline" id="echo-feed-regen-${feedId}" onclick="manageEchoFeedUrl(${feedId}, 'regenerate', this)"${hasEchoFeedToken ? '' : ' hidden'}>Regenerate URLs</button>
                            <button type="button" class="btn-sm btn-danger-outline" id="echo-feed-revoke-${feedId}" onclick="manageEchoFeedUrl(${feedId}, 'revoke', this)"${hasEchoFeedToken ? '' : ' hidden'}>Disable feed</button>
                        </div>
                    </div>
                </div>
            </div>
            <p class="hint">Changing the URL resets the feed's starting point, so the next check starts fresh without back-posting old items.</p>
            <div class="flash flash-error feed-inline-error" role="alert" hidden></div>
            <div class="form-row edit-actions">
                <button type="button" class="btn-sm" onclick="cancelFeedEdit(${feedId})">Cancel</button>
                <button type="submit" class="btn-sm btn-primary">Save</button>
            </div>
        </form>
    </td>`;

    // innerHTML replacement above destroyed the focused Edit button; drop
    // focus into the form it opened instead of leaving it on <body>.
    const targetInput = focusField
        ? row.querySelector(`input[name="${focusField}"], select[name="${focusField}"]`)
        : null;
    (targetInput || row.querySelector('input, select, textarea'))?.focus();
}

function _showInlineFormError(errBox, message) {
    if (!errBox) return;
    if (message) {
        errBox.textContent = message;
        errBox.hidden = false;
    } else {
        errBox.textContent = '';
        errBox.hidden = true;
    }
}

async function submitAddFeedForm(form, event) {
    if (event) event.preventDefault();
    const btn = form.querySelector('button[type="submit"]');
    const errBox = form.querySelector('#add-feed-error') || form.querySelector('[role="alert"]');
    if (isButtonBusy(btn)) return false;
    _showInlineFormError(errBox, '');

    await withBusy(btn, async () => {
        try {
            const body = new URLSearchParams(new FormData(form));
            const resp = await fetch(form.getAttribute('action') || '/api/feeds', {
                method: 'POST',
                headers: { 'Accept': 'application/json' },
                body,
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok) {
                const msg = readerExtractErrorDetail(
                    data,
                    getActionErrorMessage(resp, data, 'Failed to add feed')
                );
                _showInlineFormError(errBox, msg);
                return;
            }
            const feedId = data && data.id ? `&feed_id=${encodeURIComponent(data.id)}` : '';
            window.location.href = `/feeds?status=added${feedId}`;
        } catch (e) {
            _showInlineFormError(errBox, 'Request failed: ' + e.message);
        }
    }, { label: 'Adding…' });
    return false;
}

async function submitEditFeedForm(form, event) {
    if (event) event.preventDefault();
    const btn = form.querySelector('button[type="submit"]');
    const errBox = form.querySelector('.feed-inline-error') || form.querySelector('[role="alert"]');
    if (isButtonBusy(btn)) return false;
    _showInlineFormError(errBox, '');

    await withBusy(btn, async () => {
        try {
            const body = new URLSearchParams(new FormData(form));
            const resp = await fetch(form.getAttribute('action'), {
                method: 'POST',
                headers: { 'Accept': 'application/json' },
                body,
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok) {
                const msg = readerExtractErrorDetail(
                    data,
                    getActionErrorMessage(resp, data, 'Failed to save feed')
                );
                _showInlineFormError(errBox, msg);
                return;
            }
            reloadPreservingScroll();
        } catch (e) {
            _showInlineFormError(errBox, 'Request failed: ' + e.message);
        }
    }, { label: 'Saving…' });
    return false;
}

function removeFeedMuteChip(feedId, kwToRemove, btnEl) {
    const input = document.getElementById(`feed-mute-input-${feedId}`);
    if (!input) return;
    const existing = input.value.split(',').map(s => s.trim()).filter(Boolean);
    const updated = existing.filter(k => k.toLowerCase() !== kwToRemove.toLowerCase());
    input.value = updated.join(', ');
    let chip = btnEl ? btnEl.closest('.mute-chip') : null;
    if (!chip) {
        const buttons = document.querySelectorAll(`#feed-row-${feedId} .btn-chip-remove`);
        for (const b of buttons) {
            if ((b.dataset.muteKw || '').toLowerCase() === kwToRemove.toLowerCase()) {
                chip = b.closest('.mute-chip');
                break;
            }
        }
    }
    if (chip) {
        const wrap = chip.parentElement;
        const siblings = wrap && typeof wrap.querySelectorAll === 'function'
            ? Array.from(wrap.querySelectorAll('.mute-chip'))
            : [];
        const idx = siblings.indexOf(chip);
        const adjacentChip = (idx >= 0 && (siblings[idx + 1] || siblings[idx - 1])) || null;
        const nextFocus = (adjacentChip && typeof adjacentChip.querySelector === 'function'
            ? adjacentChip.querySelector('.btn-chip-remove')
            : null) || input;
        removeElementRestoringFocus(chip, nextFocus);
        if (wrap && wrap.classList.contains('mute-chips') && !wrap.querySelector('.mute-chip')) {
            wrap.remove();
        }
    }
}

async function retryPost(postedId, btn) {
    try {
        const resp = await fetch(`/api/history/${postedId}/retry`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Retry failed'), 'error');
            return;
        }
        const msg = data.message || data.detail || (data.success ? 'Post queued for immediate retry. The feed worker is retrying delivery now.' : getActionErrorMessage(resp, data, 'Retry failed'));
        if (data.success) {
            try { sessionStorage.setItem('feedecho_history_retry_msg', msg); } catch (_) {}
            const banner = document.getElementById('history-retry-banner');
            if (banner) {
                banner.textContent = msg;
                banner.hidden = false;
            }
            reloadPreservingScroll();
        } else {
            showStatus(btn, msg, 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

function showHistoryBanner(message, variant = 'ok') {
    const banner = document.getElementById('history-retry-banner');
    if (!banner) return;
    const mode = variant === true ? 'error' : (variant === false ? 'ok' : (variant || 'ok'));
    banner.textContent = message;
    banner.classList.toggle('flash-error', mode === 'error');
    banner.classList.toggle('flash-warn', mode === 'warn');
    banner.classList.toggle('flash-ok', mode === 'ok');
    banner.hidden = false;
}

function _historyIsEligibleForBulkAction(status, action) {
    if (action === 'retry') return status === 'failed' || status === 'gave_up';
    if (action === 'give_up') return status === 'failed';
    return false;
}

function historySyncSelectionUI() {
    const tbody = document.getElementById('history-tbody');
    const selectAll = document.getElementById('history-select-all');
    const bulkBar = document.getElementById('history-bulk-bar');
    const countBadge = document.getElementById('history-bulk-count');
    const countLabel = document.getElementById('history-bulk-label');
    if (!tbody) return;

    const actionableChecks = [];
    const checked = [];
    const eligibleCounts = { retry: 0, give_up: 0 };
    tbody.querySelectorAll('tr').forEach((row) => {
        const cb = row.querySelector('.history-row-check');
        if (!cb) return;
        if (cb.disabled) {
            cb.checked = false;
            row.classList.remove('is-selected');
            return;
        }
        actionableChecks.push(cb);
        row.classList.toggle('is-selected', cb.checked);
        if (cb.checked) {
            checked.push(cb);
            const status = row.dataset.status || '';
            if (_historyIsEligibleForBulkAction(status, 'retry')) eligibleCounts.retry += 1;
            if (_historyIsEligibleForBulkAction(status, 'give_up')) eligibleCounts.give_up += 1;
        }
    });

    if (selectAll) {
        selectAll.disabled = actionableChecks.length === 0;
        selectAll.checked = actionableChecks.length > 0 && checked.length === actionableChecks.length;
        selectAll.indeterminate = checked.length > 0 && checked.length < actionableChecks.length;
    }
    if (bulkBar) {
        bulkBar.hidden = checked.length === 0;
    }
    if (countBadge) countBadge.textContent = String(checked.length);
    if (countLabel) countLabel.textContent = `${checked.length} selected`;

    const bulkBtnConfig = [
        ['history-bulk-retry', 'Retry selected', eligibleCounts.retry],
        ['history-bulk-give-up', 'Give up selected', eligibleCounts.give_up],
    ];
    bulkBtnConfig.forEach(([id, label, count]) => {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.textContent = `${label} (${count})`;
        btn.disabled = count === 0;
    });
}

function _historyUpdateRowAfterBulk(row, item) {
    const statusCell = row.querySelector('td[data-label="Status"]');
    const errorCell = row.querySelector('td[data-label="Error"]');
    const actionsCell = row.querySelector('td[data-label="Actions"]');
    const rowCheck = row.querySelector('.history-row-check');
    const postId = Number(item.id);
    row.dataset.status = item.status;

    if (rowCheck) {
        const actionable = item.status === 'failed' || item.status === 'gave_up';
        rowCheck.disabled = !actionable;
        if (!actionable) rowCheck.checked = false;
    }

    if (item.status === 'failed') {
        if (statusCell) {
            statusCell.innerHTML = '<span class="cell-stack"><span class="badge badge-danger">Failed</span><br><small>Retrying now…</small></span>';
        }
        if (errorCell) {
            errorCell.innerHTML = '<small></small>';
            errorCell.classList.add('cell-empty');
        }
        if (actionsCell) {
            actionsCell.classList.remove('cell-empty');
            actionsCell.innerHTML =
                `<button class="btn-sm" onclick="withBusy(this, (btn) => retryPost(${postId}, btn))">Retry</button>` +
                ` <button class="btn-sm" onclick="withBusy(this, (btn) => giveUpPost(${postId}, btn))">Give up</button>`;
        }
    } else if (item.status === 'gave_up') {
        if (statusCell) {
            statusCell.innerHTML = '<span class="badge badge-danger">Gave up</span>';
        }
        if (actionsCell) {
            actionsCell.classList.remove('cell-empty');
            actionsCell.innerHTML =
                `<button class="btn-sm" onclick="withBusy(this, (btn) => retryPost(${postId}, btn))">Retry</button>`;
        }
    }
}

async function historyRunBulkAction(action) {
    const tbody = document.getElementById('history-tbody');
    if (!tbody) return;
    const ids = [];
    tbody.querySelectorAll('.history-row-check:checked:not(:disabled)').forEach((cb) => {
        const row = cb.closest('tr');
        const status = row ? (row.dataset.status || '') : '';
        if (!_historyIsEligibleForBulkAction(status, action)) return;
        const idNum = parseInt(cb.value, 10);
        if (!isNaN(idNum)) ids.push(idNum);
    });
    if (ids.length === 0) return;

    if (action === 'give_up') {
        const msg = ids.length === 1
            ? 'Give up on 1 eligible failed item? It will not be retried automatically.'
            : `Give up on ${ids.length} eligible failed items? They will not be retried automatically.`;
        const confirmed = await feConfirm({
            title: 'Give up on selected items?',
            message: msg,
            confirmLabel: 'Give up',
            danger: true,
        });
        if (!confirmed) return;
    }

    const actionBtns = document.querySelectorAll('#history-bulk-bar button[data-history-bulk-action]');
    actionBtns.forEach((b) => { b.disabled = true; });
    try {
        const resp = await fetch('/api/history/bulk', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                Accept: 'application/json',
            },
            body: JSON.stringify({ action, ids }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !data.success) {
            showHistoryBanner(getActionErrorMessage(resp, data, 'Bulk action failed'), 'error');
            return;
        }
        (data.items || []).forEach((item) => {
            const row = document.getElementById(`history-row-${item.id}`);
            if (row) _historyUpdateRowAfterBulk(row, item);
        });
        tbody.querySelectorAll('.history-row-check:checked').forEach((cb) => {
            cb.checked = false;
        });
        historySyncSelectionUI();

        const updated = Number(data.updated || 0);
        const skipped = Number(data.skipped || 0);
        const skippedPart = skipped > 0 ? ` (${skipped} skipped)` : '';
        if (updated === 0) {
            const actionLabel = action === 'retry' ? 'queued for retry' : 'marked as given up';
            showHistoryBanner(`No items were ${actionLabel}${skippedPart}.`, 'warn');
        } else if (action === 'retry') {
            showHistoryBanner(`Queued ${updated} item${updated === 1 ? '' : 's'} for immediate retry${skippedPart}.`, 'ok');
        } else {
            showHistoryBanner(`Marked ${updated} item${updated === 1 ? '' : 's'} as given up${skippedPart}.`, 'ok');
        }
    } catch (e) {
        showHistoryBanner('Bulk request failed: ' + e.message, 'error');
    } finally {
        historySyncSelectionUI();
    }
}

function _formatHistoryTimeZoneShort(tzName) {
    try {
        const opts = tzName ? { timeZone: tzName, timeZoneName: 'short' } : { timeZoneName: 'short' };
        const parts = new Intl.DateTimeFormat(undefined, opts).formatToParts(new Date());
        const tzPart = parts.find((p) => p.type === 'timeZoneName');
        if (tzPart && tzPart.value) return tzPart.value;
    } catch (_e) {
        // Fall through to offset formatting.
    }
    if (tzName) return tzName;
    const offsetMin = new Date().getTimezoneOffset();
    if (!Number.isFinite(offsetMin) || offsetMin === 0) return 'UTC';
    const sign = offsetMin <= 0 ? '+' : '-';
    const absMin = Math.abs(offsetMin);
    const hrs = Math.floor(absMin / 60);
    const mins = absMin % 60;
    return mins ? `UTC${sign}${hrs}:${String(mins).padStart(2, '0')}` : `UTC${sign}${hrs}`;
}

function _initHistoryTimezoneControls() {
    const tzInput = document.getElementById('history-tz');
    const tzOffsetInput = document.getElementById('history-tz-offset');
    const caption = document.getElementById('history-tz-caption');
    if (!tzInput && !tzOffsetInput && !caption) return;

    const detectedTz = typeof _detectBrowserTimeZone === 'function' ? _detectBrowserTimeZone() : '';
    if (detectedTz) {
        if (tzInput) {
            tzInput.disabled = false;
            tzInput.value = detectedTz;
        }
        if (tzOffsetInput) {
            tzOffsetInput.value = '';
            tzOffsetInput.disabled = true;
        }
        if (caption) {
            const shortLabel = _formatHistoryTimeZoneShort(detectedTz);
            caption.textContent = `Local time (${shortLabel})`;
            caption.title = `Date filters use your local timezone (${detectedTz})`;
        }
    } else {
        const offsetMin = new Date().getTimezoneOffset();
        if (tzInput) {
            tzInput.value = '';
            tzInput.disabled = true;
        }
        if (tzOffsetInput) {
            tzOffsetInput.disabled = false;
            tzOffsetInput.value = Number.isFinite(offsetMin) ? String(offsetMin) : '';
        }
        if (caption) {
            const shortLabel = _formatHistoryTimeZoneShort('');
            caption.textContent = `Local time (${shortLabel})`;
            caption.title = `Date filters use your local timezone (${shortLabel})`;
        }
    }
}

function initHistoryPage() {
    _initHistoryTimezoneControls();

    const banner = document.getElementById('history-retry-banner');
    if (banner) {
        let msg = '';
        try {
            msg = sessionStorage.getItem('feedecho_history_retry_msg') || '';
            if (msg) sessionStorage.removeItem('feedecho_history_retry_msg');
        } catch (_) {}
        if (msg) {
            showHistoryBanner(msg, 'ok');
        }
    }

    const selectAll = document.getElementById('history-select-all');
    const tbody = document.getElementById('history-tbody');
    if (selectAll && tbody) {
        selectAll.addEventListener('change', () => {
            tbody.querySelectorAll('.history-row-check:not(:disabled)').forEach((cb) => {
                cb.checked = selectAll.checked;
            });
            historySyncSelectionUI();
        });
        tbody.addEventListener('change', (ev) => {
            if (ev.target && ev.target.classList && ev.target.classList.contains('history-row-check')) {
                historySyncSelectionUI();
            }
        });
        document.querySelectorAll('#history-bulk-bar button[data-history-bulk-action]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const action = btn.dataset.historyBulkAction;
                if (action) historyRunBulkAction(action);
            });
        });
        historySyncSelectionUI();
    }
}
initHistoryPage();

async function testAltText(btn) {
    return withBusy(btn, async () => {
        try {
            const resp = await fetch('/api/settings/alt-text/test', { method: 'POST' });
            const data = await parseActionResponse(resp);
            if (!resp.ok || !data) {
                showStatus(btn, getActionErrorMessage(resp, data, 'Failed'), 'error');
                return;
            }
            showStatus(btn, data.message || (data.success ? 'OK' : getActionErrorMessage(resp, data, 'Failed')), data.success ? 'success' : 'error');
        } catch (e) {
            showStatus(btn, 'Request failed: ' + e.message, 'error');
        }
    }, { label: 'Testing...' });
}

async function testSmtp(form, event) {
    if (event) event.preventDefault();
    const btn = form ? form.querySelector('button[type="submit"]') : null;
    if (isButtonBusy(btn)) return;
    const emailInput = form.querySelector('input[name="test_email"]');
    const body = new URLSearchParams();
    body.set('test_email', emailInput ? emailInput.value.trim() : '');
    return withBusy(btn, async () => {
        try {
            const resp = await fetch('/api/settings/smtp/test', {
                method: 'POST',
                headers: { Accept: 'application/json' },
                body,
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok || !data) {
                showStatus(btn, getActionErrorMessage(resp, data, 'Failed'), 'error');
                return;
            }
            showStatus(btn, data.message || (data.success ? 'OK' : getActionErrorMessage(resp, data, 'Failed')), data.success ? 'success' : 'error');
        } catch (e) {
            showStatus(btn, 'Request failed: ' + e.message, 'error');
        }
    }, { label: 'Testing...' });
}

async function giveUpPost(postedId, btn) {
    const confirmed = await feConfirm({
        title: 'Give up on this item?',
        message: 'The feed will move past it and it will not be delivered.',
        confirmLabel: 'Give up',
        danger: true,
    });
    if (!confirmed) return;
    try {
        const resp = await fetch(`/api/history/${postedId}/give-up`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to give up on item'), 'error');
            return;
        }
        showStatus(btn, data.message || data.detail || (data.success ? 'Done' : getActionErrorMessage(resp, data, 'Failed to give up on item')), data.success ? 'success' : 'error');
        if (data.success) reloadPreservingScroll();
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

async function disableEcho(echoId, btn) {
    return toggleEcho(echoId, btn);
}

async function enableEcho(echoId, btn) {
    return toggleEcho(echoId, btn);
}

async function toggleEcho(echoId, btn) {
    try {
        const resp = await fetch(`/api/echoes/${echoId}/toggle`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to toggle echo'), 'error');
            return;
        }
        if (data.success) {
            reloadPreservingScroll();
        } else {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to toggle echo'), 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

function openPageDrawer(drawerId, focusId) {
    const drawer = document.getElementById(drawerId);
    if (!drawer) return;
    drawer.open = true;
    drawer.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    if (focusId) {
        const target = document.getElementById(focusId);
        if (target) {
            setTimeout(() => target.focus(), 60);
        }
    }
}

const ECHO_DEST_ID_FIELDS = {
    mastodon: 'account_id',
    email: 'email_account_id',
    bluesky: 'bluesky_account_id',
    microblog: 'microblog_account_id',
    matrix: 'matrix_account_id',
    discord: 'discord_account_id',
    telegram: 'telegram_account_id',
    webhook: 'webhook_account_id',
    github: 'github_account_id',
    tumblr: 'tumblr_account_id',
};

let echoDrawerReturnFocusEl = null;

function setEchoPresetHighlight(templateValue) {
    const form = document.getElementById('echo-editor-form');
    if (!form) return;
    form.querySelectorAll('.template-preset-btn').forEach((btn) => {
        const key = btn.dataset.preset;
        btn.classList.toggle('is-active', TEMPLATE_PRESETS[key] === templateValue);
    });
}

function _isEchoEditMode(form) {
    return Boolean(form && form.dataset.editingEchoId);
}

function _validateEchoCreateFormResult(form, { requireSelection = false } = {}) {
    if (_isEchoEditMode(form)) return { message: '', field: null };
    const checkboxes = Array.from(form.querySelectorAll('input[name="destinations"]'));
    const checked = checkboxes.filter((cb) => cb.checked);
    const deliveryMode = form.querySelector('select[name="delivery_mode"]');
    const mode = deliveryMode ? deliveryMode.value : 'instant';
    const hasNonEmail = checked.some((cb) => cb.dataset.destType !== 'email');

    if (checked.length > 5) {
        return {
            message: 'You can select up to 5 destinations at a time.',
            field: 'destinations',
        };
    }
    if (mode === 'digest' && checked.length > 0 && hasNonEmail) {
        return {
            message: 'Digest mode is only available for Email destinations. Switch delivery mode to Instant or uncheck non-Email destinations.',
            field: 'delivery_mode',
        };
    }
    if (requireSelection && checked.length === 0) {
        return {
            message: mode === 'digest'
                ? 'Select at least one Email destination for Digest mode.'
                : 'Select at least one destination.',
            field: 'destinations',
        };
    }
    return { message: '', field: null };
}

function _validateEchoCreateForm(form, opts = {}) {
    return _validateEchoCreateFormResult(form, opts).message;
}

const _ECHO_FIELD_ELEMENT_IDS = {
    template: 'echo-template',
    github_path: 'echo-github-path',
    github_commit: 'echo-github-commit',
    tumblr_state: 'echo-tumblr-state',
    tumblr_tags: 'echo-tumblr-tags',
    delivery_mode: 'echo-delivery-mode',
    drip_limit: 'echo-drip-limit',
    visibility: 'echo-visibility',
    filter_mode: 'echo-filter-mode',
    filter_keywords: 'echo-filter-keywords',
    content_warning: 'echo-content-warning',
};

const _ECHO_ADVANCED_FIELDS = new Set([
    'drip_limit',
    'filter_mode',
    'filter_keywords',
    'content_warning',
]);

function _focusEchoValidationField(form, field) {
    if (!form || !field) return;
    if (_ECHO_ADVANCED_FIELDS.has(field)) {
        const adv = document.getElementById('echo-advanced-options');
        if (adv) adv.open = true;
    }
    let target = null;
    if (field === 'destinations') {
        if (_isEchoEditMode(form)) {
            target = document.getElementById('echo-destination');
        } else {
            target = Array.from(form.querySelectorAll('input[name="destinations"]')).find((cb) => !cb.disabled) || null;
        }
    } else if (_ECHO_FIELD_ELEMENT_IDS[field]) {
        target = document.getElementById(_ECHO_FIELD_ELEMENT_IDS[field]);
    }
    if (target && !target.disabled && typeof target.focus === 'function') {
        target.focus();
    }
}

function _showEchoFormError(message, { scroll = false, field = null, form = null } = {}) {
    const errorEl = document.getElementById('echo-dest-validation-error');
    if (errorEl) {
        if (message) {
            errorEl.textContent = message;
            errorEl.hidden = false;
            if (scroll && typeof errorEl.scrollIntoView === 'function') {
                errorEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }
        } else {
            errorEl.textContent = '';
            errorEl.hidden = true;
        }
    }
    if (message && field) {
        _focusEchoValidationField(form || document.getElementById('echo-editor-form'), field);
    }
}

function _getEchoSelectedDestTypes(form) {
    const types = [];
    if (!form) return types;
    const isEdit = _isEchoEditMode(form);
    const destList = document.getElementById('echo-destinations-list');
    const destSelect = document.getElementById('echo-destination');

    if (isEdit && destSelect) {
        const selectedOpt = destSelect.selectedOptions && destSelect.selectedOptions[0];
        let destType = selectedOpt?.dataset.destType || '';
        if (!destType && destSelect.value && destSelect.value.includes(':')) {
            destType = destSelect.value.split(':')[0];
        }
        if (destType) types.push(destType);
    } else if (destList) {
        const checkboxes = Array.from(destList.querySelectorAll('input[name="destinations"]'));
        checkboxes.forEach((cb) => {
            if (!cb.checked || cb.disabled) return;
            const t = cb.dataset.destType || (cb.value || '').split(':')[0];
            if (t && !types.includes(t)) types.push(t);
        });
    } else if (destSelect) {
        const t = (destSelect.value || '').split(':')[0];
        if (t) types.push(t);
    }
    return types;
}

const _HTML_TAG_RE = /<[a-z][a-z0-9]*(?:\s[^<>]*)?\/?>/i;
const _CONTENT_HTML_VAR_RE = /\{\{[^}]*\bcontent_html\b[^}]*\}\}/i;

function updateEchoHtmlMarkupWarning(form, selectedTypesSet) {
    const warnEl = document.getElementById('echo-html-markup-warning');
    if (!warnEl) return;
    const activeForm = form || document.getElementById('echo-editor-form');
    if (!activeForm) {
        warnEl.hidden = true;
        warnEl.textContent = '';
        return;
    }
    const types = selectedTypesSet ? Array.from(selectedTypesSet) : _getEchoSelectedDestTypes(activeForm);
    const hasPlainText = types.some((t) => t !== 'email' && t !== 'matrix');
    const templateEl = activeForm.querySelector('textarea[name="template"]') || document.getElementById('echo-template');
    const templateVal = templateEl ? (templateEl.value || '') : '';
    const hasHtmlMarkup = _HTML_TAG_RE.test(templateVal) || _CONTENT_HTML_VAR_RE.test(templateVal);

    if (hasPlainText && hasHtmlMarkup) {
        warnEl.textContent = 'This template includes HTML tags or {{ content_html }}. Plain-text destinations will display raw markup.';
        warnEl.hidden = false;
    } else {
        warnEl.textContent = '';
        warnEl.hidden = true;
    }
}

function _setEchoDrawerMode(mode) {
    const form = document.getElementById('echo-editor-form');
    const isEdit = mode === 'edit';
    const multiWrap = document.getElementById('echo-destinations-wrap');
    const singleWrap = document.getElementById('echo-destination-wrap');
    const destSelect = document.getElementById('echo-destination');
    const destTypeInput = document.getElementById('destination-type');
    const destIdInput = document.getElementById('echo-destination-id');

    if (multiWrap) multiWrap.hidden = isEdit;
    if (form) {
        form.querySelectorAll('input[name="destinations"]').forEach((cb) => {
            cb.disabled = isEdit;
        });
    }
    if (singleWrap) singleWrap.hidden = !isEdit;
    if (destSelect) {
        destSelect.disabled = !isEdit;
        destSelect.required = isEdit;
    }
    if (destTypeInput) destTypeInput.disabled = !isEdit;
    if (destIdInput) destIdInput.disabled = !isEdit;
}

let _echoFormSubmitSeq = 0;

function resetEchoDrawerToCreate() {
    _echoFormSubmitSeq += 1;
    const form = document.getElementById('echo-editor-form');
    if (!form) return;
    form.action = '/api/echoes';
    delete form.dataset.editingEchoId;
    form.reset();
    _setEchoDrawerMode('create');

    const summary = document.getElementById('echo-drawer-summary');
    if (summary) summary.textContent = 'Create a new echo';
    const submitBtn = document.getElementById('echo-submit-btn');
    if (submitBtn) {
        submitBtn.textContent = 'Create Echo';
        submitBtn.disabled = false;
    }
    const cancelBtn = document.getElementById('echo-cancel-btn');
    if (cancelBtn) {
        cancelBtn.hidden = true;
        cancelBtn.style.display = 'none';
    }
    const dupNotice = document.getElementById('echo-duplicate-notice');
    if (dupNotice) {
        dupNotice.hidden = true;
        dupNotice.textContent = '';
    }

    const advDetails = document.getElementById('echo-advanced-options');
    if (advDetails) advDetails.open = false;

    const previewBox = form.querySelector('.template-preview');
    if (previewBox) previewBox.remove();

    const templateField = document.getElementById('echo-template');
    if (templateField) setEchoPresetHighlight(templateField.value);

    toggleDestFields();
}

function openCreateEchoDrawer() {
    echoDrawerReturnFocusEl = document.activeElement;
    resetEchoDrawerToCreate();
    openPageDrawer('new-echo-drawer', 'echo-feed');
}

function editEcho(echoId, triggerBtn) {
    const row = document.getElementById(`echo-row-${echoId}`);
    const form = document.getElementById('echo-editor-form');
    const drawer = document.getElementById('new-echo-drawer');
    if (!row || !form || !drawer) return;

    echoDrawerReturnFocusEl = triggerBtn || row.querySelector('.echo-edit-btn') || row.querySelector('button');

    const feedId = row.dataset.feedId || '';
    const destType = row.dataset.destinationType || '';
    const destId = row.dataset.destinationId || '';
    const template = row.dataset.template || '{{ title }} {{ link }}';
    const visibility = row.dataset.visibility || 'public';
    const filterKeywords = row.dataset.filterKeywords || '';
    const filterMode = row.dataset.filterMode || 'exclude';
    const contentWarning = row.dataset.contentWarning || '';
    const attachImage = row.dataset.attachImage === '1';
    const renderHtml = row.dataset.renderHtml === '1';
    const useMarkdown = row.dataset.useMarkdown === '1';
    const deliveryMode = row.dataset.deliveryMode || 'instant';
    const dripLimit = row.dataset.dripLimit || '0';
    const githubPath = row.dataset.githubPath || '';
    const githubCommit = row.dataset.githubCommit || '';
    const tumblrState = row.dataset.tumblrState || 'published';
    const tumblrTags = row.dataset.tumblrTags || '';
    const enabled = row.dataset.enabled === '1';

    form.action = `/api/echoes/${echoId}/edit`;
    form.dataset.editingEchoId = String(echoId);
    _setEchoDrawerMode('edit');

    const summary = document.getElementById('echo-drawer-summary');
    if (summary) summary.textContent = 'Edit echo';
    const submitBtn = document.getElementById('echo-submit-btn');
    if (submitBtn) {
        submitBtn.textContent = 'Save';
        submitBtn.disabled = false;
    }
    const cancelBtn = document.getElementById('echo-cancel-btn');
    if (cancelBtn) {
        cancelBtn.hidden = false;
        cancelBtn.style.display = '';
    }
    const dupNotice = document.getElementById('echo-duplicate-notice');
    if (dupNotice) {
        dupNotice.hidden = true;
        dupNotice.textContent = '';
    }

    const previewBox = form.querySelector('.template-preview');
    if (previewBox) previewBox.remove();

    const feedSelect = document.getElementById('echo-feed');
    if (feedSelect && feedId) feedSelect.value = feedId;

    const destSelect = document.getElementById('echo-destination');
    if (destSelect && destType && destId) {
        destSelect.value = `${destType}:${destId}`;
    }

    const visSelect = document.getElementById('echo-visibility');
    if (visSelect) visSelect.value = visibility;
    const useMdCb = document.getElementById('echo-use-markdown');
    if (useMdCb) useMdCb.checked = useMarkdown;

    const emailHtmlCb = document.getElementById('echo-email-render-html');
    if (emailHtmlCb) emailHtmlCb.checked = destType === 'email' && renderHtml;
    const matrixHtmlCb = document.getElementById('echo-matrix-render-html');
    if (matrixHtmlCb) matrixHtmlCb.checked = destType === 'matrix' && renderHtml;

    const ghPathInput = document.getElementById('echo-github-path');
    if (ghPathInput) ghPathInput.value = githubPath;
    const ghCommitInput = document.getElementById('echo-github-commit');
    if (ghCommitInput) ghCommitInput.value = githubCommit;

    const tumblrStateSel = document.getElementById('echo-tumblr-state');
    if (tumblrStateSel) tumblrStateSel.value = tumblrState;
    const tumblrTagsInput = document.getElementById('echo-tumblr-tags');
    if (tumblrTagsInput) tumblrTagsInput.value = tumblrTags;

    const templateField = document.getElementById('echo-template');
    if (templateField) {
        templateField.value = template;
        setEchoPresetHighlight(template);
    }

    const deliverySel = document.getElementById('echo-delivery-mode');
    if (deliverySel) deliverySel.value = deliveryMode;

    const enabledCb = document.getElementById('echo-enabled');
    if (enabledCb) enabledCb.checked = enabled;
    const attachCb = document.getElementById('echo-attach-image');
    if (attachCb) attachCb.checked = attachImage;

    const filterKwInput = document.getElementById('echo-filter-keywords');
    if (filterKwInput) filterKwInput.value = filterKeywords;
    const filterModeSel = document.getElementById('echo-filter-mode');
    if (filterModeSel) filterModeSel.value = filterMode;
    const cwInput = document.getElementById('echo-content-warning');
    if (cwInput) cwInput.value = contentWarning;
    const dripInput = document.getElementById('echo-drip-limit');
    if (dripInput) dripInput.value = dripLimit;

    const advDetails = document.getElementById('echo-advanced-options');
    if (advDetails) {
        const hasAdvanced = Boolean(
            filterKeywords.trim()
            || (destType === 'mastodon' && contentWarning.trim())
            || (deliveryMode === 'instant' && Number(dripLimit) > 0)
        );
        advDetails.open = hasAdvanced;
    }

    syncEchoDestination();

    drawer.open = true;
    drawer.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    destSelect?.focus();
}

function syncEchoDestination() {
    const destSelect = document.getElementById('echo-destination');
    if (!destSelect) {
        toggleDestFields();
        return;
    }

    const selectedOpt = destSelect.selectedOptions && destSelect.selectedOptions[0];
    let destType = selectedOpt?.dataset.destType || '';
    let destId = selectedOpt?.dataset.destId || '';
    if ((!destType || !destId) && destSelect.value && destSelect.value.includes(':')) {
        const parts = destSelect.value.split(':');
        destType = parts[0];
        destId = parts.slice(1).join(':');
    }

    const destTypeInput = document.getElementById('destination-type');
    if (destTypeInput) destTypeInput.value = destType;

    const destIdInput = document.getElementById('echo-destination-id');
    if (destIdInput) {
        const fieldName = ECHO_DEST_ID_FIELDS[destType] || 'account_id';
        destIdInput.name = fieldName;
        destIdInput.value = destId;
    }

    toggleDestFields();
}

function toggleDestFields() {
    const form = document.getElementById('echo-editor-form') || document.querySelector('.echo-form');
    if (!form) return;
    const isEdit = _isEchoEditMode(form);
    const destList = document.getElementById('echo-destinations-list');
    const destSelect = document.getElementById('echo-destination');

    let selectedTypes = new Set();
    let count = 0;

    if (isEdit && destSelect) {
        const selectedOpt = destSelect.selectedOptions && destSelect.selectedOptions[0];
        let destType = selectedOpt?.dataset.destType || '';
        if (!destType && destSelect.value && destSelect.value.includes(':')) {
            destType = destSelect.value.split(':')[0];
        }
        if (destType) {
            selectedTypes.add(destType);
            count = 1;
        }
    } else if (destList) {
        const checkboxes = Array.from(destList.querySelectorAll('input[name="destinations"]'));
        const checked = checkboxes.filter((cb) => cb.checked);
        count = checked.length;
        selectedTypes = new Set(checked.map((cb) => cb.dataset.destType || (cb.value || '').split(':')[0]).filter(Boolean));

        const countEl = document.getElementById('echo-dest-count');
        if (countEl) countEl.textContent = `(${count} selected)`;

        const submitBtn = document.getElementById('echo-submit-btn');
        if (submitBtn) {
            submitBtn.textContent = count > 1 ? `Create ${count} Echoes` : 'Create Echo';
        }

        const dupNotice = document.getElementById('echo-duplicate-notice');
        if (dupNotice && !dupNotice.hidden && count > 0) {
            dupNotice.hidden = true;
        }

        const atLimit = count >= 5;
        checkboxes.forEach((cb) => {
            cb.disabled = atLimit && !cb.checked;
        });
    } else if (destSelect) {
        const destType = (destSelect.value || '').split(':')[0];
        if (destType) {
            selectedTypes.add(destType);
            count = 1;
        }
    }

    const scopedBlocks = {
        mastodon: 'mastodon-fields',
        email: 'email-fields',
        matrix: 'matrix-fields',
        github: 'github-fields',
        tumblr: 'tumblr-fields',
    };
    Object.entries(scopedBlocks).forEach(([type, blockId]) => {
        const block = document.getElementById(blockId);
        if (!block) return;
        const active = selectedTypes.has(type);
        block.style.display = active ? '' : 'none';
        block.querySelectorAll('input, select, textarea').forEach((el) => {
            el.disabled = !active;
        });
    });

    const hasMastodon = selectedTypes.has('mastodon');
    const cwBlock = document.getElementById('content-warning-fields');
    if (cwBlock) {
        cwBlock.style.display = hasMastodon ? '' : 'none';
        cwBlock.querySelectorAll('input, select, textarea').forEach((el) => {
            el.disabled = !hasMastodon;
        });
    }

    const advSummary = document.getElementById('echo-advanced-summary');
    if (advSummary) {
        advSummary.textContent = hasMastodon
            ? 'Filters, content warning & rate limits (optional)'
            : 'Filters & rate limits (optional)';
    }

    const deliveryMode = form.querySelector('select[name="delivery_mode"]');
    const digestOption = deliveryMode?.querySelector('option[value="digest"]');
    if (isEdit) {
        const isEmail = selectedTypes.has('email');
        if (digestOption) {
            digestOption.disabled = !isEmail;
            digestOption.hidden = !isEmail;
        }
        if (deliveryMode && !isEmail && deliveryMode.value === 'digest') {
            deliveryMode.value = 'instant';
        }
    } else if (digestOption) {
        digestOption.disabled = false;
        digestOption.hidden = false;
    }

    const dripFields = document.getElementById('drip-fields');
    if (dripFields) {
        const showDrip = Boolean(deliveryMode && deliveryMode.value === 'instant');
        dripFields.style.display = showDrip ? '' : 'none';
    }

    const onlyGithub = count > 0 && selectedTypes.size === 1 && selectedTypes.has('github');
    const attachRow = document.getElementById('attach-image-fields');
    const attachCb = document.getElementById('echo-attach-image') || form.querySelector('input[name="attach_image"]');
    if (attachRow) attachRow.style.display = onlyGithub ? 'none' : '';
    if (attachCb) {
        attachCb.disabled = onlyGithub;
        if (onlyGithub) attachCb.checked = false;
    }

    const errorEl = document.getElementById('echo-dest-validation-error');
    const submitBtn = document.getElementById('echo-submit-btn');
    const errMsg = _validateEchoCreateForm(form, { requireSelection: false });
    if (errorEl) {
        if (errMsg) {
            errorEl.textContent = errMsg;
            errorEl.hidden = false;
        } else {
            errorEl.textContent = '';
            errorEl.hidden = true;
        }
    }
    if (submitBtn) {
        submitBtn.disabled = Boolean(errMsg);
    }

    updateEchoCadenceSummary();
    const mode = deliveryMode ? deliveryMode.value : 'instant';
    const selectedTypeList = Array.from(selectedTypes);
    const hasHtmlCapable = selectedTypes.has('email') || selectedTypes.has('matrix');
    const hasPlainText = selectedTypeList.some((t) => t !== 'email' && t !== 'matrix');
    const htmlAllowed = selectedTypes.size > 0 && !hasPlainText && hasHtmlCapable && mode === 'instant';
    const htmlPresetBtn = form.querySelector('.template-preset-btn[data-preset="newsletter-html"]');
    if (htmlPresetBtn) {
        htmlPresetBtn.disabled = !htmlAllowed;
        if (htmlAllowed) {
            htmlPresetBtn.removeAttribute('title');
        } else {
            htmlPresetBtn.title = 'Available only for instant Email and Matrix echoes.';
            htmlPresetBtn.classList.remove('is-active');
        }
    }
    const htmlGuardEl = document.getElementById('echo-html-preset-guard');
    if (htmlGuardEl) {
        const showMixedGuard = hasHtmlCapable && hasPlainText;
        htmlGuardEl.hidden = !showMixedGuard;
    }
    updateEchoHtmlMarkupWarning(form, selectedTypes);
    invalidateTemplatePreview(form);
}

function duplicateEcho(echoId) {
    const row = document.getElementById(`echo-row-${echoId}`);
    const drawer = document.getElementById('new-echo-drawer');
    const form = document.getElementById('echo-editor-form');
    if (!row || !drawer || !form) return;

    resetEchoDrawerToCreate();

    const feedSelect = form.querySelector('select[name="feed_id"]');
    if (feedSelect && row.dataset.feedId) feedSelect.value = row.dataset.feedId;

    const templateField = form.querySelector('textarea[name="template"]');
    if (templateField) {
        templateField.value = row.dataset.template || '';
        setEchoPresetHighlight(templateField.value);
    }

    const deliverySelect = form.querySelector('select[name="delivery_mode"]');
    if (deliverySelect) deliverySelect.value = row.dataset.deliveryMode || 'instant';

    const enabledCb = document.getElementById('echo-enabled');
    if (enabledCb) enabledCb.checked = row.dataset.enabled === '1';

    const attachCb = document.getElementById('echo-attach-image');
    if (attachCb) attachCb.checked = row.dataset.attachImage === '1';

    const kwInput = document.getElementById('echo-filter-keywords');
    const filterKeywords = row.dataset.filterKeywords || '';
    if (kwInput) kwInput.value = filterKeywords;

    const filterModeSelect = document.getElementById('echo-filter-mode');
    if (filterModeSelect) filterModeSelect.value = row.dataset.filterMode || 'exclude';

    const cwInput = document.getElementById('echo-content-warning');
    const contentWarning = row.dataset.contentWarning || '';
    if (cwInput) cwInput.value = contentWarning;

    const dripInput = document.getElementById('echo-drip-limit');
    const dripLimit = row.dataset.dripLimit || '0';
    if (dripInput) dripInput.value = dripLimit;

    const visSelect = form.querySelector('select[name="visibility"]');
    if (visSelect && row.dataset.visibility) visSelect.value = row.dataset.visibility;

    const mdCb = document.getElementById('echo-use-markdown');
    if (mdCb) mdCb.checked = row.dataset.useMarkdown === '1';

    const emailHtmlCb = document.getElementById('echo-email-render-html');
    if (emailHtmlCb) emailHtmlCb.checked = row.dataset.renderHtml === '1';

    const matrixHtmlCb = document.getElementById('echo-matrix-render-html');
    if (matrixHtmlCb) matrixHtmlCb.checked = row.dataset.renderHtml === '1';

    const ghPathInput = document.getElementById('echo-github-path');
    if (ghPathInput) ghPathInput.value = row.dataset.githubPath || '';

    const ghCommitInput = document.getElementById('echo-github-commit');
    if (ghCommitInput) ghCommitInput.value = row.dataset.githubCommit || '';

    const tumblrStateSelect = document.getElementById('echo-tumblr-state');
    if (tumblrStateSelect && row.dataset.tumblrState) tumblrStateSelect.value = row.dataset.tumblrState;

    const tumblrTagsInput = document.getElementById('echo-tumblr-tags');
    if (tumblrTagsInput) tumblrTagsInput.value = row.dataset.tumblrTags || '';

    const advDetails = document.getElementById('echo-advanced-options');
    if (advDetails) {
        advDetails.open = Boolean(
            filterKeywords.trim() || contentWarning.trim() || Number(dripLimit) > 0
        );
    }

    form.querySelectorAll('input[name="destinations"]').forEach((cb) => {
        cb.checked = false;
    });

    toggleDestFields();

    const dupNotice = document.getElementById('echo-duplicate-notice');
    if (dupNotice) {
        dupNotice.textContent = 'Echo settings copied. Select one or more destinations below and click Create Echo.';
        dupNotice.hidden = false;
    }

    drawer.open = true;
    drawer.scrollIntoView({ behavior: 'smooth', block: 'start' });
    const firstDestCb = form.querySelector('input[name="destinations"]');
    if (firstDestCb) {
        setTimeout(() => firstDestCb.focus(), 60);
    }
}

function _formatCadenceInterval(minutes) {
    const mins = Number(minutes) || 240;
    if (mins % 60 === 0 && mins >= 60) {
        const hrs = mins / 60;
        return `every ${hrs} hour${hrs === 1 ? '' : 's'} (${mins} min)`;
    }
    return `every ${mins} min`;
}

function updateEchoCadenceSummary() {
    const box = document.getElementById('echo-cadence-summary');
    const textEl = document.getElementById('echo-cadence-summary-text');
    const deliveryMode = document.getElementById('echo-delivery-mode');
    if (!box || !textEl || !deliveryMode) return;

    const mode = deliveryMode.value;
    if (mode !== 'queue' && mode !== 'review') {
        box.hidden = true;
        return;
    }

    const form = document.getElementById('echo-editor-form') || document;
    let destKey = '';
    if (_isEchoEditMode(form)) {
        const destSelect = document.getElementById('echo-destination');
        destKey = destSelect ? destSelect.value : '';
    } else {
        const checked = form.querySelector('#echo-destinations-list input[name="destinations"]:checked');
        destKey = checked ? checked.value : '';
    }

    let cadenceMap = {};
    const dataEl = document.getElementById('queue-cadence-data');
    if (dataEl && dataEl.textContent) {
        try { cadenceMap = JSON.parse(dataEl.textContent); } catch (_) { cadenceMap = {}; }
    }
    const cfg = (destKey && cadenceMap[destKey]) || { interval_minutes: 240, active_hours: '09:00-21:00', timezone: '', active_days: '' };
    const intervalText = _formatCadenceInterval(cfg.interval_minutes);
    const activeHours = (cfg.active_hours || '').trim();
    const cfgTz = (cfg.timezone || '').trim();
    let hoursText = '24h (posts any hour)';
    const winMatch = /^(\d{2}:\d{2})-(\d{2}:\d{2})$/.exec(activeHours);
    if (winMatch) {
        if (cfgTz) {
            hoursText = `Active hours: ${winMatch[1]}\u2013${winMatch[2]} (${cfgTz})`;
        } else {
            const tzOffset = new Date().getTimezoneOffset();
            if (typeof _utcHmToLocal === 'function') {
                const localStart = _utcHmToLocal(winMatch[1], tzOffset);
                const localEnd = _utcHmToLocal(winMatch[2], tzOffset);
                hoursText = `Active hours: ${localStart}\u2013${localEnd} local (${winMatch[1]}\u2013${winMatch[2]} UTC)`;
            } else {
                hoursText = `Active hours: ${winMatch[1]}\u2013${winMatch[2]} UTC`;
            }
        }
    }
    const rawDays = (cfg.active_days || '').trim();
    if (rawDays && rawDays !== '1,2,3,4,5,6,7') {
        const dayNames = { '1': 'Mon', '2': 'Tue', '3': 'Wed', '4': 'Thu', '5': 'Fri', '6': 'Sat', '7': 'Sun' };
        const labels = rawDays.split(',').map((d) => dayNames[d.trim()]).filter(Boolean);
        if (labels.length) {
            hoursText += ` \u00b7 ${labels.join(', ')}`;
        }
    }

    textEl.textContent = `Queue cadence: ${intervalText} \u00b7 ${hoursText}`;
    box.hidden = false;
}

const echoEditorForm = document.getElementById('echo-editor-form');
if (echoEditorForm) {
    if (_isEchoEditMode(echoEditorForm)) {
        syncEchoDestination();
    } else {
        toggleDestFields();
    }
    echoEditorForm.addEventListener('submit', async (e) => {
        const clientResult = _validateEchoCreateFormResult(echoEditorForm, { requireSelection: true });
        if (clientResult.message) {
            e.preventDefault();
            _showEchoFormError(clientResult.message, {
                scroll: true,
                field: clientResult.field,
                form: echoEditorForm,
            });
            return;
        }
        e.preventDefault();
        const mySeq = ++_echoFormSubmitSeq;
        const submitBtn = document.getElementById('echo-submit-btn');
        const origText = submitBtn ? submitBtn.textContent : '';
        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.textContent = _isEchoEditMode(echoEditorForm) ? 'Saving...' : 'Creating...';
        }
        try {
            const resp = await fetch(echoEditorForm.action || '/api/echoes', {
                method: 'POST',
                body: new FormData(echoEditorForm),
                headers: { Accept: 'application/json' },
            });
            if (mySeq !== _echoFormSubmitSeq) return;
            const data = await parseActionResponse(resp);
            if (mySeq !== _echoFormSubmitSeq) return;
            if (resp.ok && data && data.success) {
                window.location.assign(data.redirect || '/echoes');
                return;
            }
            if (resp.ok && resp.redirected && resp.url) {
                window.location.assign(resp.url);
                return;
            }
            const msg = getActionErrorMessage(resp, data, 'Could not save echo. Please check your inputs.');
            _showEchoFormError(msg, {
                scroll: true,
                field: data && typeof data.field === 'string' ? data.field : null,
                form: echoEditorForm,
            });
        } catch (err) {
            if (mySeq !== _echoFormSubmitSeq) return;
            _showEchoFormError('Request failed: ' + err.message, {
                scroll: true,
                form: echoEditorForm,
            });
        } finally {
            if (mySeq === _echoFormSubmitSeq && submitBtn) {
                submitBtn.textContent = origText;
                const liveErr = _validateEchoCreateForm(echoEditorForm, { requireSelection: false });
                submitBtn.disabled = Boolean(liveErr);
            }
        }
    });
}

function cancelEdit(echoId) {
    const drawer = document.getElementById('new-echo-drawer');
    const returnEl = echoDrawerReturnFocusEl
        || (echoId ? document.querySelector(`#echo-row-${echoId} .echo-edit-btn, #echo-row-${echoId} button`) : null);
    echoDrawerReturnFocusEl = null;

    resetEchoDrawerToCreate();
    if (drawer) drawer.open = false;
    returnEl?.focus();
}

function cancelFeedEdit(feedId) {
    const key = 'feed-' + feedId;
    const row = document.getElementById(`feed-row-${feedId}`);
    if (row && editState.has(key)) {
        row.innerHTML = editState.get(key);
        editState.delete(key);
        // Same focus-return contract as cancelEdit.
        row.querySelector('button')?.focus();
    }
}

const TEMPLATE_PRESETS = {
    'title-link': '{{ title }} {{ link }}',
    'title-summary': '{% if summary %}{{ title }}\n\n{{ summary | truncate(200) }}\n\n{{ link }}{% else %}{{ title }} {{ link }}{% endif %}',
    'article-excerpt': '{{ title }}\n\n{{ (content or summary) | truncate(280) }}\n\nRead more: {{ link }}',
    'newsletter-html': '<h2><a href="{{ link }}">{{ title }}</a></h2>\n{{ content_html or summary }}',
};

function clearActiveTemplatePresets(textarea) {
    const field = textarea?.closest('.form-field');
    if (!field) return;
    field.querySelectorAll('.template-preset-btn.is-active').forEach((btn) => {
        btn.classList.remove('is-active');
    });
}

const PREVIEW_INVALIDATING_FIELDS = new Set([
    'destination_type',
    'feed_id',
    'template',
    'filter_keywords',
    'filter_mode',
]);

function invalidateTemplatePreview(formOrEl) {
    if (!formOrEl) return;
    const form = formOrEl.tagName === 'FORM'
        ? formOrEl
        : (typeof formOrEl.closest === 'function' ? formOrEl.closest('form') : null);
    if (!form) return;
    form.querySelectorAll('.template-preview').forEach((box) => box.remove());
}

function markTemplateCaretTouched(e) {
    const target = e.target;
    if (target && target.matches && target.matches('textarea[name="template"]')) {
        target.dataset.caretTouched = '1';
    }
}

// Track deliberate caret movement (click/keyup/select), not bare focus,
// so Tab-focusing a textarea at index 0 still appends chips at the end.
document.addEventListener('click', markTemplateCaretTouched);
document.addEventListener('keyup', markTemplateCaretTouched);
document.addEventListener('select', markTemplateCaretTouched);

document.addEventListener('input', (e) => {
    const target = e.target;
    if (!target || !target.name) return;
    if (target.matches && target.matches('textarea[name="template"]')) {
        clearActiveTemplatePresets(target);
        const ownerForm = typeof target.closest === 'function' ? target.closest('form') : null;
        if (ownerForm && ownerForm.id === 'echo-editor-form') {
            updateEchoHtmlMarkupWarning(ownerForm);
        }
    }
    if (PREVIEW_INVALIDATING_FIELDS.has(target.name)) {
        invalidateTemplatePreview(target);
    }
});

document.addEventListener('change', (e) => {
    const target = e.target;
    if (!target || !target.name) return;
    if (PREVIEW_INVALIDATING_FIELDS.has(target.name)) {
        invalidateTemplatePreview(target);
    }
});

function applyTemplatePreset(btn) {
    if (btn.disabled) return;
    const key = btn.dataset.preset;
    const preset = TEMPLATE_PRESETS[key];
    if (typeof preset !== 'string') return;

    const field = btn.closest('.form-field');
    const textarea = (field && field.querySelector('textarea[name="template"]')) || document.getElementById('echo-template');
    if (!textarea) return;

    textarea.value = preset;
    delete textarea.dataset.caretTouched;
    textarea.dispatchEvent(new Event('input', { bubbles: true }));

    const group = btn.closest('.template-presets');
    if (group) {
        group.querySelectorAll('.template-preset-btn').forEach((other) => {
            other.classList.toggle('is-active', other === btn);
        });
    }

    if (key === 'newsletter-html') {
        const form = btn.closest('form') || document;
        form.querySelectorAll('#echo-email-render-html, #echo-matrix-render-html').forEach((cb) => {
            const row = cb.closest('.dest-block, .form-row');
            if (!cb.disabled && row && row.style.display !== 'none') {
                cb.checked = true;
            }
        });
    }
}

const PREVIEW_DEST_LABELS = {
    bluesky: 'Bluesky',
    mastodon: 'Mastodon',
    discord: 'Discord',
    telegram: 'Telegram',
    matrix: 'Matrix',
    email: 'Email',
    microblog: 'Micro.blog',
    webhook: 'Webhook',
    github: 'GitHub',
    tumblr: 'Tumblr',
};

function insertTemplateVar(btn) {
    const host = btn.closest('.form-field') || btn.closest('form');
    const textarea = host ? host.querySelector('textarea[name="template"]') : null;
    if (!textarea) return;

    const token = btn.dataset.var || btn.textContent || '';
    if (!token) return;
    const value = textarea.value || '';
    const caretTouched = textarea.dataset.caretTouched === '1';
    const start = caretTouched && typeof textarea.selectionStart === 'number'
        ? textarea.selectionStart
        : value.length;
    const end = caretTouched && typeof textarea.selectionEnd === 'number'
        ? textarea.selectionEnd
        : start;

    const before = value.slice(0, start);
    const after = value.slice(end);
    const prefix = before.length > 0 && !/\s$/.test(before) ? ' ' : '';
    const suffix = after.length > 0 && !/^\s/.test(after) ? ' ' : '';
    textarea.value = before + prefix + token + suffix + after;
    const caret = before.length + prefix.length + token.length;
    textarea.dataset.caretTouched = '1';
    textarea.focus();
    textarea.setSelectionRange(caret, caret);
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
}

function toggleMoreTemplateVars(btn) {
    const picker = btn.closest('.template-var-picker');
    const more = picker ? picker.querySelector('.template-var-more') : null;
    if (!more) return;

    const willOpen = more.hidden;
    more.hidden = !willOpen;
    btn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
    btn.textContent = willOpen ? 'Fewer variables' : 'More variables';
}

let previewTemplateReqSeq = 0;
const _previewBoxSeq = new WeakMap();
const _previewBtnSeq = new WeakMap();

function _renderPreviewCardsHtml(items, destKey, destLabel, warnIcon) {
    return items.map((it) => {
        const isFiltered = Boolean(it.filtered);
        const isOver = Boolean(it.over_limit);
        const unit = it.unit || 'chars';
        const length = typeof it.length === 'number' ? it.length : (it.rendered || '').length;
        const hasLimit = it.limit !== null && it.limit !== undefined;
        const classes = ['preview-item'];
        if (isFiltered) {
            classes.push('preview-item--filtered');
        } else if (isOver) {
            classes.push('preview-item--over');
        }

        const filterBadge = isFiltered
            ? `<span class="badge badge-muted preview-filter-badge">Skipped: ${escapeHTML(it.filter_reason || 'filtered')}</span>`
            : '<span class="badge badge-success preview-filter-badge">Would post</span>';

        const counterText = hasLimit
            ? `${length} / ${escapeHTML(String(it.limit))} ${escapeHTML(unit)}${isOver ? ' &middot; Truncated' : ''}`
            : `${length} ${escapeHTML(unit)}`;
        const counterHtml = `<span class="preview-counter${isOver && !isFiltered ? ' preview-counter--over' : ''}">${counterText}</span>`;

        let noticeHtml = '';
        let bodyText = it.rendered || '';
        if (isOver && it.truncated_preview !== null && it.truncated_preview !== undefined) {
            const detailMsg = destKey === 'bluesky'
                ? `Exceeds ${it.limit} ${unit}. Bluesky will truncate this post and preserve any trailing link.`
                : `Exceeds ${it.limit} ${unit}. ${destLabel} will truncate this post before sending.`;
            noticeHtml = `<div class="preview-truncation-notice">${warnIcon}<span>${escapeHTML(detailMsg)}</span></div>`;
            bodyText = it.truncated_preview;
        }

        return `<article class="${classes.join(' ')}">`
            + `<div class="preview-item-head">`
            + `<div class="preview-item-meta"><span class="preview-title">${escapeHTML(it.title || '(untitled)')}</span>${filterBadge}</div>`
            + counterHtml
            + `</div>`
            + noticeHtml
            + `<pre class="preview-body">${escapeHTML(bodyText)}</pre>`
            + `</article>`;
    }).join('');
}

async function previewTemplate(btn) {
    if (!btn || btn.disabled) return;
    const form = btn.closest('form');
    if (!form) return;

    const templateField = form.querySelector('textarea[name="template"]');
    const feedSelect = form.querySelector('select[name="feed_id"]');
    const destTypeEl = form.querySelector('[name="destination_type"]:not(:disabled)');
    const destSelect = form.querySelector('#echo-destination:not(:disabled)');
    const checkedDestBoxes = Array.from(form.querySelectorAll('input[name="destinations"]'))
        .filter((cb) => !cb.disabled && cb.checked);
    const selectedDestTypes = [];
    if (_isEchoEditMode(form)) {
        const single = (destTypeEl && destTypeEl.value)
            || (destSelect && destSelect.value && destSelect.value.split(':')[0])
            || '';
        if (single) selectedDestTypes.push(single);
    } else if (checkedDestBoxes.length > 0) {
        checkedDestBoxes.forEach((cb) => {
            const t = cb.dataset.destType || (cb.value || '').split(':')[0];
            if (t && !selectedDestTypes.includes(t)) {
                selectedDestTypes.push(t);
            }
        });
    } else {
        const fallbackDest = (destTypeEl && destTypeEl.value)
            || (destSelect && destSelect.value && destSelect.value.split(':')[0])
            || '';
        if (fallbackDest) selectedDestTypes.push(fallbackDest);
    }
    const resolvedDestType = selectedDestTypes[0] || '';
    const filterKeywordsInput = form.querySelector('input[name="filter_keywords"]');
    const filterModeSelect = form.querySelector('select[name="filter_mode"]');
    if (!templateField) return;
    if (!feedSelect) {
        showStatus(btn, 'Preview needs a feed selector on this form.', 'error');
        return;
    }
    if (!feedSelect.value) {
        showStatus(btn, 'Select a feed first, then preview.', 'error');
        return;
    }

    const previewHost = btn.closest('.form-field') || btn.parentElement;
    let box = previewHost.querySelector('.template-preview');
    if (!box) {
        box = document.createElement('div');
        box.className = 'template-preview';
        // Injected asynchronously: without a live region a screen reader never
        // learns the preview rendered.
        box.setAttribute('role', 'status');
        box.setAttribute('aria-live', 'polite');
        previewHost.appendChild(box);
    }

    const reqSeq = ++previewTemplateReqSeq;
    _previewBoxSeq.set(box, reqSeq);
    _previewBtnSeq.set(btn, reqSeq);
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Previewing...';
    box.innerHTML = '<p class="hint">Rendering against latest feed items...</p>';

    const body = new FormData();
    body.append('template', templateField.value);
    body.append('feed_id', feedSelect.value);
    if (resolvedDestType) {
        body.append('destination_type', resolvedDestType);
    }
    selectedDestTypes.forEach((dt) => {
        body.append('destination_types', dt);
    });
    if (filterKeywordsInput && filterKeywordsInput.value.trim()) {
        body.append('filter_keywords', filterKeywordsInput.value);
    }
    if (filterModeSelect && filterModeSelect.value) {
        body.append('filter_mode', filterModeSelect.value);
    }

    try {
        const resp = await fetch('/api/preview', { method: 'POST', body });
        const data = await parseActionResponse(resp);
        if (_previewBoxSeq.get(box) !== reqSeq) return;
        if (!resp.ok || !data || !data.success) {
            const msg = getActionErrorMessage(resp, data, 'Preview failed');
            box.innerHTML = `<p class="preview-error">${escapeHTML(msg)}</p>`;
            return;
        }
        if (!data.items || data.items.length === 0) {
            box.innerHTML = '<p class="hint">This feed has no items to preview.</p>';
            return;
        }

        const warnIcon = '<svg aria-hidden="true" class="preview-warn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>';
        const destEntries = Array.isArray(data.destinations) && data.destinations.length > 0
            ? data.destinations
            : [{
                destination_type: data.destination_type || resolvedDestType || '',
                limit: data.limit,
                unit: data.unit || 'chars',
                truncated_count: data.items.filter((it) => Boolean(it.over_limit) && !Boolean(it.filtered)).length,
                items: data.items,
            }];

        const firstTruncatedIdx = destEntries.findIndex((entry) => (entry.truncated_count || 0) > 0);
        let activeIdx = firstTruncatedIdx >= 0 ? firstTruncatedIdx : 0;

        const renderActivePreview = (idx) => {
            const active = destEntries[idx] || destEntries[0];
            const destKey = active.destination_type || '';
            const destLabel = PREVIEW_DEST_LABELS[destKey]
                || (destKey ? destKey.charAt(0).toUpperCase() + destKey.slice(1) : 'Destination');
            const limitLabel = active.limit != null
                ? `<span class="preview-limit-meta">${escapeHTML(destLabel)} limit: ${escapeHTML(String(active.limit))} ${escapeHTML(active.unit || 'chars')}</span>`
                : '';
            const headerHtml = `<div class="preview-header"><span class="preview-header-title">Live Preview (Recent Feed Items)</span>${limitLabel}</div>`;

            let tabsHtml = '';
            if (destEntries.length > 1) {
                const tabBtns = destEntries.map((entry, tabIdx) => {
                    const key = entry.destination_type || '';
                    const label = PREVIEW_DEST_LABELS[key]
                        || (key ? key.charAt(0).toUpperCase() + key.slice(1) : 'Destination');
                    const truncCount = Number(entry.truncated_count || 0);
                    const isSelected = tabIdx === idx;
                    const statusHtml = truncCount > 0
                        ? `<span class="preview-tab-status preview-tab-status--warn">&middot; ${truncCount} truncated</span>`
                        : '<span class="preview-tab-status preview-tab-status--ok">&middot; OK</span>';
                    return `<button type="button" role="tab" class="preview-tab${isSelected ? ' is-active' : ''}"`
                        + ` aria-selected="${isSelected ? 'true' : 'false'}"`
                        + ` tabindex="${isSelected ? '0' : '-1'}"`
                        + ` data-preview-tab-idx="${tabIdx}"`
                        + ` data-preview-dest="${escapeHTML(key)}">`
                        + `<span>${escapeHTML(label)}</span> ${statusHtml}`
                        + `</button>`;
                }).join('');
                tabsHtml = `<div class="preview-tabs" role="tablist" aria-label="Preview by destination">${tabBtns}</div>`;
            }

            const cardsHtml = _renderPreviewCardsHtml(active.items || [], destKey, destLabel, warnIcon);
            box.innerHTML = headerHtml + tabsHtml + `<div class="preview-cards" role="tabpanel">${cardsHtml}</div>`;

            if (destEntries.length > 1) {
                const tabButtons = Array.from(box.querySelectorAll('.preview-tab'));
                tabButtons.forEach((tabBtn) => {
                    tabBtn.addEventListener('click', () => {
                        const nextIdx = Number(tabBtn.dataset.previewTabIdx);
                        if (!Number.isNaN(nextIdx) && nextIdx !== activeIdx) {
                            activeIdx = nextIdx;
                            renderActivePreview(activeIdx);
                            const refreshed = box.querySelector(`.preview-tab[data-preview-tab-idx="${activeIdx}"]`);
                            if (refreshed && typeof refreshed.focus === 'function') refreshed.focus();
                        }
                    });
                    tabBtn.addEventListener('keydown', (ev) => {
                        if (ev.key !== 'ArrowRight' && ev.key !== 'ArrowLeft') return;
                        ev.preventDefault();
                        const delta = ev.key === 'ArrowRight' ? 1 : -1;
                        activeIdx = (activeIdx + delta + destEntries.length) % destEntries.length;
                        renderActivePreview(activeIdx);
                        const refreshed = box.querySelector(`.preview-tab[data-preview-tab-idx="${activeIdx}"]`);
                        if (refreshed && typeof refreshed.focus === 'function') refreshed.focus();
                    });
                });
            }
        };

        renderActivePreview(activeIdx);
    } catch (e) {
        if (_previewBoxSeq.get(box) !== reqSeq) return;
        box.innerHTML = `<p class="preview-error">${escapeHTML('Request failed: ' + e.message)}</p>`;
    } finally {
        if (_previewBtnSeq.get(btn) === reqSeq) {
            btn.disabled = false;
            btn.textContent = origText;
        }
    }
}

function escapeHTML(str) {
    const div = document.createElement('div');
    div.appendChild(document.createTextNode(str));
    // innerHTML serialization escapes & < > but NOT double quotes; these
    // helpers interpolate into double-quoted attributes, so escape them too.
    return div.innerHTML.replace(/"/g, '&quot;');
}

// Convert server UTC timestamps to the viewer's local timezone (issue #4)
// and locale (issue #6). Passing `navigator.languages` (the user's ordered
// browser language preferences) explicitly makes the output follow the
// locale the user configured, not just the browser UI language.
// <time class="local-time" datetime="2026-08-24T06:46:00Z">fallback</time>
function formatLocalTimes() {
    const locales = (navigator.languages && navigator.languages.length) ? navigator.languages : undefined;
    document.querySelectorAll('time.local-time').forEach((el) => {
        const raw = el.getAttribute('datetime');
        if (!raw) return;
        const dateOnly = /^\d{4}-\d{2}-\d{2}$/.test(raw);
        let d;
        if (dateOnly) {
            // Date-only strings parse as UTC midnight; building the Date
            // from parts keeps it on the local calendar day (no off-by-one).
            const parts = raw.split('-');
            d = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]));
        } else {
            d = new Date(raw);
        }
        if (isNaN(d.getTime())) return; // keep the UTC fallback text
        el.textContent = dateOnly ? d.toLocaleDateString(locales) : d.toLocaleString(locales);
    });
}

/* Theme toggle — 3-state cycle: auto (follow device) → light → dark.
   'auto' is the escape hatch from the old two-state toggle: once any click
   wrote a stored value, the device preference was overridden forever with
   no way back (reported: "light/dark mode does not follow the device"). */
(function () {
    const btn = document.getElementById('theme-toggle');
    if (!btn) return;

    const LIVE = document.getElementById('theme-mode-live');
    const mqLight = window.matchMedia('(prefers-color-scheme: light)');
    const ORDER = ['auto', 'light', 'dark'];

    function readStorage() {
        try {
            const stored = localStorage.getItem('feedecho-theme');
            return (stored === 'light' || stored === 'dark') ? stored : 'auto';
        } catch (e) {
            return null; // storage unavailable: caller falls back to the closure copy
        }
    }

    // Closure copy of the current mode. localStorage can throw on EVERY
    // access (Safari private mode with cookies blocked): readStorage() then
    // returns null and the click cycle would dead-end on 'light'. The click
    // handler keeps this variable in sync and storedMode() prefers it.
    let mode = readStorage() || 'auto';

    function storedMode() {
        return mode && ORDER.includes(mode) ? mode : 'auto';
    }

    function applyTheme(mode) {
        // 'auto' resolves through the live media query each time so the
        // rendered theme is always current, even mid-session OS switches.
        const theme = mode === 'auto'
            ? (mqLight.matches ? 'light' : 'dark')
            : mode;
        document.documentElement.setAttribute('data-theme', theme);
        document.documentElement.setAttribute('data-theme-mode', mode);
        return theme;
    }

    function render(mode, announce) {
        // Show what the NEXT click does; 'auto' is announced as such so the
        // user can tell an OS-following state from a pinned one.
        const next = ORDER[(ORDER.indexOf(mode) + 1) % ORDER.length];
        const label = next === 'auto' ? 'Switch to auto theme (follow device)'
            : next === 'light' ? 'Switch to light theme' : 'Switch to dark theme';
        btn.setAttribute('aria-label', label);
        btn.setAttribute('title', label);
        btn.removeAttribute('aria-pressed');
        // Glyph per mode: half-moon = auto (follows device), sun = pinned
        // light, moon = pinned dark.
        btn.textContent = mode === 'auto' ? '◐' : (mode === 'light' ? '☀' : '☾');
        // Only user/system-initiated changes speak; the startup render must
        // stay silent or every navigation announces the theme (aria-live
        // regions announce on content CHANGE, and set on load counts).
        if (announce && LIVE) {
            LIVE.textContent = mode === 'auto'
                ? 'Theme follows device settings'
                : 'Theme set to ' + mode + ' manually';
        }
    }

    applyTheme(storedMode());
    render(mode, false);

    btn.addEventListener('click', function () {
        const next = ORDER[(ORDER.indexOf(storedMode()) + 1) % ORDER.length];
        try {
            if (next === 'auto') localStorage.removeItem('feedecho-theme');
            else localStorage.setItem('feedecho-theme', next);
        } catch (e) {}
        mode = next;
        applyTheme(next);
        render(next, true);
    });

    // While in auto, follow device changes live.
    // Legacy WebKit (< iOS 14) only has the addListener form; the guard is
    // cheap and Brian's report came from an iOS Safari.
    const onSystemChange = function () {
        if (storedMode() !== 'auto') return;
        applyTheme('auto');
        render('auto', true);
    };
    if (mqLight.addEventListener) mqLight.addEventListener('change', onSystemChange);
    else if (mqLight.addListener) mqLight.addListener(onSystemChange);
})();

// app.js is a classic script at the end of <body>, so the DOM is parsed.
formatLocalTimes();

// Mobile table semantics: the <=640px card layout sets thead and all table
// elements to display:block, which strips table semantics, and leaves each
// cell labelled only by ::before content from data-label that many screen
// readers never announce. Hydrate the header text into every cell as real
// (visually hidden) text; CSS keeps the ::before for sighted narrow layouts.
// role="cell" keeps the value from being double-announced with the sr-only
// copy present.
function hydrateTableHeaders() {
    document.querySelectorAll('table.data-table').forEach((table) => {
        const headers = Array.from(table.querySelectorAll('thead th')).map((th) => th.textContent.trim());
        if (!headers.length) return;
        table.querySelectorAll('tbody tr').forEach((tr) => {
            tr.querySelectorAll('td[data-label]').forEach((td) => {
                if (td.querySelector('.sr-only.table-label')) return;
                const label = document.createElement('span');
                label.className = 'sr-only table-label';
                label.textContent = td.dataset.label;
                td.setAttribute('role', 'cell');
                td.insertBefore(label, td.firstChild);
            });
        });
    });
}
hydrateTableHeaders();

// ── Reader (issue #11) ─────────────────────────────────────────────────────
function readerNextEntry(entry) {
    let n = entry.nextElementSibling;
    while (n && !n.classList.contains('reader-entry')) n = n.nextElementSibling;
    return n;
}

function readerList(entry) {
    return entry.closest('.reader-item-list');
}

function readerApplyStar(btn, starred) {
    btn.classList.toggle('is-starred', starred);
    const svg = btn.querySelector('.action-btn__star svg');
    if (svg) svg.setAttribute('fill', starred ? 'currentColor' : 'none');
    btn.setAttribute('aria-pressed', starred ? 'true' : 'false');
}

function readerAdjustUnread(feedId, delta) {
    if (!feedId || !delta) return;
    const feed = document.querySelector(`li.reader-feed[data-feed-id="${feedId}"]`);
    if (!feed) return;
    const badge = feed.querySelector('.reader-feed-unread');
    if (!badge) {
        if (delta > 0) {
            const meta = feed.querySelector('.reader-feed-meta');
            const span = document.createElement('span');
            span.className = 'reader-feed-unread';
            span.textContent = '1';
            (meta || feed).appendChild(span);
        }
        return;
    }
    const n = parseInt(badge.textContent, 10) + delta;
    if (n <= 0) badge.remove();
    else badge.textContent = String(n);
}

// Sticky-header offset: keep the next card just below the navbar.
const READER_HEADER_OFFSET = 72;

function readerRemoveAndAdvance(entry) {
    const list = readerList(entry);
    const next = readerNextEntry(entry);
    const wasCurrent = entry.classList.contains('reader-current');
    entry.remove();
    if (next) {
        // Keep keyboard focus flowing: if the removed card was the "current"
        // one, the next card inherits the highlight.
        if (wasCurrent) next.classList.add('reader-current');
        // The next card slides up into the removed one's place. Only nudge the
        // viewport if its top ended up hidden under the sticky header.
        const top = next.getBoundingClientRect().top;
        if (top < READER_HEADER_OFFSET) {
            scrollBy({ top: top - READER_HEADER_OFFSET, behavior: 'smooth' });
        }
        next.querySelector('summary')?.focus({ preventScroll: true });
    } else if (list && !list.querySelector('.reader-entry')) {
        reloadPreservingScroll(); // list is empty -> reload to surface the empty state
    }
}

function readerSetReadButtonLabel(btn, isRead) {
    const text = isRead ? 'Mark unread' : 'Mark read';
    const labelEl = btn.querySelector('.reader-read-label');
    if (labelEl) {
        labelEl.textContent = text;
    } else {
        btn.textContent = text;
    }
}

async function readerToggleRead(itemId, btn) {
    return withBusy(btn, async () => {
        const entry = btn.closest('.reader-entry');
        try {
            const resp = await fetch(`/api/reader/${itemId}/read`, { method: 'POST' });
            const data = await resp.json();
            if (!resp.ok) { showStatus(btn, data.detail || 'Failed', 'error'); return; }
            readerAdjustUnread(entry.dataset.feedId, data.is_read ? -1 : 1);
            const list = readerList(entry);
            if (list && list.dataset.view === 'unread' && data.is_read) {
                readerRemoveAndAdvance(entry);
            } else {
                const details = entry.querySelector('.reader-item');
                details.classList.toggle('unread', !data.is_read);
                readerSetReadButtonLabel(btn, data.is_read);
            }
        } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    }, { preserveLabel: true });
}

async function readerToggleStar(itemId, btn) {
    return withBusy(btn, async () => {
        const entry = btn.closest('.reader-entry');
        try {
            const resp = await fetch(`/api/reader/${itemId}/star`, { method: 'POST' });
            const data = await resp.json();
            if (!resp.ok) { showStatus(btn, data.detail || 'Failed', 'error'); return; }
            const list = readerList(entry);
            if (list && list.dataset.view === 'starred' && !data.starred) {
                readerRemoveAndAdvance(entry);
            } else {
                readerApplyStar(btn, data.starred);
            }
        } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    }, { preserveLabel: true });
}

async function readerToggleFeed(feedId, btn) {
    return withBusy(btn, async () => {
        try {
            const resp = await fetch(`/api/feeds/${feedId}/reader-toggle`, { method: 'POST' });
            const data = await resp.json();
            if (!resp.ok) { showStatus(btn, data.detail || 'Failed', 'error'); return; }
            reloadPreservingScroll();
        } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    }, { preserveLabel: true });
}

async function readerMarkAllRead(btn) {
    return withBusy(btn, async () => {
        const params = new URLSearchParams(window.location.search);
        const feedId = params.get('feed');
        const folderId = params.get('folder');
        const body = new URLSearchParams();
        if (feedId) body.set('feed_id', feedId);
        else if (folderId) body.set('folder_id', folderId);
        try {
            const resp = await fetch('/api/reader/mark-all-read', { method: 'POST', body });
            const data = await resp.json();
            if (!resp.ok) { showStatus(btn, data.detail || 'Failed', 'error'); return; }
            if (data.count > 0 && Array.isArray(data.ids) && data.ids.length) {
                sessionStorage.setItem('feedecho-reader-undo', JSON.stringify({ ids: data.ids, at: Date.now() }));
            }
            reloadPreservingScroll();
        } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    }, { preserveLabel: true });
}

async function readerMarkFolderRead(folderId, btn) {
    return withBusy(btn, async () => {
        const body = new URLSearchParams({ folder_id: folderId });
        try {
            const resp = await fetch('/api/reader/mark-all-read', { method: 'POST', body });
            const data = await resp.json();
            if (!resp.ok) { showStatus(btn, data.detail || 'Failed', 'error'); return; }
            if (data.count > 0 && Array.isArray(data.ids) && data.ids.length) {
                sessionStorage.setItem('feedecho-reader-undo', JSON.stringify({ ids: data.ids, at: Date.now() }));
            }
            reloadPreservingScroll();
        } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    }, { preserveLabel: true });
}

function readerToggleFolderCollapse(folderId, btn) {
    const group = document.querySelector(`.reader-folder-group[data-folder-id="${folderId}"]`);
    if (!group) return;
    const isCollapsed = group.classList.toggle('is-collapsed');
    const toggleBtn = btn || group.querySelector('.reader-folder-toggle');
    if (toggleBtn) toggleBtn.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
    try {
        const key = 'feedecho-folder-collapsed-' + folderId;
        if (isCollapsed) localStorage.setItem(key, '1');
        else localStorage.removeItem(key);
    } catch (e) {}
}

function readerApplyFolderCollapses() {
    document.querySelectorAll('.reader-folder-group').forEach((group) => {
        const folderId = group.dataset.folderId;
        if (!folderId) return;
        const toggleBtn = group.querySelector('.reader-folder-toggle');
        let isCollapsed = false;
        try {
            isCollapsed = localStorage.getItem('feedecho-folder-collapsed-' + folderId) === '1';
        } catch (e) {}
        group.classList.toggle('is-collapsed', isCollapsed);
        if (toggleBtn) toggleBtn.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
    });
}

// ── Reader Compose Dialog (Phase 2) ──────────────────────────────────────────
let readerComposeItemData = null;
let readerComposeReqSeq = 0;

function readerCountGraphemes(str) {
    if (typeof Intl !== 'undefined' && Intl.Segmenter) {
        const seg = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
        return Array.from(seg.segment(str)).length;
    }
    // Fallback: array split handles surrogate pairs
    return Array.from(str).length;
}

function readerUpdateComposeCounters() {
    const textarea = document.getElementById('compose-body');
    if (!textarea) return;
    const text = textarea.value;
    const graphemeCount = readerCountGraphemes(text);
    const charCount = text.length;
    const overLimitDests = [];

    document.querySelectorAll('#compose-destinations .compose-dest-label').forEach((label) => {
        const input = label.querySelector('input[type="checkbox"]');
        const counter = label.querySelector('.compose-dest-counter');
        if (!input || !counter) return;
        const limitStr = input.dataset.limit;
        if (!limitStr) {
            counter.textContent = '';
            counter.classList.remove('is-over');
            return;
        }
        const limit = parseInt(limitStr, 10);
        const isBluesky = input.value.startsWith('bluesky:');
        const currentCount = isBluesky ? graphemeCount : charCount;
        counter.textContent = `${currentCount}/${limit}`;
        if (currentCount > limit) {
            counter.classList.add('is-over');
            if (input.checked) {
                const nameSpan = label.querySelector('span:not(.compose-dest-counter)');
                const destName = nameSpan ? nameSpan.textContent.trim() : input.value;
                overLimitDests.push(`${destName} (${currentCount}/${limit})`);
            }
        } else {
            counter.classList.remove('is-over');
        }
    });

    const warnEl = document.getElementById('compose-overlimit-warning');
    if (warnEl) {
        if (overLimitDests.length > 0) {
            warnEl.textContent =
                'Over character limit for ' +
                overLimitDests.join(', ') +
                ' — over-limit posts may be rejected or truncated by that platform.';
            warnEl.hidden = false;
        } else {
            warnEl.textContent = '';
            warnEl.hidden = true;
        }
    }
}

// ── Saved Searches (Phase 5) ──────────────────────────────────────────────

function readerOpenSaveSearch(query) {
    const dlg = document.getElementById('reader-save-search-dialog');
    if (!dlg) return;
    const form = document.getElementById('reader-save-search-form');
    if (form) form.reset();

    const queryInput = document.getElementById('save-search-query-input');
    if (queryInput) queryInput.value = query || '';
    const nameInput = document.getElementById('save-search-name-input');

    // Pre-fill name based on clean query terms if possible
    if (nameInput) {
        let suggested = (query || '').replace(/is:\w+|feed:\w+|folder:\w+|in:\w+/gi, '').trim();
        nameInput.value = suggested.slice(0, 60) || 'My Search';
    }

    openModalDialog(dlg);
    nameInput?.focus();
}

async function readerSubmitSaveSearch(form) {
    const btn = document.getElementById('save-search-submit-btn');
    if (isButtonBusy(btn)) return false;
    const name = document.getElementById('save-search-name-input').value.trim();
    const query = document.getElementById('save-search-query-input').value.trim();

    if (!name || !query) return false;

    await withBusy(btn, async () => {
        try {
            const resp = await fetch('/api/saved-searches', {
                method: 'POST',
                headers: { 'Accept': 'application/json' },
                body: new URLSearchParams({ name, query }),
            });
            const data = await resp.json();
            if (!resp.ok) {
                showStatus(btn, data.detail || 'Failed to save search', 'error');
                return;
            }

            document.getElementById('reader-save-search-dialog')?.close();
            location.href = `/reader?saved=${data.id}`;
        } catch (e) {
            showStatus(btn, 'Request failed: ' + e.message, 'error');
        }
    }, { label: 'Saving...' });
    return false;
}

function readerOpenManageSearch(btn, promptDelete = false) {
    const dlg = document.getElementById('reader-manage-search-dialog');
    if (!dlg || !btn) return;
    const searchId = btn.dataset.searchId || '';
    const searchName = btn.dataset.searchName || '';
    const searchQuery = btn.dataset.searchQuery || '';

    const idInput = document.getElementById('manage-search-id-input');
    const nameInput = document.getElementById('manage-search-name-input');
    const queryDisplay = document.getElementById('manage-search-query-display');
    const errBox = document.getElementById('manage-search-error');
    const confirmWrap = document.getElementById('manage-search-delete-confirm');
    const confirmName = document.getElementById('manage-search-confirm-name');

    if (idInput) idInput.value = searchId;
    if (nameInput) nameInput.value = searchName;
    if (queryDisplay) queryDisplay.value = searchQuery;
    if (errBox) {
        errBox.textContent = '';
        errBox.hidden = true;
    }
    if (confirmWrap) confirmWrap.hidden = !promptDelete;
    if (confirmName) confirmName.textContent = searchName;

    openModalDialog(dlg, btn);
    if (promptDelete) {
        document.getElementById('manage-search-delete-confirm-btn')?.focus();
    } else {
        nameInput?.focus();
    }
}

function readerPromptDeleteSearch() {
    const confirmWrap = document.getElementById('manage-search-delete-confirm');
    const errBox = document.getElementById('manage-search-error');
    if (errBox) {
        errBox.textContent = '';
        errBox.hidden = true;
    }
    if (confirmWrap) {
        confirmWrap.hidden = false;
        document.getElementById('manage-search-delete-confirm-btn')?.focus();
    }
}

function readerCancelDeleteSearch() {
    const confirmWrap = document.getElementById('manage-search-delete-confirm');
    if (confirmWrap) confirmWrap.hidden = true;
    document.getElementById('manage-search-delete-btn')?.focus();
}

function readerExtractErrorDetail(data, fallback) {
    if (!data) return fallback;
    if (typeof data.detail === 'string' && data.detail) return data.detail;
    if (Array.isArray(data.detail) && data.detail.length) {
        return data.detail.map((d) => (d && d.msg ? d.msg : String(d))).join('; ');
    }
    return fallback;
}

async function readerSubmitRenameSearch(form) {
    const btn = document.getElementById('manage-search-rename-btn');
    const errBox = document.getElementById('manage-search-error');
    if (isButtonBusy(btn)) return false;
    const searchId = document.getElementById('manage-search-id-input')?.value || '';
    const name = (document.getElementById('manage-search-name-input')?.value || '').trim();
    const queryEl = document.getElementById('manage-search-query-display');
    const hasQueryField = Boolean(queryEl);
    const query = hasQueryField ? (queryEl.value || '').trim() : '';

    if (!searchId) return false;
    if (errBox) {
        errBox.textContent = '';
        errBox.hidden = true;
    }
    if (name.length < 1 || name.length > 60) {
        if (errBox) {
            errBox.textContent = 'Name must be between 1 and 60 characters';
            errBox.hidden = false;
        }
        return false;
    }
    if (hasQueryField) {
        if (!query) {
            if (errBox) {
                errBox.textContent = 'Query cannot be empty';
                errBox.hidden = false;
            }
            return false;
        }
        if (query.length > 500) {
            if (errBox) {
                errBox.textContent = 'Query is too long (max 500 characters)';
                errBox.hidden = false;
            }
            return false;
        }
    }

    const endpoint = hasQueryField
        ? `/api/saved-searches/${encodeURIComponent(searchId)}/update`
        : `/api/saved-searches/${encodeURIComponent(searchId)}/rename`;
    const body = hasQueryField
        ? new URLSearchParams({ name, query })
        : new URLSearchParams({ name });

    await withBusy(btn, async () => {
        try {
            const resp = await fetch(endpoint, {
                method: 'POST',
                headers: { 'Accept': 'application/json' },
                body,
            });
            const data = await resp.json();
            if (!resp.ok) {
                if (errBox) {
                    errBox.textContent = readerExtractErrorDetail(data, 'Failed to update saved search');
                    errBox.hidden = false;
                }
                return;
            }
            document.getElementById('reader-manage-search-dialog')?.close();
            reloadPreservingScroll();
        } catch (e) {
            if (errBox) {
                errBox.textContent = 'Request failed: ' + e.message;
                errBox.hidden = false;
            }
        }
    }, { label: 'Saving...' });
    return false;
}

async function readerConfirmDeleteSearch(btn) {
    if (isButtonBusy(btn)) return;
    const searchId = document.getElementById('manage-search-id-input')?.value || '';
    const errBox = document.getElementById('manage-search-error');
    if (!searchId) return;

    return withBusy(btn, async () => {
        try {
            const resp = await fetch(`/api/saved-searches/${encodeURIComponent(searchId)}/delete`, {
                method: 'POST',
                headers: { 'Accept': 'application/json' },
            });
            const data = await resp.json();
            if (!resp.ok) {
                if (errBox) {
                    errBox.textContent = data.detail || 'Failed to delete saved search';
                    errBox.hidden = false;
                }
                return;
            }
            document.getElementById('reader-manage-search-dialog')?.close();
            const url = new URL(window.location.href);
            if (url.searchParams.get('saved') === String(searchId)) {
                url.searchParams.delete('saved');
                window.location = url.pathname + url.search;
            } else {
                reloadPreservingScroll();
            }
        } catch (e) {
            if (errBox) {
                errBox.textContent = 'Request failed: ' + e.message;
                errBox.hidden = false;
            }
        }
    }, { label: 'Deleting...' });
}

// ── Reader Mute Training (Phase 4) ──────────────────────────────────────────

function readerOpenMute(itemId, defaultTitle = '') {
    const dlg = document.getElementById('reader-mute-dialog');
    if (!dlg) return;
    const form = document.getElementById('reader-mute-form');
    if (form) form.reset();
    document.getElementById('mute-item-id').value = itemId;

    // Check if user has highlighted text inside this item
    let phrase = '';
    const sel = window.getSelection ? window.getSelection().toString().trim() : '';
    if (sel && sel.length <= 60) {
        phrase = sel;
    } else if (defaultTitle) {
        phrase = defaultTitle.slice(0, 60);
    }
    const input = document.getElementById('mute-phrase-input');
    if (input) input.value = phrase;

    openModalDialog(dlg);
    input?.focus();
}

async function readerSubmitMute(form) {
    const btn = document.getElementById('mute-submit-btn');
    if (isButtonBusy(btn)) return false;
    const itemId = document.getElementById('mute-item-id').value;
    const phrase = document.getElementById('mute-phrase-input').value.trim();
    const scopeEl = form.querySelector('input[name="scope"]:checked');
    const scope = scopeEl ? scopeEl.value : 'feed';

    if (!phrase) return false;

    await withBusy(btn, async () => {
        try {
            const resp = await fetch(`/api/reader/${itemId}/mute`, {
                method: 'POST',
                body: new URLSearchParams({ phrase, scope }),
            });
            const data = await resp.json();
            if (!resp.ok) {
                showStatus(btn, data.detail || 'Failed to mute phrase', 'error');
                return;
            }

            document.getElementById('reader-mute-dialog')?.close();
            readerMuteUndoToast(phrase, data.affected_feed_ids);
        } catch (e) {
            showStatus(btn, 'Request failed: ' + e.message, 'error');
        }
    }, { label: 'Muting...' });
    return false;
}

async function readerOpenCompose(itemId) {
    const dlg = document.getElementById('reader-compose');
    if (!dlg) return;

    const reqSeq = ++readerComposeReqSeq;
    readerComposeItemData = null;

    const form = document.getElementById('reader-compose-form');
    if (form) form.reset();
    document.getElementById('compose-item-id').value = itemId;

    const subtitleEl = document.getElementById('compose-subtitle');
    if (subtitleEl) subtitleEl.textContent = 'Loading item…';

    const textarea = document.getElementById('compose-body');
    if (textarea) textarea.value = '';

    const resultsEl = document.getElementById('compose-results');
    if (resultsEl) {
        resultsEl.style.display = 'none';
        resultsEl.replaceChildren();
    }
    dlg.querySelectorAll('.action-status').forEach((el) => el.remove());

    const warnEl = document.getElementById('compose-overlimit-warning');
    if (warnEl) {
        warnEl.textContent = '';
        warnEl.hidden = true;
    }

    const mediaWrap = document.getElementById('compose-media-wrap');
    if (mediaWrap) mediaWrap.style.display = 'none';

    document.getElementById('compose-comment-wrap').style.display = 'none';
    document.getElementById('compose-commentary').value = '';
    document.getElementById('compose-comment-toggle')?.setAttribute('aria-expanded', 'false');

    const submitBtn = document.getElementById('compose-submit-btn');
    const queueBtn = document.getElementById('compose-queue-btn');
    if (submitBtn) setButtonBusy(submitBtn, true);
    if (queueBtn) setButtonBusy(queueBtn, true);

    // Restore last selected destinations from localStorage
    try {
        const saved = JSON.parse(localStorage.getItem('feedecho-compose-destinations') || '[]');
        if (Array.isArray(saved) && saved.length) {
            document.querySelectorAll('#compose-destinations input[type="checkbox"]').forEach((cb) => {
                cb.checked = saved.includes(cb.value);
            });
        }
    } catch (e) {}

    readerUpdateComposeCounters();
    openModalDialog(dlg);

    try {
        const resp = await fetch(`/api/reader/${itemId}/compose`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (reqSeq !== readerComposeReqSeq) return;
        readerComposeItemData = data;

        if (subtitleEl) subtitleEl.textContent = data.item.title || '(untitled)';
        const firstDest = document.querySelector('#compose-destinations input[type="checkbox"]:checked') ||
                          document.querySelector('#compose-destinations input[type="checkbox"]');
        const defaultVal = (firstDest && data.rendered && data.rendered[firstDest.value]) ||
                           (data.item.title + (data.item.link ? ' ' + data.item.link : ''));
        if (textarea) textarea.value = defaultVal;

        // Image section
        const imgPrev = document.getElementById('compose-image-preview');
        const altInput = document.getElementById('compose-image-alt');
        const altHint = document.getElementById('compose-alt-hint');

        if (data.item.image_url && mediaWrap) {
            mediaWrap.style.display = 'flex';
            imgPrev.src = data.item.image_url;
            altInput.value = data.item.image_alt || '';
            document.getElementById('compose-attach-image').checked = true;
            if (data.item.image_alt) {
                altHint.textContent = 'Alt text extracted from feed.';
            } else {
                altHint.textContent = 'AI alt text will be generated if configured in Settings.';
            }
        } else if (mediaWrap) {
            mediaWrap.style.display = 'none';
        }

        if (submitBtn) setButtonBusy(submitBtn, false);
        if (queueBtn) setButtonBusy(queueBtn, false);
        readerUpdateComposeCounters();
    } catch (e) {
        if (reqSeq !== readerComposeReqSeq) return;
        if (submitBtn) submitBtn.removeAttribute('aria-busy');
        if (queueBtn) queueBtn.removeAttribute('aria-busy');
        if (subtitleEl) subtitleEl.textContent = 'Unable to load item';
        if (resultsEl) {
            resultsEl.replaceChildren();
            const errDiv = document.createElement('div');
            errDiv.className = 'compose-res-item is-error';
            errDiv.setAttribute('role', 'alert');
            errDiv.textContent = 'Failed to load preview: ' + e.message;
            resultsEl.appendChild(errDiv);
            resultsEl.style.display = 'flex';
        }
    }
}

function readerToggleCommentary() {
    const wrap = document.getElementById('compose-comment-wrap');
    if (!wrap) return;
    const isHidden = wrap.style.display === 'none';
    wrap.style.display = isHidden ? 'flex' : 'none';
    document.getElementById('compose-comment-toggle')?.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
    if (isHidden) {
        document.getElementById('compose-commentary')?.focus();
    }
}

function readerInsertCommentary() {
    const input = document.getElementById('compose-commentary');
    const textarea = document.getElementById('compose-body');
    if (!input || !textarea) return;
    const comment = input.value.trim();
    if (!comment) return;
    textarea.value = comment + '\n\n' + textarea.value;
    input.value = '';
    document.getElementById('compose-comment-wrap').style.display = 'none';
    document.getElementById('compose-comment-toggle')?.setAttribute('aria-expanded', 'false');
    textarea.focus();
    readerUpdateComposeCounters();
}

async function readerSubmitCompose(form, isEnqueue = false) {
    const submitBtn = document.getElementById('compose-submit-btn');
    const queueBtn = document.getElementById('compose-queue-btn');
    const btn = isEnqueue ? queueBtn : submitBtn;
    const siblingBtn = isEnqueue ? submitBtn : queueBtn;
    if (isButtonBusy(btn) || (siblingBtn && isButtonBusy(siblingBtn))) return false;

    const checkedBoxes = Array.from(document.querySelectorAll('#compose-destinations input[type="checkbox"]:checked'));
    if (!checkedBoxes.length) {
        showStatus(btn, 'Please select at least one destination.', 'error');
        return false;
    }
    if (checkedBoxes.length > 5) {
        showStatus(btn, 'You can select at most 5 destinations.', 'error');
        return false;
    }

    // Save destination selection to localStorage
    try {
        const destVals = checkedBoxes.map((cb) => cb.value);
        localStorage.setItem('feedecho-compose-destinations', JSON.stringify(destVals));
    } catch (e) {}

    const itemId = document.getElementById('compose-item-id').value;
    const content = document.getElementById('compose-body').value.trim();
    if (!content) {
        showStatus(btn, 'Post body cannot be empty.', 'error');
        return false;
    }

    const attachImage = document.getElementById('compose-attach-image')?.checked ? '1' : '0';
    const imageAlt = document.getElementById('compose-image-alt')?.value || '';

    const body = new URLSearchParams({
        destinations: checkedBoxes.map((cb) => cb.value).join(','),
        content: content,
        attach_image: attachImage,
        image_alt: imageAlt,
        enqueue: isEnqueue ? '1' : '0',
    });

    await withBusy(btn, async () => {
        if (siblingBtn) setButtonBusy(siblingBtn, true);
        const resultsContainer = document.getElementById('compose-results');
        resultsContainer.style.display = 'none';
        resultsContainer.innerHTML = '';

        try {
            const resp = await fetch(`/api/reader/${itemId}/compose`, { method: 'POST', body });
            const data = await resp.json();
            if (!resp.ok) {
                showStatus(btn, (isEnqueue ? 'Queue failed: ' : 'Compose failed: ') + (data.detail || resp.statusText), 'error');
                return;
            }

            if (data.queued) {
                document.getElementById('reader-compose')?.close();
                readerToast('Added to queue (' + data.results.length + ' post' + (data.results.length === 1 ? '' : 's') + ')');
                return;
            }

            resultsContainer.style.display = 'flex';
            let anyFailed = false;
            const summaryParts = [];

            data.results.forEach((res) => {
                const itemDiv = document.createElement('div');
                itemDiv.className = 'compose-res-item ' + (res.success ? 'is-success' : 'is-error');
                const destLabel = res.destination;
                if (res.success) {
                    itemDiv.textContent = `✓ ${destLabel}: posted successfully` + (res.post_url ? ' (view in History)' : '');
                    summaryParts.push(`${destLabel}: posted successfully`);
                } else {
                    anyFailed = true;
                    itemDiv.setAttribute('role', 'alert');
                    const errMsg = res.error_message || 'failed';
                    itemDiv.textContent = `✗ ${destLabel}: ${errMsg}`;
                    summaryParts.push(`${destLabel}: ${errMsg}`);
                }
                resultsContainer.appendChild(itemDiv);
            });

            if (summaryParts.length) {
                announceStatus(summaryParts.join('; '), anyFailed ? 'assertive' : 'polite');
            }

            if (!anyFailed) {
                setTimeout(() => {
                    document.getElementById('reader-compose')?.close();
                    readerToast('Posted successfully to ' + data.results.length + ' destination(s)');
                }, 1200);
            }
        } catch (e) {
            showStatus(btn, 'Request failed: ' + e.message, 'error');
        } finally {
            if (siblingBtn) setButtonBusy(siblingBtn, false);
        }
    }, { label: isEnqueue ? 'Queueing...' : 'Posting...' });
    return false;
}

async function queuePostNow(postId, btn) {
    try {
        const resp = await fetch(`/api/queue/${postId}/post-now`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Dispatch failed'), 'error');
            return;
        }
        if (data.success) {
            const row = document.getElementById(`queue-row-${postId}`);
            const tbody = row && row.parentElement && row.parentElement.tagName === 'TBODY'
                ? row.parentElement
                : (typeof document.querySelector === 'function'
                    ? document.querySelector('.queue-page .data-table tbody, .data-table tbody')
                    : null);
            const tableWrapper = (row && typeof row.closest === 'function' ? row.closest('.data-table-wrapper') : null)
                || (typeof document.querySelector === 'function'
                    ? document.querySelector('.queue-page .data-table-wrapper, .data-table-wrapper')
                    : null);
            const visibleRows = tbody && typeof tbody.querySelectorAll === 'function'
                ? Array.from(tbody.querySelectorAll('tr')).filter((r) => !r.hidden)
                : [];
            const rowIdx = row ? visibleRows.indexOf(row) : -1;
            const findRowAction = (tr) => (tr && typeof tr.querySelector === 'function'
                ? tr.querySelector('.action-cell button:not(:disabled), button:not(:disabled)')
                : null);
            let nextFocus = null;
            if (rowIdx >= 0) {
                for (let i = rowIdx + 1; i < visibleRows.length && !nextFocus; i += 1) {
                    nextFocus = findRowAction(visibleRows[i]);
                }
                for (let i = rowIdx - 1; i >= 0 && !nextFocus; i -= 1) {
                    nextFocus = findRowAction(visibleRows[i]);
                }
            }
            if (!nextFocus && typeof document.querySelector === 'function') {
                nextFocus = document.querySelector('.queue-page h1, main h1, h1');
            }
            if (row) removeElementRestoringFocus(row, nextFocus);
            if (tbody || tableWrapper) {
                const remaining = tbody && typeof tbody.querySelectorAll === 'function'
                    ? tbody.querySelectorAll('tr').length
                    : 0;
                const countPill = typeof document.querySelector === 'function'
                    ? document.querySelector('.queue-page .count-pill, .count-pill')
                    : null;
                if (remaining > 0) {
                    if (countPill) countPill.textContent = String(remaining);
                } else {
                    if (countPill) countPill.remove();
                    if (tableWrapper) {
                        const empty = document.createElement('p');
                        empty.className = 'empty-state';
                        empty.appendChild(document.createTextNode('No posts scheduled in the queue. Turn on auto-queue in '));
                        const echoesLink = document.createElement('a');
                        echoesLink.href = '/echoes';
                        echoesLink.textContent = 'Echoes';
                        empty.appendChild(echoesLink);
                        empty.appendChild(document.createTextNode(' or open '));
                        const readerLink = document.createElement('a');
                        readerLink.href = '/reader';
                        readerLink.textContent = 'Reader';
                        empty.appendChild(readerLink);
                        empty.appendChild(document.createTextNode(' to compose and queue posts.'));
                        if (typeof tableWrapper.replaceWith === 'function') {
                            tableWrapper.replaceWith(empty);
                        } else if (tableWrapper.parentElement) {
                            tableWrapper.parentElement.insertBefore(empty, tableWrapper);
                            tableWrapper.remove();
                        }
                    }
                }
            }
            queueRefreshCountsAndFilters(false);
            showQueueBanner('Post dispatched successfully' + (data.post_url ? ' — view in History' : ''));
            readerToast('Post dispatched successfully' + (data.post_url ? ' — view in History' : ''));
        } else {
            showStatus(btn, getActionErrorMessage(resp, data, 'Post failed'), 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    }
}

function showQueueBanner(message, isError = false) {
    const el = document.getElementById('queue-inline-banner');
    if (!el) return;
    el.className = isError ? 'flash flash-error' : 'flash flash-ok';
    el.textContent = message;
    el.hidden = false;
}

function _pad2(n) {
    return String(n).padStart(2, '0');
}

function _dateToDatetimeLocal(d) {
    return (
        d.getFullYear() + '-' +
        _pad2(d.getMonth() + 1) + '-' +
        _pad2(d.getDate()) + 'T' +
        _pad2(d.getHours()) + ':' +
        _pad2(d.getMinutes())
    );
}

function _parseDatetimeLocal(localVal) {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/.exec((localVal || '').trim());
    if (!m) return null;
    const d = new Date(
        Number(m[1]),
        Number(m[2]) - 1,
        Number(m[3]),
        Number(m[4]),
        Number(m[5]),
        m[6] ? Number(m[6]) : 0
    );
    return isNaN(d.getTime()) ? null : d;
}

function _dateToUtcSql(d) {
    return (
        d.getUTCFullYear() + '-' +
        _pad2(d.getUTCMonth() + 1) + '-' +
        _pad2(d.getUTCDate()) + ' ' +
        _pad2(d.getUTCHours()) + ':' +
        _pad2(d.getUTCMinutes()) + ':' +
        _pad2(d.getUTCSeconds())
    );
}

function _sqlUtcToIso(sqlStr) {
    const s = (sqlStr || '').trim();
    if (!s) return '';
    if (s.includes('T')) return s.endsWith('Z') ? s : s + 'Z';
    return s.replace(' ', 'T') + 'Z';
}

function _queueUpdateRowScheduled(row, sqlStr) {
    const s = (sqlStr || '').trim();
    const iso = _sqlUtcToIso(s);
    row.dataset.scheduledUtc = s;
    row.dataset.scheduledIso = iso;
    const cell = row.querySelector('.queue-scheduled-cell');
    if (!cell) return;
    if (row.dataset.status === 'draft' || !s) {
        cell.innerHTML = '<small>—</small>';
    } else {
        const small = document.createElement('small');
        const timeEl = document.createElement('time');
        timeEl.className = 'local-time';
        timeEl.setAttribute('datetime', iso);
        timeEl.textContent = `${s} UTC`;
        small.appendChild(timeEl);
        cell.innerHTML = '';
        cell.appendChild(small);
        if (typeof formatLocalTimes === 'function') formatLocalTimes();
    }
}

function _queueUpdateRowStatusAndActions(row) {
    const postId = row.dataset.postId;
    const status = row.dataset.status || 'queued';
    const errMsg = (row.dataset.error || '').trim();

    const statusCell = row.querySelector('td[data-label="Status"], .queue-status-cell');
    if (statusCell) {
        statusCell.innerHTML = '';
        const stack = document.createElement('span');
        stack.className = 'cell-stack';
        const badge = document.createElement('span');
        let badgeCls = 'badge-muted';
        if (status === 'queued' || status === 'draft') badgeCls = 'badge-info';
        else if (status === 'sending') badgeCls = 'badge-warning';
        else if (status === 'failed') badgeCls = 'badge-danger';
        badge.className = `badge ${badgeCls}`;
        badge.textContent = status;
        stack.appendChild(badge);
        if (status === 'failed' && errMsg) {
            stack.appendChild(document.createElement('br'));
            const sm = document.createElement('small');
            sm.className = 'queue-error-text';
            sm.style.color = 'var(--text-muted)';
            sm.textContent = errMsg;
            stack.appendChild(sm);
        }
        statusCell.appendChild(stack);
    }

    const rowCheck = row.querySelector('.queue-row-check');
    if (rowCheck) {
        const isSending = status === 'sending';
        rowCheck.disabled = isSending;
        if (isSending) {
            rowCheck.checked = false;
            row.classList.remove('is-selected');
        }
    }

    const actionCell = row.querySelector('td.action-cell');
    if (!actionCell) return;
    if (status === 'sending') {
        actionCell.innerHTML = '';
        const sendingLabel = document.createElement('span');
        sendingLabel.className = 'queue-sending-label';
        sendingLabel.textContent = 'Sending in progress';
        actionCell.appendChild(sendingLabel);
        return;
    }
    const makeForm = (action, url, btnText, btnCls, extraHtml = '', confirmMsg = '') => {
        const f = document.createElement('form');
        f.method = 'post';
        f.action = url;
        f.className = 'inline queue-action-form';
        f.dataset.queueAction = action;
        f.dataset.postId = postId;
        if (confirmMsg) {
            f.dataset.confirmTitle = confirmMsg;
            f.dataset.confirm = confirmMsg.includes('failed')
                ? 'This failed post will be removed from the queue.'
                : 'This queued post will be cancelled and will not be sent.';
            f.dataset.confirmLabel = 'Remove';
            f.dataset.confirmDanger = '1';
        }
        if (extraHtml) f.innerHTML = extraHtml;
        const b = document.createElement('button');
        b.type = 'submit';
        b.className = btnCls;
        b.textContent = btnText;
        f.appendChild(b);
        return f;
    };

    actionCell.innerHTML = '';
    if (status === 'failed') {
        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'btn-sm queue-edit-btn';
        editBtn.textContent = 'Edit';
        editBtn.onclick = function () { openQueueEdit(Number(postId), this); };
        actionCell.appendChild(editBtn);
        actionCell.appendChild(makeForm('retry', `/api/queue/${postId}/retry`, 'Retry', 'btn-sm'));
    } else {
        if (status === 'draft') {
            actionCell.appendChild(makeForm('approve', `/api/queue/${postId}/approve`, 'Approve & Schedule', 'btn-sm btn-primary'));
        }
        if (status === 'queued' || status === 'draft') {
            const editBtn = document.createElement('button');
            editBtn.type = 'button';
            editBtn.className = 'btn-sm queue-edit-btn';
            editBtn.textContent = 'Edit';
            editBtn.onclick = function () { openQueueEdit(Number(postId), this); };
            actionCell.appendChild(editBtn);
        }
        const postNowBtn = document.createElement('button');
        postNowBtn.type = 'button';
        postNowBtn.className = 'btn-sm';
        postNowBtn.textContent = 'Post now';
        postNowBtn.onclick = function () { withBusy(this, () => queuePostNow(Number(postId), this)); };
        actionCell.appendChild(postNowBtn);

        if (status === 'queued') {
            const upForm = document.createElement('form');
            upForm.method = 'post';
            upForm.action = `/api/queue/${postId}/reorder`;
            upForm.className = 'inline queue-action-form';
            upForm.dataset.queueAction = 'reorder';
            upForm.dataset.postId = postId;
            upForm.innerHTML = '<input type="hidden" name="direction" value="up"><button class="btn-sm" type="submit" aria-label="Move earlier" title="Move earlier"><span aria-hidden="true">&uarr;</span></button>';
            actionCell.appendChild(upForm);

            const downForm = document.createElement('form');
            downForm.method = 'post';
            downForm.action = `/api/queue/${postId}/reorder`;
            downForm.className = 'inline queue-action-form';
            downForm.dataset.queueAction = 'reorder';
            downForm.dataset.postId = postId;
            downForm.innerHTML = '<input type="hidden" name="direction" value="down"><button class="btn-sm" type="submit" aria-label="Move later" title="Move later"><span aria-hidden="true">&darr;</span></button>';
            actionCell.appendChild(downForm);
        }
    }

    const confirmMsg = status === 'failed' ? 'Remove this failed post?' : 'Cancel this queued post?';
    actionCell.appendChild(makeForm('cancel', `/api/queue/${postId}/cancel`, 'Remove', 'btn-sm btn-danger', '', confirmMsg));
}

function updateQueueEditCounter() {
    const contentEl = document.getElementById('queue-edit-content');
    const form = document.getElementById('queue-edit-form');
    const counterEl = document.getElementById('queue-edit-counter');
    const warnEl = document.getElementById('queue-edit-overlimit-warning');
    if (!contentEl || !form || !counterEl) return;

    const text = contentEl.value || '';
    const destType = (form.dataset.destType || '').toLowerCase();
    const limitRaw = form.dataset.destLimit || '';
    const destLabel = form.dataset.destLabel || destType || 'this destination';
    const isBluesky = destType === 'bluesky';
    const count = isBluesky ? readerCountGraphemes(text) : text.length;
    const unit = isBluesky ? 'graphemes' : 'characters';

    if (limitRaw) {
        const limit = parseInt(limitRaw, 10);
        counterEl.textContent = `${count}/${limit} ${unit}`;
        const over = !isNaN(limit) && count > limit;
        counterEl.classList.toggle('is-over', over);
        if (warnEl) {
            if (over) {
                warnEl.textContent = `Over limit for ${destLabel} (${count}/${limit} ${unit}) — post may be rejected or truncated.`;
                warnEl.hidden = false;
            } else {
                warnEl.textContent = '';
                warnEl.hidden = true;
            }
        }
    } else {
        counterEl.textContent = `${count} ${unit}`;
        counterEl.classList.remove('is-over');
        if (warnEl) {
            warnEl.textContent = '';
            warnEl.hidden = true;
        }
    }
}

function updateQueueEditPreview() {
    const localInput = document.getElementById('queue-edit-local-dt');
    const utcInput = document.getElementById('queue-edit-utc-dt');
    const preview = document.getElementById('queue-edit-tz-preview');
    const form = document.getElementById('queue-edit-form');
    if (!localInput || !utcInput) return false;

    const isDraft = form && form.dataset.postStatus === 'draft';
    const rawVal = (localInput.value || '').trim();
    const invalidMsg = 'Select a valid local date and time.';
    if (!rawVal) {
        utcInput.value = '';
        if (isDraft) {
            if (preview) {
                preview.removeAttribute('role');
                preview.setAttribute('aria-live', 'polite');
                preview.textContent = 'Leave blank to keep as draft';
            }
            return true;
        }
        if (preview) {
            preview.setAttribute('role', 'alert');
            preview.setAttribute('aria-live', 'assertive');
            preview.textContent = invalidMsg;
        }
        announceStatus(invalidMsg, 'assertive');
        return false;
    }

    const d = _parseDatetimeLocal(rawVal);
    if (!d) {
        utcInput.value = '';
        if (preview) {
            preview.setAttribute('role', 'alert');
            preview.setAttribute('aria-live', 'assertive');
            preview.textContent = invalidMsg;
        }
        announceStatus(invalidMsg, 'assertive');
        return false;
    }
    const utcStr = _dateToUtcSql(d);
    utcInput.value = utcStr;
    const locales = (navigator.languages && navigator.languages.length) ? navigator.languages : undefined;
    if (preview) {
        preview.removeAttribute('role');
        preview.setAttribute('aria-live', 'polite');
        preview.textContent = `Local: ${d.toLocaleString(locales)} · UTC: ${utcStr} UTC`;
    }
    return true;
}

function openQueueEdit(postId, btn) {
    const row = document.getElementById(`queue-row-${postId}`);
    const dlg = document.getElementById('queue-edit-dialog');
    const form = document.getElementById('queue-edit-form');
    if (!row || !dlg || !form) return;

    const status = row.dataset.status || 'queued';
    const isFailed = status === 'failed';
    const isDraft = status === 'draft';

    form.action = `/api/queue/${postId}/edit`;
    form.dataset.postId = String(postId);
    form.dataset.postStatus = status;
    form.dataset.destType = row.dataset.destType || '';
    form.dataset.destLimit = row.dataset.limit || '';
    form.dataset.destLabel = row.dataset.destination || '';

    const titleEl = document.getElementById('queue-edit-title');
    if (titleEl) {
        titleEl.textContent = isFailed
            ? 'Edit failed post'
            : (isDraft ? 'Edit draft post' : 'Edit queued post');
    }
    const subEl = document.getElementById('queue-edit-subtitle');
    if (subEl) {
        subEl.textContent = row.dataset.destination || '';
    }
    const errEl = document.getElementById('queue-edit-error');
    if (errEl) {
        const errMsg = (row.dataset.error || '').trim();
        if (isFailed && errMsg) {
            errEl.textContent = 'Last error: ' + errMsg;
            errEl.hidden = false;
        } else {
            errEl.textContent = '';
            errEl.hidden = true;
        }
    }
    const saveBtn = document.getElementById('queue-edit-save');
    const saveRetryBtn = document.getElementById('queue-edit-save-retry');
    if (saveBtn) {
        saveBtn.classList.toggle('btn-primary', !isFailed);
    }
    if (saveRetryBtn) {
        saveRetryBtn.hidden = !isFailed;
    }
    const contentEl = document.getElementById('queue-edit-content');
    if (contentEl) {
        contentEl.value = row.dataset.content || '';
    }

    const optLabel = document.getElementById('queue-edit-dt-optional');
    if (optLabel) optLabel.hidden = !isDraft;

    const localInput = document.getElementById('queue-edit-local-dt');
    if (localInput) {
        localInput.required = !isDraft;
        if (isDraft) {
            localInput.value = '';
        } else {
            let d = row.dataset.scheduledIso ? new Date(row.dataset.scheduledIso) : null;
            if (!d || isNaN(d.getTime())) {
                d = new Date();
                d.setSeconds(0, 0);
            }
            localInput.value = _dateToDatetimeLocal(d);
        }
    }
    updateQueueEditCounter();
    updateQueueEditPreview();
    openModalDialog(dlg, btn);
    if (contentEl) contentEl.focus();
}

function closeQueueEdit() {
    const dlg = document.getElementById('queue-edit-dialog');
    if (dlg && dlg.open) dlg.close();
}

function syncQueueEditSubmit(form) {
    if (!updateQueueEditPreview()) return false;
    const contentEl = form.querySelector('textarea[name="content"]');
    if (!contentEl || !contentEl.value.trim()) return false;
    return true;
}

async function submitQueueEditForm(event, form) {
    if (!syncQueueEditSubmit(form)) {
        if (event) event.preventDefault();
        return false;
    }
    if (!event) return true;
    event.preventDefault();

    const postId = form.dataset.postId;
    const formData = new FormData(form);
    if (event.submitter && event.submitter.name) {
        formData.set(event.submitter.name, event.submitter.value);
    }

    const saveBtn = document.getElementById('queue-edit-save');
    const saveRetryBtn = document.getElementById('queue-edit-save-retry');
    if (saveBtn) saveBtn.disabled = true;
    if (saveRetryBtn) saveRetryBtn.disabled = true;

    try {
        const resp = await fetch(form.action, {
            method: 'POST',
            body: formData,
            headers: { Accept: 'application/json' },
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !data.success) {
            const errEl = document.getElementById('queue-edit-error');
            const msg = getActionErrorMessage(resp, data, 'Failed to save changes');
            if (errEl) {
                errEl.textContent = msg;
                errEl.hidden = false;
            }
            return false;
        }
        const row = document.getElementById(`queue-row-${postId}`);
        if (row) {
            row.dataset.content = data.content || '';
            const contentP = row.querySelector('td[data-label="Content"] p, .queue-content-cell p');
            if (contentP) contentP.textContent = data.content || '';
            if (data.status) {
                row.dataset.status = data.status;
                if (data.status !== 'failed') row.dataset.error = '';
            }
            _queueUpdateRowScheduled(row, data.scheduled_at || '');
            _queueUpdateRowStatusAndActions(row);
        }
        closeQueueEdit();
        queueRefreshCountsAndFilters(false);
        showQueueBanner(data.status === 'queued' && formData.get('retry') === '1'
            ? 'Post updated and queued for retry.'
            : 'Post updated.');
    } catch (e) {
        const errEl = document.getElementById('queue-edit-error');
        if (errEl) {
            errEl.textContent = 'Request failed: ' + e.message;
            errEl.hidden = false;
        }
    } finally {
        if (saveBtn) saveBtn.disabled = false;
        if (saveRetryBtn) saveRetryBtn.disabled = false;
    }
    return false;
}

function queueGetActiveFilter() {
    const activeTab = document.querySelector('.queue-status-tab.is-active');
    return activeTab ? (activeTab.dataset.filterStatus || 'all') : 'all';
}

function _queueIsEligibleForBulkAction(status, action) {
    if (action === 'approve') return status === 'draft';
    if (action === 'retry') return status === 'failed';
    if (action === 'cancel') return status === 'queued' || status === 'failed' || status === 'draft';
    return false;
}

function queueSyncSelectionUI() {
    const tbody = document.getElementById('queue-tbody');
    const selectAll = document.getElementById('queue-select-all');
    const bulkBar = document.getElementById('queue-bulk-bar');
    const countBadge = document.getElementById('queue-bulk-count');
    const countLabel = document.getElementById('queue-bulk-label');
    if (!tbody) return;

    const visibleChecks = [];
    const checkedVisible = [];
    const eligibleCounts = { approve: 0, retry: 0, cancel: 0 };
    tbody.querySelectorAll('tr').forEach((row) => {
        const cb = row.querySelector('.queue-row-check');
        if (!cb) return;
        if (row.hidden || cb.disabled) {
            cb.checked = false;
            row.classList.remove('is-selected');
            return;
        }
        visibleChecks.push(cb);
        row.classList.toggle('is-selected', cb.checked);
        if (cb.checked) {
            checkedVisible.push(cb);
            const status = row.dataset.status || '';
            if (_queueIsEligibleForBulkAction(status, 'approve')) eligibleCounts.approve += 1;
            if (_queueIsEligibleForBulkAction(status, 'retry')) eligibleCounts.retry += 1;
            if (_queueIsEligibleForBulkAction(status, 'cancel')) eligibleCounts.cancel += 1;
        }
    });

    if (selectAll) {
        selectAll.disabled = visibleChecks.length === 0;
        selectAll.checked = visibleChecks.length > 0 && checkedVisible.length === visibleChecks.length;
        selectAll.indeterminate = checkedVisible.length > 0 && checkedVisible.length < visibleChecks.length;
    }
    if (bulkBar) {
        bulkBar.hidden = checkedVisible.length === 0;
    }
    if (countBadge) countBadge.textContent = String(checkedVisible.length);
    if (countLabel) countLabel.textContent = `${checkedVisible.length} selected`;

    const bulkBtnConfig = [
        ['queue-bulk-approve', 'Approve selected', eligibleCounts.approve],
        ['queue-bulk-retry', 'Retry selected', eligibleCounts.retry],
        ['queue-bulk-cancel', 'Cancel selected', eligibleCounts.cancel],
    ];
    bulkBtnConfig.forEach(([id, label, count]) => {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.textContent = `${label} (${count})`;
        btn.disabled = count === 0;
    });
}

function queueRefreshCountsAndFilters(updateUrl = false) {
    const tbody = document.getElementById('queue-tbody');
    if (!tbody) return;

    const counts = { all: 0, draft: 0, queued: 0, failed: 0, sending: 0 };
    const filterStatus = queueGetActiveFilter();
    const destSelect = document.getElementById('queue-dest-filter');
    const filterDest = destSelect ? destSelect.value : '';

    let visibleCount = 0;
    tbody.querySelectorAll('tr').forEach((row) => {
        const st = row.dataset.status || '';
        const dk = row.dataset.destKey || '';
        counts.all += 1;
        if (Object.prototype.hasOwnProperty.call(counts, st)) {
            counts[st] += 1;
        }
        const matchStatus = filterStatus === 'all' || st === filterStatus;
        const matchDest = !filterDest || dk === filterDest;
        row.hidden = !(matchStatus && matchDest);
        if (!row.hidden) visibleCount += 1;
    });

    const totalPill = document.getElementById('queue-total-pill');
    if (totalPill) totalPill.textContent = String(counts.all);
    document.querySelectorAll('.queue-tab-count').forEach((el) => {
        const key = el.dataset.countFor;
        if (key && Object.prototype.hasOwnProperty.call(counts, key)) {
            el.textContent = String(counts[key]);
        }
    });

    const emptyMsg = document.getElementById('queue-filter-empty');
    if (emptyMsg) {
        emptyMsg.hidden = !(counts.all > 0 && visibleCount === 0);
    }

    if (updateUrl && window.location.pathname === '/queue' && window.history && history.replaceState) {
        const url = new URL(window.location.href);
        if (filterStatus && filterStatus !== 'all') {
            url.searchParams.set('filter', filterStatus);
        } else {
            url.searchParams.delete('filter');
        }
        if (filterDest) {
            url.searchParams.set('dest', filterDest);
        } else {
            url.searchParams.delete('dest');
        }
        history.replaceState(null, '', url.pathname + (url.search || '') + (url.hash || ''));
    }

    queueSyncSelectionUI();
}

async function queueRunBulkAction(action, btn) {
    const tbody = document.getElementById('queue-tbody');
    if (!tbody) return;
    const ids = [];
    tbody.querySelectorAll('tr:not([hidden]) .queue-row-check:checked:not(:disabled)').forEach((cb) => {
        const row = cb.closest('tr');
        const status = row ? (row.dataset.status || '') : '';
        if (!_queueIsEligibleForBulkAction(status, action)) return;
        const idNum = parseInt(cb.value, 10);
        if (!isNaN(idNum)) ids.push(idNum);
    });
    if (ids.length === 0) return;

    if (action === 'cancel') {
        const msg = ids.length === 1
            ? 'Cancel/remove 1 selected post?'
            : `Cancel/remove ${ids.length} selected posts?`;
        const ok = await feConfirm({
            title: 'Remove selected posts?',
            message: msg,
            confirmLabel: 'Remove',
            danger: true,
        });
        if (!ok) return;
    }

    const actionBtns = document.querySelectorAll('#queue-bulk-bar button[data-bulk-action]');
    actionBtns.forEach((b) => { b.disabled = true; });
    try {
        const resp = await fetch('/api/queue/bulk', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                Accept: 'application/json',
            },
            body: JSON.stringify({ action, ids }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !data.success) {
            showQueueBanner(getActionErrorMessage(resp, data, 'Bulk action failed'), true);
            return;
        }
        (data.items || []).forEach((item) => {
            const row = document.getElementById(`queue-row-${item.id}`);
            if (!row) return;
            if (item.status === 'cancelled') {
                row.remove();
            } else {
                row.dataset.status = item.status;
                row.dataset.error = '';
                _queueUpdateRowScheduled(row, item.scheduled_at || row.dataset.scheduledUtc || '');
                _queueUpdateRowStatusAndActions(row);
                const cb = row.querySelector('.queue-row-check');
                if (cb) cb.checked = false;
            }
        });
        queueRefreshCountsAndFilters(false);
        const verb = action === 'approve' ? 'Approved' : (action === 'retry' ? 'Retried' : 'Cancelled');
        const skippedSuffix = data.skipped > 0 ? ` (${data.skipped} skipped)` : '';
        showQueueBanner(`${verb} ${data.updated} post${data.updated === 1 ? '' : 's'}${skippedSuffix}.`);
    } catch (e) {
        showQueueBanner('Bulk request failed: ' + e.message, true);
    } finally {
        queueSyncSelectionUI();
    }
}

async function _handleQueueRowActionSubmit(event) {
    const form = event.target.closest('form.queue-action-form');
    if (!form) return;
    event.preventDefault();

    const action = form.dataset.queueAction;
    const postId = form.dataset.postId;
    if (action === 'cancel' && (form.dataset.confirm || form.dataset.confirmTitle || form.dataset.confirmMsg)) {
        const ok = await feConfirm({
            title: form.dataset.confirmTitle || form.dataset.confirmMsg || 'Remove this post?',
            message: form.dataset.confirm || 'This post will be removed from the queue.',
            confirmLabel: form.dataset.confirmLabel || 'Remove',
            danger: true,
        });
        if (!ok) return;
    }

    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
        const resp = await fetch(form.action, {
            method: 'POST',
            body: new FormData(form),
            headers: { Accept: 'application/json' },
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !data.success) {
            showQueueBanner(getActionErrorMessage(resp, data, 'Action failed'), true);
            return;
        }
        const row = document.getElementById(`queue-row-${postId}`);
        if (action === 'cancel') {
            if (row) row.remove();
            showQueueBanner('Post removed from queue.');
        } else if (action === 'approve' && row) {
            row.dataset.status = 'queued';
            row.dataset.error = '';
            _queueUpdateRowScheduled(row, data.scheduled_at || '');
            _queueUpdateRowStatusAndActions(row);
            showQueueBanner('Post approved and scheduled.');
        } else if (action === 'retry' && row) {
            row.dataset.status = 'queued';
            row.dataset.error = '';
            _queueUpdateRowScheduled(row, data.scheduled_at || row.dataset.scheduledUtc || '');
            _queueUpdateRowStatusAndActions(row);
            showQueueBanner('Post queued for retry.');
        } else if (action === 'reorder' && row && data.swapped && data.other_id) {
            const otherRow = document.getElementById(`queue-row-${data.other_id}`);
            _queueUpdateRowScheduled(row, data.scheduled_at || '');
            if (otherRow) {
                _queueUpdateRowScheduled(otherRow, data.other_scheduled_at || '');
                const parent = row.parentNode;
                if (parent && parent === otherRow.parentNode) {
                    const dir = form.querySelector('input[name="direction"]')?.value;
                    if (dir === 'up') {
                        parent.insertBefore(row, otherRow);
                    } else {
                        parent.insertBefore(otherRow, row);
                    }
                }
            }
            showQueueBanner('Queue order updated.');
        }
        queueRefreshCountsAndFilters(false);
    } catch (e) {
        showQueueBanner('Request failed: ' + e.message, true);
    } finally {
        if (submitBtn) submitBtn.disabled = false;
    }
}

function _utcHmToLocal(hm, tzOffsetMins) {
    const m = /^(\d{2}):(\d{2})$/.exec(hm || '');
    if (!m) return hm || '';
    const utcMins = Number(m[1]) * 60 + Number(m[2]);
    const localMins = ((utcMins - tzOffsetMins) % 1440 + 1440) % 1440;
    return _pad2(Math.floor(localMins / 60)) + ':' + _pad2(localMins % 60);
}

function _localHmToUtc(hm, tzOffsetMins) {
    const m = /^(\d{2}):(\d{2})$/.exec(hm || '');
    if (!m) return '';
    const localMins = Number(m[1]) * 60 + Number(m[2]);
    const utcMins = ((localMins + tzOffsetMins) % 1440 + 1440) % 1440;
    return _pad2(Math.floor(utcMins / 60)) + ':' + _pad2(utcMins % 60);
}

const _QUEUE_DAY_NAMES = { 1: 'Mon', 2: 'Tue', 3: 'Wed', 4: 'Thu', 5: 'Fri', 6: 'Sat', 7: 'Sun' };

function _formatActiveDaysSummary(dayNums) {
    if (!dayNums || dayNums.length === 0 || dayNums.length === 7) return 'Daily';
    const sorted = [...dayNums].sort((a, b) => a - b);
    if (sorted.join(',') === '1,2,3,4,5') return 'Mon–Fri';
    if (sorted.join(',') === '6,7') return 'Sat–Sun';
    return sorted.map((d) => _QUEUE_DAY_NAMES[d] || '').filter(Boolean).join(', ');
}

function _detectBrowserTimeZone() {
    try {
        if (typeof Intl === 'object' && Intl && typeof Intl.DateTimeFormat === 'function') {
            const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
            if (typeof tz === 'string' && tz.trim()) {
                const cleaned = tz.trim();
                // Validate resolved timezone string before accepting it.
                new Intl.DateTimeFormat(undefined, { timeZone: cleaned });
                return cleaned;
            }
        }
    } catch (_e) {
        // Detection failed or invalid timezone; fall back to UTC.
    }
    return '';
}

function initQueuePage() {
    if (window.location.pathname === '/queue' && window.history && history.replaceState) {
        const url = new URL(window.location.href);
        if (url.searchParams.get('status') === 'saved') {
            url.searchParams.delete('status');
            history.replaceState(null, '', url.pathname + (url.search || '') + (url.hash || ''));
        }
    }

    // Edit modal listeners
    const editLocalInput = document.getElementById('queue-edit-local-dt');
    if (editLocalInput) {
        editLocalInput.addEventListener('input', updateQueueEditPreview);
        editLocalInput.addEventListener('change', updateQueueEditPreview);
    }
    const editContentEl = document.getElementById('queue-edit-content');
    if (editContentEl) {
        editContentEl.addEventListener('input', updateQueueEditCounter);
    }

    // Filter tabs & destination filter dropdown
    document.querySelectorAll('.queue-status-tab').forEach((tab) => {
        tab.addEventListener('click', () => {
            document.querySelectorAll('.queue-status-tab').forEach((t) => {
                const active = t === tab;
                t.classList.toggle('is-active', active);
                t.setAttribute('aria-selected', active ? 'true' : 'false');
            });
            queueRefreshCountsAndFilters(true);
        });
    });

    const destFilter = document.getElementById('queue-dest-filter');
    if (destFilter) {
        destFilter.addEventListener('change', () => {
            queueRefreshCountsAndFilters(true);
        });
    }

    // Selection checkboxes & bulk toolbar
    const selectAll = document.getElementById('queue-select-all');
    if (selectAll) {
        selectAll.addEventListener('change', () => {
            const tbody = document.getElementById('queue-tbody');
            if (!tbody) return;
            tbody.querySelectorAll('tr:not([hidden]) .queue-row-check:not(:disabled)').forEach((cb) => {
                cb.checked = selectAll.checked;
            });
            queueSyncSelectionUI();
        });
    }

    const tbody = document.getElementById('queue-tbody');
    if (tbody) {
        tbody.addEventListener('change', (e) => {
            if (e.target && e.target.classList.contains('queue-row-check')) {
                queueSyncSelectionUI();
            }
        });
        tbody.addEventListener('submit', _handleQueueRowActionSubmit);
        queueRefreshCountsAndFilters(false);
    }

    document.querySelectorAll('#queue-bulk-bar button[data-bulk-action]').forEach((btn) => {
        btn.addEventListener('click', () => {
            queueRunBulkAction(btn.dataset.bulkAction, btn);
        });
    });

    // Cadence forms (IANA timezone + weekdays + active hours)
    const detectedBrowserTz = _detectBrowserTimeZone();
    document.querySelectorAll('form.queue-cadence-form').forEach((form) => {
        const tzInput = form.querySelector('input[name="tz_offset_minutes"]');
        const tzSelect = form.querySelector('select[name="timezone"]');
        const tzDetectedEl = form.querySelector('.queue-cadence-tz-detected');
        const enabledBox = form.querySelector('input[name="active_hours_enabled"]');
        const startInput = form.querySelector('input[name="active_start"]');
        const endInput = form.querySelector('input[name="active_end"]');
        const previewEl = form.querySelector('.queue-cadence-preview');
        const utcWindow = (form.dataset.utcWindow || '').trim();
        const savedTz = (form.dataset.timezone || '').trim();
        const tzOffset = new Date().getTimezoneOffset();

        if (tzInput) tzInput.value = String(tzOffset);
        let usedDetectedTz = false;
        if (!savedTz && detectedBrowserTz && tzSelect) {
            const hasOption = Array.from(tzSelect.options).some((opt) => opt.value === detectedBrowserTz);
            if (hasOption) {
                tzSelect.value = detectedBrowserTz;
                usedDetectedTz = tzSelect.value === detectedBrowserTz;
            }
        }
        if (tzDetectedEl) {
            tzDetectedEl.hidden = !usedDetectedTz;
        }

        const winMatch = /^(\d{2}:\d{2})-(\d{2}:\d{2})$/.exec(utcWindow);
        if (winMatch) {
            if (enabledBox) enabledBox.checked = true;
            if (savedTz) {
                // Saved with an explicit IANA timezone: values are already local wall-clock.
                if (startInput) startInput.value = winMatch[1];
                if (endInput) endInput.value = winMatch[2];
            } else if (usedDetectedTz) {
                // Unsaved/legacy UTC window with browser timezone detected: hydrate to browser local time.
                if (startInput) startInput.value = _utcHmToLocal(winMatch[1], tzOffset);
                if (endInput) endInput.value = _utcHmToLocal(winMatch[2], tzOffset);
            } else {
                // Timezone detection failed: keep UTC hours aligned with UTC dropdown.
                if (startInput) startInput.value = winMatch[1];
                if (endInput) endInput.value = winMatch[2];
            }
        } else {
            if (enabledBox) enabledBox.checked = false;
            if (startInput && !startInput.value) startInput.value = '09:00';
            if (endInput && !endInput.value) endInput.value = '21:00';
        }

        const dayCheckboxes = Array.from(form.querySelectorAll('input[name="active_days"]'));

        const syncState = () => {
            const curOffset = new Date().getTimezoneOffset();
            if (tzInput) tzInput.value = String(curOffset);
            if (tzDetectedEl && usedDetectedTz && tzSelect) {
                tzDetectedEl.hidden = tzSelect.value !== detectedBrowserTz;
            }
            const on = enabledBox ? enabledBox.checked : false;
            if (startInput) {
                startInput.disabled = !on;
                startInput.required = on;
            }
            if (endInput) {
                endInput.disabled = !on;
                endInput.required = on;
            }
            const activeDays = [];
            dayCheckboxes.forEach((cb) => {
                const lbl = cb.closest('.queue-weekday-btn');
                if (lbl) lbl.classList.toggle('is-active', cb.checked);
                if (cb.checked) activeDays.push(Number(cb.value));
            });
            if (previewEl) {
                const daysText = _formatActiveDaysSummary(activeDays);
                const tzLabel = tzSelect ? tzSelect.value : 'UTC';
                if (!on) {
                    previewEl.textContent = `24h (${daysText}, ${tzLabel})`;
                } else {
                    const sVal = startInput ? startInput.value : '';
                    const eVal = endInput ? endInput.value : '';
                    previewEl.textContent = (sVal && eVal)
                        ? `${sVal}–${eVal} ${tzLabel} · ${daysText}`
                        : '';
                }
            }
        };

        syncState();
        if (enabledBox) enabledBox.addEventListener('change', syncState);
        if (tzSelect) tzSelect.addEventListener('change', syncState);
        if (startInput) {
            startInput.addEventListener('input', syncState);
            startInput.addEventListener('change', syncState);
        }
        if (endInput) {
            endInput.addEventListener('input', syncState);
            endInput.addEventListener('change', syncState);
        }
        dayCheckboxes.forEach((cb) => {
            cb.addEventListener('change', () => {
                // Keep at least one weekday selected.
                if (!dayCheckboxes.some((other) => other.checked)) {
                    cb.checked = true;
                }
                syncState();
            });
        });
        form.addEventListener('submit', syncState);
    });

    const openCadenceFromHash = () => {
        if (window.location.hash !== '#cadence') return;
        const panel = document.getElementById('cadence');
        if (panel && panel.tagName === 'DETAILS') {
            panel.open = true;
            panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
    };
    openCadenceFromHash();
    window.addEventListener('hashchange', openCadenceFromHash);
}
initQueuePage();

// Live character / grapheme counter & over-limit warning updates
document.addEventListener('input', (e) => {
    if (e.target && e.target.id === 'compose-body') {
        readerUpdateComposeCounters();
    }
});
document.addEventListener('change', (e) => {
    if (e.target && e.target.matches && e.target.matches('#compose-destinations input[type="checkbox"]')) {
        readerUpdateComposeCounters();
    }
});

// Transient toast for overlay actions whose dialog has closed; announced via
// the shared polite live region so screen readers always receive the update.
function readerToast(text) {
    document.querySelector('.reader-toast')?.remove();
    const toast = document.createElement('div');
    toast.className = 'reader-toast';
    toast.textContent = text;
    document.body.appendChild(toast);
    announceStatus(text, 'polite');
    setTimeout(() => toast.remove(), 4000);
}

// ── Reader keyboard shortcuts ────────────────────────────────────────────────
function readerCurrent() {
    return document.querySelector('.reader-entry.reader-current') || document.querySelector('.reader-entry') || null;
}

function readerMove(dir) {
    const entries = Array.from(document.querySelectorAll('.reader-entry'));
    if (!entries.length) return;
    const cur = document.querySelector('.reader-entry.reader-current');
    const idx = cur ? entries.indexOf(cur) : -1;
    const next = entries[idx + dir];
    if (!next) return;
    if (cur) cur.classList.remove('reader-current');
    next.classList.add('reader-current');
    next.scrollIntoView({ block: 'start', behavior: 'smooth' });
    next.querySelector('summary')?.focus({ preventScroll: true });
}

const READER_SHORTCUTS_STORAGE_KEY = 'feedecho-reader-shortcuts';
const READER_INTERACTIVE_SELECTOR = 'a[href], button, summary, input, textarea, select, audio, video, [contenteditable], [role="button"], [role="link"], [role="tab"]';
let readerShortcutsMemoryPref = null;

function readerShortcutsEnabled() {
    try {
        const stored = localStorage.getItem(READER_SHORTCUTS_STORAGE_KEY);
        if (stored === '0') return false;
        if (stored === '1') return true;
    } catch (e) {
        if (readerShortcutsMemoryPref !== null) return readerShortcutsMemoryPref;
    }
    return true;
}

function readerApplyShortcuts() {
    const enabled = readerShortcutsEnabled();
    const cb = document.getElementById('reader-shortcuts-enabled');
    if (cb) cb.checked = enabled;
    return enabled;
}

function readerToggleShortcuts(enabled) {
    const next = typeof enabled === 'boolean' ? enabled : !readerShortcutsEnabled();
    readerShortcutsMemoryPref = next;
    try {
        localStorage.setItem(READER_SHORTCUTS_STORAGE_KEY, next ? '1' : '0');
    } catch (e) { /* storage unavailable or blocked */ }
    readerApplyShortcuts();
}

function readerShowShortcuts() {
    const d = document.getElementById('reader-shortcuts');
    if (!d) return;
    readerApplyShortcuts();
    if (d.open) d.close(); else openModalDialog(d);
}

document.addEventListener('keydown', (e) => {
    if (e.isComposing || e.defaultPrevented) return;
    if (!document.querySelector('.reader')) return;
    if (document.querySelector('dialog[open]')) return;
    const aside = document.getElementById('reader-feeds-sidebar') || document.querySelector('.reader-feeds');
    if (readerDrawerIsMobile() && aside && aside.classList.contains('open')) return;
    const target = e.target;
    const tag = ((target && target.tagName) || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || (target && target.isContentEditable)) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const k = e.key.toLowerCase();
    if (k === 'enter') {
        const targetEl = target && target.nodeType === 1 ? target : (target && target.parentElement) || null;
        if (targetEl && typeof targetEl.closest === 'function' && targetEl.closest(READER_INTERACTIVE_SELECTOR)) return;
        const cur = readerCurrent(); if (!cur) return;
        const d = cur.querySelector('details.reader-item');
        if (d) { e.preventDefault(); d.open = !d.open; }
        return;
    }
    if (!readerShortcutsEnabled()) return;
    if (e.key === '?') { e.preventDefault(); readerShowShortcuts(); return; }
    if (e.key === '/' && !e.shiftKey) {
        const searchInput = document.querySelector('.reader-search input[name="q"]');
        if (searchInput) {
            e.preventDefault();
            searchInput.focus();
            if (typeof searchInput.select === 'function') searchInput.select();
        }
        return;
    }
    if (e.key === 'A' || (k === 'a' && e.shiftKey)) {
        const btn = document.querySelector('button[onclick*="readerMarkAllRead"]');
        if (btn && !btn.disabled) { e.preventDefault(); btn.click(); }
        return;
    }
    if (k === 'j') { readerMove(1); }
    else if (k === 'k') { readerMove(-1); }
    else if (k === 'o') {
        const cur = readerCurrent(); if (!cur) return;
        const d = cur.querySelector('details.reader-item');
        if (d) { e.preventDefault(); d.open = !d.open; }
    } else if (k === 'm') {
        const cur = readerCurrent(); if (!cur) return;
        const btn = cur.querySelector('button[onclick*="readerToggleRead"]');
        if (btn) { e.preventDefault(); btn.click(); }
    } else if (k === 's') {
        const cur = readerCurrent(); if (!cur) return;
        const btn = cur.querySelector('button[onclick*="readerToggleStar"]');
        if (btn) { e.preventDefault(); btn.click(); }
    } else if (k === 'v') {
        const cur = readerCurrent(); if (!cur) return;
        const link = cur.querySelector('.reader-item-actions a.action-btn--primary[href], .reader-item-actions a[target="_blank"][href]');
        if (link && link.href) {
            e.preventDefault();
            window.open(link.href, '_blank', 'noopener,noreferrer');
        }
    } else if (k === 'c') {
        const cur = readerCurrent();
        const composeBtn = cur ? cur.querySelector('.reader-compose-open, button[onclick*="readerOpenCompose"]') : null;
        if (composeBtn) {
            e.preventDefault();
            composeBtn.click();
        } else if (document.getElementById('reader-fulltext-btn')) {
            e.preventDefault();
            readerToggleFullText();
        }
    }
});

// ── Reader density toggle ────────────────────────────────────────────────────
function readerApplyDensity() {
    const container = document.querySelector('.reader');
    if (!container) return;
    if (localStorage.getItem('feedecho-reader-density') === 'compact') {
        container.dataset.density = 'compact';
    }
    const btn = document.getElementById('reader-density-btn');
    if (btn) {
        btn.setAttribute('aria-pressed', container.dataset.density === 'compact' ? 'true' : 'false');
    }
}

function readerToggleDensity() {
    const container = document.querySelector('.reader');
    if (!container) return;
    const compact = container.dataset.density === 'compact';
    container.dataset.density = compact ? 'comfortable' : 'compact';
    localStorage.setItem('feedecho-reader-density', compact ? 'comfortable' : 'compact');
    readerApplyDensity();
}

// ── Reader persistent dismissible Undo banner (WCAG 2.2 SC 2.2.1) ────────────
let _readerUndoBanner = null;
let _readerMutePending = [];
let _readerMuteGen = 0;

function readerDismissUndoBanner(options = {}) {
    const clearStorage = options.clearStorage !== false;
    const runOnDismiss = options.runOnDismiss !== false;
    if (clearStorage) {
        try { sessionStorage.removeItem('feedecho-reader-undo'); } catch (e) {}
    }
    const current = _readerUndoBanner;
    _readerUndoBanner = null;
    if (!current) return false;
    current.el.remove();
    if (runOnDismiss && typeof current.onDismiss === 'function') {
        current.onDismiss();
    }
    return true;
}

function readerShowUndoBanner({ message, undoLabel = 'Undo', extraAction = null, onUndo, onDismiss }) {
    if (_readerUndoBanner) {
        readerDismissUndoBanner({ clearStorage: false, runOnDismiss: false });
    }
    document.querySelectorAll('.reader-undo-toast').forEach((el) => el.remove());

    const banner = document.createElement('div');
    banner.className = 'reader-undo-toast';
    banner.setAttribute('role', 'region');
    banner.setAttribute('aria-label', 'Undo action');

    const msgSpan = document.createElement('span');
    msgSpan.className = 'reader-undo-toast-msg';
    msgSpan.textContent = message;
    banner.appendChild(msgSpan);

    const actions = document.createElement('div');
    actions.className = 'reader-undo-toast-actions';

    const undoBtn = document.createElement('button');
    undoBtn.type = 'button';
    undoBtn.className = 'reader-undo-toast-undo';
    undoBtn.textContent = undoLabel;
    undoBtn.onclick = () => {
        if (undoBtn.disabled) return;
        return onUndo(undoBtn, banner);
    };
    actions.appendChild(undoBtn);

    if (extraAction && extraAction.label && typeof extraAction.onClick === 'function') {
        const extraBtn = document.createElement('button');
        extraBtn.type = 'button';
        extraBtn.className = extraAction.className || 'reader-undo-toast-extra';
        extraBtn.textContent = extraAction.label;
        extraBtn.onclick = () => extraAction.onClick(extraBtn, banner);
        actions.appendChild(extraBtn);
    }

    const dismissBtn = document.createElement('button');
    dismissBtn.type = 'button';
    dismissBtn.className = 'reader-undo-toast-dismiss';
    dismissBtn.textContent = 'Dismiss';
    dismissBtn.setAttribute('aria-label', 'Dismiss undo notification');
    dismissBtn.onclick = () => {
        readerDismissUndoBanner();
    };
    actions.appendChild(dismissBtn);

    banner.appendChild(actions);
    document.body.appendChild(banner);
    _readerUndoBanner = { el: banner, onDismiss: onDismiss || null };
    readerSyncDrawerViewport();
    announceStatus(`${message}. Press Undo to revert or Dismiss to close.`, 'polite');
    return banner;
}

document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || e.defaultPrevented || e.isComposing) return;
    if (!_readerUndoBanner) return;
    if (document.querySelector('dialog[open]')) return;
    const aside = document.getElementById('reader-feeds-sidebar') || document.querySelector('.reader-feeds');
    if (typeof readerDrawerIsMobile === 'function' && readerDrawerIsMobile() && aside && aside.classList.contains('open')) return;
    e.preventDefault();
    readerDismissUndoBanner();
});

function readerUndoToast(ids) {
    if (_readerMutePending.length) {
        _readerMutePending = [];
        _readerMuteGen += 1;
    }
    return readerShowUndoBanner({
        message: 'Marked as read',
        onUndo: (btn) => {
            btn.disabled = true;
            readerDismissUndoBanner({ runOnDismiss: false });
            return readerUndo(ids);
        },
    });
}

function readerMuteUndoToast(phrase, feedIds) {
    _readerMuteGen += 1;
    _readerMutePending.push({ phrase, feedIds: feedIds || [] });
    try { sessionStorage.removeItem('feedecho-reader-undo'); } catch (e) {}
    const count = _readerMutePending.length;
    const label = count === 1 ? `Muted "${phrase}"` : `Muted ${count} phrases`;
    let undone = false;
    return readerShowUndoBanner({
        message: label,
        extraAction: {
            label: 'Manage mutes',
            className: 'reader-undo-toast-manage',
            onClick: () => {
                _readerMutePending = [];
                _readerMuteGen += 1;
                readerDismissUndoBanner({ runOnDismiss: false });
                if (typeof readerOpenMutesModal === 'function') {
                    readerOpenMutesModal();
                }
            },
        },
        onUndo: async (btn) => {
            if (undone || btn.disabled) return;
            undone = true;
            btn.disabled = true;
            const batch = _readerMutePending.slice();
            _readerMutePending = [];
            _readerMuteGen += 1;
            const undoGen = _readerMuteGen;
            readerDismissUndoBanner({ runOnDismiss: false });
            let failed = 0;
            for (const entry of batch) {
                try {
                    const resp = await fetch('/api/reader/unmute', {
                        method: 'POST',
                        body: new URLSearchParams({
                            phrase: entry.phrase,
                            feed_ids: (entry.feedIds || []).join(','),
                        }),
                    });
                    if (!resp || !resp.ok) failed += 1;
                } catch (e) {
                    failed += 1;
                }
            }
            if (failed > 0 && typeof showStatus === 'function') {
                showStatus(
                    document.querySelector('.reader') || document.body,
                    `Failed to undo ${failed} mute${failed === 1 ? '' : 's'}.`,
                    'error'
                );
            }
            if (_readerMuteGen === undoGen && failed === 0) {
                reloadPreservingScroll();
            }
        },
        onDismiss: () => {
            const hadPending = _readerMutePending.length > 0;
            _readerMutePending = [];
            _readerMuteGen += 1;
            if (!undone && hadPending) {
                reloadPreservingScroll();
            }
        },
    });
}

async function readerUndo(ids) {
    sessionStorage.removeItem('feedecho-reader-undo');
    if (!Array.isArray(ids) || !ids.length) { reloadPreservingScroll(); return; }
    const body = new URLSearchParams({ ids: ids.join(',') });
    try {
        await fetch('/api/reader/mark-unread', { method: 'POST', body });
    } catch (e) { /* ignore; the reload below reflects whatever state took */ }
    location.reload();
}

// ── Reader auto-read-on-scroll ───────────────────────────────────────────────
let readerAutoReadActive = false;
let readerAutoReadQueue = new Set();
let readerAutoReadTimer = null;
let readerAutoScrollTick = false;

function readerAutoReadFlush() {
    readerAutoReadTimer = null;
    const ids = Array.from(readerAutoReadQueue);
    readerAutoReadQueue.clear();
    if (!ids.length) return;
    // On failure, reload to resync — the DOM was already mutated optimistically.
    fetch('/api/reader/mark-read', { method: 'POST', body: new URLSearchParams({ ids: ids.join(',') }) })
        .catch(() => { reloadPreservingScroll(); });
}

function readerAutoReadMark(entry) {
    const details = entry.querySelector('details.reader-item');
    if (!details || !details.classList.contains('unread')) return;
    entry.dataset.autoDone = '1';
    if (entry.dataset.itemId) readerAutoReadQueue.add(entry.dataset.itemId);
    // Mark read only — never remove the card (layout stays anchored).
    details.classList.remove('unread');
    details.classList.add('reader-auto-read');
    const btn = entry.querySelector('button[onclick*="readerToggleRead"]');
    if (btn) readerSetReadButtonLabel(btn, true);
    readerAdjustUnread(entry.dataset.feedId, -1);
}

function readerAutoReadScroll() {
    if (readerAutoScrollTick) return;
    readerAutoScrollTick = true;
    requestAnimationFrame(() => {
        readerAutoScrollTick = false;
        // Mark any item whose TOP has crossed the header. This also covers tall
        // expanded articles — their top crosses while still on screen, which the
        // IntersectionObserver enter/leave model could not detect.
        document.querySelectorAll('.reader-entry').forEach((entry) => {
            if (entry.dataset.autoDone === '1') return;
            if (entry.getBoundingClientRect().top > READER_HEADER_OFFSET) return;
            readerAutoReadMark(entry);
        });
        if (readerAutoReadQueue.size && !readerAutoReadTimer) {
            readerAutoReadTimer = setTimeout(readerAutoReadFlush, 1500);
        }
    });
}

function readerEnableAutoRead() {
    if (readerAutoReadActive) return;
    const list = document.querySelector('.reader-item-list');
    const view = list && list.dataset.view;
    // Not in Starred view — that's a curated list, not a triage queue.
    if (view === 'starred') return;
    readerAutoReadActive = true;
    window.addEventListener('scroll', readerAutoReadScroll, { passive: true });
    window.addEventListener('resize', readerAutoReadScroll, { passive: true });
    readerAutoReadScroll(); // mark anything already past the header
}

function readerDisableAutoRead() {
    if (!readerAutoReadActive) return;
    readerAutoReadActive = false;
    window.removeEventListener('scroll', readerAutoReadScroll);
    window.removeEventListener('resize', readerAutoReadScroll);
    if (readerAutoReadTimer) { clearTimeout(readerAutoReadTimer); readerAutoReadTimer = null; }
    readerAutoReadQueue.clear();
}

function readerIsStarredView() {
    const list = document.querySelector('.reader-item-list');
    if (list && list.dataset.view) return list.dataset.view === 'starred';
    const readerEl = document.querySelector('.reader');
    if (readerEl && readerEl.dataset.view) return readerEl.dataset.view === 'starred';
    return new URLSearchParams(window.location.search).get('view') === 'starred';
}

function readerApplyAutoRead() {
    const btn = document.getElementById('reader-autoread-btn');
    const isStarred = readerIsStarredView();
    const on = !isStarred && localStorage.getItem('feedecho-reader-autoread') === '1';
    if (btn) {
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        btn.textContent = on ? 'Auto-read ✓' : 'Auto-read';
        if (isStarred) {
            btn.setAttribute('aria-disabled', 'true');
            btn.setAttribute('title', 'Auto-read is paused in Starred view');
        } else {
            btn.removeAttribute('aria-disabled');
            btn.setAttribute('title', 'Mark items read as you scroll past them');
        }
    }
    if (isStarred) readerDisableAutoRead();
    else if (on) readerEnableAutoRead();
}

function readerToggleAutoRead() {
    const btn = document.getElementById('reader-autoread-btn');
    if (readerIsStarredView() || (btn && btn.getAttribute('aria-disabled') === 'true')) {
        readerToast('Auto-read is paused in Starred view');
        return;
    }
    const on = localStorage.getItem('feedecho-reader-autoread') === '1';
    localStorage.setItem('feedecho-reader-autoread', on ? '0' : '1');
    if (on) readerDisableAutoRead(); else readerEnableAutoRead();
    readerApplyAutoRead();
}

const READER_FULLTEXT_STORAGE_KEY = 'feedecho-reader-fulltext';

function readerApplyFullText() {
    const btn = document.getElementById('reader-fulltext-btn');
    const params = new URLSearchParams(window.location.search);
    const rawParam = params.get('fulltext');
    const paramLower = rawParam !== null ? rawParam.trim().toLowerCase() : null;
    const explicitlyOff = paramLower === '0' || paramLower === 'false';
    const explicitlyOn = paramLower === '1' || paramLower === 'true';

    if (explicitlyOff) {
        try { localStorage.removeItem(READER_FULLTEXT_STORAGE_KEY); } catch (e) {}
    } else if (rawParam === null || rawParam === '') {
        let stored = null;
        try { stored = localStorage.getItem(READER_FULLTEXT_STORAGE_KEY); } catch (e) {}
        if (stored === '1') {
            const url = new URL(window.location.href);
            url.searchParams.set('fulltext', '1');
            window.location.replace(url.toString());
            return;
        }
    }

    const fulltextActive = explicitlyOn;
    if (btn) {
        btn.setAttribute('aria-pressed', fulltextActive ? 'true' : 'false');
        btn.textContent = fulltextActive ? 'Full text ✓' : 'Full text';
    }
}

function readerToggleFullText() {
    // Full-text view is server-rendered via the ?fulltext=1 param (the page
    // reloads with full article bodies inline). Persist preference and reload.
    const url = new URL(window.location.href);
    const cur = (url.searchParams.get('fulltext') || '').trim().toLowerCase();
    const active = cur === '1' || cur === 'true';
    if (active) {
        try { localStorage.removeItem(READER_FULLTEXT_STORAGE_KEY); } catch (e) {}
        url.searchParams.delete('fulltext');
    } else {
        try { localStorage.setItem(READER_FULLTEXT_STORAGE_KEY, '1'); } catch (e) {}
        url.searchParams.set('fulltext', '1');
    }
    window.location = url.toString();
}

// ── Reader inline sidebar feed & folder dialogs ──────────────────────────────
function _readerShowDialogError(errBox, msg) {
    if (!errBox) return;
    errBox.textContent = msg || '';
    errBox.hidden = !msg;
}

function readerOpenAddFeed(preselectFolderId = '', trigger = null) {
    const dlg = document.getElementById('reader-add-feed-dialog');
    if (!dlg) return;
    const form = document.getElementById('reader-add-feed-form');
    if (form) form.reset();
    const folderSelect = document.getElementById('reader-add-feed-folder');
    if (folderSelect && preselectFolderId !== undefined && preselectFolderId !== null && String(preselectFolderId) !== '') {
        folderSelect.value = String(preselectFolderId);
    }
    _readerShowDialogError(document.getElementById('reader-add-feed-error'), '');
    openModalDialog(dlg, trigger);
    document.getElementById('reader-add-feed-name')?.focus();
}

async function readerSubmitAddFeed(form) {
    const btn = document.getElementById('reader-add-feed-submit-btn');
    const errBox = document.getElementById('reader-add-feed-error');
    if (!btn || btn.disabled) return false;
    const name = (document.getElementById('reader-add-feed-name')?.value || '').trim();
    const url = (document.getElementById('reader-add-feed-url')?.value || '').trim();
    const folderId = document.getElementById('reader-add-feed-folder')?.value || '';
    _readerShowDialogError(errBox, '');
    if (!name || !url) {
        _readerShowDialogError(errBox, 'Please enter both a feed name and URL.');
        return false;
    }

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Adding…';
    try {
        const body = new URLSearchParams({
            name,
            url,
            folder_id: folderId,
            reader_enabled: '1',
            next: 'reader',
        });
        const resp = await fetch('/api/feeds', {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body,
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok) {
            _readerShowDialogError(errBox, readerExtractErrorDetail(data, 'Failed to add feed'));
            return false;
        }
        document.getElementById('reader-add-feed-dialog')?.close();
        reloadPreservingScroll();
    } catch (e) {
        _readerShowDialogError(errBox, 'Request failed: ' + e.message);
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
    return false;
}

function readerOpenAddFolder() {
    const dlg = document.getElementById('reader-add-folder-dialog');
    if (!dlg) return;
    const form = document.getElementById('reader-add-folder-form');
    if (form) form.reset();
    _readerShowDialogError(document.getElementById('reader-add-folder-error'), '');
    openModalDialog(dlg);
    document.getElementById('reader-add-folder-name')?.focus();
}

async function readerSubmitAddFolder(form) {
    const btn = document.getElementById('reader-add-folder-submit-btn');
    const errBox = document.getElementById('reader-add-folder-error');
    if (!btn || btn.disabled) return false;
    const name = (document.getElementById('reader-add-folder-name')?.value || '').trim();
    _readerShowDialogError(errBox, '');
    if (name.length < 1 || name.length > 60) {
        _readerShowDialogError(errBox, 'Folder name must be between 1 and 60 characters');
        return false;
    }

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Creating…';
    try {
        const resp = await fetch('/api/folders', {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({ name, next: 'reader' }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok) {
            _readerShowDialogError(errBox, readerExtractErrorDetail(data, 'Failed to create folder'));
            return false;
        }
        document.getElementById('reader-add-folder-dialog')?.close();
        reloadPreservingScroll();
    } catch (e) {
        _readerShowDialogError(errBox, 'Request failed: ' + e.message);
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
    return false;
}

function readerOpenRenameFolder(btn) {
    const dlg = document.getElementById('reader-rename-folder-dialog');
    if (!dlg || !btn) return;
    const folderId = btn.dataset.folderId || '';
    const folderName = btn.dataset.folderName || '';
    const idInput = document.getElementById('reader-rename-folder-id');
    const nameInput = document.getElementById('reader-rename-folder-name');
    if (idInput) idInput.value = folderId;
    if (nameInput) nameInput.value = folderName;
    _readerShowDialogError(document.getElementById('reader-rename-folder-error'), '');
    openModalDialog(dlg, btn);
    nameInput?.focus();
    nameInput?.select();
}

async function readerSubmitRenameFolder(form) {
    const btn = document.getElementById('reader-rename-folder-submit-btn');
    const errBox = document.getElementById('reader-rename-folder-error');
    if (!btn || btn.disabled) return false;
    const folderId = document.getElementById('reader-rename-folder-id')?.value || '';
    const name = (document.getElementById('reader-rename-folder-name')?.value || '').trim();
    if (!folderId) return false;
    _readerShowDialogError(errBox, '');
    if (name.length < 1 || name.length > 60) {
        _readerShowDialogError(errBox, 'Folder name must be between 1 and 60 characters');
        return false;
    }

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Saving…';
    try {
        const resp = await fetch(`/api/folders/${encodeURIComponent(folderId)}/rename`, {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({ name, next: 'reader' }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok) {
            _readerShowDialogError(errBox, readerExtractErrorDetail(data, 'Failed to rename folder'));
            return false;
        }
        document.getElementById('reader-rename-folder-dialog')?.close();
        reloadPreservingScroll();
    } catch (e) {
        _readerShowDialogError(errBox, 'Request failed: ' + e.message);
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
    return false;
}

async function readerDeleteEmptyFolder(btn) {
    if (!btn || btn.disabled) return;
    const folderId = btn.dataset.folderId || '';
    const folderName = btn.dataset.folderName || 'this folder';
    if (!folderId) return;
    const confirmed = await feConfirm({
        title: `Delete folder '${folderName}'?`,
        message: 'This empty folder will be removed from your sidebar.',
        confirmLabel: 'Delete folder',
        danger: true,
    });
    if (!confirmed) {
        return;
    }
    btn.disabled = true;
    try {
        const resp = await fetch(`/api/folders/${encodeURIComponent(folderId)}/delete`, {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({ next: 'reader' }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok) {
            showStatus(btn, readerExtractErrorDetail(data, 'Failed to delete folder'), 'error');
            return;
        }
        const url = new URL(window.location.href);
        if (url.searchParams.get('folder') === String(folderId)) {
            url.searchParams.delete('folder');
            window.location = url.pathname + url.search;
        } else {
            reloadPreservingScroll();
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    } finally {
        btn.disabled = false;
    }
}

function readerOpenMoveFeed(btn) {
    const dlg = document.getElementById('reader-move-feed-dialog');
    if (!dlg || !btn) return;
    const feedId = btn.dataset.feedId || '';
    const feedName = btn.dataset.feedName || '';
    const folderId = btn.dataset.folderId || '';
    const idInput = document.getElementById('reader-move-feed-id');
    const subtitle = document.getElementById('reader-move-feed-subtitle');
    const folderSelect = document.getElementById('reader-move-feed-folder');
    if (idInput) idInput.value = feedId;
    if (subtitle) subtitle.textContent = feedName;
    if (folderSelect) folderSelect.value = folderId;
    _readerShowDialogError(document.getElementById('reader-move-feed-error'), '');
    openModalDialog(dlg, btn);
    folderSelect?.focus();
}

async function readerSubmitMoveFeed(form) {
    const btn = document.getElementById('reader-move-feed-submit-btn');
    const errBox = document.getElementById('reader-move-feed-error');
    if (!btn || btn.disabled) return false;
    const feedId = document.getElementById('reader-move-feed-id')?.value || '';
    const folderId = document.getElementById('reader-move-feed-folder')?.value || '';
    if (!feedId) return false;
    _readerShowDialogError(errBox, '');

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Moving…';
    try {
        const resp = await fetch(`/api/feeds/${encodeURIComponent(feedId)}/folder`, {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({ folder_id: folderId, next: 'reader' }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok) {
            _readerShowDialogError(errBox, readerExtractErrorDetail(data, 'Failed to move feed'));
            return false;
        }
        document.getElementById('reader-move-feed-dialog')?.close();
        reloadPreservingScroll();
    } catch (e) {
        _readerShowDialogError(errBox, 'Request failed: ' + e.message);
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
    return false;
}

// ── Reader lazy body + feeds drawer + poll pill ──────────────────────────────
let readerMaxItemId = 0;
let readerPollTimer = null;

function readerRenderPlainParagraphs(container, rawText) {
    if (!container) return;
    const normalized = String(rawText || '').replace(/\r\n?/g, '\n');
    const blocks = normalized
        .split(/\n\s*\n/)
        .map((b) => b.replace(/^\n+|\n+$/g, ''))
        .filter((b) => b.trim().length > 0);
    if (!blocks.length) {
        container.replaceChildren();
        return;
    }
    const paragraphs = blocks.map((block) => {
        const p = document.createElement('p');
        p.textContent = block;
        return p;
    });
    container.replaceChildren(...paragraphs);
}

function readerLoadBody(details) {
    const content = details.querySelector('.reader-item-content');
    if (!content || content.dataset.loaded === '1') return;
    const itemId = content.dataset.itemId;
    if (!itemId) return;
    const prevErr = content.querySelector('.reader-body-error');
    if (prevErr) prevErr.remove();
    content.dataset.loaded = '1';
    content.classList.add('is-loading');
    // Announce the body arrival: scoped to this one item (set live only while
    // loading) so the whole list isn't a wall of live regions.
    content.setAttribute('aria-live', 'polite');
    fetch(`/api/reader/${itemId}/body`)
        .then((r) => (r.ok ? r.json() : Promise.reject()))
        .then((d) => { readerRenderPlainParagraphs(content, d.content || ''); content.classList.remove('is-loading'); })
        .catch(() => {
            content.dataset.loaded = '0';
            content.classList.remove('is-loading');
            const staleErr = content.querySelector('.reader-body-error');
            if (staleErr) staleErr.remove();
            const errBox = document.createElement('div');
            errBox.className = 'action-status action-status-error reader-body-error';
            errBox.setAttribute('role', 'alert');
            const msg = document.createElement('span');
            msg.textContent = 'Could not load full article body. ';
            const retryBtn = document.createElement('button');
            retryBtn.type = 'button';
            retryBtn.className = 'btn-sm reader-body-retry';
            retryBtn.textContent = 'Retry';
            retryBtn.onclick = () => {
                errBox.remove();
                readerLoadBody(details);
            };
            errBox.appendChild(msg);
            errBox.appendChild(retryBtn);
            content.appendChild(errBox);
        });
}

document.addEventListener('toggle', (e) => {
    const details = e.target;
    if (details && details.matches && details.matches('details.reader-item') && details.open) {
        readerLoadBody(details);
    }
}, true);

const READER_FOCUSABLE_SELECTOR = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
].join(', ');

function readerDrawerIsMobile() {
    return typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 720px)').matches;
}

function readerSetDrawerChromeInert(isInert) {
    document.querySelectorAll('.reader-header, .reader-main, .skip-link, .navbar, .site-footer, #reader-new-pill, .reader-undo-toast, .flash').forEach((el) => {
        el.inert = isInert;
    });
}

function readerVisibleFocusables(container) {
    return Array.from(container.querySelectorAll(READER_FOCUSABLE_SELECTOR)).filter((el) => {
        if (el.disabled || el.hidden || el.closest('[hidden], [inert]')) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        return el.getClientRects().length > 0;
    });
}

function readerSyncDrawerViewport() {
    const aside = document.getElementById('reader-feeds-sidebar') || document.querySelector('.reader-feeds');
    if (!aside) return;
    const isMobile = readerDrawerIsMobile();
    let isOpen = aside.classList.contains('open');
    if (!isMobile && isOpen) {
        aside.classList.remove('open');
        isOpen = false;
        const backdrop = document.getElementById('reader-drawer-backdrop');
        if (backdrop) backdrop.hidden = true;
        const toggleBtn = document.querySelector('.reader-feeds-toggle');
        if (toggleBtn) toggleBtn.setAttribute('aria-expanded', 'false');
    }
    const modalOpen = isMobile && isOpen;

    aside.inert = isMobile ? !isOpen : false;
    if (modalOpen) {
        aside.setAttribute('role', 'dialog');
        aside.setAttribute('aria-modal', 'true');
    } else {
        aside.removeAttribute('role');
        aside.removeAttribute('aria-modal');
    }
    readerSetDrawerChromeInert(modalOpen);
}

function readerToggleFeeds(forceState) {
    const aside = document.getElementById('reader-feeds-sidebar') || document.querySelector('.reader-feeds');
    if (!aside) return;
    const wasOpen = aside.classList.contains('open');
    const isOpen = typeof forceState === 'boolean' ? forceState : !wasOpen;
    aside.classList.toggle('open', isOpen);

    const backdrop = document.getElementById('reader-drawer-backdrop');
    if (backdrop) backdrop.hidden = !isOpen;

    const toggleBtn = document.querySelector('.reader-feeds-toggle');
    if (toggleBtn) toggleBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');

    readerSyncDrawerViewport();

    if (isOpen) {
        aside.querySelector('.reader-feeds-close')?.focus();
    } else if (wasOpen) {
        toggleBtn?.focus();
    }
}

document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' && e.key !== 'Tab') return;
    const aside = document.getElementById('reader-feeds-sidebar') || document.querySelector('.reader-feeds');
    if (!aside || !aside.classList.contains('open')) return;
    if (document.querySelector('dialog[open]')) return;

    if (e.key === 'Escape') {
        e.preventDefault();
        readerToggleFeeds(false);
        return;
    }

    if (!readerDrawerIsMobile()) return;
    const focusables = readerVisibleFocusables(aside);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;

    if (e.shiftKey) {
        if (active === first || !aside.contains(active)) {
            e.preventDefault();
            last.focus();
        }
    } else if (active === last || !aside.contains(active)) {
        e.preventDefault();
        first.focus();
    }
});

window.addEventListener('resize', readerSyncDrawerViewport, { passive: true });
if (typeof window.matchMedia === 'function') {
    const readerDrawerMq = window.matchMedia('(max-width: 720px)');
    if (typeof readerDrawerMq.addEventListener === 'function') {
        readerDrawerMq.addEventListener('change', readerSyncDrawerViewport);
    }
}

function readerStartPolling() {
    // Baseline comes from the server (data-max-item-id on the .reader
    // container) = the newest item id across ALL read-enabled feeds, not the
    // subset currently on screen. Otherwise the "N new" count is inflated by
    // already-read items that the current view filters out.
    const container = document.querySelector('.reader');
    readerMaxItemId = container ? (parseInt(container.dataset.maxItemId, 10) || 0) : 0;
    if (readerMaxItemId === 0) return;
    if (readerPollTimer) clearInterval(readerPollTimer);
    readerPollTimer = setInterval(readerPoll, 60000);
}

async function readerPoll() {
    try {
        const resp = await fetch(`/api/reader/new-count?since_id=${readerMaxItemId}`);
        const data = await resp.json();
        if (data.count > 0) readerShowNewPill(data.count);
    } catch (e) { /* network hiccup; next tick retries */ }
}

function readerShowNewPill(n) {
    let pill = document.getElementById('reader-new-pill');
    if (!pill) {
        pill = document.createElement('button');
        pill.id = 'reader-new-pill';
        pill.className = 'reader-new-pill';
        pill.type = 'button';
        pill.addEventListener('click', () => reloadPreservingScroll());
        document.body.appendChild(pill);
    }
    pill.textContent = `${n} new — Load`;
    readerSyncDrawerViewport();
    announceStatus(`${n} new ${n === 1 ? 'article' : 'articles'} available`, 'polite');
}

// ── Reader keyset load-more ──────────────────────────────────────────────────
async function readerLoadMore(btn) {
    if (!btn || btn.classList.contains('is-loading')) return;
    const url = btn.getAttribute('href');
    if (!url) return;
    btn.classList.add('is-loading');
    const origText = btn.textContent;
    btn.textContent = 'Loading…';
    try {
        const resp = await fetch(url, {
            headers: { 'X-Requested-With': 'fetch' }
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const html = await resp.text();
        const list = document.querySelector('.reader-item-list');
        if (!list) { window.location = url; return; }

        const temp = document.createElement('template');
        temp.innerHTML = html.trim();
        const fragment = temp.content;
        const newEntries = fragment.querySelectorAll('.reader-entry');
        const loadMoreWrap = btn.closest('.reader-load-more-wrap');
        if (!newEntries.length) {
            const existingSummaries = list.querySelectorAll('.reader-entry summary');
            const lastSummary = existingSummaries.length
                ? existingSummaries[existingSummaries.length - 1]
                : null;
            removeElementRestoringFocus(loadMoreWrap, lastSummary);
            announceStatus('All articles loaded. No more items.', 'polite');
            return;
        }

        const firstNewSummary = newEntries[0].querySelector('summary');
        const loadedCount = newEntries.length;
        list.appendChild(fragment);

        // Keyset pagination next cursor from X-Next-Cursor response header
        const nextCur = resp.headers.get('X-Next-Cursor');
        if (nextCur) {
            btn.dataset.nextCursor = nextCur;
            const nextUrl = new URL(url, window.location.origin);
            nextUrl.searchParams.set('after', nextCur);
            btn.setAttribute('href', nextUrl.pathname + nextUrl.search);
            btn.classList.remove('is-loading');
            btn.textContent = origText;
            const active = document.activeElement;
            const hadFocus = active === btn || (loadMoreWrap && typeof loadMoreWrap.contains === 'function' && loadMoreWrap.contains(active));
            if (hadFocus && firstNewSummary && firstNewSummary.isConnected && typeof firstNewSummary.focus === 'function') {
                firstNewSummary.focus();
            }
            announceStatus(`Loaded ${loadedCount} more ${loadedCount === 1 ? 'article' : 'articles'}.`, 'polite');
        } else {
            removeElementRestoringFocus(loadMoreWrap, firstNewSummary);
            announceStatus(`Loaded ${loadedCount} more ${loadedCount === 1 ? 'article' : 'articles'}. All articles loaded.`, 'polite');
        }

        // Hydrate timestamps and trigger auto-read if active
        if (typeof formatLocalTimes === 'function') formatLocalTimes();
        if (readerAutoReadActive && typeof readerAutoReadScroll === 'function') {
            readerAutoReadScroll();
        }
    } catch (e) {
        btn.classList.remove('is-loading');
        btn.textContent = origText;
        // Fall back to normal full page navigation
        window.location = url;
    }
}

// ── Reader page init ─────────────────────────────────────────────────────────
(function () {
    if (!document.querySelector('.reader')) return;
    readerApplyDensity();
    readerApplyAutoRead();
    readerApplyFullText();
    readerApplyShortcuts();
    readerApplyFolderCollapses();
    readerSyncDrawerViewport();
    readerStartPolling();
    const raw = sessionStorage.getItem('feedecho-reader-undo');
    if (raw) {
        try {
            const undo = JSON.parse(raw);
            if (Array.isArray(undo.ids) && undo.ids.length) {
                readerUndoToast(undo.ids);
            } else {
                sessionStorage.removeItem('feedecho-reader-undo');
            }
        } catch (e) {
            sessionStorage.removeItem('feedecho-reader-undo');
        }
    }
})();

// ── Shared accessible <dialog> helper (confirm, prompt, typed-confirm) ────

function openDialog(options) {
    var dlg = document.getElementById('fe-dialog');
    var form = document.getElementById('fe-dialog-form');
    var titleEl = document.getElementById('fe-dialog-title');
    var msgEl = document.getElementById('fe-dialog-message');
    var inputWrap = document.getElementById('fe-dialog-input-wrap');
    var inputLabel = document.getElementById('fe-dialog-input-label');
    var inputEl = document.getElementById('fe-dialog-input');
    var helperEl = document.getElementById('fe-dialog-helper');
    var errorEl = document.getElementById('fe-dialog-error');
    var cancelBtn = document.getElementById('fe-dialog-cancel');
    var confirmBtn = document.getElementById('fe-dialog-confirm');

    if (!dlg || !form || !dlg.showModal) {
        return Promise.resolve(options.mode === 'prompt' ? null : false);
    }

    var mode = options.mode || 'confirm';
    var previousFocus = document.activeElement;
    var requiredText = options.requiredText || '';

    titleEl.textContent = options.title || 'Confirm action';
    msgEl.textContent = options.message || '';
    cancelBtn.textContent = options.cancelLabel || 'Cancel';
    confirmBtn.textContent = options.confirmLabel || 'Confirm';

    confirmBtn.classList.remove('btn-primary', 'btn-danger');
    confirmBtn.classList.add(options.danger ? 'btn-danger' : 'btn-primary');

    errorEl.textContent = '';
    errorEl.hidden = true;

    if (mode === 'prompt' || mode === 'typed-confirm') {
        inputWrap.hidden = false;
        inputLabel.textContent = options.label || '';
        inputEl.value = options.value || '';
        inputEl.placeholder = options.placeholder || '';
        if (options.helperText) {
            helperEl.textContent = options.helperText;
            helperEl.hidden = false;
        } else {
            helperEl.textContent = '';
            helperEl.hidden = true;
        }
        confirmBtn.disabled = mode === 'typed-confirm' && inputEl.value.trim() !== requiredText;
    } else {
        inputWrap.hidden = true;
        inputEl.value = '';
        helperEl.textContent = '';
        helperEl.hidden = true;
        confirmBtn.disabled = false;
    }

    return new Promise(function (resolve) {
        var settled = false;

        function cleanup() {
            form.removeEventListener('submit', onSubmit);
            cancelBtn.removeEventListener('click', onCancelClick);
            dlg.removeEventListener('cancel', onDialogCancel);
            dlg.removeEventListener('click', onBackdropClick);
            inputEl.removeEventListener('input', onInput);
        }

        function finish(result) {
            if (settled) return;
            settled = true;
            cleanup();
            if (dlg.open) dlg.close();
            if (previousFocus && typeof previousFocus.focus === 'function' && document.contains(previousFocus)) {
                previousFocus.focus();
            }
            resolve(result);
        }

        function onInput() {
            errorEl.textContent = '';
            errorEl.hidden = true;
            if (mode === 'typed-confirm') {
                confirmBtn.disabled = inputEl.value.trim() !== requiredText;
            }
        }

        function onSubmit(e) {
            e.preventDefault();
            if (mode === 'prompt') {
                var val = inputEl.value.trim();
                if (!val) {
                    errorEl.textContent = options.requiredMessage || 'This field cannot be empty.';
                    errorEl.hidden = false;
                    inputEl.focus();
                    return;
                }
                finish(val);
                return;
            }
            if (mode === 'typed-confirm') {
                if (inputEl.value.trim() !== requiredText) {
                    errorEl.textContent = options.helperText || ('Type ' + requiredText + ' to continue.');
                    errorEl.hidden = false;
                    inputEl.focus();
                    return;
                }
                finish(true);
                return;
            }
            finish(true);
        }

        function onCancelClick() {
            finish(mode === 'prompt' ? null : false);
        }

        function onDialogCancel(e) {
            e.preventDefault();
            finish(mode === 'prompt' ? null : false);
        }

        function onBackdropClick(e) {
            if (e.target !== dlg) return;
            var rect = dlg.getBoundingClientRect();
            var inside = (
                e.clientX >= rect.left && e.clientX <= rect.right &&
                e.clientY >= rect.top && e.clientY <= rect.bottom
            );
            if (!inside) {
                finish(mode === 'prompt' ? null : false);
            }
        }

        form.addEventListener('submit', onSubmit);
        cancelBtn.addEventListener('click', onCancelClick);
        dlg.addEventListener('cancel', onDialogCancel);
        dlg.addEventListener('click', onBackdropClick);
        inputEl.addEventListener('input', onInput);

        dlg.showModal();
        if (mode === 'prompt' || mode === 'typed-confirm') {
            inputEl.focus();
            if (mode === 'prompt' && inputEl.value) inputEl.select();
        } else {
            cancelBtn.focus();
        }
    });
}

function feConfirm(options) {
    return openDialog(Object.assign({ mode: 'confirm' }, options || {}));
}

function fePrompt(options) {
    return openDialog(Object.assign({ mode: 'prompt' }, options || {}));
}

function feTypedConfirm(options) {
    return openDialog(Object.assign({ mode: 'typed-confirm' }, options || {}));
}

function submitFormProgrammatically(form) {
    form.dataset.confirmBypass = '1';
    HTMLFormElement.prototype.submit.call(form);
}

// Declarative data-confirm delegation for POST forms across templates
document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || form.tagName !== 'FORM') return;
    if (form.classList.contains('queue-action-form')) return;
    if (form.dataset.confirmBypass === '1') {
        delete form.dataset.confirmBypass;
        return;
    }
    var submitter = e.submitter || null;
    var message = form.dataset.confirm || (submitter && submitter.dataset.confirm) || '';
    if (!message) return;

    e.preventDefault();
    var title = form.dataset.confirmTitle || (submitter && submitter.dataset.confirmTitle) || 'Confirm action';
    var confirmLabel = form.dataset.confirmLabel || (submitter && submitter.dataset.confirmLabel) || 'Confirm';
    var isDanger = (form.dataset.confirmDanger || (submitter && submitter.dataset.confirmDanger)) === '1';

    feConfirm({
        title: title,
        message: message,
        confirmLabel: confirmLabel,
        danger: isDanger,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
});

// Admin user deletion: require typing DELETE in the confirmation modal before
// submitting (server re-validates confirm_text === 'DELETE').
function adminConfirmDelete(form) {
    var email = (form.dataset.email || '').trim();
    feTypedConfirm({
        title: 'Delete user account?',
        message: 'Permanently delete ' + email + ' and ALL their data (feeds, echoes, destinations, post history)? This cannot be undone.',
        label: 'Type DELETE to confirm',
        requiredText: 'DELETE',
        helperText: 'Type DELETE in capitals to enable deletion.',
        placeholder: 'DELETE',
        confirmLabel: 'Delete user',
        danger: true,
    }).then(function (ok) {
        if (!ok) return;
        var input = form.querySelector('[name="confirm_text"]');
        if (input) input.value = 'DELETE';
        submitFormProgrammatically(form);
    });
    return false;
}

// The admin action forms below all follow the same safety pattern as
// adminConfirmDelete: the user's email (attacker-controlled at registration
// time) travels through a data-* attribute, which Jinja autoescapes into a
// safe HTML attribute value. We read it here with .dataset and pass plain
// text to the shared <dialog> helper via textContent, so it is never
// re-parsed as HTML or JS.

function adminConfirmSuspend(form) {
    var email = (form.dataset.email || '').trim();
    feConfirm({
        title: 'Suspend user?',
        message: 'Suspend ' + email + '? Their feeds stop posting until unsuspended.',
        confirmLabel: 'Suspend',
        danger: true,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
    return false;
}

function adminConfirmRemoveAdmin(form) {
    var email = (form.dataset.email || '').trim();
    feConfirm({
        title: 'Remove admin access?',
        message: 'Remove admin access from ' + email + '?',
        confirmLabel: 'Remove admin',
        danger: true,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
    return false;
}

function adminConfirmMakeAdmin(form) {
    var email = (form.dataset.email || '').trim();
    feConfirm({
        title: 'Make user an admin?',
        message: 'Make ' + email + ' an admin? They gain full operator access, including user and invite management.',
        confirmLabel: 'Make admin',
        danger: false,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
    return false;
}

function adminConfirmSetPlan(form) {
    var email = (form.dataset.email || '').trim();
    var plan = (form.plan || {}).value || '';
    feConfirm({
        title: 'Change user plan?',
        message: 'Set plan for ' + email + ' to ' + plan + '? This changes their access and billing.',
        confirmLabel: 'Set plan',
        danger: false,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
    return false;
}

function adminConfirmExtendTrial(form) {
    var email = (form.dataset.email || '').trim();
    var days = (form.days || {}).value || '';
    feConfirm({
        title: 'Extend trial?',
        message: 'Extend ' + email + '\'s trial by ' + days + ' day(s)?',
        confirmLabel: 'Extend trial',
        danger: false,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
    return false;
}

// Folder rename/delete dialogs follow the same pattern: the folder name
// (free text the owner chose) comes in via data-folder-name rather than
// being interpolated straight into an inline JS string.

let _folderRenameTargetForm = null;

function folderConfirmRename(form) {
    var name = (form.dataset.folderName || '').trim();
    fePrompt({
        title: 'Rename folder',
        message: 'Enter a new name for this folder.',
        label: 'Folder name',
        value: name,
        placeholder: 'Folder name',
        confirmLabel: 'Save',
        requiredMessage: 'Please enter a folder name.',
    }).then(function (n) {
        if (!n) return;
        form.name.value = n;
        submitFormProgrammatically(form);
    });
    return false;
}

function folderConfirmDelete(form) {
    var name = (form.dataset.folderName || '').trim();
    feConfirm({
        title: 'Delete folder \'' + name + '\'?',
        message: 'Feeds inside this folder will become uncategorized. Your subscriptions and history stay intact.',
        confirmLabel: 'Delete folder',
        danger: true,
    }).then(function (ok) {
        if (ok) submitFormProgrammatically(form);
    });
    return false;
}

// ── Reader Manage Feeds & Folders Modal ────────────────────────────────────
let _readerManageDirty = false;

async function readerOpenManageModal(focusFolderId = null, trigger = null) {
    const dlg = document.getElementById('reader-manage-dialog');
    if (!dlg) return;
    _readerManageDirty = false;
    const focusBanner = document.getElementById('reader-manage-focus-banner');
    dlg.querySelectorAll('.reader-manage-folder-list .folder-list-item.is-focused').forEach((el) => {
        el.classList.remove('is-focused');
    });
    if (focusBanner) {
        focusBanner.textContent = '';
        focusBanner.hidden = true;
    }
    const targetFolderStr = (focusFolderId !== null && focusFolderId !== undefined && String(focusFolderId) !== '')
        ? String(focusFolderId)
        : '';
    if (targetFolderStr) {
        const targetLi = dlg.querySelector(`.reader-manage-folder-list .folder-list-item[data-folder-id="${CSS.escape(targetFolderStr)}"]`);
        if (targetLi) {
            targetLi.classList.add('is-focused');
            const targetName = targetLi.dataset.folderName || targetLi.textContent.trim();
            if (focusBanner) {
                focusBanner.textContent = `Assign feeds to "${targetName}" by choosing it from any feed dropdown below.`;
                focusBanner.hidden = false;
            }
        }
    }
    openModalDialog(dlg, trigger);
    const container = document.getElementById('reader-manage-feeds-body');
    if (!container) return;
    container.innerHTML = '<p class="hint mb-0">Loading feeds&hellip;</p>';
    try {
        const resp = await fetch('/api/reader/manage-feeds');
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !Array.isArray(data.feeds)) {
            container.innerHTML = '';
            const errP = document.createElement('p');
            errP.className = 'hint';
            errP.style.marginBottom = '0';
            errP.textContent = getActionErrorMessage(resp, data, 'Could not load feeds.');
            container.appendChild(errP);
            return;
        }
        container.innerHTML = '';
        if (!data.feeds.length) {
            container.innerHTML = '<p class="hint mb-0">No feeds yet. <a href="/feeds">Add a feed on the Feeds page</a> to start reading.</p>';
            return;
        }
        const folders = Array.isArray(data.folders) ? data.folders : [];
        if (targetFolderStr && focusBanner && focusBanner.hidden) {
            const matched = folders.find((fol) => String(fol.id) === targetFolderStr);
            if (matched) {
                focusBanner.textContent = `Assign feeds to "${matched.name}" by choosing it from any feed dropdown below.`;
                focusBanner.hidden = false;
            }
        }
        const ul = document.createElement('ul');
        ul.className = 'reader-manage-feed-list';
        let firstSelect = null;
        data.feeds.forEach((f) => {
            const li = document.createElement('li');
            li.className = 'reader-manage-feed-item';
            li.dataset.feedId = String(f.id);

            const label = document.createElement('label');
            label.className = 'reader-manage-feed-toggle';
            const cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.checked = Boolean(f.read_enabled);
            cb.addEventListener('change', () => readerModalToggleFeed(f.id, cb));
            const nameSpan = document.createElement('span');
            nameSpan.className = 'reader-manage-feed-name';
            nameSpan.title = f.url || '';
            nameSpan.textContent = f.name || '';
            label.appendChild(cb);
            label.appendChild(nameSpan);

            const sel = document.createElement('select');
            sel.className = 'reader-manage-folder-select';
            sel.setAttribute('aria-label', `Folder for ${f.name || ''}`);
            const noneOpt = document.createElement('option');
            noneOpt.value = '';
            noneOpt.textContent = '(No folder)';
            sel.appendChild(noneOpt);
            folders.forEach((fol) => {
                const opt = document.createElement('option');
                opt.value = String(fol.id);
                opt.textContent = fol.name || '';
                if (f.folder_id === fol.id) opt.selected = true;
                sel.appendChild(opt);
            });
            sel.addEventListener('change', () => readerModalChangeFolder(f.id, sel));
            if (!firstSelect) firstSelect = sel;

            li.appendChild(label);
            li.appendChild(sel);
            ul.appendChild(li);
        });
        container.appendChild(ul);
        if (targetFolderStr && firstSelect) {
            firstSelect.focus();
        }
    } catch (e) {
        container.innerHTML = '';
        const errP = document.createElement('p');
        errP.className = 'hint';
        errP.style.marginBottom = '0';
        errP.textContent = 'Request failed: ' + e.message;
        container.appendChild(errP);
    }
}

function readerCloseManageModal() {
    const dlg = document.getElementById('reader-manage-dialog');
    if (dlg && dlg.open) dlg.close();
}

async function readerModalToggleFeed(feedId, checkbox) {
    if (!checkbox || checkbox.disabled) return;
    checkbox.disabled = true;
    try {
        const resp = await fetch(`/api/feeds/${feedId}/reader-toggle`, { method: 'POST' });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !data.success) {
            checkbox.checked = !checkbox.checked;
            showStatus(checkbox.closest('.reader-manage-feed-item') || checkbox, getActionErrorMessage(resp, data, 'Failed to update reading setting'), 'error');
            return;
        }
        checkbox.checked = Boolean(data.read_enabled);
        _readerManageDirty = true;
    } catch (e) {
        checkbox.checked = !checkbox.checked;
        showStatus(checkbox.closest('.reader-manage-feed-item') || checkbox, 'Request failed: ' + e.message, 'error');
    } finally {
        checkbox.disabled = false;
    }
}

async function readerModalChangeFolder(feedId, selectEl) {
    if (!selectEl || selectEl.disabled) return;
    selectEl.disabled = true;
    const body = new URLSearchParams();
    body.set('folder_id', selectEl.value || '');
    try {
        const resp = await fetch(`/api/feeds/${feedId}/folder`, { method: 'POST', body });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !data.success) {
            showStatus(selectEl, getActionErrorMessage(resp, data, 'Failed to move feed'), 'error');
            return;
        }
        _readerManageDirty = true;
    } catch (e) {
        showStatus(selectEl, 'Request failed: ' + e.message, 'error');
    } finally {
        selectEl.disabled = false;
    }
}

(function initReaderManageModal() {
    const dlg = document.getElementById('reader-manage-dialog');
    if (!dlg) return;
    dlg.addEventListener('close', () => {
        if (_readerManageDirty) {
            _readerManageDirty = false;
            reloadPreservingScroll();
        }
    });
    const params = new URLSearchParams(window.location.search);
    if (params.get('manage') === '1') {
        readerOpenManageModal();
        if (window.history && history.replaceState) {
            params.delete('manage');
            const qs = params.toString();
            history.replaceState(null, '', window.location.pathname + (qs ? '?' + qs : '') + window.location.hash);
        }
    }
})();

// ── Reader Muted Phrases Modal ─────────────────────────────────────────────
let _readerMutesDirty = false;

function readerSyncMutesCountBadge(count) {
    const badge = document.getElementById('reader-mutes-count');
    if (!badge) return;
    if (count > 0) {
        badge.textContent = `(${count})`;
        badge.hidden = false;
    } else {
        badge.textContent = '';
        badge.hidden = true;
    }
}

async function readerOpenMutesModal(trigger = null) {
    const dlg = document.getElementById('reader-mutes-dialog');
    if (!dlg) return;
    _readerMutesDirty = false;
    const form = document.getElementById('reader-mutes-add-form');
    if (form) form.reset();
    _readerShowDialogError(document.getElementById('reader-mutes-error'), '');
    openModalDialog(dlg, trigger);
    await readerRefreshMutesList();
    document.getElementById('reader-mutes-phrase-input')?.focus();
}

function readerCloseMutesModal() {
    const dlg = document.getElementById('reader-mutes-dialog');
    if (dlg && dlg.open) dlg.close();
}

async function readerRefreshMutesList() {
    const container = document.getElementById('reader-mutes-list-body');
    const scopeSelect = document.getElementById('reader-mutes-scope-select');
    if (!container) return;
    container.innerHTML = '<p class="hint mb-0">Loading muted phrases&hellip;</p>';
    try {
        const resp = await fetch('/api/reader/mutes', {
            headers: { 'Accept': 'application/json' },
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data || !Array.isArray(data.mutes)) {
            container.innerHTML = '';
            const errP = document.createElement('p');
            errP.className = 'hint mb-0';
            errP.textContent = getActionErrorMessage(resp, data, 'Could not load muted phrases.');
            container.appendChild(errP);
            return;
        }

        if (scopeSelect && Array.isArray(data.read_feeds)) {
            const prev = scopeSelect.value || 'all';
            scopeSelect.innerHTML = '';
            const allOpt = document.createElement('option');
            allOpt.value = 'all';
            allOpt.textContent = 'All read-enabled feeds';
            scopeSelect.appendChild(allOpt);
            data.read_feeds.forEach((f) => {
                const opt = document.createElement('option');
                opt.value = `feed:${f.id}`;
                opt.textContent = f.name || '';
                scopeSelect.appendChild(opt);
            });
            if (Array.from(scopeSelect.options).some((o) => o.value === prev)) {
                scopeSelect.value = prev;
            }
        }

        readerSyncMutesCountBadge(data.mutes.length);
        container.innerHTML = '';
        if (!data.mutes.length) {
            const emptyP = document.createElement('p');
            emptyP.className = 'hint mb-0';
            emptyP.textContent = 'No muted phrases yet. Add one above or mute a phrase from any article.';
            container.appendChild(emptyP);
            return;
        }

        const ul = document.createElement('ul');
        ul.className = 'reader-mutes-list';
        data.mutes.forEach((entry) => {
            const li = document.createElement('li');
            li.className = 'reader-mutes-item';
            li.dataset.phrase = entry.phrase;

            const info = document.createElement('div');
            info.className = 'reader-mutes-info';

            const phraseEl = document.createElement('span');
            phraseEl.className = 'reader-mutes-phrase';
            phraseEl.textContent = entry.phrase;
            info.appendChild(phraseEl);

            const chips = document.createElement('div');
            chips.className = 'reader-mutes-feed-chips';
            const feedsList = Array.isArray(entry.feeds) ? entry.feeds : [];
            feedsList.forEach((feed) => {
                const chip = document.createElement('span');
                chip.className = 'reader-mutes-feed-chip';
                const nameSpan = document.createElement('span');
                nameSpan.textContent = feed.name || '';
                chip.appendChild(nameSpan);

                if (feedsList.length > 1) {
                    const rmBtn = document.createElement('button');
                    rmBtn.type = 'button';
                    rmBtn.className = 'reader-mutes-chip-remove';
                    rmBtn.textContent = '×';
                    rmBtn.title = `Unmute "${entry.phrase}" from ${feed.name}`;
                    rmBtn.setAttribute('aria-label', `Unmute ${entry.phrase} from ${feed.name}`);
                    rmBtn.addEventListener('click', () => readerUnmuteFromDialog(entry.phrase, [feed.id], rmBtn));
                    chip.appendChild(rmBtn);
                }
                chips.appendChild(chip);
            });
            info.appendChild(chips);

            const unmuteBtn = document.createElement('button');
            unmuteBtn.type = 'button';
            unmuteBtn.className = 'btn-sm reader-mutes-unmute-btn';
            unmuteBtn.textContent = feedsList.length > 1 ? 'Unmute all' : 'Unmute';
            unmuteBtn.setAttribute('aria-label', `Unmute ${entry.phrase}`);
            unmuteBtn.addEventListener('click', () => readerUnmuteFromDialog(entry.phrase, entry.feed_ids || [], unmuteBtn));

            li.appendChild(info);
            li.appendChild(unmuteBtn);
            ul.appendChild(li);
        });
        container.appendChild(ul);
    } catch (e) {
        container.innerHTML = '';
        const errP = document.createElement('p');
        errP.className = 'hint mb-0';
        errP.textContent = 'Request failed: ' + e.message;
        container.appendChild(errP);
    }
}

async function readerSubmitAddMutePhrase(form) {
    const btn = document.getElementById('reader-mutes-add-btn');
    const errBox = document.getElementById('reader-mutes-error');
    const phraseInput = document.getElementById('reader-mutes-phrase-input');
    const scopeSelect = document.getElementById('reader-mutes-scope-select');
    if (isButtonBusy(btn)) return false;

    const phrase = (phraseInput?.value || '').trim();
    const rawScope = scopeSelect?.value || 'all';
    _readerShowDialogError(errBox, '');

    if (!phrase || phrase.length > 60) {
        _readerShowDialogError(errBox, 'Phrase must be between 1 and 60 characters');
        return false;
    }
    if (phrase.includes(',')) {
        _readerShowDialogError(errBox, 'Phrase cannot contain commas');
        return false;
    }

    const params = new URLSearchParams({ phrase });
    if (rawScope.startsWith('feed:')) {
        params.set('scope', 'feed');
        params.set('feed_id', rawScope.slice(5));
    } else {
        params.set('scope', 'all');
    }

    await withBusy(btn, async () => {
        try {
            const resp = await fetch('/api/reader/mutes', {
                method: 'POST',
                headers: { 'Accept': 'application/json' },
                body: params,
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok) {
                _readerShowDialogError(errBox, readerExtractErrorDetail(data, 'Failed to mute phrase'));
                return;
            }
            if (phraseInput) phraseInput.value = '';
            _readerMutesDirty = true;
            await readerRefreshMutesList();
            announceStatus(`Muted "${phrase}".`, 'polite');
        } catch (e) {
            _readerShowDialogError(errBox, 'Request failed: ' + e.message);
        }
    }, { label: 'Muting...' });
    return false;
}

async function readerUnmuteFromDialog(phrase, feedIds, btn) {
    if (!phrase || !Array.isArray(feedIds) || !feedIds.length) return;
    const errBox = document.getElementById('reader-mutes-error');
    _readerShowDialogError(errBox, '');
    if (btn) btn.disabled = true;
    try {
        const resp = await fetch('/api/reader/unmute', {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({
                phrase,
                feed_ids: feedIds.join(','),
            }),
        });
        const data = await parseActionResponse(resp);
        if (!resp.ok) {
            _readerShowDialogError(errBox, readerExtractErrorDetail(data, 'Failed to unmute phrase'));
            return;
        }
        _readerMutesDirty = true;
        await readerRefreshMutesList();
        announceStatus(`Unmuted "${phrase}".`, 'polite');
    } catch (e) {
        _readerShowDialogError(errBox, 'Request failed: ' + e.message);
    } finally {
        if (btn) btn.disabled = false;
    }
}

(function initReaderMutesModal() {
    const dlg = document.getElementById('reader-mutes-dialog');
    if (!dlg) return;
    dlg.addEventListener('close', () => {
        if (_readerMutesDirty) {
            _readerMutesDirty = false;
            reloadPreservingScroll();
        }
    });
})();

// ── Feed discovery (F4): resolve a pasted site URL to its feed URL ─────────

function discoverFeed(btn) {
    if (btn && isButtonBusy(btn)) return Promise.resolve();
    var form = document.querySelector('form[action="/api/feeds"]');
    if (!form) return Promise.resolve();
    var urlInput = document.getElementById('feed-url');
    var nameInput = document.getElementById('feed-name');
    var statusEl = document.getElementById('feed-discover-status');
    var raw = (urlInput.value || '').trim();
    if (!raw) {
        if (statusEl) { statusEl.hidden = false; statusEl.textContent = 'Paste a page or feed URL first.'; }
        return Promise.resolve();
    }
    var runDiscover = function () {
        return fetch('/api/feeds/discover?url=' + encodeURIComponent(raw))
            .then(function (r) { return r.ok ? r.json() : r.json().then(function (b) { throw new Error(b.detail || 'Discovery failed'); }); })
            .then(function (data) {
                if (!data.found || !data.url) {
                    if (statusEl) { statusEl.hidden = false; statusEl.textContent = 'No feed link found — using the URL as-is.'; }
                    return;
                }
                urlInput.value = data.url;
                // Fill the name only when the user left it empty (or it came from
                // the ?name= deep link, which seeded it from the page title).
                if (nameInput && !nameInput.value.trim() && data.title) nameInput.value = data.title;
                if (statusEl) { statusEl.hidden = false; statusEl.textContent = 'Found feed: ' + data.url; }
            })
            .catch(function (e) {
                // Degrade to a no-op: the pasted URL stays prefilled as-is.
                if (statusEl) { statusEl.hidden = false; statusEl.textContent = 'Could not discover a feed — using the URL as-is.'; }
            });
    };
    return btn ? withBusy(btn, runDiscover, { preserveLabel: true }) : runDiscover();
}

// ?add=&name= deep-link bootstrap (bookmarklet): the template seeds the form
// inputs plus the data-add-url/data-add-name attributes; here we resolve the
// pasted page URL to its feed and pull the title in as the name.
document.addEventListener('DOMContentLoaded', function () {
    var form = document.querySelector('form[action="/api/feeds"]');
    if (!form) return;
    var addUrl = form.dataset.addUrl || '';
    var addName = form.dataset.addName || '';
    if (!addUrl) return;
    var nameInput = document.getElementById('feed-name');
    if (addName && nameInput && !nameInput.value.trim()) nameInput.value = addName;
    discoverFeed(null);
});

// ── Mobile navigation menu (native Popover API with graceful fallback) ───────
(function initMobileNavMenu() {
    var toggle = document.getElementById('nav-menu-toggle');
    var panel = document.getElementById('nav-links-panel');
    if (!toggle || !panel) return;

    var navbar = toggle.closest('.navbar');
    var accountMenu = navbar ? navbar.querySelector('.nav-account-menu') : null;
    var hasPopover = typeof HTMLElement !== 'undefined' && Object.prototype.hasOwnProperty.call(HTMLElement.prototype, 'popover');
    var mq = typeof window.matchMedia === 'function' ? window.matchMedia('(max-width: 640px)') : null;

    function isMobile() {
        return mq ? mq.matches : window.innerWidth <= 640;
    }

    function updatePanelOffset() {
        if (!navbar) return;
        var rect = navbar.getBoundingClientRect();
        panel.style.setProperty('--nav-menu-top', Math.max(0, Math.round(rect.bottom)) + 'px');
    }

    function closeAccountMenu() {
        if (accountMenu && accountMenu.open) accountMenu.open = false;
    }

    function closeNavMenu() {
        if (hasPopover) {
            if (panel.matches(':popover-open')) {
                try { panel.hidePopover(); } catch (e) {}
            }
        } else if (panel.classList.contains('is-open')) {
            panel.classList.remove('is-open');
            toggle.setAttribute('aria-expanded', 'false');
        }
    }

    function syncNavMode() {
        if (isMobile()) {
            if (hasPopover) {
                if (!panel.hasAttribute('popover')) panel.setAttribute('popover', 'auto');
            } else {
                panel.removeAttribute('popover');
            }
            updatePanelOffset();
        } else {
            if (hasPopover && panel.matches(':popover-open')) {
                try { panel.hidePopover(); } catch (e) {}
            }
            panel.removeAttribute('popover');
            panel.classList.remove('is-open');
            toggle.setAttribute('aria-expanded', 'false');
        }
    }

    if (hasPopover) {
        panel.addEventListener('beforetoggle', function (e) {
            if (e.newState === 'open') {
                updatePanelOffset();
                closeAccountMenu();
            }
        });
        panel.addEventListener('toggle', function (e) {
            var isOpen = e.newState === 'open';
            toggle.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
        });
    } else {
        panel.removeAttribute('popover');
        toggle.addEventListener('click', function () {
            if (!isMobile()) return;
            var opening = !panel.classList.contains('is-open');
            if (opening) {
                updatePanelOffset();
                closeAccountMenu();
            }
            panel.classList.toggle('is-open', opening);
            toggle.setAttribute('aria-expanded', opening ? 'true' : 'false');
        });
        document.addEventListener('click', function (e) {
            if (!panel.classList.contains('is-open')) return;
            if (navbar && navbar.contains(e.target)) return;
            closeNavMenu();
        });
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && panel.classList.contains('is-open')) {
                closeNavMenu();
                toggle.focus();
            }
        });
    }

    if (accountMenu) {
        accountMenu.addEventListener('toggle', function () {
            if (accountMenu.open) closeNavMenu();
        });
    }

    if (mq && typeof mq.addEventListener === 'function') {
        mq.addEventListener('change', syncNavMode);
    } else {
        window.addEventListener('resize', syncNavMode, { passive: true });
    }
    syncNavMode();
})();

/* ---------- Inline OPML Preview & Selective Feed Picker (/feeds) ---------- */
(function () {
    const state = {
        filename: '',
        feeds: [],
        counts: { ready: 0, duplicate: 0, invalid: 0 },
        quota: null,
        selected: new Set(),
        filter: 'all',
        health: {},
        busy: false,
    };

    function el(id) {
        return document.getElementById(id);
    }

    function setError(message) {
        const box = el('opml-drawer-error');
        if (!box) return;
        if (message) {
            box.textContent = message;
            box.hidden = false;
        } else {
            box.textContent = '';
            box.hidden = true;
        }
    }

    function showStep(step) {
        const upload = el('opml-upload-step');
        const preview = el('opml-preview-step');
        const summary = el('opml-summary-step');
        const pill = el('opml-drawer-file-pill');
        const resetBtn = el('opml-reset-btn');
        if (upload) upload.hidden = step !== 'upload';
        if (preview) preview.hidden = step !== 'preview';
        if (summary) summary.hidden = step !== 'summary';
        if (pill) pill.hidden = step !== 'preview';
        if (resetBtn) resetBtn.hidden = step !== 'preview';
    }

    function getRemainingSlots() {
        if (!state.quota || state.quota.unlimited || state.quota.remaining_slots === null || state.quota.remaining_slots === undefined) {
            return null;
        }
        return Math.max(0, Number(state.quota.remaining_slots));
    }

    function updateQuotaBar() {
        const bar = el('opml-quota-bar');
        const text = el('opml-quota-text');
        const upgradeLink = el('opml-upgrade-link');
        if (!bar || !text) return;

        const remaining = getRemainingSlots();
        const readyCount = state.counts.ready || 0;
        if (remaining === null || (readyCount <= remaining && remaining > 0)) {
            bar.hidden = true;
            return;
        }

        const planName = (state.quota && state.quota.plan) ? state.quota.plan : 'plan';
        const selectedCount = state.selected.size;
        const maxFeeds = (state.quota && state.quota.max_feeds) ? state.quota.max_feeds : remaining;
        const currentFeeds = (state.quota && state.quota.current_feeds) ? state.quota.current_feeds : 0;
        const overflow = Math.max(0, readyCount - remaining);

        let summaryText = '';
        if (remaining === 0) {
            summaryText = `0 of ${maxFeeds} ${planName} feed slots remaining (${currentFeeds} in use) · ${readyCount} ${readyCount === 1 ? 'feed requires' : 'feeds require'} an upgrade`;
        } else if (currentFeeds === 0) {
            summaryText = `${selectedCount} of ${remaining} ${planName} feed slots selected · ${overflow} remaining ${overflow === 1 ? 'feed requires' : 'feeds require'} an upgrade`;
        } else {
            summaryText = `${selectedCount} of ${remaining} remaining ${planName} feed slots selected (${maxFeeds} max) · ${overflow} remaining ${overflow === 1 ? 'feed requires' : 'feeds require'} an upgrade`;
        }
        text.textContent = summaryText;
        if (upgradeLink && state.quota && state.quota.upgrade_url) {
            upgradeLink.href = state.quota.upgrade_url;
        }
        bar.hidden = false;
    }

    function updateCommitButton() {
        const btn = el('opml-commit-btn');
        const healthBtn = el('opml-health-btn');
        const count = state.selected.size;
        if (btn) {
            btn.disabled = state.busy || count === 0;
            btn.textContent = count === 1 ? 'Import 1 selected feed' : `Import ${count} selected feeds`;
        }
        if (healthBtn) {
            healthBtn.disabled = state.busy || count === 0;
        }
    }

    function updateFilterTabs() {
        const countAll = el('opml-count-all');
        const countReady = el('opml-count-ready');
        const countDup = el('opml-count-duplicate');
        const countInv = el('opml-count-invalid');
        if (countAll) countAll.textContent = String(state.feeds.length);
        if (countReady) countReady.textContent = String(state.counts.ready || 0);
        if (countDup) countDup.textContent = String(state.counts.duplicate || 0);
        if (countInv) countInv.textContent = String(state.counts.invalid || 0);

        const tabs = document.querySelectorAll('#opml-filter-tabs .opml-filter-tab');
        tabs.forEach(function (tab) {
            const active = tab.dataset.filter === state.filter;
            tab.classList.toggle('is-active', active);
            tab.setAttribute('aria-selected', active ? 'true' : 'false');
        });
    }

    function createStatusBadge(feed) {
        const badge = document.createElement('span');
        badge.className = 'badge';
        const health = state.health[feed.url];
        if (feed.status === 'ready') {
            if (health && health.ok === true) {
                badge.classList.add('badge-success');
                badge.textContent = 'Healthy';
            } else if (health && health.ok === false) {
                badge.classList.add('badge-warning');
                badge.textContent = 'Unreachable';
            } else {
                badge.classList.add('badge-success');
                badge.textContent = 'Ready';
            }
        } else if (feed.status === 'duplicate') {
            badge.classList.add('badge-muted');
            badge.textContent = 'Duplicate';
        } else {
            badge.classList.add('badge-danger');
            badge.textContent = 'Invalid';
        }
        return badge;
    }

    function renderPreviewTable() {
        const tbody = el('opml-preview-tbody');
        if (!tbody) return;
        tbody.textContent = '';

        const remaining = getRemainingSlots();
        const atQuota = remaining !== null && state.selected.size >= remaining;

        const filtered = state.feeds.filter(function (f) {
            if (state.filter === 'all') return true;
            return f.status === state.filter;
        });

        if (filtered.length === 0) {
            const tr = document.createElement('tr');
            tr.className = 'opml-empty-row';
            const td = document.createElement('td');
            td.colSpan = 4;
            td.textContent = state.feeds.length === 0
                ? 'No feed subscriptions found in this OPML file.'
                : `No ${state.filter} feeds in this OPML file.`;
            tr.appendChild(td);
            tbody.appendChild(tr);
            updateQuotaBar();
            updateCommitButton();
            return;
        }

        filtered.forEach(function (feed) {
            const tr = document.createElement('tr');
            const isChecked = state.selected.has(feed.index);
            const isReady = feed.status === 'ready';
            const lockedByQuota = isReady && !isChecked && atQuota;
            const disabled = !isReady || lockedByQuota;

            if (lockedByQuota) {
                tr.classList.add('is-quota-locked');
            } else if (!isReady) {
                tr.classList.add('is-disabled-row');
            }

            // Checkbox cell
            const tdSel = document.createElement('td');
            tdSel.className = 'opml-col-select';
            const cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.className = 'opml-checkbox';
            cb.checked = isChecked;
            cb.disabled = disabled;
            cb.setAttribute(
                'aria-label',
                lockedByQuota ? `${feed.title} (disabled at quota)` : `Select ${feed.title}`
            );
            cb.addEventListener('change', function () {
                window.toggleOpmlFeed(feed.index, cb.checked);
            });
            tdSel.appendChild(cb);
            tr.appendChild(tdSel);

            // Feed cell
            const tdFeed = document.createElement('td');
            const titleEl = document.createElement('div');
            titleEl.className = 'opml-feed-title';
            titleEl.textContent = feed.title;
            titleEl.title = feed.url;
            tdFeed.appendChild(titleEl);

            const health = state.health[feed.url];
            if (health && health.ok === false && health.error) {
                const reasonEl = document.createElement('span');
                reasonEl.className = 'opml-feed-reason';
                reasonEl.textContent = `Health check failed: ${health.error}`;
                tdFeed.appendChild(reasonEl);
            } else if (feed.reason) {
                const reasonEl = document.createElement('span');
                reasonEl.className = feed.status === 'invalid' ? 'opml-feed-reason is-error' : 'opml-feed-meta';
                reasonEl.textContent = feed.reason;
                tdFeed.appendChild(reasonEl);
            }
            tr.appendChild(tdFeed);

            // Folder cell
            const tdFolder = document.createElement('td');
            tdFolder.className = 'opml-folder-cell';
            tdFolder.textContent = feed.folder || '—';
            tr.appendChild(tdFolder);

            // Status cell
            const tdStatus = document.createElement('td');
            tdStatus.className = 'opml-col-status';
            tdStatus.appendChild(createStatusBadge(feed));
            tr.appendChild(tdStatus);

            tbody.appendChild(tr);
        });

        updateQuotaBar();
        updateCommitButton();
    }

    function applyPreviewData(data) {
        state.filename = data.filename || 'OPML file';
        state.feeds = Array.isArray(data.feeds) ? data.feeds : [];
        state.counts = data.counts || { ready: 0, duplicate: 0, invalid: 0 };
        state.quota = data.quota || null;
        state.selected = new Set();
        state.filter = 'all';
        state.health = {};

        const remaining = getRemainingSlots();
        let selectedSoFar = 0;
        state.feeds.forEach(function (feed) {
            if (feed.status !== 'ready') return;
            if (remaining === null || selectedSoFar < remaining) {
                state.selected.add(feed.index);
                selectedSoFar += 1;
            }
        });

        const pill = el('opml-drawer-file-pill');
        if (pill) {
            const n = state.feeds.length;
            pill.textContent = `${state.filename} (${n} ${n === 1 ? 'feed' : 'feeds'})`;
        }

        setError('');
        showStep('preview');
        updateFilterTabs();
        renderPreviewTable();
    }

    async function runPreviewRequest(formData) {
        if (state.busy) return;
        state.busy = true;
        setError('');
        const pasteBtn = el('opml-paste-preview-btn');
        const originalText = pasteBtn ? pasteBtn.textContent : '';
        if (pasteBtn) {
            pasteBtn.disabled = true;
            pasteBtn.textContent = 'Parsing…';
        }
        try {
            const resp = await fetch('/api/feeds/opml/preview', {
                method: 'POST',
                body: formData,
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok || !data || !data.ok) {
                setError(getActionErrorMessage(resp, data, 'Could not parse OPML file.'));
                showStep('upload');
                return;
            }
            applyPreviewData(data);
        } catch (err) {
            setError('Failed to preview OPML: ' + (err && err.message ? err.message : 'Network error'));
            showStep('upload');
        } finally {
            state.busy = false;
            if (pasteBtn) {
                pasteBtn.disabled = false;
                pasteBtn.textContent = originalText;
            }
            updateCommitButton();
        }
    }

    function renderSummary(data) {
        const banner = el('opml-summary-banner');
        const tbody = el('opml-summary-tbody');
        const counts = data.counts || { imported: 0, duplicate: 0, invalid: 0, capped: 0 };

        if (banner) {
            banner.textContent = '';
            const span = document.createElement('span');
            const parts = [];
            parts.push(`${counts.imported} ${counts.imported === 1 ? 'feed' : 'feeds'} imported`);
            if (counts.duplicate) parts.push(`${counts.duplicate} duplicate`);
            if (counts.invalid) parts.push(`${counts.invalid} invalid`);
            if (counts.capped) parts.push(`${counts.capped} skipped by plan cap`);
            span.textContent = 'Import complete: ' + parts.join(', ') + '.';
            banner.appendChild(span);

            if (counts.capped > 0) {
                const link = document.createElement('a');
                link.href = (data.quota && data.quota.upgrade_url) ? data.quota.upgrade_url : '/settings';
                link.className = 'opml-upgrade-link';
                link.textContent = 'Upgrade plan';
                banner.appendChild(link);
            }
        }

        if (tbody) {
            tbody.textContent = '';
            const results = Array.isArray(data.results) ? data.results : [];
            results.forEach(function (item) {
                const tr = document.createElement('tr');

                const tdFeed = document.createElement('td');
                const titleEl = document.createElement('div');
                titleEl.className = 'opml-feed-title';
                titleEl.textContent = item.title || item.url;
                titleEl.title = item.url || '';
                tdFeed.appendChild(titleEl);
                if (item.reason) {
                    const reasonEl = document.createElement('span');
                    reasonEl.className = item.status === 'invalid' ? 'opml-feed-reason is-error' : 'opml-feed-meta';
                    reasonEl.textContent = item.reason;
                    tdFeed.appendChild(reasonEl);
                }
                tr.appendChild(tdFeed);

                const tdFolder = document.createElement('td');
                tdFolder.className = 'opml-folder-cell';
                tdFolder.textContent = item.folder || '—';
                tr.appendChild(tdFolder);

                const tdStatus = document.createElement('td');
                tdStatus.className = 'opml-col-status';
                const badge = document.createElement('span');
                badge.className = 'badge';
                if (item.status === 'imported') {
                    badge.classList.add('badge-success');
                    badge.textContent = 'Imported';
                } else if (item.status === 'duplicate') {
                    badge.classList.add('badge-muted');
                    badge.textContent = 'Duplicate';
                } else if (item.status === 'capped') {
                    badge.classList.add('badge-warning');
                    badge.textContent = 'Plan cap';
                } else {
                    badge.classList.add('badge-danger');
                    badge.textContent = 'Invalid';
                }
                tdStatus.appendChild(badge);
                tr.appendChild(tdStatus);

                tbody.appendChild(tr);
            });
        }

        setError('');
        showStep('summary');
    }

    window.openOpmlImportDrawer = function () {
        const drawer = el('opml-import-drawer');
        if (!drawer) return;
        const addDrawer = el('add-feed-drawer');
        if (addDrawer && addDrawer.open) {
            addDrawer.open = false;
        }
        drawer.hidden = false;
        if (state.feeds.length === 0) {
            showStep('upload');
        }
        drawer.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        const fileInput = el('opml-drawer-file');
        if (fileInput && !el('opml-upload-step').hidden) {
            setTimeout(function () { fileInput.focus(); }, 60);
        }
    };

    window.closeOpmlImportDrawer = function () {
        const drawer = el('opml-import-drawer');
        if (!drawer) return;
        drawer.hidden = true;
        setError('');
    };

    window.resetOpmlImportDrawer = function () {
        state.filename = '';
        state.feeds = [];
        state.counts = { ready: 0, duplicate: 0, invalid: 0 };
        state.quota = null;
        state.selected = new Set();
        state.filter = 'all';
        state.health = {};
        const fileInput = el('opml-drawer-file');
        if (fileInput) fileInput.value = '';
        const pasteInput = el('opml-drawer-paste');
        if (pasteInput) pasteInput.value = '';
        setError('');
        showStep('upload');
        if (fileInput) fileInput.focus();
    };

    window.previewOpmlFromFile = function (input) {
        if (!input || !input.files || !input.files.length) return;
        const fd = new FormData();
        fd.append('file', input.files[0]);
        runPreviewRequest(fd);
    };

    window.previewOpmlFromText = function () {
        const pasteInput = el('opml-drawer-paste');
        const text = pasteInput ? pasteInput.value : '';
        if (!text.trim()) {
            setError('Please paste OPML XML or choose a file to preview.');
            return;
        }
        const fd = new FormData();
        fd.append('opml', text);
        runPreviewRequest(fd);
    };

    window.setOpmlFilter = function (filter) {
        state.filter = filter || 'all';
        updateFilterTabs();
        renderPreviewTable();
    };

    window.toggleOpmlFeed = function (index, checked) {
        const remaining = getRemainingSlots();
        if (checked) {
            if (remaining !== null && state.selected.size >= remaining) {
                renderPreviewTable();
                return;
            }
            state.selected.add(index);
        } else {
            state.selected.delete(index);
        }
        renderPreviewTable();
    };

    window.checkOpmlFeedHealth = async function () {
        if (state.busy || state.selected.size === 0) return;
        const urls = [];
        state.feeds.forEach(function (feed) {
            if (state.selected.has(feed.index) && feed.status === 'ready') {
                urls.push(feed.url);
            }
        });
        if (!urls.length) return;

        const healthBtn = el('opml-health-btn');
        const origLabel = healthBtn ? healthBtn.textContent : 'Check feed health';
        state.busy = true;
        setError('');
        if (healthBtn) {
            healthBtn.disabled = true;
            healthBtn.textContent = 'Checking health…';
        }
        updateCommitButton();
        try {
            const resp = await fetch('/api/feeds/opml/health', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ urls: urls }),
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok || !data || !data.ok) {
                setError(getActionErrorMessage(resp, data, 'Feed health check failed.'));
                return;
            }
            const results = data.results || {};
            Object.keys(results).forEach(function (u) {
                state.health[u] = results[u];
            });
            renderPreviewTable();
        } catch (err) {
            setError('Feed health check failed: ' + (err && err.message ? err.message : 'Network error'));
        } finally {
            state.busy = false;
            if (healthBtn) {
                healthBtn.textContent = origLabel;
            }
            updateCommitButton();
        }
    };

    window.commitOpmlImport = async function () {
        if (state.busy || state.selected.size === 0) return;
        const selectedFeeds = [];
        state.feeds.forEach(function (feed) {
            if (state.selected.has(feed.index) && feed.status === 'ready') {
                selectedFeeds.push({
                    title: feed.title,
                    url: feed.url,
                    folder: feed.folder || '',
                });
            }
        });
        if (!selectedFeeds.length) {
            setError('Select at least one feed to import.');
            return;
        }

        const btn = el('opml-commit-btn');
        state.busy = true;
        setError('');
        if (btn) {
            btn.disabled = true;
            btn.textContent = 'Importing…';
        }
        try {
            const resp = await fetch('/api/feeds/opml/commit', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ feeds: selectedFeeds }),
            });
            const data = await parseActionResponse(resp);
            if (!resp.ok || !data || !data.ok) {
                setError(getActionErrorMessage(resp, data, 'Could not import selected feeds.'));
                return;
            }
            renderSummary(data);
        } catch (err) {
            setError('Import failed: ' + (err && err.message ? err.message : 'Network error'));
        } finally {
            state.busy = false;
            updateCommitButton();
        }
    };
})();

document.addEventListener('DOMContentLoaded', () => {
    const authError = document.querySelector('.auth-card [data-auth-error-summary]');
    if (!authError) return;
    const firstInvalid = document.querySelector('.auth-form [aria-invalid="true"]');
    if (firstInvalid && typeof firstInvalid.focus === 'function') {
        firstInvalid.focus();
    } else if (typeof authError.focus === 'function') {
        authError.focus();
    }
});

