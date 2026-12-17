// Archive UI keeps only transient input secrets; durable jobs live encrypted on the server.
let archiveView = null;
function archiveCurrent(view) { return Boolean(view && archiveView === view && view.generation === clientLifecycleGeneration && view.panel.isConnected && settingsState?.tab === 'archive'); }
function resetArchiveView() {
    const view = archiveView; archiveView = null;
    if (!view) return;
    view.abort.abort(); clearTimeout(view.timer);
    view.panel.querySelectorAll('input').forEach(input => { input.value = ''; });
    view.panel.replaceChildren();
}
function showVaultTransferDialog() {
    if (!['backup','restore'].some(hasVaultTransferPermission)) requireVaultTransferPermission('restore');
    return showSettings('archive');
}
function archiveField(parent,label,type = 'text',value = '') {
    const input = workspaceField(parent,'',label,value,type); input.autocomplete = 'off'; return input;
}
function archiveAction(view,parent,label,grant,action) {
    const button = workspaceButton(label,async () => {
        requirePermission(grant); if (!archiveCurrent(view) || button.disabled) return;
        button.disabled = true;
        try { await action(); }
        catch (error) { if (archiveCurrent(view) && !isAbortError(error)) view.status.textContent = error.message; }
        finally { if (archiveCurrent(view)) button.disabled = !hasPermission(grant); }
    },grant); parent.append(button); return button;
}
async function archiveRequest(view,path,options = {}) {
    if (!archiveCurrent(view)) { const error = new Error('Archive view changed.'); error.name = 'AbortError'; throw error; }
    const result = await api(path,{...options,signal:view.abort.signal});
    if (!archiveCurrent(view)) { const error = new Error('Archive view changed.'); error.name = 'AbortError'; throw error; }
    return result;
}
async function renderArchiveSettings(panel) {
    if (archiveCurrent(archiveView)) return;
    resetArchiveView(); panel.replaceChildren();
    const view = {panel,generation:clientLifecycleGeneration,abort:new AbortController(),timer:null,restore:null,jobs:new Map(),running:new Set(),uploads:new Set()}; archiveView = view;
    view.status = workspaceNode('p','','text-sm text-gray-300 my-3'); view.status.setAttribute('role','status'); view.status.setAttribute('aria-live','polite'); panel.append(view.status);
    panel.append(workspaceNode('p','Selected mail archives and downloaded EML/MBOX/ZIP files contain readable mail. The server stages uploads encrypted. Encrypted backups use a separate password.','text-sm text-gray-400 mb-4'));
    if (hasPermission('import')) renderArchiveImport(view);
    if (hasPermission('read')) {
        const section = workspaceNode('section',null,'border-t border-gray-700 mt-5 pt-4'); panel.append(section);
        section.append(workspaceNode('h3','Export mail','font-semibold mb-2'));
        section.append(workspaceNode('p','Quick exports in the mail toolbar preserve their current folder/account selection (up to 1,000 messages). Original MIME stays original; older reconstructed messages remain labelled. TXT is for reading, not lossless re-import.','text-sm text-gray-400'));
        renderArchiveExport(view,section);
    }
    if (['backup','restore'].some(hasVaultTransferPermission)) renderArchiveRecovery(view);
    if (hasPermission('import')) await loadArchiveImportJobs(view);
}
function renderArchiveImport(view) {
    const section = workspaceNode('section'); view.panel.append(section);
    section.append(workspaceNode('h3','Import mail archive','font-semibold mb-3'));
    const file = archiveField(section,'Choose EML, MBOX or Ogygia EML-ZIP','file'); file.id = 'archiveImportFile'; file.accept = '.eml,.mbox,.zip,message/rfc822,application/mbox,application/zip';
    const format = workspaceSelect(section,'archiveImportFormat','Format',[['eml','EML'],['mbox','MBOX'],['eml-zip','Ogygia EML-ZIP']]);
    const target = workspaceSelect(section,'archiveImportAccount','Target account',accounts.map(a=>[String(a.id),a.name || 'Account ' + a.id]),String(filterAccountId || accounts[0]?.id || ''));
    const folder = archiveField(section,'Local destination folder','text','Imported'); folder.id = 'archiveImportFolder';
    section.append(workspaceNode('p','Import writes local mail only. Source account IDs are never used as targets. No provider connection, credentials or sending tasks are imported. Maximum input 128 MiB, 10,000 messages; each MIME message up to 8 MiB.','text-xs text-gray-400 mb-3'));
    const previewButton = archiveAction(view,section,'Upload and preview','import',async () => {
        const selected = file.files?.[0]; if (!selected) throw new Error('Choose an archive file.');
        if (!selected.size || selected.size > 128*1024*1024) throw new Error('Choose a nonempty archive up to 128 MiB.');
        const accountId = Number(target.value);
        if (!accounts.some(a=>Number(a.id) === accountId)) throw permissionError('Choose an allowed target account.');
        if (!folder.value.trim()) throw new Error('Choose a local destination folder.');
        let job = await archiveRequest(view,'/archive/imports',{method:'POST',body:JSON.stringify({format:format.value,filename:selected.name,bytes:selected.size,sha256:null,account_id:accountId,folder:folder.value.trim()})});
        view.jobs.set(job.id,job); view.uploads.add(job.id); renderArchiveImportJobs(view);
        try {
        for (let offset = 0; offset < selected.size; offset += 1024*1024) {
            requirePermission('import');
            job = await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/chunks?offset=${offset}`,{method:'PUT',headers:{'Content-Type':'application/octet-stream'},body:selected.slice(offset,offset+1024*1024)});
            view.jobs.set(job.id,job); renderArchiveImportJobs(view);
        }
        job = await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/preview`,{method:'POST'});
        view.jobs.set(job.id,job); file.value = ''; renderArchiveImportJobs(view); driveArchiveImport(view,job.id);
        } finally { view.uploads.delete(job.id); if (archiveCurrent(view)) renderArchiveImportJobs(view); }
    });
    previewButton.id = 'archiveImportPreview';
    archiveAction(view,section,'Refresh server jobs','import',()=>loadArchiveImportJobs(view));
    view.jobList = workspaceNode('div',null,'space-y-3 my-4'); view.jobList.id = 'archiveImportJobs'; section.append(view.jobList);
}
async function loadArchiveImportJobs(view) {
    requirePermission('import'); const result = await archiveRequest(view,'/archive/imports');
    view.jobs = new Map((result.jobs || []).map(job=>[job.id,job])); renderArchiveImportJobs(view);
    for (const job of view.jobs.values()) if (['previewing','importing'].includes(job.status)) driveArchiveImport(view,job.id);
}
function renderArchiveImportJobs(view) {
    if (!archiveCurrent(view)) return;
    view.jobList.replaceChildren();
    for (const job of view.jobs.values()) {
        const row = workspaceNode('section',null,'border border-gray-700 rounded p-3'); row.dataset.jobId = job.id;
        row.append(workspaceNode('h4',`${job.filename || 'Archive'} · ${job.status}`,'font-medium'));
        row.append(workspaceNode('p',`Target account ${job.account_id} / ${job.folder} · uploaded ${job.uploaded_bytes || 0}/${job.total_bytes || 0} bytes · processed ${job.processed || 0}/${job.total || 0} · new ${job.new || 0} · duplicate ${job.duplicates || 0} · invalid ${job.invalid || 0} · reconstructed ${job.reconstructed || 0} · imported ${job.imported || 0}`,'text-xs text-gray-300 my-2'));
        if (job.sha256) row.append(workspaceNode('p','Accepted SHA256: ' + job.sha256,'text-xs text-gray-400 break-all'));
        if (job.error) row.append(workspaceNode('p',String(job.error),'text-xs text-red-300'));
        for (const error of (job.errors || []).slice(0,10)) row.append(workspaceNode('p',typeof error === 'string' ? error : JSON.stringify(error),'text-xs text-red-300'));
        if (job.status === 'ready') archiveAction(view,row,'Import previewed messages','import',async () => {
            // This is the only import-commit action. Preview and progress never commit.
            const updated = await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/commit`,{method:'POST'});
            view.jobs.set(job.id,updated); renderArchiveImportJobs(view); driveArchiveImport(view,job.id);
        });
        if (!['completed','cancelled'].includes(job.status)) archiveAction(view,row,'Cancel job','import',async () => {
            const updated = await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/cancel`,{method:'POST'}); view.jobs.set(job.id,updated); renderArchiveImportJobs(view);
        });
        if (['failed','cancelled'].includes(job.status)) archiveAction(view,row,'Resume accepted server work','import',async () => {
            const updated = await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/retry`,{method:'POST'}); view.jobs.set(job.id,updated); renderArchiveImportJobs(view); driveArchiveImport(view,job.id);
        });
        if (job.status === 'uploading' && !view.uploads.has(job.id)) {
            const resumeFile = archiveField(row,'Reselect the same local file to resume upload','file'); resumeFile.accept='.eml,.mbox,.zip';
            archiveAction(view,row,'Resume upload and preview','import',async () => {
                const selected=resumeFile.files?.[0];
                if (!selected || selected.size !== job.total_bytes || selected.name !== job.filename) throw new Error('Choose the same filename and size. The server also verifies every previously accepted chunk.');
                let updated=job; view.uploads.add(job.id); renderArchiveImportJobs(view);
                try {
                for (let offset=0;offset<selected.size;offset+=1024*1024) {
                    updated=await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/chunks?offset=${offset}`,{method:'PUT',headers:{'Content-Type':'application/octet-stream'},body:selected.slice(offset,offset+1024*1024)});
                    view.jobs.set(job.id,updated); renderArchiveImportJobs(view);
                }
                updated=await archiveRequest(view,`/archive/imports/${encodeURIComponent(job.id)}/preview`,{method:'POST'});
                view.jobs.set(job.id,updated); renderArchiveImportJobs(view); driveArchiveImport(view,job.id);
                } finally { view.uploads.delete(job.id); if (archiveCurrent(view)) renderArchiveImportJobs(view); }
            });
        }
        view.jobList.append(row);
    }
}
async function driveArchiveImport(view,id) {
    if (view.running.has(id)) return; view.running.add(id);
    try {
        while (archiveCurrent(view) && ['previewing','importing'].includes(view.jobs.get(id)?.status)) {
            const phase = view.jobs.get(id).status;
            const job = await archiveRequest(view,`/archive/imports/${encodeURIComponent(id)}`);
            view.jobs.set(id,job); renderArchiveImportJobs(view);
            if (phase === 'importing' && job.status === 'completed') await archiveImportCompleted(view,job);
            // Accepted work belongs to the server; this view only observes it.
            if (['previewing','importing'].includes(job.status)) await new Promise(resolve => setTimeout(resolve,1000));
        }
    } catch (error) { if (archiveCurrent(view) && !isAbortError(error)) view.status.textContent = 'Progress display interrupted. Server work continues; refresh jobs to recover accepted state: ' + error.message; }
    finally { view.running.delete(id); }
}
async function archiveImportCompleted(view,job) {
    if (!archiveCurrent(view)) return;
    const message = `Archive import complete: ${job.imported || 0} imported, ${job.duplicates || 0} duplicates, ${job.invalid || 0} invalid. Local folder: ${job.folder}.`;
    view.status.textContent = message;
    if (!hasPermission('read')) return;
    // Refresh the current mail view without resetting its query, page, reader,
    // account filter or selected messages. Outbound navigation stays intact.
    const refreshes = [loadFolders(),loadLabels()];
    if (!currentOutboundView) refreshes.push(loadEmails(false));
    await Promise.allSettled(refreshes);
    if (archiveCurrent(view) && hasPermission('read')) showWorkspaceNotice(message);
}
function renderArchiveRecovery(view) {
    const section = workspaceNode('section',null,'border-t border-gray-700 mt-5 pt-4'); view.panel.append(section);
    section.append(workspaceNode('h3','Encrypted backup and recovery','font-semibold mb-3'));
    section.append(workspaceNode('p','Restore creates a new vault. It never overwrites the current vault or switches your profile. Copied API keys are disabled; restored sending and synchronization work stays paused for review.','text-sm text-gray-400 mb-3'));
    const password = archiveField(section,'Backup password (at least 12 characters; separate from the live vault)','password'); password.id='archiveBackupPassword';
    if (hasVaultTransferPermission('backup')) archiveAction(view,section,'Create, verify and download backup','backup',async () => {
        requireVaultTransferPermission('backup'); if (password.value.length < 12) throw new Error('Use a backup password of at least 12 characters.');
        view.status.textContent = 'Creating and verifying encrypted backup…';
        const result = await archiveRequest(view,'/backups',{timeoutMs:600000,method:'POST',body:JSON.stringify({backup_password:password.value})});
        password.value = ''; view.status.textContent = `Verified ${result.bytes} bytes · SHA256 ${result.sha256}`;
        requireVaultTransferPermission('backup'); await downloadVaultBackup(result.id);
    });
    if (!hasVaultTransferPermission('restore')) return;
    const file = archiveField(section,'Encrypted backup to validate','file'); file.id='archiveRestoreFile'; file.accept = '.zip,application/zip';
    const name = archiveField(section,'New vault filename','text','restored.cbox'); name.id='archiveRestoreName';
    const newPassword = archiveField(section,'New vault password (at least 12 characters)','password'); newPassword.id='archiveRestorePassword';
    const summary = workspaceNode('p','','text-sm my-3'); summary.setAttribute('role','status'); section.append(summary);
    let validationToken = 0;
    const invalidate = () => { validationToken++; view.restore = null; commit.classList.add('hidden'); summary.textContent = ''; };
    const validate = archiveAction(view,section,'Validate backup','restore',async () => {
        requireVaultTransferPermission('restore'); invalidate(); const token = validationToken;
        if (!file.files?.[0]) throw new Error('Choose an encrypted backup file.');
        if (password.value.length < 12) throw new Error('Enter the backup password (at least 12 characters).');
        const form = new FormData(); form.append('file',file.files[0]); form.append('backup_password',password.value);
        view.status.textContent = 'Authenticating and validating backup…';
        const response = await apiFetch('/restores/validate',{timeoutMs:600000,method:'POST',body:form,signal:view.abort.signal});
        const result = await response.json();
        if (!archiveCurrent(view) || token !== validationToken) return;
        requireVaultTransferPermission('restore'); view.restore = result;
        summary.textContent = `Validated backup · ${result.bytes || 0} bytes · version ${result.format_version || result.version || 'verified'} · SHA256 ${result.sha256 || 'verified manifest'}. Choose a new filename and password, then explicitly restore.`;
        view.status.textContent = 'Validation complete. No vault has been restored.'; commit.classList.remove('hidden');
    });
    const commit = archiveAction(view,section,'Restore as new vault','restore',async () => {
        requireVaultTransferPermission('restore'); const validated = view.restore; if (!validated) throw new Error('Validate the backup first.');
        if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.cbox$/.test(name.value)) throw new Error('Use a new simple filename ending in .cbox.');
        if (newPassword.value.length < 12 || password.value.length < 12) throw new Error('Both passwords need at least 12 characters.');
        view.status.textContent = 'Creating isolated new vault…';
        const result = await archiveRequest(view,`/restores/${encodeURIComponent(validated.id)}/commit`,{timeoutMs:600000,method:'POST',body:JSON.stringify({vault_name:name.value,backup_password:password.value,new_password:newPassword.value})});
        invalidate(); password.value = ''; newPassword.value = ''; file.value = '';
        const recovery = result.recovery_summary || {};
        view.status.textContent = 'Restored ' + result.vault_name + '. Unlock the new vault separately. Review paused submissions (' + (recovery.paused_submissions || 0) + '), uncertain deliveries (' + (recovery.uncertain_submissions || 0) + ') and disabled schedules (' + (recovery.disabled_schedules || 0) + ') before explicitly resuming. Automatic sync and provider writes remain disabled.';
    }); commit.id='archiveRestoreCommit'; commit.classList.add('hidden'); validate.id='archiveRestoreValidate';
    for (const input of [file,password]) input.addEventListener('change',invalidate);
    archiveAction(view,section,'Check last validation / restore status','restore',async () => {
        requireVaultTransferPermission('restore'); if (!view.restore) throw new Error('Validate a backup in this view first.');
        const status = await archiveRequest(view,`/restores/${encodeURIComponent(view.restore.id)}`);
        summary.textContent = 'Server restore status: ' + status.status + (status.vault_name ? ' · ' + status.vault_name : '');
        if (status.status === 'committed') { commit.classList.add('hidden'); password.value=''; newPassword.value=''; }
    });
}
async function downloadVaultBackup(identity) {
    requireVaultTransferPermission('backup');
    const path = '/backups/' + encodeURIComponent(identity) + '/download';
    if (clientMode === 'local' && !remoteAccessToken) {
        const link = document.createElement('a'); link.href = API + path; link.download = 'ogygia-encrypted-backup.zip'; document.body.appendChild(link); link.click(); link.remove(); return;
    }
    await apiDownload(path,'ogygia-encrypted-backup.zip');
}
function renderArchiveExport(view,section) {
    const account = workspaceSelect(section,'archiveExportAccount','Export account',[['','All allowed accounts'],...accounts.map(a=>[String(a.id),a.name || 'Account '+a.id])],filterAccountId || '');
    const list = workspaceNode('div',null,'space-y-3 my-3'); list.id='archiveExportJobs'; section.append(list);
    view.exports = new Map(); view.exportList=list;
    archiveAction(view,section,'Create segmented EML-ZIP archive','read',async () => {
        const filters={all_folders:true}; if (account.value) filters.account_id=Number(account.value);
        const job=await archiveRequest(view,'/archive/exports',{method:'POST',body:JSON.stringify({filters})});
        view.exports.set(job.id,job); renderArchiveExportJobs(view); driveArchiveExport(view,job.id);
    });
    section.append(workspaceNode('p','Large exports contain independent EML-ZIP parts with SHA256 checksums (up to 10,000 messages / 256 MiB raw mail in total). Download every part. Each part can be imported separately.','text-xs text-gray-400 my-2'));
    archiveAction(view,section,'Refresh export jobs','read',()=>loadArchiveExportJobs(view));
    loadArchiveExportJobs(view).catch(error=>{if(archiveCurrent(view) && !isAbortError(error)) view.status.textContent=error.message;});
}
async function loadArchiveExportJobs(view) {
    requirePermission('read'); const result=await archiveRequest(view,'/archive/exports');
    view.exports=new Map((result.jobs || []).map(job=>[job.id,job])); renderArchiveExportJobs(view);
    for (const job of view.exports.values()) if(job.status==='exporting') driveArchiveExport(view,job.id);
}
function renderArchiveExportJobs(view) {
    if (!archiveCurrent(view)) return; view.exportList.replaceChildren();
    for (const job of view.exports.values()) {
        const row=workspaceNode('section',null,'border border-gray-700 rounded p-3'); row.dataset.jobId=job.id;
        row.append(workspaceNode('p',`${job.status} · ${job.processed || 0}/${job.total || 0} messages · ${job.exported_bytes || 0} raw bytes · ${job.reconstructed || 0} reconstructed`,'text-sm'));
        for (const part of job.parts || []) {
            row.append(workspaceNode('p',`Part ${part.ordinal} · ${part.messages} messages · SHA256 ${part.sha256}`,'text-xs text-gray-400 break-all'));
            archiveAction(view,row,'Download '+part.filename,'read',async()=>{
                requirePermission('read'); await apiDownload(`/archive/exports/${encodeURIComponent(job.id)}/parts/${Number(part.ordinal)}/download`,part.filename);
            });
        }
        if(job.status==='exporting') archiveAction(view,row,'Cancel export','read',async()=>{
            const updated=await archiveRequest(view,`/archive/exports/${encodeURIComponent(job.id)}/cancel`,{method:'POST'}); view.exports.set(job.id,updated); renderArchiveExportJobs(view);
        });
        if(['failed','cancelled'].includes(job.status)) archiveAction(view,row,'Resume export','read',async()=>{
            const updated=await archiveRequest(view,`/archive/exports/${encodeURIComponent(job.id)}/retry`,{method:'POST'}); view.exports.set(job.id,updated); renderArchiveExportJobs(view); driveArchiveExport(view,job.id);
        });
        view.exportList.append(row);
    }
}
async function driveArchiveExport(view,id) {
    const token='export:'+id; if(view.running.has(token)) return; view.running.add(token);
    try {
        while(archiveCurrent(view) && view.exports.get(id)?.status==='exporting') {
            const job=await archiveRequest(view,`/archive/exports/${encodeURIComponent(id)}`);
            view.exports.set(id,job); renderArchiveExportJobs(view); if(job.status==='exporting') await new Promise(resolve=>setTimeout(resolve,1000));
        }
    } catch(error) { if(archiveCurrent(view) && !isAbortError(error)) view.status.textContent='Progress display interrupted. Server export continues; refresh jobs to recover accepted state: '+error.message; }
    finally {view.running.delete(token);}
}
