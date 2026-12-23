// Profile page: file picker trigger (styled button opens the hidden native
// input), shows the chosen filename, and enables Upload once a file is picked.
(function () {
  var input = document.getElementById("photo-input");
  var trigger = document.getElementById("photo-trigger");
  var label = document.getElementById("file-name");
  var upload = document.getElementById("upload-btn");
  if (!input || !trigger || !label || !upload) return;

  trigger.addEventListener("click", function () { input.click(); });
  input.addEventListener("change", function () {
    var f = input.files && input.files[0];
    if (f) {
      label.textContent = f.name;
      label.classList.remove("placeholder");
      upload.disabled = false;
    } else {
      label.textContent = "Choose a photo…";
      label.classList.add("placeholder");
      upload.disabled = true;
    }
  });
})();