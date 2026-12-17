const english = document.documentElement.lang === 'en';
for (const button of document.querySelectorAll('[data-copy]')) {
  const originalLabel = button.textContent;
  button.hidden = false;
  button.addEventListener('click', async () => {
    const input = document.getElementById(button.dataset.copy);
    const status = document.getElementById('copy-status');
    if (!(input instanceof HTMLTextAreaElement)) return;
    input.focus();
    input.select();
    input.setSelectionRange(0, input.value.length);
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(input.value);
      status.textContent = english ? 'The full SHA-256 checksum was copied to the clipboard.' : 'A teljes SHA-256 ellenőrzőösszeg a vágólapra került.';
      button.textContent = english ? 'Copied' : 'Másolva';
    } catch {
      status.textContent = english ? 'Checksum selected. Press Ctrl+C or use your device’s copy command.' : 'Az ellenőrzőösszeg kijelölve. Másold a Ctrl+C vagy a készülék másolás parancsával.';
      button.textContent = english ? 'Selected' : 'Kijelölve';
    }
    setTimeout(() => { button.textContent = originalLabel; }, 2400);
  });
}
