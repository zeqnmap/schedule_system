const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const { loadSchedulePage } = require('./schedule_page.cjs');

test('the lesson dialog offers an overlapping subject by search and saves it as a normal lesson', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/index.html', 'utf8'), {
    url: 'http://localhost/html/index.html', runScripts: 'outside-only', pretendToBeVisual: true
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const { document } = window;
  window.confirm = () => true;
  const rows = [];
  const licenseMessage = 'Лицензия не активна. Просмотр и экспорт доступны.';
  const plans = [
    { id: 1, group_id: 2, term_id: 6, subject_name: 'География', teacher_id: 5, room_name: '102' },
    { id: 2, group_id: 2, term_id: 6, subject_name: 'Белорусский язык', teacher_id: 8, room_name: '101' },
    { id: 3, group_id: 2, term_id: 6, subject_name: 'Белорусский язык', teacher_id: 8, room_name: '101' }
  ];
  let saved;
  const fixtures = {
    '/academic-years/': [{ id: 4, start_date: '2026-09-07', end_date: '2027-07-01', is_active: true }],
    '/groups/?academic_year_id=4': [{ id: 2, number: 652 }],
    '/teachers/?academic_year_id=4': [{ id: 5, name: 'Иванов' }, { id: 8, name: 'Петрова' }],
    '/rooms/?academic_year_id=4': [{ name: '101' }, { name: '102' }],
    '/course_plans/?academic_year_id=4': plans,
    '/group-terms/?academic_year_id=4': [{ id: 6, group_id: 2, term_number: 1, start_week: 1, weeks: 4, start_date: '2026-09-07', end_date: '2026-10-04' }]
  };
  window.fetch = async (url, options) => {
    let data = fixtures[url] || [];
    if (url.startsWith('/schedule/available-options?')) {
      data = url.includes('time_slot=10')
        ? { plans: [1], teachers: [5], rooms: ['102'], overlap_plans: { 2: [8], 3: [8] } }
        : { plans: [1, 2, 3], teachers: [5, 8], rooms: ['101', '102'], overlap_plans: {} };
    } else if (url === '/schedule/' && options?.method === 'POST') {
      saved = JSON.parse(options.body);
      const { overlap_plan_id, ...entry } = saved;
      rows.push({ id: 9, ...entry });
    } else if (url === '/schedule/9' && options?.method === 'DELETE') {
      return { ok: false, status: 402, json: async () => ({ detail: licenseMessage }) };
    } else if (url.startsWith('/schedule/?')) {
      data = [...rows];
    }
    return { ok: true, json: async () => data };
  };
  loadSchedulePage(window);

  const wait = () => new Promise(resolve => setImmediate(resolve));
  const select = (element, value) => {
    element.value = value;
    element.dispatchEvent(new window.Event('change', { bubbles: true }));
  };
  await wait();
  const monday = document.querySelector('.schedule-grid').firstElementChild;
  monday.children[10].firstElementChild.click();
  await wait();

  const dialog = document.querySelector('[aria-labelledby="lesson-dialog-title"]');
  assert.equal(dialog.parentElement.parentElement, document.body);
  const subject = dialog.querySelector('#lesson-plan');
  const search = dialog.querySelector('input[placeholder="Найти предмет..."]');
  assert.ok(subject.querySelector('option[value="1"]'));
  assert.equal(subject.querySelector('option[value="3"]'), null);
  for (const query of ['Петрова', 'белорус']) {
    search.value = query;
    search.dispatchEvent(new window.Event('input', { bubbles: true }));
    await wait();
    assert.equal(Boolean(subject.querySelector('option[value="3"]')), query === 'белорус');
  }
  search.value = 'белорус';
  search.dispatchEvent(new window.Event('input', { bubbles: true }));
  await wait();
  assert.match(subject.querySelector('option[value="2"]').textContent, /план №2/);
  assert.match(subject.querySelector('option[value="3"]').textContent, /план №3/);
  select(subject, '3');
  await wait();
  assert.ok(subject.classList.contains('lesson-dialog__overlap'));
  assert.match(dialog.querySelector('#lesson-overlap-warning').textContent, /другой группы/);
  assert.equal(dialog.querySelectorAll('select')[3].value, '8');
  search.value = '';
  search.dispatchEvent(new window.Event('input', { bubbles: true }));
  await wait();
  assert.equal(subject.value, '3');
  assert.equal(dialog.querySelectorAll('select')[5].querySelector('option[value="101"]'), null);
  select(dialog.querySelectorAll('select')[5], '102');
  await wait();
  const save = [...dialog.querySelectorAll('button')].find(button => button.textContent === 'Сохранить');
  assert.equal(save.disabled, false);
  save.click();
  await wait();
  assert.equal(saved.overlap_plan_id, 3);
  assert.equal(saved.plan_id, 3);
  assert.equal(saved.time_slot, 10);
  const card = monday.children[10].querySelector('.lesson-action-card');
  assert.match(card.textContent, /Белорусский язык/);
  assert.ok(card.querySelector('.bg-emerald-400'));
  card.click();
  [...monday.children[10].querySelectorAll('button')].find(button => button.textContent === 'Удалить').click();
  await wait();
  assert.ok(document.body.textContent.includes(licenseMessage));
  [...monday.children[10].querySelectorAll('button')].find(button => button.textContent === 'Изменить').click();
  await wait();
  assert.equal(document.querySelector('#lesson-plan').value, '3');
  const editDialog = document.querySelector('[aria-labelledby="lesson-dialog-title"]');
  [...editDialog.querySelectorAll('button')].find(button => button.textContent === 'Удалить из БД').click();
  await wait();
  assert.equal(editDialog.querySelector('[role="alert"]').textContent.trim(), licenseMessage);
  assert.ok(card.isConnected);
});

test('selecting a split workload does not prefill a second teacher', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/index.html', 'utf8'), {
    url: 'http://localhost/html/index.html', runScripts: 'outside-only', pretendToBeVisual: true
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const { document } = window;
  const plan = {
    id: 1, group_id: 2, term_id: 6, subject_name: 'География', requires_room: false,
    teacher_id: 5, teacher2_id: 8, total_hours: 8, teacher_hours: 8, teacher2_hours: 4,
  };
  const fixtures = {
    '/academic-years/': [{ id: 4, start_date: '2026-09-07', end_date: '2027-07-01', is_active: true }],
    '/groups/?academic_year_id=4': [{ id: 2, number: 652 }],
    '/teachers/?academic_year_id=4': [{ id: 5, name: 'Иванов' }, { id: 8, name: 'Петрова' }],
    '/rooms/?academic_year_id=4': [],
    '/course_plans/?academic_year_id=4': [plan],
    '/group-terms/?academic_year_id=4': [{ id: 6, group_id: 2, term_number: 1, start_week: 1, weeks: 4, start_date: '2026-09-07', end_date: '2026-10-04' }]
  };
  let saved;
  window.fetch = async (url, options) => {
    if (url === '/schedule/' && options?.method === 'POST') saved = JSON.parse(options.body);
    const data = url.startsWith('/schedule/available-options?')
      ? { plans: [1], teachers: [5, 8], rooms: ['Без кабинета'] }
      : fixtures[url] || [];
    return { ok: true, json: async () => data };
  };
  loadSchedulePage(window);
  const wait = () => new Promise(resolve => setImmediate(resolve));
  await wait();
  document.querySelector('.schedule-grid').firstElementChild.children[1].firstElementChild.click();
  await wait();
  const dialog = document.querySelector('[aria-labelledby="lesson-dialog-title"]');
  const subject = dialog.querySelector('#lesson-plan');
  subject.value = '1';
  subject.dispatchEvent(new window.Event('change', { bubbles: true }));
  await wait();
  assert.match(dialog.textContent, /Нагрузка по плану 8 \/\s*4 ч/);
  const save = [...dialog.querySelectorAll('button')].find(button => button.textContent === 'Сохранить');
  assert.equal(save.disabled, false);
  save.click();
  await wait();
  assert.equal(saved.teacher_id, 5);
  assert.equal(saved.teacher2_id, null);
  assert.equal(saved.plan_id, 1);
});
