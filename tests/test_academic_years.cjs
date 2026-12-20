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
    if (url === '/groups/?academic_year_id=8') return respond([{ id: 11, number: 345 }]);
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
    if (url === '/groups/?academic_year_id=8') return respond([{ id: 11, number: 345 }]);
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
    if (url === '/groups/?academic_year_id=8') return respond([{ id: 11, number: 345 }]);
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

test('Data follows the active year and adds multiple groups to that year', async t => {
  const groups = [
    { id: 11, number: 345, course: 1, weekly_hours: 30 },
    { id: 12, number: 711, course: 1, weekly_hours: 30 },
  ];
  const membership = new Map([[7, [11]], [8, []]]);
  const writes = [];
  let activeYearId = 8;
  const window = mountPage(t, 'groups_subjects', async (url, options) => {
    const path = new URL(url, 'http://localhost');
    if (path.pathname === '/academic-years/') return respond(years.map(year => ({ ...year, is_active: year.id === activeYearId })));
    const year = path.searchParams.get('academic_year_id');
    if (path.pathname === '/groups/') {
      return respond(year ? groups.filter(group => membership.get(Number(year)).includes(group.id)) : groups);
    }
    if (options?.method === 'POST') {
      writes.push(url);
      assert.equal(url, '/academic-years/8/catalog/groups?active_only=true');
      membership.set(8, JSON.parse(options.body).ids);
    }
    if (options?.method === 'DELETE') {
      writes.push(url);
      assert.equal(url, '/academic-years/8/catalog/groups/11?active_only=true');
      membership.set(8, [12]);
    }
    return respond([]);
  }, window => {
    window.confirm = () => true;
    window.localStorage.setItem(yearKey, '7');
  });
  await wait();

  const { document } = window;
  const groupPanel = document.querySelector('[data-section="groups"]');
  const rows = () => groupPanel.querySelector('.directory-records')?.textContent || '';
  assert.deepEqual(
    Array.from(document.querySelectorAll('.directory-panel h2'), heading => heading.textContent),
    ['Учебные группы', 'Аудиторный фонд', 'Каталог дисциплин'],
  );
  assert.equal(document.querySelector('a[href$="college_catalog.html"]'), null);
  const buttons = label => Array.from(document.querySelectorAll('button'))
    .find(button => button.textContent.trim() === label);
  const activeYear = () => document.querySelector('#data-active-year').textContent.trim();
  assert.equal(activeYear(), '2026–2027');
  assert.equal(document.querySelector('main > header').querySelector('select, button, input, [tabindex]'), null);
  assert.doesNotMatch(document.querySelector('main').textContent, /Преподаватели года/);
  assert.equal(rows(), '');

  groupPanel.querySelector('button').click();
  await wait();
  for (const input of document.querySelectorAll('[role="dialog"] input[type="checkbox"]')) {
    input.click();
    await wait();
  }
  buttons('Добавить (2)').click();
  await wait();
  assert.match(rows(), /Группа 345/);
  assert.match(rows(), /Группа 711/);
  document.querySelector('[aria-label="Убрать из года: Группа 345"]').click();
  await wait();
  assert.doesNotMatch(rows(), /Группа 345/);
  assert.match(rows(), /Группа 711/);

  activeYearId = 7;
  window.dispatchEvent(new window.PageTransitionEvent('pageshow', { persisted: true }));
  await wait();
  assert.equal(activeYear(), '2025–2026');
  assert.match(rows(), /Группа 345/);
  assert.doesNotMatch(rows(), /Группа 711/);
  assert.deepEqual(writes, ['/academic-years/8/catalog/groups?active_only=true', '/academic-years/8/catalog/groups/11?active_only=true']);
});

test('Data reloads the active year after stale add and remove requests', async t => {
  for (const method of ['POST', 'DELETE']) {
    await t.test(method, async t => {
      const first = { id: 11, number: 345, course: 1, weekly_hours: 30 };
      const second = { id: 12, number: 711, course: 1, weekly_hours: 30 };
      const writes = [];
      let activeYearId = 8;
      const window = mountPage(t, 'groups_subjects', async (url, options) => {
        const path = new URL(url, 'http://localhost');
        if (path.pathname === '/academic-years/') return respond(years.map(year => ({ ...year, is_active: year.id === activeYearId })));
        if (path.pathname === '/groups/') {
          const id = Number(path.searchParams.get('academic_year_id'));
          return respond(id === 8 ? [first] : id === 7 ? [second] : [first, second]);
        }
        if (options?.method) {
          writes.push({ path: path.pathname, method: options.method, guard: path.searchParams.get('active_only') });
          activeYearId = 7;
          return { ok: false, status: 409, json: async () => ({ detail: 'Активный учебный год изменился.' }) };
        }
        return respond([]);
      }, window => { window.confirm = () => true; });
      await wait();

      const { document } = window;
      const panel = document.querySelector('[data-section="groups"]');
      if (method === 'POST') {
        panel.querySelector('button').click();
        await wait();
        document.querySelector('[role="dialog"] input[type="checkbox"]').click();
        await wait();
        [...document.querySelectorAll('[role="dialog"] button')]
          .find(button => button.textContent.trim() === 'Добавить (1)').click();
      } else {
        panel.querySelector('[aria-label="Убрать из года: Группа 345"]').click();
      }
      await wait();
      assert.deepEqual(writes, [{
        path: '/academic-years/8/catalog/groups' + (method === 'DELETE' ? '/11' : ''), method, guard: 'true',
      }]);
      assert.equal(document.querySelector('#data-active-year').textContent.trim(), '2025–2026');
      assert.match(panel.querySelector('.directory-records').textContent, /Группа 711/);
      assert.doesNotMatch(panel.querySelector('.directory-records').textContent, /Группа 345/);
      assert.match(document.querySelector('[role="alert"]').textContent, /Активный учебный год изменился/);
      assert.equal(document.querySelector('[role="dialog"]'), null);
    });
  }
});

test('Teacher form preserves the draft and asks to retry when the active year changes', async t => {
  let activeYearId = 8;
  const writes = [];
  const window = mountPage(t, 'teachers', async (url, options) => {
    if (url === '/academic-years/') return respond(years.map(year => ({ ...year, is_active: year.id === activeYearId })));
    if (options?.method === 'POST') writes.push({ url, data: JSON.parse(options.body) });
    return respond([]);
  });
  await wait();

  const { document } = window;
  const form = document.querySelector('#app form');
  const name = document.querySelector('#teacher-name');
  name.value = 'Преподаватель из черновика';
  name.dispatchEvent(new window.Event('input', { bubbles: true }));
  const submit = () => form.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  activeYearId = 7;

  submit();
  await wait();
  assert.equal(writes.length, 0);
  assert.match(form.querySelector('[role="alert"]').textContent, /2025–2026.*повторите сохранение/);
  assert.equal(name.value, 'Преподаватель из черновика');
  assert.equal(document.querySelector('#app form'), form);

  submit();
  await wait();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].url, '/teachers/?academic_year_id=7&active_only=true');
  assert.equal(writes[0].data.name, 'Преподаватель из черновика');
  assert.equal(name.value, '');
});

test('College base creates a group without adding it to any year', async t => {
  const groups = [];
  const requests = [];
  const window = mountPage(t, 'college_catalog', async (url, options) => {
    requests.push(url);
    if (url === '/groups/') return respond(groups);
    if (url === '/groups/?create_term=false' && options?.method === 'POST') {
      groups.push({ id: 12, ...JSON.parse(options.body) });
    }
    return respond([]);
  });
  await wait();
  const { document } = window;
  Array.from(document.querySelectorAll('button')).find(button => button.textContent.trim() === 'Новая запись').click();
  await wait();
  const form = document.querySelector('form');
  const number = form.querySelector('input[type="number"]');
  number.value = '711';
  number.dispatchEvent(new window.Event('input', { bubbles: true }));
  form.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await wait();
  assert.match(document.querySelector('.catalog-list').textContent, /Группа 711/);
  assert.ok(requests.includes('/groups/?create_term=false'));
  assert.ok(requests.every(url => !url.includes('academic_year_id') && !url.startsWith('/academic-years/')));
});

test('teacher picker ignores an earlier catalog response after being closed and reopened', async t => {
  const pending = [];
  const currentTeacher = { id: 21, name: 'Уже в году' };
  const window = mountPage(t, 'teachers', async url => {
    if (url === '/academic-years/') return respond(years);
    if (url === '/teachers/?academic_year_id=8') return respond([currentTeacher]);
    if (url === '/teachers/') return new Promise(resolve => pending.push(resolve));
    return respond([]);
  }, window => {
    window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
    window.HTMLDialogElement.prototype.close = function () {
      this.open = false;
      this.dispatchEvent(new window.Event('close'));
    };
  });
  await wait();

  const { document } = window;
  const dialog = document.querySelector('dialog.teacher-picker');
  const open = [...document.querySelectorAll('button')]
    .find(button => button.textContent.trim() === 'Добавить из базы');
  open.click();
  await wait();
  assert.equal(pending.length, 1);
  assert.match(dialog.textContent, /Загружаем преподавателей/);
  [...dialog.querySelectorAll('button')].find(button => button.textContent.trim() === 'Отмена').click();
  await wait();
  assert.equal(document.activeElement, open);
  open.click();
  await wait();
  assert.equal(pending.length, 2);

  const stillAvailable = { id: 22, name: 'Доступный преподаватель' };
  pending[1](respond([currentTeacher, stillAvailable]));
  await wait();
  const options = () => [...dialog.querySelectorAll('option')].map(option => option.value);
  assert.deepEqual(options(), ['', String(stillAvailable.id)]);
  pending[0](respond([{ id: 23, name: 'Устаревший ответ' }]));
  await wait();
  assert.deepEqual(options(), ['', String(stillAvailable.id)]);
});

test('teacher removal and vacation changes require the year to remain active', async t => {
  const cases = [
    { action: 'remove teacher', method: 'DELETE', path: '/academic-years/8/catalog/teachers/31' },
    { action: 'save vacation', method: 'POST', path: '/teacher-vacations/' },
    { action: 'delete vacation', method: 'DELETE', path: '/teacher-vacations/41' },
  ];
  for (const { action, method, path } of cases) {
    for (const switchDuringRequest of [false, true]) {
      await t.test(action + (switchDuringRequest ? ' during request' : ' before submitting'), async t => {
        let activeYearId = 8;
        const writes = [];
        const teacher = { id: 31, name: 'Тестовый преподаватель' };
        const window = mountPage(t, 'teachers', async (url, options) => {
          if (options?.method) {
            writes.push({ url, method: options.method, body: options.body && JSON.parse(options.body) });
            activeYearId = 7;
            return { ok: false, status: 409, json: async () => ({ detail: 'Активный год изменился.' }) };
          }
          if (url === '/academic-years/') return respond(years.map(year => ({ ...year, is_active: year.id === activeYearId })));
          if (url.startsWith('/teachers/?')) return respond([teacher]);
          if (url === '/teacher-vacations/?academic_year_id=8' && action === 'delete vacation') {
            return respond([{ id: 41, teacher_id: teacher.id, start_date: '2026-09-02', end_date: '2026-09-03' }]);
          }
          return respond([]);
        }, window => { window.confirm = () => true; });
        await wait();

        const { document } = window;
        const panel = document.querySelector('.teacher-vacation-panel');
        let control;
        if (action === 'remove teacher') {
          control = document.querySelector('[aria-label="Убрать из учебного года"]');
        } else if (action === 'delete vacation') {
          control = [...panel.querySelectorAll('button')].find(button => button.textContent.trim() === 'Удалить');
        } else {
          panel.querySelector('button').click();
          await wait();
          panel.querySelector('[aria-label="02.09.2026"]').click();
          await wait();
          panel.querySelector('[aria-label="03.09.2026"]').click();
          await wait();
          control = [...panel.querySelectorAll('button')].find(button => button.textContent.trim() === 'Сохранить отпуск');
        }
        assert.ok(control);
        if (!switchDuringRequest) activeYearId = 7;
        control.click();
        await wait();

        assert.match(document.querySelector('#app').textContent, /Активный год изменился на «2025–2026»/);
        if (switchDuringRequest) {
          assert.equal(writes.length, 1);
          assert.equal(writes[0].url, path + '?active_only=true');
          assert.equal(writes[0].method, method);
          if (method === 'POST') assert.equal(writes[0].body.academic_year_id, 8);
        } else {
          assert.deepEqual(writes, []);
        }
      });
    }
  }
});
