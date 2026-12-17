const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('Telegram retries keep the operation key until the site confirms acceptance', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/index.html', 'utf8'), {
    url: 'http://localhost/html/index.html', runScripts: 'outside-only', pretendToBeVisual: true
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const requests = [];
  const alerts = [];
  const reply = json => ({ ok: true, json: async () => json });
  window.confirm = () => true;
  window.alert = message => alerts.push(message);
  window.fetch = async (url, options) => {
    if (url === '/academic-years/') return reply([
      { id: 8, start_date: '2026-09-07', end_date: '2027-07-01', is_active: true }
    ]);
    if (url.startsWith('/telegram/broadcast-schedule?')) {
      requests.push({ url, key: options.headers['Idempotency-Key'] });
      if (requests.length === 1) throw new TypeError('Connection interrupted');
      return reply({ job_id: 17, queued: 3 });
    }
    return reply([]);
  };
  const assets = ['vendor/vue.runtime.global.prod.js', 'vendor/templates.js', 'js/searchable-select.js', 'js/index.js'];
  window.eval(assets.map(path => fs.readFileSync(`frontend/${path}`, 'utf8')).join('\n;\n'));
  const wait = () => new Promise(resolve => setImmediate(resolve));
  const publish = async () => {
    window.document.querySelector('.schedule-export-choice').click();
    await wait();
    window.document.querySelector('.schedule-action-telegram').click();
    await wait();
  };

  await wait();
  await publish();
  assert.match(window.document.body.textContent, /Не удалось подтвердить публикацию/);
  await publish();
  assert.match(requests[0].key, /^[0-9a-f]{32}$/);
  assert.deepEqual(requests[1], requests[0]);
  assert.match(alerts[0], /Номер рассылки: 17/);
  await publish();
  assert.equal(requests[2].url, requests[1].url);
  assert.notEqual(requests[2].key, requests[1].key);
});
