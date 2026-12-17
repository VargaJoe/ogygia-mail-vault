// ── Email viewer ─────────────────────────────────────────────────────

function showReaderPane() {
    if (!usesCompactLayout()) return;
    closeMobileSidebar();
    document.getElementById('emailListPane').classList.add('hidden');
    document.getElementById('readingPane').classList.add('mobile-reader-open');
}

async function openEmail(id) {
    requirePermission('read');
    if (typeof resetCaptureRelayPreview === 'function') resetCaptureRelayPreview();
    const previousEmailId = currentEmailId;
    currentEmailId = id;
    if (typeof _syncActiveEmailRow === 'function') {
        _syncActiveEmailRow(previousEmailId, id);
    }
    perfState.openEmailStartById[id] = perfNow();
    try {
        const data = await api(`/messages/${id}?include_content=false`);
        if (currentEmailId !== id) return;
        currentEmail = data;
        renderEmailViewer(data);
        showReaderPane();
        const startedAt = perfState.openEmailStartById[id];
        if (startedAt) {
            perfLog('open_to_header_render', perfNow() - startedAt, {
                email_id: id,
                has_attachments: (data.attachments || []).length > 0,
            });
        }
        _loadEmailContentAsync(id);
        // Mark as read (separate try so iframe issues don't block this)
        if (!data.is_read && hasPermission('write')) {
            try {
                await mutateLocalMessage(data, '/read', { method: 'PATCH', body: JSON.stringify({ is_read: true }) });
                if (currentEmailId !== id) return;
                data.is_read = 1;
                currentEmail.is_read = 1;
                const idx = emails.findIndex(e => e.id === id);
                if (idx >= 0) emails[idx].is_read = 1;
                updateReadBtn();
                renderEmailList();
                loadFolders();
            } catch (readErr) { console.error('Failed to mark read:', readErr); }
        }
    } catch (err) { setStatus('Error: ' + err.message); }
}

async function _loadEmailContentAsync(id) {
    requirePermission('read');
    try {
        const content = await api(`/messages/${id}/content`);
        if (!currentEmail || currentEmailId !== id) return;
        currentEmail.html_body = content.html_content || '';
        currentEmail.body = content.plain_text_content || '';
        _renderEmailBody(currentEmail, imagesEnabled);
        const startedAt = perfState.openEmailStartById[id];
        if (startedAt) {
            perfLog('open_to_body_render', perfNow() - startedAt, {
                email_id: id,
                has_html: !!currentEmail.html_body,
            });
            delete perfState.openEmailStartById[id];
        }
    } catch (err) {
        if (currentEmailId === id) {
            setStatus('Error loading message body: ' + err.message);
        }
        delete perfState.openEmailStartById[id];
    }
}

function renderEmailViewer(em) {
    document.getElementById('emptyReader').classList.add('hidden');
    document.getElementById('emailViewer').classList.remove('hidden');

    document.getElementById('viewSubject').textContent = em.subject || '(no subject)';
    document.getElementById('viewSender').textContent = em.sender || 'Unknown';
    document.getElementById('viewDate').textContent = formatDate(em.date || em.received_date);
    document.getElementById('viewAvatar').textContent = senderInitials(em.sender);
    document.getElementById('viewRecipients').textContent = em.recipients ? `To: ${em.recipients}` : '';
    if (typeof renderCaptureEnvelope === 'function') renderCaptureEnvelope(em.capture_envelope);

    // Account badge
    const badge = document.getElementById('viewAccountBadge');
    const acct = accounts.find(a => a.id === em.account_id);
    if (acct) {
        badge.textContent = acct.name || acct.imap_user;
        badge.style.borderLeft = `3px solid ${acctColor(acct.id)}`;
        badge.classList.remove('hidden');
    } else {
        badge.classList.add('hidden');
    }

    // Star/flag
    document.getElementById('flagBtn').innerHTML = em.is_flagged
        ? '<i class="fas fa-star text-yellow-400"></i>'
        : '<i class="fas fa-star"></i>';

    // Read/unread button
    updateReadBtn();

    // Labels chips (with remove buttons)
    const labelsEl = document.getElementById('viewLabels');
    if (em.labels) {
        const chips = em.labels.split(',').map(l => l.trim()).filter(l => l && !l.startsWith('\\'));
        if (chips.length > 0) {
            labelsEl.classList.remove('hidden');
            labelsEl.innerHTML = chips.map(l =>
                `<span class="inline-flex items-center gap-1 px-2 py-0.5 bg-vault-800/40 text-vault-300 rounded-full text-xs">
                    <span class="cursor-pointer hover:text-vault-200" data-label-name="${escapeHtml(l)}" onclick="selectLabel(this.dataset.labelName)">${escapeHtml(l)}</span>
                    ${hasPermission('write') ? `<button data-permission="write" data-label-name="${escapeHtml(l)}" onclick="removeLabelFromEmail(this.dataset.labelName)" class="text-vault-500 hover:text-red-400 leading-none">&times;</button>` : ''}
                </span>`
            ).join('');
        } else { labelsEl.classList.add('hidden'); }
    } else { labelsEl.classList.add('hidden'); }

    // Dynamic buttons based on current folder
    const isTrash = em.folder === 'Trash';
    const isSpam = em.folder === 'Spam';
    const archiveBtn = document.getElementById('archiveBtn');
    const spamBtn = document.getElementById('spamBtn');
    const restoreBtn = document.getElementById('restoreBtn');
    const deleteBtn = document.getElementById('deleteBtn');
    deleteBtn.dataset.permission = isTrash ? 'purge' : 'write';
    deleteBtn.toggleAttribute('data-permission-denied', !hasPermission(deleteBtn.dataset.permission));
    document.getElementById('flagBtn').classList.toggle('hidden', !hasPermission('write'));
    document.getElementById('readBtn').classList.toggle('hidden', !hasPermission('write'));
    deleteBtn.classList.toggle('hidden', !hasPermission(isTrash ? 'purge' : 'write'));
    // Archive: hide when already in Archive or Trash
    archiveBtn.classList.toggle('hidden', !hasPermission('write') || em.folder === 'Archive' || isTrash);
    // Spam: show unless already in Spam
    spamBtn.classList.toggle('hidden', !hasPermission('write') || isSpam);
    // Restore: show in Trash or Spam
    restoreBtn.classList.toggle('hidden', !hasPermission('write') || (!isTrash && !isSpam));
    restoreBtn.title = isSpam ? 'Not Spam (restore to Inbox)' : 'Restore to Inbox';
    // Delete button: purge icon when in Trash
    if (isTrash) {
        deleteBtn.innerHTML = '<i class="fas fa-trash-arrow-up"></i>';
        deleteBtn.title = 'Purge (permanently delete)';
    } else {
        deleteBtn.innerHTML = '<i class="fas fa-trash"></i>';
        deleteBtn.title = 'Delete (move to Trash)';
    }

    // Attachments
    const attBar = document.getElementById('attachmentsBar');
    if (em.attachments && em.attachments.length > 0) {
        attBar.classList.remove('hidden');
        attBar.innerHTML = em.attachments.map(att => `
            <button type="button" onclick="downloadAttachment(${att.id})"
               class="flex items-center gap-1.5 px-2 py-1 bg-gray-800 hover:bg-gray-700 rounded text-xs text-gray-300 transition-colors">
                <i class="fas fa-paperclip"></i> ${escapeHtml(att.filename)}
                <span class="text-gray-500">(${formatSize(att.size)})</span>
            </button>${/^image\/(png|jpeg|gif|webp)$/i.test(att.content_type || '') ? `<button type="button" onclick="previewAttachment(${att.id})" class="px-2 py-1 bg-gray-800 hover:bg-gray-700 rounded text-xs text-gray-300" aria-label="Preview ${escapeHtml(att.filename || 'image')}">Preview</button>` : ''}`).join('');
    } else { attBar.classList.add('hidden'); }

    // Body iframe — reset images toggle per email
    _revokeRemoteImageUrls();
    imagesEnabled = false;
    _renderEmailBody(em, false);
}

async function downloadAttachment(attachmentId) {
    requirePermission('read');
    try {
        const attachment = (currentEmail?.attachments || []).find(att => att.id === attachmentId);
        const filename = attachment?.filename || `attachment-${attachmentId}`;
        if (!currentEmail || !attachment) return;
        await apiDownload(`/messages/${currentEmail.id}/attachments/${attachmentId}`, filename);
    } catch (err) {
        setStatus('Download failed: ' + err.message);
    }
}

function _renderEmailBody(em, withImages) {
    const iframe = document.getElementById('emailIframe');
    if (withImages) _revokeRemoteImageUrls();
    const hasBody = !!(em.html_body || em.body);
    if (!hasBody) {
        const doc = iframe.contentDocument || iframe.contentWindow.document;
        doc.open();
        doc.write('<!DOCTYPE html><html><body style="margin:0;padding:12px;font-family:sans-serif;color:#9ca3af;background:#030712;">Loading message content...</body></html>');
        doc.close();
        document.getElementById('imagesBlockedBar').classList.add('hidden');
        return;
    }
    const isHtml = !!em.html_body;
    const prepared = isHtml ? _prepareEmailHtml(em.html_body, em.attachments || []) : null;
    const content = prepared?.html || `<pre style="white-space:pre-wrap;font-family:sans-serif;">${escapeHtml(em.body||'')}</pre>`;

    // Email HTML never contacts a sender-controlled host directly. Approved
    // images are fetched through the authenticated API and inserted as blobs.
    const imgSrc = 'img-src data: blob: cid:;';
    const csp = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; ${imgSrc}">`;
    const baseStyle = isHtml
        ? `body{margin:0;padding:12px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;font-size:14px;color:#1f2937;background:#ffffff;line-height:1.6}
           a{color:#2563eb}img{max-width:100%;height:auto}pre,code{white-space:pre-wrap;word-break:break-word}
           blockquote{border-left:3px solid #d1d5db;margin:.5em 0;padding-left:1em;color:#6b7280}`
        : `body{margin:0;padding:12px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;font-size:14px;color:#d1d5db;background:#030712;line-height:1.6}
           a{color:#60a5fa}img{max-width:100%;height:auto}pre,code{white-space:pre-wrap;word-break:break-word}
           blockquote{border-left:3px solid #374151;margin:.5em 0;padding-left:1em;color:#9ca3af}`;

    const doc = iframe.contentDocument || iframe.contentWindow.document;
    doc.open();
    doc.write(`<!DOCTYPE html><html><head><meta charset="utf-8">${csp}<style>${baseStyle}</style></head><body>${content}</body></html>`);
    doc.close();
    setTimeout(() => { try { iframe.style.height = (doc.body.scrollHeight + 40) + 'px'; } catch(_){} }, 200);

    if (prepared?.inlineImageCount) {
        void _hydrateInlineImages(doc, currentEmailId);
    }

    if (withImages && prepared?.remoteImageCount) {
        void _hydrateRemoteImages(doc, currentEmailId);
    }

    // Show/hide images blocked banner only for HTML with remote content clues
    const blockedBar = document.getElementById('imagesBlockedBar');
    if (isHtml && !withImages && prepared.remoteImageCount > 0) {
        blockedBar.classList.remove('hidden');
    } else {
        blockedBar.classList.add('hidden');
    }
}

function loadImages() {
    requirePermission('read');
    if (!currentEmail) return;
    imagesEnabled = true;
    _renderEmailBody(currentEmail, true);
}

function _remoteImageUrl(raw) {
    const value = String(raw || '').trim();
    if (/^https?:\/\//i.test(value)) return value;
    if (value.startsWith('//')) return `https:${value}`;
    return null;
}

function _looksLikeDeclaredTracker(img) {
    const width = Number.parseInt(img.getAttribute('width') || '', 10);
    const height = Number.parseInt(img.getAttribute('height') || '', 10);
    if ((Number.isFinite(width) && width <= 2) || (Number.isFinite(height) && height <= 2)) return true;
    const style = (img.getAttribute('style') || '').replace(/\s+/g, '').toLowerCase();
    return /(?:^|;)(?:width|height):(?:0|1|2)(?:px)?(?:;|$)/.test(style)
        || /(?:^|;)(?:display:none|visibility:hidden|opacity:0)(?:;|$)/.test(style);
}

function _stripExternalCss(css) {
    return String(css || '')
        .replace(/@import\s+[^;]+;/gi, '')
        .replace(/@font-face\s*\{[^{}]*\}/gi, '')
        .replace(/url\(\s*["']?(?:https?:)?\/\/[^)]+\)/gi, 'none');
}

function _clearOgygiaImageState(img) {
    img.getAttributeNames()
        .filter(name => name.toLowerCase().startsWith('data-ogygia-'))
        .forEach(name => img.removeAttribute(name));
}

function _normalizeCid(value) {
    let normalized = String(value || '').trim().replace(/^cid:/i, '').replace(/^<|>$/g, '');
    try { normalized = decodeURIComponent(normalized); } catch (_) {}
    return normalized.trim().toLowerCase();
}

function _cidAttachmentMap(attachments) {
    const result = new Map();
    attachments.forEach(att => {
        const contentId = _normalizeCid(att.content_id);
        if (contentId) result.set(contentId, att);
        const filename = _normalizeCid(att.filename);
        if (filename) {
            result.set(filename, att);
            result.set(filename.replace(/\.[^.]+$/, ''), att);
        }
    });
    return result;
}

function _prepareEmailHtml(html, attachments = []) {
    const parsed = new DOMParser().parseFromString(String(html || ''), 'text/html');
    parsed.querySelectorAll('meta,script,iframe,frame,frameset,object,embed').forEach(node => node.remove());
    parsed.querySelectorAll('base').forEach(node => node.remove());
    parsed.querySelectorAll('link').forEach(node => node.remove());
    parsed.querySelectorAll('*').forEach(node => {
        node.getAttributeNames()
            .filter(name => name.toLowerCase().startsWith('on'))
            .forEach(name => node.removeAttribute(name));
    });
    parsed.querySelectorAll('style').forEach(style => {
        style.textContent = _stripExternalCss(style.textContent);
    });
    parsed.querySelectorAll('[style]').forEach(node => {
        node.setAttribute('style', _stripExternalCss(node.getAttribute('style')));
    });
    const cidAttachments = _cidAttachmentMap(attachments);
    let remoteImageCount = 0;
    let inlineImageCount = 0;
    parsed.querySelectorAll('img').forEach(img => {
        _clearOgygiaImageState(img);
        const originalSrc = img.getAttribute('src') || '';
        if (/^cid:/i.test(originalSrc.trim())) {
            const attachment = cidAttachments.get(_normalizeCid(originalSrc));
            img.removeAttribute('src');
            img.removeAttribute('srcset');
            if (attachment) {
                img.dataset.ogygiaInlineId = String(attachment.id);
                inlineImageCount += 1;
            } else {
                img.hidden = true;
                img.setAttribute('aria-hidden', 'true');
                img.title = 'Inline image data is unavailable in this vault.';
            }
            return;
        }
        let remoteUrl = _remoteImageUrl(originalSrc);
        if (!remoteUrl) {
            const firstCandidate = (img.getAttribute('srcset') || '').split(',')[0].trim().split(/\s+/)[0];
            remoteUrl = _remoteImageUrl(firstCandidate);
        }
        // srcset could otherwise bypass the controlled single-src loader.
        img.removeAttribute('srcset');
        if (!remoteUrl) return;
        img.removeAttribute('src');
        img.dataset.ogygiaSrc = remoteUrl;
        if (_looksLikeDeclaredTracker(img)) img.dataset.ogygiaTracker = '1';
        remoteImageCount += 1;
    });
    const headStyles = Array.from(parsed.head.querySelectorAll('style'))
        .map(style => style.outerHTML)
        .join('');
    return { html: headStyles + parsed.body.innerHTML, remoteImageCount, inlineImageCount };
}

function _revokeRemoteImageUrls() {
    emailImageBlobUrls.forEach(url => URL.revokeObjectURL(url));
    emailImageBlobUrls = [];
}

async function _decodedImageBlobUrl(blob) {
    const blobUrl = URL.createObjectURL(blob);
    const probe = new Image();
    probe.src = blobUrl;
    try {
        if (typeof probe.decode === 'function') {
            await probe.decode();
        } else {
            await new Promise((resolve, reject) => {
                probe.onload = resolve;
                probe.onerror = () => reject(new Error('Image decoding failed'));
            });
        }
        return blobUrl;
    } catch (err) {
        URL.revokeObjectURL(blobUrl);
        throw err;
    }
}

async function _hydrateInlineImages(doc, emailId) {
    const images = Array.from(doc.querySelectorAll('img[data-ogygia-inline-id]'));
    await Promise.all(images.map(async img => {
        try {
            const blob = await apiInlineImage(img.dataset.ogygiaInlineId);
            const blobUrl = await _decodedImageBlobUrl(blob);
            if (currentEmailId !== emailId || !doc.contains(img)) {
                URL.revokeObjectURL(blobUrl);
                return;
            }
            emailImageBlobUrls.push(blobUrl);
            img.src = blobUrl;
            img.removeAttribute('data-ogygia-inline-id');
        } catch (_) {
            img.hidden = true;
            img.setAttribute('aria-hidden', 'true');
        }
    }));
    if (currentEmailId !== emailId) return;
    const iframe = document.getElementById('emailIframe');
    setTimeout(() => { try { iframe.style.height = (doc.body.scrollHeight + 40) + 'px'; } catch(_){} }, 100);
}

async function _hydrateRemoteImages(doc, emailId) {
    const images = Array.from(doc.querySelectorAll('img[data-ogygia-src]'));
    let loaded = 0;
    let trackers = 0;
    let failed = 0;
    let cursor = 0;

    async function worker() {
        while (cursor < images.length) {
            const img = images[cursor++];
            if (img.dataset.ogygiaTracker === '1') {
                trackers += 1;
                continue;
            }
            try {
                const blob = await apiRemoteImage(img.dataset.ogygiaSrc);
                const blobUrl = await _decodedImageBlobUrl(blob);
                if (currentEmailId !== emailId || !doc.contains(img)) {
                    URL.revokeObjectURL(blobUrl);
                    continue;
                }
                emailImageBlobUrls.push(blobUrl);
                img.src = blobUrl;
                img.removeAttribute('data-ogygia-src');
                loaded += 1;
            } catch (err) {
                if (err?.trackerBlocked) trackers += 1;
                else failed += 1;
            }
        }
    }

    await Promise.all(Array.from({ length: Math.min(4, images.length) }, () => worker()));
    if (currentEmailId !== emailId) return;
    const parts = [`Loaded ${loaded} image${loaded === 1 ? '' : 's'}`];
    if (trackers) parts.push(`blocked ${trackers} suspected tracker${trackers === 1 ? '' : 's'}`);
    if (failed) parts.push(`${failed} failed`);
    setStatus(parts.join('; ') + '.');
    const iframe = document.getElementById('emailIframe');
    setTimeout(() => { try { iframe.style.height = (doc.body.scrollHeight + 40) + 'px'; } catch(_){} }, 100);
}

function closeReader() {
    if (typeof resetCaptureRelayPreview === 'function') resetCaptureRelayPreview();
    const previousEmailId = currentEmailId;
    document.getElementById('emailViewer').classList.add('hidden');
    document.getElementById('emptyReader').classList.remove('hidden');
    document.getElementById('emailListPane').classList.remove('hidden');
    document.getElementById('readingPane').classList.remove('mobile-reader-open');
    document.getElementById('viewSubject').textContent = 'No email selected';
    document.getElementById('viewSender').textContent = '';
    document.getElementById('viewDate').textContent = '';
    document.getElementById('viewRecipients').textContent = '';
    document.getElementById('viewCaptureEnvelope')?.remove();
    document.getElementById('viewLabels').replaceChildren();
    document.getElementById('attachmentsBar').replaceChildren();
    document.getElementById('imagesBlockedBar').classList.add('hidden');
    _revokeRemoteImageUrls();
    const iframe = document.getElementById('emailIframe');
    const doc = iframe.contentDocument || iframe.contentWindow.document;
    doc.open();
    doc.write('<!DOCTYPE html><html><body></body></html>');
    doc.close();
    currentEmailId = null; currentEmail = null;
    if (typeof _syncActiveEmailRow === 'function') {
        _syncActiveEmailRow(previousEmailId, null);
    }
}

async function toggleReadStatus() {
    requirePermission('write');
    if (!currentEmail) return;
    const message = currentEmail;
    const nv = !message.is_read;
    await mutateLocalMessage(message, '/read', { method: 'PATCH', body: JSON.stringify({ is_read: nv }) });
    if (currentEmailId !== message.id) return;
    currentEmail.is_read = nv;
    const idx = emails.findIndex(e => e.id === currentEmail.id);
    if (idx >= 0) emails[idx].is_read = nv ? 1 : 0;
    updateReadBtn();
    renderEmailList();
}

function updateReadBtn() {
    const btn = document.getElementById('readBtn');
    if (!currentEmail) return;
    if (currentEmail.is_read) {
        btn.innerHTML = '<i class="fas fa-envelope"></i>';
        btn.title = 'Mark as unread';
    } else {
        btn.innerHTML = '<i class="fas fa-envelope-open"></i>';
        btn.title = 'Mark as read';
    }
}

async function toggleFlag() {
    requirePermission('write');
    if (!currentEmail) return;
    const message = currentEmail;
    const nv = !message.is_flagged;
    await mutateLocalMessage(message, '/flag', { method: 'PATCH', body: JSON.stringify({ is_flagged: nv }) });
    if (currentEmailId !== message.id) return;
    currentEmail.is_flagged = nv;
    const idx = emails.findIndex(e => e.id === currentEmail.id);
    if (idx >= 0) emails[idx].is_flagged = nv ? 1 : 0;
    // Update star button directly
    document.getElementById('flagBtn').innerHTML = nv
        ? '<i class="fas fa-star text-yellow-400"></i>'
        : '<i class="fas fa-star"></i>';
    renderEmailList();
}

async function deleteCurrentEmail() {
    requirePermission(currentEmail?.folder === 'Trash' ? 'purge' : 'write');
    if (!currentEmail) return;
    try {
        if (currentEmail.folder === 'Trash') {
            if (!await previewAndApplyPurge({ message_ids: [currentEmail.id] })) return;
        } else {
            await mutateLocalMessage(currentEmail, '/trash', { method: 'PATCH' });
            setStatus('Moved to Trash. Restore returns it to its previous folder.');
        }
        closeReader(); loadEmails(); setTimeout(() => loadFolders(), 0);
    } catch (err) {
        setStatus('Error: ' + err.message);
    }
}

async function markSpamCurrentEmail() {
    requirePermission('write');
    if (!currentEmail) return;
    await mutateLocalMessage(currentEmail, '/spam', { method: isDelegatedClient() ? 'POST' : 'PATCH' });
    setStatus('Marked as spam.');
    closeReader(); loadEmails(); setTimeout(() => loadFolders(), 0);
}

async function restoreCurrentEmail() {
    requirePermission('write');
    if (!currentEmail) return;
    const result = await mutateLocalMessage(currentEmail, '/restore', { method: 'POST' });
    setStatus(result.restore_fallback ? 'Original folder unavailable; restored to Inbox.' : `Restored to ${result.folder}.`);
    closeReader(); loadEmails(); setTimeout(() => loadFolders(), 0);
}
