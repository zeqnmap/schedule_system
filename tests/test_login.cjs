const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('login shows the code field only after the server asks for verification', async t => {
  const html = fs.readFileSync('frontend/html/login.html', 'utf8');
  const dom = new JSDOM(html, { url: 'http://localhost/html/login.html', runScripts: 'outside-only' });
  t.after(() => dom.window.close());
  const { window } = dom;
  const form = window.document.getElementById('login-form');
  assert.equal(form.method, 'post');
  assert.equal(new URL(form.action).pathname, '/auth/login');
  const { code, login, password } = form.elements;
  const requests = [];
  let needsVerification = false;
  window.fetch = async (url, options) => {
    assert.equal(url, '/auth/login');
    requests.push(JSON.parse(options.body));
    return {
      ok: false,
      status: 401,
      headers: new window.Headers(needsVerification ? { 'X-Login-Step': 'verification' } : {}),
      json: async () => ({ detail: 'test' })
    };
  };
  window.eval(fs.readFileSync('frontend/js/login.js', 'utf8'));

  async function submit() {
    form.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
    await new Promise(resolve => setImmediate(resolve));
  }

  login.value = 'test-user';
  password.value = 'test-password';
  const toggle = window.document.getElementById('toggle-password');
  assert.equal(password.type, 'password');
  toggle.click();
  assert.equal(password.type, 'text');
  assert.equal(toggle.getAttribute('aria-label'), 'Скрыть пароль');
  toggle.click();
  assert.equal(password.type, 'password');
  assert.equal(toggle.getAttribute('aria-label'), 'Показать пароль');
  assert.equal(password.value, 'test-password');
  assert.equal(requests.length, 0);
  assert.equal(code.hidden, true);
  assert.equal(code.disabled, true);
  await submit();
  assert.equal(requests[0].code, null);
  assert.equal(code.hidden, true);

  needsVerification = true;
  await submit();
  assert.equal(requests[1].code, null);
  assert.equal(code.hidden, false);
  assert.equal(code.disabled, false);
  assert.equal(code.required, true);
  assert.equal(window.document.activeElement, code);

  code.value = '123456';
  needsVerification = false;
  await submit();
  assert.deepEqual(requests[2], { login: 'test-user', password: 'test-password', code: '123456' });

  login.value = 'another-user';
  login.dispatchEvent(new window.Event('input', { bubbles: true }));
  assert.equal(code.hidden, true);
  assert.equal(code.disabled, true);
  assert.equal(code.required, false);
  assert.equal(code.value, '');
});
