const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('access forms reveal passwords independently and reset visibility after use', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/users.html', 'utf8'), {
    url: 'http://localhost/html/users.html', runScripts: 'outside-only',
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const { document } = window;
  const writes = [];
  const user = { id: 2, login: 'example', role: 'user', is_active: true };
  window.fetch = async (url, options) => {
    if (options?.body) writes.push({ url, method: options.method, body: JSON.parse(options.body) });
    return { ok: true, json: async () => url === '/auth/me' ? { id: 1 } : url === '/users/' ? [user] : user };
  };
  for (const path of ['vendor/vue.runtime.global.prod.js', 'vendor/templates.js', 'js/users.js']) {
    window.eval(fs.readFileSync('frontend/' + path, 'utf8'));
  }
  const wait = () => new Promise(resolve => setImmediate(resolve));
  const find = id => document.getElementById(id);
  const toggle = id => document.querySelector(`[aria-controls="${id}"]`).click();
  const fill = (input, value) => {
    input.value = value;
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
  };
  const submit = input => input.form.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await wait();

  const create = find('create-user-password');
  fill(create.form.querySelector('[placeholder="Логин"]'), 'new-user');
  fill(create, 'test-first-password');
  assert.equal(create.type, 'password');
  toggle(create.id);
  await wait();
  assert.equal(create.type, 'text');
  assert.equal(writes.length, 0);
  submit(create);
  await wait();
  assert.equal(create.type, 'password');
  assert.equal(create.value, '');
  assert.equal(writes[0].method, 'POST');
  assert.equal(writes[0].body.password, 'test-first-password');

  const open = [...document.querySelectorAll('button')].find(button => button.textContent.trim() === 'Сменить пароль');
  open.click();
  await wait();
  const reset = find('reset-user-password');
  assert.equal(document.activeElement, reset);
  assert.equal(reset.type, 'password');
  fill(reset, 'test-second-password');
  toggle(reset.id);
  await wait();
  assert.equal(reset.type, 'text');
  assert.equal(create.type, 'password');
  assert.equal(writes.length, 1);
  submit(reset);
  await wait();
  assert.equal(find(reset.id), null);
  assert.deepEqual(writes[1], { url: '/users/2', method: 'PUT', body: { password: 'test-second-password' } });
  open.click();
  await wait();
  assert.equal(find(reset.id).type, 'password');
  assert.equal(find(reset.id).value, '');
});
