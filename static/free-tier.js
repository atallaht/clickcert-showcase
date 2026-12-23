(() => {
  const dialog = document.getElementById('upgrade-dialog');
  const trigger = document.getElementById('upgrade-open');
  const back = document.getElementById('upgrade-back');
  const fallback = document.getElementById('upgrade-back-fallback');
  if (!dialog || !trigger || !back || !fallback) return;
  const goBack = () => window.location.assign(back.dataset.returnUrl);
  fallback.hidden = true;
  back.hidden = false;
  back.addEventListener('click', goBack);
  trigger.addEventListener('click', () => dialog.showModal());
  dialog.addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    const items = [...dialog.querySelectorAll('a[href]:not([hidden]), button:not([disabled]):not([hidden])')];
    const first = items[0], last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault(); last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault(); first.focus();
    }
  });
  dialog.addEventListener('cancel', event => {
    event.preventDefault();
    goBack();
  });
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) goBack();
  });
  dialog.showModal();
  back.focus();
})();
