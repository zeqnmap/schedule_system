const fs = require('node:fs');

function loadSchedulePage(window) {
  // The tests provide fetch responses and exercise the scripts for the calendar itself.
  const layoutScripts = new Set(['/js/csrf.js', '/js/auth.js', '/js/app-nav.js']);
  const scripts = [...window.document.querySelectorAll('script[src]')]
    .map(script => new URL(script.src).pathname)
    .filter(path => !layoutScripts.has(path));
  window.eval(scripts.map(path => fs.readFileSync(`frontend${path}`, 'utf8')).join('\n;\n'));
}

module.exports = { loadSchedulePage };
