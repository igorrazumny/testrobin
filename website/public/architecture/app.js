// Progressive disclosure: the overview is shown on load; clicking a card
// reveals the detail sections and scrolls to the chosen one.
(function () {
  var page = document.querySelector('.pd-page');
  if (!page) return;

  function reveal(targetId) {
    page.classList.add('revealed');
    var el = targetId && document.getElementById(targetId);
    if (el) {
      // Let the sections paint before scrolling to the target.
      requestAnimationFrame(function () {
        el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    }
  }

  document.querySelectorAll('.pd-card').forEach(function (card) {
    card.addEventListener('click', function (e) {
      e.preventDefault();
      reveal(card.getAttribute('data-target'));
    });
  });
})();

// The app's state next to Log in in the masthead (REQ-593; REQ-594 clause 1): the same
// endpoint, labels and rules as the site's nav (components/AppState.tsx). Reading it
// never wakes the app; an error, a timeout or an unknown state shows nothing.
(function () {
  var el = document.getElementById('app-state');
  if (!el || !window.fetch || !window.AbortController) return;
  var LABELS = {
    asleep: 'App asleep',
    waking: 'App waking up',
    awake: 'App awake',
    'going-to-sleep': 'App going to sleep'
  };

  function show(state) {
    // A string check first: a key lookup would turn ["awake"] into "awake".
    if (typeof state !== 'string' || !Object.prototype.hasOwnProperty.call(LABELS, state)) {
      el.hidden = true;
      return;
    }
    el.setAttribute('data-state', state);
    el.querySelector('.app-state-label').textContent = LABELS[state];
    el.hidden = false;
  }

  function read() {
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, 5000);
    fetch('https://app.testrobin.ai/_wake/status', { signal: ctrl.signal })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { show(d && d.state); }, function () { show(null); })
      .then(function () { clearTimeout(timer); });
  }

  read();
  setInterval(function () { if (document.visibilityState === 'visible') read(); }, 30000);
})();
