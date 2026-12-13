const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('generation dialog uses the preflight result for the currently selected semester', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/index.html', 'utf8'), {
    url: 'http://localhost/html/index.html',
    runScripts: 'outside-only',
    pretendToBeVisual: true
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const checks = new Map();
  const writes = [];
  window.confirm = () => true;
  window.fetch = async (url, options) => {
    if (url === '/academic-years/') return { ok: true, json: async () => [{ id: 8, is_active: true }] };
    if (url === '/group-terms/?academic_year_id=8') {
      return { ok: true, json: async () => [{ term_number: 1 }, { term_number: 3 }] };
    }
    if (url.startsWith('/generate_schedule/preflight')) {
      return new Promise(resolve => checks.set(url, ready => resolve({
        ok: true, json: async () => ({ ready, checks: [] })
      })));
    }
    if (options?.method === 'POST') writes.push(url);
    if (url.startsWith('/generate_schedule/stream')) {
      return { ok: false, json: async () => ({ detail: 'Тестовый ответ генератора' }) };
    }
    return { ok: true, json: async () => [] };
  };
  const assets = ['vendor/vue.runtime.global.prod.js', 'vendor/templates.js', 'js/searchable-select.js', 'js/index.js'];
  window.eval(assets.map(path => fs.readFileSync(`frontend/${path}`, 'utf8')).join('\n;\n'));

  const wait = () => new Promise(resolve => setImmediate(resolve));
  const button = label => [...window.document.querySelectorAll('button')]
    .find(item => item.textContent.trim() === label);

  await wait();
  button('Сгенерировать расписание').click();
  await wait();
  assert.match(window.document.body.textContent, /Проверяем/);
  const dialog = window.document.getElementById('generation-dialog-title').closest('[role="dialog"]');
  assert.equal(dialog.parentElement.parentElement, window.document.body);
  assert.equal(window.document.documentElement.classList.contains('generation-scroll-locked'), true);
  assert.equal(window.document.activeElement.id, 'generation-dialog-title');
  assert.ok(dialog.querySelector('.generation-dialog__content'));
  assert.equal(button('Сгенерировать').disabled, true);

  button('Семестр 3Только выбранный').click();
  checks.get('/generate_schedule/preflight?term_number=3&academic_year_id=8')(false);
  await wait();
  checks.get('/generate_schedule/preflight?academic_year_id=8')(true);
  await wait();
  assert.equal(button('Сгенерировать').disabled, true);

  button('Семестр 1Только выбранный').click();
  checks.get('/generate_schedule/preflight?term_number=1&academic_year_id=8')(true);
  await wait();
  const generate = button('Сгенерировать');
  assert.equal(generate.disabled, false);
  generate.click();
  await wait();
  assert.deepEqual(writes, ['/groups/schedule-settings/', '/generate_schedule/stream?term_number=1&academic_year_id=8']);
  assert.match(window.document.body.textContent, /Тестовый ответ генератора/);
  button('Отмена').click();
  await wait();
  assert.equal(window.document.documentElement.classList.contains('generation-scroll-locked'), false);
  assert.equal(window.document.activeElement.id, 'open-generation-dialog');
});
