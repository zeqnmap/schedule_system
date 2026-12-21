const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const { loadSchedulePage } = require('./schedule_page.cjs');

const wait = () => new Promise(resolve => setImmediate(resolve));
const reply = (data, status = 200) => ({ status, ok: status < 300, json: async () => data });
const origin = 'http://localhost';
const year = { id: 8, name: '2026–2027', is_active: true, start_date: '2026-09-01', end_date: '2027-08-31' };
const groups = [{ id: 11, number: 345 }, { id: 12, number: 551 }];
const terms = [
  { id: 21, group_id: 11, name: 'Первый семестр', start_date: '2026-09-02', end_date: '2026-10-12' },
  { id: 22, group_id: 12, name: 'Другой семестр', start_date: '2026-09-04', end_date: '2026-10-17' },
];
const teacher = { id: 31, name: 'Тестовый преподаватель' };

function mount(t, name, fetch) {
  const page = name + '.html';
  const dom = new JSDOM(fs.readFileSync('frontend/html/' + page, 'utf8'), {
    url: origin + '/html/' + page, runScripts: 'outside-only', pretendToBeVisual: true,
  });
  t.after(() => dom.window.close());
  dom.window.fetch = fetch;
  loadSchedulePage(dom.window);
  return dom.window;
}

function button(root, label) {
  const control = [...root.querySelectorAll('button')].find(item => item.textContent.trim() === label);
  assert.ok(control, 'Не найдена кнопка ' + label);
  return control;
}

function change(window, input, value, event = 'change') {
  input.value = String(value);
  input.dispatchEvent(new window.Event(event, { bubbles: true }));
}

function reportData(path) {
  const data = {
    '/academic-years/': [year],
    '/groups/': groups,
    '/group-terms/': terms,
    '/teachers/': [teacher],
  }[path];
  assert.ok(data, path);
  return reply(data);
}

function auditEvent(id) {
  return { id, user: 'test', action: 'Событие ' + id, method: 'POST', path: '/test',
    status_code: 200, created_at: '2026-09-01T10:00:00Z' };
}

test('audit asks for a password, paginates without leaking it, and clears access on leaving', async t => {
  const requests = [];
  const window = mount(t, 'audit', async (url, options) => {
    requests.push({ url, options });
    if (url === '/audit-logs/unlock') {
      return JSON.parse(options.body).password === 'test-only-password'
        ? reply({ token: 'test-access' })
        : reply({ detail: 'Неверный пароль' }, 401);
    }
    assert.equal(options.headers['X-Audit-Access'], 'test-access');
    assert.equal(options.cache, 'no-store');
    return url.includes('before_id')
      ? reply({ items: [auditEvent(1)], next_before_id: null })
      : reply({ items: [auditEvent(3), auditEvent(2)], next_before_id: 2 });
  });
  const { document } = window;
  const password = () => document.querySelector('#audit-password');
  const rows = () => document.querySelector('tbody')?.textContent || '';
  async function unlock(value) {
    change(window, password(), value, 'input');
    button(document, 'Открыть журнал').click();
    await wait();
  }

  assert.equal(requests.length, 0);
  assert.equal(document.querySelector('table'), null);
  await unlock('incorrect');
  assert.match(document.querySelector('[role="alert"]').textContent, /Неверный пароль/);
  assert.equal(password().value, '');
  assert.equal(document.activeElement, password());
  assert.deepEqual(requests.map(request => request.url), ['/audit-logs/unlock']);

  await unlock('test-only-password');
  assert.match(rows(), /Событие 3[\s\S]*Событие 2/);
  assert.equal(button(document, 'Назад').disabled, true);
  button(document, 'Далее').click();
  await wait();
  assert.match(rows(), /Событие 1/);
  assert.equal(button(document, 'Далее').disabled, true);
  assert.equal(document.activeElement.textContent.trim(), 'Страница 2');
  button(document, 'Назад').click();
  await wait();
  assert.match(rows(), /Событие 3/);
  assert.deepEqual(requests.slice(2).map(request => request.url), [
    '/audit-logs?limit=100', '/audit-logs?limit=100&before_id=2', '/audit-logs?limit=100',
  ]);
  assert.equal(window.sessionStorage.length, 0);
  assert.equal(window.localStorage.length, 0);

  window.dispatchEvent(new window.PageTransitionEvent('pagehide', { persisted: true }));
  await wait();
  assert.equal(document.querySelector('table'), null);
  assert.equal(password().value, '');
});

test('audit locks again when a paginated request loses access', async t => {
  for (const status of [401, 403]) {
    await t.test(String(status), async t => {
      const window = mount(t, 'audit', async url => {
        if (url.endsWith('unlock')) return reply({ token: 'test-access' });
        if (url.includes('before_id')) return reply({ detail: 'Доступ к журналу завершён' }, status);
        return reply({ items: [auditEvent(2)], next_before_id: 2 });
      });
      const { document } = window;
      change(window, document.querySelector('#audit-password'), 'test-only-password', 'input');
      button(document, 'Открыть журнал').click();
      await wait();
      assert.ok(document.querySelector('table'));
      button(document, 'Далее').click();
      await wait();
      assert.equal(document.querySelector('table'), null);
      assert.equal(document.activeElement.id, 'audit-password');
      assert.match(document.querySelector('[role="alert"]').textContent, /Доступ к журналу завершён/);
    });
  }
});

test('leaving audit aborts an in-flight request and ignores its late success', async t => {
  let complete;
  let signal;
  const window = mount(t, 'audit', async (url, options) => {
    if (url.endsWith('unlock')) return reply({ token: 'test-access' });
    signal = options.signal;
    return new Promise(resolve => { complete = resolve; });
  });
  const { document } = window;
  change(window, document.querySelector('#audit-password'), 'test-only-password', 'input');
  button(document, 'Открыть журнал').click();
  await wait();
  window.dispatchEvent(new window.PageTransitionEvent('pagehide', { persisted: true }));
  assert.equal(signal.aborted, true);
  complete(reply({ items: [auditEvent(4)] }));
  await wait();
  assert.equal(document.querySelector('table'), null);
  assert.ok(document.querySelector('#audit-password'));
});

test('hours statement uses the selected mode and an inclusive period across months', async t => {
  const window = mount(t, 'vedomost', async url => reportData(new URL(url, origin).pathname));
  const { document } = window;
  const downloads = [];
  window.open = (url, target) => downloads.push({ url: new URL(url, origin), target });
  await wait();

  for (const fixture of [
    { mode: 'group', button: 'По группе', field: '#statement-group', id: 11, path: 'hours-statement.pdf' },
    { mode: 'teacher', button: 'По преподавателю', field: '#statement-teacher', id: 31, path: 'teacher-hours-statement.pdf' },
  ]) {
    button(document, fixture.button).click();
    await wait();
    change(window, document.querySelector(fixture.field), fixture.id);
    await wait();
    button(document, 'Скачать ведомость PDF').click();
    await wait();

    const dialog = document.querySelector('.statement-dialog');
    const outsideRange = dialog.querySelector('[title="01.09.2026"]');
    assert.equal(outsideRange.disabled, true);
    dialog.querySelector('[title="30.09.2026"]').click();
    await wait();
    assert.equal(button(dialog, 'Скачать PDF').disabled, true);
    button(dialog, '›').click();
    await wait();
    dialog.querySelector('[title="02.10.2026"]').click();
    await wait();
    button(dialog, 'Скачать PDF').click();
    await wait();

    const { url, target } = downloads.at(-1);
    assert.equal(url.pathname, '/export/' + fixture.path);
    assert.deepEqual(Object.fromEntries(url.searchParams), {
      [fixture.mode + '_id']: String(fixture.id), academic_year_id: '8',
      start_date: '2026-09-30', end_date: '2026-10-02',
    });
    assert.equal(target, '_blank');
  }
  assert.equal(downloads.length, 2);
});

test('dismissing the statement period keeps the selected group without starting a download', async t => {
  const window = mount(t, 'vedomost', async url => reportData(new URL(url, origin).pathname));
  const { document } = window;
  const downloads = [];
  window.open = url => downloads.push(url);
  await wait();
  change(window, document.querySelector('#statement-group'), '12');
  await wait();
  button(document, 'Скачать ведомость PDF').click();
  await wait();
  let dialog = document.querySelector('.statement-dialog');
  dialog.querySelector('[title="06.09.2026"]').click();
  await wait();
  button(dialog, 'Отмена').click();
  await wait();
  assert.deepEqual(downloads, []);
  assert.equal(document.querySelector('#statement-group').value, '12');

  button(document, 'Скачать ведомость PDF').click();
  await wait();
  dialog = document.querySelector('.statement-dialog');
  assert.equal(button(dialog, 'Скачать PDF').disabled, false);
  assert.deepEqual([...dialog.querySelectorAll('.date-summary strong')].map(node => node.textContent), [
    '04.09.2026', '17.10.2026',
  ]);
});

test('hours analytics clears a stale semester and applies only the latest filter response', async t => {
  const requests = [];
  const window = mount(t, 'progress', async url => {
    const path = new URL(url, origin);
    if (path.pathname !== '/plans-progress/') return reportData(path.pathname);
    return new Promise(resolve => requests.push({ query: Object.fromEntries(path.searchParams), resolve }));
  });
  const { document } = window;
  const cards = () => document.querySelectorAll('.progress-card');
  const entry = (id, name) => ({ plan_id: id, subject_name: name, total_hours: 6, diff: -6 });
  const group = document.querySelector('[aria-label="Учебная группа"]');
  const semester = document.querySelector('[aria-label="Семестр"]');
  const date = document.querySelector('[aria-label="Дата учёта часов"]');
  assert.equal(semester.disabled, true);
  await wait();
  requests[0].resolve(reply([]));
  await wait();

  change(window, group, '11');
  await wait();
  change(window, semester, '21');
  await wait();
  change(window, date, '20.09.2026', 'input');
  await wait();
  const old = requests.at(-1);
  assert.deepEqual(old.query, { academic_year_id: '8', group_id: '11', term_id: '21', as_of: '2026-09-20' });

  change(window, group, '12');
  await wait();
  const latest = requests.at(-1);
  assert.deepEqual(latest.query, { academic_year_id: '8', group_id: '12', as_of: '2026-09-20' });
  assert.equal([...semester.options].some(option => option.value === '21'), false);
  latest.resolve(reply([entry(2, 'Актуальный результат')]));
  await wait();
  old.resolve(reply([entry(1, 'Устаревший результат')]));
  await wait();
  assert.equal(cards().length, 1);
  assert.match(cards()[0].textContent, /Актуальный результат/);
  assert.doesNotMatch(document.querySelector('#app').textContent, /Устаревший результат/);
});

test('hours analytics shows a failed fetch and clears the error after the next valid date', async t => {
  let fail = false;
  const window = mount(t, 'progress', async url => {
    const path = new URL(url, origin);
    if (path.pathname !== '/plans-progress/') return reportData(path.pathname);
    return fail ? reply({}, 503) : reply([{ plan_id: 1, subject_name: 'Дисциплина', total_hours: 6, diff: -6 }]);
  });
  const { document } = window;
  const date = document.querySelector('[aria-label="Дата учёта часов"]');
  await wait();
  assert.equal(document.querySelectorAll('.progress-card').length, 1);
  fail = true;
  change(window, date, '20.09.2026', 'input');
  await wait();
  assert.match(document.querySelector('#app').textContent, /Не удалось загрузить часы/);
  assert.equal(document.querySelectorAll('.progress-card').length, 0);
  fail = false;
  change(window, date, '21.09.2026', 'input');
  await wait();
  assert.doesNotMatch(document.querySelector('#app').textContent, /Не удалось загрузить часы/);
  assert.equal(document.querySelectorAll('.progress-card').length, 1);
});

test('hours analytics shows how much of a group plan is in the schedule beside the remaining hours', async t => {
  const window = mount(t, 'progress', async url => {
    const path = new URL(url, origin);
    if (path.pathname !== '/plans-progress/') return reportData(path.pathname);
    return reply([0, 36, 72].map((hours, index) => ({
      plan_id: index + 1, total_hours: 72, scheduled_hours: hours, diff: hours - 72,
    })));
  });
  await wait();
  const bars = [...window.document.querySelectorAll('.progress-card__footer .progress-card__bar--allocation')];
  assert.deepEqual(bars.map(bar => bar.firstElementChild.style.width), ['0%', '50%', '100%']);
  assert.match(bars[0].nextElementSibling.textContent, /осталось: 72/);
  assert.match(bars[2].nextElementSibling.textContent, /План распределён/);
});

test('hours analytics distinguishes group completion from teacher overload', async t => {
  const window = mount(t, 'progress', async url => {
    const path = new URL(url, origin);
    if (path.pathname !== '/plans-progress/') return reportData(path.pathname);
    return reply([{
      plan_id: 1, total_hours: 8, scheduled_hours: 8, diff: 0, teacher_workload_matches: false,
      teacher_workload: [
        { teacher_id: 31, teacher_name: 'Первый', planned_hours: 8, scheduled_hours: 8 },
        { teacher_id: 32, teacher_name: 'Второй', planned_hours: 4, scheduled_hours: 5 },
      ],
    }]);
  });
  await wait();
  const card = window.document.querySelector('.progress-card');
  assert.equal(card.classList.contains('progress-card--complete'), false);
  assert.match(card.textContent, /Первый · 8 \/ 8 ч/);
  assert.match(card.textContent, /Второй · 5 \/ 4 ч\s*· Сверх плана/);
  assert.match(card.textContent, /Часы группы распределены. Проверьте нагрузку преподавателей/);
});

test('plan form edits imported solo hours and lets a replacement allocation default or be zero', async t => {
  const initial = {
    id: 1, group_id: 11, term_id: 21, total_hours: 8, subject_name: 'Физика',
    max_weekly_hours: 4, teacher_id: teacher.id, teacher_hours: 8, teacher2_id: null, teacher2_hours: null,
  };
  const writes = [];
  let plan = initial;
  const window = mount(t, 'admin', async (url, options) => {
    const path = new URL(url, origin);
    if (path.pathname === '/course_plans/1') {
      const payload = JSON.parse(options.body);
      writes.push(payload);
      plan = { ...payload, id: 1, teacher_hours: payload.teacher2_id ? payload.teacher_hours : payload.total_hours };
      return reply(plan);
    }
    const data = {
      '/academic-years/': [year], '/groups/': groups, '/group-terms/': terms,
      '/teachers/': [teacher, { id: 32, name: 'Второй' }, { id: 33, name: 'Замена' }],
      '/subjects/': [{ id: 1, name: 'Физика' }], '/rooms/': [], '/course_plans/': [plan],
    }[path.pathname];
    assert.ok(data, path.pathname);
    return reply(data);
  });
  await wait();
  const { document } = window;
  const edit = () => button(document, "Изменить").click();
  edit();
  await wait();
  change(window, document.querySelector('input[type="number"]'), 12, 'input');
  document.querySelector('form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await wait();
  assert.equal(writes[0].total_hours, 12);
  assert.equal(writes[0].teacher_hours, null);

  edit();
  await wait();
  const second = [...document.querySelectorAll('select')].find(select =>
    select.querySelector('option[value="32"]') && select.options[0]?.textContent.trim() === 'Нет'
  );
  assert.ok(second);
  change(window, second, 32);
  await wait();
  const hours2 = () => [...document.querySelectorAll('input[type="number"]')].at(-1);
  change(window, hours2(), 4, 'input');
  await wait();
  change(window, second, 33);
  await wait();
  assert.equal(hours2().value, '');
  change(window, hours2(), 0, 'input');
  await wait();
  assert.match(document.querySelector('form [role="status"]').textContent, /отключите автогенерацию/);
  document.querySelector('form').dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));
  await wait();
  assert.equal(writes[1].teacher2_id, 33);
  assert.equal(writes[1].teacher2_hours, 0);
});
