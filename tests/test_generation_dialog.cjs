const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const { loadSchedulePage } = require('./schedule_page.cjs');

test('generation dialog uses the preflight result for the currently selected semester', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/algorithm_settings.html', 'utf8'), {
    url: 'http://localhost/html/algorithm_settings.html',
    runScripts: 'outside-only',
    pretendToBeVisual: true
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const checks = new Map();
  const writes = [];
  let savedSettings;
  window.confirm = () => true;
  window.fetch = async (url, options) => {
    if (url === '/academic-years/') return { ok: true, json: async () => [{ id: 8, is_active: true, start_date: '2026-09-01', end_date: '2027-08-31' }] };
    if (url.startsWith('/groups/?academic_year_id=')) {
      return { ok: true, json: async () => [{ id: 11, number: 345 }, { id: 12, number: 346 }] };
    }
    if (url.startsWith('/group-terms/?academic_year_id=')) {
      return { ok: true, json: async () => [
        { term_number: 1, group_id: 11, academic_year_id: 8 },
        { term_number: 3, group_id: 12, academic_year_id: 8 },
        { term_number: 2, group_id: 12, academic_year_id: 7 },
        { term_number: 4, group_id: 12, academic_year_id: 8, is_locked: true },
      ] };
    }
    if (url.startsWith('/generate_schedule/preflight')) {
      return new Promise(resolve => checks.set(url, ready => resolve({
        ok: true, json: async () => ({ ready, checks: [], eligible_group_ids: url.includes('term_number=1') ? [11] : [11, 12] })
      })));
    }
    if (options?.method === 'POST') writes.push(url);
    if (url.startsWith('/generate_schedule/stream')) {
      savedSettings = options?.body;
      return { ok: false, json: async () => ({ detail: 'Тестовый ответ генератора' }) };
    }
    return { ok: true, json: async () => [] };
  };
  loadSchedulePage(window);

  const wait = () => new Promise(resolve => setImmediate(resolve));
  const button = label => [...window.document.querySelectorAll('button')]
    .find(item => item.textContent.trim() === label);

  await wait();
  const schedulePanel = window.document.getElementById('settings-panel-schedule');
  const reportsPanel = window.document.getElementById('settings-panel-reports');
  const catalogPanel = window.document.getElementById('settings-panel-catalog');
  const calendarPanel = window.document.getElementById('settings-panel-calendar');
  assert.equal(schedulePanel.style.display, 'none');
  for (const [id, panel] of [
    ['catalog', catalogPanel], ['calendar', calendarPanel],
    ['reports', reportsPanel], ['schedule', schedulePanel],
  ]) {
    const sectionButton = window.document.getElementById('settings-button-' + id);
    sectionButton.click();
    await wait();
    assert.equal(sectionButton.getAttribute('aria-expanded'), 'true');
    assert.equal(panel.style.display, '');
    for (const other of [catalogPanel, calendarPanel, reportsPanel, schedulePanel]) {
      if (other !== panel) assert.equal(other.style.display, 'none');
    }
  }
  assert.equal(catalogPanel.querySelector('a').getAttribute('href'), '/html/college_catalog.html');
  assert.ok(reportsPanel.querySelector('a[href="/html/vedomost.html"]'));
  assert.ok(reportsPanel.querySelector('a[href="/html/audit.html"]'));
  const removal = schedulePanel.lastElementChild;
  assert.equal(removal.querySelector('summary').textContent, 'Удаление расписания');
  assert.equal(removal.open, false);
  const trigger = button('Сгенерировать расписание');
  trigger.click();
  await wait();
  assert.match(window.document.body.textContent, /Проверяем/);
  const dialog = window.document.getElementById('generation-dialog-title').closest('[role="dialog"]');
  assert.equal(dialog.parentElement.parentElement, window.document.body);
  assert.equal(window.document.documentElement.classList.contains('generation-scroll-locked'), true);
  assert.equal(window.document.activeElement.id, 'generation-dialog-title');
  assert.ok(dialog.querySelector('.generation-dialog__content'));
  assert.equal(button('Семестр 2Только выбранный'), undefined);
  assert.equal(button('Семестр 4Только выбранный'), undefined);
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
  assert.deepEqual(writes, ['/generate_schedule/stream?term_number=1&academic_year_id=8']);
  assert.deepEqual(JSON.parse(savedSettings), [{ group_id: 11, weekly_hours: 30, has_saturday: false }]);
  assert.match(window.document.body.textContent, /Тестовый ответ генератора/);
  button('По датамС и по выбранную дату').click();
  await wait();
  const setDate = (field, value) => {
    const input = window.document.querySelector(`input[name="generation-${field}"]`);
    input.value = value;
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
  };
  assert.equal(button('Сгенерировать').disabled, true);
  setDate('start', '04.09.2026');
  setDate('end', '08.09.2026');
  const oldRange = '?academic_year_id=8&start_date=2026-09-04&end_date=2026-09-08';
  setDate('end', '09.09.2026');
  const currentRange = '?academic_year_id=8&start_date=2026-09-04&end_date=2026-09-09';
  checks.get('/generate_schedule/preflight' + oldRange)(true);
  await wait();
  assert.equal(button('Сгенерировать').disabled, true);
  checks.get('/generate_schedule/preflight' + currentRange)(true);
  await wait();
  button('Сгенерировать').click();
  await wait();
  assert.deepEqual(writes.slice(1), ['/generate_schedule/stream' + currentRange]);
  assert.equal(button('Все группы').getAttribute('aria-pressed'), 'true');
  button('Выбрать группы').click();
  await wait();
  assert.equal(button('Сгенерировать').disabled, true);
  const groupCheckbox = number => [...window.document.querySelectorAll('label')]
    .find(label => label.textContent.trim() === number).querySelector('input');
  groupCheckbox('345').click();
  const oneGroup = currentRange + '&group_ids=11';
  groupCheckbox('346').click();
  const twoGroups = oneGroup + '&group_ids=12';
  checks.get('/generate_schedule/preflight' + oneGroup)(true);
  await wait();
  assert.equal(button('Сгенерировать').disabled, true);
  checks.get('/generate_schedule/preflight' + twoGroups)(true);
  await wait();
  button('Сгенерировать').click();
  await wait();
  assert.deepEqual(writes.slice(2), ['/generate_schedule/stream' + twoGroups]);
  button('Отмена').click();
  await wait();
  assert.equal(window.document.documentElement.classList.contains('generation-scroll-locked'), false);
  assert.equal(window.document.activeElement.id, 'open-generation-dialog');
});

test('generation reports a failed result and refreshes group settings after a successful retry', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/algorithm_settings.html', 'utf8'), {
    url: 'http://localhost/html/algorithm_settings.html', runScripts: 'outside-only', pretendToBeVisual: true,
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const wait = () => new Promise(resolve => setImmediate(resolve));
  const reply = json => ({ ok: true, json: async () => json });
  let attempts = 0;
  let groupReads = 0;
  window.TextDecoder = TextDecoder;
  window.confirm = () => true;
  window.fetch = async url => {
    if (url === '/academic-years/') return reply([{ id: 8, is_active: true, start_date: '2026-09-01', end_date: '2027-08-31' }]);
    if (url.startsWith('/groups/?academic_year_id=')) {
      groupReads++;
      return reply([{ id: 11, number: 345 }]);
    }
    if (url.startsWith('/group-terms/?academic_year_id=')) {
      return reply([{ id: 21, group_id: 11, term_number: 1, academic_year_id: 8, start_week: 1, weeks: 1 }]);
    }
    if (url.startsWith('/generate_schedule/preflight')) return reply({ ready: true, checks: [] });
    if (url.startsWith('/generate_schedule/stream')) {
      const ok = ++attempts > 1;
      const events = [
        { type: 'job', job_id: attempts },
        { type: 'progress', completed: 1, total: 1 },
        { type: 'result', ok, message: ok ? 'Добавлено 2 занятия.' : 'Ошибка генерации расписания' },
      ];
      const value = new TextEncoder().encode(events.map(event => JSON.stringify(event)).join('\n') + '\n');
      const reads = [{ value, done: false }, { done: true }];
      return { ok: true, body: { getReader: () => ({ read: async () => reads.shift() }) } };
    }
    return reply([]);
  };
  loadSchedulePage(window);
  const button = label => [...window.document.querySelectorAll('button')].find(item => item.textContent.trim() === label);
  await wait();
  button('Сгенерировать расписание').click();
  await wait();
  const initialReads = groupReads;
  button('Сгенерировать').click();
  await wait();

  assert.match(window.document.querySelector('[role="alert"]').textContent, /Ошибка генерации расписания/);
  assert.equal(button('Сгенерировать').disabled, false);
  assert.equal(groupReads, initialReads);

  button('Сгенерировать').click();
  await new Promise(resolve => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve)));
  await wait();
  assert.match(window.document.querySelector('.generation-result').textContent, /Расписание создано полностью/);
  assert.equal(window.document.querySelector('[role="alert"]'), null);
  assert.equal(window.document.documentElement.classList.contains('generation-scroll-locked'), false);
  assert.ok(groupReads > initialReads);
});

test('generation checks the same job after a stream interruption', async t => {
  for (const scenario of [
    { name: 'connection drops after commit', statuses: ['completed'], readError: true },
    { name: 'stream ends while the job is running', statuses: ['running', 'completed'] },
    { name: 'connection drops before the first event', statuses: ['completed'], headerOnly: true },
    { name: 'job fails after the stream ends', statuses: ['failed'] },
    { name: 'job is cancelled after the stream ends', statuses: ['cancelled'] },
    { name: 'job was interrupted by a restart', statuses: ['interrupted'] },
    { name: 'status check briefly loses the connection', statuses: ['offline', 'completed'], readError: true },
    { name: 'connection stays offline', statuses: Array(6).fill('offline'), readError: true },
    { name: 'both the stream and job ID are lost', statuses: [], noJobId: true },
  ]) {
    await t.test(scenario.name, async t => {
      const dom = new JSDOM(fs.readFileSync('frontend/html/algorithm_settings.html', 'utf8'), {
        url: 'http://localhost/html/algorithm_settings.html', runScripts: 'outside-only', pretendToBeVisual: true,
      });
      t.after(() => dom.window.close());
      const { window } = dom;
      const wait = () => new Promise(resolve => setImmediate(resolve));
      const reply = json => ({ ok: true, json: async () => json });
      const requests = [];
      const remainingStatuses = [...scenario.statuses];
      let groupReads = 0;
      let resolveNextCheck;
      window.TextDecoder = TextDecoder;
      window.confirm = () => true;
      const setTimeout = window.setTimeout.bind(window);
      window.setTimeout = (handler, ms, ...args) => {
        if (ms === 1500) {
          resolveNextCheck = handler;
          return 0;
        }
        return setTimeout(handler, ms, ...args);
      };
      window.fetch = async (url, options) => {
        if (url === '/academic-years/') return reply([{ id: 8, is_active: true, start_date: '2026-09-01', end_date: '2027-08-31' }]);
        if (url.startsWith('/groups/?academic_year_id=')) {
          groupReads++;
          return reply([{ id: 11, number: 345 }]);
        }
        if (url.startsWith('/group-terms/?academic_year_id=')) {
          return reply([{ id: 21, group_id: 11, term_number: 1, academic_year_id: 8, start_week: 1, weeks: 1 }]);
        }
        if (url.startsWith('/generate_schedule/preflight')) return reply({ ready: true, checks: [] });
        if (url.startsWith('/generate_schedule/stream')) {
          requests.push([options.method, url]);
          const value = new TextEncoder().encode('{"type":"job","job_id":17}\n');
          let first = !scenario.headerOnly && !scenario.noJobId;
          return {
            ok: true,
            headers: new Headers(scenario.headerOnly ? { 'X-Generation-Job-Id': '17' } : {}),
            body: { getReader: () => ({
              read: async () => {
                if (first) {
                  first = false;
                  return { value, done: false };
                }
                if (scenario.readError) throw new TypeError('Network error');
                return { done: true };
              },
            }) },
          };
        }
        if (url === '/generation-jobs/17') {
          requests.push(['GET', url]);
          assert.ok(remainingStatuses.length, 'unexpected extra status check');
          const status = remainingStatuses.shift();
          if (status === 'offline') throw new TypeError('Network error');
          return reply({
            id: 17, status, message: status === 'failed' ? 'Генератор остановился' : 'Итог из истории',
          });
        }
        return reply([]);
      };
      loadSchedulePage(window);
      const button = label => [...window.document.querySelectorAll('button')]
        .find(item => item.textContent.trim() === label);
      await wait();
      button('Сгенерировать расписание').click();
      await wait();
      const initialReads = groupReads;
      const { statuses } = scenario;
      button('Сгенерировать').click();
      await wait();

      for (let attempt = 1; attempt < statuses.length; attempt++) {
        assert.ok(resolveNextCheck, 'expected a retry for the same job');
        assert.match(window.document.body.textContent, /Проверяем состояние расчёта/);
        assert.equal(window.document.body.classList.contains('generation-active'), true);
        assert.equal(groupReads, initialReads);
        const resume = resolveNextCheck;
        resolveNextCheck = null;
        resume();
        await wait();
      }

      assert.deepEqual(requests, [
        ['POST', '/generate_schedule/stream?academic_year_id=8'],
        ...statuses.map(() => ['GET', '/generation-jobs/17']),
      ]);
      assert.equal(window.document.body.classList.contains('generation-active'), false);
      const result = window.document.querySelector('.generation-result');
      const status = statuses.at(-1);
      if (status === 'completed') {
        assert.match(result.textContent, /Расписание создано полностью/);
        assert.match(result.textContent, /Итог из истории/);
        assert.ok(groupReads > initialReads);
      } else {
        assert.equal(groupReads, initialReads);
        if (status === 'cancelled') assert.match(result.textContent, /Генерация отменена/);
        if (status === 'failed') assert.match(window.document.body.textContent, /Генератор остановился/);
        if (status === 'interrupted') assert.match(window.document.body.textContent, /Итог из истории/);
        if (status === 'offline') assert.match(window.document.body.textContent, /Не удалось подтвердить результат генерации №17/);
        if (scenario.noJobId) assert.match(window.document.body.textContent, /Связь прервалась до получения номера задания/);
      }
    });
  }
});

test('force and cancellation are explicit actions in the generation dialog', async t => {
  const dom = new JSDOM(fs.readFileSync('frontend/html/algorithm_settings.html', 'utf8'), {
    url: 'http://localhost/html/algorithm_settings.html', runScripts: 'outside-only', pretendToBeVisual: true,
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const requests = [];
  const confirmation = [];
  const wait = () => new Promise(resolve => setImmediate(resolve));
  const reply = json => ({ ok: true, json: async () => json });
  const chunk = json => ({ done: false, value: new TextEncoder().encode(JSON.stringify(json) + '\n') });
  let finish;
  window.TextDecoder = TextDecoder;
  window.confirm = text => { confirmation.push(text); return true; };
  window.fetch = async (url, options) => {
    if (url === '/academic-years/') return reply([{ id: 8, is_active: true, start_date: '2026-09-01', end_date: '2027-08-31' }]);
    if (url.startsWith('/groups/?academic_year_id=')) return reply([{ id: 11, number: 345 }]);
    if (url.startsWith('/group-terms/?academic_year_id=')) return reply([{ group_id: 11, term_number: 1, academic_year_id: 8 }]);
    if (url.startsWith('/generate_schedule/preflight')) return reply({
      ready: false, can_force: true,
      checks: [{ key: 'teachers', ok: false, label: 'Преподаватели', detail: 'Гр. 345, Физика: нет преподавателя.' }],
    });
    if (options?.method === 'POST') requests.push(url);
    if (url.startsWith('/generate_schedule/stream')) {
      const readSteps = [Promise.resolve(chunk({ type: 'job', job_id: 17 })), new Promise(resolve => { finish = resolve; })];
      return { ok: true, body: { getReader: () => ({ read: () => readSteps.shift() || Promise.resolve({ done: true }) }) } };
    }
    if (url === '/generation-jobs/17/cancel') {
      setImmediate(() => finish(chunk({ type: 'result', ok: false, cancelled: true, message: 'Расписание сохранено.' })));
      return reply({ cancel_requested: true });
    }
    return reply([]);
  };
  loadSchedulePage(window);
  const button = label => [...window.document.querySelectorAll('button')].find(item => item.textContent.trim() === label);
  await wait();
  button('Сгенерировать расписание').click();
  await wait();
  assert.match(window.document.body.textContent, /Гр\. 345, Физика/);
  assert.equal(button('Сгенерировать').disabled, true);
  button('Сгенерировать принудительно').click();
  await wait();
  assert.match(confirmation[0], /будут пропущены/);
  assert.equal(button('Отменить генерацию').disabled, false);
  button('Отменить генерацию').click();
  await wait();
  await wait();
  assert.deepEqual(requests, ['/generate_schedule/stream?academic_year_id=8&force=true', '/generation-jobs/17/cancel']);
  assert.match(window.document.body.textContent, /Генерация отменена/);
});
