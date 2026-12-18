const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('delete button previews its scope and confirms before sending the deletion', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/algorithm_settings.html', 'utf8'), {
    url: 'http://localhost/html/algorithm_settings.html',
    runScripts: 'outside-only'
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const requests = [];
  const confirmations = [];
  let approve = false;
  let available = 2;
  window.confirm = message => { confirmations.push(message); return approve; };
  window.fetch = async (url, options) => {
    let json = [];
    if (url === '/academic-years/') {
      json = [{ id: 1, name: '2026-2027', start_date: '2026-09-01', end_date: '2027-08-31' }];
    } else if (url === '/groups/') {
      json = [{ id: 8, number: 345 }, { id: 9, number: 346 }];
    } else if (url.startsWith('/schedule/generated-delete')) {
      requests.push({ url, body: JSON.parse(options.body) });
      json = url.endsWith('/preview') ? {
        deletable: available, protected: 1, preview_token: 'a'.repeat(64),
      } : { deleted: 2, skipped_archived: 1, skipped_locked: 0 };
    }
    return { ok: true, json: async () => json };
  };
  const scripts = ['vendor/vue.runtime.global.prod.js', 'vendor/templates.js', 'js/schedule-grid.js', 'js/algorithm-settings.js'];
  window.eval(scripts.map(path => fs.readFileSync(`frontend/${path}`, 'utf8')).join('\n;\n'));
  const wait = () => new Promise(resolve => setImmediate(resolve));
  const panel = () => window.document.querySelector('.generated-delete-card');
  const field = selector => panel().querySelector(selector);
  const update = (input, value, type = 'change') => {
    input.value = value;
    input.dispatchEvent(new window.Event(type, { bubbles: true }));
  };
  await wait();
  const submit = () => field('button[type="submit"]');
  const password = () => field('input[type="password"]');
  assert.equal(submit().disabled, true);
  assert.ok(password());
  assert.doesNotMatch(panel().textContent, /Что удалить|Предварительный просмотр/);
  update(field('select'), '1');
  const dates = panel().querySelectorAll('input[type="date"]');
  update(dates[0], '2026-12-01', 'input');
  update(dates[1], '2026-12-02', 'input');
  field('input[value="selected"]').click();
  await wait();
  assert.equal(submit().disabled, true);
  [...panel().querySelectorAll('label')].find(label => label.textContent.trim() === '345').querySelector('input').click();
  await wait();
  assert.equal(submit().disabled, false);
  submit().click();
  assert.equal(requests.length, 0);

  const run = async () => {
    update(password(), 'fake-password', 'input');
    await wait();
    submit().click();
    await wait();
  };
  const scope = {
    academic_year_id: 1, mode: 'generated', start_date: '2026-12-01', end_date: '2026-12-02', group_ids: [8],
  };
  await run();
  assert.deepEqual(requests, [{ url: '/schedule/generated-delete/preview', body: scope }]);
  assert.match(confirmations[0], /Количество: 2/);
  assert.equal(password().value, '');

  approve = true;
  available = 0;
  await run();
  assert.equal(confirmations.length, 1);
  assert.equal(requests.length, 2);
  assert.match(panel().textContent, /Все найденные записи защищены/);

  available = 2;
  await run();
  assert.equal(requests[3].url, '/schedule/generated-delete');
  assert.deepEqual(requests[3].body, {
    ...scope, password: 'fake-password', preview_token: 'a'.repeat(64),
  });
  assert.match(panel().textContent, /Удалено занятий: 2/);
  assert.equal(password().value, '');
});
