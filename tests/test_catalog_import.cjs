const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');

test('an admin can replace a rejected CSV and commit only the reviewed version', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/catalog_import.html', 'utf8'), {
    url: 'http://localhost/html/catalog_import.html', runScripts: 'outside-only',
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const { document } = window;
  window.TextDecoder = TextDecoder;
  const submissions = [];
  window.fetch = async (url, options) => {
    if (url === '/academic-years/') return { ok: true, json: async () => [{ id: 7, name: 'Пилот', is_active: true }] };
    const body = JSON.parse(options.body);
    submissions.push({ url, body });
    if (url.endsWith('apply')) return { ok: true, json: async () => ({create: 1, link: 0}) };
    const invalid = body.files.rooms.includes('<img>');
    return { ok: true, json: async () => ({
      revision: invalid ? 'invalid' : 'reviewed',
      summary: { error: Number(invalid), create: Number(!invalid), duplicate: 0, link: 0 },
      rows: [{ file: 'rooms', line: 2, label: invalid ? '<img>' : '101', status: invalid ? 'error' : 'create' }],
    }) };
  };
  for (const script of ['vendor/vue.runtime.global.prod.js', 'vendor/templates.js', 'js/academic-year.js', 'js/catalog-import.js']) {
    window.eval(fs.readFileSync('frontend/' + script, 'utf8'));
  }
  const render = () => new Promise(resolve => setImmediate(resolve));
  async function pick(content) {
    const input = document.querySelector('input[aria-label="Выбрать файл: Кабинеты"]');
    Object.defineProperty(input, 'files', {value: [{
      name: 'rooms.csv', size: content.length, arrayBuffer: async () => new TextEncoder().encode(content),
    }]});
    input.dispatchEvent(new window.Event('change', {bubbles: true}));
    await render();
  }
  const button = label => [...document.querySelectorAll('button')].find(item => item.textContent.trim() === label);
  await render();
  await pick('name\n<img>\n');
  button('Проверить файлы').click();
  await render();
  assert.ok(document.querySelector('.import-table tbody').textContent.includes('<img>'));
  assert.equal(document.querySelector('.import-table img'), null);
  assert.equal(button('Сохранить в учебный год').disabled, true);
  assert.equal(button('Убрать').disabled, false);
  button('Убрать').click();
  await render();
  assert.equal(document.querySelector('.import-report'), null);
  await pick('name\n101\n');
  button('Проверить файлы').click();
  await render();
  assert.equal(button('Сохранить в учебный год').disabled, false);
  button('Сохранить в учебный год').click();
  await render();
  assert.match(document.querySelector('.import-success').textContent, /Импорт завершён/);
  assert.deepEqual(submissions.at(-1), {
    url: '/catalog-import/apply', body: {year_id: 7, files: {rooms: 'name\n101\n'}, revision: 'reviewed'},
  });
});
