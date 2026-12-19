const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const { loadSchedulePage } = require('./schedule_page.cjs');

const yearKey = 'elunavi-academic-year-id';
const years = [
  { id: 8, name: '2026–2027', is_active: true, start_date: '2026-09-01', end_date: '2027-08-31' },
  { id: 7, name: '2025–2026', is_active: false, start_date: '2025-09-01', end_date: '2026-08-31' },
];
const wait = () => new Promise(resolve => setImmediate(resolve));
const respond = data => ({ ok: true, json: async () => data });

function mountPage(t, page, fetch, setup = () => {}) {
  const dom = new JSDOM(fs.readFileSync(`frontend/html/${page}.html`, 'utf8'), {
    url: `http://localhost/html/${page}.html`, runScripts: 'outside-only', pretendToBeVisual: true,
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  window.fetch = fetch;
  setup(window);
  loadSchedulePage(window);
  return window;
}

function setCalendarDate(window, isoDate) {
  const BrowserDate = window.Date;
  window.Date = class extends BrowserDate {
    constructor(...args) {
      super(...(args.length ? args : [`${isoDate}T12:00:00`]));
    }
  };
}

test('calendar shows the active year as text even when the displayed semester changes', async t => {
  const requests = [];
  const fetch = async (url, options) => {
    requests.push({ url, method: options?.method || 'GET' });
    if (url === '/academic-years/') return respond(years);
    if (url === '/groups/') return respond([{ id: 11, number: 345 }]);
    if (url === '/group-terms/?academic_year_id=8') {
      return respond([
        { id: 18, group_id: 11, term_number: 1, name: 'Осенний семестр',
          start_week: 1, weeks: 17, start_date: '2026-09-01', end_date: '2026-12-27' },
        { id: 19, group_id: 11, term_number: 2, name: 'Весенний семестр',
          start_week: 20, weeks: 20, start_date: '2027-01-11', end_date: '2027-05-30' },
      ]);
    }
    return respond([]);
  };
  const window = mountPage(t, 'index', fetch, window => {
    setCalendarDate(window, '2027-02-02');
    window.localStorage.setItem(yearKey, '7');
  });
  await wait();

  const { document } = window;
  const activeYear = document.querySelector('#schedule-active-year');
  assert.equal(activeYear.tagName, 'P');
  assert.equal(activeYear.textContent.trim(), '2026–2027');
  assert.equal(activeYear.closest('header').querySelector('button, select, [tabindex]'), null);
  assert.equal(document.querySelector('#schedule-academic-year'), null);
  assert.equal(document.querySelector('#open-generation-dialog'), null);
  assert.doesNotMatch(document.body.textContent, /Учебный год для просмотра/);
  assert.equal(document.querySelector('[role="tab"][aria-selected="true"]').textContent.trim(), 'Весенний семестр');
  assert.equal(document.querySelector('.schedule-toolbar__date .date-field__text').value, '02.02.2027');
  assert.ok(requests.some(req => req.url === '/course_plans/?academic_year_id=8'));
  assert.ok(requests.some(req => req.url === '/schedule/?week_number=23&academic_year_id=8'));
  assert.ok(requests.every(req => req.method === 'GET' && !req.url.includes('academic_year_id=7')));

  document.querySelector('[role="tab"]').click();
  await wait();
  assert.equal(document.querySelector('[role="tab"][aria-selected="true"]').textContent.trim(), 'Осенний семестр');
  assert.equal(activeYear.textContent.trim(), '2026–2027');
});

test('calendar shows the active year even when its semester is closed', async t => {
  let active = true;
  const fetch = async url => {
    if (url === '/academic-years/') return respond(active ? years : years.map(year => ({ ...year, is_active: false })));
    if (url === '/groups/') return respond([{ id: 11, number: 345 }]);
    if (url === '/group-terms/?academic_year_id=8') {
      assert.ok(active);
      return respond([{ id: 18, group_id: 11, term_number: 1, name: 'Осенний семестр',
        start_week: 1, weeks: 17, start_date: '2026-09-01', end_date: '2026-12-27', is_locked: true }]);
    }
    return respond([]);
  };
  const closed = mountPage(t, 'index', fetch, window => setCalendarDate(window, '2026-12-18'));
  await wait();
  assert.equal(closed.document.querySelector('#schedule-active-year').textContent.trim(), '2026–2027');

  active = false;
  const noYear = mountPage(t, 'index', fetch);
  await wait();
  assert.equal(noYear.document.querySelector('#schedule-active-year').textContent.trim(), 'Учебный год не активирован');
  assert.equal(noYear.document.querySelector('#open-generation-dialog'), null);
});

test('plans, hours and statements use the server year even with an older browser preference', async t => {
  const active = { ...years[0], is_active: false };
  const previous = { ...years[1], is_active: true };
  const group = { id: 11, number: 345 };
  const plan = { id: 12, plan_id: 12, academic_year_id: previous.id, group_id: group.id,
    subject_name: 'Дисциплина прошлого года', total_hours: 36, diff: -36 };
  const term = { id: 19, group_id: group.id, start_date: previous.start_date, end_date: previous.end_date };
  for (const yearId of [active.id, previous.id, null]) {
    const activeYears = [active, previous].map(year => ({ ...year, is_active: year.id === yearId }));
    for (const name of ['admin', 'progress', 'vedomost']) {
      const requests = [];
      const window = mountPage(t, name, async url => {
        requests.push(url);
        const request = new URL(url, 'http://localhost');
        if (request.pathname === '/academic-years/') return respond(activeYears);
        if (request.pathname === '/groups/') return respond([group]);
        if (request.pathname === '/teachers/') return respond([{ id: 5, name: 'Преподаватель' }]);
        if (request.pathname === '/group-terms/') return respond(yearId === previous.id ? [term] : []);
        if (['/course_plans/', '/plans-progress/'].includes(request.pathname)) return respond(yearId === previous.id ? [plan] : []);
        return respond([]);
      }, window => window.localStorage.setItem(yearKey, String(previous.id)));
      await wait();
      const scoped = requests.map(url => new URL(url, 'http://localhost')).filter(url =>
        ['/course_plans/', '/plans-progress/', '/group-terms/'].includes(url.pathname));
      const expectedRequestCount = name === 'vedomost' ? 1 : 2;
      assert.equal(scoped.length, yearId === null ? 0 : expectedRequestCount, name);
      assert.ok(scoped.every(url => url.searchParams.get('academic_year_id') === String(yearId)), name);
      if (name === 'vedomost') {
        const download = [...window.document.querySelectorAll('button')].find(button => button.textContent.trim() === 'Скачать ведомость PDF');
        assert.equal(download.disabled, yearId !== previous.id);
        if (!download.disabled) {
          let opened;
          window.open = url => { opened = new URL(url, 'http://localhost'); };
          download.click();
          await wait();
          [...window.document.querySelectorAll('button')].find(button => button.textContent.trim() === 'Скачать PDF').click();
          assert.equal(opened.searchParams.get('academic_year_id'), String(previous.id));
        }
      } else {
        const rendered = window.document.body.textContent.includes(plan.subject_name);
        assert.equal(rendered, yearId === previous.id, name);
      }
    }
  }
});

test('editing a year keeps its active status and activation is a separate confirmed action', async t => {
  const requests = [];
  const confirmations = [];
  let confirmed = false;
  const window = mountPage(t, 'academic_years', async (url, options) => {
    if (options?.method) requests.push({ url, method: options.method, body: options.body });
    return respond(url === '/academic-years/' ? years : []);
  }, window => {
    window.confirm = message => {
      confirmations.push(message);
      return confirmed;
    };
    window.localStorage.setItem(yearKey, '8');
  });
  await wait();
  const oldYear = Array.from(window.document.querySelectorAll('article')).find(card => card.textContent.includes(years[1].name));
  const button = label => Array.from(oldYear.querySelectorAll('button')).find(item => item.textContent === label);
  button('Изменить').click();
  await wait();
  window.document.querySelector('form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await wait();
  assert.equal(requests[0].method, 'PUT');
  assert.equal(requests[0].url, '/academic-years/7');
  assert.equal(Object.hasOwn(JSON.parse(requests[0].body), 'is_active'), false);

  button('Сделать активным').click();
  assert.equal(requests.length, 1);
  confirmed = true;
  button('Сделать активным').click();
  await wait();
  assert.match(confirmations[0], /для всех/);
  assert.deepEqual(requests[1], { url: '/academic-years/7/activate', method: 'POST', body: undefined });
  assert.equal(window.localStorage.getItem(yearKey), '8');
});

test('only an eligible year shows delete and a stale permission refreshes the list', async t => {
  const active = { ...years[0], can_delete: false };
  const filled = { ...years[1], can_delete: false };
  const empty = { ...years[1], id: 9, name: 'Пустой год', can_delete: true };
  const stale = { ...years[1], id: 10, name: 'Год со старой страницы', can_delete: true };
  let items = [active, filled, empty, stale];
  const requests = [];
  let confirmed = false;
  const window = mountPage(t, 'academic_years', async (url, options) => {
    if (url === '/academic-years/') return respond(items);
    if (options?.method === 'DELETE') {
      requests.push(url);
      if (url.endsWith('/10')) {
        items = items.map(item => item.id === 10 ? { ...item, can_delete: false } : item);
        return { ok: false, status: 409, json: async () => ({ detail: 'В учебном году есть связанные данные.' }) };
      }
      items = items.filter(item => item.id !== 9);
      return { ok: true, status: 204 };
    }
    return respond([]);
  }, window => { window.confirm = () => confirmed; });
  await wait();
  const card = year => [...window.document.querySelectorAll('article')].find(item => item.querySelector('h3')?.textContent === year.name);
  const remove = year => [...card(year).querySelectorAll('button')].find(button => button.textContent === 'Удалить');
  assert.equal(remove(active), undefined);
  assert.equal(remove(filled), undefined);
  remove(empty).click();
  assert.deepEqual(requests, []);
  confirmed = true;
  remove(stale).click();
  await wait();
  assert.equal(remove(stale), undefined);
  assert.match(window.document.querySelector('[role="alert"]').textContent, /связанные данные/);
  remove(empty).click();
  await wait();
  assert.equal(card(empty), undefined);
  assert.deepEqual(requests, ['/academic-years/10', '/academic-years/9']);
});

test('year date fields validate the calendar and submit day-first input as ISO', async t => {
  let saved;
  const window = mountPage(t, 'academic_years', async (url, options) => {
    if (url === '/academic-years/' && options?.method === 'POST') saved = JSON.parse(options.body);
    return respond([]);
  });
  await wait();
  const form = window.document.querySelector('form');
  const start = form.querySelector('[aria-label="Начало учебного года"]');
  const end = form.querySelector('[aria-label="Окончание учебного года"]');
  const fill = (input, value) => {
    input.value = value;
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
  };
  fill(form.querySelector('input[placeholder^="Напр."]'), 'Тестовый год');
  fill(start, '29.02.2027');
  fill(end, '31.08.2027');
  await wait();
  assert.equal(start.checkValidity(), false);
  form.querySelector('button').click();
  assert.equal(saved, undefined);
  fill(start, '01092026');
  start.dispatchEvent(new window.Event('blur'));
  await wait();
  assert.equal(start.value, '01.09.2026');
  form.querySelector('button').click();
  await wait();
  assert.deepEqual(saved, {
    name: 'Тестовый год', start_date: '2026-09-01', end_date: '2027-08-31', is_active: true,
  });
});

test('calendar conflicts appear next to the year and semester forms', async t => {
  const yearConflict = 'Новое начало учебного года изменит нумерацию недель.';
  const termConflict = 'Занятие №1 группы 345 от 01.09.2026 окажется за пределами семестра.';
  const reject = detail => ({ ok: false, status: 409, json: async () => ({ detail }) });
  const window = mountPage(t, 'academic_years', async (url, options) => {
    if (url === '/academic-years/') return respond(years);
    if (url === '/groups/') return respond([{ id: 11, number: 345 }]);
    if (url === '/group-terms/?academic_year_id=8') {
      return respond([{ id: 18, group_id: 11, academic_year_id: 8, term_number: 1, name: 'Осенний семестр',
        start_date: '2026-09-01', end_date: '2026-12-30', weeks: 18 }]);
    }
    if (options?.method === 'PUT') return reject(url === '/academic-years/8' ? yearConflict : termConflict);
    return respond([]);
  });

  await wait();
  const edit = text => Array.from(window.document.querySelectorAll('article'))
    .find(card => card.textContent.includes(text)).querySelector('button').click();
  edit(years[0].name);
  await wait();
  assert.equal(window.document.querySelector('input[aria-label="Начало учебного года"]').value, '01.09.2026');
  assert.match(window.document.querySelector('article').textContent, /01\.09\.2026 — 30\.12\.2026/);
  window.document.querySelector('form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await wait();
  assert.equal(window.document.querySelector('form + [role="alert"]').textContent, yearConflict);

  edit('Осенний семестр');
  await wait();
  Array.from(window.document.querySelectorAll('button')).find(button => button.textContent === 'Сохранить даты').click();
  await wait();
  assert.equal(window.document.querySelector('#term-date-error[role="alert"]').textContent, termConflict);
});
