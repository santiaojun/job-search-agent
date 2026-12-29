// Synthetic ATS behaviour for offline tests. Submitting POSTs the form to the local test server, then shows a
// confirmation page (or, with ?mode=unknown, a page without one; with ?mode=error, a validation error).
(function () {
  const mode = new URLSearchParams(location.search).get('mode') || 'ok';
  const form = document.querySelector('form');
  if (!form) return;
  form.addEventListener('submit', async function (e) {
    e.preventDefault();
    await fetch('/submit', {method: 'POST', body: new FormData(form)});
    if (mode === 'error') {
      const p = document.createElement('p'); p.className = 'error'; p.textContent = 'Please fix the errors above.';
      form.appendChild(p); return;
    }
    document.body.innerHTML = mode === 'unknown'
      ? '<main><p>Processing... please wait.</p></main>'
      : '<main><h1>' + (window.CONFIRM_TEXT || 'Thank you for applying.') + '</h1></main>';
  });
})();
