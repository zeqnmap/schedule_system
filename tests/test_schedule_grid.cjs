const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const { loadSchedulePage } = require('./schedule_page.cjs');

const wait = () => new Promise(resolve => setImmediate(resolve));
const reply = data => ({ ok: true, json: async () => data });

function openPage(t, page, fetch, storage = {}) {
  const dom = new JSDOM(fs.readFileSync(`frontend/html/${page}.html`, 'utf8'), {
    url: `http://localhost/html/${page}.html`, runScripts: 'outside-only', pretendToBeVisual: true,
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  for (const [key, value] of Object.entries(storage)) window.localStorage.setItem(key, value);
  window.fetch = fetch;
  loadSchedulePage(window);
  return window;
}

function calendarResponses(defaultSlots, lessons = [], requests = []) {
  return async url => {
    requests.push(url);
    if (url === '/schedule/grid-settings') return reply({ default_slots: defaultSlots });
    if (url === '/academic-years/') return reply([
      { id: 8, is_active: true, start_date: '2020-09-07', end_date: '2021-08-31' },
    ]);
    if (url === '/groups/?academic_year_id=8') return reply([{ id: 11, number: 345 }]);
    if (url.startsWith('/group-terms/')) return reply([
      { id: 21, group_id: 11, name: 'Семестр', start_week: 1, weeks: 2, start_date: '2020-09-07', end_date: '2020-09-20' },
    ]);
    if (url.startsWith('/schedule/available-options')) return reply({ plans: [], teachers: [], rooms: [] });
    if (url.startsWith('/schedule/?')) return reply(lessons);
    return reply([]);
  };
}

const firstDaySlots = window => [...window.document.querySelectorAll('.schedule-grid > div:first-child [data-slot]')];

test('switching groups clears curator overrides and discards older responses, even after returning to a group', async t => {
  const pending = new Map();
  let delayOverrides = false;
  const fallback = calendarResponses(12);
  const hidden = {group_id: 11, curator_hour_id: 31, schedule_date: '2020-09-07', is_hidden: true};
  const window = openPage(t, 'index', async url => {
    if (url === '/groups/?academic_year_id=8') return reply([{ id: 11, number: 345 }, { id: 12, number: 346 }]);
    if (url.startsWith('/group-terms/')) return reply([11, 12].map(group => ({
      id: group + 10, group_id: group, name: 'Семестр', start_week: 1, weeks: 2,
      start_date: '2020-09-07', end_date: '2020-09-20',
    })));
    if (url === '/curator-hours/?include_group_hours=true') return reply([
      {id: 31, day_of_week: 1, time_slot: 2, duration: 1, hour_type: 'curator'},
      {id: 32, group_id: 12, day_of_week: 1, time_slot: 3, duration: 1, hour_type: 'information'},
    ]);
    if (url.startsWith('/group-curator-hour-overrides/')) {
      const id = Number(url.split('=').at(-1));
      if (!delayOverrides) return reply(id === 11 ? [hidden] : []);
      if (!pending.has(id)) pending.set(id, []);
      return new Promise(resolve => pending.get(id).push(data => resolve(reply(data))));
    }
    return fallback(url);
  });
  const group = window.document.querySelector('.schedule-toolbar__group select');
  const chooseGroup = async id => {
    group.value = String(id);
    group.dispatchEvent(new window.Event('change', { bubbles: true }));
    await wait();
  };
  const slot = number => firstDaySlots(window)[number - 1].textContent;
  await wait();
  assert.match(slot(2), /час удалён/);
  assert.doesNotMatch(slot(3), /Информационный час/);
  delayOverrides = true;
  await chooseGroup(12);
  assert.match(slot(2), /Кураторский час/);
  assert.match(slot(3), /Информационный час/);
  await chooseGroup(11);
  await chooseGroup(12);
  pending.get(12)[1]([]);
  await wait();
  pending.get(11)[0]([hidden]);
  pending.get(12)[0]([{...hidden, group_id: 12}]);
  await wait();
  assert.match(slot(2), /Кураторский час/);
  assert.doesNotMatch(slot(2), /час удалён/);
  assert.match(slot(3), /Информационный час/);
});

test('the main grid adds and remembers one editable slot at a time through slot 30', async t => {
  const requests = [];
  const window = openPage(t, 'index', calendarResponses(12, [], requests));
  const { document } = window;
  await wait();
  const add = document.querySelector('#add-grid-slot');
  assert.equal(firstDaySlots(window).length, 12);
  assert.match(add.getAttribute('aria-label'), /13-й слот/);
  add.click();
  await wait();
  assert.equal(firstDaySlots(window).length, 13);
  document.querySelector('[data-slot="13"] > div').click();
  await wait();
  const slot = document.querySelector('#lesson-dialog-title').closest('[role="dialog"]')
    .querySelector('option[value="13"]').parentElement;
  assert.equal(slot.value, '13');
  assert.ok(requests.some(url => url.startsWith('/schedule/available-options') && url.includes('time_slot=13')));
  document.querySelector('#lesson-dialog-title').closest('[role="dialog"]').querySelector('button[aria-label="Закрыть"]').click();

  const date = document.querySelector('.schedule-toolbar__date .date-field__text');
  date.value = '14.09.2020';
  date.dispatchEvent(new window.Event('input', { bubbles: true }));
  await wait();
  assert.equal(firstDaySlots(window).length, 12);
  const picker = document.querySelector('.schedule-toolbar__date .date-field__picker');
  picker.value = '2020-09-07';
  picker.dispatchEvent(new window.Event('change', { bubbles: true }));
  await wait();
  assert.equal(date.value, '07.09.2020');
  assert.equal(firstDaySlots(window).length, 13);

  for (let count = 14; count <= 30; count++) {
    add.click();
    await window.Vue.nextTick();
    assert.equal(firstDaySlots(window).length, count);
  }
  assert.equal(add.disabled, true);
  add.click();
  assert.equal(firstDaySlots(window).length, 30);
  const reopened = openPage(t, 'index', calendarResponses(12), {
    'elunavi-grid-slots:8:11:21:1': window.localStorage.getItem('elunavi-grid-slots:8:11:21:1'),
  });
  await wait();
  assert.equal(firstDaySlots(reopened).length, 30);
});

test('removing slots stops at the base size or the last occupied slot', async t => {
  const key = 'elunavi-grid-slots:8:11:21:1';
  const window = openPage(t, 'index', calendarResponses(12), { [key]: '14' });
  const lesson = { id: 1, group_id: 11, day_of_week: 1, time_slot: 17, subject_name: 'Позднее занятие' };
  const withLesson = openPage(t, 'index', calendarResponses(12, [lesson]), { [key]: '18' });
  await wait();

  const remove = window.document.querySelector('#remove-grid-slot');
  remove.click();
  await wait();
  assert.equal(firstDaySlots(window).length, 13);
  assert.equal(window.localStorage.getItem(key), '13');
  remove.click();
  await wait();
  assert.equal(firstDaySlots(window).length, 12);
  assert.equal(window.localStorage.getItem(key), null);
  assert.equal(remove.disabled, true);

  const removeWithLesson = withLesson.document.querySelector('#remove-grid-slot');
  removeWithLesson.click();
  await wait();
  assert.equal(firstDaySlots(withLesson).length, 17);
  assert.equal(removeWithLesson.disabled, true);
  assert.match(withLesson.document.querySelector('[data-slot="17"]').textContent, /Позднее занятие/);
});

test('the shared setting is edited in Other and a lower default keeps booked slots visible', async t => {
  let defaultSlots = 12;
  const writes = [];
  const settings = openPage(t, 'algorithm_settings', async (url, options) => {
    if (url !== '/schedule/grid-settings') return reply([]);
    if (options?.method === 'PUT') {
      defaultSlots = JSON.parse(options.body).default_slots;
      writes.push(defaultSlots);
    }
    return reply({ default_slots: defaultSlots });
  });
  await wait();
  settings.document.getElementById('settings-button-schedule').click();
  await wait();
  const input = settings.document.querySelector('#default-grid-slots');
  assert.equal(input.closest('#settings-panel-schedule').style.display, '');
  assert.equal(input.value, '12');
  const setBase = async value => {
    input.value = String(value);
    input.dispatchEvent(new settings.Event('input', { bubbles: true }));
    input.form.dispatchEvent(new settings.Event('submit', { bubbles: true, cancelable: true }));
    await wait();
  };
  await setBase(15);
  assert.equal(input.value, '15');
  const calendar = openPage(t, 'index', calendarResponses(defaultSlots));
  await wait();
  assert.equal(firstDaySlots(calendar).length, 15);

  await setBase(20);
  assert.equal(input.value, '20');
  await setBase(8);
  assert.deepEqual(writes, [15, 20, 8]);
  assert.match(input.closest('section').querySelector('[role="status"]').textContent, /сохранено/);
  const lesson = { id: 1, group_id: 11, day_of_week: 1, time_slot: 17, subject_name: 'Позднее занятие' };
  const lowerBase = openPage(t, 'index', calendarResponses(defaultSlots));
  const withLesson = openPage(t, 'index', calendarResponses(defaultSlots, [lesson]));
  await wait();
  assert.equal(firstDaySlots(lowerBase).length, 8);
  assert.equal(firstDaySlots(withLesson).length, 17);
  assert.match(withLesson.document.querySelector('[data-slot="17"]').textContent, /Позднее занятие/);
});

test('both PDF downloads request the slots shown in the main grid', async t => {
  const window = openPage(t, 'index', calendarResponses(12));
  const { document } = window;
  const downloads = [];
  window.open = url => downloads.push(new URL(url, window.location.href));
  await wait();
  document.querySelector('#add-grid-slot').click();
  await window.Vue.nextTick();
  document.querySelector('#add-grid-slot').click();
  await window.Vue.nextTick();
  document.querySelector('#remove-grid-slot').click();
  await wait();

  const download = async audience => {
    document.querySelector('.schedule-grid button').click();
    await wait();
    const dialog = document.querySelector('#schedule-pdf-title').closest('[role="dialog"]');
    const button = label => [...dialog.querySelectorAll('button')].find(item => item.textContent.trim() === label);
    button(audience).click();
    button('Скачать PDF').click();
    await new Promise(resolve => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve)));
  };
  await download('Учащиеся');
  await download('Преподаватели');
  assert.deepEqual(downloads.map(url => url.pathname), ['/export/schedule.pdf', '/export/teachers.pdf']);
  for (const url of downloads) {
    assert.equal(url.searchParams.get('grid_slots'), '13');
    assert.equal(url.searchParams.get('grid_week_number'), '1');
    assert.equal(url.searchParams.get('grid_group_id'), '11');
  }
});
