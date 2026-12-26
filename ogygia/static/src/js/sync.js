// ── sync ─────────────────────────────────────────────────────────────

let syncPollTimer = null;
let syncPollRequestActive = false;
let syncProgressHideTimer = null;
let syncPollingEnabled = false;
let syncWasInProgress = false;
let lastIdleJob = null;

function formatSyncDuration(seconds) {
    const value = Math.max(0, Math.round(Number(seconds) || 0));
    if (value < 60) return `${value}s`;
    const minutes = Math.floor(value / 60);
    const remainder = value % 60;
    if (minutes < 60) return remainder ? `${minutes}m ${remainder}s` : `${minutes}m`;
    const hours = Math.floor(minutes / 60);
    const minuteRemainder = minutes % 60;
    return minuteRemainder ? `${hours}h ${minuteRemainder}m` : `${hours}h`;
}

function setSyncControlsRunning(running) {
    document.getElementById('syncIcon').classList.toggle('spinner', running);
    updateCaptureSyncControl(running);
}
function updateCaptureSyncControl(running = syncWasInProgress) {
    const captureOnly = filterAccountId != null
        ? accounts.some(account => Number(account.id) === Number(filterAccountId) && account.source_kind === 'smtp_capture')
        : accounts.length > 0 && accounts.every(account => account.source_kind === 'smtp_capture');
    const button = document.getElementById('syncBtn');
    if (!button) return;
    button.disabled = Boolean(running || captureOnly || !hasPermission('sync'));
    button.title = captureOnly ? 'SMTP test mail arrives directly; no IMAP sync is needed' : 'Sync emails';
}

function renderSyncProgress(progress, inProgress = true) {
    const panel = document.getElementById('syncProgressPanel');
    if (!progress) {
        if (!inProgress) panel.classList.add('hidden');
        return;
    }

    if (syncProgressHideTimer) {
        clearTimeout(syncProgressHideTimer);
        syncProgressHideTimer = null;
    }
    panel.classList.remove('hidden');

    const phaseLabels = {
        queued: 'Waiting to start',
        connecting: 'Connecting to IMAP',
        selecting: 'Opening mailbox',
        mailbox_identity_reset: 'Mailbox identity changed',
        scanning: 'Comparing remote and local messages',
        downloading: 'Downloading missing messages',
        post_processing: 'Applying post-sync actions',
        folder_complete: 'Mailbox complete',
        folder_error: 'Mailbox failed; continuing',
        account_error: 'Account failed; continuing',
        account_complete: 'Account complete',
        complete: 'Sync complete',
        complete_with_warnings: 'Sync complete with warnings',
        failed: 'Sync failed',
        stopping: 'Stopping after the current message',
        cancelled: 'Sync stopped',
        interrupted: 'Sync interrupted by restart',
    };

    const accountIndex = Number(progress.account_index || 0);
    const accountTotal = Number(progress.account_total || 0);
    const folderIndex = Number(progress.folder_index || 0);
    const folderTotal = Number(progress.folder_total || 0);
    const messageIndex = Number(progress.message_index || 0);
    const messageTotal = Number(progress.message_total || 0);
    const mailboxMessages = progress.mailbox_messages === null || progress.mailbox_messages === undefined
        ? null
        : Number(progress.mailbox_messages);
    const scanLimit = Number(progress.scan_limit || 0);

    const summary = [];
    if (progress.account_name) {
        const accountPosition = accountTotal > 0 ? ` ${accountIndex}/${accountTotal}` : '';
        summary.push(`Account${accountPosition}: ${progress.account_name}`);
    }
    if (progress.folder) {
        const folderPosition = folderTotal > 0 ? ` ${folderIndex}/${folderTotal}` : '';
        summary.push(`Mailbox${folderPosition}: ${progress.folder}`);
    }
    if (messageTotal > 0) summary.push(`Email ${messageIndex}/${messageTotal}`);
    document.getElementById('syncProgressSummary').textContent = summary.join(' • ') || 'Preparing sync…';

    const detail = [phaseLabels[progress.phase] || 'Syncing'];
    if (progress.phase === 'scanning' && Number.isFinite(mailboxMessages) && mailboxMessages >= 0) {
        if (scanLimit > 0) {
            detail.push(`${Math.min(scanLimit, mailboxMessages)} newest of ${mailboxMessages}`);
        } else {
            detail.push(`${mailboxMessages} messages`);
        }
    }
    if (Number(progress.downloaded) > 0) detail.push(`${progress.downloaded} new`);
    if (Number(progress.failed) > 0) detail.push(`${progress.failed} failed`);
    if (progress.error) detail.push(String(progress.error));
    document.getElementById('syncProgressDetail').textContent = detail.join(' • ');

    const warningPanel = document.getElementById('syncIdentityWarning');
    const identityWarnings = (progress.warnings || []).filter(
        warning => warning.warning_code === 'uidvalidity_changed'
    );
    if (progress.warning_code === 'uidvalidity_changed' && !identityWarnings.length) {
        identityWarnings.push(progress);
    }
    warningPanel.textContent = identityWarnings.map(warning =>
        `${warning.account_name || 'Account'} / ${warning.folder || 'Mailbox'}: ` +
        'The server changed this mailbox identity. Existing vault emails were kept. ' +
        'Emails from the rebuilt mailbox are downloaded separately and may appear as copies.'
    ).join('\n');
    warningPanel.classList.toggle('hidden', identityWarnings.length === 0);

    const timing = [];
    if (progress.elapsed_seconds !== null && progress.elapsed_seconds !== undefined) {
        timing.push(`${formatSyncDuration(progress.elapsed_seconds)} elapsed`);
    }
    if (progress.eta_seconds !== null && progress.eta_seconds !== undefined && inProgress) {
        timing.push(`~${formatSyncDuration(progress.eta_seconds)} left in mailbox`);
    } else if (inProgress && progress.phase === 'scanning') {
        timing.push('estimating…');
    }
    document.getElementById('syncProgressTiming').textContent = timing.join(' • ');

    const percent = Number(progress.percent);
    const knownPercent = Number.isFinite(percent) && progress.percent !== null;
    const bar = document.getElementById('syncProgressBar');
    bar.style.width = `${knownPercent ? Math.max(0, Math.min(100, percent)) : (inProgress ? 4 : 0)}%`;
    bar.classList.toggle('animate-pulse', inProgress && !knownPercent);
}

function countSyncDownloads(result) {
    if (!result || typeof result !== 'object') return 0;
    let total = 0;
    for (const [key, value] of Object.entries(result)) {
        if (key === 'account_id' || key.startsWith('_')) continue;
        if (typeof value === 'number') total += value;
        else if (value && typeof value === 'object') total += countSyncDownloads(value);
    }
    return total;
}

function showSyncResultStatus(result) {
    if (!result) return;
    if (result.error) setStatus('Sync failed: ' + result.error);
    else if (Array.isArray(result._warnings) && result._warnings.length) {
        setStatus(`Sync complete with ${result._warnings.length} warning(s): ${countSyncDownloads(result)} new message(s)`);
    } else {
        setStatus(`Sync complete: ${countSyncDownloads(result)} new message(s)`);
    }
}

function scheduleSyncPoll(delayMs = 2000) {
    if (!syncPollingEnabled) return;
    if (syncPollTimer) clearTimeout(syncPollTimer);
    syncPollTimer = setTimeout(pollSync, delayMs);
}

function resumeSyncIfActive(status) {
    if (!hasPermission('read') && !hasPermission('sync')) return false;
    syncPollingEnabled = true;
    syncWasInProgress = !!status?.sync_in_progress;
    if (syncWasInProgress) {
        setSyncControlsRunning(true);
        renderSyncProgress(status.sync_progress || status.progress, true);
        pollSync();
    } else {
        const progress = status?.sync_progress || status?.progress;
        if (progress?.warnings?.some(warning => warning.warning_code === 'uidvalidity_changed')) {
            renderSyncProgress(progress, false);
        }
        scheduleSyncPoll(15000);
    }
    return syncWasInProgress;
}

async function syncNow() {
    requirePermission('sync');
    const selected = accounts.filter(account => filterAccountId == null || Number(account.id) === Number(filterAccountId));
    if (selected.length && selected.every(account => account.source_kind === 'smtp_capture')) { setStatus('SMTP test mail arrives directly; no IMAP sync is needed.'); updateCaptureSyncControl(); return; }
    const generation = clientLifecycleGeneration;
    syncPollingEnabled = true;
    syncWasInProgress = true;
    setSyncControlsRunning(true);
    renderSyncProgress({ phase: 'queued', elapsed_seconds: 0 }, true);
    setStatus('Syncing…');
    try {
        const body = filterAccountId ? { account_id: filterAccountId } : {};
        await api('/sync', { method: 'POST', body: JSON.stringify(body) });
        pollSync();
    } catch (err) {
        if (generation !== clientLifecycleGeneration) return;
        syncWasInProgress = false;
        setStatus('Sync error: ' + err.message);
        setSyncControlsRunning(false);
        renderSyncProgress({ phase: 'failed', error: err.message, elapsed_seconds: 0 }, false);
        scheduleSyncPoll(2000);
    }
}

async function pollSync() {
    if (!hasPermission('read') && !hasPermission('sync')) { syncPollingEnabled = false; return; }
    const generation = clientLifecycleGeneration;
    if (!syncPollingEnabled) return;
    if (syncPollRequestActive) return;
    if (syncPollTimer) {
        clearTimeout(syncPollTimer);
        syncPollTimer = null;
    }
    syncPollRequestActive = true;
    try {
        const data = await api('/sync/status');
        if (typeof renderWorkspaceJobControls === 'function' && data.job) renderWorkspaceJobControls(data.job);
        if (hasPermission('read') && typeof refreshWorkspaceActivity === 'function') refreshWorkspaceActivity();
        const hasIdentityWarning = data.progress?.warnings?.some(
            warning => warning.warning_code === 'uidvalidity_changed'
        );
        if (data.in_progress || syncWasInProgress || hasIdentityWarning) {
            renderSyncProgress(data.progress, data.in_progress);
        }
        document.getElementById('syncStatus').textContent = data.in_progress ? 'Syncing…' : '';
        if (data.in_progress) {
            syncWasInProgress = true;
            setSyncControlsRunning(true);
            scheduleSyncPoll();
            return;
        }
        setSyncControlsRunning(false);
        if (data.job?.initiator?.type === 'idle' && data.job.id !== lastIdleJob) {
            lastIdleJob = data.job.id;
            if (!syncWasInProgress && hasPermission('read') && countSyncDownloads(data.last_result) > 0) {
                showSyncResultStatus(data.last_result);
                loadEmails(); loadFolders(); loadLabels();
            }
        }
        if (!syncWasInProgress) {
            if (!hasIdentityWarning && !document.getElementById('syncIdentityWarning').classList.contains('hidden')) {
                renderSyncProgress(data.progress, false);
                document.getElementById('syncProgressPanel').classList.add('hidden');
                showSyncResultStatus(data.last_result);
            }
            scheduleSyncPoll(15000);
            return;
        }
        syncWasInProgress = false;
        showSyncResultStatus(data.last_result);
        if (!hasIdentityWarning) {
            syncProgressHideTimer = setTimeout(() => {
                document.getElementById('syncProgressPanel').classList.add('hidden');
            }, 5000);
        }
        if (hasPermission('read')) { loadEmails(); loadFolders(); loadLabels(); }
        scheduleSyncPoll(15000);
    } catch (err) {
        if (generation !== clientLifecycleGeneration) return;
        if (err.status === 401 || err.status === 403) { syncPollingEnabled = false; setStatus('Sync status denied: ' + err.message); return; }
        setStatus('Sync status unavailable; retrying…');
        scheduleSyncPoll(syncWasInProgress ? 2000 : 15000);
    } finally {
        if (generation === clientLifecycleGeneration) syncPollRequestActive = false;
    }
}

function resetSyncUi() {
    lastIdleJob = null;
    syncPollRequestActive = false;
    syncPollingEnabled = false;
    syncWasInProgress = false;
    if (syncPollTimer) clearTimeout(syncPollTimer);
    if (syncProgressHideTimer) clearTimeout(syncProgressHideTimer);
    syncPollTimer = null;
    syncProgressHideTimer = null;
    setSyncControlsRunning(false);
    document.getElementById('syncStatus').textContent = '';
    document.getElementById('syncProgressPanel').classList.add('hidden');
}


// ── Keyboard shortcuts ───────────────────────────────────────────────

document.addEventListener('keydown', (e) => {
    if (e.defaultPrevented) return;
    if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA' || e.target.tagName === 'SELECT') return;
    if (e.key === 'Escape') {
        closeReader(); closeAccountsModal();
        ['changePasswordModal','rawHeadersModal','threadModal','newFolderModal','filtersModal','moveToMenu','addLabelModal'].forEach(closeModal);
    }
    if (hasPermission('read') && (e.key === 'j' || e.key === 'k')) {
        const idx = emails.findIndex(em => em.id === currentEmailId);
        if (e.key === 'j' && idx < emails.length - 1) openEmail(emails[idx + 1].id);
        if (e.key === 'k' && idx > 0) openEmail(emails[idx - 1].id);
    }
    if (hasPermission('read') && e.key === 'r' && !e.ctrlKey && !e.metaKey) loadEmails();
    if (hasPermission('write') && e.key === 'e' && currentEmail) archiveCurrentEmail();
});
