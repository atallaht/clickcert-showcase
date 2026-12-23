(function () {
  var button = document.getElementById('copy-packet');
  var text = document.getElementById('packet-text');
  var status = document.getElementById('copy-status');
  button.addEventListener('click', function () {
    function fallback() { text.focus(); text.select(); status.textContent = 'Clipboard unavailable. Text selected: copy it manually.'; }
    if (!navigator.clipboard || !navigator.clipboard.writeText) { fallback(); return; }
    navigator.clipboard.writeText(text.value).then(function () { status.textContent = 'Packet copied.'; }, fallback);
  });
})();
