const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('a username containing HTML is displayed as text, not executed', async () => {
  const dom = new JSDOM('<!doctype html><body><nav></nav></body>', {
    url: 'http://localhost/html/index.html', runScripts: 'outside-only',
  });
  const payload = '<img src=x onerror="window.xssExecuted=true">';
  dom.window.fetch = async () => ({ ok: true, json: async () => ({ login: payload, role: 'owner' }) });
  dom.window.eval(fs.readFileSync('frontend/js/app-nav.js', 'utf8'));
  await new Promise(resolve => setImmediate(resolve));
  const nav = dom.window.document.querySelector('nav');
  assert.equal(nav.querySelector('[data-user-login]').textContent, payload);
  assert.equal(nav.querySelector('img'), null);
  assert.equal(dom.window.xssExecuted, undefined);
  dom.window.close();
});
