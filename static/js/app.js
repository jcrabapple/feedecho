// FeedEcho — client-side interactions

// Store original row HTML for cancelEdit; avoids XSS from inline HTML serialization
const editState = new Map();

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

// Busy-state wrapper: disables the clicked button and swaps its label for the
// duration of the async action so double-clicks cannot fire duplicate POSTs.
// Passes `btn` to `fn` (e.g. `onclick="withBusy(this, (btn) => testDestinationAccount('mastodon', 3, btn))"`).
async function withBusy(btn, fn) {
    if (btn.disabled) return;
    const originalText = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Working...';
    try {
        await fn(btn);
    } finally {
        btn.disabled = false;
        btn.textContent = originalText;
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

async function generatePokeUrl(feedId, btn) {
    if (btn && btn.disabled) return;
    const input = document.getElementById(`poke-url-${feedId}`);
    const origText = btn ? btn.textContent : '';
    let succeeded = false;
    if (btn) {
        btn.disabled = true;
        btn.textContent = 'Working...';
    }
    try {
        const isRegen = input && input.value !== '';
        const body = new URLSearchParams();
        if (isRegen) body.set('regenerate', '1');
        const resp = await fetch(`/api/feeds/${feedId}/poke-token`, { method: 'POST', body });
        const data = await parseActionResponse(resp);
        if (!resp.ok || !data) {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to generate poke URL'), 'error');
            return;
        }
        if (data.success) {
            if (input) {
                input.value = data.poke_url;
                if (typeof input.select === 'function') input.select();
            }
            succeeded = true;
            showStatus(btn, 'Poke URL generated', 'success');
        } else {
            showStatus(btn, getActionErrorMessage(resp, data, 'Failed to generate poke URL'), 'error');
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = succeeded ? 'Regenerate' : origText;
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

    // Build chips for muted keywords
    const kwList = muteKeywords.split(',').map(s => s.trim()).filter(Boolean);
    let chipsHtml = '';
    if (kwList.length) {
        chipsHtml = `<div class="mute-chips" style="display:flex; flex-wrap:wrap; gap:0.4rem; margin-top:0.4rem;">` +
            kwList.map((kw) => `<span class="badge badge-muted mute-chip" style="display:inline-flex; align-items:center; gap:0.3rem;">` +
                `${escapeHTML(kw)} <button type="button" class="btn-chip-remove" data-mute-kw="${escapeHTML(kw)}" onclick="removeFeedMuteChip(${feedId}, this.dataset.muteKw, this)" style="background:none; border:none; padding:0; cursor:pointer; font-weight:bold; color:inherit;" aria-label="Remove ${escapeHTML(kw)}">&times;</button>` +
            `</span>`).join('') +
            `</div>`;
    }

    row.innerHTML = `<td colspan="6">
        <form method="post" action="/api/feeds/${feedId}/edit" class="echo-edit-form feed-edit-form" aria-label="Edit feed">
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
                <label>Folder
                    <select name="folder_id">
                        ${folderOptions}
                    </select>
                </label>
                <label class="form-full">Mute keywords (comma-separated)
                    <input type="text" id="feed-mute-input-${feedId}" name="mute_keywords" value="${escapeHTML(muteKeywords)}" placeholder="e.g. sponsored, press release">
                    ${chipsHtml}
                </label>
                <div class="form-full check-row">
                    <label>
                        <input type="checkbox" name="ai_alt_override" value="1" ${aiAltOverride ? 'checked' : ''}>
                        Prefer AI alt text over the feed&rsquo;s own
                    </label>
                    <span class="hint">When on, AI-generated alt text replaces the alt text this feed provides for its images. AI alt text must be enabled in Settings.</span>
                </div>
                <label class="form-full">Poke URL
                    <div class="poke-row" style="display:flex; gap:0.4rem; align-items:center;">
                        <input type="text" id="poke-url-${feedId}" readonly value="" placeholder="${hasPokeToken ? 'Token active (click Reveal)' : 'Not generated'}" style="flex:1;">
                        <button type="button" class="btn-sm" onclick="generatePokeUrl(${feedId}, this)">${hasPokeToken ? 'Reveal' : 'Generate'}</button>
                    </div>
                    <span class="hint">Share this secret URL with a publisher or automation to trigger an immediate fetch the moment new content goes live. Regenerating revokes the old URL.</span>
                </label>
            </div>
            <p class="hint">Changing the URL resets the last-seen cursor, so the next check re-initializes against the new feed without back-posting old items.</p>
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
        chip.remove();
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

function initHistoryPage() {
    const banner = document.getElementById('history-retry-banner');
    if (!banner) return;
    let msg = '';
    try {
        msg = sessionStorage.getItem('feedecho_history_retry_msg') || '';
        if (msg) sessionStorage.removeItem('feedecho_history_retry_msg');
    } catch (_) {}
    if (msg) {
        banner.textContent = msg;
        banner.hidden = false;
    }
}
initHistoryPage();

async function testAltText(btn) {
    const originalText = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Testing...';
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
    } finally {
        btn.disabled = false;
        btn.textContent = originalText;
    }
}

async function testSmtp(form, event) {
    if (event) event.preventDefault();
    const btn = form ? form.querySelector('button[type="submit"]') : null;
    if (!btn || btn.disabled) return;
    const emailInput = form.querySelector('input[name="test_email"]');
    const body = new URLSearchParams();
    body.set('test_email', emailInput ? emailInput.value.trim() : '');
    const originalText = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Testing...';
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
    } finally {
        btn.disabled = false;
        btn.textContent = originalText;
    }
}

async function giveUpPost(postedId, btn) {
    if (!confirm('Give up on this item? The feed will move past it and it will not be delivered.')) return;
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

function editEcho(echoId) {
    const row = document.getElementById(`echo-row-${echoId}`);
    if (!row) return;

    // Store original HTML to restore on cancel (in memory, not in DOM attribute)
    const originalHTML = row.innerHTML;
    editState.set(echoId, originalHTML);

    const feedId = row.dataset.feedId;
    const destType = row.dataset.destinationType;
    const destId = row.dataset.destinationId;
    const template = row.dataset.template;
    const visibility = row.dataset.visibility;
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

    // .trim(): an empty {% for %} still leaves newlines and indentation, which
    // are truthy, so every destination type was offered even with zero accounts
    // of that type. The create form guards with {% if accounts %} instead.
    const feedOpts = document.getElementById('feed-options').innerHTML.trim();
    const mastoOpts = document.getElementById('mastodon-options').innerHTML.trim();
    const emailOpts = document.getElementById('email-options').innerHTML.trim();
    const blueskyOpts = document.getElementById('bluesky-options').innerHTML.trim();
    const microblogOpts = document.getElementById('microblog-options').innerHTML.trim();
    const matrixOpts = document.getElementById('matrix-options').innerHTML.trim();
    const discordOpts = document.getElementById('discord-options').innerHTML.trim();
    const telegramOpts = document.getElementById('telegram-options').innerHTML.trim();
    const webhookOpts = document.getElementById('webhook-options').innerHTML.trim();
    const githubOpts = document.getElementById('github-options').innerHTML.trim();
    const tumblrOpts = (document.getElementById('tumblr-options')?.innerHTML || '').trim();

    const mastoStyle = destType === 'mastodon' ? '' : 'display:none';
    const emailStyle = destType === 'email' ? '' : 'display:none';
    const blueskyStyle = destType === 'bluesky' ? '' : 'display:none';
    const microblogStyle = destType === 'microblog' ? '' : 'display:none';
    const matrixStyle = destType === 'matrix' ? '' : 'display:none';
    const discordStyle = destType === 'discord' ? '' : 'display:none';
    const telegramStyle = destType === 'telegram' ? '' : 'display:none';
    const webhookStyle = destType === 'webhook' ? '' : 'display:none';
    const githubStyle = destType === 'github' ? '' : 'display:none';
    const tumblrStyle = destType === 'tumblr' ? '' : 'display:none';

    const hasAdvanced = Boolean(
        filterKeywords.trim() || contentWarning.trim() || Number(dripLimit) > 0
    );
    const varsScript = document.getElementById('template-vars-html');
    const pageVars = document.querySelector('.echo-form details.template-vars');
    const varsInner = varsScript
        ? varsScript.innerHTML.trim()
        : (pageVars ? pageVars.innerHTML : '<summary>Available template variables</summary>');
    const varChipsScript = document.getElementById('template-var-chips-html');
    const varChipsHtml = varChipsScript ? varChipsScript.innerHTML.trim() : '';

    row.innerHTML = `<td colspan="5">
        <form method="post" action="/api/echoes/${echoId}/edit" class="echo-edit-form" aria-label="Edit echo">
            <div class="form-section">
                <div class="form-section-title">1. Route</div>
                <div class="form-row">
                    <label>Feed
                        <select name="feed_id" required>${feedOpts}</select>
                    </label>
                    <label>Destination
                        <select name="destination_type" id="edit-dest-type-${echoId}" onchange="toggleEditDest(${echoId})">
                            ${mastoOpts ? '<option value="mastodon"' + (destType === 'mastodon' ? ' selected' : '') + '>Mastodon Account</option>' : ''}
                            ${emailOpts ? '<option value="email"' + (destType === 'email' ? ' selected' : '') + '>Email Address</option>' : ''}
                            ${blueskyOpts ? '<option value="bluesky"' + (destType === 'bluesky' ? ' selected' : '') + '>Bluesky Account</option>' : ''}
                            ${microblogOpts ? '<option value="microblog"' + (destType === 'microblog' ? ' selected' : '') + '>Micro.blog Blog</option>' : ''}
                            ${matrixOpts ? '<option value="matrix"' + (destType === 'matrix' ? ' selected' : '') + '>Matrix Room</option>' : ''}
                            ${discordOpts ? '<option value="discord"' + (destType === 'discord' ? ' selected' : '') + '>Discord Channel</option>' : ''}
                            ${telegramOpts ? '<option value="telegram"' + (destType === 'telegram' ? ' selected' : '') + '>Telegram Chat</option>' : ''}
                            ${webhookOpts ? '<option value="webhook"' + (destType === 'webhook' ? ' selected' : '') + '>Webhook</option>' : ''}
                            ${githubOpts ? '<option value="github"' + (destType === 'github' ? ' selected' : '') + '>GitHub Repository</option>' : ''}
                            ${tumblrOpts ? '<option value="tumblr"' + (destType === 'tumblr' ? ' selected' : '') + '>Tumblr Blog</option>' : ''}
                        </select>
                    </label>
                </div>
                <div class="dest-block" id="edit-mastodon-fields-${echoId}" style="${mastoStyle}">
                    <div class="form-row">
                        <label>Mastodon Account
                            <select name="account_id">${mastoOpts}</select>
                        </label>
                        <label>Visibility
                            <select name="visibility">
                                <option value="public"${visibility === 'public' ? ' selected' : ''}>Public</option>
                                <option value="unlisted"${visibility === 'unlisted' ? ' selected' : ''}>Unlisted</option>
                                <option value="private"${visibility === 'private' ? ' selected' : ''}>Private (followers only)</option>
                                <option value="direct"${visibility === 'direct' ? ' selected' : ''}>Direct</option>
                            </select>
                        </label>
                    </div>
                    <div class="check-field">
                        <input type="checkbox" id="edit-use-md-${echoId}" name="use_markdown" value="true"${useMarkdown ? ' checked' : ''} aria-describedby="edit-use-md-hint-${echoId}">
                        <label for="edit-use-md-${echoId}">Parse as Markdown</label>
                        <span class="hint" id="edit-use-md-hint-${echoId}">Send <code>content_type=text/markdown</code> (GoToSocial and Markdown-capable APIs).</span>
                    </div>
                </div>
                <div class="dest-block" id="edit-email-fields-${echoId}" style="${emailStyle}">
                    <div class="form-row">
                        <label>Email Address
                            <select name="email_account_id">${emailOpts}</select>
                        </label>
                    </div>
                    <div class="check-field">
                        <input type="checkbox" id="edit-email-html-${echoId}" name="render_html" value="true"${renderHtml ? ' checked' : ''} aria-describedby="edit-email-html-hint-${echoId}">
                        <label for="edit-email-html-${echoId}">Render body as HTML</label>
                        <span class="hint" id="edit-email-html-hint-${echoId}">Instant mode only. Digests stay text-only.</span>
                    </div>
                </div>
                <div class="dest-block" id="edit-bluesky-fields-${echoId}" style="${blueskyStyle}">
                    <div class="form-row">
                        <label>Bluesky Account
                            <select name="bluesky_account_id">${blueskyOpts}</select>
                        </label>
                    </div>
                </div>
                <div class="dest-block" id="edit-microblog-fields-${echoId}" style="${microblogStyle}">
                    <div class="form-row">
                        <label>Micro.blog Blog
                            <select name="microblog_account_id">${microblogOpts}</select>
                        </label>
                    </div>
                </div>
                <div class="dest-block" id="edit-matrix-fields-${echoId}" style="${matrixStyle}">
                    <div class="form-row">
                        <label>Matrix Room
                            <select name="matrix_account_id">${matrixOpts}</select>
                        </label>
                    </div>
                    <div class="check-field">
                        <input type="checkbox" id="edit-matrix-html-${echoId}" name="render_html" value="true"${renderHtml ? ' checked' : ''} aria-describedby="edit-matrix-html-hint-${echoId}">
                        <label for="edit-matrix-html-${echoId}">Render body as HTML</label>
                        <span class="hint" id="edit-matrix-html-hint-${echoId}">Send rendered output as formatted room body.</span>
                    </div>
                </div>
                <div class="dest-block" id="edit-discord-fields-${echoId}" style="${discordStyle}">
                    <div class="form-row">
                        <label>Discord Channel
                            <select name="discord_account_id">${discordOpts}</select>
                        </label>
                    </div>
                </div>
                <div class="dest-block" id="edit-telegram-fields-${echoId}" style="${telegramStyle}">
                    <div class="form-row">
                        <label>Telegram Chat
                            <select name="telegram_account_id">${telegramOpts}</select>
                        </label>
                    </div>
                </div>
                <div class="dest-block" id="edit-webhook-fields-${echoId}" style="${webhookStyle}">
                    <div class="form-row">
                        <label>Webhook
                            <select name="webhook_account_id">${webhookOpts}</select>
                        </label>
                    </div>
                </div>
                <div class="dest-block" id="edit-github-fields-${echoId}" style="${githubStyle}">
                    <div class="form-row">
                        <label>GitHub Repository
                            <select name="github_account_id">${githubOpts}</select>
                        </label>
                    </div>
                    <div class="form-row">
                        <div class="form-field">
                            <label for="edit-gh-path-${echoId}">File path template</label>
                            <input type="text" id="edit-gh-path-${echoId}" name="github_path" value="${escapeHTML(githubPath)}" placeholder="content/blog/{{ title | slug }}_{{ date_iso }}.md" aria-describedby="edit-gh-path-hint-${echoId}">
                            <span class="hint" id="edit-gh-path-hint-${echoId}">Repo-relative path rendered per item (paths containing <code>..</code> are rejected).</span>
                        </div>
                        <div class="form-field">
                            <label for="edit-gh-commit-${echoId}">Commit message template (optional)</label>
                            <input type="text" id="edit-gh-commit-${echoId}" name="github_commit" value="${escapeHTML(githubCommit)}" placeholder="Add {{ title }}">
                        </div>
                    </div>
                </div>
                <div class="dest-block" id="edit-tumblr-fields-${echoId}" style="${tumblrStyle}">
                    <div class="form-row">
                        <label>Tumblr Blog
                            <select name="tumblr_account_id">${tumblrOpts}</select>
                        </label>
                        <label>Post State
                            <select name="tumblr_state">
                                <option value="published"${tumblrState === 'published' ? ' selected' : ''}>Published</option>
                                <option value="draft"${tumblrState === 'draft' ? ' selected' : ''}>Draft</option>
                                <option value="queue"${tumblrState === 'queue' ? ' selected' : ''}>Queue</option>
                                <option value="private"${tumblrState === 'private' ? ' selected' : ''}>Private</option>
                            </select>
                        </label>
                    </div>
                    <div class="form-row">
                        <div class="form-field">
                            <label for="edit-tumblr-tags-${echoId}">Tags template (optional)</label>
                            <input type="text" id="edit-tumblr-tags-${echoId}" name="tumblr_tags" value="${escapeHTML(tumblrTags)}" placeholder="{{ tags | join(', ') }}">
                        </div>
                    </div>
                </div>
            </div>
            <div class="form-section">
                <div class="form-section-title">2. Post Template</div>
                <div class="form-row">
                    <div class="form-field">
                        <div class="template-field-head">
                            <label for="edit-template-${echoId}">Template</label>
                            <button type="button" class="btn-sm template-preview-btn" onclick="previewTemplate(this)">Preview</button>
                        </div>
                        ${varChipsHtml}
                        <textarea id="edit-template-${echoId}" name="template" rows="3" aria-describedby="edit-template-hint-${echoId}">${escapeHTML(template)}</textarea>
                        <span class="hint" id="edit-template-hint-${echoId}">Jinja2 template. Use Preview to render against latest items.</span>
                    </div>
                </div>
                <details class="template-vars">${varsInner}</details>
            </div>
            <div class="form-section">
                <div class="form-section-title">3. Delivery &amp; Options</div>
                <div class="form-row form-row--delivery" id="edit-digest-fields-${echoId}">
                    <div class="form-field">
                        <label for="edit-delivery-mode-${echoId}">Delivery mode</label>
                        <select id="edit-delivery-mode-${echoId}" name="delivery_mode" onchange="toggleEditDest(${echoId})" aria-describedby="edit-delivery-hint-${echoId}">
                            <option value="instant"${deliveryMode === 'instant' ? ' selected' : ''}>Instant (post each item as it arrives)</option>
                            <option value="digest"${deliveryMode === 'digest' ? ' selected' : ''}>Digest (batch items into one email, sent hourly)</option>
                            <option value="queue"${deliveryMode === 'queue' ? ' selected' : ''}>Auto-queue (schedule into the curation queue)</option>
                            <option value="review"${deliveryMode === 'review' ? ' selected' : ''}>Review (stage in the queue as a draft for approval)</option>
                        </select>
                        <span class="hint" id="edit-delivery-hint-${echoId}">Digest mode is available for Email destinations only.</span>
                    </div>
                </div>
                <div class="check-group">
                    <div class="check-field">
                        <input type="checkbox" id="edit-enabled-${echoId}" name="enabled" value="true"${enabled ? ' checked' : ''}>
                        <label for="edit-enabled-${echoId}">Enabled</label>
                    </div>
                    <div class="check-field" id="edit-attach-image-fields-${echoId}">
                        <input type="checkbox" id="edit-attach-img-${echoId}" name="attach_image" value="true"${attachImage ? ' checked' : ''} aria-describedby="edit-attach-img-hint-${echoId}">
                        <label for="edit-attach-img-${echoId}">Attach image</label>
                        <span class="hint" id="edit-attach-img-hint-${echoId}">Attach feed item images when supported by the destination.</span>
                    </div>
                </div>
                <details class="echo-advanced-options"${hasAdvanced ? ' open' : ''}>
                    <summary>Filters, content warning &amp; rate limits (optional)</summary>
                    <div class="form-row">
                        <div class="form-field form-field--wide">
                            <label for="edit-filter-kw-${echoId}">Keyword filter</label>
                            <input type="text" id="edit-filter-kw-${echoId}" name="filter_keywords" value="${escapeHTML(filterKeywords)}" placeholder="e.g. spoiler, tag:posse, author:jason" aria-describedby="edit-filter-kw-hint-${echoId}">
                            <span class="hint" id="edit-filter-kw-hint-${echoId}">Comma-separated, case-insensitive; supports <code>tag:</code>, <code>author:</code>, <code>url:</code>, <code>content:</code>.</span>
                        </div>
                        <div class="form-field form-field--medium">
                            <label for="edit-filter-mode-${echoId}">Filter mode</label>
                            <select id="edit-filter-mode-${echoId}" name="filter_mode">
                                <option value="exclude"${filterMode === 'exclude' ? ' selected' : ''}>Exclude matching items</option>
                                <option value="include"${filterMode === 'include' ? ' selected' : ''}>Only include matching items</option>
                            </select>
                        </div>
                    </div>
                    <div class="form-row">
                        <div class="form-field form-field--wide">
                            <label for="edit-cw-${echoId}">Content warning</label>
                            <input type="text" id="edit-cw-${echoId}" name="content_warning" value="${escapeHTML(contentWarning)}" placeholder="e.g. Spoilers, US Politics" maxlength="500" aria-describedby="edit-cw-hint-${echoId}">
                            <span class="hint" id="edit-cw-hint-${echoId}">Optional. Applied as spoiler text on Mastodon destinations; ignored by other destination types.</span>
                        </div>
                        <div class="form-field form-field--compact" id="edit-drip-fields-${echoId}">
                            <label for="edit-drip-${echoId}">Max posts per hour</label>
                            <input type="number" id="edit-drip-${echoId}" name="drip_limit" min="0" max="1000" value="${escapeHTML(dripLimit)}" style="max-width: 8rem;" aria-describedby="edit-drip-hint-${echoId}">
                            <span class="hint" id="edit-drip-hint-${echoId}">0 = off. Excess items queue and release as the 1-hour window slides.</span>
                        </div>
                    </div>
                </details>
            </div>
            <div class="form-row edit-actions">
                <button type="button" class="btn-sm" onclick="cancelEdit(${echoId})">Cancel</button>
                <button type="submit" class="btn-sm btn-primary">Save</button>
            </div>
        </form>
    </td>`;

    // Set selected values in dropdowns
    const feedSelect = row.querySelector('select[name="feed_id"]');
    if (feedSelect) feedSelect.value = feedId;
    const mastoSelect = row.querySelector('select[name="account_id"]');
    if (mastoSelect) mastoSelect.value = destId;
    const emailSelect = row.querySelector('select[name="email_account_id"]');
    if (emailSelect) emailSelect.value = destId;
    const blueskySelect = row.querySelector('select[name="bluesky_account_id"]');
    if (blueskySelect) blueskySelect.value = destId;
    const microblogSelect = row.querySelector('select[name="microblog_account_id"]');
    if (microblogSelect) microblogSelect.value = destId;
    const matrixSelect = row.querySelector('select[name="matrix_account_id"]');
    if (matrixSelect) matrixSelect.value = destId;
    const discordSelect = row.querySelector('select[name="discord_account_id"]');
    if (discordSelect) discordSelect.value = destId;
    const telegramSelect = row.querySelector('select[name="telegram_account_id"]');
    if (telegramSelect) telegramSelect.value = destId;
    const webhookSelect = row.querySelector('select[name="webhook_account_id"]');
    if (webhookSelect) webhookSelect.value = destId;
    const githubSelect = row.querySelector('select[name="github_account_id"]');
    if (githubSelect) githubSelect.value = destId;
    const tumblrSelect = row.querySelector('select[name="tumblr_account_id"]');
    if (tumblrSelect) tumblrSelect.value = destId;

    // Sync conditional rows to the echo's current delivery mode: without this
    // a digest echo opens showing both "batch into one email" and "Max posts
    // per hour", and the drip field only hides after the next onchange.
    toggleEditDest(echoId);

    // innerHTML replacement above destroyed the focused Edit button; drop
    // focus into the form it opened instead of leaving it on <body>.
    row.querySelector('input, select, textarea')?.focus();
}

function toggleDestFields() {
    const destSelect = document.getElementById('destination-type');
    if (!destSelect) return;
    const destType = destSelect.value;
    document.getElementById('mastodon-fields').style.display = destType === 'mastodon' ? '' : 'none';
    document.getElementById('email-fields').style.display = destType === 'email' ? '' : 'none';
    document.getElementById('bluesky-fields').style.display = destType === 'bluesky' ? '' : 'none';
    document.getElementById('microblog-fields').style.display = destType === 'microblog' ? '' : 'none';
    document.getElementById('matrix-fields').style.display = destType === 'matrix' ? '' : 'none';
    document.getElementById('discord-fields').style.display = destType === 'discord' ? '' : 'none';
    document.getElementById('telegram-fields').style.display = destType === 'telegram' ? '' : 'none';
    document.getElementById('webhook-fields').style.display = destType === 'webhook' ? '' : 'none';
    document.getElementById('github-fields').style.display = destType === 'github' ? '' : 'none';
    const tumblrRow = document.getElementById('tumblr-fields');
    if (tumblrRow) {
        tumblrRow.style.display = destType === 'tumblr' ? '' : 'none';
        tumblrRow.querySelectorAll('input, select').forEach((el) => {
            el.disabled = tumblrRow.style.display === 'none';
        });
    }
    const githubRow = document.getElementById('github-fields');
    if (githubRow) {
        githubRow.querySelectorAll('input, select').forEach((el) => {
            el.disabled = githubRow.style.display === 'none';
        });
    }
    const form = destSelect.closest('form') || document;
    const deliveryMode = form.querySelector('select[name="delivery_mode"]');
    const digestOption = deliveryMode?.querySelector('option[value="digest"]');
    if (digestOption) digestOption.disabled = destType !== 'email';
    if (deliveryMode && destType !== 'email' && deliveryMode.value === 'digest') {
        deliveryMode.value = 'instant';
    }
    const dripFields = document.getElementById('drip-fields');
    if (dripFields) {
        dripFields.style.display = (deliveryMode && deliveryMode.value === 'instant') ? '' : 'none';
    }
    const attachRow = document.getElementById('attach-image-fields');
    const attachCb = document.getElementById('echo-attach-image') || form.querySelector('input[name="attach_image"]');
    if (attachRow) attachRow.style.display = destType === 'github' ? 'none' : '';
    if (attachCb) {
        attachCb.disabled = destType === 'github';
        if (destType === 'github') attachCb.checked = false;
    }
    form.querySelectorAll('input[name="render_html"]').forEach((cb) => {
        const row = cb.closest('.dest-block, .form-row');
        cb.disabled = !row || row.style.display === 'none';
    });
    const mode = deliveryMode ? deliveryMode.value : 'instant';
    const htmlAllowed = (destType === 'email' || destType === 'matrix') && mode === 'instant';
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
    invalidateTemplatePreview(form);
}
if (document.getElementById('destination-type')) {
    toggleDestFields();
}

function toggleEditDest(echoId) {
    const destType = document.getElementById(`edit-dest-type-${echoId}`).value;
    document.getElementById(`edit-mastodon-fields-${echoId}`).style.display = destType === 'mastodon' ? '' : 'none';
    document.getElementById(`edit-email-fields-${echoId}`).style.display = destType === 'email' ? '' : 'none';
    document.getElementById(`edit-bluesky-fields-${echoId}`).style.display = destType === 'bluesky' ? '' : 'none';
    document.getElementById(`edit-microblog-fields-${echoId}`).style.display = destType === 'microblog' ? '' : 'none';
    document.getElementById(`edit-matrix-fields-${echoId}`).style.display = destType === 'matrix' ? '' : 'none';
    document.getElementById(`edit-discord-fields-${echoId}`).style.display = destType === 'discord' ? '' : 'none';
    document.getElementById(`edit-telegram-fields-${echoId}`).style.display = destType === 'telegram' ? '' : 'none';
    document.getElementById(`edit-webhook-fields-${echoId}`).style.display = destType === 'webhook' ? '' : 'none';
    document.getElementById(`edit-github-fields-${echoId}`).style.display = destType === 'github' ? '' : 'none';
    const tumblrEditRow = document.getElementById(`edit-tumblr-fields-${echoId}`);
    if (tumblrEditRow) {
        tumblrEditRow.style.display = destType === 'tumblr' ? '' : 'none';
        tumblrEditRow.querySelectorAll('input, select').forEach((el) => {
            el.disabled = tumblrEditRow.style.display === 'none';
        });
    }
    // github path/commit inputs (and the account select) must not ride along
    // onto another destination type: hidden inputs still submit, so disable
    // everything in the github row whenever it is not the selected
    // destination. The edit route also normalizes both to '' for non-github
    // echoes — defense in depth against the stale-path leak.
    const githubEditRow = document.getElementById(`edit-github-fields-${echoId}`);
    if (githubEditRow) {
        githubEditRow.querySelectorAll('input, select').forEach((el) => {
            el.disabled = githubEditRow.style.display === 'none';
        });
    }
    const digestFields = document.getElementById(`edit-digest-fields-${echoId}`);
    // The delivery-mode row is always visible; digest is only selectable for
    // email destinations, and the drip row applies to instant mode alone.
    if (digestFields) digestFields.style.display = '';
    const deliveryMode = digestFields?.querySelector('select[name="delivery_mode"]');
    const digestOption = deliveryMode?.querySelector('option[value="digest"]');
    if (digestOption) digestOption.disabled = destType !== 'email';
    if (deliveryMode && destType !== 'email' && deliveryMode.value === 'digest') {
        deliveryMode.value = 'instant';
    }
    const dripFields = document.getElementById(`edit-drip-fields-${echoId}`);
    if (dripFields) {
        dripFields.style.display = (deliveryMode && deliveryMode.value === 'instant') ? '' : 'none';
    }
    const attachEditRow = document.getElementById(`edit-attach-image-fields-${echoId}`);
    const attachEditCb = attachEditRow?.querySelector('input[name="attach_image"]');
    if (attachEditRow) attachEditRow.style.display = destType === 'github' ? 'none' : '';
    if (attachEditCb) {
        attachEditCb.disabled = destType === 'github';
        if (destType === 'github') attachEditCb.checked = false;
    }
    // render_html checkboxes live in BOTH the email and Matrix edit rows;
    // hidden ones still submit, so disable them to prevent a hidden row's
    // stale state from overriding the visible checkbox.
    document.querySelectorAll(
        `#edit-email-fields-${echoId} input[name="render_html"], #edit-matrix-fields-${echoId} input[name="render_html"]`
    ).forEach((cb) => {
        const row = cb.closest('.dest-block, .form-row');
        cb.disabled = !row || row.style.display === 'none';
    });
    const editForm = document.getElementById(`edit-dest-type-${echoId}`)?.closest('form');
    if (editForm) invalidateTemplatePreview(editForm);
}

function cancelEdit(echoId) {
    const row = document.getElementById(`echo-row-${echoId}`);
    if (row && editState.has(echoId)) {
        row.innerHTML = editState.get(echoId);
        editState.delete(echoId);
        // The editor form vanished with the focused control inside it; return
        // focus to the row's Edit button so keyboard users are not dumped to
        // the top of the document.
        row.querySelector('button')?.focus();
    }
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
    'micro-post': '{% if content %}{{ content | truncate(280) }}{% else %}{{ title }}{% endif %}{% if link %}\n\n{{ link }}{% endif %}{% if hashtags %}\n\n{{ hashtags }}{% endif %}',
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

async function previewTemplate(btn) {
    if (!btn || btn.disabled) return;
    const form = btn.closest('form');
    if (!form) return;

    const templateField = form.querySelector('textarea[name="template"]');
    const feedSelect = form.querySelector('select[name="feed_id"]');
    const destSelect = form.querySelector('select[name="destination_type"]');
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
    if (destSelect && destSelect.value) {
        body.append('destination_type', destSelect.value);
    }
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

        const destKey = data.destination_type || (destSelect ? destSelect.value : '') || '';
        const destLabel = PREVIEW_DEST_LABELS[destKey] || (destKey ? destKey.charAt(0).toUpperCase() + destKey.slice(1) : 'Destination');
        const limitLabel = data.limit != null
            ? `<span class="preview-limit-meta">${escapeHTML(destLabel)} limit: ${escapeHTML(String(data.limit))} ${escapeHTML(data.unit || 'chars')}</span>`
            : '';
        const headerHtml = `<div class="preview-header"><span class="preview-header-title">Live Preview (Recent Feed Items)</span>${limitLabel}</div>`;

        const warnIcon = '<svg aria-hidden="true" class="preview-warn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>';

        const cardsHtml = data.items.map((it) => {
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

        box.innerHTML = headerHtml + `<div class="preview-cards">${cardsHtml}</div>`;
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

async function readerToggleRead(itemId, btn) {
    if (btn.disabled) return;
    const entry = btn.closest('.reader-entry');
    btn.disabled = true;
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
            btn.textContent = data.is_read ? 'Mark unread' : 'Mark read';
        }
    } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    finally { btn.disabled = false; }
}

async function readerToggleStar(itemId, btn) {
    if (btn.disabled) return;
    const entry = btn.closest('.reader-entry');
    btn.disabled = true;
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
    finally { btn.disabled = false; }
}

async function readerToggleFeed(feedId, btn) {
    if (btn.disabled) return;
    btn.disabled = true;
    try {
        const resp = await fetch(`/api/feeds/${feedId}/reader-toggle`, { method: 'POST' });
        const data = await resp.json();
        if (!resp.ok) { showStatus(btn, data.detail || 'Failed', 'error'); return; }
        reloadPreservingScroll();
    } catch (e) { showStatus(btn, 'Request failed: ' + e.message, 'error'); }
    finally { btn.disabled = false; }
}

async function readerMarkAllRead(btn) {
    if (btn.disabled) return;
    btn.disabled = true;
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
    finally { btn.disabled = false; }
}

async function readerMarkFolderRead(folderId, btn) {
    if (btn.disabled) return;
    btn.disabled = true;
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
    finally { btn.disabled = false; }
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

    dlg.showModal();
    nameInput?.focus();
}

async function readerSubmitSaveSearch(form) {
    const btn = document.getElementById('save-search-submit-btn');
    if (!btn || btn.disabled) return false;
    const name = document.getElementById('save-search-name-input').value.trim();
    const query = document.getElementById('save-search-query-input').value.trim();

    if (!name || !query) return false;

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Saving...';

    try {
        const resp = await fetch('/api/saved-searches', {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({ name, query }),
        });
        const data = await resp.json();
        if (!resp.ok) {
            showStatus(btn, data.detail || 'Failed to save search', 'error');
            return false;
        }

        document.getElementById('reader-save-search-dialog')?.close();
        location.href = `/reader?saved=${data.id}`;
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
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

    dlg.showModal();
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
    if (!btn || btn.disabled) return false;
    const searchId = document.getElementById('manage-search-id-input')?.value || '';
    const name = (document.getElementById('manage-search-name-input')?.value || '').trim();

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

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Saving...';

    try {
        const resp = await fetch(`/api/saved-searches/${encodeURIComponent(searchId)}/rename`, {
            method: 'POST',
            headers: { 'Accept': 'application/json' },
            body: new URLSearchParams({ name }),
        });
        const data = await resp.json();
        if (!resp.ok) {
            if (errBox) {
                errBox.textContent = readerExtractErrorDetail(data, 'Failed to rename saved search');
                errBox.hidden = false;
            }
            return false;
        }
        document.getElementById('reader-manage-search-dialog')?.close();
        reloadPreservingScroll();
    } catch (e) {
        if (errBox) {
            errBox.textContent = 'Request failed: ' + e.message;
            errBox.hidden = false;
        }
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
    return false;
}

async function readerConfirmDeleteSearch(btn) {
    if (!btn || btn.disabled) return;
    const searchId = document.getElementById('manage-search-id-input')?.value || '';
    const errBox = document.getElementById('manage-search-error');
    if (!searchId) return;

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Deleting...';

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
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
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

    dlg.showModal();
    input?.focus();
}

async function readerSubmitMute(form) {
    const btn = document.getElementById('mute-submit-btn');
    if (!btn || btn.disabled) return false;
    const itemId = document.getElementById('mute-item-id').value;
    const phrase = document.getElementById('mute-phrase-input').value.trim();
    const scopeEl = form.querySelector('input[name="scope"]:checked');
    const scope = scopeEl ? scopeEl.value : 'feed';

    if (!phrase) return false;

    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = 'Muting...';

    try {
        const resp = await fetch(`/api/reader/${itemId}/mute`, {
            method: 'POST',
            body: new URLSearchParams({ phrase, scope }),
        });
        const data = await resp.json();
        if (!resp.ok) {
            showStatus(btn, data.detail || 'Failed to mute phrase', 'error');
            return false;
        }

        document.getElementById('reader-mute-dialog')?.close();
        readerMuteUndoToast(phrase, data.affected_feed_ids);
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
    }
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

    const submitBtn = document.getElementById('compose-submit-btn');
    const queueBtn = document.getElementById('compose-queue-btn');
    if (submitBtn) submitBtn.disabled = true;
    if (queueBtn) queueBtn.disabled = true;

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
    dlg.showModal();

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

        if (submitBtn) submitBtn.disabled = false;
        if (queueBtn) queueBtn.disabled = false;
        readerUpdateComposeCounters();
    } catch (e) {
        if (reqSeq !== readerComposeReqSeq) return;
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
    textarea.focus();
    readerUpdateComposeCounters();
}

async function readerSubmitCompose(form, isEnqueue = false) {
    const submitBtn = document.getElementById('compose-submit-btn');
    const queueBtn = document.getElementById('compose-queue-btn');
    const btn = isEnqueue ? queueBtn : submitBtn;
    const siblingBtn = isEnqueue ? submitBtn : queueBtn;
    if (!btn || btn.disabled || (siblingBtn && siblingBtn.disabled)) return false;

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

    const origText = btn.textContent;
    const siblingWasDisabled = siblingBtn ? siblingBtn.disabled : false;
    btn.disabled = true;
    btn.textContent = isEnqueue ? 'Queueing...' : 'Posting...';
    if (siblingBtn) siblingBtn.disabled = true;
    const resultsContainer = document.getElementById('compose-results');
    resultsContainer.style.display = 'none';
    resultsContainer.innerHTML = '';

    try {
        const resp = await fetch(`/api/reader/${itemId}/compose`, { method: 'POST', body });
        const data = await resp.json();
        if (!resp.ok) {
            showStatus(btn, (isEnqueue ? 'Queue failed: ' : 'Compose failed: ') + (data.detail || resp.statusText), 'error');
            return false;
        }

        if (data.queued) {
            document.getElementById('reader-compose')?.close();
            readerToast('Added to queue (' + data.results.length + ' post' + (data.results.length === 1 ? '' : 's') + ')');
            return false;
        }

        resultsContainer.style.display = 'flex';
        let anyFailed = false;

        data.results.forEach((res) => {
            const itemDiv = document.createElement('div');
            itemDiv.className = 'compose-res-item ' + (res.success ? 'is-success' : 'is-error');
            const destLabel = res.destination;
            if (res.success) {
                itemDiv.textContent = `✓ ${destLabel}: posted successfully` + (res.post_url ? ' (view in History)' : '');
            } else {
                anyFailed = true;
                itemDiv.textContent = `✗ ${destLabel}: ${res.error_message || 'failed'}`;
            }
            resultsContainer.appendChild(itemDiv);
        });

        if (!anyFailed) {
            setTimeout(() => {
                document.getElementById('reader-compose')?.close();
                readerToast('Posted successfully to ' + data.results.length + ' destination(s)');
            }, 1200);
        }
    } catch (e) {
        showStatus(btn, 'Request failed: ' + e.message, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = origText;
        if (siblingBtn) siblingBtn.disabled = siblingWasDisabled;
    }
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
            if (row) row.remove();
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

let _queueEditOpener = null;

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

    const actionCell = row.querySelector('td.action-cell');
    if (!actionCell) return;
    const makeForm = (action, url, btnText, btnCls, extraHtml = '', confirmMsg = '') => {
        const f = document.createElement('form');
        f.method = 'post';
        f.action = url;
        f.className = 'inline queue-action-form';
        f.dataset.queueAction = action;
        f.dataset.postId = postId;
        if (confirmMsg) f.dataset.confirmMsg = confirmMsg;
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
    if (!rawVal) {
        utcInput.value = '';
        if (isDraft) {
            if (preview) preview.textContent = 'Leave blank to keep as draft';
            return true;
        }
        if (preview) preview.textContent = 'Select a valid local date and time.';
        return false;
    }

    const d = _parseDatetimeLocal(rawVal);
    if (!d) {
        utcInput.value = '';
        if (preview) preview.textContent = 'Select a valid local date and time.';
        return false;
    }
    const utcStr = _dateToUtcSql(d);
    utcInput.value = utcStr;
    const locales = (navigator.languages && navigator.languages.length) ? navigator.languages : undefined;
    if (preview) {
        preview.textContent = `Local: ${d.toLocaleString(locales)} · UTC: ${utcStr} UTC`;
    }
    return true;
}

function openQueueEdit(postId, btn) {
    const row = document.getElementById(`queue-row-${postId}`);
    const dlg = document.getElementById('queue-edit-dialog');
    const form = document.getElementById('queue-edit-form');
    if (!row || !dlg || !form) return;
    _queueEditOpener = btn || null;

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
    dlg.showModal();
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

function queueSyncSelectionUI() {
    const tbody = document.getElementById('queue-tbody');
    const selectAll = document.getElementById('queue-select-all');
    const bulkBar = document.getElementById('queue-bulk-bar');
    const countBadge = document.getElementById('queue-bulk-count');
    const countLabel = document.getElementById('queue-bulk-label');
    if (!tbody) return;

    const visibleChecks = [];
    const checkedVisible = [];
    tbody.querySelectorAll('tr').forEach((row) => {
        const cb = row.querySelector('.queue-row-check');
        if (!cb) return;
        if (row.hidden) {
            cb.checked = false;
            row.classList.remove('is-selected');
            return;
        }
        visibleChecks.push(cb);
        row.classList.toggle('is-selected', cb.checked);
        if (cb.checked) checkedVisible.push(cb);
    });

    if (selectAll) {
        selectAll.checked = visibleChecks.length > 0 && checkedVisible.length === visibleChecks.length;
        selectAll.indeterminate = checkedVisible.length > 0 && checkedVisible.length < visibleChecks.length;
    }
    if (bulkBar) {
        bulkBar.hidden = checkedVisible.length === 0;
    }
    if (countBadge) countBadge.textContent = String(checkedVisible.length);
    if (countLabel) countLabel.textContent = `${checkedVisible.length} selected`;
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
    tbody.querySelectorAll('tr:not([hidden]) .queue-row-check:checked').forEach((cb) => {
        const idNum = parseInt(cb.value, 10);
        if (!isNaN(idNum)) ids.push(idNum);
    });
    if (ids.length === 0) return;

    if (action === 'cancel') {
        const msg = ids.length === 1
            ? 'Cancel/remove 1 selected post?'
            : `Cancel/remove ${ids.length} selected posts?`;
        if (!window.confirm(msg)) return;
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
        actionBtns.forEach((b) => { b.disabled = false; });
    }
}

async function _handleQueueRowActionSubmit(event) {
    const form = event.target.closest('form.queue-action-form');
    if (!form) return;
    event.preventDefault();

    const action = form.dataset.queueAction;
    const postId = form.dataset.postId;
    if (action === 'cancel' && form.dataset.confirmMsg) {
        if (!window.confirm(form.dataset.confirmMsg)) return;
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
    const editDlg = document.getElementById('queue-edit-dialog');
    if (editDlg) {
        editDlg.addEventListener('close', () => {
            if (_queueEditOpener && typeof _queueEditOpener.focus === 'function') {
                _queueEditOpener.focus();
            }
            _queueEditOpener = null;
        });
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
            tbody.querySelectorAll('tr:not([hidden]) .queue-row-check').forEach((cb) => {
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
    document.querySelectorAll('form.queue-cadence-form').forEach((form) => {
        const tzInput = form.querySelector('input[name="tz_offset_minutes"]');
        const tzSelect = form.querySelector('select[name="timezone"]');
        const enabledBox = form.querySelector('input[name="active_hours_enabled"]');
        const startInput = form.querySelector('input[name="active_start"]');
        const endInput = form.querySelector('input[name="active_end"]');
        const previewEl = form.querySelector('.queue-cadence-preview');
        const utcWindow = (form.dataset.utcWindow || '').trim();
        const savedTz = (form.dataset.timezone || '').trim();
        const tzOffset = new Date().getTimezoneOffset();

        if (tzInput) tzInput.value = String(tzOffset);
        const winMatch = /^(\d{2}:\d{2})-(\d{2}:\d{2})$/.exec(utcWindow);
        if (winMatch) {
            if (enabledBox) enabledBox.checked = true;
            if (savedTz) {
                // Saved with an explicit IANA timezone: values are already local wall-clock.
                if (startInput) startInput.value = winMatch[1];
                if (endInput) endInput.value = winMatch[2];
            } else {
                // Legacy UTC window: hydrate to browser local time.
                if (startInput) startInput.value = _utcHmToLocal(winMatch[1], tzOffset);
                if (endInput) endInput.value = _utcHmToLocal(winMatch[2], tzOffset);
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

// Transient toast (role=status) for overlay actions whose dialog has closed.
function readerToast(text) {
    document.querySelector('.reader-toast')?.remove();
    const toast = document.createElement('div');
    toast.className = 'reader-toast';
    toast.setAttribute('role', 'status');
    toast.textContent = text;
    document.body.appendChild(toast);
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
    if (d.open) d.close(); else d.showModal();
}

document.addEventListener('keydown', (e) => {
    if (e.isComposing || e.defaultPrevented) return;
    if (!document.querySelector('.reader-entry')) return;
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

// ── Reader mark-all-read undo ────────────────────────────────────────────────
function readerUndoToast(ids) {
    const toast = document.createElement('div');
    toast.className = 'reader-undo-toast';
    toast.setAttribute('role', 'status');
    toast.appendChild(document.createTextNode('Marked as read'));
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = 'Undo';
    btn.onclick = () => readerUndo(ids);
    toast.appendChild(btn);
    document.body.appendChild(toast);
    readerSyncDrawerViewport();
    setTimeout(() => { toast.remove(); sessionStorage.removeItem('feedecho-reader-undo'); }, 5000);
}

let _readerMuteToastEl = null;
let _readerMuteReloadTimer = null;
let _readerMutePending = [];
let _readerMuteGen = 0;

function readerMuteUndoToast(phrase, feedIds) {
    _readerMuteGen += 1;
    const myGen = _readerMuteGen;
    _readerMutePending.push({ phrase, feedIds: feedIds || [] });
    if (_readerMuteReloadTimer !== null) {
        clearTimeout(_readerMuteReloadTimer);
        _readerMuteReloadTimer = null;
    }
    if (_readerMuteToastEl) {
        _readerMuteToastEl.remove();
        _readerMuteToastEl = null;
    }
    const toast = document.createElement('div');
    toast.className = 'reader-undo-toast';
    toast.setAttribute('role', 'status');
    const count = _readerMutePending.length;
    const label = count === 1 ? `Muted "${phrase}"` : `Muted ${count} phrases`;
    toast.appendChild(document.createTextNode(label));
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = 'Undo';
    let undone = false;
    btn.onclick = async () => {
        if (undone || btn.disabled) return;
        undone = true;
        btn.disabled = true;
        const batch = _readerMutePending.slice();
        _readerMutePending = [];
        _readerMuteGen += 1;
        const undoGen = _readerMuteGen;
        if (_readerMuteReloadTimer !== null) {
            clearTimeout(_readerMuteReloadTimer);
            _readerMuteReloadTimer = null;
        }
        if (_readerMuteToastEl === toast) _readerMuteToastEl = null;
        toast.remove();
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
    };
    toast.appendChild(btn);
    document.body.appendChild(toast);
    _readerMuteToastEl = toast;
    readerSyncDrawerViewport();
    _readerMuteReloadTimer = setTimeout(() => {
        if (_readerMuteGen !== myGen) return;
        _readerMuteReloadTimer = null;
        _readerMutePending = [];
        if (_readerMuteToastEl === toast) _readerMuteToastEl = null;
        toast.remove();
        if (!undone) reloadPreservingScroll();
    }, 6000);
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
    if (btn) btn.textContent = 'Mark unread';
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

function readerToggleFullText() {
    // Full-text view is server-rendered via the ?fulltext=1 param (the page
    // reloads with full article bodies inline). Toggle the param and reload.
    const url = new URL(window.location);
    if (url.searchParams.get('fulltext')) {
        url.searchParams.delete('fulltext');
    } else {
        url.searchParams.set('fulltext', '1');
    }
    window.location = url.toString();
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
        if (!newEntries.length) {
            btn.closest('.reader-load-more-wrap')?.remove();
            return;
        }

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
        } else {
            btn.closest('.reader-load-more-wrap')?.remove();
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
    readerApplyShortcuts();
    readerApplyFolderCollapses();
    readerSyncDrawerViewport();
    readerStartPolling();
    const raw = sessionStorage.getItem('feedecho-reader-undo');
    if (raw) {
        try {
            const undo = JSON.parse(raw);
            if (Date.now() - undo.at > 5000) {
                sessionStorage.removeItem('feedecho-reader-undo');
            } else {
                readerUndoToast(undo.ids);
            }
        } catch (e) {
            sessionStorage.removeItem('feedecho-reader-undo');
        }
    }
})();

// Admin user deletion: require the account's email to be typed exactly
// (server re-validates; this keeps irreversible admin deletes two-step).
function adminConfirmDelete(form) {
    var email = (form.dataset.email || '').trim();
    var input = form.querySelector('[name="confirm_text"]');
    var typed = ((input || {}).value || '').trim().toUpperCase();
    if (typed !== 'DELETE') {
        var submitBtn = form.querySelector('button[type="submit"], button');
        showStatus(
            submitBtn,
            'Type DELETE to confirm deleting ' + (email || 'this user') + '.',
            'error'
        );
        if (input && typeof input.focus === 'function') {
            input.focus();
        }
        return false;
    }
    return confirm('Permanently delete ' + email + ' and ALL their data (feeds, echoes, destinations, post history)? This cannot be undone.');
}

// The admin action forms below all follow the same safety pattern as
// adminConfirmDelete: the user's email (attacker-controlled at registration
// time) travels through a data-* attribute, which Jinja autoescapes into a
// safe HTML attribute value. We read it here with .dataset and build the
// confirm() text via plain string concatenation, so it is never re-parsed as
// JS the way a template-generated inline onsubmit string would be.

function adminConfirmSuspend(form) {
    var email = (form.dataset.email || '').trim();
    return confirm('Suspend ' + email + '? Their feeds stop posting until unsuspended.');
}

function adminConfirmRemoveAdmin(form) {
    var email = (form.dataset.email || '').trim();
    return confirm('Remove admin access from ' + email + '?');
}

function adminConfirmMakeAdmin(form) {
    var email = (form.dataset.email || '').trim();
    return confirm('Make ' + email + ' an admin? They gain full operator access, including user and invite management.');
}

function adminConfirmSetPlan(form) {
    var email = (form.dataset.email || '').trim();
    var plan = (form.plan || {}).value || '';
    return confirm('Set plan for ' + email + ' to ' + plan + '? This changes their access and billing.');
}

function adminConfirmExtendTrial(form) {
    var email = (form.dataset.email || '').trim();
    var days = (form.days || {}).value || '';
    return confirm('Extend ' + email + '\'s trial by ' + days + ' day(s)?');
}

// Folder rename/delete confirm dialogs follow the same pattern: the folder
// name (free text the owner chose) comes in via data-folder-name rather than
// being interpolated straight into the inline onsubmit JS string.

function folderConfirmRename(form) {
    var name = (form.dataset.folderName || '').trim();
    var n = prompt('Rename folder:', name);
    if (!n) return false;
    form.name.value = n;
    return true;
}

function folderConfirmDelete(form) {
    var name = (form.dataset.folderName || '').trim();
    return confirm('Delete folder \'' + name + '\'? Feeds inside will become uncategorized.');
}

// ── Feed discovery (F4): resolve a pasted site URL to its feed URL ─────────

function discoverFeed(btn) {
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
    if (btn) btn.disabled = true;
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
        })
        .finally(function () { if (btn) btn.disabled = false; });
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
