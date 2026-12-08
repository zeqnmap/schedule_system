const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

for (const code of ['', '123456']) {
  test(`login form sends ${code ? 'the authenticator code' : 'no code when omitted'}`, async () => {
    const html = fs.readFileSync('frontend/html/login.html', 'utf8');
    const dom = new JSDOM(html, { url: 'http://localhost/html/login.html', runScripts: 'outside-only' });
    let payload;
    dom.window.fetch = async (url, options) => {
      assert.equal(url, '/auth/login');
      payload = JSON.parse(options.body);
      return { ok: false, status: 401, json: async () => ({ detail: 'test' }) };
    };
    const form = dom.window.document.getElementById('login-form');
    form.elements.login.value = 'test-user';
    form.elements.password.value = 'test-password';
    form.elements.code.value = code;
    dom.window.eval(fs.readFileSync('frontend/js/login.js', 'utf8'));
    form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }));
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(payload, { login: 'test-user', password: 'test-password', code: code || null });
    dom.window.close();
  });
}
