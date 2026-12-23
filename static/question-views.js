// Display acknowledgements only: never scan the hidden mock question list.
(function () {
  var saved = {}, pending = {};
  var status = document.getElementById('view-status');
  function updateStatus() {
    if (!status) return;
    status.hidden = Object.keys(pending).length === 0;
    status.textContent = status.hidden ? '' : 'Question view not recorded. It may repeat in a future mock exam. ';
    if (!status.hidden) {
      var retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = 'Retry view tracking';
      retry.addEventListener('click', function () {
        Object.keys(pending).forEach(function (key) {
          var item = pending[key];
          window.recordQuestionView(item.url, item.values);
        });
      });
      status.appendChild(retry);
    }
  }
  window.recordQuestionView = function (url, values) {
    if (document.hidden) return;
    var key = url + ':' + values.qid;
    if (saved[key]) return;
    var body = new URLSearchParams(values);
    body.set('csrf_token', document.querySelector('meta[name="csrf-token"]').content);
    fetch(url, {method: 'POST', body: body, credentials: 'same-origin', keepalive: true})
      .then(function (response) {
        if (!response.ok || response.redirected) throw new Error('View not saved');
        return response.json();
      }).then(function (data) {
        if (data.status !== 'saved') throw new Error('View not saved');
        saved[key] = true;
        delete pending[key];
        updateStatus();
      }).catch(function () {
        pending[key] = {url: url, values: values};
        updateStatus();
      });
  };
})();
